#!/usr/bin/env python3
"""NSS 问卷提醒控制台。"""

from __future__ import annotations

import argparse
from datetime import datetime
import io
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import quote

from dotenv import load_dotenv
from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, send_from_directory
from werkzeug.utils import secure_filename

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from nss.bitable import load_stores, load_supervisors, load_sync_state, sync_all  # noqa: E402
from nss.cohorts import (  # noqa: E402
    DEFAULT_COHORT_ID,
    build_store_cross_links,
    cohort_name_map,
    enrich_records_entity_links,
    get_user_cohort,
    infer_cohort_entity_type,
    list_user_cohorts,
    load_cohort_headers,
    load_cohort_vehicles,
    lookup_store_detail,
    owner_profile_url,
    resolve_groups_manage_url,
    store_profile_url,
    sync_default_delivery_to_groups,
    vehicle_profile_url,
)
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
    save_latest_relation,
    sync_default_dataset_from_vehicles,
    update_dataset_meta,
)
from nss.matching import enrich_vehicles, resolve_store_association, store_groups_signature  # noqa: E402
from nss.national_recipients import (  # noqa: E402
    delete_national_recipient,
    list_national_recipients,
    list_staff_directory_for_ui,
    lookup_staff_member,
    resolve_display_name,
    toggle_national_recipient,
    upsert_national_recipient,
)
from nss.notify_store import (  # noqa: E402
    build_unified_notifications_payload,
    delete_or_reset_unified_rule,
    duplicate_unified_rule,
    effective_unified_reminder_rules,
    get_unified_weekly_rule,
    list_all_unified_rules_with_stats,
    list_audit_logs,
    sync_unified_config_to_heroclaw,
    test_send_unified_rule,
    toggle_unified_rule,
    upsert_unified_rule,
)
from nss.paths import UPLOAD_DIR, WEEKLY_REPORT_DIR, ensure_dirs  # noqa: E402
from nss.privacy import (  # noqa: E402
    has_potential_sensitive_digits,
    mask_phone,
    mask_sensitive_obj,
    sanitize_rule_for_ui,
    sanitize_settings_for_ui,
    sanitize_vehicle_record,
    strip_staff_recipient_phones,
)
from nss.reminder import (  # noqa: E402
    evaluate_due_items,
    load_sent,
    preview_rule,
    recent_logs,
    run_reminders,
    sent_today_count,
)
from nss.rules import (  # noqa: E402
    build_rules_schema,
    describe_rule_conditions,
    normalize_mobile_phone,
)
from nss.scheduler import scheduler_status, start_scheduler, stop_scheduler  # noqa: E402
from nss.settings import (  # noqa: E402
    get_todo_config,
    load_settings,
    save_settings,
)
from nss.survey_participation import (  # noqa: E402
    apply_participation,
    import_survey_participation_file,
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
app.jinja_env.globals["ds_feedback"] = lambda: _ds("feedback.js")


# --- 品牌静态资源（logo / favicon，design-system/sync.sh 同步到 ds/brand/）---
@app.get("/ds/brand/<path:name>")
def ds_brand(name: str):
    return send_from_directory(str(ROOT / "ds" / "brand"), name)


# --- m-hero SSO (Casdoor): inert unless MHERO_AUTH[_NSS]=audit|on is set ---
from mhero_auth.flask_adapter import init_app as _mhero_auth_init  # noqa: E402

_NSS_ADMIN_PATHS = [
    "/rules",
    "/rules/*",
    "/notifications",
    "/notifications/*",
    "/api/rules",
    "/api/rules/*",
    "/api/notifications/*",
    "/api/national-recipients",
    "/api/national-recipients/*",
    "/api/settings",
    "/api/datasets",
    "/api/datasets/*",
]
_NSS_USER_GET_PATHS = [
    "/",
    "/api/status",
    "/api/logs",
    "/stores/*",
    "/api/stores/*",
]

_mhero_auth_init(
    app,
    "nss",
    default_mode="off",
    public_get_paths=["/ds/brand/*"],
    admin_paths=_NSS_ADMIN_PATHS,
    user_get_paths=_NSS_USER_GET_PATHS,
    userbar=True,
)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024
_nss_notify_store = None


@app.before_request
def _enrich_session_display_name() -> None:
    """若登录会话 display 为手机号/占位符，按人员目录静默反查为真实姓名，确保顶栏与页面全程只展示用户姓名。"""
    sync_unified_config_to_heroclaw()
    import dataclasses
    from nss.national_recipients import is_placeholder_or_phone_name

    s = getattr(g, "mhero_session", None)
    if s is None or getattr(s, "via", "") == "auth-off":
        return
    disp = str(getattr(s, "display", "") or "").strip()
    if disp and not is_placeholder_or_phone_name(disp):
        return
    resolved = resolve_display_name(disp or getattr(s, "name", ""), phone=_nss_operator_phone(), fallback="")
    if not resolved:
        return
    try:
        g.mhero_session = dataclasses.replace(s, display=resolved)
    except Exception:  # noqa: BLE001
        try:
            s.display = resolved
        except Exception:  # noqa: BLE001
            pass

try:
    from mhero_auth.heroclaw import safe_json_for_subfilter as _raw_subfilter_json
    from mhero_auth.notify_ui import resolve_heroclaw_console_url as _resolve_hc_url
except ImportError:  # pragma: no cover
    def _raw_subfilter_json(data: Any) -> str:
        return json.dumps(data, ensure_ascii=False).replace("/", "\\/")

    def _resolve_hc_url(host_header: str, system_id: str = "") -> str:
        return f"http://127.0.0.1:9017/logs?system={system_id}" if system_id else "http://127.0.0.1:9017/"


def _safe_subfilter_json(data: Any) -> str:
    return _raw_subfilter_json(mask_sensitive_obj(data, skip_keys=("csrf_token",)))


def _safe_json_response(payload: dict[str, Any], status: int = 200) -> Response:
    return Response(_safe_subfilter_json(payload), status=status, mimetype="application/json")


@app.after_request
def _enforce_json_privacy_response(response: Response) -> Response:
    """全出口兜底：拦截任何 JSON API 响应中的 11 位手机号与 18 位身份证号，保留其余全部业务数据原样。"""
    if response.mimetype == "application/json" and not response.direct_passthrough:
        raw_text = response.get_data(as_text=True)
        if has_potential_sensitive_digits(raw_text):
            try:
                parsed = json.loads(raw_text)
                cleaned = mask_sensitive_obj(parsed, skip_keys=("csrf_token",))
                response.set_data(json.dumps(cleaned, ensure_ascii=False))
            except ValueError:
                pass
    return response


def _effective_nss_role() -> str:
    s = getattr(g, "mhero_session", None)
    if s is not None and getattr(s, "via", "") != "auth-off":
        if bool(getattr(s, "ga", False)) or getattr(s, "role", "") == "admin":
            return "admin"
        r = str(getattr(s, "role", "") or "user").strip().lower()
        return r if r in ("admin", "readonly_admin", "supervisor", "store", "user") else "user"
    dev_role = os.getenv("NSS_DEV_ROLE", "").strip().lower()
    if dev_role in ("admin", "readonly_admin", "supervisor", "store", "user"):
        return dev_role
    if dev_role in ("viewer", "readonly"):
        return "readonly_admin"
    mode = os.getenv("MHERO_AUTH_NSS", os.getenv("MHERO_AUTH", "off")).strip().lower()
    if mode in ("", "0", "off", "false", "audit"):
        return "admin"
    return "user"


def _can_edit_nss() -> bool:
    return _effective_nss_role() == "admin"


def _can_view_config_nss() -> bool:
    return _effective_nss_role() in ("admin", "readonly_admin")


def _can_view_details_nss() -> bool:
    return _effective_nss_role() in ("admin", "readonly_admin", "supervisor", "store")


def _can_view_weekly_reports_nss() -> bool:
    return _effective_nss_role() in ("admin", "readonly_admin", "supervisor", "store")


def _can_access_groups_nss() -> bool:
    role = _effective_nss_role()
    if role in ("store", "user"):
        return False
    s = getattr(g, "mhero_session", None)
    if s is not None and getattr(s, "via", "") == "session" and not getattr(s, "ga", False) and not getattr(s, "gr", False):
        apps = tuple(getattr(s, "apps", ()) or ())
        if apps and "groups" not in apps:
            return False
    return True


def _effective_store_codes() -> tuple[str, ...]:
    s = getattr(g, "mhero_session", None)
    if s is not None and getattr(s, "via", "") != "auth-off":
        raw = getattr(s, "store_codes", ()) or ()
        return tuple(dict.fromkeys(str(c).strip().upper() for c in raw if str(c).strip()))
    if _effective_nss_role() == "store":
        raw_env = os.getenv("NSS_DEV_STORES", "")
        return tuple(dict.fromkeys(c.strip().upper() for c in raw_env.split(",") if c.strip()))
    return ()


def _effective_store_names() -> tuple[str, ...]:
    s = getattr(g, "mhero_session", None)
    if s is not None and getattr(s, "via", "") != "auth-off":
        names = tuple(str(n).strip() for n in (getattr(s, "store_names", ()) or ()) if str(n).strip())
        if names:
            return names
    codes = set(_effective_store_codes())
    if not codes:
        return ()
    by_code = {str(st.get("code") or "").strip().upper(): str(st.get("name") or "").strip() for st in load_stores()}
    return tuple(by_code.get(c) or c for c in _effective_store_codes())


def _canonical_code_for_record(raw_code: Any = "", raw_name: Any = "", matched_code: Any = "") -> str:
    mc = str(matched_code or "").strip().upper()
    if mc:
        return mc
    rc = str(raw_code or "").strip()
    rn = str(raw_name or "").strip()
    res = resolve_store_association(rc, rn)
    if isinstance(res, dict) and res.get("status") == "mapped" and res.get("code"):
        return str(res["code"]).strip().upper()
    if rn:
        res_name = resolve_store_association("", rn)
        if isinstance(res_name, dict) and res_name.get("status") == "mapped" and res_name.get("code"):
            return str(res_name["code"]).strip().upper()
    rc_u = rc.upper()
    for st in load_stores():
        sc_u = str(st.get("code") or "").strip().upper()
        if rc_u and sc_u == rc_u:
            return sc_u
        if rn and (str(st.get("name") or "").strip() == rn or rn in (st.get("aliases") or [])):
            return sc_u
    return rc_u


def _store_scope_allows(raw_code: Any = "", raw_name: Any = "", matched_code: Any = "", *, unmatched: bool = False) -> bool:
    if _effective_nss_role() != "store":
        return True
    allowed = set(_effective_store_codes())
    if not allowed:
        return False
    s = getattr(g, "mhero_session", None)
    for candidate in (matched_code, raw_code, raw_name):
        cand_s = str(candidate or "").strip()
        if not cand_s:
            continue
        if s is not None and hasattr(s, "can_read_store") and getattr(s, "via", "") != "auth-off":
            if s.can_read_store(cand_s):
                return True
    canon = _canonical_code_for_record(raw_code, raw_name, "" if unmatched else matched_code)
    return bool(canon and canon in allowed)


def _wants_json_error() -> bool:
    accept = (request.headers.get("Accept") or "").lower()
    return (
        request.path.startswith("/api/")
        or ("application/json" in accept and "text/html" not in accept.split(",")[0])
        or (request.headers.get("X-Requested-With") or "").lower() == "xmlhttprequest"
    )


def _deny_nss_access(message: str = "当前账号无权访问该资源") -> Response:
    if _wants_json_error():
        return _safe_json_response({"ok": False, "error": message}, 403)
    html = (
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='UTF-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>无访问权限 · NSS 问卷提醒</title>"
        f"<style>{_ds('antd-lite.css')}</style></head><body>"
        "<main class='container'><div class='ant-card' style='max-width:560px;margin:48px auto'>"
        "<div class='ant-card-body' style='padding:32px 24px;text-align:center'>"
        "<h1 style='font-size:18px;margin:0 0 8px;line-height:1.4'>当前账号无权访问该页面</h1>"
        f"<p style='color:var(--color-text-secondary,#64748b);margin:0 0 20px;font-size:13.5px;line-height:1.55'>{message}</p>"
        "<a class='ant-btn ant-btn-primary' href='/'>返回概览首页</a>"
        "</div></div></main></body></html>"
    )
    resp = Response(html, status=403, mimetype="text/html; charset=utf-8")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.before_request
def _enforce_nss_five_role_rbac() -> Response | None:
    path = request.path or "/"
    if path.startswith("/_auth/") or path.startswith("/ds/brand/"):
        return None
    role = _effective_nss_role()
    method = (request.method or "GET").upper()

    # 1. 所有非安全写操作仅允许超级管理员 admin
    if method not in ("GET", "HEAD", "OPTIONS"):
        if role != "admin":
            return _deny_nss_access("当前账号为只读权限，无权执行修改或发送操作")
        return None

    # 2. 全局配置与规则/通知管理路由仅允许 admin 与 readonly_admin（只读浏览）
    if (
        path == "/rules"
        or path.startswith("/rules/")
        or path == "/notifications"
        or path.startswith("/notifications/")
        or path == "/api/rules"
        or path.startswith("/api/rules/")
        or path.startswith("/api/notifications/")
        or path == "/api/national-recipients"
        or path.startswith("/api/national-recipients/")
        or path == "/api/settings"
        or path == "/api/datasets"
        or path.startswith("/api/datasets/")
    ):
        if not _can_view_config_nss():
            return _deny_nss_access("当前角色无权访问全局提醒规则与通知配置")
        return None

    if path == "/cohorts/manage":
        if not _can_access_groups_nss():
            return _deny_nss_access("当前角色无权访问门店与用户分群管理")
        return None

    # 3. 普通用户 user 仅可查看汇总概览（/、/api/status、/api/logs 及单店汇总头），严禁访问或导出单车/单客明细
    if role == "user":
        if (
            path == "/data"
            or path == "/api/due"
            or path == "/api/cohorts"
            or path.startswith("/api/cohorts/")
            or path == "/api/unmatched"
            or path == "/weekly-reports"
            or path.startswith("/weekly-reports/")
        ):
            return _deny_nss_access("当前账号仅开放汇总统计权限，无权查看或导出单车及单客明细")

    # 4. 门店角色 store 访问单店页或单店 API 时严格校验 s.store_codes
    if role == "store" and (path.startswith("/stores/") or path.startswith("/api/stores/")):
        seg = path.split("/stores/", 1)[1].strip("/")
        if not seg or not _store_scope_allows(seg, seg):
            return _deny_nss_access("当前门店账号仅允许查看已绑定本店的回访数据")
    return None


@app.context_processor
def _inject_nss_rbac_context() -> dict[str, Any]:
    role = _effective_nss_role()
    store_codes = _effective_store_codes()
    return {
        "nss_role": role,
        "can_edit": _can_edit_nss(),
        "can_view_config": _can_view_config_nss(),
        "can_view_details": _can_view_details_nss(),
        "can_view_weekly": _can_view_weekly_reports_nss(),
        "can_access_groups": _can_access_groups_nss(),
        "nss_store_codes": store_codes,
        "nss_store_names": _effective_store_names(),
        "nss_store_unbound": role == "store" and len(store_codes) == 0,
    }


def _nss_actor() -> str:
    s = getattr(g, "mhero_session", None)
    if s is not None and getattr(s, "via", "") != "auth-off":
        raw_disp = (
            getattr(s, "display", "")
            or getattr(s, "dn", "")
            or getattr(s, "name", "")
            or ""
        )
        raw_ph = _nss_operator_phone()
        return resolve_display_name(raw_disp, phone=raw_ph, fallback="管理员")
    return resolve_display_name(os.getenv("NSS_DEV_USER", "管理员"), fallback="管理员")


def _nss_operator_phone() -> str:
    s = getattr(g, "mhero_session", None)
    if s is not None:
        for attr in ("phone", "mobile", "sub", "name"):
            cand = normalize_mobile_phone(getattr(s, attr, "") or "")
            if len(cand) == 11 and cand.startswith("1"):
                return cand
    return normalize_mobile_phone(os.getenv("NSS_TEST_DEFAULT_PHONE", ""))


def _nss_operator_identity() -> tuple[str, str, str]:
    actor_name = _nss_actor()
    ph = _nss_operator_phone()
    hit = lookup_staff_member(name=actor_name, phone=ph)
    oid = str((hit or {}).get("open_id") or "").strip()
    return actor_name, oid, ph


def _directory_rows() -> list[dict]:
    is_store = _effective_nss_role() == "store"
    rows = []
    for store in load_stores():
        code_str = store.get("code") or ""
        name_str = store.get("name") or ""
        if is_store and not _store_scope_allows(code_str, name_str):
            continue
        managers = store.get("managers") or []
        supervisors = store.get("supervisors") or []
        manager = managers[0] if managers else {}
        supervisor = supervisors[0] if supervisors else {}
        rows.append({
            "code": code_str,
            "name": name_str,
            "region": store.get("region") or "",
            "supervisor": supervisor.get("name") or "",
            "manager": manager.get("name") or "",
            "manager_ok": bool(manager.get("open_id") or manager.get("phone")),
        })
    rows.sort(key=lambda item: (item["region"], item["code"], item["name"]))
    return rows


_REAL_APP_LOAD_VEHICLES = load_vehicles


def _vehicles_for_app(cohort_id: str | None = None) -> list[dict]:
    cid = str(cohort_id or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID
    if cid == DEFAULT_COHORT_ID and load_vehicles is not _REAL_APP_LOAD_VEHICLES:
        return [sanitize_vehicle_record(v) for v in load_vehicles() if isinstance(v, dict)]
    return load_cohort_vehicles(cid)


def _cohorts_with_rule_counts(settings: dict | None = None, *, prefer_remote: bool = True) -> list[dict]:
    cfg = settings if settings is not None else load_settings()
    rules = effective_unified_reminder_rules(cfg)
    by_cid: dict[str, list[str]] = {}
    for r in rules:
        cid = str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_COHORT_ID)
        by_cid.setdefault(cid, []).append(str(r.get("name") or r.get("id") or ""))
    out: list[dict] = []
    for c in list_user_cohorts(prefer_remote=prefer_remote):
        rnames = by_cid.get(c["id"]) or []
        out.append({**c, "rule_count": len(rnames), "rule_names": rnames})
    return out


def _datasets_with_rule_counts(settings: dict | None = None) -> list[dict]:
    """兼容旧版 /api/datasets 返回结构。"""
    cfg = settings if settings is not None else load_settings()
    rules = effective_unified_reminder_rules(cfg)
    by_ds: dict[str, list[str]] = {}
    for r in rules:
        ds_id = str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID)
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
    rules = effective_unified_reminder_rules(settings)
    if dataset_id:
        rules = [r for r in rules if (r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID) == dataset_id]
    if not rules:
        return []
    target_day = day or beijing_today()
    all_default = all((r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID) == DEFAULT_DATASET_ID for r in rules)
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

    c_names = cohort_name_map()
    enriched_rules: list[dict] = []
    for rule in rules:
        rid = rule["id"]
        r_ds = str(rule.get("cohort_id") or rule.get("dataset_id") or DEFAULT_DATASET_ID)
        bucket = by_rule.get(rid) or []
        require_matched = bool((rule.get("recipients") or {}).get("require_matched_store", True))
        excluded = sum(1 for i in bucket if not i.get("matched"))
        unmatched = sum(1 for i in bucket if i.get("matched") and require_matched and i.get("unmatched"))
        eligible = sum(1 for i in bucket if i.get("matched") and not (require_matched and i.get("unmatched")))
        sent_cnt = sum(1 for i in bucket if i.get("matched") and i.get("already_sent"))
        enriched_rules.append(
            sanitize_rule_for_ui(
                {
                    **rule,
                    "dataset_id": r_ds,
                    "cohort_id": r_ds,
                    "dataset_name": c_names.get(r_ds, r_ds),
                    "cohort_name": c_names.get(r_ds, r_ds),
                    "conditions_summary": describe_rule_conditions(rule),
                    "today_due": len(bucket),
                    "today_matched": eligible + unmatched,
                    "today_eligible": eligible,
                    "today_excluded": excluded,
                    "today_unmatched": unmatched,
                    "today_already_sent": sent_cnt,
                }
            )
        )
    return enriched_rules


def _sent_today_count_scoped() -> int:
    if _effective_nss_role() != "store":
        return sent_today_count()
    allowed = set(_effective_store_codes())
    if not allowed:
        return 0
    today_iso = beijing_today().isoformat()
    cnt = 0
    for item in (load_sent().get("items") or []):
        if not isinstance(item, dict):
            continue
        sent_at = str(item.get("sent_at") or "")
        if not (sent_at.startswith(today_iso) or str(item.get("due_date") or "") == today_iso):
            continue
        if _store_scope_allows(item.get("store_code"), item.get("store")):
            cnt += 1
    return cnt


def _status_payload() -> dict:
    role = _effective_nss_role()
    is_store = role == "store"
    store_codes = _effective_store_codes()
    settings = load_settings()
    cohorts = _cohorts_with_rule_counts(settings, prefer_remote=True)
    default_cohort = next((c for c in cohorts if c["id"] == DEFAULT_COHORT_ID), None)
    raw_vehicles = _vehicles_for_app(DEFAULT_COHORT_ID)
    stores_all = load_stores()
    enriched_vehicles = enrich_vehicles(raw_vehicles, stores_all)

    if is_store:
        scoped_enriched = [
            v
            for v in enriched_vehicles
            if not v.get("unmatched")
            and _store_scope_allows(v.get("store_code"), v.get("store"), v.get("matched_store_code"))
        ]
        vehicles_for_stats = scoped_enriched
        meta = {
            "imported_at": str(
                (default_cohort.get("updated_at") if default_cohort and default_cohort.get("source") == "groups_api" else vehicles_meta().get("imported_at"))
                or ""
            ),
            "source": str((default_cohort or {}).get("name") or vehicles_meta().get("source") or "门店回访底表"),
            "count": len(scoped_enriched),
        }
    else:
        vehicles_for_stats = enriched_vehicles
        if default_cohort and default_cohort.get("source") == "groups_api":
            meta = {
                "imported_at": str(default_cohort.get("updated_at") or ""),
                "source": str(default_cohort.get("name") or "门店与用户分群"),
                "count": len(raw_vehicles) or int(default_cohort.get("record_count") or 0),
            }
        else:
            meta = vehicles_meta()
            if raw_vehicles and not meta.get("count"):
                meta = {**meta, "count": len(raw_vehicles)}

    participation = load_survey_participation()
    p_idx = participation_index(participation)
    today = beijing_today()
    rules = effective_unified_reminder_rules(settings)
    weekly_rule, _ = get_unified_weekly_rule(settings)
    enabled_rules = [r for r in rules if r.get("enabled", True)]
    all_default = all((r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID) == DEFAULT_DATASET_ID for r in enabled_rules)
    _, _, due_raw = evaluate_due_items(
        day=today,
        settings=settings,
        vehicles=raw_vehicles if all_default else None,
        participation=participation,
    )
    if is_store:
        due = [
            v
            for v in due_raw
            if not v.get("unmatched")
            and _store_scope_allows(v.get("store_code"), v.get("store"), v.get("matched_store_code"))
        ]
    else:
        due = due_raw

    due_excluded = sum(1 for v in due if not v.get("matched"))
    due_unmatched = sum(1 for v in due if v.get("matched") and v.get("unmatched"))
    due_eligible = sum(1 for v in due if v.get("matched") and not v.get("unmatched"))
    times = sorted({str((r.get("trigger") or {}).get("time") or "09:00") for r in enabled_rules})
    c_names = {c["id"]: c.get("name") or c["id"] for c in cohorts}
    c_entities = {c["id"]: c.get("entity_type") or infer_cohort_entity_type(c["id"]) for c in cohorts}
    total_notify_rules = len(rules) + 1
    enabled_notify_rules = len(enabled_rules) + (1 if weekly_rule.get("enabled") else 0)

    dir_rows = _directory_rows()
    # 按门店与按区域聚合回访汇总（不含任何单车 VIN / 客户明细，供普通用户 user 与概览汇总表展示）
    veh_cnt_by_store: dict[str, int] = {}
    part_cnt_by_store: dict[str, int] = {}
    for v in vehicles_for_stats:
        if v.get("unmatched"):
            continue
        sc = str(v.get("matched_store_code") or v.get("store_code") or "").strip().upper()
        if not sc:
            continue
        veh_cnt_by_store[sc] = veh_cnt_by_store.get(sc, 0) + 1
        v_vin = str(v.get("vin") or "").strip().upper()
        if v_vin and v_vin in p_idx:
            part_cnt_by_store[sc] = part_cnt_by_store.get(sc, 0) + 1

    due_cnt_by_store: dict[str, int] = {}
    for d_it in due:
        if not d_it.get("matched") or d_it.get("unmatched"):
            continue
        sc = str(d_it.get("matched_store_code") or d_it.get("store_code") or "").strip().upper()
        if sc:
            due_cnt_by_store[sc] = due_cnt_by_store.get(sc, 0) + 1

    store_summary_rows: list[dict[str, Any]] = []
    reg_agg: dict[str, dict[str, Any]] = {}
    for s_row in dir_rows:
        sc = str(s_row.get("code") or "").strip().upper()
        reg = str(s_row.get("region") or "无区域").strip() or "无区域"
        vc = veh_cnt_by_store.get(sc, 0)
        dc = due_cnt_by_store.get(sc, 0)
        pc = part_cnt_by_store.get(sc, 0)
        enriched_s_row = {
            **s_row,
            "vehicle_count": vc,
            "due_today_count": dc,
            "participated_count": pc,
        }
        store_summary_rows.append(enriched_s_row)
        rb = reg_agg.setdefault(
            reg,
            {"region": reg, "store_count": 0, "vehicle_count": 0, "due_today_count": 0, "participated_count": 0},
        )
        rb["store_count"] += 1
        rb["vehicle_count"] += vc
        rb["due_today_count"] += dc
        rb["participated_count"] += pc
    region_summary_rows = sorted(reg_agg.values(), key=lambda r: (-r["vehicle_count"], r["region"]))

    sp_summary = participation_summary(participation, vehicles_for_stats)
    if is_store:
        sp_summary = {
            **sp_summary,
            "cache_vin_count": sp_summary.get("participated_count", 0),
            "unique_vin_count": sp_summary.get("participated_count", 0),
            "aftersales_nps_cache_count": sp_summary.get("aftersales_nps_scored_count", 0),
        }

    visible_cohorts = cohorts
    if is_store:
        allowed_set = set(store_codes)
        visible_cohorts = [
            c
            for c in cohorts
            if (c.get("entity_type") or infer_cohort_entity_type(c["id"])) != "store"
            or not c.get("store_codes")
            or bool(set(c.get("store_codes") or []) & allowed_set)
        ]

    return {
        "now": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "can_edit": _can_edit_nss(),
        "auth_scope": {
            "role": role,
            "can_edit": _can_edit_nss(),
            "can_view_config": _can_view_config_nss(),
            "can_view_details": _can_view_details_nss(),
            "can_view_weekly": _can_view_weekly_reports_nss(),
            "can_access_groups": _can_access_groups_nss(),
            "store_codes": list(store_codes),
            "store_names": list(_effective_store_names()),
            "store_unbound": is_store and len(store_codes) == 0,
        },
        "vehicles": meta,
        "store_count": len(dir_rows),
        "supervisor_count": len({r["supervisor"] for r in dir_rows if r.get("supervisor")}) if is_store else len(load_supervisors()),
        "stores": store_summary_rows,
        "region_summary": region_summary_rows,
        "sync": load_sync_state(),
        "survey_participation": sp_summary,
        "due_today": len(due),
        "due_matched_today": due_eligible + due_unmatched,
        "due_eligible_today": due_eligible,
        "due_unmatched": due_unmatched,
        "due_excluded": due_excluded,
        "sent_today": _sent_today_count_scoped(),
        "next_due_date": (
            next_due_date(settings=settings, vehicles=vehicles_for_stats)
            if is_store
            else next_due_date(settings=settings, vehicles=raw_vehicles if all_default else None)
        ),
        "settings": sanitize_settings_for_ui(settings) if _can_view_config_nss() else {},
        "groups_manage_path": "/cohorts/manage?target=/segments/cohorts",
        "groups_display_path": "/segments/cohorts",
        "cohorts": [
            {
                "id": c["id"],
                "name": c["name"],
                "entity_type": (et := (c.get("entity_type") or infer_cohort_entity_type(c["id"]))),
                "entity_label": c.get("entity_label") or ("人" if et == "person" else ("门店" if et == "store" else "车")),
                "id_field": c.get("id_field") or ("owner_id" if et == "person" else ("store_code" if et == "store" else "vin")),
                "id_label": c.get("id_label") or ("客户编号" if et == "person" else ("门店编码" if et == "store" else "VIN")),
                "cohort_mode": c.get("cohort_mode") or "upload",
                "is_base": bool(c.get("is_base")),
                "kind": c.get("kind") or "custom",
                "is_default": bool(c.get("is_default")),
                "record_count": len(vehicles_for_stats) if (is_store and c.get("is_default")) else int(c.get("record_count") or 0),
                "rule_count": int(c.get("rule_count") or 0),
                "updated_at": c.get("updated_at") or "",
                "manage_url": c.get("manage_url") or "/segments/cohorts",
            }
            for c in visible_cohorts
        ],
        "datasets": [
            {
                "id": c["id"],
                "name": c["name"],
                "entity_type": c.get("entity_type") or infer_cohort_entity_type(c["id"]),
                "is_default": bool(c.get("is_default")),
                "record_count": len(vehicles_for_stats) if (is_store and c.get("is_default")) else int(c.get("record_count") or 0),
                "rule_count": int(c.get("rule_count") or 0),
                "updated_at": c.get("updated_at") or "",
                "dedupe_mode": str((c.get("template") or {}).get("dedupe_mode") or "vin"),
            }
            for c in visible_cohorts
        ],
        "relation_cache": latest_relation_meta(),
        "rules_summary": {
            "total": len(rules),
            "enabled": len(enabled_rules),
            "notify_total": total_notify_rules,
            "notify_enabled": enabled_notify_rules,
            "weekly_enabled": bool(weekly_rule.get("enabled")),
            "times": times,
            "items": [
                {
                    "id": r["id"],
                    "entity_type": c_entities.get(
                        str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID),
                        str(r.get("entity_type") or infer_cohort_entity_type(r.get("cohort_id") or r.get("dataset_id"))),
                    ),
                    "dataset_id": str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID),
                    "cohort_id": str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID),
                    "dataset_name": c_names.get(str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID), ""),
                    "cohort_name": c_names.get(str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID), ""),
                    "name": r["name"],
                    "enabled": bool(r.get("enabled", True)),
                    "delivery_mode": str(r.get("delivery_mode") or "both"),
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


# ==================== 页面路由 ====================


@app.get("/")
def index():
    st = _status_payload()
    return render_template(
        "dashboard.html",
        status=st,
        status_json=_safe_subfilter_json(st),
        initial_tab="overview",
        can_edit=_can_edit_nss(),
    )


@app.get("/rules")
def rules_page():
    """旧「提醒规则」路径统一 302 跳转至合并后的唯一「通知管理」页，杜绝双入口冲突与加载遮罩卡死。"""
    return Response("", status=302, headers={"Location": "/notifications"})


@app.get("/data")
def data_page():
    st = _status_payload()
    return render_template(
        "dashboard.html",
        status=st,
        status_json=_safe_subfilter_json(st),
        initial_tab="data",
        can_edit=_can_edit_nss(),
    )


@app.get("/cohorts/manage")
def jump_to_groups_cohorts():
    host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or ""
    target = request.args.get("target") or "/segments/cohorts"
    return redirect(resolve_groups_manage_url(host, target=target))


@app.get("/notifications")
def notifications_page():
    can_edit = _can_edit_nss()
    op_name, op_oid, op_ph = _nss_operator_identity()
    boot_data = build_unified_notifications_payload(
        can_edit=can_edit,
        operator_name=op_name,
        operator_open_id=op_oid,
        operator_phone=op_ph,
    )
    resp = app.make_response(
        render_template(
            "notifications.html",
            can_edit=can_edit,
            boot_json=_safe_subfilter_json(boot_data),
            kpis=boot_data["kpis"],
        )
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/notifications/heroclaw")
def heroclaw_console_jump():
    host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or ""
    return redirect(_resolve_hc_url(host, "nss"))


def _build_store_detail_payload(
    raw_code: str,
    *,
    host_header: str = "",
    raw_date: str = "",
    vehicle_limit: int = 200,
    log_limit: int = 50,
) -> dict[str, Any]:
    """构建单店 NSS 回访工作台完整数据（门店基础档案 + 7 系统切换栏 + 今日待回访 + 本店底表 + 近期发送记录）。"""
    req_code = str(raw_code or "").strip().upper()
    sg_detail = lookup_store_detail(req_code, host_header=host_header)
    eff_code = str(sg_detail.get("code") or req_code).strip().upper()

    local_stores = load_stores()
    local_hit = next(
        (
            s
            for s in local_stores
            if str(s.get("code") or "").strip().upper() in (eff_code, req_code) and req_code
        ),
        None,
    )
    if local_hit and local_hit.get("code") and not sg_detail.get("found"):
        eff_code = str(local_hit["code"]).strip().upper()

    found = bool(sg_detail.get("found") or local_hit is not None)
    store_name = str(sg_detail.get("name") or (local_hit or {}).get("name") or "").strip()
    full_name = str(sg_detail.get("full_name") or "").strip()
    region = str(sg_detail.get("region") or (local_hit or {}).get("region") or "").strip()
    store_type = str(sg_detail.get("store_type") or "").strip()
    store_func = str(sg_detail.get("store_func") or "").strip()
    status_val = str(sg_detail.get("status") or ("active" if found else "")).strip()
    address = str(sg_detail.get("address") or "").strip()
    joined_at = str(sg_detail.get("joined_at") or "").strip()
    tech_support = str(sg_detail.get("tech_support") or "").strip()
    tech_director = str(sg_detail.get("tech_director") or "").strip()
    tech_region = str(sg_detail.get("tech_region") or "").strip()

    sup_names: list[str] = []
    if sg_detail.get("supervisor_name"):
        sn = resolve_display_name(sg_detail["supervisor_name"], fallback="")
        if sn and sn not in sup_names:
            sup_names.append(sn)
    for p in (local_hit or {}).get("supervisors") or []:
        if isinstance(p, dict):
            sn = resolve_display_name(p.get("name"), open_id=p.get("open_id"), phone=p.get("phone"), fallback="")
            if sn and sn not in sup_names:
                sup_names.append(sn)

    mgr_names: list[str] = []
    for raw_m in sg_detail.get("service_manager_names") or []:
        mn = resolve_display_name(raw_m, fallback="")
        if mn and mn not in mgr_names:
            mgr_names.append(mn)
    for p in (local_hit or {}).get("managers") or []:
        if isinstance(p, dict):
            mn = resolve_display_name(p.get("name"), open_id=p.get("open_id"), phone=p.get("phone"), fallback="")
            if mn and mn not in mgr_names:
                mgr_names.append(mn)

    feishu_ready = bool(
        sg_detail.get("feishu_ready")
        or any(
            isinstance(p, dict) and (p.get("open_id") or p.get("phone"))
            for p in ((local_hit or {}).get("managers") or [])
        )
    )

    target_day = beijing_today()
    if raw_date:
        try:
            target_day = datetime.strptime(raw_date[:10], "%Y-%m-%d").date()
        except ValueError:
            target_day = beijing_today()

    settings = load_settings()
    participation = load_survey_participation()
    p_idx = participation_index(participation)
    s_idx = nps_score_index(participation)

    all_enriched = enrich_vehicles(_vehicles_for_app(DEFAULT_COHORT_ID), local_stores)
    matched_vehicles: list[dict[str, Any]] = []
    store_vin_set: set[str] = set()
    participated_count = 0

    for item in all_enriched:
        if item.get("unmatched"):
            continue
        item_sc = str(item.get("matched_store_code") or item.get("store_code") or "").strip().upper()
        if not eff_code or item_sc != eff_code:
            continue
        decorated = apply_participation(item, participation, index=p_idx, scores=s_idx)
        if decorated.get("survey_participation_label") == "参加":
            participated_count += 1
        v_u = str(decorated.get("vin") or "").strip().upper()
        if v_u:
            store_vin_set.add(v_u)
        matched_vehicles.append(decorated)

    if not found and matched_vehicles:
        found = True
        first_v = matched_vehicles[0]
        store_name = store_name or str(first_v.get("matched_store") or first_v.get("store") or eff_code).strip()
        region = region or str(first_v.get("region") or "").strip()
        status_val = status_val or "active"

    matched_vehicles.sort(
        key=lambda x: (str(x.get("delivery_date") or ""), str(x.get("vin") or "")),
        reverse=True,
    )
    slim_vehicles: list[dict[str, Any]] = []
    for v in matched_vehicles[: max(1, min(500, int(vehicle_limit or 200)))]:
        slim_vehicles.append(
            {
                "vin": str(v.get("vin") or "").strip().upper(),
                "plate": str(v.get("plate") or "").strip(),
                "owner_id": str(v.get("owner_id") or "").strip(),
                "customer_name": str(v.get("customer_name") or "").strip(),
                "delivery_date": str(v.get("delivery_date") or "").strip(),
                "due_date": str(v.get("due_date") or "").strip(),
                "series_name": str(v.get("series_name") or v.get("series") or "").strip(),
                "model": str(v.get("model") or "").strip(),
                "data_type": str(v.get("data_type") or "").strip(),
                "survey_participation_label": str(v.get("survey_participation_label") or "未同步"),
                "aftersales_nps_score": v.get("aftersales_nps_score"),
            }
        )
    slim_vehicles = enrich_records_entity_links(slim_vehicles, host_header=host_header)

    # 今日（或指定日期）本店待回访命中列表
    _, _, all_due = evaluate_due_items(
        day=target_day,
        settings=settings,
        participation=participation,
    )
    store_due_raw: list[dict[str, Any]] = []
    due_eligible_cnt = 0
    for it in all_due:
        if not it.get("matched") or it.get("unmatched"):
            continue
        it_sc = str(it.get("matched_store_code") or it.get("store_code") or "").strip().upper()
        if not eff_code or it_sc != eff_code:
            continue
        if not it.get("already_sent"):
            due_eligible_cnt += 1
        store_due_raw.append(
            {
                "vin": str(it.get("vin") or "").strip().upper(),
                "plate": str(it.get("plate") or "").strip(),
                "owner_id": str(it.get("owner_id") or "").strip(),
                "customer_name": str(it.get("customer_name") or "").strip(),
                "record_key": str(it.get("record_key") or "").strip(),
                "delivery_date": str(it.get("delivery_date") or "").strip(),
                "due_date": str(it.get("due_date") or "").strip(),
                "series_name": str(it.get("series_name") or it.get("series") or "").strip(),
                "model": str(it.get("model") or "").strip(),
                "data_type": str(it.get("data_type") or "").strip(),
                "rule_id": str(it.get("rule_id") or "").strip(),
                "rule_name": str(it.get("rule_name") or "默认规则").strip(),
                "rule_offset_days": int(it.get("rule_offset_days") if it.get("rule_offset_days") is not None else 89),
                "rule_time": str(it.get("rule_time") or "09:00").strip(),
                "already_sent": bool(it.get("already_sent")),
                "recipients": strip_staff_recipient_phones(it.get("recipients") or []),
                "survey_participation_label": str(it.get("survey_participation_label") or "未同步"),
                "aftersales_nps_score": it.get("aftersales_nps_score"),
                "message_preview": str(it.get("message_preview") or ""),
            }
        )
    store_due = enrich_records_entity_links(store_due_raw, host_header=host_header)

    # 本店近期 NSS 发送日志
    sent_doc = load_sent()
    raw_sent_items = sent_doc.get("items") if isinstance(sent_doc, dict) else []
    matched_sent: list[dict[str, Any]] = []
    if isinstance(raw_sent_items, list) and eff_code:
        for entry in raw_sent_items:
            if not isinstance(entry, dict):
                continue
            e_sc = str(entry.get("store_code") or "").strip().upper()
            e_vin = str(entry.get("vin") or "").strip().upper()
            if e_sc == eff_code or (not e_sc and e_vin and e_vin in store_vin_set):
                rec_names: list[str] = []
                for rp in entry.get("recipients") or []:
                    if isinstance(rp, dict):
                        rnm = resolve_display_name(
                            rp.get("name"),
                            open_id=rp.get("open_id"),
                            phone=rp.get("phone"),
                            fallback="接收人",
                        )
                        if rnm and rnm not in rec_names:
                            rec_names.append(rnm)
                matched_sent.append(
                    {
                        "sent_at": str(entry.get("sent_at") or "").strip(),
                        "due_date": str(entry.get("due_date") or "").strip(),
                        "vin": e_vin,
                        "owner_id": str(entry.get("owner_id") or "").strip(),
                        "customer_name": str(entry.get("customer_name") or "").strip(),
                        "rule_id": str(entry.get("rule_id") or "").strip(),
                        "rule_name": str(entry.get("rule_name") or "回访提醒").strip(),
                        "recipient_names": rec_names,
                        "has_todo": bool(entry.get("feishu_tasks")),
                    }
                )
    matched_sent.sort(key=lambda x: (x["sent_at"], x["due_date"], x["vin"]), reverse=True)
    total_sent_count = len(matched_sent)
    slim_logs = enrich_records_entity_links(
        matched_sent[: max(1, min(200, int(log_limit or 50)))],
        host_header=host_header,
    )

    cross_links = build_store_cross_links(eff_code or req_code, current_system="nss", host_header=host_header)
    if not _can_access_groups_nss():
        cross_links = [x for x in cross_links if x.get("id") != "groups"]
    is_summary_only = not _can_view_details_nss()
    visible_due = [] if is_summary_only else store_due
    visible_vehicles = [] if is_summary_only else slim_vehicles
    visible_logs = [] if is_summary_only else slim_logs
    payload = {
        "ok": True,
        "found": found,
        "date": target_day.isoformat(),
        "store_code": eff_code or req_code,
        "detail_restricted": is_summary_only,
        "store": {
            "found": found,
            "code": eff_code or req_code,
            "name": store_name or (eff_code or req_code),
            "full_name": full_name,
            "region": region,
            "status": status_val,
            "store_type": store_type,
            "store_func": store_func,
            "address": address,
            "joined_at": joined_at,
            "supervisor_name": "、".join(sup_names),
            "supervisor_names": sup_names,
            "service_manager_names": mgr_names,
            "service_manager_text": "、".join(mgr_names),
            "feishu_ready": feishu_ready,
            "tech_support": tech_support,
            "tech_director": tech_director,
            "tech_region": tech_region,
            "groups_store_url": (
                store_profile_url(eff_code or req_code, system="groups", host_header=host_header)
                if _can_access_groups_nss()
                else ""
            ),
            "nss_store_url": store_profile_url(eff_code or req_code, system="nss", host_header=host_header),
        },
        "cross_links": cross_links,
        "kpis": {
            "vehicle_total": len(matched_vehicles),
            "vehicle_shown": len(visible_vehicles),
            "due_today_count": len(store_due),
            "due_eligible_count": due_eligible_cnt,
            "participated_count": participated_count,
            "sent_total_count": total_sent_count,
        },
        "due_items": visible_due,
        "vehicles": visible_vehicles,
        "recent_logs": visible_logs,
    }
    return mask_sensitive_obj(payload)


@app.get("/stores/<path:store_code>")
def store_detail_page(store_code: str):
    host_hdr = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or ""
    raw_date = (request.args.get("date") or "").strip()[:10]
    data = _build_store_detail_payload(store_code, host_header=host_hdr, raw_date=raw_date)
    resp = app.make_response(
        render_template(
            "store_detail.html",
            data=data,
            store=data["store"],
            cross_links=data["cross_links"],
            kpis=data["kpis"],
            can_edit=_can_edit_nss(),
        )
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/stores/<path:store_code>")
def api_store_detail(store_code: str):
    host_hdr = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or ""
    raw_date = (request.args.get("date") or "").strip()[:10]
    try:
        v_lim = int(request.args.get("limit") or 200)
    except ValueError:
        v_lim = 200
    data = _build_store_detail_payload(store_code, host_header=host_hdr, raw_date=raw_date, vehicle_limit=v_lim)
    return jsonify(data)


@app.get("/weekly-reports")
def weekly_reports():
    files = [
        {"name": path.name, "week_start": path.name[:10], "size_kb": round(path.stat().st_size / 1024, 1)}
        for path in sorted(WEEKLY_REPORT_DIR.glob("*_weekly.xlsx"), reverse=True)
        if REPORT_FILENAME_RE.fullmatch(path.name) and path.is_file() and not path.is_symlink()
    ]
    response = app.make_response(render_template("weekly_reports.html", files=files))
    response.headers["Cache-Control"] = "no-store"
    return response


def _build_store_scoped_weekly_xlsx(src_path: Path) -> bytes:
    """按当前门店账号 s.store_codes 严格过滤周报工作簿各工作表，杜绝导出他店车辆与汇总数据。"""
    from openpyxl import load_workbook

    allowed_codes = set(_effective_store_codes())
    vin_to_code: dict[str, str] = {}
    for item in enrich_vehicles(_vehicles_for_app(DEFAULT_COHORT_ID), load_stores()):
        if item.get("unmatched"):
            continue
        v_u = str(item.get("vin") or "").strip().upper()
        sc_u = str(item.get("matched_store_code") or item.get("store_code") or "").strip().upper()
        if v_u and sc_u:
            vin_to_code[v_u] = sc_u
    for entry in (load_sent().get("items") or []):
        if not isinstance(entry, dict):
            continue
        v_u = str(entry.get("vin") or "").strip().upper()
        sc_u = _canonical_code_for_record(entry.get("store_code"), entry.get("store"))
        if v_u and sc_u and v_u not in vin_to_code:
            vin_to_code[v_u] = sc_u

    def _row_allowed(vin_val: Any, store_val: Any) -> bool:
        v_u = str(vin_val or "").strip().upper()
        st_s = str(store_val or "").strip()
        if v_u and v_u in vin_to_code:
            return vin_to_code[v_u] in allowed_codes
        return _store_scope_allows("", st_s)

    def _replace_sheet_rows(ws, rows_to_write: list[tuple[Any, ...]], *, pct_col_idx: int | None = None) -> None:
        if ws.max_row >= 2:
            ws.delete_rows(2, ws.max_row - 1)
        for row_vals in rows_to_write:
            ws.append(list(row_vals))
            cur_row = ws[ws.max_row]
            for cell in cur_row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
            if pct_col_idx is not None and len(cur_row) > pct_col_idx:
                cur_row[pct_col_idx].number_format = "0.0%"

    wb = load_workbook(src_path)
    try:
        kept_detail: list[tuple[Any, ...]] = []
        if "提醒明细" in wb.sheetnames:
            ws_det = wb["提醒明细"]
            for r in ws_det.iter_rows(min_row=2, values_only=True):
                if r and any(c is not None and str(c) != "" for c in r) and _row_allowed(r[0], r[1] if len(r) > 1 else ""):
                    kept_detail.append(tuple(r))
            _replace_sheet_rows(ws_det, kept_detail)

        if "未提醒但已填写" in wb.sheetnames:
            ws_unr = wb["未提醒但已填写"]
            kept_unr = [
                tuple(r)
                for r in ws_unr.iter_rows(min_row=2, values_only=True)
                if r and any(c is not None and str(c) != "" for c in r) and _row_allowed(r[0], r[1] if len(r) > 1 else "")
            ]
            _replace_sheet_rows(ws_unr, kept_unr)

        if "汇总" in wb.sheetnames:
            ws_sum = wb["汇总"]
            orig_sum_rows = list(ws_sum.iter_rows(min_row=2, values_only=True))
            week_label = ""
            kept_store_sum: list[tuple[Any, ...]] = []
            for r in orig_sum_rows:
                if not r:
                    continue
                dim = str(r[0] or "").strip()
                if dim == "全周" and len(r) > 1 and not week_label:
                    week_label = str(r[1] or "").strip()
                elif dim == "按门店" and len(r) >= 6:
                    raw_lbl = str(r[1] or "").strip()
                    m_code = re.search(r"[（(]([A-Za-z0-9_-]+)[）)]\s*$", raw_lbl)
                    p_code = m_code.group(1).strip().upper() if m_code else ""
                    p_name = raw_lbl[: m_code.start()].strip() if m_code else raw_lbl
                    if _store_scope_allows(p_code, p_name):
                        kept_store_sum.append(tuple(r[:6]))
            rem_total = len(kept_detail)
            fill_total = sum(1 for r in kept_detail if len(r) > 5 and str(r[5] or "").strip() == "是")
            rate_total = (fill_total / rem_total) if rem_total else 0.0
            rebuilt_sum: list[tuple[Any, ...]] = [
                ("全周", week_label, "", rem_total, fill_total, rate_total),
            ]
            by_day_map: dict[str, list[bool]] = {}
            for r in kept_detail:
                day_str = str(r[3] or "").strip()[:10] if len(r) > 3 else ""
                if day_str:
                    by_day_map.setdefault(day_str, []).append(len(r) > 5 and str(r[5] or "").strip() == "是")
            for day_key in sorted(by_day_map):
                flags = by_day_map[day_key]
                f_cnt = sum(1 for fl in flags if fl)
                rebuilt_sum.append(("按天", day_key, "", len(flags), f_cnt, f_cnt / len(flags)))
            if kept_store_sum:
                rebuilt_sum.extend(kept_store_sum)
            elif kept_detail:
                by_st_map: dict[tuple[str, str], list[bool]] = {}
                for r in kept_detail:
                    st_nm = str(r[1] or "").strip() if len(r) > 1 else ""
                    rg_nm = str(r[2] or "").strip() if len(r) > 2 else ""
                    by_st_map.setdefault((st_nm, rg_nm), []).append(len(r) > 5 and str(r[5] or "").strip() == "是")
                for (st_nm, rg_nm), flags in sorted(by_st_map.items()):
                    f_cnt = sum(1 for fl in flags if fl)
                    rebuilt_sum.append(("按门店", st_nm, rg_nm, len(flags), f_cnt, f_cnt / len(flags)))
            _replace_sheet_rows(ws_sum, rebuilt_sum, pct_col_idx=5)

        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()
    finally:
        wb.close()


@app.get("/weekly-reports/<filename>")
def download_weekly_report(filename: str):
    target_path = WEEKLY_REPORT_DIR / filename
    if not REPORT_FILENAME_RE.fullmatch(filename) or target_path.is_symlink() or not target_path.is_file():
        abort(404)
    if _effective_nss_role() == "store":
        if not _effective_store_codes():
            return _deny_nss_access("当前门店账号尚未绑定所属门店，请联系管理员绑定门店后下载周报")
        blob = _build_store_scoped_weekly_xlsx(target_path)
        return Response(
            blob,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )
    response = send_from_directory(WEEKLY_REPORT_DIR, filename, as_attachment=True)
    response.headers["Cache-Control"] = "no-store"
    return response


# ==================== 状态、用户分群（中台交叉调用）与问卷参与 API ====================


@app.get("/api/status")
def api_status():
    return jsonify(_status_payload())


@app.get("/api/cohorts")
def api_cohorts_list():
    all_cohorts = _cohorts_with_rule_counts(prefer_remote=True)
    if _effective_nss_role() == "store":
        allowed_set = set(_effective_store_codes())
        scoped_default_cnt = (
            sum(
                1
                for v in enrich_vehicles(_vehicles_for_app(DEFAULT_COHORT_ID), load_stores())
                if not v.get("unmatched")
                and _store_scope_allows(v.get("store_code"), v.get("store"), v.get("matched_store_code"))
            )
            if allowed_set
            else 0
        )
        scoped_cohorts: list[dict[str, Any]] = []
        for c in all_cohorts:
            et = c.get("entity_type") or infer_cohort_entity_type(c["id"])
            if et == "store":
                if not allowed_set:
                    continue
                c_codes = [str(sc).strip().upper() for sc in (c.get("store_codes") or []) if str(sc).strip()]
                if c_codes:
                    overlap = [sc for sc in c_codes if sc in allowed_set]
                    if not overlap:
                        continue
                    scoped_cohorts.append({**c, "store_codes": overlap, "record_count": len(overlap)})
                else:
                    scoped_cohorts.append({**c, "record_count": len(allowed_set)})
            else:
                if c.get("is_default") or c.get("id") == DEFAULT_COHORT_ID:
                    scoped_cohorts.append({**c, "record_count": scoped_default_cnt})
                elif not allowed_set:
                    scoped_cohorts.append({**c, "record_count": 0})
                else:
                    scoped_cohorts.append(c)
        all_cohorts = scoped_cohorts
    raw_et = (request.args.get("entity_type") or "").strip().lower()
    if raw_et and raw_et not in ("person", "vehicle", "store"):
        return jsonify({"ok": False, "error": "entity_type 仅支持 person、vehicle 或 store"}), 400
    cohorts = [c for c in all_cohorts if c.get("entity_type") == raw_et] if raw_et else all_cohorts
    summary: dict[str, dict[str, Any]] = {}
    for et_key, et_lbl in (("person", "人"), ("vehicle", "车"), ("store", "门店")):
        sub = [c for c in all_cohorts if c.get("entity_type") == et_key]
        base_item = next((c for c in sub if c.get("is_base")), None)
        summary[et_key] = {
            "entity_type": et_key,
            "entity_label": et_lbl,
            "cohort_count": len(sub),
            "base_id": base_item["id"] if base_item else "",
            "base_name": base_item["name"] if base_item else "",
            "base_count": int(base_item.get("record_count") or 0) if base_item else 0,
        }
    return jsonify(
        {
            "ok": True,
            "count": len(cohorts),
            "entity_type": raw_et,
            "default_cohort_id": DEFAULT_COHORT_ID,
            "manage_path": "/cohorts/manage?target=/segments/cohorts",
            "display_manage_url": "/segments/cohorts",
            "entities_summary": summary,
            "cohorts": cohorts,
        }
    )


@app.get("/api/cohorts/<cohort_id>/vehicles")
def api_cohort_vehicles_preview(cohort_id: str):
    cid = str(cohort_id or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID
    cohort = get_user_cohort(cid, prefer_remote=True)
    if cohort is None:
        return jsonify({"ok": False, "error": "未找到所选用户分群"}), 404
    try:
        limit = max(1, min(300, int(request.args.get("limit") or "100")))
    except ValueError:
        limit = 100
    q = (request.args.get("q") or "").strip().lower()
    filter_mode = (request.args.get("filter") or "all").strip().lower()

    raw_vehicles = _vehicles_for_app(cid)
    host_hdr = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or ""
    enriched = enrich_vehicles(raw_vehicles)
    is_store_role = _effective_nss_role() == "store"
    if is_store_role:
        enriched = [
            it
            for it in enriched
            if not it.get("unmatched")
            and _store_scope_allows(it.get("store_code"), it.get("store"), it.get("matched_store_code"))
        ]
    scoped_total_count = len(enriched) if is_store_role else len(raw_vehicles)
    participation = load_survey_participation()
    p_idx = participation_index(participation)
    s_idx = nps_score_index(participation)

    matched_cnt = 0
    unmatched_cnt = 0
    participated_cnt = 0
    filtered_rows: list[dict[str, Any]] = []
    ent_type = str(cohort.get("entity_type") or infer_cohort_entity_type(cid))

    for item in enriched:
        decorated = apply_participation(item, participation, index=p_idx, scores=s_idx)
        is_unm = bool(decorated.get("unmatched"))
        is_part = decorated.get("survey_participation_label") == "参加"
        if is_unm:
            unmatched_cnt += 1
        else:
            matched_cnt += 1
        if is_part:
            participated_cnt += 1

        if filter_mode == "matched" and is_unm:
            continue
        if filter_mode == "unmatched" and not is_unm:
            continue
        if filter_mode == "participated" and not is_part:
            continue
        if filter_mode == "unparticipated" and is_part:
            continue

        raw_vin = str(decorated.get("vin") or "").strip().upper()
        oid_str = str(decorated.get("owner_id") or "").strip()
        cname_str = str(decorated.get("customer_name") or "").strip()
        phone_str = mask_phone(decorated.get("phone") or "")
        plate_str = str(decorated.get("plate") or "").strip()
        store_disp = str(decorated.get("matched_store") or decorated.get("store") or "")
        code_disp = str(decorated.get("store_code") or "")
        region_disp = str(decorated.get("region") or "")
        series_disp = str(decorated.get("series_name") or decorated.get("series") or "")
        mgr_disp = str(decorated.get("manager_name") or "")
        if q:
            hay = " ".join([
                raw_vin.lower(),
                plate_str.lower(),
                oid_str.lower(),
                cname_str.lower(),
                store_disp.lower(),
                code_disp.lower(),
                region_disp.lower(),
                series_disp.lower(),
                mgr_disp.lower(),
            ])
            if q not in hay:
                continue

        if len(filtered_rows) < limit:
            matched_sc = str(decorated.get("matched_store_code") or ("" if is_unm else code_disp)).strip().upper()
            filtered_rows.append(
                {
                    "entity_type": str(decorated.get("entity_type") or ("vehicle" if ent_type == "store" else ent_type)),
                    "record_key": str(decorated.get("record_key") or oid_str or raw_vin),
                    "vin": raw_vin,
                    "plate": plate_str,
                    "owner_id": oid_str,
                    "customer_name": cname_str,
                    "phone": phone_str,
                    "delivery_date": str(decorated.get("delivery_date") or ""),
                    "series_name": series_disp,
                    "model": str(decorated.get("model") or ""),
                    "data_type": str(decorated.get("data_type") or ""),
                    "store": store_disp,
                    "store_code": code_disp,
                    "matched_store_code": matched_sc,
                    "store_url": store_profile_url(matched_sc, system="nss", host_header=host_hdr) if matched_sc else "",
                    "region": region_disp,
                    "manager_name": mgr_disp,
                    "unmatched": is_unm,
                    "survey_participation_label": str(decorated.get("survey_participation_label") or "未同步"),
                    "aftersales_nps_score": decorated.get("aftersales_nps_score"),
                }
            )

    filtered_rows = enrich_records_entity_links(filtered_rows, host_header=host_hdr)
    default_ent_lbl = "人" if ent_type == "person" else ("门店" if ent_type == "store" else "车")
    default_id_fld = "owner_id" if ent_type == "person" else ("store_code" if ent_type == "store" else "vin")
    default_id_lbl = "客户编号" if ent_type == "person" else ("门店编码" if ent_type == "store" else "VIN")

    return jsonify(
        {
            "ok": True,
            "cohort": {
                "id": cohort["id"],
                "name": cohort["name"],
                "entity_type": ent_type,
                "entity_label": cohort.get("entity_label") or default_ent_lbl,
                "id_field": cohort.get("id_field") or default_id_fld,
                "id_label": cohort.get("id_label") or default_id_lbl,
                "cohort_mode": cohort.get("cohort_mode") or "upload",
                "is_base": bool(cohort.get("is_base")),
                "record_count": scoped_total_count,
                "store_record_count": (
                    len(set(str(sc).strip().upper() for sc in (cohort.get("store_codes") or [])) & set(_effective_store_codes()))
                    if (is_store_role and ent_type == "store" and cohort.get("store_codes"))
                    else (len(_effective_store_codes()) if (is_store_role and ent_type == "store") else int(cohort.get("record_count") or 0))
                ),
                "cross_analysis": cohort.get("cross_analysis") if isinstance(cohort.get("cross_analysis"), dict) else {},
                "manage_url": cohort.get("manage_url") or "/segments/cohorts",
            },
            "summary": {
                "total": scoped_total_count,
                "matched_store_count": matched_cnt,
                "unmatched_store_count": unmatched_cnt,
                "participated_count": participated_cnt,
            },
            "shown": len(filtered_rows),
            "items": filtered_rows,
        }
    )


@app.post("/api/survey-participation/import")
def api_survey_participation_import():
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号为只读权限，无权导入问卷已参与名单"}), 403
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"ok": False, "error": "请选择要导入的问卷已参与名单文件（.xlsx 或 .csv）"}), 400
    orig_name = _safe_upload_name(upload.filename)
    if not (orig_name.lower().endswith(".xlsx") or orig_name.lower().endswith(".csv")):
        return jsonify({"ok": False, "error": "仅支持 .xlsx 或 .csv 格式文件"}), 400
    mode = (request.form.get("mode") or "merge").strip().lower() or "merge"
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    dest = UPLOAD_DIR / f"{stamp}_survey_{orig_name}"
    upload.save(dest)
    try:
        res = import_survey_participation_file(dest, mode=mode, source_name=orig_name)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400
    _SCHEMA_CACHE.clear()
    participation = load_survey_participation()
    return jsonify(
        {
            **res,
            "survey_participation": participation_summary(participation, _vehicles_for_app(DEFAULT_COHORT_ID)),
        }
    )


# ==================== 统一通知管理 API（/api/notifications/* 与 /api/national-recipients*） ====================


@app.get("/api/national-recipients")
def api_national_recipients_list():
    return _safe_json_response(
        {
            "ok": True,
            "can_edit": _can_edit_nss(),
            "items": list_national_recipients(for_ui=True),
            "staff_directory": list_staff_directory_for_ui(),
        }
    )


@app.post("/api/national-recipients")
def api_national_recipients_upsert():
    if not _can_edit_nss():
        return _safe_json_response({"ok": False, "error": "当前账号无权管理全国收件人"}, 403)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _safe_json_response({"ok": False, "error": "提交的数据格式无效"}, 400)
    try:
        saved, items = upsert_national_recipient(payload, actor=_nss_actor())
    except (ValueError, TypeError) as exc:
        return _safe_json_response({"ok": False, "error": str(exc)}, 400)
    return _safe_json_response(
        {
            "ok": True,
            "item": saved,
            "items": items,
            "staff_directory": list_staff_directory_for_ui(),
        }
    )


@app.post("/api/national-recipients/<rid>/toggle")
def api_national_recipients_toggle(rid: str):
    if not _can_edit_nss():
        return _safe_json_response({"ok": False, "error": "当前账号无权管理全国收件人"}, 403)
    payload = request.get_json(silent=True) or {}
    enabled = payload.get("enabled") if isinstance(payload, dict) and "enabled" in payload else None
    try:
        updated, items = toggle_national_recipient(rid, enabled=enabled, actor=_nss_actor())
    except KeyError:
        return _safe_json_response({"ok": False, "error": "未找到对应的全国收件人"}, 404)
    except (ValueError, TypeError) as exc:
        return _safe_json_response({"ok": False, "error": str(exc)}, 400)
    return _safe_json_response({"ok": True, "item": updated, "items": items})


@app.route("/api/national-recipients/<rid>/delete", methods=["POST"])
@app.route("/api/national-recipients/<rid>", methods=["DELETE"])
def api_national_recipients_delete(rid: str):
    if not _can_edit_nss():
        return _safe_json_response({"ok": False, "error": "当前账号无权管理全国收件人"}, 403)
    try:
        items = delete_national_recipient(rid)
    except KeyError:
        return _safe_json_response({"ok": False, "error": "未找到对应的全国收件人"}, 404)
    return _safe_json_response({"ok": True, "items": items, "staff_directory": list_staff_directory_for_ui()})


@app.get("/api/notifications/config")
def api_notifications_config():
    op_name, op_oid, op_ph = _nss_operator_identity()
    return _safe_json_response(
        build_unified_notifications_payload(
            can_edit=_can_edit_nss(),
            operator_name=op_name,
            operator_open_id=op_oid,
            operator_phone=op_ph,
        )
    )


@app.post("/api/notifications/rules")
def api_notifications_save_rule():
    if not _can_edit_nss():
        return _safe_json_response({"ok": False, "error": "当前账号无权修改通知规则"}, 403)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _safe_json_response({"ok": False, "error": "提交的数据格式无效"}, 400)
    cid = str(payload.get("cohort_id") or payload.get("dataset_id") or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID
    is_weekly = payload.get("trigger_type") == "weekly_nss_report" or payload.get("id") == "nss_weekly_report" or payload.get("rule_kind") == "weekly_report"
    if not is_weekly and get_user_cohort(cid) is None:
        return _safe_json_response({"ok": False, "error": "所选目标用户分群不存在"}, 400)
    try:
        saved, _ = upsert_unified_rule(payload, actor=_nss_actor(), save_settings_fn=save_settings)
    except (ValueError, TypeError) as exc:
        return _safe_json_response({"ok": False, "error": str(exc)}, 400)
    rules_enriched, _, audits = list_all_unified_rules_with_stats(prefer_remote_cohorts=False)
    return _safe_json_response({"ok": True, "rule": sanitize_rule_for_ui(saved), "rules": rules_enriched, "audit_logs": audits})


@app.post("/api/notifications/rules/<rule_id>/toggle")
def api_notifications_toggle_rule(rule_id: str):
    if not _can_edit_nss():
        return _safe_json_response({"ok": False, "error": "当前账号无权修改通知规则"}, 403)
    payload = request.get_json(silent=True) or {}
    enabled = payload.get("enabled") if isinstance(payload, dict) and "enabled" in payload else None
    try:
        updated, _ = toggle_unified_rule(rule_id, enabled=enabled, actor=_nss_actor(), save_settings_fn=save_settings)
    except KeyError:
        return _safe_json_response({"ok": False, "error": "未找到对应的通知规则"}, 404)
    except (ValueError, TypeError) as exc:
        return _safe_json_response({"ok": False, "error": str(exc)}, 400)
    rules_enriched, _, audits = list_all_unified_rules_with_stats(prefer_remote_cohorts=False)
    return _safe_json_response({"ok": True, "rule": sanitize_rule_for_ui(updated), "rules": rules_enriched, "audit_logs": audits})


@app.post("/api/notifications/rules/<rule_id>/delete")
def api_notifications_delete_rule(rule_id: str):
    if not _can_edit_nss():
        return _safe_json_response({"ok": False, "error": "当前账号无权操作通知规则"}, 403)
    try:
        action, _ = delete_or_reset_unified_rule(
            rule_id,
            actor=_nss_actor(),
            allow_delete_builtin=False,
            save_settings_fn=save_settings,
        )
    except KeyError:
        return _safe_json_response({"ok": False, "error": "未找到对应的通知规则"}, 404)
    except (ValueError, TypeError) as exc:
        return _safe_json_response({"ok": False, "error": str(exc)}, 400)
    rules_enriched, _, audits = list_all_unified_rules_with_stats(prefer_remote_cohorts=False)
    msg = "已恢复默认配置" if action == "reset" else "通知规则已删除"
    return _safe_json_response({"ok": True, "action": action, "message": msg, "rules": rules_enriched, "audit_logs": audits})


@app.post("/api/notifications/rules/<rule_id>/duplicate")
def api_notifications_duplicate_rule(rule_id: str):
    if not _can_edit_nss():
        return _safe_json_response({"ok": False, "error": "当前账号无权操作通知规则"}, 403)
    try:
        cloned, _ = duplicate_unified_rule(rule_id, actor=_nss_actor(), save_settings_fn=save_settings)
    except KeyError:
        return _safe_json_response({"ok": False, "error": "未找到对应的通知规则"}, 404)
    except (ValueError, TypeError) as exc:
        return _safe_json_response({"ok": False, "error": str(exc)}, 400)
    rules_enriched, _, audits = list_all_unified_rules_with_stats(prefer_remote_cohorts=False)
    return _safe_json_response({"ok": True, "rule": sanitize_rule_for_ui(cloned), "rules": rules_enriched, "audit_logs": audits}, 201)


@app.post("/api/notifications/test")
def api_notifications_test_rule():
    if not _can_edit_nss():
        return _safe_json_response({"ok": False, "error": "当前账号无权执行测试发送"}, 403)
    payload = request.get_json(silent=True) or {}
    status_code, body = test_send_unified_rule(payload, actor=_nss_actor())
    return _safe_json_response(body, status_code)


# ==================== 到期车辆查询与统一规则兼容 API（/api/due & /api/rules*） ====================


@app.get("/api/due")
def api_due():
    raw = (request.args.get("date") or beijing_today().isoformat())[:10]
    try:
        day = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"ok": False, "error": "日期格式应为 YYYY-MM-DD"}), 400
    rule_id = (request.args.get("rule_id") or "").strip() or None
    dataset_id = (request.args.get("cohort_id") or request.args.get("dataset_id") or "").strip() or None
    entity_filter = (request.args.get("entity_type") or "").strip().lower()
    if entity_filter not in ("person", "vehicle", "store"):
        entity_filter = ""
    host_hdr = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or ""
    settings = load_settings()
    participation = load_survey_participation()
    all_rules = effective_unified_reminder_rules(settings)
    c_entities = {c["id"]: c.get("entity_type") or infer_cohort_entity_type(c["id"]) for c in list_user_cohorts(prefer_remote=True)}
    if rule_id:
        target_rules = [r for r in all_rules if r.get("id") == rule_id]
    else:
        target_rules = [r for r in all_rules if r.get("enabled", True)]
        if dataset_id:
            target_rules = [
                r
                for r in target_rules
                if (r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID) == dataset_id
            ]
        elif entity_filter:
            target_rules = [
                r
                for r in target_rules
                if c_entities.get(
                    str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID),
                    str(r.get("entity_type") or infer_cohort_entity_type(r.get("cohort_id") or r.get("dataset_id"))),
                )
                == entity_filter
            ]
    all_default = bool(target_rules) and all(
        (r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID) == DEFAULT_DATASET_ID for r in target_rules
    )
    vehicles = _vehicles_for_app(DEFAULT_COHORT_ID) if all_default else None
    try:
        if entity_filter and not rule_id and not dataset_id and not target_rules:
            selected_rules, items = [], []
        else:
            _, selected_rules, items = evaluate_due_items(
                day=day,
                settings=settings,
                vehicles=vehicles,
                rule_id=rule_id,
                dataset_id=dataset_id,
                rules_override=target_rules if (entity_filter and not rule_id and not dataset_id) else None,
                participation=participation,
            )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    include_excluded = (request.args.get("include_excluded") or "").strip().lower() in ("1", "true", "yes")
    if not include_excluded:
        items = [i for i in items if i.get("matched")]
    if _effective_nss_role() == "store":
        items = [
            i
            for i in items
            if not i.get("unmatched")
            and _store_scope_allows(i.get("store_code"), i.get("store"), i.get("matched_store_code"))
        ]
    items = enrich_records_entity_links(items, host_header=host_hdr)
    for it in items:
        if isinstance(it.get("recipients"), list):
            it["recipients"] = strip_staff_recipient_phones(it["recipients"])
    return jsonify(
        {
            "ok": True,
            "date": day.isoformat(),
            "entity_type": entity_filter,
            "dataset_id": dataset_id or "",
            "cohort_id": dataset_id or "",
            "rule_id": rule_id or "",
            "rules": [
                {
                    "id": r["id"],
                    "entity_type": c_entities.get(
                        str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID),
                        str(r.get("entity_type") or infer_cohort_entity_type(r.get("cohort_id") or r.get("dataset_id"))),
                    ),
                    "dataset_id": str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID),
                    "cohort_id": str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID),
                    "name": r["name"],
                    "enabled": bool(r.get("enabled", True)),
                    "delivery_mode": str(r.get("delivery_mode") or "both"),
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
    ds_id = (request.args.get("cohort_id") or request.args.get("dataset_id") or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    cohort = get_user_cohort(ds_id)
    if cohort is None:
        return jsonify({"ok": False, "error": "未找到所选目标用户分群"}), 404
    vehicles = _vehicles_for_app(ds_id)
    stores = load_stores()
    participation = load_survey_participation()
    headers = load_cohort_headers(ds_id)
    cache_key = (
        ds_id,
        str(cohort.get("updated_at") or ""),
        id(vehicles),
        len(vehicles),
        len(stores),
        store_groups_signature(),
        tuple(headers),
        len(cohort.get("fields") or []),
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
    schema = build_rules_schema(decorated, stores, delivery_headers=headers, dataset=cohort)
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
    dataset_id = (request.args.get("cohort_id") or request.args.get("dataset_id") or "").strip() or None
    settings = load_settings()
    vehicles = _vehicles_for_app(DEFAULT_COHORT_ID)
    participation = load_survey_participation()
    target = day or beijing_today()
    rules = _rules_with_stats(settings, vehicles, participation, day=target, dataset_id=dataset_id)
    return jsonify({"ok": True, "date": target.isoformat(), "dataset_id": dataset_id or "", "rules": rules})


@app.post("/api/rules")
def api_rules_create():
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权新建规则"}), 403
    body = request.get_json(silent=True) or {}
    ds_id = str(body.get("cohort_id") or body.get("dataset_id") or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if get_user_cohort(ds_id) is None:
        return jsonify({"ok": False, "error": "所选用户分群不存在"}), 400
    try:
        rule, all_rules = upsert_unified_rule(body, actor=_nss_actor(), save_settings_fn=save_settings)
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    rem_only = [sanitize_rule_for_ui(r) for r in all_rules if r.get("trigger_type") != "weekly_nss_report"]
    return jsonify({"ok": True, "rule": sanitize_rule_for_ui(rule), "rules": rem_only}), 201


@app.put("/api/rules/<rule_id>")
def api_rules_update(rule_id: str):
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权修改规则"}), 403
    body = request.get_json(silent=True) or {}
    ds_id = str(body.get("cohort_id") or body.get("dataset_id") or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if get_user_cohort(ds_id) is None:
        return jsonify({"ok": False, "error": "所选用户分群不存在"}), 400
    existing = effective_unified_reminder_rules()
    if not any(r.get("id") == rule_id for r in existing):
        return jsonify({"ok": False, "error": f"未找到规则: {rule_id}"}), 404
    try:
        rule, all_rules = upsert_unified_rule(
            {**body, "id": rule_id},
            actor=_nss_actor(),
            force_rule_id=rule_id,
            save_settings_fn=save_settings,
        )
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    rem_only = [sanitize_rule_for_ui(r) for r in all_rules if r.get("trigger_type") != "weekly_nss_report"]
    return jsonify({"ok": True, "rule": sanitize_rule_for_ui(rule), "rules": rem_only})


@app.delete("/api/rules/<rule_id>")
def api_rules_delete(rule_id: str):
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权删除规则"}), 403
    try:
        _, all_rules = delete_or_reset_unified_rule(
            rule_id,
            actor=_nss_actor(),
            allow_delete_builtin=True,
            save_settings_fn=save_settings,
        )
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    rem_only = [sanitize_rule_for_ui(r) for r in all_rules if r.get("trigger_type") != "weekly_nss_report"]
    return jsonify({"ok": True, "rules": rem_only})


@app.post("/api/rules/<rule_id>/toggle")
def api_rules_toggle(rule_id: str):
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权切换规则状态"}), 403
    body = request.get_json(silent=True) or {}
    enabled = body.get("enabled") if "enabled" in body else None
    try:
        rule, all_rules = toggle_unified_rule(rule_id, enabled=enabled, actor=_nss_actor(), save_settings_fn=save_settings)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    rem_only = [sanitize_rule_for_ui(r) for r in all_rules if r.get("trigger_type") != "weekly_nss_report"]
    return jsonify({"ok": True, "rule": sanitize_rule_for_ui(rule), "rules": rem_only})


@app.post("/api/rules/<rule_id>/duplicate")
def api_rules_duplicate(rule_id: str):
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权复制规则"}), 403
    try:
        rule, all_rules = duplicate_unified_rule(rule_id, actor=_nss_actor(), save_settings_fn=save_settings)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc).strip("'")}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    rem_only = [sanitize_rule_for_ui(r) for r in all_rules if r.get("trigger_type") != "weekly_nss_report"]
    return jsonify({"ok": True, "rule": sanitize_rule_for_ui(rule), "rules": rem_only}), 201


@app.post("/api/rules/preview")
def api_rules_preview():
    body = request.get_json(silent=True) or {}
    rule_payload = body.get("rule") if isinstance(body.get("rule"), dict) else body
    raw_date = body.get("date")
    limit = body.get("limit", 20)
    ds_id = str(rule_payload.get("cohort_id") or rule_payload.get("dataset_id") or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if get_user_cohort(ds_id) is None:
        return jsonify({"ok": False, "error": "所选用户分群不存在"}), 400
    host_hdr = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or ""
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
    for key in ("sample_matched", "sample_excluded", "sample_unmatched"):
        if isinstance(result.get(key), list):
            result[key] = enrich_records_entity_links(result[key], host_header=host_hdr)
    return jsonify(result)


@app.get("/api/unmatched")
def api_unmatched():
    """指定用户分群（默认车辆交付明细）中未匹配到在网考核门店的车辆及按店代码汇总。"""
    raw_limit = (request.args.get("limit") or "").strip()
    limit: int | None = None
    if raw_limit:
        try:
            limit = max(1, int(raw_limit))
        except ValueError:
            return jsonify({"ok": False, "error": "查询条数限制应为正整数"}), 400
    ds_id = (request.args.get("cohort_id") or request.args.get("dataset_id") or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if get_user_cohort(ds_id) is None:
        return jsonify({"ok": False, "error": "未找到所选用户分群"}), 404
    if _effective_nss_role() == "store":
        return jsonify(
            {
                "ok": True,
                "dataset_id": ds_id,
                "cohort_id": ds_id,
                "count": 0,
                "shown": 0,
                "truncated": False,
                "items": [],
                "by_store_code": {},
                "counts_by_store_code": {},
                "counts": {},
                "groups": [],
            }
        )
    host_hdr = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or ""
    raw_items: list[dict] = []
    groups: dict[str, dict] = {}
    total_count = 0
    for enriched in enrich_vehicles(_vehicles_for_app(ds_id)):
        if not enriched.get("unmatched"):
            continue
        total_count += 1
        code = str(enriched.get("store_code") or "").strip()
        store_name = str(enriched.get("store") or "").strip()
        raw_vin = str(enriched.get("vin") or "").strip().upper()
        if limit is None or len(raw_items) < limit:
            raw_items.append(
                {
                    "vin": raw_vin,
                    "owner_id": str(enriched.get("owner_id") or "").strip(),
                    "customer_name": str(enriched.get("customer_name") or "").strip(),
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
    linked_items = enrich_records_entity_links(raw_items, host_header=host_hdr)
    items = [
        {
            "vin": it["vin"],
            "full_vin": it["vin"],
            "masked_vin": it["vin"],
            "owner_id": it.get("owner_id") or "",
            "customer_name": it.get("customer_name") or "",
            "vehicle_url": it.get("vehicle_url") or "",
            "owner_url": it.get("owner_url") or "",
            "store_code": it["store_code"],
            "store": it["store"],
            "store_name": it["store_name"],
            "delivery_date": it["delivery_date"],
            "due_date": it["due_date"],
        }
        for it in linked_items
    ]
    grouped = sorted(groups.values(), key=lambda item: (-item["count"], item["store_code"]))
    counts = {item["store_code"]: item["count"] for item in grouped}
    return jsonify(
        {
            "ok": True,
            "dataset_id": ds_id,
            "cohort_id": ds_id,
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


# ==================== 回访底表导入与历史兼容数据集 API ====================


@app.post("/api/upload")
def api_upload():
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权上传数据"}), 403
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
        sync_default_delivery_to_groups(load_vehicles(), delivery_headers=load_delivery_headers(), source=dest.name)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, **result, "path": dest.name})


DUAL_UPLOAD_FIELDS = (
    ("relation", "① 客户车辆关系"),
    ("delivery", "② 车辆交付明细"),
)


def _safe_upload_name(filename: str) -> str:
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
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权操作"}), 403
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
                rel_dest, rel_name = _save_uploaded_xlsx("relation", "① 客户车辆关系", stamp)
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
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权操作"}), 403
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
                rel_dest, rel_name = _save_uploaded_xlsx("relation", "① 客户车辆关系", stamp)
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
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权操作"}), 403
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
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权操作"}), 403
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
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权导入数据"}), 403
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    reuse_rel = _truthy_form(request.form.get("reuse_relation"))
    expand_tpl = _truthy_form(request.form.get("expand_template"))
    try:
        custom_field = "custom" if request.files.get("custom") else "delivery"
        custom_dest, custom_name = _save_uploaded_xlsx(custom_field, "② 业务数据表", stamp)
        rel_dest: Path | None = None
        rel_name = ""
        if not reuse_rel:
            rel_dest, rel_name = _save_uploaded_xlsx("relation", "① 客户车辆关系", stamp)
        result = import_into_dataset(
            dataset_id,
            custom_path=custom_dest,
            custom_display_name=custom_name,
            relation_path=rel_dest,
            relation_display_name=rel_name,
            reuse_relation=reuse_rel,
            expand_template=expand_tpl,
        )
        if dataset_id == DEFAULT_DATASET_ID:
            sync_default_delivery_to_groups(
                load_vehicles(),
                delivery_headers=load_delivery_headers(),
                source=custom_name,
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
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权操作"}), 403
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
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权上传回访底表"}), 403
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
            sync_default_delivery_to_groups(
                load_vehicles(),
                delivery_headers=load_delivery_headers(),
                source=orig_names["delivery"],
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


# ==================== 同步、设置与调度执行 API ====================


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
                    load_survey_participation(), _vehicles_for_app(DEFAULT_COHORT_ID)
                ),
            }
        ), 400
    return jsonify(
        {
            **result,
            "survey_participation": participation_summary(participation, _vehicles_for_app(DEFAULT_COHORT_ID)),
        }
    )


@app.get("/api/settings")
def api_settings_get():
    settings = load_settings()
    return jsonify({"ok": True, "settings": sanitize_settings_for_ui(settings), "feishu_todo": get_todo_config(settings)})


@app.post("/api/settings")
def api_settings():
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权修改配置"}), 403
    body = request.get_json(silent=True) or {}
    try:
        settings = save_settings(body)
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "settings": sanitize_settings_for_ui(settings), "feishu_todo": get_todo_config(settings)})


@app.post("/api/run")
def api_run():
    body = request.get_json(silent=True) or {}
    dry_run = bool(body.get("dry_run"))
    if not dry_run and not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权触发真实发送"}), 403
    rule_id = (body.get("rule_id") or "").strip() or None
    dataset_id = (body.get("cohort_id") or body.get("dataset_id") or "").strip() or None
    entity_type = (body.get("entity_type") or "").strip().lower() or None
    try:
        result = run_reminders(
            day=body.get("date"),
            dry_run=dry_run,
            force=bool(body.get("force")),
            rule_id=rule_id,
            dataset_id=dataset_id,
            entity_type=entity_type,
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400
    if isinstance(result.get("items"), list):
        for r_it in result["items"]:
            if isinstance(r_it, dict) and isinstance(r_it.get("recipients"), list):
                r_it["recipients"] = strip_staff_recipient_phones(r_it["recipients"])
    return jsonify(mask_sensitive_obj(result))


@app.post("/api/scheduler/start")
def api_scheduler_start():
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权操作定时调度"}), 403
    try:
        start_scheduler()
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "scheduler": scheduler_status()})


@app.post("/api/scheduler/stop")
def api_scheduler_stop():
    if not _can_edit_nss():
        return jsonify({"ok": False, "error": "当前账号无权操作定时调度"}), 403
    stop_scheduler()
    return jsonify({"ok": True, "scheduler": scheduler_status()})


@app.get("/api/logs")
def api_logs():
    if _effective_nss_role() == "store":
        return jsonify({"ok": True, "items": []})
    return jsonify({"ok": True, "items": recent_logs()})


def _bootstrap() -> None:
    sync_unified_config_to_heroclaw()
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
        print("[nss] 定时已启动（00:00 同步 / 按通知管理规则触发）")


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
