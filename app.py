#!/usr/bin/env python3
"""NSS 问卷提醒控制台。"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv
from flask import Flask, Response, abort, jsonify, render_template, request, send_from_directory
from werkzeug.utils import secure_filename

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from nss.bitable import load_stores, load_supervisors, load_sync_state, sync_all  # noqa: E402
from nss.datasets import (  # noqa: E402
    DEFAULT_DATASET_ID,
    create_dataset,
    delete_dataset,
    expand_dataset_template_from_last_upload,
    export_template_xlsx,
    get_dataset,
    import_into_dataset,
    inspect_dataset_upload,
    latest_relation_meta,
    list_datasets,
    load_dataset_headers,
    load_dataset_vehicles,
    save_latest_relation,
    sync_default_dataset_from_vehicles,
    update_dataset_meta,
)
from nss.eligibility import mask_vin  # noqa: E402
from nss.matching import enrich_vehicles  # noqa: E402
from nss.paths import UPLOAD_DIR, WEEKLY_REPORT_DIR, ensure_dirs  # noqa: E402
from nss.reminder import (  # noqa: E402
    evaluate_due_items,
    preview_rule,
    recent_logs,
    run_reminders,
    sent_today_count,
)
from nss.rules import (  # noqa: E402
    build_rules_schema,
    describe_rule_conditions,
    effective_rules,
)
from nss.scheduler import scheduler_status, start_scheduler, stop_scheduler  # noqa: E402
from nss.settings import (  # noqa: E402
    create_rule,
    delete_rule,
    duplicate_rule,
    get_todo_config,
    load_settings,
    save_settings,
    toggle_rule,
    update_rule,
)
from nss.survey_participation import (  # noqa: E402
    apply_participation,
    load_survey_participation,
    nps_score_index,
    participation_index,
    participation_summary,
    sync_survey_participation,
)
from nss.time_utils import beijing_strftime, beijing_today, ensure_beijing_tz  # noqa: E402
from nss.vehicles import (  # noqa: E402
    find_seed_excel,
    import_dual,
    import_excel,
    load_delivery_headers,
    load_vehicles,
    next_due_date,
    parse_relation_file,
    vehicles_meta,
)
from nss.weekly_report import REPORT_FILENAME_RE  # noqa: E402

ensure_beijing_tz()
ensure_dirs()

app = Flask(__name__, template_folder=str(ROOT / "templates"))

# 共享断行过滤器（design-system/linebreak.py 由 sync.sh 同步到 ds/）
from ds.linebreak import ds_wbr_filename, nobreak_tail  # noqa: E402

app.jinja_env.filters["nobreak_tail"] = nobreak_tail
app.jinja_env.filters["ds_wbr_filename"] = ds_wbr_filename

# --- 设计系统（antd-lite.css / sprite.svg，由 design-system/sync.sh 同步到 ds/）---
_ds_cache: dict[str, str] = {}


def _ds(name: str) -> str:
    if name not in _ds_cache:
        _ds_cache[name] = (ROOT / "ds" / name).read_text(encoding="utf-8")
    return _ds_cache[name]


app.jinja_env.globals["ds_css"] = lambda: _ds("antd-lite.css")
app.jinja_env.globals["ds_sprite"] = lambda: _ds("sprite.svg")
app.jinja_env.globals["ds_cards"] = lambda: _ds("cards.js")


# --- 品牌静态资源（logo / favicon，design-system/sync.sh 同步到 ds/brand/）---
@app.get("/ds/brand/<path:name>")
def ds_brand(name: str):
    from flask import send_from_directory
    return send_from_directory(str(ROOT / "ds" / "brand"), name)

# --- m-hero SSO (Casdoor): inert unless MHERO_AUTH[_NSS]=audit|on is set (see docs/SSO_CASDOOR.md) ---
from mhero_auth.flask_adapter import init_app as _mhero_auth_init
_mhero_auth_init(app, "nss", default_mode="off", public_get_paths=["/ds/brand/*"], userbar=True)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024


def _directory_rows() -> list[dict]:
    rows = []
    for store in load_stores():
        managers = store.get("managers") or []
        supervisors = store.get("supervisors") or []
        manager = managers[0] if managers else {}
        supervisor = supervisors[0] if supervisors else {}
        rows.append({
            "code": store.get("code") or "",
            "name": store.get("name") or "",
            "region": store.get("region") or "",
            "supervisor": supervisor.get("name") or "",
            "manager": manager.get("name") or "",
            "manager_ok": bool(manager.get("open_id") or manager.get("phone")),
        })
    rows.sort(key=lambda item: (item["region"], item["code"], item["name"]))
    return rows


def _vehicles_for_app(dataset_id: str | None = None) -> list[dict]:
    ds_id = str(dataset_id or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if ds_id == DEFAULT_DATASET_ID:
        return load_vehicles()
    return load_dataset_vehicles(ds_id)


def _datasets_with_rule_counts(settings: dict | None = None) -> list[dict]:
    cfg = settings if settings is not None else load_settings()
    rules = effective_rules(cfg)
    by_ds: dict[str, list[str]] = {}
    for r in rules:
        ds_id = str(r.get("dataset_id") or DEFAULT_DATASET_ID)
        by_ds.setdefault(ds_id, []).append(str(r.get("name") or r.get("id") or ""))
    out: list[dict] = []
    for ds in list_datasets():
        rnames = by_ds.get(ds["id"]) or []
        out.append({**ds, "rule_count": len(rnames), "rule_names": rnames})
    return out


def _rules_with_stats(
    settings: dict,
    vehicles: list[dict],
    participation: dict,
    *,
    day=None,
    dataset_id: str | None = None,
) -> list[dict]:
    rules = effective_rules(settings)
    if dataset_id:
        rules = [r for r in rules if (r.get("dataset_id") or DEFAULT_DATASET_ID) == dataset_id]
    if not rules:
        return []
    target_day = day or beijing_today()
    all_default = all((r.get("dataset_id") or DEFAULT_DATASET_ID) == DEFAULT_DATASET_ID for r in rules)
    _, _, items = evaluate_due_items(
        day=target_day,
        settings=settings,
        vehicles=vehicles if all_default else None,
        rules_override=rules,
        participation=participation,
    )
    by_rule: dict[str, list[dict]] = {r["id"]: [] for r in rules}
    for item in items:
        rid = str(item.get("rule_id") or "")
        if rid in by_rule:
            by_rule[rid].append(item)

    ds_names = {d["id"]: d.get("name") or d["id"] for d in list_datasets()}
    enriched_rules: list[dict] = []
    for rule in rules:
        rid = rule["id"]
        r_ds = str(rule.get("dataset_id") or DEFAULT_DATASET_ID)
        bucket = by_rule.get(rid) or []
        require_matched = bool((rule.get("recipients") or {}).get("require_matched_store", True))
        excluded = sum(1 for i in bucket if not i.get("matched"))
        unmatched = sum(1 for i in bucket if i.get("matched") and require_matched and i.get("unmatched"))
        eligible = sum(1 for i in bucket if i.get("matched") and not (require_matched and i.get("unmatched")))
        sent_cnt = sum(1 for i in bucket if i.get("matched") and i.get("already_sent"))
        enriched_rules.append(
            {
                **rule,
                "dataset_id": r_ds,
                "dataset_name": ds_names.get(r_ds, r_ds),
                "conditions_summary": describe_rule_conditions(rule),
                "today_due": len(bucket),
                "today_matched": eligible + unmatched,
                "today_eligible": eligible,
                "today_excluded": excluded,
                "today_unmatched": unmatched,
                "today_already_sent": sent_cnt,
            }
        )
    return enriched_rules


def _status_payload() -> dict:
    settings = load_settings()
    vehicles = load_vehicles()
    meta = vehicles_meta()
    participation = load_survey_participation()
    today = beijing_today()
    rules = effective_rules(settings)
    enabled_rules = [r for r in rules if r.get("enabled", True)]
    all_default = all((r.get("dataset_id") or DEFAULT_DATASET_ID) == DEFAULT_DATASET_ID for r in enabled_rules)
    _, _, due = evaluate_due_items(
        day=today,
        settings=settings,
        vehicles=vehicles if all_default else None,
        participation=participation,
    )
    due_excluded = sum(1 for v in due if not v.get("matched"))
    due_unmatched = sum(1 for v in due if v.get("matched") and v.get("unmatched"))
    due_eligible = sum(1 for v in due if v.get("matched") and not v.get("unmatched"))
    times = sorted({str((r.get("trigger") or {}).get("time") or "09:00") for r in enabled_rules})
    datasets = _datasets_with_rule_counts(settings)
    ds_names = {d["id"]: d.get("name") or d["id"] for d in datasets}
    return {
        "now": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "vehicles": meta,
        "store_count": len(load_stores()),
        "supervisor_count": len(load_supervisors()),
        "stores": _directory_rows(),
        "sync": load_sync_state(),
        "survey_participation": participation_summary(participation, vehicles),
        "due_today": len(due),
        "due_matched_today": due_eligible + due_unmatched,
        "due_eligible_today": due_eligible,
        "due_unmatched": due_unmatched,
        "due_excluded": due_excluded,
        "sent_today": sent_today_count(),
        "next_due_date": next_due_date(settings=settings, vehicles=vehicles if all_default else None),
        "settings": settings,
        "datasets": [
            {
                "id": d["id"],
                "name": d["name"],
                "is_default": bool(d.get("is_default")),
                "record_count": int(d.get("record_count") or 0),
                "rule_count": int(d.get("rule_count") or 0),
                "updated_at": d.get("updated_at") or "",
                "dedupe_mode": str((d.get("template") or {}).get("dedupe_mode") or "vin"),
            }
            for d in datasets
        ],
        "relation_cache": latest_relation_meta(),
        "rules_summary": {
            "total": len(rules),
            "enabled": len(enabled_rules),
            "times": times,
            "items": [
                {
                    "id": r["id"],
                    "dataset_id": str(r.get("dataset_id") or DEFAULT_DATASET_ID),
                    "dataset_name": ds_names.get(str(r.get("dataset_id") or DEFAULT_DATASET_ID), ""),
                    "name": r["name"],
                    "enabled": bool(r.get("enabled", True)),
                    "offset_days": int((r.get("trigger") or {}).get("offset_days", 89)),
                    "time": str((r.get("trigger") or {}).get("time") or "09:00"),
                    "conditions_summary": describe_rule_conditions(r),
                }
                for r in rules
            ],
        },
        "scheduler": scheduler_status(),
        "app_id": os.getenv("APP_ID", ""),
    }


@app.get("/")
def index():
    return render_template("dashboard.html", status=_status_payload(), initial_tab="overview")


@app.get("/rules")
def rules_page():
    return render_template("dashboard.html", status=_status_payload(), initial_tab="rules")


@app.get("/data")
def data_page():
    return render_template("dashboard.html", status=_status_payload(), initial_tab="data")


@app.get("/api/status")
def api_status():
    return jsonify(_status_payload())


@app.get("/weekly-reports")
def weekly_reports():
    # 与控制台共用上方 m-hero SSO before_request，不加入公开路径白名单。
    files = [
        {"name": path.name, "week_start": path.name[:10], "size_kb": round(path.stat().st_size / 1024, 1)}
        for path in sorted(WEEKLY_REPORT_DIR.glob("*_weekly.xlsx"), reverse=True)
        if REPORT_FILENAME_RE.fullmatch(path.name) and path.is_file() and not path.is_symlink()
    ]
    response = app.make_response(render_template("weekly_reports.html", files=files))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/weekly-reports/<filename>")
def download_weekly_report(filename: str):
    if not REPORT_FILENAME_RE.fullmatch(filename) or (WEEKLY_REPORT_DIR / filename).is_symlink():
        abort(404)
    response = send_from_directory(WEEKLY_REPORT_DIR, filename, as_attachment=True)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/due")
def api_due():
    raw = (request.args.get("date") or beijing_today().isoformat())[:10]
    try:
        day = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"ok": False, "error": "日期格式应为 YYYY-MM-DD"}), 400
    rule_id = (request.args.get("rule_id") or "").strip() or None
    dataset_id = (request.args.get("dataset_id") or "").strip() or None
    settings = load_settings()
    participation = load_survey_participation()
    all_rules = effective_rules(settings)
    if rule_id:
        target_rules = [r for r in all_rules if r.get("id") == rule_id]
    else:
        target_rules = [r for r in all_rules if r.get("enabled", True)]
        if dataset_id:
            target_rules = [r for r in target_rules if (r.get("dataset_id") or DEFAULT_DATASET_ID) == dataset_id]
    all_default = all((r.get("dataset_id") or DEFAULT_DATASET_ID) == DEFAULT_DATASET_ID for r in target_rules)
    vehicles = load_vehicles() if all_default else None
    try:
        _, selected_rules, items = evaluate_due_items(
            day=day,
            settings=settings,
            vehicles=vehicles,
            rule_id=rule_id,
            dataset_id=dataset_id,
            participation=participation,
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    include_excluded = (request.args.get("include_excluded") or "").strip().lower() in ("1", "true", "yes")
    if not include_excluded:
        items = [i for i in items if i.get("matched")]
    return jsonify(
        {
            "ok": True,
            "date": day.isoformat(),
            "dataset_id": dataset_id or "",
            "rule_id": rule_id or "",
            "rules": [
                {
                    "id": r["id"],
                    "dataset_id": str(r.get("dataset_id") or DEFAULT_DATASET_ID),
                    "name": r["name"],
                    "enabled": bool(r.get("enabled", True)),
                    "offset_days": int((r.get("trigger") or {}).get("offset_days", 89)),
                    "time": str((r.get("trigger") or {}).get("time") or "09:00"),
                }
                for r in selected_rules
            ],
            "count": len(items),
            "items": items,
        }
    )


_SCHEMA_CACHE: dict[str, tuple[tuple, dict]] = {}


@app.get("/api/rules/schema")
def api_rules_schema():
    ds_id = (request.args.get("dataset_id") or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    ds = get_dataset(ds_id)
    if ds is None:
        return jsonify({"ok": False, "error": "未找到所选数据集"}), 404
    vehicles = _vehicles_for_app(ds_id)
    stores = load_stores()
    participation = load_survey_participation()
    headers = load_delivery_headers() if ds_id == DEFAULT_DATASET_ID else load_dataset_headers(ds_id)
    cache_key = (
        ds_id,
        str(ds.get("updated_at") or ""),
        id(vehicles),
        len(vehicles),
        len(stores),
        tuple(headers),
        str(participation.get("synced_at") or ""),
        int(participation.get("participating_vin_count") or 0),
    )
    cached = _SCHEMA_CACHE.get(ds_id)
    if cached and cached[0] == cache_key:
        return jsonify({"ok": True, **cached[1]})
    enriched = enrich_vehicles(vehicles, stores)
    p_idx = participation_index(participation)
    s_idx = nps_score_index(participation)
    decorated = [apply_participation(v, participation, index=p_idx, scores=s_idx) for v in enriched]
    schema = build_rules_schema(decorated, stores, delivery_headers=headers, dataset=ds)
    _SCHEMA_CACHE[ds_id] = (cache_key, schema)
    return jsonify({"ok": True, **schema})


@app.get("/api/rules")
def api_rules_list():
    raw_day = (request.args.get("date") or "").strip()[:10]
    day = None
    if raw_day:
        try:
            day = datetime.strptime(raw_day, "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"ok": False, "error": "日期格式应为 YYYY-MM-DD"}), 400
    dataset_id = (request.args.get("dataset_id") or "").strip() or None
    settings = load_settings()
    vehicles = load_vehicles()
    participation = load_survey_participation()
    target = day or beijing_today()
    rules = _rules_with_stats(settings, vehicles, participation, day=target, dataset_id=dataset_id)
    return jsonify({"ok": True, "date": target.isoformat(), "dataset_id": dataset_id or "", "rules": rules})


@app.post("/api/rules")
def api_rules_create():
    body = request.get_json(silent=True) or {}
    ds_id = str(body.get("dataset_id") or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if get_dataset(ds_id) is None:
        return jsonify({"ok": False, "error": "所选数据集不存在"}), 400
    try:
        rule, rules = create_rule(body)
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "rule": rule, "rules": rules}), 201


@app.put("/api/rules/<rule_id>")
def api_rules_update(rule_id: str):
    body = request.get_json(silent=True) or {}
    ds_id = str(body.get("dataset_id") or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if get_dataset(ds_id) is None:
        return jsonify({"ok": False, "error": "所选数据集不存在"}), 400
    try:
        rule, rules = update_rule(rule_id, body)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "rule": rule, "rules": rules})


@app.delete("/api/rules/<rule_id>")
def api_rules_delete(rule_id: str):
    try:
        rules = delete_rule(rule_id)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "rules": rules})


@app.post("/api/rules/<rule_id>/toggle")
def api_rules_toggle(rule_id: str):
    body = request.get_json(silent=True) or {}
    enabled = body.get("enabled") if "enabled" in body else None
    try:
        rule, rules = toggle_rule(rule_id, enabled=enabled)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "rule": rule, "rules": rules})


@app.post("/api/rules/<rule_id>/duplicate")
def api_rules_duplicate(rule_id: str):
    try:
        rule, rules = duplicate_rule(rule_id)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "rule": rule, "rules": rules}), 201


@app.post("/api/rules/preview")
def api_rules_preview():
    body = request.get_json(silent=True) or {}
    rule_payload = body.get("rule") if isinstance(body.get("rule"), dict) else body
    raw_date = body.get("date")
    limit = body.get("limit", 20)
    ds_id = str(rule_payload.get("dataset_id") or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if get_dataset(ds_id) is None:
        return jsonify({"ok": False, "error": "所选数据集不存在"}), 400
    try:
        result = preview_rule(
            rule_payload,
            day=raw_date,
            limit=limit,
            vehicles=_vehicles_for_app(ds_id),
            participation=load_survey_participation(),
        )
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify(result)


@app.get("/api/unmatched")
def api_unmatched():
    """指定数据集（默认车辆交付明细）中未匹配到门店清单的车辆及按店代码汇总。支持可选 ?limit=N 截断明细行。"""
    raw_limit = (request.args.get("limit") or "").strip()
    limit: int | None = None
    if raw_limit:
        try:
            limit = max(1, int(raw_limit))
        except ValueError:
            return jsonify({"ok": False, "error": "查询条数限制应为正整数"}), 400
    ds_id = (request.args.get("dataset_id") or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if get_dataset(ds_id) is None:
        return jsonify({"ok": False, "error": "未找到所选数据集"}), 404
    items: list[dict] = []
    groups: dict[str, dict] = {}
    total_count = 0
    for enriched in enrich_vehicles(_vehicles_for_app(ds_id)):
        if not enriched.get("unmatched"):
            continue
        total_count += 1
        code = str(enriched.get("store_code") or "").strip()
        store_name = str(enriched.get("store") or "").strip()
        if limit is None or len(items) < limit:
            items.append(
                {
                    "vin": mask_vin(enriched.get("vin")),
                    "store_code": code,
                    "store": store_name,
                    "store_name": store_name,
                    "delivery_date": enriched.get("delivery_date") or "",
                    "due_date": enriched.get("due_date") or "",
                }
            )
        key = code.upper()
        group = groups.setdefault(
            key, {"store_code": code, "store_name": store_name, "count": 0}
        )
        group["count"] += 1
        if not group["store_name"] and store_name:
            group["store_name"] = store_name
    grouped = sorted(groups.values(), key=lambda item: (-item["count"], item["store_code"]))
    counts = {item["store_code"]: item["count"] for item in grouped}
    return jsonify(
        {
            "ok": True,
            "dataset_id": ds_id,
            "count": total_count,
            "shown": len(items),
            "truncated": len(items) < total_count,
            "items": items,
            "by_store_code": counts,
            "counts_by_store_code": counts,
            "counts": counts,
            "groups": grouped,
        }
    )


@app.post("/api/upload")
def api_upload():
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"ok": False, "error": "请选择 Excel 文件"}), 400
    name = secure_filename(upload.filename)
    if not name.lower().endswith(".xlsx"):
        return jsonify({"ok": False, "error": "只接受 .xlsx"}), 400
    dest = UPLOAD_DIR / f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{name}"
    upload.save(dest)
    try:
        result = import_excel(dest)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, **result, "path": dest.name})


DUAL_UPLOAD_FIELDS = (
    ("relation", "① 客户车辆关系（DMS 导出数据）"),
    ("delivery", "② 车辆交付明细（数据门户导出数据）"),
)


def _safe_upload_name(filename: str) -> str:
    """保留中文的文件名清洗：只取 basename，去掉路径/控制字符等危险字符。"""
    base = Path(filename.replace("\\", "/")).name
    base = re.sub(r'[\\/:*?"<>|\r\n\t\x00]', "_", base).strip(" .")
    return base


def _save_uploaded_xlsx(field: str, label: str, stamp: str) -> tuple[Path, str]:
    upload = request.files.get(field)
    if not upload or not upload.filename:
        raise ValueError(f"请上传 {label} 的 Excel 文件（.xlsx）")
    name = _safe_upload_name(upload.filename)
    if not name.lower().endswith(".xlsx"):
        raise ValueError(f"{label} 只接受 .xlsx 文件")
    dest = UPLOAD_DIR / f"{stamp}_{name}"
    upload.save(dest)
    return dest, name


def _resolve_upload_token(token: str) -> Path | None:
    clean = _safe_upload_name(token or "")
    if not clean or not clean.lower().endswith(".xlsx"):
        return None
    candidate = (UPLOAD_DIR / clean).resolve()
    upload_root = UPLOAD_DIR.resolve()
    if candidate.parent != upload_root or not candidate.is_file():
        return None
    return candidate


def _truthy_form(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


@app.get("/api/datasets")
def api_datasets_list():
    return jsonify(
        {
            "ok": True,
            "default_dataset_id": DEFAULT_DATASET_ID,
            "datasets": _datasets_with_rule_counts(),
            "relation_cache": latest_relation_meta(),
        }
    )


@app.post("/api/datasets/inspect")
def api_datasets_inspect():
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    reuse_rel = _truthy_form(request.form.get("reuse_relation"))
    sheet_name = (request.form.get("sheet_name") or "").strip() or None
    vin_col = (request.form.get("vin_column") or "").strip() or None
    raw_date_col = request.form.get("default_date_column")
    date_col = raw_date_col.strip() if raw_date_col is not None else None
    dedupe_mode = (request.form.get("dedupe_mode") or "vin").strip() or "vin"
    key_col = (request.form.get("record_key_column") or "").strip() or None

    try:
        temp_custom_token = (request.form.get("temp_custom") or "").strip()
        if request.files.get("custom") and request.files["custom"].filename:
            custom_dest, custom_name = _save_uploaded_xlsx("custom", "② 自定义数据表", stamp)
        elif temp_custom_token:
            custom_dest = _resolve_upload_token(temp_custom_token)
            if custom_dest is None:
                return jsonify({"ok": False, "error": "预检缓存文件已失效，请重新上传自定义数据表"}), 400
            custom_name = (request.form.get("custom_name") or "").strip() or custom_dest.name
        else:
            return jsonify({"ok": False, "error": "请上传 ② 自定义数据表的 Excel 文件（.xlsx）"}), 400

        rel_dest: Path | None = None
        rel_name = ""
        temp_rel_token = (request.form.get("temp_relation") or "").strip()
        if not reuse_rel:
            if request.files.get("relation") and request.files["relation"].filename:
                rel_dest, rel_name = _save_uploaded_xlsx("relation", "① 客户车辆关系（DMS 导出数据）", stamp)
            elif temp_rel_token:
                rel_dest = _resolve_upload_token(temp_rel_token)
                if rel_dest is None:
                    return jsonify({"ok": False, "error": "客户车辆关系缓存文件已失效，请重新上传"}), 400
                rel_name = (request.form.get("relation_name") or "").strip() or rel_dest.name

        result = inspect_dataset_upload(
            custom_path=custom_dest,
            relation_path=rel_dest,
            reuse_relation=reuse_rel,
            sheet_name=sheet_name,
            vin_column=vin_col,
            default_date_column=date_col,
            dedupe_mode=dedupe_mode,
            record_key_column=key_col,
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400

    return jsonify(
        {
            "ok": True,
            **result,
            "temp_custom": custom_dest.name,
            "custom_name": custom_name,
            "temp_relation": rel_dest.name if rel_dest is not None else "",
            "relation_name": rel_name,
            "reuse_relation": reuse_rel,
        }
    )


@app.post("/api/datasets")
def api_datasets_create():
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    is_json = request.is_json
    data = (request.get_json(silent=True) or {}) if is_json else request.form

    name = str(data.get("name") or "").strip()
    description = str(data.get("description") or "").strip()
    reuse_rel = bool(data.get("reuse_relation")) if is_json else _truthy_form(data.get("reuse_relation"))
    sheet_name = str(data.get("sheet_name") or "").strip() or None
    vin_col = str(data.get("vin_column") or "").strip() or None
    raw_date = data.get("default_date_column")
    date_col = str(raw_date).strip() if raw_date is not None else None
    dedupe_mode = str(data.get("dedupe_mode") or "vin").strip() or "vin"
    key_col = str(data.get("record_key_column") or "").strip()

    try:
        if not is_json and request.files.get("custom") and request.files["custom"].filename:
            custom_dest, custom_name = _save_uploaded_xlsx("custom", "② 自定义数据表", stamp)
        else:
            custom_dest = _resolve_upload_token(str(data.get("temp_custom") or ""))
            if custom_dest is None:
                return jsonify({"ok": False, "error": "请先上传 ② 自定义数据表并完成预检"}), 400
            custom_name = str(data.get("custom_name") or "").strip() or custom_dest.name

        rel_dest: Path | None = None
        rel_name = ""
        if not reuse_rel:
            if not is_json and request.files.get("relation") and request.files["relation"].filename:
                rel_dest, rel_name = _save_uploaded_xlsx("relation", "① 客户车辆关系（DMS 导出数据）", stamp)
            else:
                rel_dest = _resolve_upload_token(str(data.get("temp_relation") or ""))
                if rel_dest is None:
                    return jsonify({"ok": False, "error": "请上传 ① 客户车辆关系或勾选复用最近一次文件"}), 400
                rel_name = str(data.get("relation_name") or "").strip() or rel_dest.name

        created = create_dataset(
            name=name,
            description=description,
            custom_path=custom_dest,
            custom_display_name=custom_name,
            relation_path=rel_dest,
            relation_display_name=rel_name,
            reuse_relation=reuse_rel,
            sheet_name=sheet_name,
            vin_column=vin_col,
            default_date_column=date_col,
            dedupe_mode=dedupe_mode,
            record_key_column=key_col,
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400

    _SCHEMA_CACHE.clear()
    return jsonify(
        {
            "ok": True,
            **created,
            "datasets": _datasets_with_rule_counts(),
            "relation_cache": latest_relation_meta(),
        }
    ), 201


@app.get("/api/datasets/<dataset_id>")
def api_datasets_detail(dataset_id: str):
    ds = next((d for d in _datasets_with_rule_counts() if d["id"] == dataset_id), None)
    if ds is None:
        return jsonify({"ok": False, "error": f"未找到数据集: {dataset_id}"}), 404
    return jsonify({"ok": True, "dataset": ds})


@app.put("/api/datasets/<dataset_id>")
def api_datasets_update(dataset_id: str):
    body = request.get_json(silent=True) or {}
    try:
        ds = update_dataset_meta(dataset_id, body)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    _SCHEMA_CACHE.pop(dataset_id, None)
    return jsonify({"ok": True, "dataset": ds, "datasets": _datasets_with_rule_counts()})


@app.delete("/api/datasets/<dataset_id>")
def api_datasets_delete(dataset_id: str):
    try:
        delete_dataset(dataset_id)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    _SCHEMA_CACHE.pop(dataset_id, None)
    return jsonify({"ok": True, "datasets": _datasets_with_rule_counts()})


@app.post("/api/datasets/<dataset_id>/import")
def api_datasets_import(dataset_id: str):
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    reuse_rel = _truthy_form(request.form.get("reuse_relation"))
    expand_tpl = _truthy_form(request.form.get("expand_template"))
    try:
        custom_field = "custom" if request.files.get("custom") else "delivery"
        custom_dest, custom_name = _save_uploaded_xlsx(custom_field, "② 自定义数据表", stamp)
        rel_dest: Path | None = None
        rel_name = ""
        if not reuse_rel:
            rel_dest, rel_name = _save_uploaded_xlsx("relation", "① 客户车辆关系（DMS 导出数据）", stamp)
        result = import_into_dataset(
            dataset_id,
            custom_path=custom_dest,
            custom_display_name=custom_name,
            relation_path=rel_dest,
            relation_display_name=rel_name,
            reuse_relation=reuse_rel,
            expand_template=expand_tpl,
        )
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400
    _SCHEMA_CACHE.pop(dataset_id, None)
    return jsonify(
        {
            "ok": True,
            **result,
            "datasets": _datasets_with_rule_counts(),
            "relation_cache": latest_relation_meta(),
        }
    )


@app.post("/api/datasets/<dataset_id>/expand-template")
def api_datasets_expand_template(dataset_id: str):
    try:
        result = expand_dataset_template_from_last_upload(dataset_id)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400
    _SCHEMA_CACHE.pop(dataset_id, None)
    return jsonify(
        {
            "ok": True,
            **result,
            "datasets": _datasets_with_rule_counts(),
        }
    )


@app.get("/api/datasets/<dataset_id>/template.xlsx")
def api_datasets_template_download(dataset_id: str):
    try:
        blob, filename = export_template_xlsx(dataset_id)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    encoded = quote(filename)
    return Response(
        blob,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename=\"template.xlsx\"; filename*=UTF-8''{encoded}",
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/upload-dual")
def api_upload_dual():
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    uploads: dict[str, object] = {}
    for field, label in DUAL_UPLOAD_FIELDS:
        upload = request.files.get(field)
        if not upload or not upload.filename:
            return jsonify({"ok": False, "error": f"请上传 {label} 的 Excel 文件（.xlsx）"}), 400
        name = _safe_upload_name(upload.filename)
        if not name.lower().endswith(".xlsx"):
            return jsonify({"ok": False, "error": f"{label} 只接受 .xlsx 文件"}), 400
        uploads[field] = (upload, name)
    dests: dict[str, Path] = {}
    orig_names: dict[str, str] = {}
    for field, (upload, name) in uploads.items():
        dest = UPLOAD_DIR / f"{stamp}_{name}"
        upload.save(dest)
        dests[field] = dest
        orig_names[field] = name
    try:
        result = import_dual(dests["relation"], dests["delivery"])
        try:
            rel_parsed = parse_relation_file(dests["relation"])
            save_latest_relation(
                rel_parsed["records"],
                source_name=orig_names["relation"],
                duplicates=int(rel_parsed.get("duplicates") or 0),
                upload_file=dests["relation"].name,
            )
            sync_default_dataset_from_vehicles(
                stats=result.get("stats"),
                relation_source=orig_names["relation"],
                custom_source=orig_names["delivery"],
                relation_upload=dests["relation"].name,
                custom_upload=dests["delivery"].name,
            )
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400
    _SCHEMA_CACHE.pop(DEFAULT_DATASET_ID, None)
    return jsonify(
        {
            "ok": True,
            "stats": result["stats"],
            "meta": vehicles_meta(),
            "paths": {field: dest.name for field, dest in dests.items()},
        }
    )


@app.post("/api/sync")
def api_sync():
    try:
        result = sync_all()
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400
    try:
        participation = sync_survey_participation()
    except Exception as exc:  # noqa: BLE001
        return jsonify(
            {
                **result,
                "ok": False,
                "error": f"门店同步完成，参与调研同步失败：{exc}",
                "survey_participation": participation_summary(
                    load_survey_participation(), load_vehicles()
                ),
            }
        ), 400
    return jsonify(
        {
            **result,
            "survey_participation": participation_summary(participation, load_vehicles()),
        }
    )


@app.get("/api/settings")
def api_settings_get():
    settings = load_settings()
    return jsonify({"ok": True, "settings": settings, "feishu_todo": get_todo_config(settings)})


@app.post("/api/settings")
def api_settings():
    body = request.get_json(silent=True) or {}
    try:
        settings = save_settings(body)
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "settings": settings, "feishu_todo": get_todo_config(settings)})


@app.post("/api/run")
def api_run():
    body = request.get_json(silent=True) or {}
    rule_id = (body.get("rule_id") or "").strip() or None
    dataset_id = (body.get("dataset_id") or "").strip() or None
    try:
        result = run_reminders(
            day=body.get("date"),
            dry_run=bool(body.get("dry_run")),
            force=bool(body.get("force")),
            rule_id=rule_id,
            dataset_id=dataset_id,
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify(result)


@app.post("/api/scheduler/start")
def api_scheduler_start():
    try:
        start_scheduler()
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "scheduler": scheduler_status()})


@app.post("/api/scheduler/stop")
def api_scheduler_stop():
    stop_scheduler()
    return jsonify({"ok": True, "scheduler": scheduler_status()})


@app.get("/api/logs")
def api_logs():
    return jsonify({"ok": True, "items": recent_logs()})


# --- HeroClaw 统一通知管理（/notifications） ---
try:
    from flask import g as _flask_g
    from mhero_auth.heroclaw import NotifyConfigStore as _HcNotifyStore
    from mhero_auth.notify_ui import register_flask_notify_routes as _hc_register_routes

    def _sync_nss_todo_from_notify(rules: list[dict]) -> None:
        try:
            flags = _nss_notify_store.derive_todo_flags("delivery_offset_due")
            cfg = load_settings()
            cfg["feishu_todo"] = flags
            save_settings(cfg)
        except Exception:  # noqa: BLE001
            pass

    _nss_notify_store = _HcNotifyStore(
        "nss",
        Path(os.getenv("NSS_NOTIFY_RULES_FILE") or (ROOT / "data" / "heroclaw_notify_rules.json")),
        on_change=_sync_nss_todo_from_notify,
    )

    def _can_edit_nss_notify() -> bool:
        s = getattr(_flask_g, "mhero_session", None)
        if s is not None:
            return getattr(s, "role", "") == "admin" or bool(getattr(s, "ga", False))
        mode = os.getenv("MHERO_AUTH_NSS", os.getenv("MHERO_AUTH", "off")).strip().lower()
        return mode in ("", "0", "off", "false")

    def _nss_actor() -> str:
        s = getattr(_flask_g, "mhero_session", None)
        return (getattr(s, "dn", "") or getattr(s, "name", "") or "管理员") if s else "管理员"

    _hc_register_routes(
        app,
        _nss_notify_store,
        render_page=lambda panel_html: render_template("notifications.html", notify_panel_html=panel_html),
        can_edit_fn=_can_edit_nss_notify,
        actor_fn=_nss_actor,
    )
except Exception:  # noqa: BLE001
    _nss_notify_store = None


def _bootstrap() -> None:
    if not load_vehicles():
        seed = find_seed_excel()
        if seed:
            try:
                import_excel(seed)
                print(f"[nss] 已导入种子档案 {seed.name}")
            except Exception as exc:  # noqa: BLE001
                print(f"[nss] 种子档案导入失败: {exc}")
    if load_settings().get("scheduler_enabled"):
        start_scheduler()
        print("[nss] 定时已启动（00:00 同步 / 09:00 提醒）")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("CONSOLE_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("CONSOLE_PORT", "9005")))
    args = parser.parse_args()
    _bootstrap()
    print(f"NSS 问卷提醒控制台 http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
