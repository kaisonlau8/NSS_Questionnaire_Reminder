"""控制台可改配置：资格规则、偏移天数、调度开关。"""

from __future__ import annotations

import copy
import os
import re
from typing import Any

from nss.jsonutil import load_json, save_json
from nss.paths import SETTINGS_EXAMPLE_PATH, SETTINGS_PATH
from nss.rules import (
    DEFAULT_RULE_ID,
    build_default_rule,
    generate_rule_id,
    normalize_rule,
    normalize_rules_list,
)

try:
    from mhero_auth.feishu_todo import normalize_todo_config as _shared_normalize_todo_config
except ImportError:  # pragma: no cover - optional shared package
    _shared_normalize_todo_config = None  # type: ignore[assignment]


def _parse_bool_flag(value: Any, default: bool) -> bool:
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    raw = str(value).strip().lower()
    if raw in ("1", "true", "on", "yes", "y", "t"):
        return True
    if raw in ("0", "false", "off", "no", "n", "f", ""):
        return False
    return bool(default)


def normalize_feishu_todo_settings(
    raw: Any = None,
    *,
    default_supervisor: bool = True,
    default_store: bool = True,
) -> dict[str, bool]:
    if _shared_normalize_todo_config is not None:
        return _shared_normalize_todo_config(
            raw,
            default_supervisor=default_supervisor,
            default_store=default_store,
        )
    src = raw if isinstance(raw, dict) else {}
    return {
        "todo_for_supervisor": _parse_bool_flag(src.get("todo_for_supervisor"), default_supervisor),
        "todo_for_store": _parse_bool_flag(src.get("todo_for_store"), default_store),
    }


def get_todo_config(settings: dict[str, Any] | None = None) -> dict[str, bool]:
    """获取 NSS 飞书待办创建对象配置（默认督导与门店联络人均开启）。"""
    cfg = settings if settings is not None else load_settings()
    raw = cfg.get("feishu_todo") if isinstance(cfg, dict) else None
    return normalize_feishu_todo_settings(raw, default_supervisor=True, default_store=True)

# 已下线的旧数据源 id → 当前 NPS调研-90天 数据源。
# 线上 config/settings.json 可能仍残留旧 id，加载时自动迁移，避免 TableIdNotFound。
LEGACY_SOURCE_ID_MAP = {
    "tblc8vCaxiWyi64Y": "tbl21UrApvymjWv9",
    "vewRnrIcmG": "vewlkVO06W",
}


def _migrate_legacy_source_ids(source: dict[str, Any]) -> dict[str, Any]:
    """把已知失效的 table_id / view_id 映射到当前数据源，未知 id 原样保留。"""
    for key in ("table_id", "view_id"):
        value = str(source.get(key) or "").strip()
        if value in LEGACY_SOURCE_ID_MAP:
            source[key] = LEGACY_SOURCE_ID_MAP[value]
    return source


DEFAULT_SETTINGS: dict[str, Any] = {
    "offset_days": 89,
    "remind_hour": 9,
    "remind_minute": 0,
    "scheduler_enabled": True,
    "eligibility": {
        "series_names": ["全新M817"],
        "excluded_data_types": ["试驾车"],
    },
    "rules": [build_default_rule()],
    "public_base_url": "",
    "feishu_todo": {
        "todo_for_supervisor": True,
        "todo_for_store": True,
    },
    "weekly_report": {
        "enabled": False,
        "weekday": 0,
        "hour": 9,
        "minute": 30,
        "chat_id": "oc_ba8af247db2e2dc4955b1d01652add82",
        "dry_run": True,
        "link_base": "",
        "state_path": "weekly_report_state.json",
        "sending_timeout_seconds": 21600,
        "source": {
            "app_token": "J0BBb0z2ua4bzEs7gumc0YQXn80",
            "table_id": "tbl21UrApvymjWv9",
            "view_id": "vewlkVO06W",
        },
        "filters": {
            "type_field": "问卷类型",
            "type_value": "NPS调研",
            "period_field": "调研时间",
            "period_value": "90天",
            "combined_value": "NPS调研-90天",
            "combined_fields": ["问卷类型", "调研时间", "问卷名称"],
        },
        "nps_field": "",
    },
    "survey_participation": {
        # 默认与 weekly_report.source 相同：NPS调研-90天
        "source": {
            "app_token": "J0BBb0z2ua4bzEs7gumc0YQXn80",
            "table_id": "tbl21UrApvymjWv9",
            "view_id": "vewlkVO06W",
        },
    },
}


def validate_weekly_report_schedule(config: dict[str, Any]) -> None:
    """周一为 0；每天固定任务前后 5 分钟（含端点、跨午夜）禁止运行周报。"""
    values = {}
    for key, upper in (("weekday", 6), ("hour", 23), ("minute", 59)):
        raw = config.get(key, DEFAULT_SETTINGS["weekly_report"][key])
        if isinstance(raw, bool) or not isinstance(raw, (int, str)) or not re.fullmatch(r"\d+", str(raw)):
            raise ValueError(f"weekly_report.{key} 必须是 0~{upper} 的整数")
        value = int(raw)
        if not 0 <= value <= upper:
            raise ValueError(f"weekly_report.{key} 必须是 0~{upper} 的整数")
        values[key] = value
    minute_of_day = values["hour"] * 60 + values["minute"]
    for reserved in (0, 8 * 60 + 30, 9 * 60, 12 * 60):
        distance = abs(minute_of_day - reserved)
        if min(distance, 1440 - distance) <= 5:
            raise ValueError("周报时间必须避开 00:00、08:30、09:00、12:00 前后 5 分钟（含端点）")


def normalize_weekly_report_settings(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("weekly_report 必须是配置对象")
    cfg = copy.deepcopy(DEFAULT_SETTINGS["weekly_report"])
    for key in cfg:
        if key not in raw:
            continue
        if key in ("source", "filters"):
            if not isinstance(raw[key], dict):
                raise ValueError(f"weekly_report.{key} 必须是配置对象")
            cfg[key].update({k: v for k, v in raw[key].items() if k in cfg[key]})
        else:
            cfg[key] = raw[key]
    for key in ("enabled", "dry_run"):
        if not isinstance(cfg[key], bool):
            raise ValueError(f"weekly_report.{key} 必须是 true 或 false")
    validate_weekly_report_schedule(cfg)
    for key in ("weekday", "hour", "minute"):
        cfg[key] = int(cfg[key])
    for key in ("chat_id", "link_base", "nps_field"):
        cfg[key] = str(cfg[key] or "").strip()
    if not isinstance(cfg["state_path"], str) or not cfg["state_path"].strip():
        raise ValueError("weekly_report.state_path 必须是非空路径")
    cfg["state_path"] = cfg["state_path"].strip()
    timeout = cfg["sending_timeout_seconds"]
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, str))
            or not re.fullmatch(r"\d+", str(timeout)) or int(timeout) <= 0):
        raise ValueError("weekly_report.sending_timeout_seconds 必须是正整数秒数")
    cfg["sending_timeout_seconds"] = int(timeout)
    for key, value in cfg["source"].items():
        cfg["source"][key] = str(value or "").strip()
        if key != "view_id" and not cfg["source"][key]:
            raise ValueError(f"weekly_report.source.{key} 不能为空")
    _migrate_legacy_source_ids(cfg["source"])
    for key, value in cfg["filters"].items():
        if key == "combined_fields":
            if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
                raise ValueError("weekly_report.filters.combined_fields 必须是字段名列表")
            cfg["filters"][key] = [v.strip() for v in value]
        elif not isinstance(value, str) or not value.strip():
            raise ValueError(f"weekly_report.filters.{key} 必须是非空文本")
        else:
            cfg["filters"][key] = value.strip()
    return cfg


def _weekly_env_overrides(config: dict[str, Any]) -> dict[str, Any]:
    cfg = copy.deepcopy(config)
    for key in ("app_token", "table_id", "view_id"):
        value = os.getenv(f"NSS_WEEKLY_BITABLE_{key.upper()}")
        if value is not None:
            cfg["source"][key] = value.strip()
    for key in ("chat_id", "link_base", "state_path", "sending_timeout_seconds"):
        value = os.getenv(f"NSS_WEEKLY_{key.upper()}")
        if value is not None:
            cfg[key] = value.strip()
    return normalize_weekly_report_settings(cfg)


def _normalize_source(
    raw: Any,
    fallback: dict[str, Any],
    label: str,
) -> dict[str, str]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f"{label} 必须是配置对象")
    source = {
        key: fallback.get(key) or ""
        for key in ("app_token", "table_id", "view_id")
    }
    source.update({key: value for key, value in raw.items() if key in source})
    for key in source:
        source[key] = str(source[key] or "").strip()
        if key != "view_id" and not source[key]:
            raise ValueError(f"{label}.{key} 不能为空")
    return _migrate_legacy_source_ids(source)


def normalize_survey_participation_settings(
    raw: Any,
    weekly_source: dict[str, Any],
) -> dict[str, Any]:
    """参与调研数据源；未单独配置时跟随周报 source（含 NSS_WEEKLY_* 覆盖）。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("survey_participation 必须是配置对象")
    return {
        "source": _normalize_source(
            raw.get("source"),
            weekly_source,
            "survey_participation.source",
        )
    }


def _survey_env_overrides(config: dict[str, Any]) -> dict[str, Any]:
    cfg = copy.deepcopy(config)
    for key in ("app_token", "table_id", "view_id"):
        value = os.getenv(f"NSS_SURVEY_BITABLE_{key.upper()}")
        if value is not None and value.strip():
            cfg["source"][key] = value.strip()
    return normalize_survey_participation_settings(cfg, cfg["source"])


def _normalize_eligibility(raw: Any) -> dict[str, Any]:
    cfg = raw if isinstance(raw, dict) else {}
    defaults = DEFAULT_SETTINGS["eligibility"]

    def _str_list(value: Any, fallback: list[str]) -> list[str]:
        if isinstance(value, str):
            value = [value]
        if not value:
            value = fallback
        return [str(x).strip() for x in value if str(x or "").strip()]

    return {
        "series_names": _str_list(cfg.get("series_names"), defaults["series_names"]),
        "excluded_data_types": _str_list(cfg.get("excluded_data_types"), defaults["excluded_data_types"]),
    }


def load_settings() -> dict[str, Any]:
    raw = load_json(SETTINGS_PATH, None)
    if not isinstance(raw, dict):
        raw = load_json(SETTINGS_EXAMPLE_PATH, {})
        if not isinstance(raw, dict):
            raw = {}
    data = copy.deepcopy(DEFAULT_SETTINGS)
    data.update({k: v for k, v in raw.items() if k in DEFAULT_SETTINGS})
    try:
        data["offset_days"] = max(1, int(data.get("offset_days") or 89))
    except (TypeError, ValueError):
        data["offset_days"] = 89
    try:
        data["remind_hour"] = min(23, max(0, int(data.get("remind_hour") or 9)))
        data["remind_minute"] = min(59, max(0, int(data.get("remind_minute") or 0)))
    except (TypeError, ValueError):
        data["remind_hour"] = 9
        data["remind_minute"] = 0
    data["scheduler_enabled"] = bool(data.get("scheduler_enabled", True))
    data["eligibility"] = _normalize_eligibility(raw.get("eligibility") or data["eligibility"])
    if isinstance(raw.get("rules"), list):
        try:
            data["rules"] = normalize_rules_list(raw["rules"])
        except ValueError:
            data["rules"] = [
                build_default_rule(
                    offset_days=data["offset_days"],
                    remind_hour=data["remind_hour"],
                    remind_minute=data["remind_minute"],
                    series_names=data["eligibility"]["series_names"],
                    excluded_data_types=data["eligibility"]["excluded_data_types"],
                )
            ]
    else:
        data["rules"] = [
            build_default_rule(
                offset_days=data["offset_days"],
                remind_hour=data["remind_hour"],
                remind_minute=data["remind_minute"],
                series_names=data["eligibility"]["series_names"],
                excluded_data_types=data["eligibility"]["excluded_data_types"],
            )
        ]
    data["public_base_url"] = str(os.getenv("NSS_PUBLIC_BASE_URL", data["public_base_url"]) or "").strip()
    data["feishu_todo"] = normalize_feishu_todo_settings(
        raw.get("feishu_todo"),
        default_supervisor=True,
        default_store=True,
    )
    data["weekly_report"] = _weekly_env_overrides(normalize_weekly_report_settings(data["weekly_report"]))
    data["survey_participation"] = _survey_env_overrides(
        normalize_survey_participation_settings(
            raw.get("survey_participation"),
            data["weekly_report"]["source"],
        )
    )
    return data


def save_settings(data: dict[str, Any]) -> dict[str, Any]:
    merged = load_settings()
    for key in ("offset_days", "remind_hour", "remind_minute"):
        if key in data:
            merged[key] = int(data[key])
    if "scheduler_enabled" in data:
        merged["scheduler_enabled"] = bool(data["scheduler_enabled"])
    if "eligibility" in data:
        merged["eligibility"] = _normalize_eligibility(data["eligibility"])
    if "rules" in data:
        merged["rules"] = normalize_rules_list(data["rules"])
        # 默认规则存在时同步顶层偏移天数与时间，保持向后兼容
        for rule in merged["rules"]:
            if rule.get("id") == DEFAULT_RULE_ID or rule.get("is_legacy_default"):
                merged["offset_days"] = int(rule["trigger"]["offset_days"])
                hh, mm = rule["trigger"]["time"].split(":")
                merged["remind_hour"] = int(hh)
                merged["remind_minute"] = int(mm)
                break
    if "public_base_url" in data:
        merged["public_base_url"] = str(data["public_base_url"] or "").strip()
    if "feishu_todo" in data or "todo_for_supervisor" in data or "todo_for_store" in data:
        todo_merged = dict(
            normalize_feishu_todo_settings(
                merged.get("feishu_todo"),
                default_supervisor=True,
                default_store=True,
            )
        )
        if "feishu_todo" in data:
            raw_todo = data["feishu_todo"]
            if not isinstance(raw_todo, dict):
                raise ValueError("feishu_todo 必须是配置对象")
            for k in ("todo_for_supervisor", "todo_for_store"):
                if k in raw_todo:
                    todo_merged[k] = raw_todo[k]
        for k in ("todo_for_supervisor", "todo_for_store"):
            if k in data:
                todo_merged[k] = data[k]
        merged["feishu_todo"] = normalize_feishu_todo_settings(
            todo_merged,
            default_supervisor=True,
            default_store=True,
        )
    if "weekly_report" in data:
        raw = data["weekly_report"]
        if not isinstance(raw, dict):
            raise ValueError("weekly_report 必须是配置对象")
        weekly = copy.deepcopy(merged["weekly_report"])
        for key, value in raw.items():
            if key in ("source", "filters") and isinstance(value, dict):
                weekly[key].update(value)
            else:
                weekly[key] = value
        merged["weekly_report"] = normalize_weekly_report_settings(weekly)
    if "survey_participation" in data:
        raw = data["survey_participation"]
        if not isinstance(raw, dict):
            raise ValueError("survey_participation 必须是配置对象")
        participation = copy.deepcopy(merged["survey_participation"])
        for key, value in raw.items():
            if key == "source" and isinstance(value, dict):
                participation["source"].update(value)
            else:
                participation[key] = value
        merged["survey_participation"] = normalize_survey_participation_settings(
            participation, merged["weekly_report"]["source"]
        )
    save_json(SETTINGS_PATH, merged)
    return load_settings()


def list_rules() -> list[dict[str, Any]]:
    return list(load_settings().get("rules") or [])


def get_rule(rule_id: str) -> dict[str, Any] | None:
    target = str(rule_id or "").strip()
    for rule in list_rules():
        if rule.get("id") == target:
            return rule
    return None


def create_rule(raw: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(raw, dict):
        raise ValueError("规则必须是配置对象")
    candidate = normalize_rule(raw, allow_generate_id=True)
    existing = list_rules()
    if any(r.get("id") == candidate["id"] for r in existing):
        raise ValueError(f"规则 id 已存在: {candidate['id']}")
    existing.append(candidate)
    updated = save_settings({"rules": existing})
    saved_rules = updated["rules"]
    saved = next(r for r in saved_rules if r["id"] == candidate["id"])
    return saved, saved_rules


def update_rule(rule_id: str, raw: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(raw, dict):
        raise ValueError("规则必须是配置对象")
    target = str(rule_id or "").strip()
    existing = list_rules()
    idx = next((i for i, r in enumerate(existing) if r.get("id") == target), None)
    if idx is None:
        raise KeyError(f"未找到规则: {target}")
    payload = dict(raw)
    payload["id"] = target
    payload.setdefault("is_legacy_default", bool(existing[idx].get("is_legacy_default")))
    candidate = normalize_rule(payload, allow_generate_id=False)
    existing[idx] = candidate
    updated = save_settings({"rules": existing})
    saved_rules = updated["rules"]
    saved = next(r for r in saved_rules if r["id"] == target)
    return saved, saved_rules


def delete_rule(rule_id: str) -> list[dict[str, Any]]:
    target = str(rule_id or "").strip()
    existing = list_rules()
    remaining = [r for r in existing if r.get("id") != target]
    if len(remaining) == len(existing):
        raise KeyError(f"未找到规则: {target}")
    updated = save_settings({"rules": remaining})
    return updated["rules"]


def toggle_rule(rule_id: str, enabled: bool | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    target = str(rule_id or "").strip()
    existing = list_rules()
    idx = next((i for i, r in enumerate(existing) if r.get("id") == target), None)
    if idx is None:
        raise KeyError(f"未找到规则: {target}")
    current = dict(existing[idx])
    current["enabled"] = (not bool(current.get("enabled", True))) if enabled is None else bool(enabled)
    existing[idx] = normalize_rule(current, allow_generate_id=False)
    updated = save_settings({"rules": existing})
    saved_rules = updated["rules"]
    saved = next(r for r in saved_rules if r["id"] == target)
    return saved, saved_rules


def duplicate_rule(rule_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    source = get_rule(rule_id)
    if source is None:
        raise KeyError(f"未找到规则: {rule_id}")
    clone = copy.deepcopy(source)
    base_name = str(source.get("name") or "规则").strip()
    clone["name"] = (base_name[:74] + "（副本）") if len(base_name) > 74 else f"{base_name}（副本）"
    clone["id"] = generate_rule_id(base_name)
    clone["enabled"] = False
    clone["is_legacy_default"] = False
    return create_rule(clone)
