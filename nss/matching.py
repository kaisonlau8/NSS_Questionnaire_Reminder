"""所属门店 ↔ 门店清单：只按 DMS 所属门店编码匹配；区域只从 reportdb 读取。"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

# load_supervisors 仅保留兼容导入，不再用于按名称/区域回退找督导
from nss.bitable import load_stores, load_supervisors

try:
    from mhero_auth import store_groups as _store_groups
except ImportError:  # pragma: no cover - optional shared package outside workspace
    _store_groups = None  # type: ignore[assignment]

_ORIG_SG_RESOLVE = getattr(_store_groups, "resolve_store", None) if _store_groups is not None else None
_ORIG_SG_AVAIL = getattr(_store_groups, "is_available", None) if _store_groups is not None else None

DEFAULT_DMS_REGION_DB = "/home/ubuntu/m-hero-run/data/reportdb/reportdb.sqlite3"
NO_REGION = "无区域"
_HUB_REGION_CACHE: dict[str, Any] = {"sig": None, "regions": None}
_HUB_URL_REGION_CACHE: dict[str, Any] = {"url": "", "ts": 0.0, "regions": None}
_GROUPS_OVERRIDE_CACHE: dict[str, Any] = {"sig": None, "raw": {}, "norm": {}, "code": {}}
_SQLITE_REGION_CACHE: dict[str, tuple[tuple[int, int], dict[str, str]]] = {}


def is_store_groups_active() -> bool:
    """判断「门店关联」实时快照（mhero_auth.store_groups）当前是否启用且可用。

    生产环境默认启用（自动热读 MHERO_GROUPS_EXPORT_PATH 或默认共享 store_groups.json，或回退 HTTP export）；
    离线 pytest 中仅当显式配置了 MHERO_GROUPS_EXPORT_PATH / export URL 或显式打桩 store_groups 时启用，
    确保既有离线隔离单测 100% 平滑降级、不受宿主机共享文件干扰。
    """
    if _store_groups is None:
        return False
    if os.getenv("MHERO_GROUPS_DISABLE", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    if os.getenv("PYTEST_CURRENT_TEST"):
        patched = (
            getattr(_store_groups, "resolve_store", None) is not _ORIG_SG_RESOLVE
            or getattr(_store_groups, "is_available", None) is not _ORIG_SG_AVAIL
        )
        has_export_path = bool(os.getenv("MHERO_GROUPS_EXPORT_PATH", "").strip())
        url_raw = os.getenv("MHERO_GROUPS_URL", "").strip()
        has_export_url = "/api/v1/export" in url_raw
        if not (patched or has_export_path or has_export_url):
            return False
    try:
        return bool(_store_groups.is_available())
    except Exception:  # noqa: BLE001
        return False


def store_groups_signature() -> tuple[str, int, int] | None:
    """返回当前生效的 store_groups 快照签名，供上游缓存（如规则构建器 Schema）即时感知变更。"""
    if not is_store_groups_active() or _store_groups is None:
        return None
    try:
        return _store_groups.snapshot_signature()
    except Exception:  # noqa: BLE001
        return None


def _load_dms_hub_regions() -> dict[str, str] | None:
    """从 DMS 数据中台（MHERO_DMS_DATA_DIR/store_regions.json 或 MHERO_DMS_URL）读取门店区域映射。"""
    import json
    import urllib.request

    data_dir = (os.getenv("MHERO_DMS_DATA_DIR") or "").strip()
    if data_dir:
        f = Path(data_dir).expanduser() / "store_regions.json"
        if f.is_file():
            try:
                st = f.stat()
                sig = (str(f), st.st_mtime_ns, st.st_size)
                if _HUB_REGION_CACHE["sig"] == sig and isinstance(_HUB_REGION_CACHE["regions"], dict):
                    return dict(_HUB_REGION_CACHE["regions"])
                payload = json.loads(f.read_text(encoding="utf-8"))
                raw_map = payload.get("regions") if isinstance(payload, dict) else None
                if isinstance(raw_map, dict) and raw_map:
                    out = {
                        _norm_code(k): normalize_region(v)
                        for k, v in raw_map.items()
                        if _norm_code(k) and normalize_region(v)
                    }
                    if out:
                        _HUB_REGION_CACHE["sig"] = sig
                        _HUB_REGION_CACHE["regions"] = out
                        return dict(out)
            except OSError:
                pass
            except ValueError:
                pass

    hub_url = (os.getenv("MHERO_DMS_URL") or "").strip().rstrip("/")
    if hub_url:
        now = time.monotonic()
        if (
            _HUB_URL_REGION_CACHE["url"] == hub_url
            and isinstance(_HUB_URL_REGION_CACHE["regions"], dict)
            and (now - float(_HUB_URL_REGION_CACHE["ts"] or 0.0)) < 60.0
        ):
            return dict(_HUB_URL_REGION_CACHE["regions"])
        headers = {"Accept": "application/json"}
        tok = (os.getenv("MHERO_DMS_TOKEN") or "").strip()
        if tok:
            headers["X-MHero-Token"] = tok
        try:
            req = urllib.request.Request(f"{hub_url}/api/v1/datasets/store_regions", headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            raw_map = payload.get("regions") if isinstance(payload, dict) else None
            if isinstance(raw_map, dict) and raw_map:
                out = {
                    _norm_code(k): normalize_region(v)
                    for k, v in raw_map.items()
                    if _norm_code(k) and normalize_region(v)
                }
                if out:
                    _HUB_URL_REGION_CACHE["url"] = hub_url
                    _HUB_URL_REGION_CACHE["ts"] = now
                    _HUB_URL_REGION_CACHE["regions"] = out
                    return dict(out)
        except Exception:  # noqa: BLE001
            pass

    return None
_HUAZHONG_ALIASES = frozenset({
    "华中1区", "华中2区", "华中一区", "华中二区",
    "华中1", "华中2", "华中一", "华中二",
})


def _norm_code(value: Any) -> str:
    return str(value or "").strip().upper()


def normalize_region(value: Any) -> str:
    """reportdb 区域展示：旧华中1/华中2（含带区/中文数字）和新华中区都归为「华中」。"""
    text = str(value or "").strip()
    key = "".join(text.split())
    if key in _HUAZHONG_ALIASES or key == "华中区":
        return "华中"
    return text


def _normalize_store_name_key(name: Any) -> str:
    if _store_groups is not None:
        return _store_groups.normalize_store_name(str(name or ""))
    return "".join(str(name or "").split())


def _load_groups_override_index() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """按 store_groups 快照签名缓存显式 store_mappings 索引（支持旧店改映射与 non_store 覆盖）。"""
    if _store_groups is None:
        return {}, {}, {}
    sig = _store_groups.snapshot_signature()
    if sig is not None and _GROUPS_OVERRIDE_CACHE["sig"] == sig:
        return (
            _GROUPS_OVERRIDE_CACHE["raw"],
            _GROUPS_OVERRIDE_CACHE["norm"],
            _GROUPS_OVERRIDE_CACHE["code"],
        )
    snap = _store_groups.load_snapshot()
    mappings = snap.get("store_mappings") if isinstance(snap, dict) else None
    raw_idx: dict[str, dict[str, Any]] = {}
    norm_idx: dict[str, dict[str, Any]] = {}
    code_idx: dict[str, dict[str, Any]] = {}
    if isinstance(mappings, dict):
        for raw_name, rec in mappings.items():
            if not isinstance(rec, dict):
                continue
            rk = str(raw_name or "").strip()
            if rk:
                raw_idx[rk] = rec
                nk = _normalize_store_name_key(rk)
                if nk and nk not in norm_idx:
                    norm_idx[nk] = rec
            rc = _norm_code(rec.get("raw_code"))
            if rc and rc not in code_idx:
                code_idx[rc] = rec
    _GROUPS_OVERRIDE_CACHE["sig"] = sig
    _GROUPS_OVERRIDE_CACHE["raw"] = raw_idx
    _GROUPS_OVERRIDE_CACHE["norm"] = norm_idx
    _GROUPS_OVERRIDE_CACHE["code"] = code_idx
    return raw_idx, norm_idx, code_idx


def _mapping_record_to_resolution(rec: dict[str, Any]) -> dict[str, Any] | None:
    if _store_groups is None:
        return None
    status = str(rec.get("status") or "pending").strip() or "pending"
    if status == "non_store":
        return {"code": "", "name": "", "region": "", "status": "non_store"}
    if status == "mapped":
        tc = str(rec.get("target_code") or "").strip()
        if tc:
            target = _store_groups.resolve_store(tc) or _store_groups.resolve_store(tc.upper())
            if isinstance(target, dict) and target.get("status") == "mapped" and target.get("code"):
                return target
            tname = str(rec.get("target_name") or "").strip()
            treg = _store_groups.normalize_region(rec.get("region"))
            if tname:
                return {"code": tc, "name": tname, "region": treg, "status": "mapped"}
        return {"code": "", "name": "", "region": "", "status": "pending"}
    return {"code": "", "name": "", "region": "", "status": status}


def resolve_store_association(raw_code: Any = "", raw_name: Any = "") -> dict[str, Any] | None:
    """实时查询「门店关联」（mhero_auth.store_groups）解析原始门店编码/名称。

    返回:
      - `{"code", "name", "region", "status": "mapped"}`: 命中在网标准门店或已关联映射；
      - `{"code": "", "name": "", "region": "", "status": "non_store"|"pending"}`: 显式标记为非门店或待分配；
      - `None`: store_groups 未启用或该编码/名称均未在快照中出现。
    """
    if not is_store_groups_active() or _store_groups is None:
        return None

    code_clean = str(raw_code or "").strip()
    code_upper = code_clean.upper()
    name_clean = str(raw_name or "").strip()
    name_norm = _normalize_store_name_key(name_clean) if name_clean else ""

    # 1) 优先检查「门店关联」中显式配置的 store_mappings（支持旧店迁店映射与 non_store 拦截）
    raw_idx, norm_idx, code_idx = _load_groups_override_index()
    explicit_candidates: list[dict[str, Any]] = []
    if code_upper and code_upper in code_idx:
        explicit_candidates.append(code_idx[code_upper])
    if name_clean and name_clean in raw_idx:
        explicit_candidates.append(raw_idx[name_clean])
    elif name_norm and name_norm in norm_idx:
        explicit_candidates.append(norm_idx[name_norm])

    pending_hit: dict[str, Any] | None = None
    for mp in explicit_candidates:
        resolved = _mapping_record_to_resolution(mp)
        if resolved is None:
            continue
        if resolved["status"] in ("mapped", "non_store"):
            return resolved
        if pending_hit is None:
            pending_hit = resolved

    # 2) 按门店编码查询标准门店目录及别名/映射（兼容大小写）
    if code_clean:
        for cand in ([code_clean, code_upper] if code_upper != code_clean else [code_clean]):
            res = _store_groups.resolve_store(cand)
            if isinstance(res, dict):
                st = str(res.get("status") or "")
                if st in ("mapped", "non_store"):
                    return res
                if pending_hit is None:
                    pending_hit = res

    # 3) 按原始门店名称（含旧店名、销售店名、标准店别名、尾缀归一化）查询
    if name_clean:
        res = _store_groups.resolve_store(name_clean)
        if isinstance(res, dict):
            st = str(res.get("status") or "")
            if st in ("mapped", "non_store"):
                return res
            if pending_hit is None:
                pending_hit = res

    return pending_hit


def match_store(
    store_name: str,
    stores: list[dict[str, Any]] | None = None,
    store_code: str = "",
) -> dict[str, Any] | None:
    """匹配在网考核门店：启用 store_groups 时实时解析门店关联映射（编码/名称/别名），离线时严格按店代码匹配。"""
    stores_list = stores if stores is not None else load_stores()
    if is_store_groups_active():
        sg_res = resolve_store_association(store_code, store_name)
        if sg_res is not None:
            if sg_res.get("status") != "mapped" or not sg_res.get("code"):
                return None
            target_code = _norm_code(sg_res["code"])
            target_name = str(sg_res.get("name") or "").strip()
            target_norm = _normalize_store_name_key(target_name)
            base_store: dict[str, Any] | None = None
            for item in stores_list:
                if _norm_code(item.get("code")) == target_code:
                    base_store = item
                    break
            if base_store is None and target_norm:
                for item in stores_list:
                    if _normalize_store_name_key(item.get("name")) == target_norm:
                        base_store = item
                        break
            merged = dict(base_store) if base_store is not None else {"managers": [], "supervisors": [], "aliases": []}
            merged["code"] = str(sg_res["code"])
            if target_name:
                merged["name"] = target_name
            if sg_res.get("region"):
                merged["region"] = str(sg_res["region"])
            return merged

    code = _norm_code(store_code)
    if not code:
        return None
    for store in stores_list:
        if _norm_code(store.get("code")) == code:
            return store
    return None


def supervisors_for_store(
    store: dict[str, Any] | None,
    delivery_store: str = "",
    region: str = "",
) -> list[dict[str, str]]:
    """只返回已匹配门店自身配置的督导，不再按名称/区域查督导表。"""
    people: list[dict[str, str]] = []
    seen: set[str] = set()
    for person in (store or {}).get("supervisors") or []:
        name = str(person.get("name") or "").strip()
        open_id = str(person.get("open_id") or "").strip()
        key = open_id or name
        if not key or key in seen:
            continue
        seen.add(key)
        people.append({"name": name, "open_id": open_id})
    return people


def _region_db_path(db_path: str | Path | None = None) -> Path:
    raw = str(db_path or os.getenv("NSS_DMS_REGION_DB") or DEFAULT_DMS_REGION_DB).strip()
    return Path(raw).expanduser()


def _read_region_rows(path: str) -> dict[str, str]:
    """只读打开 reportdb，读取 stores.code → stores.region（带 mtime 缓存）；失败返回空表。"""
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
        cached = _SQLITE_REGION_CACHE.get(path)
        if cached and cached[0] == sig:
            return dict(cached[1])
    except OSError:
        sig = None
    regions: dict[str, str] = {}
    try:
        conn = sqlite3.connect("file:" + quote(path) + "?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT code, region FROM stores").fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return regions
    for code, region in rows:
        key = _norm_code(code)
        value = normalize_region(region)
        if key and value and key not in regions:
            regions[key] = value
    if sig is not None:
        _SQLITE_REGION_CACHE[path] = (sig, regions)
    return dict(regions)


def load_dms_regions(db_path: str | Path | None = None) -> dict[str, str]:
    """加载 DMS 门店区域映射（默认优先读取 DMS 数据中台，显式指定 db_path 或 NSS_DMS_REGION_DB 时读指定库）。"""
    if db_path is None and not (os.getenv("NSS_DMS_REGION_DB") or "").strip():
        hub_regions = _load_dms_hub_regions()
        if hub_regions is not None:
            return hub_regions
    path = _region_db_path(db_path)
    try:
        if not path.is_file():
            return {}
    except OSError:
        return {}
    return _read_region_rows(str(path.resolve()))


def dms_region(
    store_code: Any,
    regions: dict[str, str] | None = None,
    db_path: str | Path | None = None,
) -> str:
    """按店代码取 DMS 区域；无代码、无记录或区域为空时返回「无区域」。"""
    code = _norm_code(store_code)
    if not code:
        return NO_REGION
    if regions is None:
        regions = load_dms_regions(db_path)
    return normalize_region(regions.get(code)) or NO_REGION


def enrich_vehicle(
    vehicle: dict[str, Any],
    stores: list[dict[str, Any]] | None = None,
    *,
    regions: dict[str, str] | None = None,
    region_db: str | Path | None = None,
) -> dict[str, Any]:
    stores_list = stores if stores is not None else load_stores()
    if regions is None:
        regions = load_dms_regions(region_db)
    raw_name = str(vehicle.get("store") or vehicle.get("store_name") or "")
    raw_code = str(vehicle.get("store_code") or "")

    if is_store_groups_active():
        enriched_batch = enrich_vehicles([vehicle], stores_list, region_db=region_db, _preloaded_regions=regions)
        return enriched_batch[0]

    store = match_store(raw_name, stores_list, raw_code)
    if store is None:
        managers: list[dict[str, Any]] = []
        supervisors: list[dict[str, str]] = []
    else:
        managers = list(store.get("managers") or [])
        supervisors = supervisors_for_store(store)
    manager_names = "、".join(p.get("name") or "" for p in managers if p.get("name"))
    return {
        **vehicle,
        "matched_store": (store or {}).get("name") or "",
        "matched_store_code": _norm_code((store or {}).get("code") or raw_code) if store is not None else "",
        "region": dms_region(raw_code, regions),
        "manager_name": manager_names,
        "managers": managers,
        "supervisors": supervisors,
        "match_method": "code" if store is not None else "none",
        "unmatched": store is None,
    }


def enrich_vehicles(
    vehicles: list[dict[str, Any]],
    stores: list[dict[str, Any]] | None = None,
    *,
    region_db: str | Path | None = None,
    _preloaded_regions: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """批量 O(N) 匹配：实时融合 mhero_auth.store_groups「门店关联」映射、门店联系人与售后区域。"""
    if not vehicles:
        return []
    stores_list = stores if stores is not None else load_stores()
    regions = _preloaded_regions if _preloaded_regions is not None else load_dms_regions(region_db)
    sg_active = is_store_groups_active()

    store_meta_by_code: dict[str, tuple[str, str, list[dict[str, Any]], list[dict[str, str]], str]] = {}
    store_meta_by_norm_name: dict[str, tuple[str, str, str, list[dict[str, Any]], list[dict[str, str]], str]] = {}
    for s in stores_list:
        raw_sc = str(s.get("code") or "").strip()
        sc = _norm_code(raw_sc)
        sname = str(s.get("name") or "").strip()
        sreg = str(s.get("region") or "").strip()
        mgrs = list(s.get("managers") or [])
        sups = supervisors_for_store(s)
        mgr_names = "、".join(p.get("name") or "" for p in mgrs if p.get("name"))
        if sc and sc not in store_meta_by_code:
            store_meta_by_code[sc] = (sname, sreg, mgrs, sups, mgr_names)
        nk = _normalize_store_name_key(sname)
        if nk and nk not in store_meta_by_norm_name:
            store_meta_by_norm_name[nk] = (raw_sc or sc, sname, sreg, mgrs, sups, mgr_names)

    empty_list: list[Any] = []
    out: list[dict[str, Any]] = []
    sg_pair_cache: dict[tuple[str, str], dict[str, Any] | None] = {}

    for vehicle in vehicles:
        raw_code_str = str(vehicle.get("store_code") or "").strip()
        raw_code = _norm_code(raw_code_str)
        raw_name = str(vehicle.get("store") or vehicle.get("store_name") or "").strip()

        if not sg_active:
            hit = store_meta_by_code.get(raw_code) if raw_code else None
            reg = (normalize_region(regions.get(raw_code)) or NO_REGION) if raw_code else NO_REGION
            if hit is None:
                out.append(
                    {
                        **vehicle,
                        "matched_store": "",
                        "matched_store_code": "",
                        "region": reg,
                        "manager_name": "",
                        "managers": list(empty_list),
                        "supervisors": list(empty_list),
                        "match_method": "none",
                        "unmatched": True,
                    }
                )
            else:
                m_name, _sreg, mgrs, sups, mgr_names = hit
                out.append(
                    {
                        **vehicle,
                        "matched_store": m_name,
                        "matched_store_code": raw_code,
                        "region": reg,
                        "manager_name": mgr_names,
                        "managers": mgrs,
                        "supervisors": sups,
                        "match_method": "code",
                        "unmatched": False,
                    }
                )
            continue

        pair_key = (raw_code_str, raw_name)
        if pair_key in sg_pair_cache:
            sg_res = sg_pair_cache[pair_key]
        else:
            sg_res = resolve_store_association(raw_code_str, raw_name)
            sg_pair_cache[pair_key] = sg_res

        # 1) 门店关联显式判定为 non_store（非门店）或 pending（待分配）：绝不误匹配到任何门店
        if sg_res is not None and sg_res.get("status") != "mapped":
            st_flag = str(sg_res.get("status") or "pending")
            reg_unm = (
                NO_REGION
                if st_flag == "non_store"
                else ((normalize_region(regions.get(raw_code)) or NO_REGION) if raw_code else NO_REGION)
            )
            out.append(
                {
                    **vehicle,
                    "matched_store": "",
                    "matched_store_code": "",
                    "region": reg_unm,
                    "manager_name": "",
                    "managers": list(empty_list),
                    "supervisors": list(empty_list),
                    "match_method": "none",
                    "store_mapping_status": st_flag,
                    "unmatched": True,
                }
            )
            continue

        # 2) 门店关联命中标准门店或映射（status == "mapped"）
        if sg_res is not None and sg_res.get("code"):
            canonical_code = str(sg_res["code"]).strip()
            norm_c = _norm_code(canonical_code)
            sg_name = str(sg_res.get("name") or "").strip()
            sg_reg = str(sg_res.get("region") or "").strip()

            hit_c = store_meta_by_code.get(norm_c)
            if hit_c is not None:
                s_name, s_reg, mgrs, sups, mgr_names = hit_c
            else:
                nk = _normalize_store_name_key(sg_name)
                hit_n = store_meta_by_norm_name.get(nk) if nk else None
                if hit_n is not None:
                    _sc, s_name, s_reg, mgrs, sups, mgr_names = hit_n
                else:
                    s_name, s_reg, mgrs, sups, mgr_names = ("", "", list(empty_list), list(empty_list), "")

            final_name = sg_name or s_name
            dms_reg = normalize_region(regions.get(norm_c)) if norm_c else ""
            final_reg = sg_reg or dms_reg or s_reg or NO_REGION
            updated = {
                **vehicle,
                "store": final_name or vehicle.get("store") or "",
                "store_code": canonical_code,
                "matched_store": final_name,
                "matched_store_code": norm_c,
                "region": final_reg,
                "manager_name": mgr_names,
                "managers": mgrs,
                "supervisors": sups,
                "match_method": "code",
                "store_mapping_status": "mapped",
                "unmatched": False,
            }
            if "store_name" in vehicle:
                updated["store_name"] = final_name or vehicle.get("store_name") or ""
            out.append(updated)
            continue

        # 3) 快照未覆盖该编码/名称时，回退至在网门店代码精确匹配
        hit = store_meta_by_code.get(raw_code) if raw_code else None
        reg = (normalize_region(regions.get(raw_code)) or NO_REGION) if raw_code else NO_REGION
        if hit is None:
            out.append(
                {
                    **vehicle,
                    "matched_store": "",
                    "matched_store_code": "",
                    "region": reg,
                    "manager_name": "",
                    "managers": list(empty_list),
                    "supervisors": list(empty_list),
                    "match_method": "none",
                    "unmatched": True,
                }
            )
        else:
            m_name, s_reg, mgrs, sups, mgr_names = hit
            out.append(
                {
                    **vehicle,
                    "matched_store": m_name,
                    "matched_store_code": raw_code,
                    "region": reg if reg != NO_REGION else (s_reg or NO_REGION),
                    "manager_name": mgr_names,
                    "managers": mgrs,
                    "supervisors": sups,
                    "match_method": "code",
                    "unmatched": False,
                }
            )
    return out
