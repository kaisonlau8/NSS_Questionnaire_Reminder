"""NSS 唯一「通知管理」统一规则存储、操作留痕、安全测试发送与 HeroClaw 控制台同步。

彻底消除此前 `/rules`（`settings.json`）与 `/notifications`（`heroclaw_notify_rules.json`）双配置源冲突：
- 所有「问卷回访提醒规则」（`trigger_type="delivery_offset_due"`，支持多规则、目标用户分群、多条件组合、偏移天数+每日触发时刻、
  接收角色+额外指定接收人、发送方式「仅发飞书通知 / 仅发飞书待办 / 同时发飞书通知与待办」、卡片/文本通知模板与待办模板）
  与「周报推送规则」（`trigger_type="weekly_nss_report"`）统一收归同一份数据源管理。
- `nss/reminder.py`、`nss/weekly_report.py`、`nss/scheduler.py`、`/notifications` 与 `/api/rules*` 100% 读写同一份配置，
  并在每次变更时记录操作人与时间、同步注册到 `HeroClaw 通知控制台`（`/api/v1/configs/nss`）。
"""

from __future__ import annotations

import copy
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
from typing import Any, Callable

from nss import paths as paths_mod
from nss import settings as settings_mod
from nss.cohorts import cohort_name_map, infer_cohort_entity_type, list_user_cohorts
from nss.jsonutil import load_json, save_json
from nss.links import (
    build_nss_feishu_card,
    build_reminder_action_link,
    build_reminder_buttons,
    build_weekly_report_action_link,
    build_weekly_report_buttons,
    ensure_text_with_action_link,
    nss_dispatch_context,
    resolve_nss_public_base,
    send_via_heroclaw,
)
from nss.national_recipients import (
    list_national_recipients,
    list_staff_directory_for_ui,
    lookup_staff_member,
    resolve_display_name,
)
from nss.rules import (
    DEFAULT_DATASET_ID,
    DEFAULT_MESSAGE_TEMPLATE,
    DEFAULT_RULE_ID,
    DEFAULT_TITLE_TEMPLATE,
    DEFAULT_TODO_SUMMARY_TEMPLATE,
    DEFAULT_WEEKLY_BODY_TEMPLATE,
    DEFAULT_WEEKLY_TITLE_TEMPLATE,
    DEFAULT_WEEKLY_TODO_TEMPLATE,
    HERO_DEFAULT_REMINDER_ID,
    PLACEHOLDER_RE,
    TIME_RE,
    WEEKLY_NOTIFY_RULE_ID,
    build_default_rule,
    describe_rule_conditions,
    effective_rules,
    generate_rule_id,
    is_legacy_default_message_template,
    normalize_mobile_phone,
    normalize_rule,
)
from nss.time_utils import beijing_strftime, beijing_today

logger = logging.getLogger(__name__)
_BOOT_HEROCLAW_SYNCED = False

DELIVERY_MODE_LABELS = {
    "notify": "仅发飞书通知",
    "todo": "仅发飞书待办",
    "both": "同时发飞书通知与待办",
}
ROLE_DISPLAY_LABELS = {
    "store": "门店服务经理",
    "manager": "门店服务经理",
    "supervisor": "区域服务督导",
    "group": "目标飞书群组",
    "national": "全国收件人",
}
SAMPLE_REMINDER_VEHICLE: dict[str, Any] = {
    "vin": "LDP917NSS00005678",
    "delivery_date": "2026-10-01",
    "due_date": "2026-12-29",
    "plate": "鄂A88888",
    "series_name": "全新M817",
    "aftersales_series": "全新M817",
    "model": "全新M817 增程版",
    "data_type": "客户",
    "store": "武汉光谷用户中心",
    "store_code": "S001",
    "delivery_store": "武汉光谷用户中心",
    "matched_store": "武汉光谷用户中心",
    "region": "华中区",
    "manager_name": "李经理",
    "survey_participation_label": "未参加",
    "aftersales_nps_score": "9",
}
SAMPLE_WEEKLY_CONTEXT: dict[str, str] = {
    "周期起止": "2026-12-21 ~ 2026-12-27",
    "week_range": "2026-12-21 ~ 2026-12-27",
    "提醒台数": "68",
    "reminder_count": "68",
    "已填台数": "54",
    "filled_count": "54",
    "填写率": "79.4%",
    "fill_rate": "79.4%",
    "大区前列": "华中区 20/22（90.9%）；华东区 16/19（84.2%）",
    "top_regions": "华中区 20/22（90.9%）；华东区 16/19（84.2%）",
    "大区待提升": "北区 8/14（57.1%）",
    "bottom_regions": "北区 8/14（57.1%）",
    "未提醒已填台数": "3",
    "unreminded_vin_count": "3",
    "下载链接": "https://sso-after-sales.m-hero.com/nss/weekly-reports/2026-12-21_weekly.xlsx",
    "download_url": "https://sso-after-sales.m-hero.com/nss/weekly-reports/2026-12-21_weekly.xlsx",
}


def canonical_rule_id(rule_id: str | None) -> str:
    rid = str(rule_id or "").strip()
    if rid == HERO_DEFAULT_REMINDER_ID:
        return DEFAULT_RULE_ID
    return rid


def active_mirror_rules_path() -> Path | None:
    """解析是否启用外部镜像文件（测试显式设置 NSS_NOTIFY_RULES_FILE 或生产默认路径时启用）。"""
    env_file = os.environ.get("NSS_NOTIFY_RULES_FILE")
    if env_file and env_file.strip():
        return Path(env_file.strip())
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    if settings_mod.SETTINGS_PATH == paths_mod.SETTINGS_PATH:
        return paths_mod.NOTIFY_RULES_PATH
    return None


def _overlay_from_mirror(
    reminder_rules: list[dict[str, Any]],
    weekly_rule: dict[str, Any],
    weekly_cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    mirror_path = active_mirror_rules_path()
    if mirror_path is None or not mirror_path.is_file():
        return reminder_rules, weekly_rule, []
    raw = load_json(mirror_path, {})
    if not isinstance(raw, dict):
        return reminder_rules, weekly_rule, []

    # 若镜像文件已含 unified_version=2，则以 settings.json 为准；仅当 settings_save 被 mock（如测试隔离）
    # 或旧版 heroclaw_notify_rules.json 尚未合并进 settings.json 时叠加镜像规则
    mirror_audits = [dict(x) for x in (raw.get("audit_logs") or []) if isinstance(x, dict)]
    if raw.get("unified_version") == 2 and raw.get("reminder_rules"):
        try:
            rem = [normalize_rule(r, allow_generate_id=False) for r in raw["reminder_rules"] if isinstance(r, dict)]
            w_raw = raw.get("weekly_rule")
            w_merged_cfg = dict(weekly_cfg)
            if isinstance(w_raw, dict):
                if "enabled" in w_raw:
                    w_merged_cfg["enabled"] = bool(w_raw["enabled"])
                if "weekday" in w_raw:
                    w_merged_cfg["weekday"] = int(w_raw["weekday"])
                if "time" in w_raw and TIME_RE.fullmatch(str(w_raw["time"])):
                    hh, mm = str(w_raw["time"]).split(":")
                    w_merged_cfg["hour"], w_merged_cfg["minute"] = int(hh), int(mm)
                if w_raw.get("group_target"):
                    w_merged_cfg["chat_id"] = str(w_raw["group_target"]).strip()
                if "dry_run" in w_raw:
                    w_merged_cfg["dry_run"] = bool(w_raw["dry_run"])
                wk = settings_mod.normalize_weekly_notify_rule(w_raw, w_merged_cfg)
            else:
                wk = weekly_rule
            return rem, wk, mirror_audits
        except ValueError:
            pass

    # 兼容旧版 heroclaw_notify_rules.json 的 rules 列表
    raw_rules = raw.get("rules")
    if not isinstance(raw_rules, list):
        return reminder_rules, weekly_rule, mirror_audits

    by_id = {r["id"]: copy.deepcopy(r) for r in reminder_rules}
    wk_out = copy.deepcopy(weekly_rule)
    for item in raw_rules:
        if not isinstance(item, dict):
            continue
        tt = str(item.get("trigger_type") or "").strip()
        cid = canonical_rule_id(item.get("id"))
        if tt == "weekly_nss_report" or cid == WEEKLY_NOTIFY_RULE_ID:
            merged_w_cfg = dict(weekly_cfg)
            if "enabled" in item:
                merged_w_cfg["enabled"] = bool(item["enabled"])
            if item.get("group_target"):
                merged_w_cfg["chat_id"] = str(item["group_target"]).strip()
            try:
                wk_out = settings_mod.normalize_weekly_notify_rule({**wk_out, **item}, merged_w_cfg)
            except ValueError:
                pass
            continue
        base_rule = by_id.get(cid)
        merged_rem = {**(base_rule or build_default_rule()), **item, "id": cid or generate_rule_id(str(item.get("name") or ""))}
        if "recipient_roles" in item and "recipients" not in item:
            merged_rem.pop("recipients", None)
        if "body_template" in item and "message_template" not in item:
            merged_rem.pop("message_template", None)
        try:
            by_id[merged_rem["id"]] = normalize_rule(merged_rem, allow_generate_id=True)
        except ValueError:
            continue

    ordered = sorted(by_id.values(), key=lambda r: (-int(r.get("priority") or 0), str(r.get("id") or "")))
    return ordered, wk_out, mirror_audits


def effective_unified_reminder_rules(settings: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    cfg = settings if isinstance(settings, dict) else settings_mod.load_settings()
    base_rules = effective_rules(cfg)
    w_cfg = cfg.get("weekly_report") if isinstance(cfg.get("weekly_report"), dict) else settings_mod.DEFAULT_SETTINGS["weekly_report"]
    w_rule = (
        cfg.get("weekly_notify_rule")
        if isinstance(cfg.get("weekly_notify_rule"), dict)
        else settings_mod.build_default_weekly_notify_rule(w_cfg)
    )
    rem, _, _ = _overlay_from_mirror(base_rules, w_rule, w_cfg)
    return rem


def get_unified_weekly_rule(settings: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (weekly_notify_rule, effective_weekly_report_cfg)。"""
    cfg = settings if isinstance(settings, dict) else settings_mod.load_settings()
    w_cfg = copy.deepcopy(
        cfg.get("weekly_report") if isinstance(cfg.get("weekly_report"), dict) else settings_mod.DEFAULT_SETTINGS["weekly_report"]
    )
    w_rule = (
        cfg.get("weekly_notify_rule")
        if isinstance(cfg.get("weekly_notify_rule"), dict)
        else settings_mod.build_default_weekly_notify_rule(w_cfg)
    )
    _, wk, _ = _overlay_from_mirror(effective_rules(cfg), w_rule, w_cfg)
    w_cfg["enabled"] = bool(wk.get("enabled", w_cfg.get("enabled", False)))
    if wk.get("group_target"):
        w_cfg["chat_id"] = str(wk["group_target"]).strip()
    if "weekday" in wk:
        w_cfg["weekday"] = int(wk["weekday"])
    if wk.get("time") and TIME_RE.fullmatch(str(wk["time"])):
        hh, mm = str(wk["time"]).split(":")
        w_cfg["hour"], w_cfg["minute"] = int(hh), int(mm)
    return wk, w_cfg


def render_weekly_template_string(template: str, context: dict[str, Any]) -> str:
    def _rep(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        if key in context and context[key] is not None:
            return str(context[key])
        return match.group(0)

    return PLACEHOLDER_RE.sub(_rep, str(template or ""))


def _sanitize_custom_recipients_for_ui(customs: Any) -> list[dict[str, str]]:
    """前端自定义收件人投影：只输出真实用户姓名与 open_id，严禁输出手机号。"""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for c in customs or []:
        if not isinstance(c, dict):
            continue
        oid = str(c.get("open_id") or "").strip()
        ph = str(c.get("phone") or "").strip()
        nm = resolve_display_name(c.get("name"), open_id=oid, phone=ph, fallback="指定联系人")
        if not oid:
            hit = lookup_staff_member(name=nm, phone=ph)
            if hit and hit.get("open_id"):
                oid = hit["open_id"]
        key = oid or f"name:{nm}"
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": nm, "open_id": oid})
    return out


def _rehydrate_custom_recipients(raw_custom: Any, existing_customs: Any) -> Any:
    """前端只回传姓名胶囊（不含手机号）时，自动复用服务端已保存或目录中的凭证。"""
    if not isinstance(raw_custom, list):
        return raw_custom
    prev_by_name: dict[str, dict[str, str]] = {}
    for prev in existing_customs or []:
        if isinstance(prev, dict):
            p_oid = str(prev.get("open_id") or "").strip()
            p_ph = str(prev.get("phone") or "").strip()
            p_nm = resolve_display_name(prev.get("name"), open_id=p_oid, phone=p_ph, fallback="")
            if p_nm and p_nm not in prev_by_name:
                prev_by_name[p_nm] = {"name": p_nm, "open_id": p_oid, "phone": p_ph}

    rehydrated: list[Any] = []
    for item in raw_custom:
        if not isinstance(item, dict):
            rehydrated.append(item)
            continue
        nm = str(item.get("name") or "").strip()
        oid = str(item.get("open_id") or "").strip()
        ph = str(item.get("phone") or "").strip()
        if not oid and not ph and nm:
            if nm in prev_by_name:
                rehydrated.append(dict(prev_by_name[nm]))
                continue
            hit = lookup_staff_member(name=nm)
            if hit and (hit.get("open_id") or hit.get("phone")):
                rehydrated.append(
                    {
                        "name": hit.get("name") or nm,
                        "open_id": hit.get("open_id") or "",
                        "phone": hit.get("phone") or "",
                    }
                )
                continue
        rehydrated.append(item)
    return rehydrated


def _recipient_summary_text(rule: dict[str, Any]) -> str:
    roles = list(rule.get("recipient_roles") or [])
    customs = rule.get("custom_recipients") or []
    # 周报规则历史默认 recipient_roles=["group", "national"]：当已配置全国收件人或用户显式勾选时展示「全国收件人」
    parts: list[str] = []
    for r in roles:
        lbl = ROLE_DISPLAY_LABELS.get(r, r)
        if lbl not in parts:
            parts.append(lbl)
    custom_names: list[str] = []
    for c in customs:
        if isinstance(c, dict):
            nm = resolve_display_name(
                c.get("name"),
                open_id=c.get("open_id"),
                phone=c.get("phone"),
                fallback="指定联系人",
            )
            if nm and nm not in custom_names:
                custom_names.append(nm)
    if custom_names:
        parts.extend(custom_names[:4])
        if len(custom_names) > 4:
            parts.append(f"等{len(custom_names)}人")
    return "、".join(parts) or "未指定"


def to_heroclaw_registry_item(rule: dict[str, Any], cohort_names: dict[str, str] | None = None) -> dict[str, Any]:
    names = cohort_names or {}
    is_weekly = rule.get("trigger_type") == "weekly_nss_report" or rule.get("id") == WEEKLY_NOTIFY_RULE_ID
    if is_weekly:
        wd = int(rule.get("weekday", 0))
        tm = str(rule.get("time") or "09:30")
        trig_lbl = f"每周{settings_mod.WEEKDAY_LABELS[wd % 7][1:]} {tm} 定时生成并推送"
        cond_sum = "统计上一完整自然周提醒与填写明细"
        t_params = {"weekday": wd, "time": tm, "trigger_time": f"{settings_mod.WEEKDAY_LABELS[wd % 7]} {tm}"}
    else:
        trig = rule.get("trigger") or {}
        cid = str(rule.get("cohort_id") or rule.get("dataset_id") or DEFAULT_DATASET_ID)
        c_name = names.get(cid, cid)
        trig_lbl = f"用户分群「{c_name}」· 交付后 {trig.get('offset_days', 89)} 天 · 每日 {trig.get('time', '09:00')}"
        cond_sum = describe_rule_conditions(rule)
        if rule.get("exclude_participated"):
            cond_sum = f"{cond_sum}（自动剔除已参与问卷客户）"
        t_params = {
            "entity_type": str(rule.get("entity_type") or infer_cohort_entity_type(cid)),
            "cohort_id": cid,
            "date_field": trig.get("date_field", "delivery_date"),
            "offset_days": int(trig.get("offset_days", 89)),
            "time": str(trig.get("time") or "09:00"),
        }
    return {
        "id": str(rule.get("id") or ""),
        "name": str(rule.get("name") or ""),
        "description": str(rule.get("description") or ""),
        "enabled": bool(rule.get("enabled", True)),
        "is_builtin": bool(rule.get("is_builtin", False)),
        "rule_kind": "weekly_report" if is_weekly else "reminder",
        "entity_type": "" if is_weekly else str(rule.get("entity_type") or infer_cohort_entity_type(rule.get("cohort_id") or rule.get("dataset_id"))),
        "trigger_type": "weekly_nss_report" if is_weekly else "delivery_offset_due",
        "trigger_label": trig_lbl,
        "trigger_params": t_params,
        "cohort_id": "" if is_weekly else str(rule.get("cohort_id") or rule.get("dataset_id") or DEFAULT_DATASET_ID),
        "conditions_summary": cond_sum,
        "delivery_mode": str(rule.get("delivery_mode") or "notify"),
        "delivery_mode_label": DELIVERY_MODE_LABELS.get(str(rule.get("delivery_mode") or "notify"), "仅发飞书通知"),
        "msg_format": str(rule.get("msg_format") or "text"),
        "recipient_roles": list(rule.get("recipient_roles") or []),
        "recipient_summary": _recipient_summary_text(rule),
        "custom_recipients": _sanitize_custom_recipients_for_ui(rule.get("custom_recipients")),
        "group_target": str(rule.get("group_target") or ""),
        "title_template": str(rule.get("title_template") or ""),
        "body_template": str(rule.get("body_template") or rule.get("message_template") or ""),
        "todo_summary_template": str(rule.get("todo_summary_template") or ""),
        "todo_due_time": str(rule.get("todo_due_time") or "18:00"),
        "updated_at": str(rule.get("updated_at") or ""),
        "updated_by": resolve_display_name(rule.get("updated_by"), fallback="系统默认") if rule.get("updated_by") else "系统默认",
    }


def _derive_feishu_todo_flags(reminder_rules: list[dict[str, Any]]) -> dict[str, bool]:
    sup = False
    store = False
    for r in reminder_rules:
        if not r.get("enabled", True):
            continue
        if r.get("delivery_mode", "both") in ("todo", "both"):
            roles = set((r.get("recipients") or {}).get("roles") or [])
            if "supervisor" in roles:
                sup = True
            if "manager" in roles or "store" in roles:
                store = True
    return {"todo_for_supervisor": sup, "todo_for_store": store}


def _persist_unified_state(
    *,
    reminder_rules: list[dict[str, Any]],
    weekly_rule: dict[str, Any],
    weekly_cfg: dict[str, Any],
    actor: str,
    action: str,
    target_rule_id: str,
    target_rule_name: str,
    summary: str,
    save_settings_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    now_str = beijing_strftime("%Y-%m-%d %H:%M:%S")
    clean_actor = resolve_display_name(actor, fallback="管理员")
    audit_entry = {
        "at": now_str,
        "actor": clean_actor,
        "action": action,
        "rule_id": target_rule_id,
        "rule_name": target_rule_name,
        "summary": summary,
    }

    current_cfg = settings_mod.load_settings()
    existing_audits = list(current_cfg.get("rule_audit_logs") or [])
    mirror_path = active_mirror_rules_path()
    if mirror_path is not None and mirror_path.is_file():
        m_doc = load_json(mirror_path, {})
        if isinstance(m_doc, dict) and isinstance(m_doc.get("audit_logs"), list) and not existing_audits:
            existing_audits = [dict(x) for x in m_doc["audit_logs"] if isinstance(x, dict)]
    updated_audits = [audit_entry, *existing_audits][:100]

    todo_flags = _derive_feishu_todo_flags(reminder_rules)
    saver = save_settings_fn or settings_mod.save_settings
    saver(
        {
            "rules": reminder_rules,
            "feishu_todo": todo_flags,
            "weekly_report": weekly_cfg,
            "weekly_notify_rule": weekly_rule,
            "rule_audit_logs": updated_audits,
        }
    )

    c_names = cohort_name_map(prefer_remote=False)
    hc_rules = [to_heroclaw_registry_item(r, c_names) for r in [*reminder_rules, weekly_rule]]

    if mirror_path is not None:
        try:
            mirror_path.parent.mkdir(parents=True, exist_ok=True)
            save_json(
                mirror_path,
                {
                    "system_id": "nss",
                    "unified_version": 2,
                    "updated_at": now_str,
                    "updated_by": clean_actor,
                    "rules": hc_rules,
                    "reminder_rules": reminder_rules,
                    "weekly_rule": weekly_rule,
                    "audit_logs": updated_audits,
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed writing notify rules mirror %s: %s", mirror_path, exc)

    # 同步最新规则摘要与审计记录至 HeroClaw 通知控制台
    try:
        from mhero_auth.heroclaw import HeroClawClient

        hc = HeroClawClient("nss")
        if hc.enabled:
            if hasattr(hc, "sync_config"):
                hc.sync_config(
                    hc_rules,
                    manage_path="/notifications",
                    actor=clean_actor,
                    change_summary=summary,
                    audit_entry=audit_entry,
                )
            else:
                hc.sync_rules(hc_rules, manage_path="/notifications")
    except Exception:  # noqa: BLE001
        pass

    return audit_entry


def sync_unified_config_to_heroclaw(*, force: bool = False, persist_migrated: bool = True) -> bool:
    """启动或首次加载时将迁移后的统一中文规则配置写回落盘并同步刷新至 HeroClaw 控制台。"""
    global _BOOT_HEROCLAW_SYNCED
    if not force:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return False
        if _BOOT_HEROCLAW_SYNCED:
            return False
    _BOOT_HEROCLAW_SYNCED = True

    cfg = settings_mod.load_settings()
    reminder_rules = effective_unified_reminder_rules(cfg)
    weekly_rule, weekly_cfg = get_unified_weekly_rule(cfg)

    if persist_migrated and settings_mod.SETTINGS_PATH.is_file():
        try:
            raw_disk = load_json(settings_mod.SETTINGS_PATH, {})
            raw_list = raw_disk.get("rules") if isinstance(raw_disk, dict) else None
            if isinstance(raw_list, list) and any(
                isinstance(item, dict)
                and is_legacy_default_message_template(item.get("message_template") or item.get("body_template"))
                for item in raw_list
            ):
                settings_mod.save_settings(
                    {
                        "rules": reminder_rules,
                        "weekly_report": weekly_cfg,
                        "weekly_notify_rule": weekly_rule,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed persisting migrated legacy templates: %s", exc)

    mirror_path = active_mirror_rules_path()
    c_names = cohort_name_map(prefer_remote=False)
    hc_rules = [to_heroclaw_registry_item(r, c_names) for r in [*reminder_rules, weekly_rule]]
    if mirror_path is not None and mirror_path.is_file():
        try:
            m_doc = load_json(mirror_path, {})
            m_rules = m_doc.get("rules") if isinstance(m_doc, dict) else None
            if isinstance(m_rules, list) and any(
                isinstance(item, dict)
                and is_legacy_default_message_template(item.get("body_template") or item.get("message_template"))
                for item in m_rules
            ):
                save_json(
                    mirror_path,
                    {
                        **m_doc,
                        "system_id": "nss",
                        "unified_version": 2,
                        "rules": hc_rules,
                        "reminder_rules": reminder_rules,
                        "weekly_rule": weekly_rule,
                    },
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed updating migrated mirror templates: %s", exc)

    try:
        from mhero_auth.heroclaw import HeroClawClient

        hc = HeroClawClient("nss")
        if hc.enabled:
            if hasattr(hc, "sync_config"):
                res = hc.sync_config(
                    hc_rules,
                    manage_path="/notifications",
                    actor="系统默认",
                    change_summary="同步通知规则模板配置",
                )
            else:
                res = hc.sync_rules(hc_rules, manage_path="/notifications")
            return bool(res.get("ok", True)) if isinstance(res, dict) else True
    except Exception as exc:  # noqa: BLE001
        logger.debug("Initial HeroClaw config sync skipped: %s", exc)
    return False


def list_audit_logs(settings: dict[str, Any] | None = None, *, limit: int = 30) -> list[dict[str, Any]]:
    cfg = settings if isinstance(settings, dict) else settings_mod.load_settings()
    logs = [dict(x) for x in (cfg.get("rule_audit_logs") or []) if isinstance(x, dict)]
    mirror_path = active_mirror_rules_path()
    if not logs and mirror_path is not None and mirror_path.is_file():
        doc = load_json(mirror_path, {})
        if isinstance(doc, dict) and isinstance(doc.get("audit_logs"), list):
            logs = [dict(x) for x in doc["audit_logs"] if isinstance(x, dict)]
    cleaned: list[dict[str, Any]] = []
    for entry in logs[: max(1, int(limit))]:
        cleaned.append(
            {
                **entry,
                "actor": resolve_display_name(entry.get("actor"), fallback="管理员"),
            }
        )
    return cleaned


def list_all_unified_rules_with_stats(
    *,
    day: Any = None,
    prefer_remote_cohorts: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """返回 (enriched_all_rules, cohorts_list, audit_logs)，供 `/notifications` 页面及 API 渲染。"""
    from nss.reminder import evaluate_due_items
    from nss.survey_participation import load_survey_participation

    cfg = settings_mod.load_settings()
    cohorts = list_user_cohorts(prefer_remote=prefer_remote_cohorts)
    c_names = {c["id"]: c["name"] for c in cohorts}
    c_entities = {c["id"]: c.get("entity_type") or infer_cohort_entity_type(c["id"]) for c in cohorts}
    reminder_rules = effective_unified_reminder_rules(cfg)
    weekly_rule, _ = get_unified_weekly_rule(cfg)

    target_day = day or beijing_today()
    participation = load_survey_participation()
    by_rule: dict[str, list[dict[str, Any]]] = {r["id"]: [] for r in reminder_rules}
    if reminder_rules:
        try:
            _, _, items = evaluate_due_items(
                day=target_day,
                settings=cfg,
                rules_override=reminder_rules,
                participation=participation,
            )
            for it in items:
                rid = str(it.get("rule_id") or "")
                if rid in by_rule:
                    by_rule[rid].append(it)
        except Exception:  # noqa: BLE001
            pass

    out: list[dict[str, Any]] = []
    for r in reminder_rules:
        rid = r["id"]
        cid = str(r.get("cohort_id") or r.get("dataset_id") or DEFAULT_DATASET_ID)
        bucket = by_rule.get(rid) or []
        req_matched = bool((r.get("recipients") or {}).get("require_matched_store", True))
        excluded = sum(1 for i in bucket if not i.get("matched"))
        unmatched = sum(1 for i in bucket if i.get("matched") and req_matched and i.get("unmatched"))
        eligible = sum(1 for i in bucket if i.get("matched") and not (req_matched and i.get("unmatched")))
        sent_cnt = sum(1 for i in bucket if i.get("matched") and i.get("already_sent"))
        cond_text = describe_rule_conditions(r)
        eff_entity = c_entities.get(cid) or str(r.get("entity_type") or infer_cohort_entity_type(cid))
        eff_ent_lbl = "人" if eff_entity == "person" else ("门店" if eff_entity == "store" else "车")
        out.append(
            {
                **r,
                "rule_kind": "reminder",
                "entity_type": eff_entity,
                "entity_label": eff_ent_lbl,
                "cohort_id": cid,
                "dataset_id": cid,
                "cohort_name": c_names.get(cid, cid),
                "dataset_name": c_names.get(cid, cid),
                "custom_recipients": _sanitize_custom_recipients_for_ui(r.get("custom_recipients")),
                "updated_by": resolve_display_name(r.get("updated_by"), fallback="系统默认") if r.get("updated_by") else "系统默认",
                "conditions_summary": cond_text,
                "recipient_summary": _recipient_summary_text(r),
                "delivery_mode_label": DELIVERY_MODE_LABELS.get(str(r.get("delivery_mode") or "both"), "同时发飞书通知与待办"),
                "today_due": len(bucket),
                "today_matched": eligible + unmatched,
                "today_eligible": eligible,
                "today_excluded": excluded,
                "today_unmatched": unmatched,
                "today_already_sent": sent_cnt,
            }
        )

    wk_enriched = {
        **weekly_rule,
        "rule_kind": "weekly_report",
        "custom_recipients": _sanitize_custom_recipients_for_ui(weekly_rule.get("custom_recipients")),
        "updated_by": resolve_display_name(weekly_rule.get("updated_by"), fallback="系统默认") if weekly_rule.get("updated_by") else "系统默认",
        "conditions_summary": f"每周{settings_mod.WEEKDAY_LABELS[int(weekly_rule.get('weekday', 0)) % 7][1:]} {weekly_rule.get('time', '09:30')} 汇总上一完整自然周问卷填写率",
        "recipient_summary": _recipient_summary_text(weekly_rule),
        "delivery_mode_label": DELIVERY_MODE_LABELS.get(str(weekly_rule.get("delivery_mode") or "notify"), "仅发飞书通知"),
    }
    out.append(wk_enriched)
    return out, cohorts, list_audit_logs(cfg)


def _sanitize_recent_logs_for_ui(raw_logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for log in raw_logs:
        if not isinstance(log, dict):
            continue
        r_key = str(log.get("recipient_key") or log.get("open_id") or "").strip()
        is_grp = r_key.startswith("oc_") or str(log.get("recipient_role") or "") == "group"
        rec_name = resolve_display_name(
            log.get("recipient_name"),
            open_id=r_key if r_key.startswith("ou_") else "",
            phone=log.get("phone") or (r_key if not r_key.startswith(("ou_", "oc_")) else ""),
            fallback="飞书群组" if is_grp else "业务联系人",
        )
        cleaned.append(
            {
                "created_at": str(log.get("created_at") or ""),
                "scene": str(log.get("scene") or ""),
                "channel": str(log.get("channel") or "notify"),
                "recipient_name": rec_name,
                "title": str(log.get("title") or ""),
                "status": str(log.get("status") or ""),
            }
        )
    return cleaned


def build_unified_notifications_payload(
    *,
    can_edit: bool = True,
    operator_name: str = "",
    operator_open_id: str = "",
    operator_phone: str = "",
) -> dict[str, Any]:
    sync_unified_config_to_heroclaw()
    rules, cohorts, audit_logs = list_all_unified_rules_with_stats(prefer_remote_cohorts=True)
    remote_logs: list[dict[str, Any]] = []
    summary: dict[str, Any] = {}
    try:
        from mhero_auth.heroclaw import HeroClawClient

        hc = HeroClawClient("nss")
        if hc.enabled:
            remote = hc.fetch_recent_logs(limit=15)
            remote_logs = remote.get("logs") if isinstance(remote.get("logs"), list) else []
            summary = remote.get("summary") if isinstance(remote.get("summary"), dict) else {}
    except Exception:  # noqa: BLE001
        pass

    enabled_cnt = sum(1 for r in rules if r.get("enabled"))
    notify_cnt = sum(1 for r in rules if r.get("enabled") and r.get("delivery_mode") in ("notify", "both"))
    todo_cnt = sum(1 for r in rules if r.get("enabled") and r.get("delivery_mode") in ("todo", "both"))
    notify_7d = int(summary.get("notify_people_7d") or 0)
    todo_7d = int(summary.get("todo_people_7d") or 0)
    raw_7d = summary.get("people_7d")
    people_7d = int(raw_7d) if raw_7d is not None else max(notify_7d, todo_7d)

    op_hit = lookup_staff_member(name=operator_name, open_id=operator_open_id, phone=operator_phone)
    eff_op_oid = str(operator_open_id or (op_hit.get("open_id") if op_hit else "") or "").strip()
    eff_op_name = resolve_display_name(
        operator_name or (op_hit.get("name") if op_hit else ""),
        open_id=eff_op_oid,
        phone=operator_phone,
        fallback="当前操作人",
    )

    return {
        "ok": True,
        "can_edit": bool(can_edit),
        "operator": {
            "name": eff_op_name,
            "open_id": eff_op_oid,
        },
        "staff_directory": list_staff_directory_for_ui(),
        "national_recipients": list_national_recipients(for_ui=True),
        "groups_manage_path": "/cohorts/manage?target=/segments/cohorts",
        "groups_display_path": "/segments/cohorts",
        "system": {
            "id": "nss",
            "name": "NSS 问卷提醒",
            "description": "统一配置问卷回访提醒规则与周报推送规则（目标用户分群、触发条件、接收对象、通知/待办方式及消息模板）",
        },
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
                "record_count": int(c.get("record_count") or 0),
                "cross_analysis": c.get("cross_analysis") if isinstance(c.get("cross_analysis"), dict) else {},
                "updated_at": c.get("updated_at") or "",
                "manage_url": c.get("manage_url") or "/segments/cohorts",
                "source": c.get("source") or "",
            }
            for c in cohorts
        ],
        "rules": rules,
        "kpis": {
            "total_rules": len(rules),
            "enabled_rules": enabled_cnt,
            "notify_rules": notify_cnt,
            "todo_rules": todo_cnt,
            "recent_people": people_7d,
            "recent_notify_people": notify_7d,
            "recent_todo_people": todo_7d,
        },
        "audit_logs": audit_logs,
        "recent_logs": _sanitize_recent_logs_for_ui(remote_logs),
        "sample_vehicle": SAMPLE_REMINDER_VEHICLE,
        "sample_weekly": SAMPLE_WEEKLY_CONTEXT,
        "defaults": {
            "reminder_title": DEFAULT_TITLE_TEMPLATE,
            "reminder_body": DEFAULT_MESSAGE_TEMPLATE,
            "reminder_todo": DEFAULT_TODO_SUMMARY_TEMPLATE,
            "weekly_title": DEFAULT_WEEKLY_TITLE_TEMPLATE,
            "weekly_body": DEFAULT_WEEKLY_BODY_TEMPLATE,
            "weekly_todo": DEFAULT_WEEKLY_TODO_TEMPLATE,
        },
    }


def upsert_unified_rule(
    payload: dict[str, Any],
    *,
    actor: str = "管理员",
    force_rule_id: str | None = None,
    save_settings_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise ValueError("规则数据格式不正确")

    cfg = settings_mod.load_settings()
    reminder_rules = effective_unified_reminder_rules(cfg)
    weekly_rule, weekly_cfg = get_unified_weekly_rule(cfg)
    now_str = beijing_strftime("%Y-%m-%d %H:%M:%S")
    clean_actor = resolve_display_name(actor, fallback="管理员")

    incoming_raw_id = force_rule_id if force_rule_id is not None else payload.get("id")
    cid = canonical_rule_id(incoming_raw_id)
    tt = str(payload.get("trigger_type") or "").strip()
    is_weekly = tt == "weekly_nss_report" or cid == WEEKLY_NOTIFY_RULE_ID or payload.get("rule_kind") == "weekly_report"

    if is_weekly:
        new_w_cfg = copy.deepcopy(weekly_cfg)
        if "enabled" in payload:
            new_w_cfg["enabled"] = bool(payload["enabled"])
        t_params = payload.get("trigger_params") if isinstance(payload.get("trigger_params"), dict) else {}
        if "weekday" in payload or "weekday" in t_params:
            new_w_cfg["weekday"] = int(payload.get("weekday", t_params.get("weekday", new_w_cfg["weekday"])))
        raw_time = payload.get("time") or t_params.get("time")
        if not raw_time and isinstance(t_params.get("trigger_time"), str):
            m_tm = re.search(r"([01]\d|2[0-3]):([0-5]\d)", t_params["trigger_time"])
            if m_tm:
                raw_time = m_tm.group(0)
        if raw_time is not None:
            tm_str = str(raw_time).strip()
            if not TIME_RE.fullmatch(tm_str):
                raise ValueError("周报推送时刻格式应为 HH:MM（如 09:30）")
            hh, mm = tm_str.split(":")
            new_w_cfg["hour"], new_w_cfg["minute"] = int(hh), int(mm)
        if "dry_run" in payload:
            new_w_cfg["dry_run"] = bool(payload["dry_run"])
        elif payload.get("enabled") is True and "dry_run" not in payload and payload.get("activate_live_push"):
            new_w_cfg["dry_run"] = False
        if "group_target" in payload and payload.get("group_target") is not None:
            grp = str(payload.get("group_target") or "").strip()
            if grp:
                new_w_cfg["chat_id"] = grp
        new_w_cfg = settings_mod.normalize_weekly_report_settings(new_w_cfg)

        merged_w_input = {
            **weekly_rule,
            **payload,
            "updated_at": now_str,
            "updated_by": clean_actor,
        }
        if "custom_recipients" in payload:
            merged_w_input["custom_recipients"] = _rehydrate_custom_recipients(
                payload.get("custom_recipients"),
                weekly_rule.get("custom_recipients"),
            )
        saved_weekly = settings_mod.normalize_weekly_notify_rule(merged_w_input, new_w_cfg)
        summary = (
            f"更新周报规则（{'启用' if saved_weekly['enabled'] else '停用'} · "
            f"{DELIVERY_MODE_LABELS.get(saved_weekly['delivery_mode'], saved_weekly['delivery_mode'])} · "
            f"每周{settings_mod.WEEKDAY_LABELS[saved_weekly['weekday'] % 7][1:]} {saved_weekly['time']}）"
        )
        _persist_unified_state(
            reminder_rules=reminder_rules,
            weekly_rule=saved_weekly,
            weekly_cfg=new_w_cfg,
            actor=clean_actor,
            action="update",
            target_rule_id=WEEKLY_NOTIFY_RULE_ID,
            target_rule_name=saved_weekly["name"],
            summary=summary,
            save_settings_fn=save_settings_fn,
        )
        all_rules = [*reminder_rules, saved_weekly]
        return saved_weekly, all_rules

    # 问卷回访提醒规则：新建或更新
    existing_idx = next((i for i, r in enumerate(reminder_rules) if r.get("id") == cid), None) if cid else None
    if existing_idx is not None:
        base_existing = copy.deepcopy(reminder_rules[existing_idx])
        merged_input = {**base_existing, **payload, "id": cid}
        if "custom_recipients" in payload:
            merged_input["custom_recipients"] = _rehydrate_custom_recipients(
                payload.get("custom_recipients"),
                base_existing.get("custom_recipients"),
            )
        # 若调用方仅传了 recipient_roles（未传 recipients），以新的 recipient_roles 为准
        if "recipient_roles" in payload and "recipients" not in payload:
            merged_input.pop("recipients", None)
        if "body_template" in payload and "message_template" not in payload:
            merged_input.pop("message_template", None)
        if "trigger_params" in payload and "trigger" not in payload and isinstance(payload["trigger_params"], dict):
            tp = payload["trigger_params"]
            merged_input["trigger"] = {
                **dict(base_existing.get("trigger") or {}),
                **{k: tp[k] for k in ("date_field", "offset_days", "time") if k in tp},
            }
        merged_input["updated_at"] = now_str
        merged_input["updated_by"] = clean_actor
        candidate = normalize_rule(merged_input, allow_generate_id=False)
        reminder_rules[existing_idx] = candidate
        act_kind = "update"
    else:
        new_input = dict(payload)
        if "custom_recipients" in payload:
            new_input["custom_recipients"] = _rehydrate_custom_recipients(payload.get("custom_recipients"), [])
        if cid:
            new_input["id"] = cid
        new_input["updated_at"] = now_str
        new_input["updated_by"] = clean_actor
        candidate = normalize_rule(new_input, allow_generate_id=True)
        if any(r.get("id") == candidate["id"] for r in reminder_rules):
            raise ValueError(f"规则编号已存在: {candidate['id']}")
        reminder_rules.append(candidate)
        act_kind = "create"

    reminder_rules.sort(key=lambda r: (-int(r.get("priority") or 0), str(r.get("id") or "")))
    trig = candidate["trigger"]
    summary = (
        f"{'新建' if act_kind == 'create' else '更新'}回访规则（分群 {candidate['cohort_id']} · "
        f"+{trig['offset_days']}天 {trig['time']} · "
        f"{DELIVERY_MODE_LABELS.get(candidate['delivery_mode'], candidate['delivery_mode'])}）"
    )
    _persist_unified_state(
        reminder_rules=reminder_rules,
        weekly_rule=weekly_rule,
        weekly_cfg=weekly_cfg,
        actor=clean_actor,
        action=act_kind,
        target_rule_id=candidate["id"],
        target_rule_name=candidate["name"],
        summary=summary,
        save_settings_fn=save_settings_fn,
    )
    return candidate, [*reminder_rules, weekly_rule]


def toggle_unified_rule(
    rule_id: str,
    enabled: bool | None = None,
    *,
    actor: str = "管理员",
    save_settings_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    cid = canonical_rule_id(rule_id)
    cfg = settings_mod.load_settings()
    reminder_rules = effective_unified_reminder_rules(cfg)
    weekly_rule, weekly_cfg = get_unified_weekly_rule(cfg)
    now_str = beijing_strftime("%Y-%m-%d %H:%M:%S")
    clean_actor = str(actor or "管理员").strip() or "管理员"

    if cid == WEEKLY_NOTIFY_RULE_ID:
        next_state = (not bool(weekly_rule.get("enabled"))) if enabled is None else bool(enabled)
        weekly_cfg["enabled"] = next_state
        weekly_rule = settings_mod.normalize_weekly_notify_rule(
            {**weekly_rule, "updated_at": now_str, "updated_by": clean_actor},
            weekly_cfg,
        )
        _persist_unified_state(
            reminder_rules=reminder_rules,
            weekly_rule=weekly_rule,
            weekly_cfg=weekly_cfg,
            actor=clean_actor,
            action="enable" if next_state else "disable",
            target_rule_id=WEEKLY_NOTIFY_RULE_ID,
            target_rule_name=weekly_rule["name"],
            summary=f"{'启用' if next_state else '停用'}周报推送规则",
            save_settings_fn=save_settings_fn,
        )
        return weekly_rule, [*reminder_rules, weekly_rule]

    idx = next((i for i, r in enumerate(reminder_rules) if r.get("id") == cid), None)
    if idx is None:
        raise KeyError(f"未找到规则: {rule_id}")
    curr = dict(reminder_rules[idx])
    next_state = (not bool(curr.get("enabled", True))) if enabled is None else bool(enabled)
    curr["enabled"] = next_state
    curr["updated_at"] = now_str
    curr["updated_by"] = clean_actor
    updated_item = normalize_rule(curr, allow_generate_id=False)
    reminder_rules[idx] = updated_item
    _persist_unified_state(
        reminder_rules=reminder_rules,
        weekly_rule=weekly_rule,
        weekly_cfg=weekly_cfg,
        actor=clean_actor,
        action="enable" if next_state else "disable",
        target_rule_id=updated_item["id"],
        target_rule_name=updated_item["name"],
        summary=f"{'启用' if next_state else '停用'}回访提醒规则",
        save_settings_fn=save_settings_fn,
    )
    return updated_item, [*reminder_rules, weekly_rule]


def delete_or_reset_unified_rule(
    rule_id: str,
    *,
    actor: str = "管理员",
    allow_delete_builtin: bool = False,
    save_settings_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """自定义规则直接删除；内置默认规则（default-nss-90d / nss_weekly_report）恢复出厂默认配置。"""
    cid = canonical_rule_id(rule_id)
    cfg = settings_mod.load_settings()
    reminder_rules = effective_unified_reminder_rules(cfg)
    weekly_rule, weekly_cfg = get_unified_weekly_rule(cfg)
    now_str = beijing_strftime("%Y-%m-%d %H:%M:%S")
    clean_actor = str(actor or "管理员").strip() or "管理员"

    if cid == WEEKLY_NOTIFY_RULE_ID:
        default_w_cfg = copy.deepcopy(settings_mod.DEFAULT_SETTINGS["weekly_report"])
        reset_wk = settings_mod.build_default_weekly_notify_rule(default_w_cfg)
        reset_wk["updated_at"] = now_str
        reset_wk["updated_by"] = clean_actor
        _persist_unified_state(
            reminder_rules=reminder_rules,
            weekly_rule=reset_wk,
            weekly_cfg=default_w_cfg,
            actor=clean_actor,
            action="reset",
            target_rule_id=WEEKLY_NOTIFY_RULE_ID,
            target_rule_name=reset_wk["name"],
            summary="恢复周报推送规则默认配置",
            save_settings_fn=save_settings_fn,
        )
        return "reset", [*reminder_rules, reset_wk]

    idx = next((i for i, r in enumerate(reminder_rules) if r.get("id") == cid), None)
    if idx is None:
        raise KeyError(f"未找到规则: {rule_id}")

    target_rule = reminder_rules[idx]
    if (target_rule.get("is_builtin") or cid == DEFAULT_RULE_ID) and not allow_delete_builtin:
        reset_rem = build_default_rule()
        reset_rem["updated_at"] = now_str
        reset_rem["updated_by"] = clean_actor
        reminder_rules[idx] = reset_rem
        _persist_unified_state(
            reminder_rules=reminder_rules,
            weekly_rule=weekly_rule,
            weekly_cfg=weekly_cfg,
            actor=clean_actor,
            action="reset",
            target_rule_id=reset_rem["id"],
            target_rule_name=reset_rem["name"],
            summary="恢复默认回访提醒规则出厂配置",
            save_settings_fn=save_settings_fn,
        )
        return "reset", [*reminder_rules, weekly_rule]

    remaining = [r for i, r in enumerate(reminder_rules) if i != idx]
    _persist_unified_state(
        reminder_rules=remaining,
        weekly_rule=weekly_rule,
        weekly_cfg=weekly_cfg,
        actor=clean_actor,
        action="delete",
        target_rule_id=target_rule["id"],
        target_rule_name=target_rule["name"],
        summary="删除回访提醒规则",
        save_settings_fn=save_settings_fn,
    )
    return "deleted", [*remaining, weekly_rule]


def duplicate_unified_rule(
    rule_id: str,
    *,
    actor: str = "管理员",
    save_settings_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    cid = canonical_rule_id(rule_id)
    cfg = settings_mod.load_settings()
    reminder_rules = effective_unified_reminder_rules(cfg)
    src = next((r for r in reminder_rules if r.get("id") == cid), None)
    if src is None:
        raise KeyError(f"未找到规则: {rule_id}")
    clone = copy.deepcopy(src)
    base_name = str(src.get("name") or "提醒规则").strip()
    clone["name"] = (base_name[:74] + "（副本）") if len(base_name) > 74 else f"{base_name}（副本）"
    clone["id"] = generate_rule_id(base_name)
    clone["enabled"] = False
    clone["is_legacy_default"] = False
    clone["is_builtin"] = False
    return upsert_unified_rule(clone, actor=actor, force_rule_id=clone["id"], save_settings_fn=save_settings_fn)


def test_send_unified_rule(
    payload: dict[str, Any],
    *,
    actor: str = "管理员",
) -> tuple[int, dict[str, Any]]:
    """安全单人测试发送：支持按姓名选择目录内单人 open_id 或外部单人 11 位手机号，严禁群发门店/督导/群聊！"""
    from nss.rules import render_rule_message, render_rule_title, render_rule_todo_summary

    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "测试请求格式不正确"}

    test_open_id = str(payload.get("test_open_id") or "").strip()
    raw_phone_in = str(payload.get("test_phone") or "").strip()
    phone = normalize_mobile_phone(raw_phone_in) if raw_phone_in else ""

    if test_open_id.startswith("oc_") or raw_phone_in.startswith("oc_"):
        return 400, {"ok": False, "error": "真实测试发送仅限单个个人接收账号，严禁向群聊群发"}

    if "dry_run" in payload:
        dry_run = bool(payload.get("dry_run"))
    else:
        dry_run = not bool(test_open_id or phone)

    has_valid_phone = len(phone) == 11 and phone.startswith("1")
    if not dry_run:
        if raw_phone_in and not has_valid_phone and not test_open_id:
            return 400, {
                "ok": False,
                "error": "真实测试发送请填写有效的 11 位测试接收手机号，或从人员目录选择单个测试接收人",
            }
        if not test_open_id and not has_valid_phone:
            return 400, {
                "ok": False,
                "error": "真实测试发送必须指定单个测试接收人（禁止未指定接收人直接群发）",
            }

    clean_actor = resolve_display_name(actor, fallback="管理员")
    recipient_display_name = resolve_display_name(
        payload.get("recipient_name"),
        open_id=test_open_id,
        phone=phone,
        fallback=clean_actor if (test_open_id or has_valid_phone) else "测试接收人",
    )

    cfg = settings_mod.load_settings()
    reminder_rules = effective_unified_reminder_rules(cfg)
    weekly_rule, weekly_cfg = get_unified_weekly_rule(cfg)

    raw_id = canonical_rule_id(payload.get("rule_id"))
    draft_rule = payload.get("rule") if isinstance(payload.get("rule"), dict) else None

    target_rule: dict[str, Any] | None = None
    is_weekly = False
    if raw_id == WEEKLY_NOTIFY_RULE_ID or (draft_rule and draft_rule.get("trigger_type") == "weekly_nss_report"):
        is_weekly = True
        if draft_rule is not None:
            try:
                target_rule = settings_mod.normalize_weekly_notify_rule({**weekly_rule, **draft_rule}, weekly_cfg)
            except ValueError as exc:
                return 400, {"ok": False, "error": str(exc)}
        else:
            target_rule = weekly_rule
    else:
        if draft_rule is not None:
            try:
                target_rule = normalize_rule(draft_rule, allow_generate_id=True)
            except ValueError as exc:
                return 400, {"ok": False, "error": str(exc)}
        elif raw_id:
            target_rule = next((r for r in reminder_rules if r.get("id") == raw_id), None)

    if target_rule is None:
        return 404, {"ok": False, "error": "未找到要测试的通知规则"}

    mode = str(target_rule.get("delivery_mode") or "notify")
    msg_format = str(target_rule.get("msg_format") or "text")
    due_time = str(target_rule.get("todo_due_time") or "18:00").strip()

    if is_weekly:
        sample_dl = f"{resolve_nss_public_base()}/weekly-reports/2026-12-21_weekly.xlsx"
        w_ctx = {**SAMPLE_WEEKLY_CONTEXT, "下载链接": sample_dl, "download_url": sample_dl, "操作人": actor or "管理员"}
        title = render_weekly_template_string(target_rule.get("title_template") or DEFAULT_WEEKLY_TITLE_TEMPLATE, w_ctx)
        body = render_weekly_template_string(target_rule.get("body_template") or DEFAULT_WEEKLY_BODY_TEMPLATE, w_ctx)
        todo_summary = render_weekly_template_string(target_rule.get("todo_summary_template") or DEFAULT_WEEKLY_TODO_TEMPLATE, w_ctx)
        act_buttons = build_weekly_report_buttons()
        act_url, act_label = build_weekly_report_action_link()
        ev_type = "weekly_report"
    else:
        sample_v = dict(SAMPLE_REMINDER_VEHICLE)
        title = render_rule_title(target_rule, sample_v)
        body = render_rule_message(target_rule, sample_v)
        todo_summary = render_rule_todo_summary(target_rule, sample_v)
        sample_sc = str(sample_v.get("store_code") or "").strip().upper()
        act_buttons = build_reminder_buttons(sample_sc, day=str(sample_v.get("due_date") or ""))
        act_url, act_label = build_reminder_action_link(str(sample_v.get("due_date") or ""), store_code=sample_sc)
        ev_type = "reminder_due"

    todo_desc = ensure_text_with_action_link(body, act_url, act_label)
    rendered = {
        "title": title,
        "body": body,
        "todo_summary": todo_summary,
        "delivery_mode": mode,
        "msg_format": msg_format,
        "action_url": act_url,
        "action_label": act_label,
        "buttons": act_buttons,
    }

    card_obj = (
        build_nss_feishu_card(
            title,
            body,
            footer="猛士售后智能管理 · NSS 测试通知",
            action_url=act_url,
            action_label=act_label,
            buttons=act_buttons,
        )
        if msg_format == "card"
        else None
    )

    # 优先走 HeroClaw 统一接口投递（仅发单个测试手机号，绝不解析群组或业务角色名单）
    try:
        from mhero_auth.heroclaw import HeroClawClient

        hc = HeroClawClient("nss")
        if hc.enabled:
            today_str = datetime.now().strftime("%Y-%m-%d")
            todo_obj = None
            if mode in ("todo", "both"):
                todo_obj = {
                    "action": "create",
                    "summary": todo_summary,
                    "description": todo_desc,
                    "due_at": f"{today_str} {due_time}:00",
                    "origin_name": "NSS 问卷提醒",
                    "origin_url": act_url,
                    "origin_title": act_label,
                    "action_url": act_url,
                    "action_label": act_label,
                    "system": "nss",
                }
            res = send_via_heroclaw(
                hc,
                action_url=act_url,
                action_label=act_label,
                event_type=ev_type,
                buttons=act_buttons,
                channel=mode,
                sub_type="interactive" if card_obj else "text",
                scene=f"{target_rule['name']}（安全单人测试）",
                rule_id=target_rule["id"],
                open_id=test_open_id,
                phone=phone if has_valid_phone else "",
                recipient_name=recipient_display_name,
                recipient_role="admin",
                title=title,
                text=body,
                card=card_obj,
                todo=todo_obj,
                dry_run=dry_run,
            )
            if not bool(res.get("ok", True)):
                return (502 if not dry_run else 200), {
                    "ok": False,
                    "dry_run": dry_run,
                    "error": str(res.get("error") or "测试发送未成功"),
                    "rendered": rendered,
                    "heroclaw": res,
                }
            return 200, {
                "ok": True,
                "dry_run": dry_run,
                "rendered": rendered,
                "heroclaw": res,
                "message": "演练验证完成（未打扰任何业务人员）" if dry_run else f"已仅向 {recipient_display_name} 发送测试消息",
            }
    except Exception as exc:  # noqa: BLE001
        if not dry_run:
            return 502, {"ok": False, "error": f"测试发送未成功：{exc}", "rendered": rendered}

    if not dry_run:
        # 本地未配置 MHERO_HEROCLAW_URL 时的单人安全回退（仍严格仅发单个指定接收人）
        try:
            from nss.feishu_client import resolve_phone_to_open_id, send_card_message, send_text_message
            from nss.reminder import get_todo_client

            oid = test_open_id or (resolve_phone_to_open_id(phone) if has_valid_phone else "")
            if not oid:
                return 502, {"ok": False, "error": f"{recipient_display_name} 暂未匹配到企业飞书账号", "rendered": rendered}
            with nss_dispatch_context(
                action_url=act_url,
                action_label=act_label,
                event_type=ev_type,
                buttons=act_buttons,
                system_id="nss",
            ):
                if mode in ("notify", "both"):
                    if card_obj is not None:
                        send_card_message(oid, card_obj)
                    else:
                        send_text_message(oid, body)
                if mode in ("todo", "both"):
                    t_cli = get_todo_client(dry_run=False)
                    if t_cli is not None:
                        today_str = beijing_today().isoformat()
                        t_cli.upsert_todo(
                            "",
                            summary=todo_summary,
                            assignee_open_ids=[oid],
                            description=todo_desc,
                            due_at=f"{today_str} {due_time}:00",
                            origin_name="NSS 问卷提醒",
                            origin_url=act_url,
                            origin_title=act_label,
                            system="nss",
                        )
            return 200, {
                "ok": True,
                "dry_run": False,
                "rendered": rendered,
                "message": f"已仅向 {recipient_display_name} 发送测试消息",
            }
        except Exception as exc:  # noqa: BLE001
            return 502, {"ok": False, "error": f"测试发送未成功：{exc}", "rendered": rendered}

    return 200, {
        "ok": True,
        "dry_run": True,
        "rendered": rendered,
        "message": "已完成模板语法与示例渲染演练（未发送真实消息）",
    }
