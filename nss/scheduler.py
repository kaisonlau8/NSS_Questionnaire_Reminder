"""北京时间 00:00 同步、09:00 提醒，以及默认关闭的周一 09:30 周报。"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any, Callable

from nss.bitable import sync_all
from nss.notify_store import effective_unified_reminder_rules
from nss.reminder import run_reminders
from nss.rules import effective_rules
from nss.settings import load_settings, save_settings, validate_weekly_report_schedule
from nss.survey_participation import sync_survey_participation
from nss.time_utils import beijing_now, beijing_strftime, ensure_beijing_tz
from nss.weekly_report import previous_week_start, run_weekly_report

ensure_beijing_tz()

_state: dict[str, Any] = {
    "running": False,
    "stop": False,
    "thread": None,
    "last_sync": "",
    "last_survey_participation": "",
    "last_send": "",
    "last_weekly_report": "",
    "last_error": "",
}


def scheduler_status() -> dict[str, Any]:
    settings = load_settings()
    active_rules = [
        {
            "id": r["id"],
            "name": r["name"],
            "time": r["trigger"]["time"],
            "offset_days": r["trigger"]["offset_days"],
        }
        for r in effective_unified_reminder_rules(settings)
        if r.get("enabled", True)
    ]
    return {
        "running": bool(_state["running"]),
        "last_sync": _state.get("last_sync") or "",
        "last_survey_participation": _state.get("last_survey_participation") or "",
        "last_send": _state.get("last_send") or "",
        "last_weekly_report": _state.get("last_weekly_report") or "",
        "last_error": _state.get("last_error") or "",
        "enabled": bool(settings.get("scheduler_enabled")),
        "weekly_report_enabled": settings["weekly_report"]["enabled"],
        "active_rules": active_rules,
    }


def _run_daily_sync() -> None:
    """00:00 同一分钟内先同步门店，再同步参与调研/售后 NPS；任一失败都记录并继续另一项。"""
    errors: list[str] = []
    for label, fn, state_key in (
        ("门店同步", sync_all, "last_sync"),
        ("参与调研/售后 NPS 同步", sync_survey_participation, "last_survey_participation"),
    ):
        try:
            fn()
            _state[state_key] = beijing_strftime("%Y-%m-%d %H:%M:%S")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}: {exc}")
            print(f"[nss-scheduler] {label} 失败: {exc}")
    if errors:
        raise RuntimeError("；".join(errors))


def _safe_call(label: str, fn: Callable[[], Any]) -> bool:
    try:
        fn()
        _state["last_error"] = ""
        return True
    except Exception as exc:  # noqa: BLE001
        _state["last_error"] = f"{label}: {exc}"
        print(f"[nss-scheduler] {label} 失败: {exc}")
        return False


def _run_weekly_if_due(now: datetime, settings: dict[str, Any], fired: dict[str, Any]) -> None:
    cfg = settings["weekly_report"]
    validate_weekly_report_schedule(cfg)
    today = now.date().isoformat()
    if (not cfg["enabled"] or now.weekday() != cfg["weekday"]
            or (now.hour, now.minute) != (cfg["hour"], cfg["minute"])
            or fired.get("weekly_report") == today):
        return
    fired["weekly_report"] = today

    def run() -> None:
        # 持久化周键与跨进程锁统一在执行入口检查；这里只保留同进程触发节流。
        result = run_weekly_report(previous_week_start(now.date()), dry_run=cfg["dry_run"])
        if not result.get("skipped"):
            _state["last_weekly_report"] = beijing_strftime("%Y-%m-%d %H:%M:%S")

    _safe_call("weekly-report", run)


def _run_rules_if_due(now: datetime, settings: dict[str, Any], fired_rules: dict[str, str]) -> None:
    hm = now.strftime("%H:%M")
    stamp = f"{now.date().isoformat()} {hm}"
    for rule in effective_unified_reminder_rules(settings):
        if not rule.get("enabled", True):
            continue
        rid = str(rule.get("id") or "")
        trigger_hm = str((rule.get("trigger") or {}).get("time") or "09:00")
        if hm != trigger_hm or fired_rules.get(rid) == stamp:
            continue
        fired_rules[rid] = stamp
        _safe_call(f"send:{rid}", lambda target_id=rid: run_reminders(dry_run=False, rule_id=target_id))
        _state["last_send"] = beijing_strftime("%Y-%m-%d %H:%M:%S")


def _loop() -> None:
    fired: dict[str, Any] = {"00:00": False}
    fired_rules: dict[str, str] = {}
    print("[nss-scheduler] 已启动：00:00 同步门店与参与调研 · 按规则定时提醒 · 周报按配置（默认关闭）")
    while not _state["stop"]:
        now = beijing_now()
        hm = now.strftime("%H:%M")
        try:
            settings = load_settings()
        except ValueError as exc:
            _state["last_error"] = f"settings: {exc}"
            time.sleep(1)
            continue
        if hm == "00:00" and not fired["00:00"]:
            fired["00:00"] = True
            _safe_call("sync", _run_daily_sync)
        elif hm != "00:00":
            fired["00:00"] = False
        _run_rules_if_due(now, settings, fired_rules)
        _run_weekly_if_due(now, settings, fired)
        time.sleep(1)
    _state["running"] = False


def start_scheduler() -> bool:
    if _state["running"]:
        return False
    load_settings()  # 非法周报时间在启动线程之前拒绝。
    _state["stop"] = False
    _state["running"] = True
    thread = threading.Thread(target=_loop, daemon=True, name="nss-scheduler")
    _state["thread"] = thread
    thread.start()
    save_settings({"scheduler_enabled": True})
    return True


def stop_scheduler() -> None:
    _state["stop"] = True
    _state["running"] = False
    save_settings({"scheduler_enabled": False})
