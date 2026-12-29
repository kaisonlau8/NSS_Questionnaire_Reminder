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

DEFAULT_DMS_REGION_DB = "/home/ubuntu/m-hero-run/data/reportdb/reportdb.sqlite3"
NO_REGION = "无区域"
_HUB_REGION_CACHE: dict[str, Any] = {"sig": None, "regions": None}
_HUB_URL_REGION_CACHE: dict[str, Any] = {"url": "", "ts": 0.0, "regions": None}
_GROUPS_CODE_MAP_CACHE: dict[str, Any] = {"sig": None, "map": {}}
_SQLITE_REGION_CACHE: dict[str, tuple[tuple[int, int], dict[str, str]]] = {}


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


def _load_groups_code_map() -> dict[str, str]:
    """当配置 MHERO_GROUPS_EXPORT_PATH 时，读取旧店/销售店编码 → 110 家标准在网店编码映射（带 mtime 内存缓存）。"""
    raw = os.getenv("MHERO_GROUPS_EXPORT_PATH", "").strip()
    if not raw:
        return {}
    path = Path(raw).expanduser()
    try:
        st = path.stat()
        sig = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    if _GROUPS_CODE_MAP_CACHE["sig"] == sig:
        return _GROUPS_CODE_MAP_CACHE["map"]
    try:
        import json

        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, str] = {}
    mappings = data.get("store_mappings") if isinstance(data, dict) else None
    if isinstance(mappings, dict):
        for rec in mappings.values():
            if not isinstance(rec, dict) or rec.get("status") != "mapped":
                continue
            rc = _norm_code(rec.get("raw_code"))
            tc = _norm_code(rec.get("target_code"))
            if rc and tc and rc != tc and rc not in out:
                out[rc] = tc
    _GROUPS_CODE_MAP_CACHE["sig"] = sig
    _GROUPS_CODE_MAP_CACHE["map"] = out
    return out


def match_store(
    store_name: str,
    stores: list[dict[str, Any]] | None = None,
    store_code: str = "",
) -> dict[str, Any] | None:
    """按店代码匹配；若未直接命中且已接入 m-hero-groups，按旧店映射编码回退至在网门店。"""
    code = _norm_code(store_code)
    if not code:
        return None
    stores = stores if stores is not None else load_stores()
    for store in stores:
        if _norm_code(store.get("code")) == code:
            return store
    mapped_code = _load_groups_code_map().get(code)
    if mapped_code:
        for store in stores:
            if _norm_code(store.get("code")) == mapped_code:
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
    stores = stores if stores is not None else load_stores()
    store = match_store("", stores, str(vehicle.get("store_code") or ""))
    if store is None:
        managers: list[dict[str, Any]] = []
        supervisors: list[dict[str, str]] = []
    else:
        managers = list(store.get("managers") or [])
        supervisors = supervisors_for_store(store)
    if regions is None:
        regions = load_dms_regions(region_db)
    manager_names = "、".join(p.get("name") or "" for p in managers if p.get("name"))
    return {
        **vehicle,
        "matched_store": (store or {}).get("name") or "",
        "region": dms_region(vehicle.get("store_code"), regions),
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
) -> list[dict[str, Any]]:
    """批量 O(N) 匹配：门店字典、旧店编码映射与区域映射均一次性预构建。"""
    if not vehicles:
        return []
    stores = stores if stores is not None else load_stores()
    regions = load_dms_regions(region_db)
    code_map = _load_groups_code_map()

    store_meta_by_code: dict[str, tuple[str, list[dict[str, Any]], list[dict[str, str]], str]] = {}
    for s in stores:
        sc = _norm_code(s.get("code"))
        if not sc or sc in store_meta_by_code:
            continue
        mgrs = list(s.get("managers") or [])
        sups = supervisors_for_store(s)
        mgr_names = "、".join(p.get("name") or "" for p in mgrs if p.get("name"))
        store_meta_by_code[sc] = (str(s.get("name") or ""), mgrs, sups, mgr_names)

    empty_list: list[Any] = []
    out: list[dict[str, Any]] = []
    for vehicle in vehicles:
        raw_code = _norm_code(vehicle.get("store_code"))
        hit = store_meta_by_code.get(raw_code) if raw_code else None
        if hit is None and raw_code and code_map:
            mapped = code_map.get(raw_code)
            if mapped:
                hit = store_meta_by_code.get(mapped)
        reg = (normalize_region(regions.get(raw_code)) or NO_REGION) if raw_code else NO_REGION
        if hit is None:
            out.append(
                {
                    **vehicle,
                    "matched_store": "",
                    "region": reg,
                    "manager_name": "",
                    "managers": list(empty_list),
                    "supervisors": list(empty_list),
                    "match_method": "none",
                    "unmatched": True,
                }
            )
        else:
            m_name, mgrs, sups, mgr_names = hit
            out.append(
                {
                    **vehicle,
                    "matched_store": m_name,
                    "region": reg,
                    "manager_name": mgr_names,
                    "managers": mgrs,
                    "supervisors": sups,
                    "match_method": "code",
                    "unmatched": False,
                }
            )
    return out
