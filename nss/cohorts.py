"""与「门店与用户分群」中台（m-hero-groups）交叉调用客户端与本地缓存兜底。

架构原则：
- 所有用户分群的新建、上传、模板维护统一收归 `m-hero-groups`（默认 http://127.0.0.1:9016，网关路径 /segments/cohorts）。
- NSS 优先调用 `m-hero-groups` 标准接口：
  - GET /api/v1/user-cohorts
  - GET /api/v1/user-cohorts/<cohort_id>
  - GET /api/v1/user-cohorts/<cohort_id>/records
  - POST /api/v1/user-cohorts/default-delivery/import
- 每次成功拉取均更新本地磁盘缓存；中台短暂重启或离线时自动回退至本地缓存与现有 `vehicles.json` / `datasets.json`，保证提醒发送与页面零抖动。
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from nss.datasets import (
    DEFAULT_DATASET_ID,
    get_dataset as get_local_dataset,
    list_datasets as list_local_datasets,
    load_dataset_headers as load_local_dataset_headers,
    load_dataset_vehicles as load_local_dataset_vehicles,
)
from nss.jsonutil import load_json, save_json
from nss.paths import COHORTS_CACHE_PATH, COHORTS_RECORDS_CACHE_DIR, ensure_dirs
from nss.time_utils import beijing_strftime
from nss.vehicles import load_delivery_headers, load_vehicles

logger = logging.getLogger(__name__)

DEFAULT_GROUPS_URL = "http://127.0.0.1:9016"
DEFAULT_COHORT_ID = DEFAULT_DATASET_ID
DEFAULT_MANAGE_PATH = "/segments/cohorts"
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_.-]+")

# 进程内多级内存缓存（按 base_url + 缓存路径隔离，单测不同 tmp_path 天然零串扰）
_MEM_LIST_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}
_MEM_DETAIL_CACHE: dict[tuple[tuple[str, str, str], str], dict[str, Any]] = {}
_MEM_RECORDS_CACHE: dict[tuple[tuple[str, str, str], str], dict[str, Any]] = {}
_MEM_COHORT_VERSIONS: dict[tuple[tuple[str, str, str], str], tuple[str, int]] = {}


def _cache_ttl_seconds() -> float:
    raw = os.environ.get("NSS_COHORTS_CACHE_TTL")
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 30.0


def _cache_scope() -> tuple[str, str, str]:
    return (resolve_groups_base_url(), str(COHORTS_CACHE_PATH), str(COHORTS_RECORDS_CACHE_DIR))


def clear_cohorts_memory_cache() -> None:
    """清空进程内用户分群内存缓存（用于主动刷新或测试验证磁盘回退）。"""
    _MEM_LIST_CACHE.clear()
    _MEM_DETAIL_CACHE.clear()
    _MEM_RECORDS_CACHE.clear()
    _MEM_COHORT_VERSIONS.clear()

try:
    from mhero_auth.core import GATEWAY_HOST
except ImportError:  # pragma: no cover
    GATEWAY_HOST = "sso-after-sales.m-hero.com"


def resolve_groups_base_url(env: dict[str, str] | None = None) -> str:
    e = os.environ if env is None else env
    raw = e.get("MHERO_GROUPS_URL")
    if raw is not None and raw.strip().lower() in ("off", "0", "false", "disabled", "none"):
        return ""
    url = raw.strip() if (raw and raw.strip()) else DEFAULT_GROUPS_URL
    return url.rstrip("/")


def resolve_groups_token(env: dict[str, str] | None = None) -> str:
    e = os.environ if env is None else env
    return str(e.get("MHERO_GROUPS_TOKEN") or e.get("MHERO_AUTH_GROUPS_TOKEN") or "").strip()


def resolve_groups_manage_url(host_header: str = "", target: str = DEFAULT_MANAGE_PATH) -> str:
    """按当前请求 Host 解析「门店与用户分群」管理页地址（兼容公网网关 /segments/cohorts 与本地 :9016）。"""
    clean_target = (target or DEFAULT_MANAGE_PATH).strip()
    if clean_target not in ("/segments/cohorts", "/segments/owners"):
        clean_target = DEFAULT_MANAGE_PATH
    host = (host_header or "").split(",")[0].strip().split("/")[0].split(":")[0].lower()
    if host == GATEWAY_HOST:
        return f"https://{GATEWAY_HOST}{clean_target}"
    base = resolve_groups_base_url() or DEFAULT_GROUPS_URL
    local_sub = "/owners" if clean_target.endswith("/owners") else "/cohorts"
    return f"{base}{local_sub}"


def _should_call_remote(env: dict[str, str] | None = None) -> bool:
    e = os.environ if env is None else env
    explicit = e.get("MHERO_GROUPS_URL")
    if explicit is not None:
        return bool(resolve_groups_base_url(e))
    # 离线 pytest 默认不发起真实网络请求；显式设置 MHERO_GROUPS_URL 时正常走远程调用与 Mock
    if e.get("PYTEST_CURRENT_TEST"):
        return False
    return bool(resolve_groups_base_url(e))


def _request_groups_json(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 4.0,
) -> dict[str, Any]:
    base = resolve_groups_base_url()
    if not base:
        raise RuntimeError("MHERO_GROUPS_URL 未启用")
    url = f"{base}{path}" if path.startswith("/") else f"{base}/{path}"
    headers: dict[str, str] = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    token = resolve_groups_token()
    if token:
        headers["X-MHero-Token"] = token
        headers["Authorization"] = f"Bearer {token}"
    body_bytes: bytes | None = None
    if payload is not None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
            resp_headers = getattr(resp, "headers", None) or {}
            encoding = ""
            if hasattr(resp_headers, "get"):
                encoding = str(resp_headers.get("Content-Encoding") or resp_headers.get("content-encoding") or "").lower()
            if "gzip" in encoding or raw_bytes[:2] == b"\x1f\x8b":
                raw_bytes = gzip.decompress(raw_bytes)
            raw = raw_bytes.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail_bytes = exc.read()
        if detail_bytes[:2] == b"\x1f\x8b":
            try:
                detail_bytes = gzip.decompress(detail_bytes)
            except OSError:
                pass
        detail = detail_bytes.decode("utf-8", errors="replace")
        raise RuntimeError(f"groups API HTTP {exc.code}: {detail[:200]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"groups API unreachable: {exc.reason}") from exc
    parsed = json.loads(raw) if raw.strip() else {}
    if not isinstance(parsed, dict):
        raise ValueError("groups API 返回格式无效")
    return parsed


def _records_cache_file(cohort_id: str) -> Path:
    safe = _SAFE_ID_RE.sub("_", str(cohort_id or DEFAULT_COHORT_ID).strip()) or DEFAULT_COHORT_ID
    return COHORTS_RECORDS_CACHE_DIR / f"{safe}.json"


def _load_cache_doc() -> dict[str, Any]:
    data = load_json(COHORTS_CACHE_PATH, {})
    return data if isinstance(data, dict) else {}


def _save_cache_doc(doc: dict[str, Any]) -> None:
    try:
        ensure_dirs()
        save_json(COHORTS_CACHE_PATH, doc)
    except Exception:  # noqa: BLE001
        pass


def _normalize_cohort_meta(raw: dict[str, Any], *, source: str = "groups_api") -> dict[str, Any]:
    cid = str(raw.get("id") or raw.get("cohort_id") or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID
    is_default = bool(raw.get("is_default") or cid == DEFAULT_COHORT_ID)
    kind = str(raw.get("kind") or ("builtin" if is_default else "custom")).strip() or "custom"
    tpl = raw.get("template") if isinstance(raw.get("template"), dict) else {}
    manage_url = str(raw.get("manage_url") or DEFAULT_MANAGE_PATH).strip() or DEFAULT_MANAGE_PATH
    if not manage_url.startswith("/segments/"):
        manage_url = DEFAULT_MANAGE_PATH
    return {
        "id": cid,
        "name": str(raw.get("name") or cid).strip(),
        "kind": kind,
        "is_default": is_default,
        "description": str(raw.get("description") or "").strip(),
        "record_count": int(raw.get("record_count") if raw.get("record_count") is not None else (raw.get("count") or 0)),
        "fields": list(raw.get("fields") or []),
        "date_fields": list(raw.get("date_fields") or []),
        "delivery_headers": list(raw.get("delivery_headers") or tpl.get("columns") or []),
        "custom_headers": list(raw.get("custom_headers") or tpl.get("columns") or []),
        "dynamic_prefix": str(raw.get("dynamic_prefix") or ("delivery:" if is_default else "custom:")),
        "dynamic_group": str(raw.get("dynamic_group") or ("车辆交付明细" if is_default else f"用户分群·{raw.get('name') or cid}")),
        "template": {
            "columns": list(tpl.get("columns") or raw.get("custom_headers") or raw.get("delivery_headers") or []),
            "column_types": dict(tpl.get("column_types") or {}),
            "date_columns": list(tpl.get("date_columns") or []),
            "default_date_column": str(tpl.get("default_date_column") or ("交付时间" if is_default else "")),
            "vin_column": str(tpl.get("vin_column") or "VIN"),
            "dedupe_mode": str(tpl.get("dedupe_mode") or "vin"),
        },
        "updated_at": str(raw.get("updated_at") or ""),
        "manage_url": manage_url,
        "source": source,
    }


def _local_fallback_cohorts() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ds in list_local_datasets():
        out.append(_normalize_cohort_meta(ds, source="local_fallback"))
    if not any(c["id"] == DEFAULT_COHORT_ID for c in out):
        vehicles = load_vehicles()
        out.insert(
            0,
            _normalize_cohort_meta(
                {
                    "id": DEFAULT_COHORT_ID,
                    "name": "车辆交付明细（默认）",
                    "kind": "builtin",
                    "is_default": True,
                    "record_count": len(vehicles),
                },
                source="local_fallback",
            ),
        )
    return out


def list_user_cohorts(*, prefer_remote: bool = True, force_refresh: bool = False) -> list[dict[str, Any]]:
    """拉取全部可用用户分群列表（内存 TTL 缓存 -> m-hero-groups API -> 本地磁盘缓存兜底）。"""
    scope = _cache_scope()
    ttl = _cache_ttl_seconds()
    now = time.monotonic()

    if prefer_remote and not force_refresh and ttl > 0:
        mem_entry = _MEM_LIST_CACHE.get(scope)
        if mem_entry and (now - float(mem_entry.get("checked_at") or 0.0)) < ttl:
            return list(mem_entry["cohorts"])

    if prefer_remote and _should_call_remote():
        try:
            resp = _request_groups_json("GET", "/api/v1/user-cohorts", timeout=4.0)
            raw_list = resp.get("cohorts") if isinstance(resp.get("cohorts"), list) else []
            if raw_list:
                cohorts = [_normalize_cohort_meta(item, source="groups_api") for item in raw_list if isinstance(item, dict)]
                if cohorts:
                    sig = tuple((c["id"], c["updated_at"], c["record_count"]) for c in cohorts)
                    prev_sig = (_MEM_LIST_CACHE.get(scope) or {}).get("sig")
                    for c in cohorts:
                        _MEM_COHORT_VERSIONS[(scope, c["id"])] = (c["updated_at"], int(c["record_count"]))
                    _MEM_LIST_CACHE[scope] = {"checked_at": now, "sig": sig, "cohorts": cohorts}
                    if sig != prev_sig:
                        cache_doc = _load_cache_doc()
                        old_list = cache_doc.get("cohorts_list") if isinstance(cache_doc.get("cohorts_list"), list) else []
                        old_sig = tuple(
                            (str(x.get("id") or ""), str(x.get("updated_at") or ""), int(x.get("record_count") or 0))
                            for x in old_list
                            if isinstance(x, dict)
                        )
                        if sig != old_sig:
                            cache_doc["cohorts_list"] = cohorts
                            cache_doc["synced_at"] = beijing_strftime("%Y-%m-%d %H:%M:%S")
                            _save_cache_doc(cache_doc)
                    return list(cohorts)
        except (OSError, ValueError, RuntimeError) as exc:
            logger.debug("Fallback to cached cohorts list (%s)", exc)
            mem_entry = _MEM_LIST_CACHE.get(scope)
            if mem_entry and mem_entry.get("cohorts"):
                return list(mem_entry["cohorts"])

    cache_doc = _load_cache_doc()
    cached = cache_doc.get("cohorts_list")
    if isinstance(cached, list) and cached:
        local_by_id = {c["id"]: c for c in _local_fallback_cohorts()}
        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in cached:
            if not isinstance(item, dict):
                continue
            norm = _normalize_cohort_meta(item, source="local_cache")
            if norm["id"] in local_by_id and norm["record_count"] == 0 and local_by_id[norm["id"]]["record_count"] > 0:
                norm["record_count"] = local_by_id[norm["id"]]["record_count"]
            seen.add(norm["id"])
            merged.append(norm)
        for lid, litem in local_by_id.items():
            if lid not in seen:
                merged.append(litem)
        if merged:
            return merged
    return _local_fallback_cohorts()


def cohort_name_map(*, prefer_remote: bool = True) -> dict[str, str]:
    return {c["id"]: c["name"] for c in list_user_cohorts(prefer_remote=prefer_remote)}


def _known_cohort_version(cohort_id: str, *, prefer_remote: bool = True) -> tuple[str, int] | None:
    scope = _cache_scope()
    if prefer_remote and _should_call_remote():
        cohorts = list_user_cohorts(prefer_remote=True)
        for c in cohorts:
            if c["id"] == cohort_id and c.get("source") == "groups_api":
                ver = (str(c.get("updated_at") or ""), int(c.get("record_count") or 0))
                _MEM_COHORT_VERSIONS[(scope, cohort_id)] = ver
                return ver
    return _MEM_COHORT_VERSIONS.get((scope, cohort_id))


def get_user_cohort(cohort_id: str | None, *, prefer_remote: bool = True) -> dict[str, Any] | None:
    """获取单个用户分群元数据与动态字段定义（供规则条件编辑器与校验使用）。"""
    cid = str(cohort_id or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID
    scope = _cache_scope()
    ttl = _cache_ttl_seconds()
    now = time.monotonic()

    mem_det = _MEM_DETAIL_CACHE.get((scope, cid))
    if prefer_remote and mem_det and ttl > 0 and (now - float(mem_det.get("checked_at") or 0.0)) < ttl:
        return mem_det["detail"]

    if prefer_remote and _should_call_remote():
        known_ver = _known_cohort_version(cid, prefer_remote=True)
        if (
            mem_det
            and known_ver
            and known_ver[0]
            and mem_det.get("updated_at") == known_ver[0]
            and int(mem_det["detail"].get("record_count") or 0) == known_ver[1]
        ):
            mem_det["checked_at"] = now
            return mem_det["detail"]
        try:
            resp = _request_groups_json("GET", f"/api/v1/user-cohorts/{urllib.parse.quote(cid, safe='')}", timeout=4.0)
            raw_cohort = resp.get("cohort") if isinstance(resp.get("cohort"), dict) else resp
            if isinstance(raw_cohort, dict) and (raw_cohort.get("id") or raw_cohort.get("name")):
                raw_with_id = {"id": cid, **raw_cohort}
                norm = _normalize_cohort_meta(raw_with_id, source="groups_api")
                prev_up = (mem_det or {}).get("updated_at")
                _MEM_DETAIL_CACHE[(scope, cid)] = {
                    "checked_at": now,
                    "updated_at": norm["updated_at"],
                    "detail": norm,
                }
                if norm["updated_at"] != prev_up or prev_up is None:
                    cache_doc = _load_cache_doc()
                    details = cache_doc.get("details") if isinstance(cache_doc.get("details"), dict) else {}
                    old_det = details.get(cid) if isinstance(details.get(cid), dict) else {}
                    if old_det.get("updated_at") != norm["updated_at"] or not old_det:
                        details[cid] = norm
                        cache_doc["details"] = details
                        _save_cache_doc(cache_doc)
                return norm
        except (OSError, ValueError, RuntimeError) as exc:
            logger.debug("Fallback to local cohort detail for %s (%s)", cid, exc)
            if mem_det and mem_det.get("detail"):
                return mem_det["detail"]

    cache_doc = _load_cache_doc()
    details = cache_doc.get("details") if isinstance(cache_doc.get("details"), dict) else {}
    if cid in details and isinstance(details[cid], dict):
        return _normalize_cohort_meta(details[cid], source="local_cache")

    local_ds = get_local_dataset(cid)
    if local_ds is not None:
        return _normalize_cohort_meta(local_ds, source="local_fallback")

    for item in list_user_cohorts(prefer_remote=False):
        if item["id"] == cid:
            return item
    return None


def _sparse_fields(raw_dict: Any) -> dict[str, Any]:
    if not isinstance(raw_dict, dict) or not raw_dict:
        return {}
    return {
        str(k): v
        for k, v in raw_dict.items()
        if k is not None and v is not None and v != ""
    }


def _normalize_cohort_record(raw: dict[str, Any], cohort_id: str) -> dict[str, Any]:
    vin = str(raw.get("vin") or "").strip().upper()
    rec_key = str(raw.get("record_key") or vin).strip() or vin
    delivery_date = str(raw.get("delivery_date") or "").strip()
    if not delivery_date and raw.get("created_at"):
        cand = str(raw.get("created_at") or "").strip()[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cand):
            delivery_date = cand
    data_type = str(raw.get("data_type") or raw.get("vehicle_type") or "").strip()
    if not data_type and raw.get("is_test_drive") is True:
        data_type = "试驾车"
    store_name = str(raw.get("store") or raw.get("store_name") or "").strip()
    cf = _sparse_fields(raw.get("custom_fields"))
    df = _sparse_fields(raw.get("delivery_fields"))

    # 将内置车主分群扩展属性同步到稀疏字段字典，方便条件筛选与模板引用
    target_ext = cf if (cf or not df) else df
    for extra_key, label in (
        ("vip_level", "VIP等级"),
        ("vip_attr", "VIP属性"),
        ("owner_type", "车主类型"),
    ):
        val = str(raw.get(extra_key) or "").strip()
        if val and label not in target_ext:
            target_ext[label] = val
    if "in_group" in raw and "是否入企微群" not in target_ext:
        target_ext["是否入企微群"] = "是" if raw.get("in_group") else "否"

    # 共享同一稀疏字典引用，避免在内存里把 100+ 列复制两遍
    shared_cf = cf if cf else df
    shared_df = df if df else shared_cf

    return {
        "vin": vin,
        "record_key": rec_key,
        "cohort_id": cohort_id,
        "dataset_id": cohort_id,
        "delivery_date": delivery_date,
        "due_date": str(raw.get("due_date") or "").strip(),
        "store": store_name,
        "store_name": store_name,
        "store_code": str(raw.get("store_code") or "").strip(),
        "delivery_store": str(raw.get("delivery_store") or "").strip(),
        "delivery_store_code": str(raw.get("delivery_store_code") or "").strip(),
        "region": str(raw.get("region") or "").strip(),
        "plate": str(raw.get("plate") or "").strip(),
        "series": str(raw.get("series") or "").strip(),
        "series_name": str(raw.get("series_name") or raw.get("series") or "").strip(),
        "aftersales_series": str(raw.get("aftersales_series") or "").strip(),
        "model": str(raw.get("model") or "").strip(),
        "data_type": data_type,
        "is_test_drive": bool(raw.get("is_test_drive", data_type == "试驾车")),
        "custom_fields": shared_cf,
        "delivery_fields": shared_df,
    }


def _hydrate_cached_records(raw_list: list[Any], cohort_id: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        cf = item.get("custom_fields")
        df = item.get("delivery_fields")
        if isinstance(cf, dict) and df is None:
            out.append({**item, "cohort_id": cohort_id, "dataset_id": cohort_id, "delivery_fields": cf})
        elif isinstance(df, dict) and cf is None:
            out.append({**item, "cohort_id": cohort_id, "dataset_id": cohort_id, "custom_fields": df})
        else:
            out.append(item)
    return out


def _compact_records_for_disk(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """落盘时避免把相同的 custom_fields 与 delivery_fields 重复序列化两份。"""
    compact: list[dict[str, Any]] = []
    for r in records:
        if r.get("custom_fields") is r.get("delivery_fields") or r.get("custom_fields") == r.get("delivery_fields"):
            slim = {k: v for k, v in r.items() if k != "delivery_fields" and v != "" and v != {}}
            slim["vin"] = r.get("vin") or ""
            slim["record_key"] = r.get("record_key") or slim["vin"]
            slim["delivery_date"] = r.get("delivery_date") or ""
            slim["custom_fields"] = _sparse_fields(r.get("custom_fields"))
            compact.append(slim)
        else:
            compact.append(r)
    return compact


def load_cohort_vehicles(cohort_id: str | None = None, *, prefer_remote: bool = True) -> list[dict[str, Any]]:
    """拉取指定用户分群内的车辆/车主记录列表（内存版本缓存 -> 磁盘版本缓存 -> Gzip 远程拉取 -> 本地兜底）。"""
    cid = str(cohort_id or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID
    scope = _cache_scope()
    ttl = _cache_ttl_seconds()
    now = time.monotonic()

    mem_rec = _MEM_RECORDS_CACHE.get((scope, cid))
    if prefer_remote and mem_rec and ttl > 0 and (now - float(mem_rec.get("checked_at") or 0.0)) < ttl:
        return mem_rec["records"]

    cache_file = _records_cache_file(cid)

    if prefer_remote and _should_call_remote():
        remote_ver = _known_cohort_version(cid, prefer_remote=True)
        remote_updated_at = remote_ver[0] if remote_ver else ""
        remote_count = remote_ver[1] if remote_ver else -1

        # 1) 进程内存已有数据且中台分群 updated_at 未变：<1ms 直接复用内存，零 /records 下载、零写盘
        if (
            mem_rec
            and remote_updated_at
            and mem_rec.get("updated_at") == remote_updated_at
            and (remote_count < 0 or len(mem_rec["records"]) == remote_count)
        ):
            mem_rec["checked_at"] = now
            return mem_rec["records"]

        # 2) 进程冷启动时，若本地磁盘缓存记录的 cohort_updated_at 与中台一致，直接读本地磁盘进内存，免除跨进程大报文传输
        if remote_updated_at and cache_file.is_file():
            cache_doc = _load_cache_doc()
            rec_meta = (cache_doc.get("records_meta") or {}).get(cid) if isinstance(cache_doc.get("records_meta"), dict) else None
            if (
                isinstance(rec_meta, dict)
                and rec_meta.get("updated_at") == remote_updated_at
                and (remote_count <= 0 or int(rec_meta.get("count") or 0) == remote_count)
            ):
                disk_doc = load_json(cache_file, {})
                if isinstance(disk_doc, dict) and isinstance(disk_doc.get("records"), list):
                    hydrated = _hydrate_cached_records(disk_doc["records"], cid)
                    if hydrated or remote_count == 0:
                        _MEM_RECORDS_CACHE[(scope, cid)] = {
                            "checked_at": now,
                            "updated_at": remote_updated_at,
                            "records": hydrated,
                        }
                        return hydrated

        # 3) 分群首次加载或 updated_at 发生真实变更：通过 Gzip 拉取并更新内存 + 紧凑磁盘缓存
        try:
            resp = _request_groups_json(
                "GET",
                f"/api/v1/user-cohorts/{urllib.parse.quote(cid, safe='')}/records",
                timeout=12.0,
            )
            raw_records = resp.get("records") if isinstance(resp.get("records"), list) else resp.get("items")
            if isinstance(raw_records, list):
                normalized = [
                    _normalize_cohort_record(item, cid)
                    for item in raw_records
                    if isinstance(item, dict) and (item.get("vin") or item.get("record_key"))
                ]
                eff_updated_at = str(resp.get("updated_at") or remote_updated_at or "")
                # 若默认分群远端尚未导入（空列表）但本地已有历史车辆底表，优先沿用本地底表避免空窗
                if normalized or cid != DEFAULT_COHORT_ID or not load_vehicles():
                    _MEM_RECORDS_CACHE[(scope, cid)] = {
                        "checked_at": now,
                        "updated_at": eff_updated_at,
                        "records": normalized,
                    }
                    try:
                        ensure_dirs()
                        save_json(
                            cache_file,
                            {
                                "cohort_id": cid,
                                "cohort_updated_at": eff_updated_at,
                                "synced_at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
                                "delivery_headers": list(resp.get("delivery_headers") or []),
                                "custom_headers": list(resp.get("custom_headers") or []),
                                "records": _compact_records_for_disk(normalized),
                            },
                        )
                        cache_doc = _load_cache_doc()
                        rm = cache_doc.get("records_meta") if isinstance(cache_doc.get("records_meta"), dict) else {}
                        rm[cid] = {"updated_at": eff_updated_at, "count": len(normalized)}
                        cache_doc["records_meta"] = rm
                        _save_cache_doc(cache_doc)
                    except Exception:  # noqa: BLE001
                        pass
                    return normalized
        except (OSError, ValueError, RuntimeError) as exc:
            logger.debug("Fallback to cached cohort records for %s (%s)", cid, exc)
            if mem_rec and mem_rec.get("records"):
                return mem_rec["records"]

    if cache_file.is_file():
        cached_doc = load_json(cache_file, {})
        if isinstance(cached_doc, dict) and isinstance(cached_doc.get("records"), list):
            cached_recs = _hydrate_cached_records(cached_doc["records"], cid)
            if cached_recs or cid != DEFAULT_COHORT_ID:
                _MEM_RECORDS_CACHE[(scope, cid)] = {
                    "checked_at": now,
                    "updated_at": str(cached_doc.get("cohort_updated_at") or ""),
                    "records": cached_recs,
                }
                return cached_recs

    if cid == DEFAULT_COHORT_ID:
        return load_vehicles()
    return load_local_dataset_vehicles(cid)


def load_cohort_headers(cohort_id: str | None = None, *, prefer_remote: bool = True) -> list[str]:
    cid = str(cohort_id or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID
    detail = get_user_cohort(cid, prefer_remote=prefer_remote)
    if detail:
        cols = list(detail.get("custom_headers") or detail.get("delivery_headers") or (detail.get("template") or {}).get("columns") or [])
        if cols:
            return [str(c).strip() for c in cols if str(c or "").strip()]
    cache_file = _records_cache_file(cid)
    if cache_file.is_file():
        doc = load_json(cache_file, {})
        if isinstance(doc, dict):
            cols = list(doc.get("custom_headers") or doc.get("delivery_headers") or [])
            if cols:
                return [str(c).strip() for c in cols if str(c or "").strip()]
    if cid == DEFAULT_COHORT_ID:
        return load_delivery_headers()
    return load_local_dataset_headers(cid)


def sync_default_delivery_to_groups(
    vehicles: list[dict[str, Any]],
    *,
    delivery_headers: list[str] | None = None,
    source: str = "",
) -> bool:
    """当 NSS 更新默认交付回访底表时，同步推送至 m-hero-groups 中台。"""
    if not _should_call_remote():
        return False
    try:
        resp = _request_groups_json(
            "POST",
            f"/api/v1/user-cohorts/{DEFAULT_COHORT_ID}/import",
            {
                "records": vehicles,
                "delivery_headers": list(delivery_headers or []),
                "source": str(source or "nss-upload"),
            },
            timeout=12.0,
        )
        clear_cohorts_memory_cache()
        return bool(resp.get("ok", True))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Sync default-delivery to m-hero-groups skipped: %s", exc)
        return False
