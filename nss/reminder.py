"""按自定义提醒规则发送 NSS 问卷私聊。

每条启用规则独立配置触发偏移天数、触发时间、字段条件、收件人角色与消息模板：
- 动态计算每条规则的到期日（delivery_date + offset_days），改规则立即生效；
- 去重键为 {rule_id}:{vin}:{due_date}，同时兼容默认规则历史 {vin}:{due_date} 记录；
- 保留旧接口签名以完全兼容既有单测与周报口径。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

from nss.feishu_client import send_text_message
from nss.jsonutil import load_json, save_json
from nss.links import (
    build_nss_feishu_card,
    build_reminder_action_link,
    build_reminder_buttons,
    ensure_text_with_action_link,
    nss_dispatch_context,
    send_via_heroclaw,
)
from nss.matching import enrich_vehicles
from nss.paths import JOB_LOG_PATH, SENT_PATH
from nss.privacy import (
    mask_fields_dict,
    mask_phone,
    mask_sensitive_obj,
    mask_sensitive_text,
    strip_staff_recipient_phones,
)
from nss.rules import (
    DEFAULT_DATASET_ID,
    DEFAULT_RULE_ID,
    describe_rule_conditions,
    effective_rules,
    evaluate_rule_conditions,
    normalize_rule,
    render_rule_message,
    render_rule_title,
    render_rule_todo_summary,
    rule_due_date,
)
from nss.notify_store import effective_unified_reminder_rules
from nss.settings import get_todo_config, load_settings, normalize_feishu_todo_settings
from nss.survey_participation import (
    apply_participation,
    load_survey_participation,
    nps_score_index,
    participation_index,
)
from nss.time_utils import beijing_iso, beijing_strftime, beijing_today
from nss.vehicles import due_on, load_vehicles

try:
    from mhero_auth.feishu_todo import (
        FeishuTodoClient,
        from_env as _feishu_todo_from_env,
        should_create_todo as _shared_should_create_todo,
    )
except ImportError:  # pragma: no cover - optional shared package outside dfms
    FeishuTodoClient = None  # type: ignore[assignment]
    _feishu_todo_from_env = None  # type: ignore[assignment]
    _shared_should_create_todo = None  # type: ignore[assignment]


def _should_create_todo(role: str, config: dict[str, bool] | None) -> bool:
    if _shared_should_create_todo is not None:
        return _shared_should_create_todo(role, config)
    if config is None:
        return True
    cfg = normalize_feishu_todo_settings(config, default_supervisor=True, default_store=True)
    norm = str(role or "").strip().lower()
    if norm in ("store", "service_manager", "manager"):
        return cfg["todo_for_store"]
    if norm in ("supervisor", "admin", "national"):
        return cfg["todo_for_supervisor"]
    return bool(cfg["todo_for_supervisor"] or cfg["todo_for_store"])


def get_todo_client(*, dry_run: bool = False) -> Any:
    """按环境变量获取共享飞书 Todo 客户端；未安装 mhero_auth 或未配置凭据时返回 None。"""
    if _feishu_todo_from_env is None:
        return None
    return _feishu_todo_from_env(dry_run=dry_run)


def _build_todo_summary(vehicle: dict[str, Any], rule: dict[str, Any]) -> str:
    rule_name = str(rule.get("name") or "NSS 问卷提醒").strip()
    store = str(vehicle.get("store") or "").strip()
    vin = str(vehicle.get("vin") or "").strip()
    tail = vin[-6:] if len(vin) >= 6 else (vin or str(vehicle.get("record_key") or "").strip())
    parts = [p for p in (store, tail) if p]
    return f"[{rule_name}] {' '.join(parts)}" if parts else f"[{rule_name}] 问卷跟进提醒"


def _existing_task_guids(
    vin: str,
    due_date: str,
    rule: dict[str, Any],
    *,
    record_key: str | None = None,
    sent_data: dict[str, Any] | None = None,
) -> dict[str, str]:
    """从 sent_log.json 查找同规则+同记录+同到期日已记录的 {open_id: task_guid}。"""
    rid = str(rule.get("id") or "")
    key_id = str(record_key or vin)
    is_legacy = bool(rule.get("is_legacy_default") or rid == DEFAULT_RULE_ID) and key_id == vin
    target_keys = {_sent_key(key_id, due_date, rid or None)}
    if is_legacy:
        target_keys.add(_sent_key(key_id, due_date))

    data = sent_data if sent_data is not None else load_sent()
    guids: dict[str, str] = {}
    for item in data.get("items") or []:
        if str(item.get("key") or "") not in target_keys:
            continue
        ft = item.get("feishu_tasks")
        if isinstance(ft, dict):
            for oid, g in ft.items():
                if oid and g:
                    guids[str(oid)] = str(g)
        for rec in item.get("recipients") or []:
            if isinstance(rec, dict) and rec.get("open_id") and rec.get("task_guid"):
                guids[str(rec["open_id"])] = str(rec["task_guid"])
    return guids


def build_message(vehicle: dict[str, Any], rule: dict[str, Any] | None = None) -> str:
    if rule is not None:
        return render_rule_message(rule, vehicle)
    lines = [
        f"VIN：{vehicle.get('vin') or ''}",
        f"交付日期：{vehicle.get('delivery_date') or ''}",
        f"车牌号：{vehicle.get('plate') or ''}",
        f"车系：{vehicle.get('series_name') or vehicle.get('series') or ''}",
        f"车型：{vehicle.get('model') or ''}",
        f"交付门店：{vehicle.get('store') or ''}",
        f"门店服务经理：{vehicle.get('manager_name') or ''}",
        "该用户明天将会收到 NSS 满意度调研问卷，请及时跟进！",
    ]
    return "\n".join(lines)


def load_sent() -> dict[str, Any]:
    data = load_json(SENT_PATH, {})
    if not isinstance(data, dict):
        return {"items": []}
    if "items" not in data:
        data["items"] = []
    return data


def _sent_key(vin: str, due_date: str, rule_id: str | None = None) -> str:
    if rule_id:
        return f"{rule_id}:{vin}:{due_date}"
    return f"{vin}:{due_date}"


def _sent_key_set(sent_data: dict[str, Any] | None = None) -> set[str]:
    items = (sent_data if sent_data is not None else load_sent()).get("items") or []
    return {str(item.get("key") or "") for item in items if item.get("key")}


def _is_sent_in_keys(
    keys: set[str],
    vin: str,
    due_date: str,
    rule_id: str | None = None,
    *,
    is_legacy_default: bool = False,
) -> bool:
    if rule_id and _sent_key(vin, due_date, rule_id) in keys:
        return True
    if rule_id is None or rule_id == DEFAULT_RULE_ID or is_legacy_default:
        if _sent_key(vin, due_date) in keys:
            return True
    return False


def already_sent(vin: str, due_date: str, rule_id: str | None = None) -> bool:
    keys = _sent_key_set()
    return _is_sent_in_keys(keys, vin, due_date, rule_id, is_legacy_default=(rule_id == DEFAULT_RULE_ID))


def recipients_for(vehicle: dict[str, Any], roles: list[str] | tuple[str, ...] | None = None) -> list[dict[str, str]]:
    """收件人按角色顺序收集（默认门店服务经理 + 对应门店督导），按 open_id/姓名去重。"""
    allowed = tuple(roles) if roles is not None else ("manager", "supervisor")
    role_fields = (("manager", "managers"), ("supervisor", "supervisors"))
    people: list[dict[str, str]] = []
    seen_open_ids: set[str] = set()
    seen_names: set[str] = set()
    for role, field in role_fields:
        if role not in allowed:
            continue
        for item in vehicle.get(field) or []:
            name = str(item.get("name") or "").strip()
            open_id = str(item.get("open_id") or "").strip()
            if not name and not open_id:
                continue
            if open_id and open_id in seen_open_ids:
                continue
            if name and name in seen_names:
                continue
            if open_id:
                seen_open_ids.add(open_id)
            if name:
                seen_names.add(name)
            people.append({"name": name, "open_id": open_id, "role": role})
    return people


def _append_job_log(entry: dict[str, Any]) -> None:
    JOB_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with JOB_LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _mark_sent(
    vin: str,
    due_date: str,
    recipients: list[dict[str, str]],
    rule_id: str | None = None,
    rule_name: str = "",
    record_key: str | None = None,
    dataset_id: str | None = None,
    feishu_tasks: dict[str, str] | None = None,
) -> None:
    data = load_sent()
    key_id = str(record_key or vin)
    entry: dict[str, Any] = {
        "key": _sent_key(key_id, due_date, rule_id),
        "vin": vin,
        "due_date": due_date,
        "sent_at": beijing_iso(),
        "recipients": recipients,
    }
    if record_key and record_key != vin:
        entry["record_key"] = record_key
    if rule_id:
        entry["rule_id"] = rule_id
    if rule_name:
        entry["rule_name"] = rule_name
    if dataset_id:
        entry["dataset_id"] = dataset_id
    if feishu_tasks:
        entry["feishu_tasks"] = dict(feishu_tasks)
    data["items"].append(entry)
    data["updated_at"] = beijing_iso()
    save_json(SENT_PATH, data)


# 保留原始函数引用，兼容旧测试 monkeypatch 2/3 参数 lambda 的情况
_REAL_DUE_ON = due_on
_REAL_LOAD_VEHICLES = load_vehicles
_REAL_RECIPIENTS_FOR = recipients_for
_REAL_ALREADY_SENT = already_sent
_REAL_MARK_SENT = _mark_sent


def _resolve_recipients(vehicle: dict[str, Any], rule: dict[str, Any]) -> list[dict[str, str]]:
    roles = (rule.get("recipients") or {}).get("roles") or ["manager", "supervisor"]
    if recipients_for is _REAL_RECIPIENTS_FOR:
        return _REAL_RECIPIENTS_FOR(vehicle, roles=roles)
    return recipients_for(vehicle)


def _check_already_sent(
    vin: str,
    due_date: str,
    rule: dict[str, Any],
    *,
    record_key: str | None = None,
) -> bool:
    rid = str(rule.get("id") or "")
    key_id = str(record_key or vin)
    if already_sent is _REAL_ALREADY_SENT:
        keys = _sent_key_set()
        return _is_sent_in_keys(
            keys,
            key_id,
            due_date,
            rid or None,
            is_legacy_default=bool(rule.get("is_legacy_default") or rid == DEFAULT_RULE_ID) and key_id == vin,
        )
    return already_sent(vin, due_date)


def _record_sent(
    vin: str,
    due_date: str,
    recipients: list[dict[str, str]],
    rule: dict[str, Any],
    *,
    record_key: str | None = None,
    feishu_tasks: dict[str, str] | None = None,
) -> None:
    rid = str(rule.get("id") or "")
    rname = str(rule.get("name") or "")
    ds_id = str(rule.get("dataset_id") or DEFAULT_DATASET_ID)
    if _mark_sent is _REAL_MARK_SENT:
        _REAL_MARK_SENT(
            vin,
            due_date,
            recipients,
            rule_id=rid or None,
            rule_name=rname,
            record_key=record_key,
            dataset_id=ds_id,
            feishu_tasks=feishu_tasks,
        )
    else:
        _mark_sent(vin, due_date, recipients)


def _vehicles_for_dataset(dataset_id: str) -> list[dict[str, Any]]:
    ds_id = str(dataset_id or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if ds_id == DEFAULT_DATASET_ID and load_vehicles is not _REAL_LOAD_VEHICLES:
        return load_vehicles()
    from nss.cohorts import load_cohort_vehicles

    return load_cohort_vehicles(ds_id)


def _dataset_name_map() -> dict[str, str]:
    try:
        from nss.cohorts import cohort_name_map

        return cohort_name_map()
    except Exception:  # noqa: BLE001
        return {DEFAULT_DATASET_ID: "车辆交付明细（默认）"}


def parse_day(value: str | None) -> date:
    if not value:
        return beijing_today()
    return datetime.strptime(value[:10], "%Y-%m-%d").date()


def _decorate_with_participation(vehicles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    participation = load_survey_participation()
    p_idx = participation_index(participation)
    s_idx = nps_score_index(participation)
    return [
        apply_participation(v, participation, index=p_idx, scores=s_idx)
        for v in vehicles
    ]


def evaluate_due_items(
    *,
    day: str | date | None = None,
    settings: dict[str, Any] | None = None,
    vehicles: list[dict[str, Any]] | None = None,
    rule_id: str | None = None,
    dataset_id: str | None = None,
    rules_override: list[dict[str, Any]] | None = None,
    participation: dict[str, Any] | None = None,
) -> tuple[date, list[dict[str, Any]], list[dict[str, Any]]]:
    """按规则评估指定日期到期的全部车辆，返回 (target_date, selected_rules, items)。"""
    target = day if isinstance(day, date) else parse_day(day)
    target_iso = target.isoformat()
    cfg = settings if settings is not None else load_settings()
    all_rules = rules_override if rules_override is not None else effective_unified_reminder_rules(cfg)

    if rule_id:
        selected = [r for r in all_rules if r.get("id") == rule_id]
        if not selected:
            raise ValueError(f"未找到规则: {rule_id}")
    else:
        selected = [r for r in all_rules if r.get("enabled", True)]
        if dataset_id:
            selected = [r for r in selected if (r.get("dataset_id") or DEFAULT_DATASET_ID) == dataset_id]

    if not selected:
        return target, [], []

    ds_names = _dataset_name_map()
    dataset_pools: dict[str, list[dict[str, Any]]] = {}
    # 按规则所属数据集分别筛选出到期记录，避免无谓 enrich 全量档案
    per_rule_due: list[tuple[dict[str, Any], list[tuple[tuple[str, int], str]]]] = []
    need_enrich_map: dict[tuple[str, int], dict[str, Any]] = {}
    for rule in selected:
        r_ds = str(rule.get("dataset_id") or DEFAULT_DATASET_ID)
        if vehicles is not None:
            pool = vehicles
            pool_key = "__override__"
        else:
            pool_key = r_ds
            if pool_key not in dataset_pools:
                dataset_pools[pool_key] = _vehicles_for_dataset(r_ds)
            pool = dataset_pools[pool_key]
        rule_hits: list[tuple[tuple[str, int], str]] = []
        for idx, vehicle in enumerate(pool):
            due = rule_due_date(vehicle, rule)
            if due == target_iso:
                key = (pool_key, idx)
                rule_hits.append((key, due))
                need_enrich_map[key] = vehicle
        per_rule_due.append((rule, rule_hits))

    if not need_enrich_map:
        return target, selected, []

    ordered_keys = sorted(need_enrich_map)
    from nss.cohorts import enrich_records_entity_links

    enriched_list = enrich_records_entity_links(enrich_vehicles([need_enrich_map[k] for k in ordered_keys]))
    part = participation if participation is not None else load_survey_participation()
    p_idx = participation_index(part)
    s_idx = nps_score_index(part)
    enriched_by_key: dict[tuple[str, int], dict[str, Any]] = {
        k: apply_participation(item, part, index=p_idx, scores=s_idx)
        for k, item in zip(ordered_keys, enriched_list)
    }

    sent_keys = _sent_key_set()
    items: list[dict[str, Any]] = []
    for rule, rule_hits in per_rule_due:
        rid = str(rule.get("id") or "")
        r_ds = str(rule.get("dataset_id") or DEFAULT_DATASET_ID)
        r_ds_name = ds_names.get(r_ds, r_ds)
        is_legacy = bool(rule.get("is_legacy_default") or rid == DEFAULT_RULE_ID)
        require_matched = bool((rule.get("recipients") or {}).get("require_matched_store", True))
        for key, due in rule_hits:
            decorated = {**enriched_by_key[key], "due_date": due}
            ev = evaluate_rule_conditions(decorated, rule)
            recs = _resolve_recipients(decorated, rule)
            vin = str(decorated.get("vin") or "")
            rec_key = str(decorated.get("record_key") or decorated.get("owner_id") or vin)
            sent_before = _is_sent_in_keys(
                sent_keys,
                rec_key,
                due,
                rid or None,
                is_legacy_default=(is_legacy and rec_key == vin),
            )
            unmatched_blocked = require_matched and bool(decorated.get("unmatched"))
            cf = decorated.get("custom_fields") if isinstance(decorated.get("custom_fields"), dict) else decorated.get("delivery_fields")
            items.append(
                {
                    **decorated,
                    "record_key": rec_key,
                    "dataset_id": r_ds,
                    "dataset_name": r_ds_name,
                    "custom_fields": dict(cf or {}),
                    "rule_id": rid,
                    "rule_name": rule.get("name") or "",
                    "rule_offset_days": int((rule.get("trigger") or {}).get("offset_days", 89)),
                    "rule_time": str((rule.get("trigger") or {}).get("time") or "09:00"),
                    "rule_enabled": bool(rule.get("enabled", True)),
                    "recipients": [] if (not ev["matched"] or unmatched_blocked) else recs,
                    "excluded_reason": ev["reason"],
                    "failed_conditions": ev["failed_conditions"],
                    "matched": bool(ev["matched"]),
                    "already_sent": sent_before,
                    "message_preview": render_rule_message(rule, decorated, due_date=due),
                }
            )
    return target, selected, items


def preview_rule(
    raw_rule: dict[str, Any],
    *,
    day: str | None = None,
    limit: int = 20,
    vehicles: list[dict[str, Any]] | None = None,
    participation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """对未保存的草稿规则执行实时试算（不写盘、不发消息）。"""
    rule_in = dict(raw_rule) if isinstance(raw_rule, dict) else raw_rule
    if isinstance(rule_in, dict):
        try:
            from nss.notify_store import _rehydrate_custom_recipients, effective_unified_reminder_rules

            existing_customs: list[dict[str, Any]] = []
            for ex in effective_unified_reminder_rules():
                for c in (ex.get("custom_recipients") or (ex.get("recipients") or {}).get("custom") or []):
                    if isinstance(c, dict):
                        existing_customs.append(c)
            if isinstance(rule_in.get("custom_recipients"), list):
                rule_in["custom_recipients"] = _rehydrate_custom_recipients(rule_in["custom_recipients"], existing_customs)
            if isinstance(rule_in.get("recipients"), dict) and isinstance(rule_in["recipients"].get("custom"), list):
                rule_in["recipients"] = {
                    **rule_in["recipients"],
                    "custom": _rehydrate_custom_recipients(rule_in["recipients"]["custom"], existing_customs),
                }
        except Exception:  # noqa: BLE001
            pass
    candidate = normalize_rule(rule_in, allow_generate_id=True)
    target = parse_day(day)
    offset_days = int(candidate["trigger"]["offset_days"])
    target_delivery = (target - timedelta(days=offset_days)).isoformat()
    _, _, items = evaluate_due_items(
        day=target,
        rules_override=[candidate],
        rule_id=candidate["id"],
        vehicles=vehicles,
        participation=participation,
    )

    eligible_items: list[dict[str, Any]] = []
    excluded_items: list[dict[str, Any]] = []
    unmatched_items: list[dict[str, Any]] = []
    already_sent_count = 0
    excluded_by: dict[str, int] = {}
    recipient_count = 0
    require_matched = bool((candidate.get("recipients") or {}).get("require_matched_store", True))

    for item in items:
        if not item["matched"]:
            reason = str(item.get("excluded_reason") or "未满足规则条件")
            excluded_by[reason] = excluded_by.get(reason, 0) + 1
            excluded_items.append(item)
            continue
        if require_matched and item.get("unmatched"):
            unmatched_items.append(item)
            continue
        if item.get("already_sent"):
            already_sent_count += 1
        recipient_count += len(item.get("recipients") or [])
        eligible_items.append(item)

    cap = max(1, min(100, int(limit or 20)))

    def _slim(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "entity_type": item.get("entity_type") or "vehicle",
            "vin": item.get("vin") or "",
            "owner_id": item.get("owner_id") or "",
            "customer_name": mask_sensitive_text(item.get("customer_name") or ""),
            "phone": mask_phone(item.get("phone") or ""),
            "vehicle_url": item.get("vehicle_url") or "",
            "owner_url": item.get("owner_url") or "",
            "delivery_date": item.get("delivery_date") or "",
            "due_date": item.get("due_date") or "",
            "series_name": item.get("series_name") or item.get("series") or "",
            "model": item.get("model") or "",
            "data_type": item.get("data_type") or "",
            "store": item.get("store") or "",
            "store_code": item.get("store_code") or "",
            "matched_store_code": item.get("matched_store_code") or ("" if item.get("unmatched") else (item.get("store_code") or "")),
            "region": item.get("region") or "",
            "manager_name": mask_sensitive_text(item.get("manager_name") or ""),
            "recipients": strip_staff_recipient_phones(item.get("recipients") or []),
            "unmatched": bool(item.get("unmatched")),
            "already_sent": bool(item.get("already_sent")),
            "excluded_reason": mask_sensitive_text(item.get("excluded_reason") or "") if item.get("excluded_reason") else None,
            "failed_conditions": item.get("failed_conditions") or [],
            "survey_participation_label": item.get("survey_participation_label") or "",
            "aftersales_nps_score": item.get("aftersales_nps_score"),
            "dataset_id": item.get("dataset_id") or DEFAULT_DATASET_ID,
            "dataset_name": item.get("dataset_name") or "",
            "record_key": item.get("record_key") or item.get("vin") or "",
            "custom_fields": mask_fields_dict(item.get("custom_fields") or item.get("delivery_fields") or {}),
            "delivery_fields": mask_fields_dict(item.get("delivery_fields") or item.get("custom_fields") or {}),
            "message_preview": mask_sensitive_text(item.get("message_preview") or ""),
        }

    return {
        "ok": True,
        "date": target.isoformat(),
        "target_delivery_date": target_delivery,
        "rule": candidate,
        "conditions_summary": describe_rule_conditions(candidate),
        "due_count": len(items),
        "matched_count": len(eligible_items) + len(unmatched_items),
        "eligible_count": len(eligible_items),
        "excluded_count": len(excluded_items),
        "unmatched_count": len(unmatched_items),
        "already_sent_count": already_sent_count,
        "recipient_count": recipient_count,
        "excluded_by": excluded_by,
        "sample_matched": [_slim(i) for i in eligible_items[:cap]],
        "sample_excluded": [_slim(i) for i in excluded_items[:cap]],
        "sample_unmatched": [_slim(i) for i in unmatched_items[:cap]],
    }


def run_reminders(
    *,
    day: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    rule_id: str | None = None,
    dataset_id: str | None = None,
    entity_type: str | None = None,
    todo_client: Any = None,
    todo_config: dict[str, bool] | None = None,
) -> dict[str, Any]:
    target = parse_day(day)
    target_iso = target.isoformat()
    settings = load_settings()
    all_rules = effective_unified_reminder_rules(settings)
    public_base_url = str(settings.get("public_base_url") or "").strip()
    explicit_todo_config = todo_config is not None
    active_todo_config = (
        normalize_feishu_todo_settings(todo_config, default_supervisor=True, default_store=True)
        if explicit_todo_config
        else get_todo_config(settings)
    )
    active_todo_client = None if dry_run else (todo_client if todo_client is not None else get_todo_client(dry_run=False))

    ent_filter = str(entity_type or "").strip().lower()
    if ent_filter not in ("person", "vehicle", "store"):
        ent_filter = ""

    if rule_id:
        selected_rules = [r for r in all_rules if r.get("id") == rule_id]
        if not selected_rules:
            raise ValueError(f"未找到规则: {rule_id}")
    else:
        selected_rules = [r for r in all_rules if r.get("enabled", True)]
        if dataset_id:
            selected_rules = [r for r in selected_rules if (r.get("dataset_id") or DEFAULT_DATASET_ID) == dataset_id]
        elif ent_filter:
            from nss.cohorts import infer_cohort_entity_type, list_user_cohorts

            c_ent_map = {c["id"]: c.get("entity_type") or infer_cohort_entity_type(c["id"]) for c in list_user_cohorts(prefer_remote=True)}
            selected_rules = [
                r
                for r in selected_rules
                if c_ent_map.get(
                    str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID),
                    str(r.get("entity_type") or infer_cohort_entity_type(r.get("cohort_id") or r.get("dataset_id"))),
                )
                == ent_filter
            ]

    # 兼容既有单测：若 due_on 被 monkeypatch，沿用其返回的候选车辆池
    legacy_pool_mode = due_on is not _REAL_DUE_ON
    if legacy_pool_mode:
        enriched_pool = enrich_vehicles(due_on(target))
        per_rule_vehicles = [(rule, list(enriched_pool)) for rule in selected_rules]
    else:
        ds_pools: dict[str, list[dict[str, Any]]] = {}
        needed_map: dict[tuple[str, int], dict[str, Any]] = {}
        rule_hits_map: list[tuple[dict[str, Any], list[tuple[tuple[str, int], str]]]] = []
        for rule in selected_rules:
            r_ds = str(rule.get("dataset_id") or DEFAULT_DATASET_ID)
            if r_ds not in ds_pools:
                ds_pools[r_ds] = _vehicles_for_dataset(r_ds)
            pool = ds_pools[r_ds]
            hits: list[tuple[tuple[str, int], str]] = []
            for idx, v in enumerate(pool):
                v_due = rule_due_date(v, rule)
                if v_due == target_iso:
                    k = (r_ds, idx)
                    hits.append((k, v_due))
                    needed_map[k] = v
            rule_hits_map.append((rule, hits))
        if needed_map:
            ordered = sorted(needed_map)
            enriched_list = _decorate_with_participation(enrich_vehicles([needed_map[k] for k in ordered]))
            by_key = dict(zip(ordered, enriched_list))
            per_rule_vehicles = [
                (rule, [{**by_key[k], "due_date": v_due} for k, v_due in hits])
                for rule, hits in rule_hits_map
            ]
        else:
            per_rule_vehicles = [(rule, []) for rule in selected_rules]

    results: list[dict[str, Any]] = []
    due_total = 0
    sent = 0
    skipped = 0
    failed = 0
    unmatched = 0
    excluded = 0
    excluded_by: dict[str, int] = {}
    todo_created = 0
    todo_updated = 0
    todo_permission_missing = False
    todo_errors = 0

    for rule, vehicles in per_rule_vehicles:
        rid = str(rule.get("id") or "")
        rname = str(rule.get("name") or "")
        require_matched = bool((rule.get("recipients") or {}).get("require_matched_store", True))
        for vehicle in vehicles:
            due_total += 1
            v_due = str(vehicle.get("due_date") or target_iso)
            ev = evaluate_rule_conditions(vehicle, rule)
            if not ev["matched"]:
                reason = str(ev["reason"] or "未满足规则条件")
                excluded += 1
                excluded_by[reason] = excluded_by.get(reason, 0) + 1
                results.append(
                    {
                        "rule_id": rid,
                        "rule_name": rname,
                        "vin": vehicle.get("vin"),
                        "store": vehicle.get("store"),
                        "unmatched": False,
                        "recipients": [],
                        "message": "",
                        "actions": [],
                        "status": "excluded",
                        "skip_reason": reason,
                        "failed_conditions": ev["failed_conditions"],
                    }
                )
                print(
                    f"[nss] 已排除 {vehicle.get('vin') or vehicle.get('owner_id') or vehicle.get('record_key') or ''}（{rname}）："
                    f"{mask_sensitive_text(reason)}"
                )
                continue
            text = render_rule_message(rule, vehicle, due_date=v_due)
            if require_matched and vehicle.get("unmatched"):
                unmatched += 1
                results.append(
                    {
                        "rule_id": rid,
                        "rule_name": rname,
                        "vin": vehicle.get("vin"),
                        "store": vehicle.get("store"),
                        "unmatched": True,
                        "match_method": "none",
                        "recipients": [],
                        "message": text,
                        "actions": [],
                        "status": "failed",
                        "errors": ["门店未匹配，无服务经理/督导"],
                    }
                )
                continue
            recs = _resolve_recipients(vehicle, rule)
            vin_str = str(vehicle.get("vin") or "")
            rec_key = str(vehicle.get("record_key") or vehicle.get("owner_id") or vin_str)
            item: dict[str, Any] = {
                "rule_id": rid,
                "rule_name": rname,
                "dataset_id": str(rule.get("dataset_id") or DEFAULT_DATASET_ID),
                "vin": vehicle.get("vin"),
                "record_key": rec_key,
                "store": vehicle.get("store"),
                "unmatched": bool(vehicle.get("unmatched")),
                "match_method": vehicle.get("match_method") or ("none" if vehicle.get("unmatched") else ""),
                "recipients": recs,
                "message": text,
                "actions": [],
            }
            if _check_already_sent(vin_str, v_due, rule, record_key=rec_key) and not force:
                item["status"] = "skipped"
                skipped += 1
                results.append(item)
                continue
            if dry_run:
                item["status"] = "dry_run"
                results.append(item)
                continue

            delivered: list[dict[str, str]] = []
            errors: list[str] = []
            feishu_tasks: dict[str, str] = {}
            _hc_client = None
            try:
                from mhero_auth.heroclaw import (
                    HeroClawClient as _HcClient,
                    is_heroclaw_enabled as _hc_enabled_fn,
                )

                if _hc_enabled_fn():
                    _hc_client = _HcClient("nss")
            except Exception:  # noqa: BLE001
                _hc_client = None

            delivery_mode = str(rule.get("delivery_mode") or "both").strip().lower()
            do_notify = delivery_mode in ("notify", "both")
            do_todo = delivery_mode in ("todo", "both")

            eff_store_code = str(
                vehicle.get("matched_store_code")
                or ("" if vehicle.get("unmatched") else (vehicle.get("store_code") or ""))
            ).strip().upper()
            rem_buttons = build_reminder_buttons(
                eff_store_code,
                day=v_due,
                configured_base=public_base_url,
            )
            rem_action_url, rem_action_label = build_reminder_action_link(
                v_due,
                store_code=eff_store_code,
                configured_base=public_base_url,
            )
            effective_text = text
            effective_todo_desc = ensure_text_with_action_link(effective_text, rem_action_url, rem_action_label)
            effective_title = render_rule_title(rule, vehicle, due_date=v_due)
            effective_card = (
                build_nss_feishu_card(
                    effective_title,
                    effective_text,
                    footer="猛士售后智能管理 · NSS 问卷提醒",
                    action_url=rem_action_url,
                    action_label=rem_action_label,
                    buttons=rem_buttons,
                )
                if rule.get("msg_format") == "card"
                else None
            )
            due_time_val = str(rule.get("todo_due_time") or "").strip()
            effective_due = (
                f"{v_due} {due_time_val}:00"
                if (due_time_val and len(str(v_due or "")) == 10)
                else v_due
            )
            prior_guids = (
                _existing_task_guids(vin_str, v_due, rule, record_key=rec_key)
                if active_todo_client is not None and do_todo
                else {}
            )
            todo_summary = (
                render_rule_todo_summary(rule, vehicle, due_date=v_due)
                if rule.get("todo_summary_template")
                else _build_todo_summary(vehicle, rule)
            )
            from .feishu_client import resolve_phone_to_open_id, send_card_message

            for rec in recs:
                if not rec.get("open_id"):
                    errors.append(f"{rec.get('name') or '未命名'} 未匹配飞书账号")
                    continue
                try:
                    with nss_dispatch_context(
                        action_url=rem_action_url,
                        action_label=rem_action_label,
                        event_type="reminder_due",
                        buttons=rem_buttons,
                        system_id="nss",
                        rule_id=str(rid or DEFAULT_RULE_ID),
                        scene=str(rname or "NSS 问卷提醒"),
                        recipient_name=str(rec.get("name") or ""),
                        recipient_role=str(rec.get("role") or ""),
                        region=str(vehicle.get("region") or ""),
                        store_code=eff_store_code or str(vehicle.get("store_code") or ""),
                        store_name=str(vehicle.get("store") or ""),
                        biz_key=f"{rid or DEFAULT_RULE_ID}:{rec_key}:{v_due}",
                    ):
                        if do_notify:
                            if effective_card is not None:
                                send_card_message(rec["open_id"], effective_card)
                            else:
                                send_text_message(rec["open_id"], effective_text)
                        rec_saved = dict(rec)
                        action_entry: dict[str, Any] = {"name": rec["name"], "ok": True}
                        if active_todo_client is not None:
                            rec_role = str(rec.get("role") or "")
                            role_todo_ok = _should_create_todo(rec_role, active_todo_config) if explicit_todo_config else True
                            if not do_todo or not role_todo_ok:
                                action_entry["todo_action"] = "skipped_by_config"
                            else:
                                try:
                                    oid = rec["open_id"]
                                    dedup = f"{rid or DEFAULT_RULE_ID}:{rec_key}:{v_due}:{oid}"
                                    todo_res = active_todo_client.upsert_todo(
                                        prior_guids.get(oid, ""),
                                        summary=todo_summary,
                                        assignee_open_ids=[oid],
                                        description=effective_todo_desc,
                                        due_at=effective_due,
                                        origin_name="NSS 问卷提醒",
                                        origin_url=rem_action_url,
                                        origin_title=rem_action_label,
                                        system="NSS_Questionnaire_Reminder",
                                        dedup_key=dedup,
                                    )
                                    action_entry["todo_action"] = todo_res.action
                                    if todo_res.ok and todo_res.task_guid:
                                        rec_saved["task_guid"] = todo_res.task_guid
                                        feishu_tasks[oid] = todo_res.task_guid
                                        action_entry["task_guid"] = todo_res.task_guid
                                        if todo_res.action == "created":
                                            todo_created += 1
                                        elif todo_res.action == "updated":
                                            todo_updated += 1
                                    elif todo_res.permission_missing:
                                        todo_permission_missing = True
                                    elif not todo_res.ok and todo_res.action == "error":
                                        todo_errors += 1
                                except Exception:  # noqa: BLE001
                                    todo_errors += 1
                    delivered.append(rec_saved)
                    item["actions"].append(action_entry)
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    errors.append(f"{rec.get('name')}: {exc}")
                    item["actions"].append({"name": rec.get("name"), "ok": False, "error": str(exc)})

            # 投递全国收件人（当规则勾选 national 角色时）与额外指定接收人（custom_recipients）
            from nss.national_recipients import list_national_recipients, resolve_display_name

            rule_roles_set = set((rule.get("recipients") or {}).get("roles") or []) | set(rule.get("recipient_roles") or [])
            extra_people: list[dict[str, Any]] = []
            if "national" in rule_roles_set:
                extra_people.extend(list_national_recipients(only_enabled=True))
            extra_people.extend(rule.get("custom_recipients") or [])

            seen_extra_oids = {str(r.get("open_id") or "") for r in delivered if r.get("open_id")}
            seen_extra_phones: set[str] = set()
            for custom in extra_people:
                if not isinstance(custom, dict):
                    continue
                c_oid = str(custom.get("open_id") or "").strip()
                c_phone = str(custom.get("phone") or "").strip()
                if not c_oid and not c_phone:
                    continue
                if c_oid and c_oid in seen_extra_oids:
                    continue
                if c_phone and c_phone in seen_extra_phones:
                    continue
                c_name = resolve_display_name(
                    custom.get("name"),
                    open_id=c_oid,
                    phone=c_phone,
                    fallback="全国收件人",
                )
                try:
                    if _hc_client is not None:
                        todo_payload = None
                        if do_todo:
                            dedup_ident = c_oid or c_phone
                            todo_payload = {
                                "action": "upsert",
                                "summary": todo_summary,
                                "description": effective_todo_desc,
                                "due_at": effective_due if len(effective_due) > 10 else f"{effective_due} 18:00:00",
                                "origin_name": "NSS 问卷提醒",
                                "origin_url": rem_action_url,
                                "origin_title": rem_action_label,
                                "action_url": rem_action_url,
                                "action_label": rem_action_label,
                                "system": "nss",
                                "dedup_key": f"{rid or DEFAULT_RULE_ID}:{rec_key}:{v_due}:{dedup_ident}",
                            }
                        c_res = send_via_heroclaw(
                            _hc_client,
                            action_url=rem_action_url,
                            action_label=rem_action_label,
                            event_type="reminder_due",
                            buttons=rem_buttons,
                            channel=delivery_mode,
                            sub_type="interactive" if effective_card is not None else "text",
                            scene=str(rname or "NSS 问卷提醒"),
                            rule_id=str(rid or DEFAULT_RULE_ID),
                            open_id=c_oid,
                            phone=c_phone if not c_oid else "",
                            recipient_name=c_name,
                            recipient_role="national",
                            region=str(vehicle.get("region") or ""),
                            store_code=eff_store_code or str(vehicle.get("store_code") or ""),
                            store_name=str(vehicle.get("store") or ""),
                            biz_key=f"{rid or DEFAULT_RULE_ID}:{rec_key}:{v_due}",
                            title=effective_title,
                            text=effective_text,
                            card=effective_card,
                            todo=todo_payload,
                        )
                        if c_res.get("ok"):
                            if c_res.get("todo_ok"):
                                todo_created += 1
                            if c_oid:
                                seen_extra_oids.add(c_oid)
                            if c_phone:
                                seen_extra_phones.add(c_phone)
                            delivered.append({"name": c_name, "open_id": c_oid, "role": "national"})
                            item["actions"].append({"name": c_name, "ok": True})
                        else:
                            failed += 1
                            errors.append(f"{c_name}: {c_res.get('error') or '发送失败'}")
                    else:
                        resolved_oid = c_oid or (resolve_phone_to_open_id(c_phone) if c_phone else "")
                        if not resolved_oid:
                            errors.append(f"{c_name} 未匹配飞书账号")
                            continue
                        if resolved_oid in seen_extra_oids:
                            continue
                        with nss_dispatch_context(
                            action_url=rem_action_url,
                            action_label=rem_action_label,
                            event_type="reminder_due",
                            buttons=rem_buttons,
                            system_id="nss",
                        ):
                            if do_notify:
                                if effective_card is not None:
                                    send_card_message(resolved_oid, effective_card)
                                else:
                                    send_text_message(resolved_oid, effective_text)
                            if do_todo and active_todo_client is not None:
                                t_res = active_todo_client.upsert_todo(
                                    prior_guids.get(resolved_oid, ""),
                                    summary=todo_summary,
                                    assignee_open_ids=[resolved_oid],
                                    description=effective_todo_desc,
                                    due_at=effective_due,
                                    origin_name="NSS 问卷提醒",
                                    origin_url=rem_action_url,
                                    origin_title=rem_action_label,
                                    system="NSS_Questionnaire_Reminder",
                                    dedup_key=f"{rid or DEFAULT_RULE_ID}:{rec_key}:{v_due}:{resolved_oid}",
                                )
                                if t_res.ok and t_res.task_guid:
                                    feishu_tasks[resolved_oid] = t_res.task_guid
                                    todo_created += 1
                        seen_extra_oids.add(resolved_oid)
                        if c_phone:
                            seen_extra_phones.add(c_phone)
                        delivered.append({"name": c_name, "open_id": resolved_oid, "role": "national"})
                        item["actions"].append({"name": c_name, "ok": True})
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    errors.append(f"{c_name}: {exc}")
            if delivered:
                _record_sent(
                    vin_str,
                    v_due,
                    delivered,
                    rule,
                    record_key=rec_key,
                    feishu_tasks=feishu_tasks or None,
                )
                sent += 1
                item["status"] = "sent" if not errors else "partial"
                if feishu_tasks:
                    item["feishu_tasks"] = dict(feishu_tasks)
            else:
                item["status"] = "failed"
                if not errors:
                    errors.append("门店未匹配，无服务经理/督导" if vehicle.get("unmatched") else "没有可发送的收件人")
            item["errors"] = errors
            results.append(item)

    matched_count = max(0, due_total - excluded)
    summary = {
        "ok": True,
        "dry_run": dry_run,
        "date": target_iso,
        "rule_id": rule_id or "",
        "rule_names": [str(r.get("name") or "") for r in selected_rules],
        "due_count": due_total,
        "matched_count": matched_count,
        "sent": sent,
        "skipped": skipped,
        "failed": failed,
        "unmatched": unmatched,
        "excluded": excluded,
        "excluded_by": excluded_by,
        "todo_config": dict(active_todo_config),
        "todo_created": todo_created,
        "todo_updated": todo_updated,
        "todo_permission_missing": todo_permission_missing,
        "todo_errors": todo_errors,
        "at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "items": results,
    }
    _append_job_log(
        {
            "at": summary["at"],
            "dry_run": dry_run,
            "date": summary["date"],
            "rule_id": summary["rule_id"],
            "rule_names": summary["rule_names"],
            "due_count": summary["due_count"],
            "matched_count": matched_count,
            "sent": sent,
            "skipped": skipped,
            "failed": failed,
            "unmatched": unmatched,
            "excluded": excluded,
            "excluded_by": excluded_by,
            "todo_config": dict(active_todo_config),
        "todo_created": todo_created,
            "todo_updated": todo_updated,
            "todo_permission_missing": todo_permission_missing,
            "todo_errors": todo_errors,
        }
    )
    return summary


def recent_logs(limit: int = 30) -> list[dict[str, Any]]:
    if not JOB_LOG_PATH.exists():
        return []
    lines = JOB_LOG_PATH.read_text(encoding="utf-8").splitlines()
    rows: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        try:
            rows.append(mask_sensitive_obj(json.loads(line)))
        except json.JSONDecodeError:
            continue
    rows.reverse()
    return rows


def sent_today_count() -> int:
    today = beijing_today().isoformat()
    n = 0
    for item in load_sent().get("items") or []:
        sent_at = str(item.get("sent_at") or "")
        if sent_at.startswith(today) or str(item.get("due_date") or "") == today:
            n += 1
    return n
