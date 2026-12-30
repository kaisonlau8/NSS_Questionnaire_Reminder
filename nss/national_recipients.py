"""NSS 人员姓名目录解析与「全国收件人」持久化增删改查（CRUD）模块。

设计规范：
- 界面与前端 API 全程只输出真实用户姓名（不输出明文或脱敏手机号、不输出「尾号xxxx」）；
- 支持从门店联络人目录按姓名（open_id + name）一键选择，也支持在新建/编辑外部联系人弹窗表单中录入手机号并自动补全飞书 open_id；
- 生产首次初始化且文件不存在时，优雅探测同级已配置的全国收件人名单（绝不在源码硬编码任何手机号）。
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import time
import uuid
from typing import Any

from nss.bitable import load_stores, load_supervisors
from nss.jsonutil import load_json, save_json
from nss.paths import DATA_DIR, NATIONAL_RECIPIENTS_PATH
from nss.time_utils import beijing_strftime

DEFAULT_CONTACTS_EXPORT_PATH = "/home/ubuntu/m-hero-run/data/contacts/store_directory.json"
PROD_SIBLING_NATIONAL_FILES: tuple[str, ...] = (
    "/home/ubuntu/m-hero-prod/m-hero-vip-custom-alert/config/national_recipients.json",
    "/home/ubuntu/m-hero-prod/mhero_district_form/config/national_recipients.json",
    "/home/ubuntu/m-hero-prod/accident-vehicle-reminder/config/recipients.json",
)

_PHONE_11_RE = re.compile(r"^1\d{10}$")
_MASKED_PHONE_RE = re.compile(r"^(1\d{2})\*{3,6}(\d{4})$")
_TAIL_NAME_RE = re.compile(r"^尾号(\d{3,4})$")
_DIGITS_ONLY_RE = re.compile(r"^\+?\d[\d\s-]{5,}$")
_GENERIC_PLACEHOLDER_NAMES = frozenset({
    "指定接收人",
    "额外指定接收人",
    "指定人",
    "指定联系人",
    "原待办接收人",
    "测试接收人",
    "控制台测试接收人",
    "外部测试账号",
    "未命名",
})

_DIR_CACHE: dict[str, Any] = {"scope": None, "ts": 0.0, "index": None}


def normalize_mobile(raw_phone: Any) -> str:
    digits = "".join(ch for ch in str(raw_phone or "") if ch.isdigit())
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits


def is_placeholder_or_phone_name(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return True
    if text in _GENERIC_PLACEHOLDER_NAMES:
        return True
    norm = normalize_mobile(text)
    if _PHONE_11_RE.fullmatch(norm) and re.fullmatch(r"[\d\s+-]+", text):
        return True
    if _MASKED_PHONE_RE.fullmatch(text):
        return True
    if _TAIL_NAME_RE.fullmatch(text):
        return True
    if _DIGITS_ONLY_RE.fullmatch(text):
        return True
    return False


def national_recipients_path() -> Path:
    env_p = os.environ.get("NSS_NATIONAL_RECIPIENTS_FILE", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    return NATIONAL_RECIPIENTS_PATH


def clear_directory_cache() -> None:
    _DIR_CACHE["scope"] = None
    _DIR_CACHE["ts"] = 0.0
    _DIR_CACHE["index"] = None


def _contacts_export_path() -> Path | None:
    explicit = os.environ.get("MHERO_CONTACTS_EXPORT_PATH")
    if explicit is not None:
        p = Path(explicit.strip()).expanduser() if explicit.strip() else None
        return p if (p and p.is_file()) else None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    p = Path(DEFAULT_CONTACTS_EXPORT_PATH)
    return p if p.is_file() else None


def _iter_sibling_seed_people() -> list[dict[str, str]]:
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("NSS_NATIONAL_SEED_FILES"):
        return []
    raw_env = os.environ.get("NSS_NATIONAL_SEED_FILES", "").strip()
    paths = [p.strip() for p in raw_env.split(":") if p.strip()] if raw_env else list(PROD_SIBLING_NATIONAL_FILES)
    found: list[dict[str, str]] = []
    for p_str in paths:
        p = Path(p_str)
        if not p.is_file():
            continue
        raw = load_json(p, None)
        candidates: list[Any] = []
        if isinstance(raw, list):
            candidates = raw
        elif isinstance(raw, dict):
            for key in ("national_recipients", "recipients", "items", "national"):
                if isinstance(raw.get(key), list):
                    candidates.extend(raw[key])
        for item in candidates:
            if isinstance(item, dict):
                nm = str(item.get("name") or item.get("display_name") or "").strip()
                ph = normalize_mobile(item.get("phone") or item.get("mobile") or "")
                oid = str(item.get("open_id") or "").strip()
                note = str(item.get("note") or item.get("remark") or item.get("role_label") or "").strip()
                if (nm and not is_placeholder_or_phone_name(nm)) or ph or oid:
                    found.append({"name": nm, "phone": ph, "open_id": oid, "note": note})
    return found


def _build_directory_index_uncached() -> dict[str, Any]:
    by_open_id: dict[str, dict[str, str]] = {}
    by_phone: dict[str, dict[str, str]] = {}
    by_name: dict[str, dict[str, str]] = {}
    staff_entries: list[dict[str, str]] = []

    def _register(
        *,
        name: str,
        open_id: str = "",
        phone: str = "",
        role_label: str = "",
        region: str = "",
        store_name: str = "",
    ) -> None:
        clean_name = str(name or "").strip()
        clean_oid = str(open_id or "").strip()
        if clean_oid.startswith("oc_"):
            clean_oid = ""
        clean_ph = normalize_mobile(phone)
        if not _PHONE_11_RE.fullmatch(clean_ph):
            clean_ph = ""
        valid_human_name = clean_name if not is_placeholder_or_phone_name(clean_name) else ""

        if not valid_human_name:
            if clean_oid and clean_oid in by_open_id:
                valid_human_name = by_open_id[clean_oid].get("name") or ""
            elif clean_ph and clean_ph in by_phone:
                valid_human_name = by_phone[clean_ph].get("name") or ""

        rec = {
            "name": valid_human_name,
            "open_id": clean_oid,
            "phone": clean_ph,
            "role_label": str(role_label or "").strip(),
            "region": str(region or "").strip(),
            "store_name": str(store_name or "").strip(),
        }
        if clean_oid:
            prev = by_open_id.get(clean_oid)
            if prev is None:
                by_open_id[clean_oid] = dict(rec)
            else:
                for k, v in rec.items():
                    if v and not prev.get(k):
                        prev[k] = v
        if clean_ph:
            prev_p = by_phone.get(clean_ph)
            if prev_p is None:
                by_phone[clean_ph] = dict(rec)
            else:
                for k, v in rec.items():
                    if v and not prev_p.get(k):
                        prev_p[k] = v
        if valid_human_name:
            prev_n = by_name.get(valid_human_name)
            if prev_n is None:
                by_name[valid_human_name] = dict(rec)
            else:
                for k, v in rec.items():
                    if v and not prev_n.get(k):
                        prev_n[k] = v
            staff_entries.append(rec)

    # 1. 本地手机 -> open_id 缓存（生产辅助映射）
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        ph_cache_file = DATA_DIR / "phone_open_ids.json"
        if ph_cache_file.is_file():
            ph_map = load_json(ph_cache_file, {})
            if isinstance(ph_map, dict):
                for ph_k, entry in ph_map.items():
                    oid_val = entry.get("open_id") if isinstance(entry, dict) else str(entry or "")
                    nm_val = entry.get("name") if isinstance(entry, dict) else ""
                    if oid_val:
                        _register(name=str(nm_val or ""), open_id=str(oid_val), phone=str(ph_k))

    # 2. 猛士联络人导出的 store_directory.json
    c_path = _contacts_export_path()
    if c_path is not None:
        c_doc = load_json(c_path, {})
        if isinstance(c_doc, dict):
            for sup in c_doc.get("supervisors") or []:
                if isinstance(sup, dict):
                    regs = sup.get("regions")
                    reg_txt = "、".join(str(x) for x in regs if x) if isinstance(regs, list) else str(sup.get("region") or "")
                    _register(
                        name=str(sup.get("name") or ""),
                        open_id=str(sup.get("open_id") or ""),
                        phone=str(sup.get("phone") or sup.get("mobile") or ""),
                        role_label="区域督导",
                        region=reg_txt,
                    )
            for st in c_doc.get("stores") or []:
                if not isinstance(st, dict):
                    continue
                if str(st.get("status") or "active").strip().lower() == "retired":
                    continue
                st_name = str(st.get("name") or st.get("store_name") or "").strip()
                st_reg = str(st.get("region") or "").strip()
                raw_mgrs = st.get("service_managers")
                if not isinstance(raw_mgrs, list):
                    single_mgr = st.get("service_manager")
                    raw_mgrs = [single_mgr] if isinstance(single_mgr, dict) else (st.get("managers") or st.get("contacts") or [])
                for mgr in raw_mgrs:
                    if isinstance(mgr, dict):
                        _register(
                            name=str(mgr.get("name") or ""),
                            open_id=str(mgr.get("open_id") or ""),
                            phone=str(mgr.get("phone") or mgr.get("mobile") or ""),
                            role_label="门店服务经理",
                            region=st_reg,
                            store_name=st_name,
                        )
                raw_sups = st.get("supervisors")
                if not isinstance(raw_sups, list):
                    single_sup = st.get("supervisor")
                    raw_sups = [single_sup] if isinstance(single_sup, dict) else []
                for sup in raw_sups:
                    if isinstance(sup, dict):
                        _register(
                            name=str(sup.get("name") or ""),
                            open_id=str(sup.get("open_id") or ""),
                            phone=str(sup.get("phone") or sup.get("mobile") or ""),
                            role_label="区域督导",
                            region=st_reg,
                            store_name=st_name,
                        )

    # 3. NSS 本地已同步的督导与门店联系人
    for sup in load_supervisors() or []:
        if isinstance(sup, dict):
            _register(
                name=str(sup.get("name") or ""),
                open_id=str(sup.get("open_id") or ""),
                phone=str(sup.get("phone") or ""),
                role_label="区域督导",
                region=str(sup.get("region") or ""),
            )
    for st in load_stores() or []:
        if not isinstance(st, dict):
            continue
        st_name = str(st.get("name") or "").strip()
        st_reg = str(st.get("region") or "").strip()
        for mgr in st.get("managers") or []:
            if isinstance(mgr, dict):
                _register(
                    name=str(mgr.get("name") or ""),
                    open_id=str(mgr.get("open_id") or ""),
                    phone=str(mgr.get("phone") or ""),
                    role_label="门店服务经理",
                    region=st_reg,
                    store_name=st_name,
                )
        for sup in st.get("supervisors") or []:
            if isinstance(sup, dict):
                _register(
                    name=str(sup.get("name") or ""),
                    open_id=str(sup.get("open_id") or ""),
                    phone=str(sup.get("phone") or ""),
                    role_label="区域督导",
                    region=st_reg,
                    store_name=st_name,
                )

    # 4. 本仓已配置的全国收件人 + 同级全国收件人种子
    nr_file = national_recipients_path()
    if nr_file.is_file():
        nr_doc = load_json(nr_file, {})
        nr_items = nr_doc.get("items") if isinstance(nr_doc, dict) else (nr_doc if isinstance(nr_doc, list) else [])
        for it in nr_items or []:
            if isinstance(it, dict):
                _register(
                    name=str(it.get("name") or ""),
                    open_id=str(it.get("open_id") or ""),
                    phone=str(it.get("phone") or ""),
                    role_label=str(it.get("note") or "全国收件人"),
                )
    for seed in _iter_sibling_seed_people():
        _register(
            name=seed["name"],
            open_id=seed["open_id"],
            phone=seed["phone"],
            role_label=seed.get("note") or "全国收件人",
        )

    # 二次回填：确保同手机号与同 open_id 互相关联姓名与 open_id
    for ph, p_rec in list(by_phone.items()):
        oid = p_rec.get("open_id") or ""
        if oid and oid in by_open_id:
            o_rec = by_open_id[oid]
            if not p_rec.get("name") and o_rec.get("name"):
                p_rec["name"] = o_rec["name"]
            if not o_rec.get("name") and p_rec.get("name"):
                o_rec["name"] = p_rec["name"]
            if not o_rec.get("phone"):
                o_rec["phone"] = ph

    # 去重构建前端安全人员选择器清单（绝不携带 phone 字段）
    dedup_ui: dict[str, dict[str, str]] = {}
    for entry in staff_entries:
        nm = entry["name"]
        if not nm:
            continue
        oid = entry.get("open_id") or by_name.get(nm, {}).get("open_id") or ""
        if not oid and entry.get("phone") and entry["phone"] in by_phone:
            oid = by_phone[entry["phone"]].get("open_id") or ""
        key = oid or f"name:{nm}"
        if key not in dedup_ui:
            dedup_ui[key] = {
                "name": nm,
                "open_id": oid,
                "role_label": entry.get("role_label") or "业务联系人",
                "region": entry.get("region") or "",
                "store_name": entry.get("store_name") or "",
            }
        else:
            existing = dedup_ui[key]
            if not existing["open_id"] and oid:
                existing["open_id"] = oid
            for f_k in ("role_label", "region", "store_name"):
                if not existing.get(f_k) and entry.get(f_k):
                    existing[f_k] = entry[f_k]

    role_rank = {"全国收件人": 0, "区域督导": 1, "门店服务经理": 2}
    ui_list = sorted(
        dedup_ui.values(),
        key=lambda x: (0 if x["open_id"] else 1, role_rank.get(x["role_label"], 3), x["region"], x["name"]),
    )
    return {
        "by_open_id": by_open_id,
        "by_phone": by_phone,
        "by_name": by_name,
        "ui_list": ui_list,
    }


def get_directory_index() -> dict[str, Any]:
    scope = (
        str(national_recipients_path()),
        str(os.environ.get("MHERO_CONTACTS_EXPORT_PATH") or ""),
        str(os.environ.get("PYTEST_CURRENT_TEST") or ""),
    )
    now = time.monotonic()
    ttl = 0.0 if os.environ.get("PYTEST_CURRENT_TEST") else 15.0
    if (
        ttl > 0
        and _DIR_CACHE["scope"] == scope
        and _DIR_CACHE["index"] is not None
        and (now - float(_DIR_CACHE["ts"] or 0.0)) < ttl
    ):
        return _DIR_CACHE["index"]
    idx = _build_directory_index_uncached()
    _DIR_CACHE["scope"] = scope
    _DIR_CACHE["ts"] = now
    _DIR_CACHE["index"] = idx
    return idx


def list_staff_directory_for_ui() -> list[dict[str, str]]:
    """返回前端人员选择器使用的去重姓名目录（不含任何手机号字段）。"""
    return [dict(item) for item in get_directory_index()["ui_list"]]


def lookup_staff_member(*, name: str = "", open_id: str = "", phone: str = "") -> dict[str, str] | None:
    idx = get_directory_index()
    clean_oid = str(open_id or "").strip()
    if clean_oid and clean_oid in idx["by_open_id"]:
        return dict(idx["by_open_id"][clean_oid])
    clean_ph = normalize_mobile(phone)
    if _PHONE_11_RE.fullmatch(clean_ph) and clean_ph in idx["by_phone"]:
        return dict(idx["by_phone"][clean_ph])
    clean_nm = str(name or "").strip()
    if clean_nm and not is_placeholder_or_phone_name(clean_nm) and clean_nm in idx["by_name"]:
        return dict(idx["by_name"][clean_nm])
    return None


def resolve_display_name(
    raw_name: Any = "",
    *,
    open_id: Any = "",
    phone: Any = "",
    fallback: str = "指定联系人",
) -> str:
    """将任意原始标识（姓名 / open_id / 手机号 / 脱敏号 / 尾号xxxx）统一解析为真实用户姓名。"""
    text = str(raw_name or "").strip()
    if text and not is_placeholder_or_phone_name(text):
        return text

    idx = get_directory_index()
    clean_oid = str(open_id or "").strip()
    if clean_oid and clean_oid in idx["by_open_id"]:
        nm = idx["by_open_id"][clean_oid].get("name") or ""
        if nm and not is_placeholder_or_phone_name(nm):
            return nm

    for cand_raw in (phone, text):
        clean_ph = normalize_mobile(cand_raw)
        if _PHONE_11_RE.fullmatch(clean_ph) and clean_ph in idx["by_phone"]:
            nm = idx["by_phone"][clean_ph].get("name") or ""
            if nm and not is_placeholder_or_phone_name(nm):
                return nm

    # 唯一匹配脱敏号 138****8000 或 尾号8000
    m_mask = _MASKED_PHONE_RE.fullmatch(text)
    if m_mask:
        pre, suf = m_mask.group(1), m_mask.group(2)
        hits = [
            rec["name"]
            for ph, rec in idx["by_phone"].items()
            if ph.startswith(pre) and ph.endswith(suf) and rec.get("name")
        ]
        uniq = sorted(set(hits))
        if len(uniq) == 1:
            return uniq[0]

    m_tail = _TAIL_NAME_RE.fullmatch(text)
    if m_tail:
        suf = m_tail.group(1)
        hits = [
            rec["name"]
            for ph, rec in idx["by_phone"].items()
            if ph.endswith(suf) and rec.get("name")
        ]
        uniq = sorted(set(hits))
        if len(uniq) == 1:
            return uniq[0]

    return fallback


# ==================== 全国收件人持久化存储与 CRUD ====================


def _seed_national_if_missing(path: Path) -> list[dict[str, Any]]:
    seeds = _iter_sibling_seed_people()
    if not seeds:
        return []
    idx = _build_directory_index_uncached()
    now_str = beijing_strftime("%Y-%m-%d %H:%M:%S")
    items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for s in seeds:
        ph = normalize_mobile(s.get("phone") or "")
        oid = str(s.get("open_id") or "").strip()
        if not oid and ph and ph in idx["by_phone"]:
            oid = idx["by_phone"][ph].get("open_id") or ""
        nm = s.get("name") or ""
        if is_placeholder_or_phone_name(nm):
            if oid and oid in idx["by_open_id"]:
                nm = idx["by_open_id"][oid].get("name") or ""
            elif ph and ph in idx["by_phone"]:
                nm = idx["by_phone"][ph].get("name") or ""
        if not nm or is_placeholder_or_phone_name(nm):
            continue
        dedup_k = oid or ph or nm
        if dedup_k in seen_keys:
            continue
        seen_keys.add(dedup_k)
        items.append(
            {
                "id": f"nr_{uuid.uuid4().hex[:8]}",
                "name": nm,
                "open_id": oid,
                "phone": ph if _PHONE_11_RE.fullmatch(ph) else "",
                "note": str(s.get("note") or "").strip()[:80],
                "enabled": True,
                "updated_at": now_str,
                "updated_by": "系统初始化",
            }
        )
    if items:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            save_json(path, {"items": items, "updated_at": now_str})
        except OSError:
            pass
    return items


def _load_raw_national_items() -> list[dict[str, Any]]:
    path = national_recipients_path()
    if not path.is_file():
        return _seed_national_if_missing(path)
    doc = load_json(path, {})
    raw_items = doc.get("items") if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
    out: list[dict[str, Any]] = []
    for it in raw_items or []:
        if not isinstance(it, dict):
            continue
        rid = str(it.get("id") or "").strip() or f"nr_{uuid.uuid4().hex[:8]}"
        oid = str(it.get("open_id") or "").strip()
        ph = normalize_mobile(it.get("phone") or "")
        if not _PHONE_11_RE.fullmatch(ph):
            ph = ""
        nm = resolve_display_name(it.get("name"), open_id=oid, phone=ph, fallback="全国收件人")
        if not oid and (ph or nm):
            matched = lookup_staff_member(name=nm, phone=ph)
            if matched and matched.get("open_id"):
                oid = matched["open_id"]
        out.append(
            {
                "id": rid,
                "name": nm,
                "open_id": oid,
                "phone": ph,
                "note": str(it.get("note") or "").strip()[:80],
                "enabled": bool(it.get("enabled", True)),
                "updated_at": str(it.get("updated_at") or ""),
                "updated_by": resolve_display_name(it.get("updated_by"), fallback="管理员"),
            }
        )
    return out


def _save_raw_national_items(items: list[dict[str, Any]]) -> None:
    path = national_recipients_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    save_json(
        path,
        {
            "items": items,
            "updated_at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    clear_directory_cache()


def sanitize_national_recipient_for_ui(item: dict[str, Any]) -> dict[str, Any]:
    """前端展示投影：绝不返回 phone 字段。"""
    return {
        "id": str(item.get("id") or ""),
        "name": resolve_display_name(item.get("name"), open_id=item.get("open_id"), phone=item.get("phone"), fallback="全国收件人"),
        "open_id": str(item.get("open_id") or ""),
        "note": str(item.get("note") or ""),
        "enabled": bool(item.get("enabled", True)),
        "feishu_matched": bool(item.get("open_id") or item.get("phone")),
        "updated_at": str(item.get("updated_at") or ""),
        "updated_by": resolve_display_name(item.get("updated_by"), fallback="管理员"),
    }


def list_national_recipients(*, only_enabled: bool = False, for_ui: bool = False) -> list[dict[str, Any]]:
    items = _load_raw_national_items()
    if only_enabled:
        items = [x for x in items if x.get("enabled", True)]
    if for_ui:
        return [sanitize_national_recipient_for_ui(x) for x in items]
    return items


def upsert_national_recipient(payload: dict[str, Any], *, actor: str = "管理员") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise ValueError("提交的数据格式无效")
    items = _load_raw_national_items()
    target_id = str(payload.get("id") or "").strip()
    raw_name = str(payload.get("name") or "").strip()
    raw_oid = str(payload.get("open_id") or "").strip()
    if raw_oid.startswith("oc_"):
        raise ValueError("全国收件人仅支持个人飞书账号，不能填写群聊标识")
    raw_phone_input = str(payload.get("phone") or "").strip()
    norm_phone = normalize_mobile(raw_phone_input) if raw_phone_input else ""
    if raw_phone_input and not _PHONE_11_RE.fullmatch(norm_phone):
        raise ValueError("手机号格式不正确，请填写 11 位手机号码")

    note = str(payload.get("note") if payload.get("note") is not None else "").strip()[:80]
    clean_actor = resolve_display_name(actor, fallback="管理员")
    now_str = beijing_strftime("%Y-%m-%d %H:%M:%S")

    existing_idx = next((i for i, x in enumerate(items) if x["id"] == target_id), None) if target_id else None
    if existing_idx is not None:
        cur = dict(items[existing_idx])
        eff_oid = raw_oid if raw_oid else cur.get("open_id", "")
        eff_ph = norm_phone if norm_phone else cur.get("phone", "")
        eff_name = raw_name or cur.get("name", "")
        if not eff_name or is_placeholder_or_phone_name(eff_name):
            eff_name = resolve_display_name(eff_name, open_id=eff_oid, phone=eff_ph, fallback="")
        if not eff_name:
            raise ValueError("请填写真实姓名")
        if len(eff_name) > 40:
            raise ValueError("姓名长度不能超过 40 个字符")
        if not eff_oid and eff_ph:
            matched = lookup_staff_member(name=eff_name, phone=eff_ph)
            if matched and matched.get("open_id"):
                eff_oid = matched["open_id"]
        cur.update(
            {
                "name": eff_name,
                "open_id": eff_oid,
                "phone": eff_ph,
                "note": note if "note" in payload else cur.get("note", ""),
                "enabled": bool(payload["enabled"]) if "enabled" in payload else bool(cur.get("enabled", True)),
                "updated_at": now_str,
                "updated_by": clean_actor,
            }
        )
        items[existing_idx] = cur
        _save_raw_national_items(items)
        return sanitize_national_recipient_for_ui(cur), [sanitize_national_recipient_for_ui(x) for x in items]

    # 新增：尝试按目录补全姓名或 open_id
    staff_hit = lookup_staff_member(name=raw_name, open_id=raw_oid, phone=norm_phone)
    eff_oid = raw_oid or (staff_hit.get("open_id") if staff_hit else "")
    eff_ph = norm_phone or (staff_hit.get("phone") if staff_hit else "")
    eff_name = raw_name if (raw_name and not is_placeholder_or_phone_name(raw_name)) else (staff_hit.get("name") if staff_hit else "")

    if not eff_name:
        raise ValueError("请选择或填写收件人真实姓名")
    if len(eff_name) > 40:
        raise ValueError("姓名长度不能超过 40 个字符")
    if not eff_oid and not _PHONE_11_RE.fullmatch(eff_ph):
        # 若目录外人员未匹配到飞书 open_id，可尝试实时调用 HeroClaw / 飞书解析手机号
        raise ValueError("从目录外添加人员时，请提供有效的 11 位手机号码以便匹配企业飞书账号")

    if not eff_oid and _PHONE_11_RE.fullmatch(eff_ph):
        try:
            from nss.feishu_client import resolve_phone_to_open_id

            resolved_oid = resolve_phone_to_open_id(eff_ph)
            if resolved_oid:
                eff_oid = resolved_oid
        except Exception:  # noqa: BLE001
            pass

    # 去重：若已存在同 open_id 或同手机号或同名收件人则平滑更新并启用
    dup_idx = next(
        (
            i
            for i, x in enumerate(items)
            if (eff_oid and x.get("open_id") == eff_oid)
            or (eff_ph and x.get("phone") == eff_ph)
            or (x.get("name") == eff_name and not x.get("open_id") and not x.get("phone"))
        ),
        None,
    )
    if dup_idx is not None:
        cur = dict(items[dup_idx])
        cur.update(
            {
                "name": eff_name,
                "open_id": eff_oid or cur.get("open_id", ""),
                "phone": eff_ph or cur.get("phone", ""),
                "note": note or cur.get("note", ""),
                "enabled": bool(payload.get("enabled", True)),
                "updated_at": now_str,
                "updated_by": clean_actor,
            }
        )
        items[dup_idx] = cur
        _save_raw_national_items(items)
        return sanitize_national_recipient_for_ui(cur), [sanitize_national_recipient_for_ui(x) for x in items]

    created = {
        "id": f"nr_{uuid.uuid4().hex[:8]}",
        "name": eff_name,
        "open_id": eff_oid,
        "phone": eff_ph,
        "note": note,
        "enabled": bool(payload.get("enabled", True)),
        "updated_at": now_str,
        "updated_by": clean_actor,
    }
    items.append(created)
    _save_raw_national_items(items)
    return sanitize_national_recipient_for_ui(created), [sanitize_national_recipient_for_ui(x) for x in items]


def toggle_national_recipient(
    rid: str,
    *,
    enabled: bool | None = None,
    actor: str = "管理员",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    target = str(rid or "").strip()
    items = _load_raw_national_items()
    idx = next((i for i, x in enumerate(items) if x["id"] == target), None)
    if idx is None:
        raise KeyError(f"未找到全国收件人: {target}")
    cur = dict(items[idx])
    cur["enabled"] = (not bool(cur.get("enabled", True))) if enabled is None else bool(enabled)
    cur["updated_at"] = beijing_strftime("%Y-%m-%d %H:%M:%S")
    cur["updated_by"] = resolve_display_name(actor, fallback="管理员")
    items[idx] = cur
    _save_raw_national_items(items)
    return sanitize_national_recipient_for_ui(cur), [sanitize_national_recipient_for_ui(x) for x in items]


def delete_national_recipient(rid: str) -> list[dict[str, Any]]:
    target = str(rid or "").strip()
    items = _load_raw_national_items()
    remaining = [x for x in items if x["id"] != target]
    if len(remaining) == len(items):
        raise KeyError(f"未找到全国收件人: {target}")
    _save_raw_national_items(remaining)
    return [sanitize_national_recipient_for_ui(x) for x in remaining]
