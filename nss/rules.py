"""自定义提醒规则引擎（纯函数，不碰网络与磁盘）。

将原先写死的「全新M817 / 排除试驾车 / +89 天 / 09:00 / 固定正文」抽象为可配置的规则对象：
- 支持基于任意已注册字段自定义条件与操作符（文本、枚举、日期、数值、布尔）；
- 支持单层 AND/OR 以及多层条件组 `(A 且 B) 或 (C 且 D)`；
- 按每条规则动态计算到期日（delivery_date + offset_days），改天数立即生效；
- 兼容旧 config/settings.json（自动合成默认规则 default-nss-90d）。
"""

from __future__ import annotations

import copy
import math
import re
import unicodedata
import uuid
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any

DEFAULT_DATASET_ID = "default-delivery"
DEFAULT_RULE_ID = "default-nss-90d"
HERO_DEFAULT_REMINDER_ID = "nss_90d_reminder"
WEEKLY_NOTIFY_RULE_ID = "nss_weekly_report"
DEFAULT_RULE_NAME = "全新M817 · 90天NSS调研前日提醒"
DEFAULT_RULE_DESC = "交付 89 天后，当天 09:00 提醒门店服务经理与对应督导（仅「全新M817」车系，试驾车除外）"
DEFAULT_TITLE_TEMPLATE = "NSS 满意度调研回访提醒 · {门店名称}"
LEGACY_DEFAULT_TITLE_TEMPLATES = frozenset({
    "NSS 满意度问卷回访提醒 · {门店名称}",
})
LEGACY_DEFAULT_MESSAGE_TEMPLATES = frozenset({
    (
        "VIN：{vin}\n"
        "交付日期：{delivery_date}\n"
        "车牌号：{plate}\n"
        "车系：{series_name}\n"
        "车型：{model}\n"
        "交付门店：{store}\n"
        "门店服务经理：{manager_name}\n"
        "该用户明天将会收到 NSS 满意度调研问卷，请及时跟进！"
    ),
})
DEFAULT_MESSAGE_TEMPLATE = (
    "车架号：{车架号}\n"
    "交付日期：{交付日期}\n"
    "车牌号：{车牌号}\n"
    "车系：{车系}\n"
    "车型：{车型}\n"
    "交付门店：{门店名称}\n"
    "门店服务经理：{售后负责人}\n"
    "该客户明日将收到 NSS 满意度调研问卷，请提前做好回访关怀与服务跟进。"
)
LEGACY_DEFAULT_TODO_TEMPLATES = frozenset({
    "[{rule_name}] {store} {vin_tail}",
})
DEFAULT_TODO_SUMMARY_TEMPLATE = "NSS 调研前日回访：{门店名称} {车架号后6位}"


def is_legacy_default_message_template(template: Any) -> bool:
    """识别历史默认英文变量提醒正文模板（含带「触发规则：{rule_name}」/「触发提醒规则：{rule_name}」的生产历史变体）。"""
    if not isinstance(template, str):
        return False
    stripped = template.strip()
    if stripped in LEGACY_DEFAULT_MESSAGE_TEMPLATES:
        return True
    if stripped.startswith("VIN：{vin}") and "该用户明天将会收到 NSS 满意度" in stripped:
        return True
    return False

LEGACY_DEFAULT_WEEKLY_TITLE_TEMPLATES = frozenset({
    "NSS 周报｜{周期起止}",
})
DEFAULT_WEEKLY_TITLE_TEMPLATE = "NSS 满意度调研周报｜{周期起止}"
LEGACY_DEFAULT_WEEKLY_BODY_TEMPLATES = frozenset({
    (
        "NSS 周报｜{周期起止}（北京时间）\n"
        "提醒 {提醒台数} 台（按车架号去重），已填写 {已填台数} 台（填写率 {填写率}）\n"
        "大区前列：{大区前列}\n"
        "大区待提升：{大区待提升}\n"
        "明细下载：{下载链接}"
    ),
})
DEFAULT_WEEKLY_BODY_TEMPLATE = (
    "NSS 满意度调研周报｜{周期起止}\n"
    "本周回访提醒 {提醒台数} 台，已完成问卷 {已填台数} 台（填写率 {填写率}）\n"
    "区域填写率前列：{大区前列}\n"
    "待重点提升区域：{大区待提升}\n"
    "周报明细下载：{下载链接}"
)
LEGACY_DEFAULT_WEEKLY_TODO_TEMPLATES = frozenset({
    "审阅 NSS 问卷填写率周报（{周期起止}）",
})
DEFAULT_WEEKLY_TODO_TEMPLATE = "审阅 NSS 满意度调研周报（{周期起止}）"

DELIVERY_MODES = ("notify", "todo", "both")
MSG_FORMATS = ("text", "card")

TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
RULE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
DATASET_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CN_DATE_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
PLACEHOLDER_RE = re.compile(r"\{([^{}\r\n]+)\}")
DELIVERY_FIELD_PREFIX = "delivery:"
CUSTOM_FIELD_PREFIX = "custom:"
STORE_FIELD_PREFIX = "store:"
_DATE_HEADER_HINT_RE = re.compile(r"(?:时间|日期|date|time)", re.IGNORECASE)
_CODE_HEADER_HINT_RE = re.compile(r"(?:编码|代码|编号|序号|单号|订单号|vin|车牌|号|id)", re.IGNORECASE)

CASE_INSENSITIVE_FIELDS = frozenset({"vin", "owner_id", "store_code", "delivery_store_code", "plate"})

DATE_FIELD_DEFS: tuple[dict[str, str], ...] = (
    {"value": "delivery_date", "label": "交付日期"},
)
VALID_DATE_FIELDS = frozenset(item["value"] for item in DATE_FIELD_DEFS)

RECIPIENT_ROLE_DEFS: tuple[dict[str, str], ...] = (
    {"value": "manager", "label": "门店服务经理"},
    {"value": "supervisor", "label": "对应门店督导"},
    {"value": "national", "label": "全国收件人"},
)
VALID_RECIPIENT_ROLES = frozenset(item["value"] for item in RECIPIENT_ROLE_DEFS)

OPERATOR_DEFS: tuple[dict[str, str], ...] = (
    {"key": "in", "label": "属于", "value_kind": "list"},
    {"key": "not_in", "label": "不属于", "value_kind": "list"},
    {"key": "eq", "label": "等于", "value_kind": "scalar"},
    {"key": "neq", "label": "不等于", "value_kind": "scalar"},
    {"key": "contains", "label": "包含", "value_kind": "scalar"},
    {"key": "not_contains", "label": "不包含", "value_kind": "scalar"},
    {"key": "starts_with", "label": "开头是", "value_kind": "scalar"},
    {"key": "gt", "label": "大于", "value_kind": "scalar"},
    {"key": "gte", "label": "大于等于", "value_kind": "scalar"},
    {"key": "lt", "label": "小于", "value_kind": "scalar"},
    {"key": "lte", "label": "小于等于", "value_kind": "scalar"},
    {"key": "between", "label": "介于区间", "value_kind": "range"},
    {"key": "is_empty", "label": "为空", "value_kind": "none"},
    {"key": "is_not_empty", "label": "非空", "value_kind": "none"},
    {"key": "is_true", "label": "是", "value_kind": "none"},
    {"key": "is_false", "label": "否", "value_kind": "none"},
)
OPERATORS_BY_KEY: dict[str, dict[str, str]] = {op["key"]: op for op in OPERATOR_DEFS}

ENUM_OPS = ("in", "not_in", "eq", "neq", "contains", "not_contains", "starts_with", "is_empty", "is_not_empty")
TEXT_OPS = ("contains", "not_contains", "eq", "neq", "in", "not_in", "starts_with", "is_empty", "is_not_empty")
DATE_OPS = ("gte", "lte", "gt", "lt", "between", "eq", "neq", "is_empty", "is_not_empty")
NUMBER_OPS = ("lte", "lt", "gte", "gt", "eq", "neq", "between", "is_empty", "is_not_empty")
BOOL_OPS = ("is_false", "is_true")
DELIVERY_NUMBER_OPS = ("eq", "neq", "gt", "gte", "lt", "lte", "between", "in", "not_in", "is_empty", "is_not_empty")
DELIVERY_DATE_OPS = ("gte", "lte", "gt", "lt", "between", "eq", "neq", "contains", "is_empty", "is_not_empty")
DELIVERY_ALL_OPS = frozenset(ENUM_OPS) | frozenset(DATE_OPS) | frozenset(NUMBER_OPS)

FIELD_DEFS: tuple[dict[str, Any], ...] = (
    {
        "key": "series_name",
        "label": "车系名称",
        "group": "车辆档案",
        "type": "enum",
        "operators": ENUM_OPS,
        "description": "DMS 客户车辆关系中的车系名称，如 全新M817、M817、917",
    },
    {
        "key": "data_type",
        "label": "数据类型",
        "group": "车辆档案",
        "type": "enum",
        "operators": ("not_in", "in", "eq", "neq", "contains", "not_contains", "is_empty", "is_not_empty"),
        "description": "如 客户、质检、试驾车（空值会被 not_in / neq 放行）",
    },
    {
        "key": "model",
        "label": "车型名称",
        "group": "车辆档案",
        "type": "enum",
        "operators": ENUM_OPS,
        "description": "DMS 车型名称",
    },
    {
        "key": "aftersales_series",
        "label": "售后车系",
        "group": "车辆档案",
        "type": "enum",
        "operators": ENUM_OPS,
        "description": "DMS 售后车系字段",
    },
    {
        "key": "delivery_date",
        "label": "交付日期",
        "group": "车辆档案",
        "type": "date",
        "operators": DATE_OPS,
        "description": "车辆实际交付日期（YYYY-MM-DD）",
    },
    {
        "key": "plate",
        "label": "车牌号",
        "group": "车辆档案",
        "type": "text",
        "operators": TEXT_OPS,
        "description": "车辆牌照，支持前缀匹配（如 鄂A、京A）或为空/非空",
    },
    {
        "key": "vin",
        "label": "VIN",
        "group": "车辆档案",
        "type": "text",
        "operators": TEXT_OPS,
        "description": "车辆识别代号（忽略大小写）",
    },
    {
        "key": "owner_id",
        "label": "客户编号",
        "group": "车主档案",
        "type": "text",
        "operators": TEXT_OPS,
        "description": "车主/客户唯一编号（忽略大小写）",
    },
    {
        "key": "customer_name",
        "label": "客户姓名",
        "group": "车主档案",
        "type": "text",
        "operators": TEXT_OPS,
        "description": "登记车主或用车人姓名",
    },
    {
        "key": "region",
        "label": "所属大区",
        "group": "门店与区域",
        "type": "enum",
        "operators": ENUM_OPS,
        "description": "按所属门店编码对应的所属大区",
    },
    {
        "key": "store_code",
        "label": "所属门店编码",
        "group": "门店与区域",
        "type": "enum",
        "operators": ENUM_OPS,
        "description": "DMS 所属门店编码（忽略大小写）",
    },
    {
        "key": "store",
        "label": "所属门店名称",
        "group": "门店与区域",
        "type": "text",
        "operators": TEXT_OPS,
        "description": "DMS 所属门店名称",
    },
    {
        "key": "delivery_store_code",
        "label": "交付门店编码",
        "group": "门店与区域",
        "type": "enum",
        "operators": ENUM_OPS,
        "description": "DMS 交付门店编码（忽略大小写）",
    },
    {
        "key": "delivery_store",
        "label": "交付门店名称",
        "group": "门店与区域",
        "type": "text",
        "operators": TEXT_OPS,
        "description": "DMS 交付门店名称",
    },
    {
        "key": "matched_store",
        "label": "匹配门店名称",
        "group": "门店与区域",
        "type": "text",
        "operators": TEXT_OPS,
        "description": "考核门店清单中匹配到的门店名称",
    },
    {
        "key": "unmatched",
        "label": "是否未匹配门店",
        "group": "门店与区域",
        "type": "boolean",
        "operators": BOOL_OPS,
        "description": "按所属门店编码是否未匹配到考核门店",
    },
    {
        "key": "survey_participation_label",
        "label": "用户是否参与调研",
        "group": "调研与评分",
        "type": "enum",
        "operators": ("eq", "neq", "in", "not_in"),
        "fixed_options": ("参加", "未参加", "未同步"),
        "description": "NPS 90 天调研参与状态",
    },
    {
        "key": "aftersales_nps_score",
        "label": "售后 NPS 打分",
        "group": "调研与评分",
        "type": "number",
        "operators": NUMBER_OPS,
        "description": "第 12 题售后服务满意度（0~10 整数；未打分时为空，不会当成 0）",
    },
)
FIELDS_BY_KEY: dict[str, dict[str, Any]] = {f["key"]: f for f in FIELD_DEFS}

TEMPLATE_VARS: tuple[dict[str, str], ...] = (
    {"key": "vin", "label": "车架号（VIN）", "example": "LSVAA1234BC56789"},
    {"key": "vin_tail", "label": "车架号后6位", "example": "C56789"},
    {"key": "owner_id", "label": "客户编号", "example": "C100088"},
    {"key": "customer_name", "label": "客户姓名", "example": "张先生"},
    {"key": "delivery_date", "label": "交付日期", "example": "2026-09-12"},
    {"key": "due_date", "label": "提醒日期", "example": "2026-12-10"},
    {"key": "plate", "label": "车牌号", "example": "鄂A88888"},
    {"key": "series_name", "label": "车系", "example": "全新M817"},
    {"key": "aftersales_series", "label": "售后车系", "example": "M817"},
    {"key": "model", "label": "车型", "example": "全新M817 HERO"},
    {"key": "data_type", "label": "数据类型", "example": "客户"},
    {"key": "store", "label": "所属门店", "example": "猛士汽车武汉交付中心"},
    {"key": "store_code", "label": "所属门店编码", "example": "S001"},
    {"key": "delivery_store", "label": "交付门店", "example": "猛士汽车武汉交付中心"},
    {"key": "matched_store", "label": "考核门店名称", "example": "武汉交付中心"},
    {"key": "region", "label": "所属大区", "example": "华中区"},
    {"key": "manager_name", "label": "门店服务经理", "example": "张三"},
    {"key": "survey_participation_label", "label": "参与调研状态", "example": "未参加"},
    {"key": "aftersales_nps_score", "label": "售后 NPS 打分", "example": "9"},
    {"key": "rule_name", "label": "规则名称", "example": DEFAULT_RULE_NAME},
    {"key": "offset_days", "label": "偏移天数", "example": "89"},
)
TEMPLATE_VAR_ALIASES: dict[str, str] = {
    "车架号": "vin",
    "VIN": "vin",
    "车架号后6位": "vin_tail",
    "客户编号": "owner_id",
    "车主ID": "owner_id",
    "客户姓名": "customer_name",
    "车主姓名": "customer_name",
    "交付日期": "delivery_date",
    "提醒日期": "due_date",
    "车牌号": "plate",
    "车系": "series_name",
    "series": "series_name",
    "售后车系": "aftersales_series",
    "车型": "model",
    "数据类型": "data_type",
    "门店名称": "store",
    "所属门店": "store",
    "store_name": "store",
    "交付门店": "delivery_store",
    "门店编码": "store_code",
    "所属门店编码": "store_code",
    "考核门店名称": "matched_store",
    "区域": "region",
    "所属大区": "region",
    "售后负责人": "manager_name",
    "门店服务经理": "manager_name",
    "服务经理": "manager_name",
    "参与调研状态": "survey_participation_label",
    "售后NPS打分": "aftersales_nps_score",
    "规则名称": "rule_name",
    "偏移天数": "offset_days",
}
WEEKLY_TEMPLATE_VARS: tuple[dict[str, str], ...] = (
    {"key": "周期起止", "label": "周期起止", "example": "2026-12-21 ~ 2026-12-27"},
    {"key": "提醒台数", "label": "提醒台数", "example": "68"},
    {"key": "已填台数", "label": "已填台数", "example": "54"},
    {"key": "填写率", "label": "填写率", "example": "79.4%"},
    {"key": "大区前列", "label": "大区前列", "example": "华中区 20/22（90.9%）"},
    {"key": "大区待提升", "label": "大区待提升", "example": "北区 8/14（57.1%）"},
    {"key": "未提醒已填台数", "label": "未提醒已填台数", "example": "3"},
    {"key": "下载链接", "label": "下载链接", "example": "https://sso-after-sales.m-hero.com/nss/weekly-reports/2026-12-21_weekly.xlsx"},
)
VALID_WEEKLY_TEMPLATE_VARS = frozenset(
    {item["key"] for item in WEEKLY_TEMPLATE_VARS}
    | {"week_range", "reminder_count", "filled_count", "fill_rate", "top_regions", "bottom_regions", "unreminded_vin_count", "download_url", "操作人"}
)
VALID_TEMPLATE_VARS = frozenset({item["key"] for item in TEMPLATE_VARS} | set(TEMPLATE_VAR_ALIASES.keys()) | {"操作人"})


def is_delivery_field(field: str) -> bool:
    return isinstance(field, str) and field.startswith(DELIVERY_FIELD_PREFIX) and len(field) > len(DELIVERY_FIELD_PREFIX)


def is_custom_field(field: str) -> bool:
    return isinstance(field, str) and field.startswith(CUSTOM_FIELD_PREFIX) and len(field) > len(CUSTOM_FIELD_PREFIX)


def is_store_field(field: str) -> bool:
    return isinstance(field, str) and field.startswith(STORE_FIELD_PREFIX) and len(field) > len(STORE_FIELD_PREFIX)


def is_dynamic_field(field: str) -> bool:
    return is_delivery_field(field) or is_custom_field(field) or is_store_field(field)


def delivery_field_name(field: str) -> str:
    if is_delivery_field(field):
        return field[len(DELIVERY_FIELD_PREFIX):].strip()
    if is_custom_field(field):
        return field[len(CUSTOM_FIELD_PREFIX):].strip()
    if is_store_field(field):
        return field[len(STORE_FIELD_PREFIX):].strip()
    return ""


def dynamic_field_prefix(field: str) -> str:
    if is_store_field(field):
        return STORE_FIELD_PREFIX
    return CUSTOM_FIELD_PREFIX if is_custom_field(field) else DELIVERY_FIELD_PREFIX


def _field_label(field: str) -> str:
    if field in FIELDS_BY_KEY:
        return str(FIELDS_BY_KEY[field]["label"])
    if is_delivery_field(field):
        return f"交付明细·{delivery_field_name(field)}"
    if is_store_field(field):
        return f"门店属性·{delivery_field_name(field)}"
    if is_custom_field(field):
        return f"自定义表·{delivery_field_name(field)}"
    return field


def normalize_text(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value if value is not None else "")).strip()


def _parse_iso_date(value: Any) -> date | None:
    if isinstance(value, str) and len(value) == 10 and value[4] == "-" and value[7] == "-":
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = normalize_text(value)
    if not text:
        return None
    cn = CN_DATE_RE.search(text)
    if cn:
        try:
            return date(int(cn.group(1)), int(cn.group(2)), int(cn.group(3)))
        except ValueError:
            return None
    head = text.split()[0][:10]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(head, fmt).date()
        except ValueError:
            continue
    return None


def _parse_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    text = normalize_text(value)
    if not text:
        return None
    try:
        num = float(text)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _format_num(num: float) -> str:
    return str(int(num)) if num.is_integer() else str(num)


def build_default_rule(
    *,
    offset_days: int = 89,
    remind_hour: int = 9,
    remind_minute: int = 0,
    series_names: list[str] | None = None,
    excluded_data_types: list[str] | None = None,
) -> dict[str, Any]:
    """根据传统配置构建默认 NSS 90 天提醒规则。"""
    s_names = [normalize_text(x) for x in (series_names if series_names is not None else ["全新M817"]) if normalize_text(x)]
    e_types = [normalize_text(x) for x in (excluded_data_types if excluded_data_types is not None else ["试驾车"]) if normalize_text(x)]
    conditions: list[dict[str, Any]] = []
    if s_names:
        conditions.append({"field": "series_name", "op": "in", "value": s_names})
    if e_types:
        conditions.append({"field": "data_type", "op": "not_in", "value": e_types})
    hour = min(23, max(0, int(remind_hour)))
    minute = min(59, max(0, int(remind_minute)))
    hhmm = f"{hour:02d}:{minute:02d}"
    if hhmm == "00:00":
        hhmm = "09:00"
    return {
        "id": DEFAULT_RULE_ID,
        "dataset_id": DEFAULT_DATASET_ID,
        "cohort_id": DEFAULT_DATASET_ID,
        "trigger_type": "delivery_offset_due",
        "name": DEFAULT_RULE_NAME,
        "description": DEFAULT_RULE_DESC,
        "enabled": True,
        "priority": 100,
        "is_legacy_default": True,
        "is_builtin": True,
        "exclude_participated": False,
        "trigger": {
            "date_field": "delivery_date",
            "offset_days": max(0, int(offset_days)),
            "time": hhmm,
        },
        "match_mode": "all",
        "conditions": conditions,
        "condition_groups": [],
        "delivery_mode": "both",
        "msg_format": "text",
        "recipients": {
            "roles": ["manager", "supervisor"],
            "require_matched_store": True,
        },
        "recipient_roles": ["store", "supervisor"],
        "custom_recipients": [],
        "title_template": DEFAULT_TITLE_TEMPLATE,
        "message_template": DEFAULT_MESSAGE_TEMPLATE,
        "body_template": DEFAULT_MESSAGE_TEMPLATE,
        "todo_summary_template": DEFAULT_TODO_SUMMARY_TEMPLATE,
        "todo_due_time": "18:00",
        "updated_at": "",
        "updated_by": "系统默认",
    }


def _normalize_condition_value(field_def: dict[str, Any], op: str, raw_value: Any) -> Any:
    op_def = OPERATORS_BY_KEY[op]
    kind = op_def["value_kind"]
    ftype = field_def["type"]
    label = field_def["label"]

    if kind == "none":
        return None

    if kind == "list":
        if isinstance(raw_value, str):
            items = [x.strip() for x in re.split(r"[,，\n]+", raw_value) if x.strip()]
        elif isinstance(raw_value, (list, tuple)):
            items = [normalize_text(x) for x in raw_value if normalize_text(x)]
        else:
            items = []
        # 去重保序
        deduped: list[str] = []
        seen: set[str] = set()
        for item in items:
            key = item.upper() if field_def["key"] in CASE_INSENSITIVE_FIELDS else item
            if key not in seen:
                seen.add(key)
                deduped.append(item)
        if not deduped:
            raise ValueError(f"条件「{label} {op_def['label']}」至少需要填写 1 个目标值")
        return deduped

    if kind == "range":
        if not isinstance(raw_value, (list, tuple)) or len(raw_value) != 2:
            raise ValueError(f"条件「{label} 介于区间」需要提供 [最小值, 最大值]")
        lo_raw, hi_raw = raw_value[0], raw_value[1]
        if ftype == "number":
            lo = _parse_number(lo_raw)
            hi = _parse_number(hi_raw)
            if lo is None or hi is None:
                raise ValueError(f"条件「{label} 介于区间」起止值必须是有效数字")
            if lo > hi:
                raise ValueError(f"条件「{label} 介于区间」最小值不能大于最大值")
            return [int(lo) if lo.is_integer() else lo, int(hi) if hi.is_integer() else hi]
        if ftype == "date":
            lo_d = _parse_iso_date(lo_raw)
            hi_d = _parse_iso_date(hi_raw)
            if lo_d is None or hi_d is None:
                raise ValueError(f"条件「{label} 介于区间」起止日期格式应为 YYYY-MM-DD")
            if lo_d > hi_d:
                raise ValueError(f"条件「{label} 介于区间」开始日期不能晚于结束日期")
            return [lo_d.isoformat(), hi_d.isoformat()]
        raise ValueError(f"字段「{label}」不支持区间操作符")

    # scalar
    if ftype == "number":
        num = _parse_number(raw_value)
        if num is None:
            raise ValueError(f"条件「{label} {op_def['label']}」的值必须是数字")
        return int(num) if num.is_integer() else num
    if ftype == "date":
        parsed = _parse_iso_date(raw_value)
        if parsed is None:
            raise ValueError(f"条件「{label} {op_def['label']}」的日期格式应为 YYYY-MM-DD")
        return parsed.isoformat()
    text = normalize_text(raw_value)
    if not text:
        raise ValueError(f"条件「{label} {op_def['label']}」的值不能为空")
    return text


def _normalize_dynamic_delivery_value(label: str, op: str, raw_value: Any) -> Any:
    op_def = OPERATORS_BY_KEY[op]
    kind = op_def["value_kind"]
    if kind == "none":
        return None
    if kind == "list":
        if isinstance(raw_value, str):
            items = [x.strip() for x in re.split(r"[,，\n]+", raw_value) if x.strip()]
        elif isinstance(raw_value, (list, tuple)):
            items = [normalize_text(x) for x in raw_value if normalize_text(x)]
        else:
            items = []
        deduped: list[str] = []
        seen: set[str] = set()
        for item in items:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        if not deduped:
            raise ValueError(f"条件「{label} {op_def['label']}」至少需要填写 1 个目标值")
        return deduped
    if kind == "range":
        if not isinstance(raw_value, (list, tuple)) or len(raw_value) != 2:
            raise ValueError(f"条件「{label} 介于区间」需要提供 [最小值, 最大值]")
        lo_raw, hi_raw = raw_value[0], raw_value[1]
        lo_d, hi_d = _parse_iso_date(lo_raw), _parse_iso_date(hi_raw)
        if lo_d is not None and hi_d is not None:
            if lo_d > hi_d:
                raise ValueError(f"条件「{label} 介于区间」开始日期不能晚于结束日期")
            return [lo_d.isoformat(), hi_d.isoformat()]
        lo_n, hi_n = _parse_number(lo_raw), _parse_number(hi_raw)
        if lo_n is not None and hi_n is not None:
            if lo_n > hi_n:
                raise ValueError(f"条件「{label} 介于区间」最小值不能大于最大值")
            return [int(lo_n) if lo_n.is_integer() else lo_n, int(hi_n) if hi_n.is_integer() else hi_n]
        raise ValueError(f"条件「{label} 介于区间」起止值必须同为有效数字或 YYYY-MM-DD 日期")
    if op in ("gt", "gte", "lt", "lte"):
        parsed_d = _parse_iso_date(raw_value)
        if parsed_d is not None:
            return parsed_d.isoformat()
        parsed_n = _parse_number(raw_value)
        if parsed_n is not None:
            return int(parsed_n) if parsed_n.is_integer() else parsed_n
        raise ValueError(f"条件「{label} {op_def['label']}」的值必须是有效数字或 YYYY-MM-DD 日期")
    text = normalize_text(raw_value)
    if not text:
        raise ValueError(f"条件「{label} {op_def['label']}」的值不能为空")
    return text


def normalize_condition(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("条件项必须是对象")
    field = str(raw.get("field") or "").strip()
    op = str(raw.get("op") or "").strip()
    if op not in OPERATORS_BY_KEY:
        raise ValueError(f"不支持的操作符: {op or '(空)'}")
    if is_dynamic_field(field):
        col = delivery_field_name(field)
        if not col or len(col) > 100:
            raise ValueError("自定义数据表字段名无效（需 1~100 字符）")
        canonical = f"{dynamic_field_prefix(field)}{col}"
        if op not in DELIVERY_ALL_OPS:
            raise ValueError(f"字段「{col}」不支持操作符「{OPERATORS_BY_KEY[op]['label']}」")
        value = _normalize_dynamic_delivery_value(col, op, raw.get("value"))
        return {"field": canonical, "op": op, "value": value}
    if field not in FIELDS_BY_KEY:
        raise ValueError(f"不支持的规则字段: {field or '(空)'}")
    field_def = FIELDS_BY_KEY[field]
    if op not in field_def["operators"]:
        raise ValueError(f"字段「{field_def['label']}」不支持操作符「{OPERATORS_BY_KEY[op]['label']}」")
    value = _normalize_condition_value(field_def, op, raw.get("value"))
    return {"field": field, "op": op, "value": value}


def generate_rule_id(name: str = "") -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", normalize_text(name).lower()).strip("-")[:24]
    suffix = uuid.uuid4().hex[:6]
    return f"{slug}-{suffix}" if slug else f"rule-{suffix}"


def _is_valid_template_var(var_name: str, *, allow_weekly: bool = False) -> bool:
    clean = str(var_name or "").strip()
    if not clean:
        return False
    if allow_weekly and clean in VALID_WEEKLY_TEMPLATE_VARS:
        return True
    if clean in VALID_TEMPLATE_VARS:
        return True
    if is_dynamic_field(clean):
        col = delivery_field_name(clean)
        return bool(col) and len(col) <= 100
    return False


def validate_template(template: str, *, label: str = "消息模板", allow_weekly: bool = False) -> None:
    if not template or not template.strip():
        raise ValueError(f"{label}不能为空")
    if "{}" in template:
        raise ValueError(f"{label}包含空变量占位符 {{}}")
    stripped = PLACEHOLDER_RE.sub("", template)
    if "{" in stripped or "}" in stripped:
        raise ValueError(f"{label}存在未闭合的花括号，请检查 {{变量}} 格式")
    unknown = sorted(
        {
            m.group(1).strip()
            for m in PLACEHOLDER_RE.finditer(template)
            if not _is_valid_template_var(m.group(1), allow_weekly=allow_weekly)
        }
    )
    if unknown:
        raise ValueError(f"{label}包含不支持的变量: " + "、".join("{" + k + "}" for k in unknown))


def normalize_mobile_phone(raw_phone: Any) -> str:
    digits = "".join(ch for ch in str(raw_phone or "") if ch.isdigit())
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits


def normalize_custom_recipients(raw: Any) -> list[dict[str, str]]:
    """归一化额外指定接收人：支持目录姓名+open_id 直选，或外部人员姓名+11位手机号。"""
    if raw is None or raw == "" or raw == []:
        return []
    entries: list[tuple[str, str, str]] = []
    if isinstance(raw, str):
        for token in re.split(r"[,，;\n]+", raw):
            part = token.strip()
            if not part:
                continue
            if ":" in part or "：" in part:
                nm, ph = re.split(r"[:：]", part, maxsplit=1)
                entries.append((nm.strip(), "", ph.strip()))
            else:
                entries.append(("", "", part))
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                nm = str(item.get("name") or "").strip()
                oid = str(item.get("open_id") or "").strip()
                ph = str(item.get("phone") or "").strip()
                if nm or oid or ph:
                    entries.append((nm, oid, ph))
            elif isinstance(item, str) and item.strip():
                part = item.strip()
                if ":" in part or "：" in part:
                    nm, ph = re.split(r"[:：]", part, maxsplit=1)
                    entries.append((nm.strip(), "", ph.strip()))
                else:
                    entries.append(("", "", part))
    else:
        raise ValueError("额外指定接收人格式不正确")

    out: list[dict[str, str]] = []
    seen_keys: set[str] = set()
    for nm, raw_oid, raw_ph in entries:
        oid = raw_oid.strip()
        if oid.startswith("oc_"):
            raise ValueError("额外指定接收人仅支持个人账号，不能填写群聊标识")
        phone = normalize_mobile_phone(raw_ph) if raw_ph else ""
        if raw_ph and (len(phone) != 11 or not phone.startswith("1")):
            raise ValueError(f"额外指定接收人手机号格式不正确（需 11 位手机号）：{raw_ph or nm}")
        if not oid and not phone:
            raise ValueError(f"额外指定接收人缺少飞书账号或有效 11 位手机号：{nm or '(空)'}")
        dedup_k = oid or phone
        if dedup_k in seen_keys:
            continue
        seen_keys.add(dedup_k)
        clean_nm = nm
        if not clean_nm or clean_nm.startswith("尾号") or re.fullmatch(r"1\d{10}", clean_nm):
            try:
                from nss.national_recipients import resolve_display_name

                clean_nm = resolve_display_name(clean_nm, open_id=oid, phone=phone, fallback="指定联系人")
            except Exception:  # noqa: BLE001
                clean_nm = "指定联系人"
        entry_out: dict[str, str] = {"name": clean_nm}
        if oid:
            entry_out["open_id"] = oid
        if phone:
            entry_out["phone"] = phone
        out.append(entry_out)
    return out


def normalize_rule(raw: Any, *, allow_generate_id: bool = False) -> dict[str, Any]:
    """校验并归一化单条规则对象，非法配置直接抛出 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("规则必须是配置对象")

    name = normalize_text(raw.get("name"))
    if not name:
        raise ValueError("规则名称不能为空")
    if len(name) > 80:
        raise ValueError("规则名称不能超过 80 个字符")

    rule_id = str(raw.get("id") or "").strip()
    if not rule_id:
        if allow_generate_id:
            rule_id = generate_rule_id(name)
        else:
            raise ValueError("规则编号不能为空")
    if not RULE_ID_RE.fullmatch(rule_id):
        raise ValueError("规则编号仅支持字母、数字、短横线和下划线（最多 64 位）")

    raw_cohort = raw.get("cohort_id") if raw.get("cohort_id") is not None else raw.get("dataset_id")
    dataset_id = str(raw_cohort or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if not DATASET_ID_RE.fullmatch(dataset_id):
        raise ValueError("目标用户分群编号仅支持字母、数字、短横线和下划线（最多 64 位）")

    raw_entity = raw.get("entity_type")
    if raw_entity is not None and str(raw_entity).strip() != "":
        ent_clean = str(raw_entity).strip().lower()
        if ent_clean in ("store", "shop", "dealer", "门店", "店"):
            entity_type = "store"
        elif ent_clean in ("person", "人"):
            entity_type = "person"
        elif ent_clean in ("vehicle", "车"):
            entity_type = "vehicle"
        else:
            raise ValueError(f"不支持的目标实体类型: {raw_entity}")
    else:
        cid_low = dataset_id.lower()
        if cid_low in ("base-store-directory", "all-active", "direct-stores", "agency-stores") or cid_low.startswith(
            ("base-store", "builtin-store", "store-", "store_", "region-", "func-")
        ):
            entity_type = "store"
        elif cid_low.startswith(("base-person", "builtin-person", "person-", "person_")):
            entity_type = "person"
        else:
            entity_type = "vehicle"

    description = normalize_text(raw.get("description"))[:240]
    enabled = bool(raw.get("enabled", True))
    exclude_participated = bool(raw.get("exclude_participated", False))
    raw_priority = raw.get("priority", 100)
    if isinstance(raw_priority, bool) or not isinstance(raw_priority, (int, str)) or not re.fullmatch(r"-?\d+", str(raw_priority).strip()):
        raise ValueError("优先级必须是整数")
    priority = max(0, min(9999, int(str(raw_priority).strip())))

    raw_trigger = raw.get("trigger")
    trigger_params = raw.get("trigger_params") if isinstance(raw.get("trigger_params"), dict) else {}
    if raw_trigger is None and trigger_params:
        raw_trigger = {
            "date_field": trigger_params.get("date_field") or "delivery_date",
            "offset_days": trigger_params.get("offset_days", 89),
            "time": trigger_params.get("time") or "09:00",
        }
    if not isinstance(raw_trigger, dict):
        raise ValueError("触发配置格式不正确")
    date_field = str(raw_trigger.get("date_field") or "delivery_date").strip()
    if date_field not in VALID_DATE_FIELDS and not (is_dynamic_field(date_field) and delivery_field_name(date_field)):
        raise ValueError(f"不支持的触发基准日期字段: {date_field}")
    raw_offset = raw_trigger.get("offset_days", 89)
    if isinstance(raw_offset, bool) or not isinstance(raw_offset, (int, str)) or not re.fullmatch(r"\d+", str(raw_offset).strip()):
        raise ValueError("偏移天数必须是 0~3650 的整数")
    offset_days = int(str(raw_offset).strip())
    if not 0 <= offset_days <= 3650:
        raise ValueError("偏移天数必须是 0~3650 的整数")
    trigger_time = str(raw_trigger.get("time") or "09:00").strip()
    if not TIME_RE.fullmatch(trigger_time):
        raise ValueError("触发时间格式应为 HH:MM（如 09:00）")
    if trigger_time == "00:00":
        raise ValueError("触发时间不能设为 00:00（该时段预留给每日数据同步）")

    match_mode = str(raw.get("match_mode") or "all").strip().lower()
    if match_mode not in ("all", "any"):
        raise ValueError("条件组合方式无效")

    raw_groups = raw.get("condition_groups")
    condition_groups: list[dict[str, Any]] = []
    conditions: list[dict[str, Any]] = []
    if isinstance(raw_groups, list) and raw_groups:
        for group in raw_groups:
            if not isinstance(group, dict):
                raise ValueError("条件组配置格式不正确")
            g_mode = str(group.get("match_mode") or "all").strip().lower()
            if g_mode not in ("all", "any"):
                raise ValueError("条件组组合方式无效")
            g_conds = group.get("conditions")
            if not isinstance(g_conds, list) or not g_conds:
                raise ValueError("每个条件组至少需要 1 条条件")
            condition_groups.append({
                "match_mode": g_mode,
                "conditions": [normalize_condition(c) for c in g_conds],
            })
    else:
        raw_conditions = raw.get("conditions")
        if raw_conditions is None:
            raw_conditions = []
        if not isinstance(raw_conditions, list):
            raise ValueError("字段条件格式不正确")
        conditions = [normalize_condition(c) for c in raw_conditions]

    delivery_mode = str(raw.get("delivery_mode") or "both").strip().lower()
    if delivery_mode not in DELIVERY_MODES:
        raise ValueError(f"不支持的发送方式: {delivery_mode}")
    msg_format = str(raw.get("msg_format") or "text").strip().lower()
    if msg_format not in MSG_FORMATS:
        raise ValueError(f"不支持的消息样式: {msg_format}")

    custom_recipients = normalize_custom_recipients(raw.get("custom_recipients"))

    raw_recipients = raw.get("recipients")
    raw_hc_roles = raw.get("recipient_roles")
    if raw_recipients is None and raw_hc_roles is not None:
        if not isinstance(raw_hc_roles, list):
            raise ValueError("收件人角色格式不正确")
        mapped_roles = []
        for r in raw_hc_roles:
            rk = str(r or "").strip()
            if rk == "store":
                rk = "manager"
            if rk in VALID_RECIPIENT_ROLES and rk not in mapped_roles:
                mapped_roles.append(rk)
        raw_recipients = {
            "roles": mapped_roles,
            "require_matched_store": bool(raw.get("require_matched_store", True)),
        }
    elif raw_recipients is None:
        raw_recipients = {"roles": ["manager", "supervisor"], "require_matched_store": True}

    if not isinstance(raw_recipients, dict):
        raise ValueError("收件人配置格式不正确")
    raw_roles = raw_recipients.get("roles")
    if not isinstance(raw_roles, list):
        raise ValueError("请至少选择 1 个收件人角色")
    roles: list[str] = []
    for role in raw_roles:
        r = str(role or "").strip()
        if r == "store":
            r = "manager"
        if r not in VALID_RECIPIENT_ROLES:
            raise ValueError(f"不支持的收件人角色: {r}")
        if r not in roles:
            roles.append(r)
    if not roles and not custom_recipients:
        raise ValueError("请至少选择 1 个收件人角色")
    require_matched_store = bool(raw_recipients.get("require_matched_store", True))
    hc_roles = [("store" if r == "manager" else r) for r in roles]

    if "message_template" in raw and raw.get("message_template") is not None:
        template = raw.get("message_template")
    elif "body_template" in raw and raw.get("body_template") is not None:
        template = raw.get("body_template")
    else:
        template = DEFAULT_MESSAGE_TEMPLATE
    if not isinstance(template, str):
        raise ValueError("消息模板必须为文本")
    if is_legacy_default_message_template(template):
        template = DEFAULT_MESSAGE_TEMPLATE
    if delivery_mode in ("notify", "both") or template.strip():
        validate_template(template, label="消息模板")
    else:
        template = DEFAULT_MESSAGE_TEMPLATE

    raw_title = raw.get("title_template")
    if raw_title is None:
        title_template = DEFAULT_TITLE_TEMPLATE
    else:
        if not isinstance(raw_title, str):
            raise ValueError("通知标题模板必须为文本")
        title_template = raw_title.strip()
        if title_template in LEGACY_DEFAULT_TITLE_TEMPLATES:
            title_template = DEFAULT_TITLE_TEMPLATE
        if delivery_mode in ("notify", "both") and msg_format == "card":
            validate_template(title_template, label="通知标题模板")
        elif title_template:
            validate_template(title_template, label="通知标题模板")
        else:
            title_template = DEFAULT_TITLE_TEMPLATE

    raw_todo_tpl = raw.get("todo_summary_template")
    if raw_todo_tpl is None:
        todo_summary_template = DEFAULT_TODO_SUMMARY_TEMPLATE
    else:
        if not isinstance(raw_todo_tpl, str):
            raise ValueError("飞书待办模板必须为文本")
        todo_summary_template = raw_todo_tpl.strip()
        if todo_summary_template in LEGACY_DEFAULT_TODO_TEMPLATES:
            todo_summary_template = DEFAULT_TODO_SUMMARY_TEMPLATE
        if delivery_mode in ("todo", "both"):
            validate_template(todo_summary_template, label="飞书待办模板")
        elif todo_summary_template:
            validate_template(todo_summary_template, label="飞书待办模板")
        else:
            todo_summary_template = DEFAULT_TODO_SUMMARY_TEMPLATE

    todo_due_time = str(raw.get("todo_due_time") or "18:00").strip()
    if not TIME_RE.fullmatch(todo_due_time):
        raise ValueError("待办截止时刻格式应为 HH:MM（如 18:00）")

    is_legacy = bool(raw.get("is_legacy_default", rule_id in (DEFAULT_RULE_ID, HERO_DEFAULT_REMINDER_ID)))
    is_builtin = bool(raw.get("is_builtin", is_legacy))

    return {
        "id": rule_id,
        "entity_type": entity_type,
        "dataset_id": dataset_id,
        "cohort_id": dataset_id,
        "trigger_type": "delivery_offset_due",
        "name": name,
        "description": description,
        "enabled": enabled,
        "priority": priority,
        "is_legacy_default": is_legacy,
        "is_builtin": is_builtin,
        "exclude_participated": exclude_participated,
        "trigger": {
            "date_field": date_field,
            "offset_days": offset_days,
            "time": trigger_time,
        },
        "trigger_params": {
            "date_field": date_field,
            "offset_days": offset_days,
            "time": trigger_time,
        },
        "match_mode": match_mode,
        "conditions": conditions,
        "condition_groups": condition_groups,
        "delivery_mode": delivery_mode,
        "msg_format": msg_format,
        "recipients": {
            "roles": roles,
            "require_matched_store": require_matched_store,
        },
        "recipient_roles": hc_roles,
        "custom_recipients": custom_recipients,
        "title_template": title_template,
        "message_template": template,
        "body_template": template,
        "todo_summary_template": todo_summary_template,
        "todo_due_time": todo_due_time,
        "updated_at": str(raw.get("updated_at") or ""),
        "updated_by": str(raw.get("updated_by") or ""),
    }


def normalize_rules_list(raw_rules: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_rules, list):
        raise ValueError("规则列表格式不正确")
    rules: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_rules:
        rule = normalize_rule(item, allow_generate_id=False)
        if rule["id"] in seen_ids:
            raise ValueError(f"存在重复的规则编号: {rule['id']}")
        seen_ids.add(rule["id"])
        rules.append(rule)
    rules.sort(key=lambda r: (-int(r.get("priority") or 0), str(r.get("id") or "")))
    return rules


def effective_rules(settings: dict[str, Any] | None) -> list[dict[str, Any]]:
    """获取当前有效规则列表；若配置未含 rules，自动按旧字段合成默认规则。"""
    cfg = settings if isinstance(settings, dict) else {}
    if isinstance(cfg.get("rules"), list):
        try:
            return normalize_rules_list(cfg["rules"])
        except ValueError:
            pass
    elig = cfg.get("eligibility") if isinstance(cfg.get("eligibility"), dict) else {}
    return [
        build_default_rule(
            offset_days=int(cfg.get("offset_days") or 89),
            remind_hour=int(cfg.get("remind_hour") if cfg.get("remind_hour") is not None else 9),
            remind_minute=int(cfg.get("remind_minute") if cfg.get("remind_minute") is not None else 0),
            series_names=elig.get("series_names"),
            excluded_data_types=elig.get("excluded_data_types"),
        )
    ]


def rule_due_date(vehicle: dict[str, Any], rule: dict[str, Any]) -> str:
    """动态计算单台车在指定规则下的提醒到期日（YYYY-MM-DD）。"""
    trigger = rule.get("trigger") or {}
    date_field = str(trigger.get("date_field") or "delivery_date")
    offset_days = int(trigger.get("offset_days", 89))
    raw_date = _vehicle_field_value(vehicle, date_field)
    parsed = _parse_iso_date(raw_date)
    if parsed is not None:
        return (parsed + timedelta(days=offset_days)).isoformat()
    # 兼容极少数仅有 due_date 无 delivery_date 的历史/测试记录
    if date_field == "delivery_date":
        fallback = _parse_iso_date(vehicle.get("due_date"))
        if fallback is not None:
            return fallback.isoformat()
    return ""


def _vehicle_field_value(vehicle: dict[str, Any], field: str) -> Any:
    if is_dynamic_field(field):
        col = delivery_field_name(field)
        cf = vehicle.get("custom_fields")
        if isinstance(cf, dict) and col in cf:
            return cf.get(col, "")
        df = vehicle.get("delivery_fields")
        return df.get(col, "") if isinstance(df, dict) else ""
    if field == "series_name":
        val = vehicle.get("series_name")
        if val is None or normalize_text(val) == "":
            val = vehicle.get("series")
        return val
    if field == "survey_participation_label":
        return vehicle.get("survey_participation_label") or vehicle.get("用户是否参与调研") or "未同步"
    if field == "aftersales_nps_score":
        val = vehicle.get("aftersales_nps_score")
        if val is None or val == "":
            alt = vehicle.get("用户打分（售后 NPS）")
            return None if (alt is None or alt == "") else alt
        return val
    return vehicle.get(field)


def describe_condition(cond: dict[str, Any]) -> str:
    field = cond["field"]
    op = cond["op"]
    val = cond.get("value")
    f_label = _field_label(field)
    op_label = OPERATORS_BY_KEY.get(op, {}).get("label", op)
    kind = OPERATORS_BY_KEY.get(op, {}).get("value_kind", "scalar")
    if kind == "none":
        return f"{f_label} {op_label}"
    if kind == "list":
        vals = "、".join(str(v) for v in (val or []))
        return f"{f_label} {op_label} [{vals}]"
    if kind == "range":
        pair = val if isinstance(val, (list, tuple)) and len(val) == 2 else ["", ""]
        return f"{f_label} {op_label} {pair[0]} ~ {pair[1]}"
    return f"{f_label} {op_label} {val}"


def describe_rule_conditions(rule: dict[str, Any]) -> str:
    groups = rule.get("condition_groups") or []
    top_joiner = " 且 " if (rule.get("match_mode") or "all") == "all" else " 或 "
    if groups:
        parts = []
        for g in groups:
            g_joiner = " 且 " if (g.get("match_mode") or "all") == "all" else " 或 "
            inner = g_joiner.join(describe_condition(c) for c in g.get("conditions") or [])
            parts.append(f"({inner})" if len(groups) > 1 else inner)
        return top_joiner.join(parts)
    conds = rule.get("conditions") or []
    if not conds:
        return "无附加字段限制（到期即提醒）"
    return top_joiner.join(describe_condition(c) for c in conds)


def _format_failure_reason(cond: dict[str, Any], actual: Any) -> str:
    field = cond["field"]
    op = cond["op"]
    val = cond.get("value")
    # 保持传统车系/数据类型提示简洁易懂，兼容既有统计口径
    if field == "series_name" and op in ("in", "eq"):
        targets = val if isinstance(val, list) else [val]
        if len(targets) == 1:
            return f"车系非{targets[0]}"
        return f"车系非{'/'.join(str(x) for x in targets)}"
    if field == "data_type" and op in ("not_in", "neq"):
        actual_text = normalize_text(actual)
        if actual_text:
            return actual_text
    f_label = _field_label(field)
    op_label = OPERATORS_BY_KEY.get(op, {}).get("label", op)
    kind = OPERATORS_BY_KEY.get(op, {}).get("value_kind", "scalar")
    if kind == "none":
        return f"{f_label}不满足「{op_label}」"
    if kind == "list":
        vals = "、".join(str(v) for v in (val or []))
        return f"{f_label}不满足「{op_label} {vals}」"
    if kind == "range":
        pair = val if isinstance(val, (list, tuple)) and len(val) == 2 else ["", ""]
        return f"{f_label}不满足「{pair[0]}~{pair[1]}」"
    return f"{f_label}不满足「{op_label} {val}」"


def _evaluate_dynamic_delivery_condition(
    field: str,
    op: str,
    expected: Any,
    raw_actual: Any,
) -> tuple[bool, Any]:
    col = delivery_field_name(field)
    text = normalize_text(raw_actual)
    ci = bool(_CODE_HEADER_HINT_RE.search(col))
    if op == "is_empty":
        return text == "", text
    if op == "is_not_empty":
        return text != "", text
    if op == "between":
        lo_d, hi_d = _parse_iso_date(expected[0]), _parse_iso_date(expected[1])
        if lo_d is not None and hi_d is not None:
            dt = _parse_iso_date(raw_actual)
            return (dt is not None and lo_d <= dt <= hi_d), (dt.isoformat() if dt else text)
        lo_n, hi_n = _parse_number(expected[0]), _parse_number(expected[1])
        if lo_n is not None and hi_n is not None:
            num = _parse_number(raw_actual)
            return (num is not None and lo_n <= num <= hi_n), ("" if num is None else _format_num(num))
        return False, text
    if op in ("gt", "gte", "lt", "lte"):
        target_d = _parse_iso_date(expected)
        if target_d is not None:
            dt = _parse_iso_date(raw_actual)
            if dt is None:
                return False, text
            passed = (
                (dt > target_d) if op == "gt" else
                (dt >= target_d) if op == "gte" else
                (dt < target_d) if op == "lt" else
                (dt <= target_d)
            )
            return passed, dt.isoformat()
        target_n = _parse_number(expected)
        if target_n is not None:
            num = _parse_number(raw_actual)
            if num is None:
                return False, text
            passed = (
                (num > target_n) if op == "gt" else
                (num >= target_n) if op == "gte" else
                (num < target_n) if op == "lt" else
                (num <= target_n)
            )
            return passed, _format_num(num)
        return False, text
    if op == "in":
        targets = [(normalize_text(v).upper() if ci else normalize_text(v)) for v in (expected or [])]
        cmp_actual = text.upper() if ci else text
        return (cmp_actual in targets), text
    if op == "not_in":
        targets = [(normalize_text(v).upper() if ci else normalize_text(v)) for v in (expected or [])]
        cmp_actual = text.upper() if ci else text
        return (cmp_actual == "" or cmp_actual not in targets), text
    target = normalize_text(expected)
    if op in ("eq", "neq") and DATE_RE.fullmatch(target):
        dt = _parse_iso_date(raw_actual)
        if dt is not None:
            same = dt.isoformat() == target
            return (same if op == "eq" else not same), dt.isoformat()
    cmp_actual = text.upper() if ci else text
    cmp_target = target.upper() if ci else target
    if op == "eq":
        return cmp_actual == cmp_target, text
    if op == "neq":
        return cmp_actual != cmp_target, text
    if op == "contains":
        return cmp_target in cmp_actual, text
    if op == "not_contains":
        return cmp_target not in cmp_actual, text
    if op == "starts_with":
        return cmp_actual.startswith(cmp_target), text
    return False, text


def evaluate_condition(vehicle: dict[str, Any], cond: dict[str, Any]) -> dict[str, Any]:
    field = cond["field"]
    op = cond["op"]
    expected = cond.get("value")
    raw_actual = _vehicle_field_value(vehicle, field)

    if is_dynamic_field(field):
        passed, actual_display = _evaluate_dynamic_delivery_condition(field, op, expected, raw_actual)
        reason = "" if passed else _format_failure_reason(cond, raw_actual)
        return {
            "field": field,
            "label": _field_label(field),
            "op": op,
            "op_label": OPERATORS_BY_KEY[op]["label"],
            "expected": expected,
            "actual": actual_display,
            "passed": passed,
            "reason": reason,
        }

    field_def = FIELDS_BY_KEY[field]
    ftype = field_def["type"]
    ci = field in CASE_INSENSITIVE_FIELDS

    passed = False
    actual_display: Any = raw_actual

    if ftype == "boolean":
        flag = bool(raw_actual)
        actual_display = "是" if flag else "否"
        passed = flag if op == "is_true" else (not flag)
    elif ftype == "number":
        num = _parse_number(raw_actual)
        actual_display = "" if num is None else _format_num(num)
        if op == "is_empty":
            passed = num is None
        elif op == "is_not_empty":
            passed = num is not None
        elif num is None:
            passed = False
        elif op == "between":
            lo = _parse_number(expected[0])
            hi = _parse_number(expected[1])
            passed = lo is not None and hi is not None and lo <= num <= hi
        else:
            target = _parse_number(expected)
            if target is None:
                passed = False
            elif op == "eq":
                passed = num == target
            elif op == "neq":
                passed = num != target
            elif op == "gt":
                passed = num > target
            elif op == "gte":
                passed = num >= target
            elif op == "lt":
                passed = num < target
            elif op == "lte":
                passed = num <= target
    elif ftype == "date":
        dt = _parse_iso_date(raw_actual)
        actual_display = dt.isoformat() if dt is not None else ""
        if op == "is_empty":
            passed = dt is None
        elif op == "is_not_empty":
            passed = dt is not None
        elif dt is None:
            passed = False
        elif op == "between":
            lo_d = _parse_iso_date(expected[0])
            hi_d = _parse_iso_date(expected[1])
            passed = lo_d is not None and hi_d is not None and lo_d <= dt <= hi_d
        else:
            target_d = _parse_iso_date(expected)
            if target_d is None:
                passed = False
            elif op == "eq":
                passed = dt == target_d
            elif op == "neq":
                passed = dt != target_d
            elif op == "gt":
                passed = dt > target_d
            elif op == "gte":
                passed = dt >= target_d
            elif op == "lt":
                passed = dt < target_d
            elif op == "lte":
                passed = dt <= target_d
    else:
        # text / enum
        text = normalize_text(raw_actual)
        actual_display = text
        cmp_actual = text.upper() if ci else text
        if op == "is_empty":
            passed = text == ""
        elif op == "is_not_empty":
            passed = text != ""
        elif op == "in":
            targets = [(normalize_text(v).upper() if ci else normalize_text(v)) for v in (expected or [])]
            passed = cmp_actual in targets
        elif op == "not_in":
            targets = [(normalize_text(v).upper() if ci else normalize_text(v)) for v in (expected or [])]
            passed = (cmp_actual == "") or (cmp_actual not in targets)
        else:
            target = normalize_text(expected)
            cmp_target = target.upper() if ci else target
            if op == "eq":
                passed = cmp_actual == cmp_target
            elif op == "neq":
                passed = cmp_actual != cmp_target
            elif op == "contains":
                passed = cmp_target in cmp_actual
            elif op == "not_contains":
                passed = cmp_target not in cmp_actual
            elif op == "starts_with":
                passed = cmp_actual.startswith(cmp_target)

    reason = "" if passed else _format_failure_reason(cond, raw_actual)
    return {
        "field": field,
        "label": field_def["label"],
        "op": op,
        "op_label": OPERATORS_BY_KEY[op]["label"],
        "expected": expected,
        "actual": actual_display,
        "passed": passed,
        "reason": reason,
    }


def evaluate_rule_conditions(vehicle: dict[str, Any], rule: dict[str, Any]) -> dict[str, Any]:
    """评估单台车是否满足规则的字段条件（不含日期判定）。"""
    if rule.get("exclude_participated"):
        p_lbl = str(_vehicle_field_value(vehicle, "survey_participation_label") or "")
        if p_lbl == "参加" or vehicle.get("survey_participated") is True:
            fail_item = {
                "field": "survey_participation_label",
                "label": "用户是否参与调研",
                "op": "neq",
                "op_label": "不等于",
                "expected": "参加",
                "actual": "参加",
                "passed": False,
                "reason": "已参与NSS问卷",
            }
            return {
                "matched": False,
                "reason": "已参与NSS问卷",
                "failed_conditions": [fail_item],
                "condition_results": [fail_item],
            }

    groups = rule.get("condition_groups") or []
    top_mode = str(rule.get("match_mode") or "all").lower()

    if groups:
        all_details: list[dict[str, Any]] = []
        group_results: list[tuple[bool, list[dict[str, Any]]]] = []
        for group in groups:
            g_mode = str(group.get("match_mode") or "all").lower()
            details = [evaluate_condition(vehicle, c) for c in group.get("conditions") or []]
            all_details.extend(details)
            g_ok = all(d["passed"] for d in details) if g_mode == "all" else any(d["passed"] for d in details)
            group_results.append((g_ok, details))
        matched = all(ok for ok, _ in group_results) if top_mode == "all" else any(ok for ok, _ in group_results)
        failed = [d for ok, details in group_results if not ok for d in details if not d["passed"]]
    else:
        conds = rule.get("conditions") or []
        if not conds:
            return {"matched": True, "reason": None, "failed_conditions": [], "condition_results": []}
        all_details = [evaluate_condition(vehicle, c) for c in conds]
        matched = all(d["passed"] for d in all_details) if top_mode == "all" else any(d["passed"] for d in all_details)
        failed = [] if matched else [d for d in all_details if not d["passed"]]

    if matched:
        return {"matched": True, "reason": None, "failed_conditions": [], "condition_results": all_details}

    if top_mode == "any" and not groups and len(failed) > 1:
        primary_reason = "未满足任一条件：" + " / ".join(d["reason"] for d in failed[:2])
    else:
        primary_reason = failed[0]["reason"] if failed else "未满足规则条件"
    return {
        "matched": False,
        "reason": primary_reason,
        "failed_conditions": failed,
        "condition_results": all_details,
    }


def build_rule_template_context(rule: dict[str, Any], vehicle: dict[str, Any], *, due_date: str = "") -> dict[str, str]:
    resolved_due = due_date or rule_due_date(vehicle, rule) or str(vehicle.get("due_date") or "")
    nps_raw = _vehicle_field_value(vehicle, "aftersales_nps_score")
    nps_str = "" if (nps_raw is None or nps_raw == "") else str(nps_raw)
    vin_str = str(vehicle.get("vin") or "")
    owner_id_str = str(vehicle.get("owner_id") or "")
    customer_name_str = str(vehicle.get("customer_name") or "")
    fallback_id = vin_str or owner_id_str or str(vehicle.get("record_key") or "")
    vin_tail = vin_str[-6:] if len(vin_str) >= 6 else (fallback_id[-6:] if len(fallback_id) >= 6 else fallback_id)
    base: dict[str, str] = {
        "vin": vin_str or owner_id_str,
        "vin_tail": vin_tail,
        "owner_id": owner_id_str,
        "customer_name": customer_name_str,
        "delivery_date": str(vehicle.get("delivery_date") or ""),
        "due_date": resolved_due,
        "plate": str(vehicle.get("plate") or ""),
        "series_name": str(vehicle.get("series_name") or vehicle.get("series") or ""),
        "aftersales_series": str(vehicle.get("aftersales_series") or ""),
        "model": str(vehicle.get("model") or ""),
        "data_type": str(vehicle.get("data_type") or ""),
        "store": str(vehicle.get("store") or vehicle.get("store_name") or ""),
        "store_code": str(vehicle.get("store_code") or ""),
        "delivery_store": str(vehicle.get("delivery_store") or ""),
        "matched_store": str(vehicle.get("matched_store") or ""),
        "region": str(vehicle.get("region") or ""),
        "manager_name": str(vehicle.get("manager_name") or ""),
        "survey_participation_label": str(_vehicle_field_value(vehicle, "survey_participation_label") or ""),
        "aftersales_nps_score": nps_str,
        "rule_name": str(rule.get("name") or ""),
        "offset_days": str((rule.get("trigger") or {}).get("offset_days", "")),
    }
    for alias, target in TEMPLATE_VAR_ALIASES.items():
        if target in base:
            base[alias] = base[target]
    return base


def render_rule_template_string(
    template: str,
    rule: dict[str, Any],
    vehicle: dict[str, Any],
    *,
    due_date: str = "",
) -> str:
    context = build_rule_template_context(rule, vehicle, due_date=due_date)

    def _replace_var(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        if key in context:
            return context[key]
        if is_dynamic_field(key):
            return str(_vehicle_field_value(vehicle, key) or "")
        return match.group(0)

    from nss.privacy import mask_sensitive_text

    return mask_sensitive_text(PLACEHOLDER_RE.sub(_replace_var, str(template or "")))


def render_rule_message(rule: dict[str, Any], vehicle: dict[str, Any], *, due_date: str = "") -> str:
    """用车辆字段安全渲染规则消息模板。"""
    template = str(rule.get("message_template") or rule.get("body_template") or DEFAULT_MESSAGE_TEMPLATE)
    return render_rule_template_string(template, rule, vehicle, due_date=due_date)


def render_rule_title(rule: dict[str, Any], vehicle: dict[str, Any], *, due_date: str = "") -> str:
    template = str(rule.get("title_template") or DEFAULT_TITLE_TEMPLATE)
    return render_rule_template_string(template, rule, vehicle, due_date=due_date)


def render_rule_todo_summary(rule: dict[str, Any], vehicle: dict[str, Any], *, due_date: str = "") -> str:
    template = str(rule.get("todo_summary_template") or DEFAULT_TODO_SUMMARY_TEMPLATE)
    return render_rule_template_string(template, rule, vehicle, due_date=due_date)


def _infer_delivery_field_type(col: str, values: list[str]) -> str:
    """根据表头与样本值自动推断车辆交付明细列的类型（date / number / enum）。"""
    non_empty = [v for v in values if v]
    if not non_empty:
        return "date" if _DATE_HEADER_HINT_RE.search(col) else "enum"
    sample = non_empty[:200]
    date_hits = sum(1 for v in sample if _parse_iso_date(v) is not None)
    if _DATE_HEADER_HINT_RE.search(col) and date_hits / len(sample) >= 0.6:
        return "date"
    if date_hits / len(sample) >= 0.9:
        return "date"
    if not _CODE_HEADER_HINT_RE.search(col):
        num_hits = sum(1 for v in sample if _parse_number(v) is not None)
        if num_hits / len(sample) >= 0.85:
            return "number"
    return "enum"


def build_rules_schema(
    enriched_vehicles: list[dict[str, Any]],
    stores: list[dict[str, Any]] | None = None,
    delivery_headers: list[str] | None = None,
    dataset: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成规则构建器元数据，聚合内置字段与指定数据集全部非敏感自定义列的真实候选值。"""
    is_default_ds = (dataset is None) or bool(dataset.get("is_default")) or (dataset.get("id") == DEFAULT_DATASET_ID)
    is_store_ds = bool(dataset and dataset.get("entity_type") == "store")
    ds_id = DEFAULT_DATASET_ID if is_default_ds else str(dataset.get("id") or DEFAULT_DATASET_ID)
    ds_name = str((dataset or {}).get("name") or ("车辆交付明细（默认）" if is_default_ds else ds_id))
    ds_tpl = (dataset or {}).get("template") or {}
    dyn_prefix = STORE_FIELD_PREFIX if is_store_ds else (DELIVERY_FIELD_PREFIX if is_default_ds else CUSTOM_FIELD_PREFIX)
    dyn_group = f"门店分群·{ds_name}" if is_store_ds else ("车辆交付明细" if is_default_ds else f"数据集·{ds_name}")
    dyn_short = "门店属性" if is_store_ds else ("交付明细" if is_default_ds else "自定义表")
    default_date_col = str(ds_tpl.get("default_date_column") or ("交付时间" if is_default_ds else "")).strip()
    tpl_date_cols = set(ds_tpl.get("date_columns") or [])

    facet_fields = (
        "series_name",
        "data_type",
        "model",
        "aftersales_series",
        "region",
        "store_code",
        "delivery_store_code",
        "survey_participation_label",
    )
    counters: dict[str, Counter[str]] = {k: Counter() for k in facet_fields}
    store_names_by_code: dict[str, str] = {}

    for store in stores or []:
        code = normalize_text(store.get("code")).upper()
        name = normalize_text(store.get("name"))
        if code and name:
            store_names_by_code[code] = name
        region = normalize_text(store.get("region"))
        if region:
            counters["region"][region] += 0

    ordered_delivery_cols: list[str] = []
    seen_delivery_cols: set[str] = set()
    seed_headers = list(delivery_headers or []) or list(ds_tpl.get("columns") or [])
    for h in seed_headers:
        name = normalize_text(h)
        if name and name not in seen_delivery_cols:
            seen_delivery_cols.add(name)
            ordered_delivery_cols.append(name)

    delivery_counters: dict[str, Counter[str]] = {}
    delivery_samples: dict[str, list[str]] = {}

    for vehicle in enriched_vehicles:
        for key in facet_fields:
            raw = _vehicle_field_value(vehicle, key)
            val = normalize_text(raw)
            if not val:
                continue
            if key in CASE_INSENSITIVE_FIELDS:
                val = val.upper()
            counters[key][val] += 1
        code = normalize_text(vehicle.get("store_code")).upper()
        name = normalize_text(vehicle.get("matched_store") or vehicle.get("store"))
        if code and name and code not in store_names_by_code:
            store_names_by_code[code] = name

        df = vehicle.get("custom_fields") if isinstance(vehicle.get("custom_fields"), dict) else vehicle.get("delivery_fields")
        if isinstance(df, dict):
            for col_raw, val_raw in df.items():
                col = normalize_text(col_raw)
                if not col:
                    continue
                if col not in seen_delivery_cols:
                    seen_delivery_cols.add(col)
                    ordered_delivery_cols.append(col)
                val = normalize_text(val_raw)
                if val:
                    delivery_counters.setdefault(col, Counter())[val] += 1
                    bucket = delivery_samples.setdefault(col, [])
                    if len(bucket) < 200:
                        bucket.append(val)

    fields_out: list[dict[str, Any]] = []
    for fdef in FIELD_DEFS:
        item = copy.deepcopy(fdef)
        item["operators"] = list(fdef["operators"])
        if fdef["key"] == "delivery_date" and not is_default_ds and default_date_col:
            item["label"] = f"主日期（{default_date_col}）"
        options: list[dict[str, Any]] = []
        if "fixed_options" in fdef:
            for val in fdef["fixed_options"]:
                options.append({"value": val, "label": val, "count": counters.get(fdef["key"], Counter()).get(val, 0)})
            item.pop("fixed_options", None)
        elif fdef["key"] in counters:
            for val, count in counters[fdef["key"]].most_common(200):
                if fdef["key"] in ("store_code", "delivery_store_code") and val in store_names_by_code:
                    lbl = f"{val} · {store_names_by_code[val]}"
                else:
                    lbl = val
                options.append({"value": val, "label": lbl, "count": count})
        item["options"] = options
        fields_out.append(item)

    if is_default_ds:
        date_fields_out = [dict(d) for d in DATE_FIELD_DEFS]
    elif default_date_col:
        date_fields_out = [{"value": "delivery_date", "label": f"主日期 · {default_date_col}"}]
    else:
        date_fields_out = []
    template_vars_out = [dict(v) for v in TEMPLATE_VARS]

    for col in ordered_delivery_cols:
        col_counter = delivery_counters.get(col) or Counter()
        inferred = _infer_delivery_field_type(col, delivery_samples.get(col) or [])
        if col in tpl_date_cols:
            inferred = "date"
        if inferred == "date":
            ops = list(DELIVERY_DATE_OPS)
            if col != default_date_col:
                date_fields_out.append({"value": f"{dyn_prefix}{col}", "label": f"{dyn_short} · {col}"})
            # 日期列候选值归一化为 YYYY-MM-DD，确保一键填入 <input type="date"> 可直接生效
            day_counter: Counter[str] = Counter()
            for raw_val, cnt in col_counter.items():
                parsed_d = _parse_iso_date(raw_val)
                key_d = parsed_d.isoformat() if parsed_d is not None else raw_val
                day_counter[key_d] += cnt
            options = [
                {"value": val, "label": val, "count": count}
                for val, count in sorted(day_counter.items(), key=lambda kv: (-kv[1], kv[0]))[:60]
            ]
            distinct_cnt = len(day_counter)
        elif inferred == "number":
            ops = list(DELIVERY_NUMBER_OPS)
            options = [
                {"value": val, "label": val, "count": count}
                for val, count in col_counter.most_common(100)
            ]
            distinct_cnt = len(col_counter)
        else:
            ops = list(ENUM_OPS)
            options = [
                {"value": val, "label": val, "count": count}
                for val, count in col_counter.most_common(100)
            ]
            distinct_cnt = len(col_counter)
        fields_out.append({
            "key": f"{dyn_prefix}{col}",
            "label": col,
            "group": dyn_group,
            "type": inferred,
            "dynamic": True,
            "operators": ops,
            "options": options,
            "distinct_count": distinct_cnt,
            "description": f"来自「{ds_name}」原列「{col}」" + (f"（共 {distinct_cnt} 个候选值）" if distinct_cnt else "（当前数据集暂无非空值）"),
        })
        example_val = options[0]["value"] if options else ""
        template_vars_out.append({
            "key": f"{dyn_prefix}{col}",
            "label": f"{dyn_short}·{col}",
            "example": example_val,
            "dynamic": True,
        })

    # 若远端用户分群详情（m-hero-groups）已提供动态字段元数据与枚举项，补充尚未在本地样本中出现的列
    existing_field_keys = {f["key"] for f in fields_out}
    existing_date_vals = {d["value"] for d in date_fields_out}
    existing_var_keys = {t["key"] for t in template_vars_out}
    for remote_f in (dataset or {}).get("fields") or []:
        if not isinstance(remote_f, dict):
            continue
        r_key = str(remote_f.get("key") or "").strip()
        if not r_key or r_key in existing_field_keys:
            continue
        if not is_dynamic_field(r_key):
            continue
        r_type = str(remote_f.get("type") or "enum").strip()
        r_label = str(remote_f.get("label") or delivery_field_name(r_key)).strip()
        r_ops = (
            list(DELIVERY_DATE_OPS)
            if r_type == "date"
            else (list(DELIVERY_NUMBER_OPS) if r_type == "number" else list(ENUM_OPS))
        )
        r_opts = [
            {
                "value": str(o.get("value") or ""),
                "label": str(o.get("label") or o.get("value") or ""),
                "count": int(o.get("count") or 0),
            }
            for o in (remote_f.get("options") or [])
            if isinstance(o, dict) and str(o.get("value") or "") != ""
        ]
        fields_out.append({
            "key": r_key,
            "label": r_label,
            "group": str(remote_f.get("group") or dyn_group),
            "type": r_type if r_type in ("date", "number", "enum") else "enum",
            "dynamic": True,
            "operators": r_ops,
            "options": r_opts,
            "distinct_count": int(remote_f.get("distinct_count") or len(r_opts)),
            "description": f"来自用户分群「{ds_name}」字段「{r_label}」",
        })
        existing_field_keys.add(r_key)
        if r_type == "date" and r_key not in existing_date_vals:
            date_fields_out.append({"value": r_key, "label": f"{dyn_short} · {r_label}"})
            existing_date_vals.add(r_key)
        if r_key not in existing_var_keys:
            template_vars_out.append({
                "key": r_key,
                "label": f"{dyn_short}·{r_label}",
                "example": r_opts[0]["value"] if r_opts else "",
                "dynamic": True,
            })
            existing_var_keys.add(r_key)

    for remote_df in (dataset or {}).get("date_fields") or []:
        if isinstance(remote_df, dict):
            dv = str(remote_df.get("value") or "").strip()
            dl = str(remote_df.get("label") or dv).strip()
            if dv and dv not in existing_date_vals:
                date_fields_out.append({"value": dv, "label": dl})
                existing_date_vals.add(dv)

    if not date_fields_out:
        date_fields_out = [{"value": "delivery_date", "label": "主基准日期"}]

    return {
        "dataset": {
            "id": ds_id,
            "name": ds_name,
            "is_default": is_default_ds,
            "default_date_column": default_date_col,
            "dedupe_mode": str(ds_tpl.get("dedupe_mode") or "vin"),
        },
        "dynamic_prefix": dyn_prefix,
        "dynamic_group": dyn_group,
        "fields": fields_out,
        "delivery_headers": ordered_delivery_cols,
        "custom_headers": ordered_delivery_cols,
        "operators": [dict(op) for op in OPERATOR_DEFS],
        "recipient_roles": [dict(r) for r in RECIPIENT_ROLE_DEFS],
        "template_vars": template_vars_out,
        "date_fields": date_fields_out,
        "default_template": DEFAULT_MESSAGE_TEMPLATE,
    }
