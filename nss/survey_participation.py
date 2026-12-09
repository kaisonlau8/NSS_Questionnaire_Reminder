"""「用户是否参与调研」与「用户打分（售后 NPS）」只读同步。

数据源与周报相同：Wiki 节点 GxQdwX094itMQ7kQyLxc0SWDnRe 对应的 Base
J0BBb0z2ua4bzEs7gumc0YQXn80 → table NPS调研-90天（tbl21UrApvymjWv9）。
表中有该 VIN 的记录即视为参加；空 VIN 只计入诊断，不参与匹配。

售后 NPS 取第 12 题原文（AFTERSALES_NPS_FIELD）解析出的 0~10 整数。未参加、
第 12 题缺失/无法解析时分数留空，不能用 0 代替；真实回答「0」是有效分数。
"""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any

from nss.bitable import fetch_records, field_text
from nss.jsonutil import load_json, save_json
from nss.paths import SURVEY_PARTICIPATION_PATH
from nss.settings import load_settings
from nss.time_utils import BEIJING_TZ, beijing_strftime
from nss.weekly_report import normalize_vin

PARTICIPATED_LABEL = "参加"
NOT_PARTICIPATED_LABEL = "未参加"
UNSYNCED_LABEL = "未同步"
VIN_FIELD = "VIN"
# 飞书字段原名（NPS调研-90天 第 12 题，唯一），不要改用第 1 题。
AFTERSALES_NPS_FIELD = "12.您对售后服务的满意程度如何？0-6 不满意；7-8 还可以；9-10 满意"
AFTERSALES_NPS_LABEL = "用户打分（售后 NPS）"
SUBMITTED_AT_FIELD = "问卷提交时间"
TASK_GENERATED_AT_FIELD = "任务生成时间"
# 上次成功快照规模达到该阈值后，本次空结果视为可疑的不完整响应。
EMPTY_RESULT_GUARD_THRESHOLD = 50

_EMPTY_DIAGNOSTICS = {
    "table_row_count": 0,
    "empty_vin_count": 0,
    "unique_vin_count": 0,
    "duplicate_vin_count": 0,
}


def _empty_participation(last_error: str = "") -> dict[str, Any]:
    return {
        "ok": False,
        "synced_at": "",
        "last_attempt_at": "",
        "last_error": last_error,
        "source": {},
        "participating_vins": [],
        "participating_vin_count": 0,
        "aftersales_nps_scores": {},
        "aftersales_nps_scored_count": 0,
        "diagnostics": dict(_EMPTY_DIAGNOSTICS),
    }


def _record_fields(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        return {}
    fields = record.get("fields")
    if isinstance(fields, dict):
        return fields
    return record


def parse_aftersales_nps_score(value: Any) -> int | None:
    """把第 12 题文本解析成 0~10 整数；空值、非数字、小数、越界均返回 None。"""
    text = unicodedata.normalize("NFKC", field_text(value)).strip()
    if not text:
        return None
    try:
        score = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(score) or not score.is_integer() or not 0 <= score <= 10:
        return None
    return int(score)


def _parse_sort_time(value: Any) -> datetime | None:
    """解析问卷提交/任务生成时间用于排序；无法解析返回 None（排序时视为最旧）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, datetime.min.time())
    else:
        text = field_text(value)
        if not text:
            return None
        number: float | None = None
        if re.fullmatch(r"\d{10,13}(?:\.\d+)?", text):
            try:
                number = float(text)
            except ValueError:
                number = None
        if number is not None:
            # 飞书日期字段可能返回毫秒或秒时间戳。
            if number >= 1e12:
                number /= 1000.0
            try:
                parsed = datetime.fromtimestamp(number, tz=BEIJING_TZ)
            except (OverflowError, OSError, ValueError):
                return None
        else:
            normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
            try:
                parsed = datetime.fromisoformat(normalized)
            except (TypeError, ValueError):
                for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M"):
                    try:
                        parsed = datetime.strptime(text, fmt)
                        break
                    except ValueError:
                        continue
                else:
                    return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BEIJING_TZ)
    return parsed.astimezone(BEIJING_TZ)


def _select_aftersales_score(
    candidates: list[tuple[int, int, datetime | None, datetime | None]],
) -> int:
    """按同 VIN 多条记录规则选分（candidates 已保证第 12 题可解析）。

    1. 只在第 12 题能解析出 0~10 整数的记录中选；
    2. 问卷提交时间最新优先（缺失视为最旧）；
    3. 任务生成时间最新优先（缺失视为最旧）；
    4. 仍并列时取 records API 返回顺序中的首条（稳定次序）。
    """
    chosen = max(
        candidates,
        key=lambda item: (
            item[2].timestamp() if item[2] is not None else float("-inf"),
            item[3].timestamp() if item[3] is not None else float("-inf"),
            -item[0],
        ),
    )
    return chosen[1]


def build_participation(records: list[dict[str, Any]]) -> dict[str, Any]:
    """纯函数：从 records（fields 字典或 records API item）提取参加 VIN 与售后 NPS。

    VIN 归一化与周报一致（去全部空白、大写），不按问卷类型/调研时间过滤。
    参加判定看是否存在该 VIN 的记录；打分只取该 VIN 被选中记录的第 12 题。
    同一 VIN 多条记录的选分规则见 _select_aftersales_score。
    """
    seen: set[str] = set()
    empty_vin_count = 0
    duplicate_vin_count = 0
    score_candidates: dict[str, list[tuple[int, int, datetime | None, datetime | None]]] = {}
    for index, record in enumerate(records):
        fields = _record_fields(record)
        vin = normalize_vin(fields.get(VIN_FIELD))
        if not vin:
            empty_vin_count += 1
            continue
        if vin in seen:
            duplicate_vin_count += 1
        else:
            seen.add(vin)
        score = parse_aftersales_nps_score(fields.get(AFTERSALES_NPS_FIELD))
        if score is None:
            continue
        score_candidates.setdefault(vin, []).append((
            index,
            score,
            _parse_sort_time(fields.get(SUBMITTED_AT_FIELD)),
            _parse_sort_time(fields.get(TASK_GENERATED_AT_FIELD)),
        ))
    participating_vins = sorted(seen)
    scores = {
        vin: _select_aftersales_score(candidates)
        for vin, candidates in score_candidates.items()
    }
    return {
        "participating_vins": participating_vins,
        "participating_vin_count": len(participating_vins),
        "aftersales_nps_scores": dict(sorted(scores.items())),
        "aftersales_nps_scored_count": len(scores),
        "diagnostics": {
            "table_row_count": len(records),
            "empty_vin_count": empty_vin_count,
            "unique_vin_count": len(participating_vins),
            "duplicate_vin_count": duplicate_vin_count,
        },
    }


def _normalize_scores(raw: Any) -> dict[str, int]:
    """缓存兼容：只保留归一化 VIN 与 0~10 整数分，旧缓存无该键时为空。"""
    if not isinstance(raw, dict):
        return {}
    scores: dict[str, int] = {}
    for key, value in raw.items():
        vin = normalize_vin(key)
        score = parse_aftersales_nps_score(value)
        if vin and score is not None:
            scores[vin] = score
    return dict(sorted(scores.items()))


def _unique_vin_count(payload: dict[str, Any] | None) -> int:
    """兼容诊断字段与顶层计数字段，读取快照的唯一 VIN 数。"""
    if not isinstance(payload, dict):
        return 0
    values = [payload.get("participating_vin_count"), payload.get("unique_vin_count")]
    diagnostics = payload.get("diagnostics")
    if isinstance(diagnostics, dict):
        values.append(diagnostics.get("unique_vin_count"))
    counts = []
    for value in values:
        try:
            counts.append(max(int(value or 0), 0))
        except (TypeError, ValueError):
            continue
    return max(counts, default=0)


def _read_cache(path: Path) -> dict[str, Any] | None:
    try:
        raw = load_json(path, None)
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def load_survey_participation(path: Path | str | None = None) -> dict[str, Any]:
    """读取缓存；不存在、损坏或从未成功同步时返回明确的「未同步」状态。"""
    cache_path = Path(path) if path is not None else Path(SURVEY_PARTICIPATION_PATH)
    raw = _read_cache(cache_path)
    if raw is None:
        return _empty_participation("尚未同步")
    payload = _empty_participation()
    payload.update(raw)
    vins = raw.get("participating_vins")
    if vins is None:
        vins = raw.get("vins")
    normalized = {
        normalize_vin(value)
        for value in (vins if isinstance(vins, list) else [])
        if normalize_vin(value)
    }
    payload["participating_vins"] = sorted(normalized)
    payload["participating_vin_count"] = len(normalized)
    scores = _normalize_scores(raw.get("aftersales_nps_scores"))
    payload["aftersales_nps_scores"] = scores
    payload["aftersales_nps_scored_count"] = len(scores)
    diagnostics = dict(_EMPTY_DIAGNOSTICS)
    if isinstance(raw.get("diagnostics"), dict):
        diagnostics.update(raw["diagnostics"])
    payload["diagnostics"] = diagnostics
    if not str(payload.get("synced_at") or "").strip():
        payload["last_error"] = str(payload.get("last_error") or "尚未同步")
    return payload


def is_synced(payload: dict[str, Any] | None) -> bool:
    """是否至少成功同步过一次；后续失败不清空上次成功数据。"""
    return bool(payload and str(payload.get("synced_at") or "").strip())


def participation_index(payload: dict[str, Any] | None) -> set[str]:
    if not is_synced(payload):
        return set()
    return {
        normalize_vin(value)
        for value in (payload or {}).get("participating_vins") or []
        if normalize_vin(value)
    }


def nps_score_index(payload: dict[str, Any] | None) -> dict[str, int]:
    """同步成功后的 VIN→售后 NPS 整数分；未同步返回空，避免把无分当成 0。"""
    if not is_synced(payload):
        return {}
    return _normalize_scores((payload or {}).get("aftersales_nps_scores"))


def aftersales_nps_score(
    vin: Any,
    payload: dict[str, Any] | None,
    *,
    scores: dict[str, int] | None = None,
) -> int | None:
    """车辆售后 NPS：未同步、未参加或第 12 题无有效分时返回 None。"""
    if not is_synced(payload):
        return None
    lookup = nps_score_index(payload) if scores is None else scores
    return lookup.get(normalize_vin(vin))


def participation_label(
    vin: Any,
    payload: dict[str, Any] | None,
    *,
    index: set[str] | None = None,
) -> str:
    if not is_synced(payload):
        return UNSYNCED_LABEL
    lookup = participation_index(payload) if index is None else index
    return PARTICIPATED_LABEL if normalize_vin(vin) in lookup else NOT_PARTICIPATED_LABEL


def apply_participation(
    vehicle: dict[str, Any],
    payload: dict[str, Any] | None,
    *,
    index: set[str] | None = None,
    scores: dict[str, int] | None = None,
) -> dict[str, Any]:
    """给车辆附加参与状态与售后 NPS，不修改入参；无有效分留空（None / ""）。"""
    synced = is_synced(payload)
    vin = normalize_vin(vehicle.get("vin"))
    if synced:
        lookup = participation_index(payload) if index is None else index
        participated: bool | None = vin in lookup
        score_lookup = nps_score_index(payload) if scores is None else scores
        nps_score = score_lookup.get(vin)
    else:
        participated = None
        nps_score = None
    label = UNSYNCED_LABEL if not synced else (
        PARTICIPATED_LABEL if participated else NOT_PARTICIPATED_LABEL
    )
    return {
        **vehicle,
        "survey_participated": participated,
        "survey_participation_synced": synced,
        "survey_participation_label": label,
        "用户是否参与调研": label,
        "aftersales_nps_score": nps_score,
        "用户打分（售后 NPS）": "" if nps_score is None else nps_score,
    }


def participation_summary(
    payload: dict[str, Any] | None,
    vehicles: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """缓存诊断 + 相对当前车辆档案的参加/未参加/有售后 NPS 分统计。"""
    payload = payload or _empty_participation("尚未同步")
    synced = is_synced(payload)
    vehicle_vins = {
        normalize_vin(vehicle.get("vin"))
        for vehicle in (vehicles or [])
        if normalize_vin(vehicle.get("vin"))
    }
    lookup = participation_index(payload)
    scores = nps_score_index(payload)
    participated_count = len(vehicle_vins & lookup) if synced else 0
    scored_count = len(vehicle_vins & set(scores)) if synced else 0
    diagnostics = payload.get("diagnostics") if isinstance(payload.get("diagnostics"), dict) else {}
    return {
        "ok": bool(payload.get("ok", synced)) and synced,
        "synced_at": str(payload.get("synced_at") or ""),
        "last_attempt_at": str(payload.get("last_attempt_at") or ""),
        "last_error": str(payload.get("last_error") or ""),
        "source": dict(payload.get("source") or {}),
        "table_row_count": int(diagnostics.get("table_row_count") or 0),
        "empty_vin_count": int(diagnostics.get("empty_vin_count") or 0),
        "unique_vin_count": int(diagnostics.get("unique_vin_count") or 0),
        "duplicate_vin_count": int(diagnostics.get("duplicate_vin_count") or 0),
        "cache_vin_count": len(lookup),
        "vehicle_count": len(vehicle_vins),
        "participated_count": participated_count,
        "not_participated_count": len(vehicle_vins) - participated_count if synced else 0,
        "unsynced_vehicle_count": 0 if synced else len(vehicle_vins),
        "aftersales_nps_scored_count": scored_count,
        "aftersales_nps_cache_count": len(scores),
    }


def _resolve_source(source: dict[str, Any] | None) -> dict[str, str]:
    if source is None:
        source = load_settings()["survey_participation"]["source"]
    if not isinstance(source, dict):
        raise ValueError("survey_participation.source 必须是配置对象")
    resolved = {
        key: str(source.get(key) or "").strip()
        for key in ("app_token", "table_id", "view_id")
    }
    for key in ("app_token", "table_id"):
        if not resolved[key]:
            raise ValueError(f"survey_participation.source.{key} 不能为空")
    return resolved


def sync_survey_participation(
    *,
    source: dict[str, Any] | None = None,
    path: Path | str | None = None,
) -> dict[str, Any]:
    """只读拉取全表并原子写缓存；失败保留上次成功数据并记录 last_error。"""
    cache_path = Path(path) if path is not None else Path(SURVEY_PARTICIPATION_PATH)
    resolved = _resolve_source(source)
    previous = load_survey_participation(cache_path)
    attempted_at = beijing_strftime("%Y-%m-%d %H:%M:%S")
    try:
        records = fetch_records(
            resolved["table_id"],
            resolved["view_id"],
            app_token=resolved["app_token"],
        )
        built = build_participation(records)
        previous_count = _unique_vin_count(previous)
        if (
            is_synced(previous)
            and previous_count >= EMPTY_RESULT_GUARD_THRESHOLD
            and _unique_vin_count(built) == 0
        ):
            raise RuntimeError(
                f"拉取结果 unique_vin_count=0，上次成功快照有 {previous_count} 个唯一 VIN；"
                "疑似不完整响应，已拒绝用空结果覆盖旧快照"
            )
    except Exception as exc:  # noqa: BLE001
        failed = dict(previous)
        failed.update({
            "ok": False,
            "last_attempt_at": attempted_at,
            "last_error": str(exc) or type(exc).__name__,
        })
        if not is_synced(previous):
            # 从未成功同步：保持空集合，但明确 ok=false / synced_at 为空，界面显示「未同步」。
            failed.update({
                "synced_at": "",
                "participating_vins": [],
                "participating_vin_count": 0,
                "aftersales_nps_scores": {},
                "aftersales_nps_scored_count": 0,
                "diagnostics": dict(_EMPTY_DIAGNOSTICS),
                "source": resolved,
            })
        elif not failed.get("source"):
            failed["source"] = resolved
        try:
            save_json(cache_path, failed)
        except Exception as save_exc:  # noqa: BLE001
            print(f"[nss-survey] 写入失败状态缓存出错: {save_exc}")
        raise

    payload = {
        "ok": True,
        "synced_at": attempted_at,
        "last_attempt_at": attempted_at,
        "last_error": "",
        "source": resolved,
        **built,
    }
    save_json(cache_path, payload)
    return payload
