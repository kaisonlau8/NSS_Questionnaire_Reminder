"""多数据集管理、自定义数据表模板识别与按模板导入（客户车辆关系 × 自定义数据表）。

核心约定：
- 每个数据集由 2 份来源按 VIN 关联：① 客户车辆关系（DMS 导出，可新传或复用最近一份）；② 自定义数据表（.xlsx）。
- 默认数据集 `default-delivery` 直接复用 `data/vehicles.json`，与旧版 NSS 90 天提醒、参与调研、周报 100% 兼容。
- 自定义数据集数据文件存放于 `data/datasets/<dataset_id>.json`，元数据与锁定模板存放于 `data/datasets.json`。
- 首次上传自定义数据表自动识别工作表、表头行、VIN 关联列、日期列、业务列类型与敏感列（PII 过滤不落库），确认后固化为模板。
"""

from __future__ import annotations

import copy
import io
import re
import unicodedata
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from nss.jsonutil import load_json, save_json
from nss.paths import (
    DATASETS_DIR,
    DATASETS_INDEX_PATH,
    RELATION_LATEST_PATH,
    UPLOAD_DIR,
    VEHICLES_PATH,
    ensure_dirs,
)
from nss.privacy import mask_field_by_header, sanitize_vehicle_record
from nss.time_utils import beijing_strftime
from nss.vehicles import (
    DELIVERY_SHEET_NAME,
    RELATION_FILE_LABEL,
    _date_changes,
    _format_excel_value,
    _header_map,
    _past_due_unsent,
    _unknown_store_codes,
    due_date_for,
    is_delivery_pii_header,
    load_delivery_headers,
    load_vehicles,
    parse_portal_datetime,
    parse_relation_file,
    save_vehicles,
    vehicles_meta,
)

DEFAULT_DATASET_ID = "default-delivery"
DEFAULT_DATASET_NAME = "车辆交付明细（默认）"
DEFAULT_DATASET_DESC = "客户车辆关系 + 数据门户车辆交付明细（兼容原 NSS 90 天提醒）"

DATASET_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
VIN_VALUE_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
VIN_HEADER_EXACT = frozenset({
    "vin",
    "vin码",
    "vin号",
    "车架号",
    "底盘号",
    "车辆识别代号",
    "车辆识别号",
    "vin_code",
    "vincode",
})
VIN_HEADER_HINT_RE = re.compile(r"(?:^vin|vin码|车架号|底盘号|车辆识别)", re.IGNORECASE)
DATE_HEADER_HINT_RE = re.compile(
    r"(?:时间|日期|到期|交车|交付|开票|结算|进厂|回访|下单|报名|预约|date|time)",
    re.IGNORECASE,
)
CODE_HEADER_HINT_RE = re.compile(r"(?:编码|代码|编号|序号|单号|订单号|工单号|vin|车牌|号|id)", re.IGNORECASE)
RECORD_KEY_HINT_RE = re.compile(
    r"(?:工单号|销售订单号|订单号|单据号|业务单号|任务编号|单号|流水号|order[_\s-]?no|bill[_\s-]?no)",
    re.IGNORECASE,
)
RELATION_HEADER_MARKERS = ("所属门店编码", "所属门店名称")

_DATASET_DOC_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}
_RELATION_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}


def _generate_dataset_id(name: str) -> str:
    ascii_slug = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode("ascii")
    ascii_slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_slug).strip("-").lower()[:28]
    suffix = uuid.uuid4().hex[:6]
    return f"ds-{ascii_slug}-{suffix}" if ascii_slug else f"ds-{suffix}"


def _read_cached_json(path: Path, cache: dict[str, tuple[tuple[int, int], dict[str, Any]]]) -> dict[str, Any]:
    key = str(path)
    try:
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        cache.pop(key, None)
        return {}
    cached = cache.get(key)
    if cached and cached[0] == sig:
        return cached[1]
    data = load_json(path, {})
    if not isinstance(data, dict):
        data = {}
    cache[key] = (sig, data)
    return data


def _dataset_data_path(dataset: dict[str, Any]) -> Path:
    if dataset.get("id") == DEFAULT_DATASET_ID or dataset.get("is_default"):
        return VEHICLES_PATH
    rel = str(dataset.get("data_file") or f"datasets/{dataset['id']}.json")
    path = Path(rel)
    if path.is_absolute():
        return path
    return DATASETS_DIR.parent / rel


# -------------------- 最新客户车辆关系缓存（支持一键复用） --------------------


def save_latest_relation(
    records: dict[str, dict[str, str]],
    *,
    source_name: str,
    duplicates: int = 0,
    upload_file: str = "",
) -> dict[str, Any]:
    ensure_dirs()
    payload = {
        "imported_at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "source": str(source_name or ""),
        "upload_file": str(upload_file or ""),
        "count": len(records),
        "duplicates": int(duplicates or 0),
        "records": records,
    }
    save_json(RELATION_LATEST_PATH, payload)
    _RELATION_CACHE.pop(str(RELATION_LATEST_PATH), None)
    return payload


def load_latest_relation() -> dict[str, Any]:
    data = _read_cached_json(RELATION_LATEST_PATH, _RELATION_CACHE)
    records = data.get("records")
    if isinstance(records, dict) and records:
        return data
    # 兜底：若尚无 relation_latest.json，但 vehicles.json 已有数据，可从现有车辆档案提取一份基础关系映射
    vehicles = load_vehicles()
    if vehicles:
        meta = vehicles_meta()
        fallback: dict[str, dict[str, str]] = {}
        for v in vehicles:
            vin = str(v.get("vin") or "").strip().upper()
            if not vin or vin in fallback:
                continue
            fallback[vin] = {
                "vin": vin,
                "store": str(v.get("store") or ""),
                "store_code": str(v.get("store_code") or ""),
                "delivery_store": str(v.get("delivery_store") or ""),
                "delivery_store_code": str(v.get("delivery_store_code") or ""),
                "plate": str(v.get("plate") or ""),
                "series": str(v.get("series") or ""),
                "series_name": str(v.get("series_name") or ""),
                "model": str(v.get("model") or ""),
                "aftersales_series": str(v.get("aftersales_series") or ""),
                "data_type": str(v.get("data_type") or ""),
            }
        if fallback:
            return {
                "imported_at": meta.get("imported_at") or "",
                "source": meta.get("source") or "现有车辆档案",
                "upload_file": "",
                "count": len(fallback),
                "duplicates": 0,
                "records": fallback,
                "from_fallback": True,
            }
    return {}


def latest_relation_meta() -> dict[str, Any]:
    data = load_latest_relation()
    records = data.get("records") or {}
    return {
        "available": bool(records),
        "source": str(data.get("source") or ""),
        "imported_at": str(data.get("imported_at") or ""),
        "count": int(data.get("count") or len(records)),
        "from_fallback": bool(data.get("from_fallback")),
    }


# -------------------- 单元格类型与表头推断 --------------------


def _is_number_text(value: str) -> bool:
    cleaned = str(value or "").strip().replace(",", "")
    if not cleaned:
        return False
    if len(cleaned) > 1 and cleaned.startswith("0") and not cleaned.startswith("0."):
        return False
    try:
        float(cleaned)
        return True
    except ValueError:
        return False


def _infer_column_type(header: str, samples: list[str]) -> str:
    non_empty = [s for s in samples if s][:300]
    if not non_empty:
        return "date" if DATE_HEADER_HINT_RE.search(header) else "enum"
    date_hits = sum(1 for s in non_empty if parse_portal_datetime(s) is not None)
    if date_hits >= max(1, int(len(non_empty) * 0.7)):
        return "date"
    if not CODE_HEADER_HINT_RE.search(header):
        num_hits = sum(1 for s in non_empty if _is_number_text(s))
        if num_hits >= max(1, int(len(non_empty) * 0.85)):
            return "number"
    return "enum"


def _detect_header_row(rows: list[list[Any]]) -> int:
    """在前 5 行内自动定位最可能的表头行（返回 1-based 行号）。"""
    best_row = 1
    best_score = -1
    limit = min(5, len(rows))
    for i in range(limit):
        cells = [str(c or "").strip() for c in rows[i]]
        non_empty = [c for c in cells if c]
        if not non_empty:
            continue
        unique_str = len(set(non_empty))
        has_vin = any(c.lower() in VIN_HEADER_EXACT or bool(VIN_HEADER_HINT_RE.search(c)) for c in non_empty)
        score = unique_str + (20 if has_vin else 0)
        # 若只有 1 个单元格有文字（典型合并大标题），降权
        if len(non_empty) <= 1:
            score -= 10
        if score > best_score:
            best_score = score
            best_row = i + 1
    return best_row


def _detect_vin_column(headers: list[str], data_rows: list[list[Any]], idx: dict[str, int]) -> str:
    for h in headers:
        if h.strip().lower() in VIN_HEADER_EXACT:
            return h
    for h in headers:
        if VIN_HEADER_HINT_RE.search(h):
            return h
    # 兜底：抽样前 80 行，按 17 位标准 VIN 正则命中率最高的列推荐
    sample_rows = data_rows[:80]
    best_col = ""
    best_hits = 0
    for h in headers:
        ci = idx[h]
        hits = 0
        for row in sample_rows:
            if ci >= len(row):
                continue
            val = str(row[ci] or "").strip().upper()
            if val and VIN_VALUE_RE.fullmatch(val):
                hits += 1
        if hits > best_hits:
            best_hits = hits
            best_col = h
    return best_col if best_hits >= 1 else ""


def _pick_default_date_column(date_columns: list[str]) -> str:
    if not date_columns:
        return ""
    for kw in ("交付时间", "交付日期", "到期日期", "到期时间", "结算时间", "结算日期", "进厂时间", "开票日期"):
        for col in date_columns:
            if kw in col:
                return col
    return date_columns[0]


def _pick_record_key_column(columns: list[str], vin_column: str) -> str:
    for col in columns:
        if col == vin_column:
            continue
        if RECORD_KEY_HINT_RE.search(col):
            return col
    return ""


def _infer_default_date_columns_from_vehicles(headers: list[str], vehicles: list[dict[str, Any]]) -> tuple[list[str], dict[str, str]]:
    sample_vs = vehicles[:200]
    col_types: dict[str, str] = {}
    date_cols: list[str] = []
    for h in headers:
        samples: list[str] = []
        for v in sample_vs:
            df = v.get("delivery_fields") or v.get("custom_fields") or {}
            if isinstance(df, dict):
                val = str(df.get(h) or "").strip()
                if val:
                    samples.append(val)
        ctype = _infer_column_type(h, samples)
        col_types[h] = ctype
        if ctype == "date":
            date_cols.append(h)
    return date_cols, col_types


# -------------------- 数据集注册表（自动兼容默认数据集） --------------------


def _build_default_dataset_entry() -> dict[str, Any]:
    meta = vehicles_meta()
    headers = list(meta.get("delivery_headers") or [])
    vehicles = load_vehicles()
    date_cols, col_types = _infer_default_date_columns_from_vehicles(headers, vehicles)
    if "交付时间" in headers and "交付时间" not in date_cols:
        date_cols.insert(0, "交付时间")
        col_types["交付时间"] = "date"
    now = meta.get("imported_at") or beijing_strftime("%Y-%m-%d %H:%M:%S")
    return {
        "id": DEFAULT_DATASET_ID,
        "name": DEFAULT_DATASET_NAME,
        "description": DEFAULT_DATASET_DESC,
        "is_default": True,
        "data_file": "vehicles.json",
        "created_at": now,
        "updated_at": meta.get("imported_at") or "",
        "relation_source": "",
        "custom_source": meta.get("source") or "",
        "record_count": int(meta.get("count") or len(vehicles)),
        "last_custom_upload": "",
        "last_relation_upload": "",
        "last_stats": {},
        "template": {
            "sheet_name": DELIVERY_SHEET_NAME,
            "header_row": 1,
            "vin_column": "VIN码",
            "default_date_column": "交付时间",
            "date_columns": date_cols,
            "columns": headers,
            "column_types": col_types,
            "skipped_pii_columns": [],
            "dedupe_mode": "vin",
            "record_key_column": "",
            "locked_at": now,
        },
    }


def _sync_default_entry_with_vehicles(entry: dict[str, Any]) -> dict[str, Any]:
    """保持默认数据集元数据与 vehicles.json 同步（兼容旧入口导入）。"""
    meta = vehicles_meta()
    headers = list(meta.get("delivery_headers") or [])
    entry["is_default"] = True
    entry["data_file"] = "vehicles.json"
    entry["record_count"] = int(meta.get("count") or 0)
    if meta.get("imported_at"):
        entry["updated_at"] = meta["imported_at"]
    if meta.get("source") and not entry.get("custom_source"):
        entry["custom_source"] = meta["source"]
    tpl = dict(entry.get("template") or {})
    tpl.setdefault("sheet_name", DELIVERY_SHEET_NAME)
    tpl.setdefault("header_row", 1)
    tpl.setdefault("vin_column", "VIN码")
    tpl.setdefault("default_date_column", "交付时间")
    tpl.setdefault("dedupe_mode", "vin")
    tpl.setdefault("record_key_column", "")
    if headers and headers != (tpl.get("columns") or []):
        vehicles = load_vehicles()
        date_cols, col_types = _infer_default_date_columns_from_vehicles(headers, vehicles)
        if "交付时间" in headers and "交付时间" not in date_cols:
            date_cols.insert(0, "交付时间")
            col_types["交付时间"] = "date"
        tpl["columns"] = headers
        tpl["date_columns"] = date_cols
        tpl["column_types"] = col_types
    entry["template"] = tpl
    return entry


def load_datasets_index() -> dict[str, Any]:
    raw = load_json(DATASETS_INDEX_PATH, {})
    items = raw.get("datasets") if isinstance(raw, dict) else None
    datasets: list[dict[str, Any]] = []
    has_default = False
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            ds = copy.deepcopy(item)
            if ds["id"] == DEFAULT_DATASET_ID:
                ds = _sync_default_entry_with_vehicles(ds)
                has_default = True
            datasets.append(ds)
    if not has_default:
        datasets.insert(0, _build_default_dataset_entry())
    # 默认数据集排第一，其余按更新时间/创建时间倒序
    datasets.sort(key=lambda d: (0 if d.get("is_default") else 1, -(len(d.get("updated_at") or "") > 0), d.get("name") or ""))
    return {
        "version": 1,
        "default_dataset_id": DEFAULT_DATASET_ID,
        "datasets": datasets,
    }


def _save_datasets_index(index: dict[str, Any]) -> dict[str, Any]:
    ensure_dirs()
    save_json(DATASETS_INDEX_PATH, index)
    return index


def list_datasets() -> list[dict[str, Any]]:
    return load_datasets_index()["datasets"]


def get_dataset(dataset_id: str | None) -> dict[str, Any] | None:
    target = str(dataset_id or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    for ds in list_datasets():
        if ds["id"] == target:
            return ds
    return None


def sync_default_dataset_from_vehicles(
    *,
    stats: dict[str, Any] | None = None,
    relation_source: str = "",
    custom_source: str = "",
    relation_upload: str = "",
    custom_upload: str = "",
) -> dict[str, Any]:
    index = load_datasets_index()
    for ds in index["datasets"]:
        if ds["id"] == DEFAULT_DATASET_ID:
            _sync_default_entry_with_vehicles(ds)
            if relation_source:
                ds["relation_source"] = relation_source
            if custom_source:
                ds["custom_source"] = custom_source
            if relation_upload:
                ds["last_relation_upload"] = relation_upload
            if custom_upload:
                ds["last_custom_upload"] = custom_upload
            if stats is not None:
                ds["last_stats"] = stats
                if stats.get("skipped_pii_headers") is not None:
                    ds["template"]["skipped_pii_columns"] = list(stats.get("skipped_pii_headers") or [])
            _save_datasets_index(index)
            return ds
    return _build_default_dataset_entry()


# -------------------- 按数据集读取记录与表头 --------------------


def _load_dataset_doc(dataset_id: str | None) -> dict[str, Any]:
    target = str(dataset_id or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if target == DEFAULT_DATASET_ID:
        return _read_cached_json(VEHICLES_PATH, _DATASET_DOC_CACHE)
    ds = get_dataset(target)
    if ds is None:
        return {}
    path = _dataset_data_path(ds)
    return _read_cached_json(path, _DATASET_DOC_CACHE)


def load_dataset_vehicles(dataset_id: str | None = None) -> list[dict[str, Any]]:
    target = str(dataset_id or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if target == DEFAULT_DATASET_ID:
        return load_vehicles()
    doc = _load_dataset_doc(target)
    records = doc.get("vehicles") or doc.get("records") or []
    if not isinstance(records, list):
        return []
    return [sanitize_vehicle_record(r) for r in records if isinstance(r, dict)]


def load_dataset_headers(dataset_id: str | None = None) -> list[str]:
    target = str(dataset_id or DEFAULT_DATASET_ID).strip() or DEFAULT_DATASET_ID
    if target == DEFAULT_DATASET_ID:
        return load_delivery_headers()
    ds = get_dataset(target)
    if ds:
        cols = list((ds.get("template") or {}).get("columns") or [])
        if cols:
            return cols
    doc = _load_dataset_doc(target)
    headers = doc.get("custom_headers") or doc.get("delivery_headers") or []
    return [str(h).strip() for h in headers if str(h or "").strip()]


def load_dataset_date_columns(dataset_id: str | None = None) -> list[str]:
    ds = get_dataset(dataset_id)
    if not ds:
        return []
    return list((ds.get("template") or {}).get("date_columns") or [])


# -------------------- 自定义 Excel 解析与模板预检 --------------------


def _read_excel_sheet(path: Path, sheet_name: str | None = None) -> tuple[list[str], str, list[list[Any]]]:
    wb = load_workbook(path, data_only=True)
    try:
        sheet_names = [str(ws.title) for ws in wb.worksheets]
        if not sheet_names:
            raise ValueError("Excel 中没有工作表")
        chosen = None
        if sheet_name:
            for ws in wb.worksheets:
                if str(ws.title) == sheet_name:
                    chosen = ws
                    break
        if chosen is None:
            # 优先挑首个有非空行的工作表
            for ws in wb.worksheets:
                peek = list(ws.iter_rows(min_row=1, max_row=3, values_only=True))
                if any(any(str(c or "").strip() for c in r) for r in peek):
                    chosen = ws
                    break
            chosen = chosen or wb.active
        rows = [list(r) for r in chosen.iter_rows(values_only=True)]
        return sheet_names, str(chosen.title), rows
    finally:
        wb.close()


def inspect_custom_excel(
    path: Path,
    *,
    sheet_name: str | None = None,
    header_row: int | None = None,
    vin_column: str | None = None,
) -> dict[str, Any]:
    """扫描自定义 .xlsx：识别 Sheet、表头行、VIN 列、日期列、业务列类型、PII 敏感列与样例行。"""
    sheet_names, selected_sheet, rows = _read_excel_sheet(Path(path), sheet_name=sheet_name)
    if not rows:
        raise ValueError("自定义数据表 Excel 为空")
    h_row = int(header_row) if header_row and int(header_row) >= 1 else _detect_header_row(rows)
    if h_row > len(rows):
        raise ValueError(f"表头行号 {h_row} 超出表格总行数 {len(rows)}")

    idx = _header_map(rows[h_row - 1])
    if not idx:
        raise ValueError("未识别到有效表头列，请检查 Excel 第一行是否为列名")
    if all(m in idx for m in RELATION_HEADER_MARKERS) and "客户车辆关系" in selected_sheet:
        raise ValueError(
            f"自定义数据表疑似放反：检测到「{RELATION_FILE_LABEL}」表头（所属门店编码/所属门店名称），请把两份文件放到正确位置。"
        )

    all_headers = list(idx.keys())
    kept_columns: list[str] = []
    skipped_pii: list[str] = []
    for h in all_headers:
        if is_delivery_pii_header(h):
            skipped_pii.append(h)
        else:
            kept_columns.append(h)

    data_rows = [
        r for r in rows[h_row:]
        if r and any(str(c or "").strip() for c in r)
    ]

    detected_vin = (vin_column or "").strip()
    if detected_vin and detected_vin not in idx:
        detected_vin = ""
    if not detected_vin:
        detected_vin = _detect_vin_column(all_headers, data_rows, idx)

    # 抽样推断每列类型与日期列
    sample_slice = data_rows[:300]
    column_types: dict[str, str] = {}
    date_columns: list[str] = []
    for h in kept_columns:
        ci = idx[h]
        vals = [
            mask_field_by_header(h, _format_excel_value(r[ci] if ci < len(r) else None))
            for r in sample_slice
        ]
        ctype = _infer_column_type(h, vals)
        column_types[h] = ctype
        if ctype == "date":
            date_columns.append(h)

    rec_date = _pick_default_date_column(date_columns)
    rec_key = _pick_record_key_column(kept_columns, detected_vin)

    # 统计 VIN 唯一数与重复数
    unique_vins: set[str] = set()
    dup_vins = 0
    empty_vin_rows = 0
    if detected_vin and detected_vin in idx:
        vi = idx[detected_vin]
        for r in data_rows:
            v = str(r[vi] if vi < len(r) else "" or "").strip().upper()
            if not v:
                empty_vin_rows += 1
                continue
            if v in unique_vins:
                dup_vins += 1
            else:
                unique_vins.add(v)

    sample_rows: list[dict[str, str]] = []
    preview_cols = kept_columns[:8]
    for r in data_rows[:3]:
        row_obj: dict[str, str] = {}
        for h in preview_cols:
            ci = idx[h]
            row_obj[h] = mask_field_by_header(h, _format_excel_value(r[ci] if ci < len(r) else None))
        sample_rows.append(row_obj)

    return {
        "sheet_names": sheet_names,
        "selected_sheet": selected_sheet,
        "header_row": h_row,
        "total_rows": len(data_rows),
        "all_headers": all_headers,
        "columns": kept_columns,
        "skipped_pii_columns": skipped_pii,
        "column_types": column_types,
        "date_columns": date_columns,
        "recommended_vin_column": detected_vin,
        "recommended_date_column": rec_date,
        "recommended_record_key_column": rec_key,
        "unique_vin_count": len(unique_vins),
        "duplicate_vin_count": dup_vins,
        "empty_vin_rows": empty_vin_rows,
        "sample_columns": preview_cols,
        "sample_rows": sample_rows,
    }


def _resolve_relation_records(
    relation_path: Path | None,
    *,
    reuse_relation: bool = False,
) -> tuple[dict[str, dict[str, str]], int, str]:
    if relation_path is not None:
        parsed = parse_relation_file(Path(relation_path))
        return parsed["records"], int(parsed.get("duplicates") or 0), Path(relation_path).name
    if reuse_relation:
        cached = load_latest_relation()
        recs = cached.get("records") or {}
        if not recs:
            raise ValueError("尚无可复用的「客户车辆关系」，请先上传一份客户车辆关系 Excel 文件")
        return recs, int(cached.get("duplicates") or 0), str(cached.get("source") or "最近一次客户车辆关系")
    raise ValueError("请上传「① 客户车辆关系（DMS 导出数据）」或勾选复用最近一次文件")


def _extract_custom_records(
    custom_path: Path,
    *,
    template: dict[str, Any],
    allowed_columns: list[str] | None = None,
) -> dict[str, Any]:
    """按模板解析自定义数据表，返回标准化行、缺失列、新增列与统计信息。"""
    sheet_name = str(template.get("sheet_name") or "").strip() or None
    h_row = int(template.get("header_row") or 1)
    vin_col = str(template.get("vin_column") or "").strip()
    date_col = str(template.get("default_date_column") or "").strip()
    dedupe_mode = "multi" if str(template.get("dedupe_mode") or "vin") == "multi" else "vin"
    key_col = str(template.get("record_key_column") or "").strip()

    sheet_names, selected_sheet, rows = _read_excel_sheet(Path(custom_path), sheet_name=sheet_name)
    if not rows:
        raise ValueError("自定义数据表 Excel 为空")
    if h_row > len(rows):
        h_row = _detect_header_row(rows)
    idx = _header_map(rows[h_row - 1])
    if all(m in idx for m in RELATION_HEADER_MARKERS) and vin_col not in idx:
        raise ValueError(
            f"两个文件可能放反了：自定义数据表里检测到「{RELATION_FILE_LABEL}」列（所属门店编码/所属门店名称），"
            f"且缺少模板 VIN 列「{vin_col}」。"
        )
    if not vin_col or vin_col not in idx:
        raise ValueError(
            f"自定义数据表缺少模板 VIN 关联列「{vin_col or '未配置'}」，可能上传了错误的数据表。当前表头: {list(idx)[:20]}"
        )
    if date_col and date_col not in idx:
        raise ValueError(
            f"自定义数据表缺少模板主日期列「{date_col}」。当前表头: {list(idx)[:20]}"
        )

    file_kept_headers: list[str] = []
    skipped_pii: list[str] = []
    for h in idx:
        if is_delivery_pii_header(h):
            skipped_pii.append(h)
        else:
            file_kept_headers.append(h)

    tpl_cols = list(allowed_columns if allowed_columns is not None else (template.get("columns") or file_kept_headers))
    tpl_col_set = set(tpl_cols)
    file_col_set = set(file_kept_headers)

    missing_columns = [c for c in tpl_cols if c not in file_col_set]
    new_columns = [c for c in file_kept_headers if c not in tpl_col_set]
    active_columns = [c for c in tpl_cols if c in file_col_set]

    data_rows = [
        r for r in rows[h_row:]
        if r and any(str(c or "").strip() for c in r)
    ]

    vi = idx[vin_col]
    di = idx[date_col] if date_col and date_col in idx else None
    ki = idx[key_col] if key_col and key_col in idx else None

    parsed_rows: list[dict[str, Any]] = []
    seen_vins: set[str] = set()
    seen_record_keys: set[str] = set()
    vin_seq: dict[str, int] = {}
    duplicates = 0
    skipped_no_date = 0
    empty_vin = 0

    for row in data_rows:
        vin = str(row[vi] if vi < len(row) else "" or "").strip().upper()
        if not vin:
            empty_vin += 1
            continue
        parsed_day: date | None = None
        if di is not None:
            parsed_day = parse_portal_datetime(row[di] if di < len(row) else None)
            if parsed_day is None:
                skipped_no_date += 1
                continue
        if dedupe_mode == "vin":
            if vin in seen_vins:
                duplicates += 1
                continue
            seen_vins.add(vin)
            record_key = vin
        else:
            vin_seq[vin] = vin_seq.get(vin, 0) + 1
            raw_k = _format_excel_value(row[ki] if (ki is not None and ki < len(row)) else None) if ki is not None else ""
            candidate_key = f"{vin}#{raw_k}" if raw_k else f"{vin}#{vin_seq[vin]}"
            if candidate_key in seen_record_keys:
                candidate_key = f"{candidate_key}#{vin_seq[vin]}"
            seen_record_keys.add(candidate_key)
            record_key = candidate_key

        row_fields: dict[str, str] = {}
        for col in active_columns:
            ci = idx[col]
            raw_val = row[ci] if ci < len(row) else None
            formatted = mask_field_by_header(col, _format_excel_value(raw_val))
            if formatted:
                row_fields[col] = formatted

        parsed_rows.append(
            {
                "vin": vin,
                "record_key": record_key,
                "date": parsed_day,
                "fields": row_fields,
            }
        )

    # 推断新增列类型，便于后续一键追加模板
    sample_slice = data_rows[:200]
    new_column_types: dict[str, str] = {}
    new_date_columns: list[str] = []
    for col in new_columns:
        ci = idx[col]
        vals = [_format_excel_value(r[ci] if ci < len(r) else None) for r in sample_slice]
        ctype = _infer_column_type(col, vals)
        new_column_types[col] = ctype
        if ctype == "date":
            new_date_columns.append(col)

    return {
        "selected_sheet": selected_sheet,
        "sheet_names": sheet_names,
        "rows": parsed_rows,
        "active_columns": active_columns,
        "missing_columns": missing_columns,
        "new_columns": new_columns,
        "new_column_types": new_column_types,
        "new_date_columns": new_date_columns,
        "skipped_pii_columns": skipped_pii,
        "duplicates": duplicates,
        "skipped_no_date": skipped_no_date,
        "empty_vin": empty_vin,
        "total_custom_rows": len(data_rows),
    }


def _merge_relation_and_custom(
    relation_records: dict[str, dict[str, str]],
    custom_parsed: dict[str, Any],
    *,
    dataset_id: str,
    offset_days: int,
    is_default: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    custom_vins: set[str] = set()
    matched_vins: set[str] = set()

    for row in custom_parsed["rows"]:
        vin = row["vin"]
        custom_vins.add(vin)
        rel = relation_records.get(vin)
        if rel is None:
            continue
        matched_vins.add(vin)
        day: date | None = row.get("date")
        delivery_iso = day.isoformat() if day else ""
        due_iso = due_date_for(day, offset_days).isoformat() if day else ""
        fields = dict(row.get("fields") or {})
        item: dict[str, Any] = {
            "vin": vin,
            "record_key": row.get("record_key") or vin,
            "dataset_id": dataset_id,
            "delivery_date": delivery_iso,
            "due_date": due_iso,
            "store": rel["store"],
            "store_code": rel["store_code"],
            "delivery_store": rel["delivery_store"],
            "delivery_store_code": rel["delivery_store_code"],
            "plate": rel["plate"],
            "series": rel["series"],
            "series_name": rel["series_name"],
            "model": rel["model"],
            "aftersales_series": rel["aftersales_series"],
            "data_type": rel["data_type"],
            "custom_fields": fields,
        }
        if is_default:
            item["delivery_fields"] = fields
        merged.append(item)

    only_in_relation = len(relation_records.keys() - custom_vins)
    only_in_custom = len(custom_vins - relation_records.keys())
    stats = {
        "relation_total": len(relation_records),
        "custom_total": len(custom_parsed["rows"]),
        "delivery_total": len(custom_parsed["rows"]),
        "matched": len(merged),
        "matched_unique_vins": len(matched_vins),
        "only_in_relation": only_in_relation,
        "only_in_custom": only_in_custom,
        "only_in_delivery": only_in_custom,
        "duplicates": int(custom_parsed.get("duplicates") or 0),
        "skipped_no_date": int(custom_parsed.get("skipped_no_date") or 0),
        "custom_headers": list(custom_parsed.get("active_columns") or []),
        "delivery_headers": list(custom_parsed.get("active_columns") or []),
        "skipped_pii_headers": list(custom_parsed.get("skipped_pii_columns") or []),
        "missing_columns": list(custom_parsed.get("missing_columns") or []),
        "new_columns": list(custom_parsed.get("new_columns") or []),
        "unknown_store_codes": {"count": 0, "examples": []},
        "date_changed": {"count": 0, "examples": []},
        "past_due_unsent": {"count": 0, "examples": []},
    }
    return merged, stats


def _referenced_columns_for_dataset(dataset_id: str) -> dict[str, list[str]]:
    """收集当前所有绑定该数据集的规则所引用的自定义列名 -> [规则名称, ...]。"""
    from nss.rules import DELIVERY_FIELD_PREFIX, CUSTOM_FIELD_PREFIX, effective_rules
    from nss.settings import load_settings

    refs: dict[str, list[str]] = {}
    for rule in effective_rules(load_settings()):
        if (rule.get("dataset_id") or DEFAULT_DATASET_ID) != dataset_id:
            continue
        rname = str(rule.get("name") or rule.get("id") or "未命名规则")

        def _record(field_key: str) -> None:
            for pfx in (CUSTOM_FIELD_PREFIX, DELIVERY_FIELD_PREFIX):
                if isinstance(field_key, str) and field_key.startswith(pfx):
                    col = field_key[len(pfx):].strip()
                    if col:
                        refs.setdefault(col, [])
                        if rname not in refs[col]:
                            refs[col].append(rname)

        trig = rule.get("trigger") or {}
        _record(str(trig.get("date_field") or ""))
        for cond in rule.get("conditions") or []:
            _record(str(cond.get("field") or ""))
        for grp in rule.get("condition_groups") or []:
            for cond in grp.get("conditions") or []:
                _record(str(cond.get("field") or ""))
    return refs


# -------------------- 业务入口：预检 / 创建 / 导入 / 扩展模板 / 删除 / 导出模板 --------------------


def inspect_dataset_upload(
    *,
    custom_path: Path,
    relation_path: Path | None = None,
    reuse_relation: bool = False,
    sheet_name: str | None = None,
    header_row: int | None = None,
    vin_column: str | None = None,
    default_date_column: str | None = None,
    dedupe_mode: str = "vin",
    record_key_column: str | None = None,
) -> dict[str, Any]:
    """新建数据集第 1 步预检：解析自定义数据表模板，并试算与客户车辆关系的按 VIN 匹配结果（不落库）。"""
    info = inspect_custom_excel(
        Path(custom_path),
        sheet_name=sheet_name,
        header_row=header_row,
        vin_column=vin_column,
    )
    use_vin = (vin_column or "").strip() or info["recommended_vin_column"]
    use_date = (default_date_column if default_date_column is not None else info["recommended_date_column"]).strip()
    if use_date and use_date not in info["all_headers"]:
        use_date = info["recommended_date_column"]

    relation_records, rel_dups, rel_source = _resolve_relation_records(
        relation_path, reuse_relation=reuse_relation
    )

    match_preview: dict[str, Any] = {
        "ready": False,
        "relation_source": rel_source,
        "relation_total": len(relation_records),
        "matched": 0,
        "matched_unique_vins": 0,
        "only_in_relation": len(relation_records),
        "only_in_custom": 0,
        "duplicates": 0,
        "skipped_no_date": 0,
    }
    if use_vin and use_vin in info["all_headers"]:
        preview_tpl = {
            "sheet_name": info["selected_sheet"],
            "header_row": info["header_row"],
            "vin_column": use_vin,
            "default_date_column": use_date,
            "columns": info["columns"],
            "dedupe_mode": "multi" if dedupe_mode == "multi" else "vin",
            "record_key_column": (record_key_column or "").strip(),
        }
        parsed = _extract_custom_records(Path(custom_path), template=preview_tpl, allowed_columns=info["columns"])
        _, stats = _merge_relation_and_custom(
            relation_records,
            parsed,
            dataset_id="__preview__",
            offset_days=0,
        )
        match_preview = {
            "ready": True,
            "relation_source": rel_source,
            "relation_total": len(relation_records),
            "custom_total": stats["custom_total"],
            "matched": stats["matched"],
            "matched_unique_vins": stats["matched_unique_vins"],
            "only_in_relation": stats["only_in_relation"],
            "only_in_custom": stats["only_in_custom"],
            "duplicates": stats["duplicates"] + rel_dups,
            "skipped_no_date": stats["skipped_no_date"],
        }

    return {
        **info,
        "selected_vin_column": use_vin,
        "selected_date_column": use_date,
        "match_preview": match_preview,
    }


def create_dataset(
    *,
    name: str,
    description: str = "",
    custom_path: Path,
    custom_display_name: str = "",
    relation_path: Path | None = None,
    relation_display_name: str = "",
    reuse_relation: bool = False,
    sheet_name: str | None = None,
    header_row: int | None = None,
    vin_column: str | None = None,
    default_date_column: str | None = None,
    dedupe_mode: str = "vin",
    record_key_column: str = "",
) -> dict[str, Any]:
    """创建新数据集、锁定首次上传模板并导入首批数据。"""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("数据集名称不能为空")
    if len(clean_name) > 80:
        raise ValueError("数据集名称不能超过 80 个字符")

    info = inspect_custom_excel(
        Path(custom_path),
        sheet_name=sheet_name,
        header_row=header_row,
        vin_column=vin_column,
    )
    use_vin = (vin_column or "").strip() or info["recommended_vin_column"]
    if not use_vin or use_vin not in info["all_headers"]:
        raise ValueError("未能自动识别 VIN 关联列，请在模板确认中手动指定 VIN 列")
    use_date = (default_date_column if default_date_column is not None else info["recommended_date_column"]).strip()
    if use_date and use_date not in info["all_headers"]:
        raise ValueError(f"指定的主日期列「{use_date}」不存在于当前表格中")

    mode = "multi" if str(dedupe_mode or "vin") == "multi" else "vin"
    clean_key_col = str(record_key_column or "").strip()
    if clean_key_col and clean_key_col not in info["all_headers"]:
        raise ValueError(f"指定的唯一单号列「{clean_key_col}」不存在于当前表格中")

    date_cols = list(info["date_columns"])
    col_types = dict(info["column_types"])
    if use_date and use_date not in date_cols:
        date_cols.insert(0, use_date)
        col_types[use_date] = "date"

    relation_records, rel_dups, rel_source = _resolve_relation_records(
        relation_path, reuse_relation=reuse_relation
    )
    if relation_path is not None:
        save_latest_relation(
            relation_records,
            source_name=relation_display_name or Path(relation_path).name,
            duplicates=rel_dups,
            upload_file=Path(relation_path).name,
        )

    index = load_datasets_index()
    existing_ids = {d["id"] for d in index["datasets"]}
    ds_id = _generate_dataset_id(clean_name)
    while ds_id in existing_ids:
        ds_id = _generate_dataset_id(clean_name)

    now = beijing_strftime("%Y-%m-%d %H:%M:%S")
    template = {
        "sheet_name": info["selected_sheet"],
        "header_row": info["header_row"],
        "vin_column": use_vin,
        "default_date_column": use_date,
        "date_columns": date_cols,
        "columns": list(info["columns"]),
        "column_types": col_types,
        "skipped_pii_columns": list(info["skipped_pii_columns"]),
        "dedupe_mode": mode,
        "record_key_column": clean_key_col if mode == "multi" else "",
        "locked_at": now,
    }

    parsed = _extract_custom_records(Path(custom_path), template=template, allowed_columns=template["columns"])
    from nss.settings import load_settings
    offset_days = int(load_settings().get("offset_days", 89))
    merged, stats = _merge_relation_and_custom(
        relation_records,
        parsed,
        dataset_id=ds_id,
        offset_days=offset_days,
        is_default=False,
    )
    stats["duplicates"] += rel_dups
    stats["unknown_store_codes"] = _unknown_store_codes(merged)
    stats["date_changed"] = {"count": 0, "examples": []}
    stats["past_due_unsent"] = {"count": 0, "examples": []}

    rel_label = relation_display_name or rel_source
    custom_label = custom_display_name or Path(custom_path).name
    source_str = f"relation={rel_label} | custom={custom_label}"

    ensure_dirs()
    data_rel = f"datasets/{ds_id}.json"
    data_path = DATASETS_DIR / f"{ds_id}.json"
    doc_payload = {
        "dataset_id": ds_id,
        "imported_at": now,
        "source": source_str,
        "count": len(merged),
        "custom_headers": list(template["columns"]),
        "vehicles": merged,
    }
    save_json(data_path, doc_payload)
    _DATASET_DOC_CACHE.pop(str(data_path), None)

    ds_entry = {
        "id": ds_id,
        "name": clean_name,
        "description": str(description or "").strip()[:240],
        "is_default": False,
        "data_file": data_rel,
        "created_at": now,
        "updated_at": now,
        "relation_source": rel_label,
        "custom_source": custom_label,
        "record_count": len(merged),
        "last_custom_upload": Path(custom_path).name,
        "last_relation_upload": Path(relation_path).name if relation_path is not None else "",
        "last_stats": stats,
        "template": template,
    }
    index["datasets"].append(ds_entry)
    _save_datasets_index(index)
    return {"dataset": ds_entry, "stats": stats}


def import_into_dataset(
    dataset_id: str,
    *,
    custom_path: Path,
    custom_display_name: str = "",
    relation_path: Path | None = None,
    relation_display_name: str = "",
    reuse_relation: bool = False,
    expand_template: bool = False,
) -> dict[str, Any]:
    """按已锁定模板向指定数据集导入新数据。支持复用最近客户车辆关系与一键追加新列。"""
    index = load_datasets_index()
    ds = next((d for d in index["datasets"] if d["id"] == dataset_id), None)
    if ds is None:
        raise KeyError(f"未找到数据集: {dataset_id}")

    is_default = bool(ds.get("is_default") or ds["id"] == DEFAULT_DATASET_ID)
    template = copy.deepcopy(ds.get("template") or {})
    # 默认数据集尚未锁定 columns 时（例如全新空库），首次导入自动锁定
    initial_unlock = is_default and not (template.get("columns") or [])

    relation_records, rel_dups, rel_source = _resolve_relation_records(
        relation_path, reuse_relation=reuse_relation
    )
    if relation_path is not None:
        save_latest_relation(
            relation_records,
            source_name=relation_display_name or Path(relation_path).name,
            duplicates=rel_dups,
            upload_file=Path(relation_path).name,
        )

    allowed_cols = None if initial_unlock else list(template.get("columns") or [])
    parsed = _extract_custom_records(Path(custom_path), template=template, allowed_columns=allowed_cols)

    # 校验规则引用的列是否缺失
    refs = _referenced_columns_for_dataset(dataset_id)
    missing_ref_msgs = [
        f"「{col}」（被规则 {', '.join(rnames)} 引用）"
        for col, rnames in refs.items()
        if col in parsed["missing_columns"]
    ]
    if missing_ref_msgs:
        raise ValueError("导入已拦截：上传表格缺少正在被提醒规则使用的列：" + "；".join(missing_ref_msgs))

    expanded_cols: list[str] = []
    if initial_unlock:
        template["columns"] = list(parsed["active_columns"])
        info = inspect_custom_excel(Path(custom_path), sheet_name=template.get("sheet_name"))
        template["date_columns"] = list(info["date_columns"])
        template["column_types"] = dict(info["column_types"])
        template["skipped_pii_columns"] = list(parsed["skipped_pii_columns"])
        template["locked_at"] = beijing_strftime("%Y-%m-%d %H:%M:%S")
    elif expand_template and parsed["new_columns"]:
        expanded_cols = list(parsed["new_columns"])
        updated_cols = list(template.get("columns") or []) + expanded_cols
        template["columns"] = updated_cols
        col_types = dict(template.get("column_types") or {})
        col_types.update(parsed.get("new_column_types") or {})
        template["column_types"] = col_types
        date_cols = list(template.get("date_columns") or [])
        for dc in parsed.get("new_date_columns") or []:
            if dc not in date_cols:
                date_cols.append(dc)
        template["date_columns"] = date_cols
        # 重新按扩展后的列提取一次，使新列立刻落库
        parsed = _extract_custom_records(Path(custom_path), template=template, allowed_columns=updated_cols)

    from nss.settings import load_settings
    offset_days = int(load_settings().get("offset_days", 89))
    previous = load_dataset_vehicles(dataset_id)
    merged, stats = _merge_relation_and_custom(
        relation_records,
        parsed,
        dataset_id=dataset_id,
        offset_days=offset_days,
        is_default=is_default,
    )
    stats["duplicates"] += rel_dups
    stats["unknown_store_codes"] = _unknown_store_codes(merged)
    stats["date_changed"] = _date_changes(merged, previous)
    stats["past_due_unsent"] = _past_due_unsent(merged) if is_default else {"count": 0, "examples": []}
    stats["expanded_columns"] = expanded_cols

    now = beijing_strftime("%Y-%m-%d %H:%M:%S")
    rel_label = relation_display_name or rel_source
    custom_label = custom_display_name or Path(custom_path).name
    source_str = f"relation={rel_label} | {'delivery' if is_default else 'custom'}={custom_label}"

    if is_default:
        save_vehicles(
            merged,
            source=source_str,
            delivery_headers=list(template.get("columns") or stats["custom_headers"]),
        )
        _DATASET_DOC_CACHE.pop(str(VEHICLES_PATH), None)
    else:
        data_path = _dataset_data_path(ds)
        save_json(
            data_path,
            {
                "dataset_id": dataset_id,
                "imported_at": now,
                "source": source_str,
                "count": len(merged),
                "custom_headers": list(template.get("columns") or stats["custom_headers"]),
                "vehicles": merged,
            },
        )
        _DATASET_DOC_CACHE.pop(str(data_path), None)

    template["skipped_pii_columns"] = list(parsed["skipped_pii_columns"])
    ds["template"] = template
    ds["updated_at"] = now
    ds["relation_source"] = rel_label
    ds["custom_source"] = custom_label
    ds["record_count"] = len(merged)
    ds["last_custom_upload"] = Path(custom_path).name
    if relation_path is not None:
        ds["last_relation_upload"] = Path(relation_path).name
    ds["last_stats"] = stats
    _save_datasets_index(index)
    return {"dataset": ds, "stats": stats}


def expand_dataset_template_from_last_upload(dataset_id: str) -> dict[str, Any]:
    """一键将最近一次上传文件检测到的新增列追加到数据集模板，并立即重新导入。"""
    ds = get_dataset(dataset_id)
    if ds is None:
        raise KeyError(f"未找到数据集: {dataset_id}")
    last_custom = str(ds.get("last_custom_upload") or "").strip()
    if not last_custom:
        raise ValueError("未找到最近上传的自定义数据表文件，请重新上传并勾选「自动追加新列」")
    custom_path = UPLOAD_DIR / Path(last_custom).name
    if not custom_path.exists():
        raise ValueError("最近上传的缓存文件已不存在，请重新上传并勾选「自动追加新列」")
    return import_into_dataset(
        dataset_id,
        custom_path=custom_path,
        custom_display_name=ds.get("custom_source") or custom_path.name,
        reuse_relation=True,
        expand_template=True,
    )


def update_dataset_meta(dataset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("参数必须是对象")
    index = load_datasets_index()
    ds = next((d for d in index["datasets"] if d["id"] == dataset_id), None)
    if ds is None:
        raise KeyError(f"未找到数据集: {dataset_id}")
    if "name" in payload:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("数据集名称不能为空")
        if len(name) > 80:
            raise ValueError("数据集名称不能超过 80 个字符")
        ds["name"] = name
    if "description" in payload:
        ds["description"] = str(payload.get("description") or "").strip()[:240]
    _save_datasets_index(index)
    return ds


def delete_dataset(dataset_id: str) -> list[dict[str, Any]]:
    target = str(dataset_id or "").strip()
    if target == DEFAULT_DATASET_ID:
        raise ValueError("默认数据集不可删除")
    from nss.rules import effective_rules
    from nss.settings import load_settings

    bound_rules = [
        str(r.get("name") or r.get("id"))
        for r in effective_rules(load_settings())
        if (r.get("dataset_id") or DEFAULT_DATASET_ID) == target
    ]
    if bound_rules:
        raise ValueError("无法删除：仍有提醒规则绑定该数据集（" + "、".join(bound_rules) + "），请先修改或删除对应规则")

    index = load_datasets_index()
    ds = next((d for d in index["datasets"] if d["id"] == target), None)
    if ds is None:
        raise KeyError(f"未找到数据集: {target}")

    data_path = _dataset_data_path(ds)
    if data_path != VEHICLES_PATH and data_path.exists():
        data_path.unlink(missing_ok=True)
    _DATASET_DOC_CACHE.pop(str(data_path), None)

    index["datasets"] = [d for d in index["datasets"] if d["id"] != target]
    _save_datasets_index(index)
    return index["datasets"]


def export_template_xlsx(dataset_id: str) -> tuple[bytes, str]:
    """导出指定数据集的空白表头 Excel 模板，供业务同事按规范整理上传。"""
    ds = get_dataset(dataset_id)
    if ds is None:
        raise KeyError(f"未找到数据集: {dataset_id}")
    tpl = ds.get("template") or {}
    sheet_title = str(tpl.get("sheet_name") or ds.get("name") or "模板")[:31]
    sheet_title = re.sub(r'[\\/*?:\[\]]', "_", sheet_title) or "模板"

    headers: list[str] = []
    vin_col = str(tpl.get("vin_column") or "").strip()
    date_col = str(tpl.get("default_date_column") or "").strip()
    for col in [vin_col, date_col, *(tpl.get("columns") or [])]:
        c = str(col or "").strip()
        if c and c not in headers:
            headers.append(c)
    if not headers:
        headers = ["VIN码", "日期"]

    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title
    header_font = Font(bold=True, color="1E3A5F")
    header_fill = PatternFill(start_color="E8F1FF", end_color="E8F1FF", fill_type="solid")
    for ci, col in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=ci, value=col)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[cell.column_letter].width = max(14, min(32, len(col) * 2 + 4))
    ws.row_dimensions[1].height = 24

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    safe_name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", str(ds.get("name") or dataset_id)).strip(" .") or dataset_id
    return buf.getvalue(), f"{safe_name}_模板.xlsx"
