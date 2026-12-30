"""NSS 统一敏感信息脱敏适配层（接入 mhero_auth.privacy，零第三方依赖兜底）。

全平台统一规范：
- 仅对「中国大陆 11 位手机号」（`138****5678`）与「18 位居民身份证号」（`420101********123X`）执行脱敏；
- 所有其他业务数据（姓名、17 位 VIN/车架号、车牌号、客户地址、客户编号、邮箱、门店名、企业名、日期、直链 URL 等）
  一律保持 100% 完整原样，不做脱敏；
- 内部员工/收件人在前端与 API 列表中遵循 AGENTS.md 2.5 只展示用户姓名，不暴露员工手机号。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

try:
    from mhero_auth.privacy import (
        mask_id_card,
        mask_phone,
        mask_sensitive_obj,
        mask_sensitive_text,
    )
except ImportError:  # pragma: no cover
    _FALLBACK_PHONE_RE = re.compile(
        r"(?<![0-9A-Za-z])"
        r"(?:\(\+?86\)\s*|\+?86[\s-]?)?"
        r"(1[3-9]\d)[\s-]?\d{4}[\s-]?(\d{4})"
        r"(?![0-9A-Za-z])"
    )
    _FALLBACK_EXPLICIT_ID_RE = re.compile(r"^\d{17}[\dXx]$")
    _FALLBACK_MASKED_ID_RE = re.compile(r"^\d{6}\*{6,8}\d{3}[\dXx]$")
    _FALLBACK_ID_TEXT_RE = re.compile(
        r"(?<![0-9A-Za-z])"
        r"([1-9]\d{5})"
        r"((?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))"
        r"(\d{3}[\dXx])"
        r"(?![0-9A-Za-z])"
    )

    def mask_phone(value: Any) -> str:
        if value is None:
            return ""
        raw = str(value).strip()
        if not raw:
            return ""
        return _FALLBACK_PHONE_RE.sub(r"\1****\2", raw)

    def mask_sensitive_text(value: Any) -> str:
        if value is None:
            return ""
        text = str(value)
        if not text:
            return ""
        text = _FALLBACK_ID_TEXT_RE.sub(r"\1********\3", text)
        text = _FALLBACK_PHONE_RE.sub(r"\1****\2", text)
        return text

    def mask_id_card(value: Any) -> str:
        if value is None:
            return ""
        raw = str(value).strip()
        if not raw:
            return ""
        if _FALLBACK_MASKED_ID_RE.fullmatch(raw):
            return raw
        if _FALLBACK_EXPLICIT_ID_RE.fullmatch(raw):
            return f"{raw[:6]}********{raw[-4:]}"
        compact = re.sub(r"[\s-]+", "", raw)
        if len(raw) <= 22 and _FALLBACK_EXPLICIT_ID_RE.fullmatch(compact):
            return f"{compact[:6]}********{compact[-4:]}"
        return mask_sensitive_text(raw)

    def mask_sensitive_obj(obj: Any, *, skip_keys: Iterable[str] = ()) -> Any:
        skip_set = {str(k) for k in (skip_keys or ())}
        if isinstance(obj, str):
            return mask_sensitive_text(obj)
        if isinstance(obj, dict):
            out: dict[Any, Any] = {}
            for k, v in obj.items():
                ks = str(k)
                if ks in skip_set:
                    out[k] = v
                elif isinstance(v, str):
                    if is_id_card_header(ks):
                        out[k] = mask_id_card(v)
                    elif is_phone_header(ks):
                        out[k] = mask_phone(v)
                    else:
                        out[k] = mask_sensitive_text(v)
                else:
                    out[k] = mask_sensitive_obj(v, skip_keys=skip_set)
            return out
        if isinstance(obj, list):
            return [mask_sensitive_obj(x, skip_keys=skip_set) for x in obj]
        if isinstance(obj, tuple):
            return tuple(mask_sensitive_obj(x, skip_keys=skip_set) for x in obj)
        return obj


_ID_CARD_TOKENS = (
    "id_card",
    "idcard",
    "id_no",
    "idno",
    "id_number",
    "cert_no",
    "cert_num",
    "identity_no",
    "identity_card",
    "身份证",
    "证件号",
    "证件号码",
)
_EXACT_TEL_KEYS = frozenset({"tel", "telephone", "tel_no", "tel_num", "联系方式"})

# 快速预检正则：JSON 串中若连 7+ 连续数字或 1[3-9]\d 分隔手机号特征都没有，可免除反序列化开销
_POTENTIAL_SENSITIVE_SCAN_RE = re.compile(r"1[3-9]\d[\s-]?\d{4}[\s-]?\d{4}|[1-9]\d{16}[\dXx]")


def has_potential_sensitive_digits(text: str) -> bool:
    if not text:
        return False
    return bool(_POTENTIAL_SENSITIVE_SCAN_RE.search(text))


def is_phone_header(header: str) -> bool:
    k = str(header or "").strip()
    if not k:
        return False
    kl = k.lower()
    if "hash" in kl:
        return False
    if "phone" in kl or "mobile" in kl or "手机" in k or "电话" in k:
        return True
    if kl in _EXACT_TEL_KEYS or kl.endswith(("_tel", "_telephone")) or kl.startswith(("tel_", "telephone_")):
        return True
    return False


def is_id_card_header(header: str) -> bool:
    k = str(header or "").strip()
    if not k:
        return False
    kl = k.lower()
    return any(tok in kl or tok in k for tok in _ID_CARD_TOKENS)


def mask_field_by_header(header: str, value: Any) -> str:
    """按列名语义对单元格值执行精准脱敏：仅脱敏手机号与 18 位身份证号，其余列保持原值（同时拦截内嵌号码）。"""
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    if is_id_card_header(header):
        return mask_sensitive_text(mask_id_card(raw))
    if is_phone_header(header):
        return mask_sensitive_text(mask_phone(raw))
    return mask_sensitive_text(raw)


def mask_fields_dict(raw_dict: Any) -> dict[str, Any]:
    """对 custom_fields / delivery_fields 等动态字典按列名脱敏手机号与 18 位身份证号。"""
    if not isinstance(raw_dict, dict) or not raw_dict:
        return {}
    out: dict[str, Any] = {}
    for k, v in raw_dict.items():
        if k is None or v is None or v == "":
            continue
        ks = str(k)
        if isinstance(v, str):
            out[ks] = mask_field_by_header(ks, v)
        else:
            out[ks] = mask_sensitive_obj(v)
    return out


def sanitize_vehicle_record(rec: dict[str, Any]) -> dict[str, Any]:
    """对单条车辆/车主记录脱敏手机号与 18 位身份证号，完整保留 VIN、姓名、车牌、地址、客户编号等全部业务字段。"""
    if not isinstance(rec, dict):
        return {}
    cf_raw = rec.get("custom_fields")
    df_raw = rec.get("delivery_fields")
    same_ref = isinstance(cf_raw, dict) and cf_raw is df_raw

    changed = False
    out = dict(rec)

    if "phone" in out and out["phone"]:
        mp = mask_phone(out["phone"])
        if mp != out["phone"]:
            out["phone"] = mp
            changed = True

    for text_key in ("customer_name", "address", "note", "remark"):
        if isinstance(out.get(text_key), str) and out[text_key]:
            mt = mask_sensitive_text(out[text_key])
            if mt != out[text_key]:
                out[text_key] = mt
                changed = True

    if isinstance(cf_raw, dict) and cf_raw:
        m_cf = mask_fields_dict(cf_raw)
        out["custom_fields"] = m_cf
        if same_ref:
            out["delivery_fields"] = m_cf
        changed = True
    if not same_ref and isinstance(df_raw, dict) and df_raw:
        out["delivery_fields"] = mask_fields_dict(df_raw)
        changed = True

    return out if changed else rec


def strip_staff_recipient_phones(recipients: Any) -> list[dict[str, Any]]:
    """对内部员工收件人列表计算 reachable 后剥离 phone 字段（遵循 AGENTS.md 2.5 只展示用户姓名）。"""
    if not isinstance(recipients, list):
        return []
    out: list[dict[str, Any]] = []
    for rec in recipients:
        if not isinstance(rec, dict):
            continue
        reachable = bool(rec.get("reachable") or rec.get("open_id") or rec.get("phone"))
        clean = {k: v for k, v in rec.items() if k != "phone"}
        clean["reachable"] = reachable
        if isinstance(clean.get("name"), str):
            clean["name"] = mask_sensitive_text(clean["name"])
        out.append(clean)
    return out


def sanitize_rule_for_ui(rule: dict[str, Any]) -> dict[str, Any]:
    """剥离规则对象中内部员工 custom 收件人的手机号，避免在 /api/rules 或 /api/settings 中暴露员工号码。"""
    if not isinstance(rule, dict):
        return {}
    out = dict(rule)
    rec = out.get("recipients")
    if isinstance(rec, dict):
        rec_copy = dict(rec)
        if isinstance(rec_copy.get("custom"), list):
            rec_copy["custom"] = [
                {k: v for k, v in c.items() if k != "phone"}
                for c in rec_copy["custom"]
                if isinstance(c, dict)
            ]
        out["recipients"] = rec_copy
    if isinstance(out.get("custom_recipients"), list):
        out["custom_recipients"] = [
            {k: v for k, v in c.items() if k != "phone"}
            for c in out["custom_recipients"]
            if isinstance(c, dict)
        ]
    return mask_sensitive_obj(out)


def sanitize_settings_for_ui(settings: dict[str, Any]) -> dict[str, Any]:
    """对 /api/settings 输出脱敏，剥离规则内员工收件人手机号并拦截任何明文号码与 18 位身份证号。"""
    if not isinstance(settings, dict):
        return {}
    out = dict(settings)
    if isinstance(out.get("rules"), list):
        out["rules"] = [sanitize_rule_for_ui(r) if isinstance(r, dict) else r for r in out["rules"]]
    if isinstance(out.get("weekly_notify_rule"), dict):
        out["weekly_notify_rule"] = sanitize_rule_for_ui(out["weekly_notify_rule"])
    return mask_sensitive_obj(out)


__all__ = [
    "has_potential_sensitive_digits",
    "is_id_card_header",
    "is_phone_header",
    "mask_field_by_header",
    "mask_fields_dict",
    "mask_id_card",
    "mask_phone",
    "mask_sensitive_obj",
    "mask_sensitive_text",
    "sanitize_rule_for_ui",
    "sanitize_settings_for_ui",
    "sanitize_vehicle_record",
    "strip_staff_recipient_phones",
]
