"""验证 NSS 所有通知（交互卡片/文本）与飞书待办均携带精准公网页面深链接与结构化双按钮（buttons）。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import app as app_module
import nss.feishu_client as feishu_mod
from nss.links import (
    REMINDER_ACTION_LABEL,
    REMINDER_SECONDARY_LABEL,
    WEEKLY_REPORT_ACTION_LABEL,
    WEEKLY_SECONDARY_LABEL,
    build_reminder_action_link,
    build_reminder_buttons,
    build_weekly_report_action_link,
    build_weekly_report_buttons,
)
import nss.reminder as reminder_mod
import nss.settings as settings_mod
import nss.weekly_report as weekly_mod


def _extract_card_buttons(card: dict) -> list[tuple[str, str, str]]:
    buttons: list[tuple[str, str, str]] = []
    for el in (card or {}).get("elements") or []:
        if isinstance(el, dict) and el.get("tag") == "action":
            for act in el.get("actions") or []:
                if isinstance(act, dict) and act.get("tag") == "button":
                    txt = ((act.get("text") or {}).get("content") or "").strip()
                    url = str(act.get("url") or (act.get("multi_url") or {}).get("url") or "").strip()
                    b_type = str(act.get("type") or "default").strip()
                    buttons.append((txt, url, b_type))
    return buttons


def test_public_base_url_and_structured_buttons_resolution(monkeypatch):
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)
    assert build_reminder_action_link("2026-12-30", store_code="MSCHUB002") == (
        "https://sso-after-sales.m-hero.com/nss/stores/MSCHUB002",
        REMINDER_ACTION_LABEL,
    )
    assert build_reminder_action_link("2026-12-30") == (
        "https://sso-after-sales.m-hero.com/nss/?date=2026-12-30",
        REMINDER_ACTION_LABEL,
    )
    assert build_reminder_action_link("") == (
        "https://sso-after-sales.m-hero.com/nss/",
        REMINDER_ACTION_LABEL,
    )
    assert build_reminder_buttons("MSCHUB002", day="2026-12-30") == [
        {
            "label": "查看待回访名单",
            "url": "https://sso-after-sales.m-hero.com/nss/stores/MSCHUB002",
            "type": "primary",
        },
        {
            "label": "前往 NSS 概览",
            "url": "https://sso-after-sales.m-hero.com/nss/",
            "type": "default",
        },
    ]
    assert build_weekly_report_action_link() == (
        "https://sso-after-sales.m-hero.com/nss/weekly-reports",
        WEEKLY_REPORT_ACTION_LABEL,
    )
    assert build_weekly_report_buttons() == [
        {
            "label": "查看回访周报",
            "url": "https://sso-after-sales.m-hero.com/nss/weekly-reports",
            "type": "primary",
        },
        {
            "label": "查看待回访数据",
            "url": "https://sso-after-sales.m-hero.com/nss/data",
            "type": "default",
        },
    ]

    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://portal.m-hero.example.com/")
    assert build_reminder_buttons("MSCHUB002", day="2026-12-30") == [
        {
            "label": REMINDER_ACTION_LABEL,
            "url": "https://portal.m-hero.example.com/nss/stores/MSCHUB002",
            "type": "primary",
        },
        {
            "label": REMINDER_SECONDARY_LABEL,
            "url": "https://portal.m-hero.example.com/nss/",
            "type": "default",
        },
    ]
    assert build_weekly_report_buttons() == [
        {
            "label": WEEKLY_REPORT_ACTION_LABEL,
            "url": "https://portal.m-hero.example.com/nss/weekly-reports",
            "type": "primary",
        },
        {
            "label": WEEKLY_SECONDARY_LABEL,
            "url": "https://portal.m-hero.example.com/nss/data",
            "type": "default",
        },
    ]


def test_reminder_weekly_and_test_send_attach_structured_buttons_via_heroclaw(tmp_path: Path, monkeypatch):
    """验证单店回访提醒、周报推送、安全单人测试发送全链路均携带结构化 buttons 与 multi_url 交互卡片按钮。"""
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")
    monkeypatch.setattr(reminder_mod, "SENT_PATH", tmp_path / "sent_log.json")
    monkeypatch.setattr(reminder_mod, "JOB_LOG_PATH", tmp_path / "jobs.jsonl")
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "hc-test-token")
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")
    monkeypatch.setenv("APP_ID", "cli_nss_link_test")
    monkeypatch.setenv("APP_SECRET", "sec_nss_link_test")

    hc_payloads: list[dict] = []

    class _FakeResp:
        status = 200

        def __init__(self, data: dict):
            self._raw = json.dumps(data, ensure_ascii=False).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=15):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        body = json.loads(req.data.decode("utf-8")) if getattr(req, "data", None) else {}
        if url.endswith("/api/v1/notify/send"):
            hc_payloads.append(body)
            return _FakeResp({"ok": True, "notify_ok": True, "todo_ok": True, "task_guid": "guid_hc_1", "external_id": "om_hc_1"})
        return _FakeResp({"ok": True, "logs": [], "summary": {}})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    settings_mod.save_settings(
        {
            "rules": [
                {
                    "id": "default-nss-90d",
                    "name": "全新M817 · 90天NSS调研前日提醒",
                    "enabled": True,
                    "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:00"},
                    "delivery_mode": "both",
                    "msg_format": "card",
                    "recipients": {"roles": ["manager"], "require_matched_store": True},
                    "custom_recipients": [{"name": "刘明轩", "open_id": "ou_nat_1"}],
                }
            ],
            "weekly_report": {
                "enabled": True,
                "dry_run": False,
                "chat_id": "oc_weekly_grp",
            },
            "weekly_notify_rule": {
                "id": "nss_weekly_report",
                "name": "NSS 问卷填写率周报推送",
                "enabled": True,
                "delivery_mode": "both",
                "msg_format": "card",
                "recipient_roles": ["group", "national"],
                "group_target": "oc_weekly_grp",
                "custom_recipients": [{"name": "刘明轩", "open_id": "ou_nat_1"}],
            },
        }
    )

    sample_vehicle = {
        "vin": "LSVLINKTEST000001",
        "delivery_date": "2026-10-01",
        "due_date": "2026-12-29",
        "store": "猛士汽车武汉光谷服务中心",
        "store_code": "MSCHUB002",
        "matched_store": "猛士汽车武汉光谷服务中心",
        "matched_store_code": "MSCHUB002",
        "region": "华中区",
        "plate": "鄂A88888",
        "series_name": "全新M817",
        "model": "全新M817 增程版",
        "data_type": "客户",
        "manager_name": "李光谷",
        "managers": [{"name": "李光谷", "open_id": "ou_mgr_wh"}],
        "supervisors": [],
        "unmatched": False,
    }
    monkeypatch.setattr(reminder_mod, "_vehicles_for_dataset", lambda ds_id: [dict(sample_vehicle)])
    monkeypatch.setattr(reminder_mod, "enrich_vehicles", lambda vs, stores=None: [dict(v) for v in vs])

    # 1. 单店回访提醒：带 [查看待回访名单] (primary -> /nss/stores/MSCHUB002) + [前往 NSS 概览] (default -> /nss/)
    res_rem = reminder_mod.run_reminders(day="2026-12-29", dry_run=False)
    assert res_rem["sent"] == 1
    expected_store_url = "https://sso-after-sales.m-hero.com/nss/stores/MSCHUB002"
    expected_overview_url = "https://sso-after-sales.m-hero.com/nss/"

    assert len(hc_payloads) >= 2
    for p in hc_payloads:
        if "card" in p and p["card"]:
            btns = _extract_card_buttons(p["card"])
            assert ("查看待回访名单", expected_store_url, "primary") in btns
            assert ("前往 NSS 概览", expected_overview_url, "default") in btns
            assert p.get("buttons") == [
                {"label": "查看待回访名单", "url": expected_store_url, "type": "primary"},
                {"label": "前往 NSS 概览", "url": expected_overview_url, "type": "default"},
            ]
        if "todo" in p and p["todo"]:
            td = p["todo"]
            assert td["origin_url"] == expected_store_url
            assert td["origin_title"] == "查看待回访名单"
            assert f"查看待回访名单：{expected_store_url}" in td["description"]
        assert p["action_url"] == expected_store_url
        assert p["action_label"] == "查看待回访名单"

    # 2. 周报推送：带 [查看回访周报] (primary -> /nss/weekly-reports) + [查看待回访数据] (default -> /nss/data)
    hc_payloads.clear()
    src_dir = tmp_path / "wk_src"
    src_dir.mkdir()
    (src_dir / "sent_log.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "key": "LSVLINKTEST000001:2026-12-22",
                        "vin": "LSVLINKTEST000001",
                        "due_date": "2026-12-22",
                        "sent_at": "2026-12-22T09:00:00+08:00",
                        "recipients": [{"name": "李光谷", "open_id": "ou_mgr_wh"}],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (src_dir / "vehicles.json").write_text(json.dumps({"vehicles": [sample_vehicle]}, ensure_ascii=False), encoding="utf-8")
    (src_dir / "stores.json").write_text(json.dumps({"stores": []}, ensure_ascii=False), encoding="utf-8")
    rows_file = tmp_path / "wk_rows.json"
    rows_file.write_text(
        json.dumps(
            [
                {
                    "record_id": "rec_1",
                    "fields": {
                        "VIN": "LSVLINKTEST000001",
                        "问卷类型": "NPS调研",
                        "调研时间": "90天",
                        "任务生成时间": "2026-12-23 10:00:00",
                        "问卷提交时间": "2026-12-23 12:00:00",
                    },
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    wk_res = weekly_mod.run_weekly_report(
        "2026-12-21",
        dry_run=False,
        data_dir=src_dir,
        rows_json_path=rows_file,
        out_dir=tmp_path / "wk_out",
    )
    assert wk_res["skipped"] is False
    expected_wk_url = "https://sso-after-sales.m-hero.com/nss/weekly-reports"
    expected_data_url = "https://sso-after-sales.m-hero.com/nss/data"

    assert len(hc_payloads) >= 2
    for p in hc_payloads:
        if "card" in p and p["card"]:
            btns = _extract_card_buttons(p["card"])
            assert ("查看回访周报", expected_wk_url, "primary") in btns
            assert ("查看待回访数据", expected_data_url, "default") in btns
            assert p.get("buttons") == [
                {"label": "查看回访周报", "url": expected_wk_url, "type": "primary"},
                {"label": "查看待回访数据", "url": expected_data_url, "type": "default"},
            ]
        if "todo" in p and p["todo"]:
            td = p["todo"]
            assert td["origin_url"] == expected_wk_url
            assert td["origin_title"] == "查看回访周报"
            assert f"查看回访周报：{expected_wk_url}" in td["description"]
        assert p["action_url"] == expected_wk_url
        assert p["action_label"] == "查看回访周报"

    # 3. 通知管理页安全单人测试发送（回访规则 & 周报规则）
    client = app_module.app.test_client()
    hc_payloads.clear()
    r_test_rem = client.post(
        "/api/notifications/test",
        json={"rule_id": "default-nss-90d", "dry_run": False, "test_open_id": "ou_test_admin", "recipient_name": "刘明轩"},
    )
    assert r_test_rem.status_code == 200
    t_rem_json = r_test_rem.get_json()
    assert t_rem_json["rendered"]["action_url"] == "https://sso-after-sales.m-hero.com/nss/stores/S001"
    assert t_rem_json["rendered"]["action_label"] == "查看待回访名单"
    rem_test_btns = _extract_card_buttons(hc_payloads[0]["card"])
    assert ("查看待回访名单", "https://sso-after-sales.m-hero.com/nss/stores/S001", "primary") in rem_test_btns
    assert ("前往 NSS 概览", "https://sso-after-sales.m-hero.com/nss/", "default") in rem_test_btns
    assert len(hc_payloads[0]["buttons"]) == 2

    hc_payloads.clear()
    r_test_wk = client.post(
        "/api/notifications/test",
        json={"rule_id": "nss_weekly_report", "dry_run": False, "test_open_id": "ou_test_admin", "recipient_name": "刘明轩"},
    )
    assert r_test_wk.status_code == 200
    t_wk_json = r_test_wk.get_json()
    assert t_wk_json["rendered"]["action_url"] == expected_wk_url
    assert t_wk_json["rendered"]["action_label"] == "查看回访周报"
    wk_test_btns = _extract_card_buttons(hc_payloads[0]["card"])
    assert ("查看回访周报", expected_wk_url, "primary") in wk_test_btns
    assert ("查看待回访数据", expected_data_url, "default") in wk_test_btns
    assert len(hc_payloads[0]["buttons"]) == 2


def test_direct_feishu_fallback_attaches_clickable_link_and_button(tmp_path: Path, monkeypatch):
    """未配置 MHERO_HEROCLAW_URL 走飞书直发回退时，纯文本消息与交互卡片同样附带对应单店深链/按钮。"""
    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")
    monkeypatch.setattr(feishu_mod, "auth_headers", lambda: {"Authorization": "Bearer tok_direct"})
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")
    monkeypatch.setattr(reminder_mod, "SENT_PATH", tmp_path / "sent_log.json")
    monkeypatch.setattr(reminder_mod, "JOB_LOG_PATH", tmp_path / "jobs.jsonl")

    posted_payloads: list[dict] = []

    def fake_post(url, headers=None, json=None, timeout=20):
        posted_payloads.append(json or {})
        resp = Mock()
        resp.raise_for_status = lambda: None
        resp.json = lambda: {"code": 0, "data": {"message_id": "om_direct_1"}}
        return resp

    monkeypatch.setattr(feishu_mod.requests, "post", fake_post)

    vehicle = {
        "vin": "LSVDIRECT00000001",
        "delivery_date": "2026-10-01",
        "due_date": "2026-12-29",
        "store": "猛士汽车武汉光谷服务中心",
        "store_code": "MSCHUB002",
        "matched_store": "猛士汽车武汉光谷服务中心",
        "matched_store_code": "MSCHUB002",
        "region": "华中区",
        "series_name": "全新M817",
        "data_type": "客户",
        "manager_name": "李光谷",
        "managers": [{"name": "李光谷", "open_id": "ou_mgr_direct"}],
        "supervisors": [],
        "unmatched": False,
    }
    monkeypatch.setattr(reminder_mod, "_vehicles_for_dataset", lambda ds_id: [dict(vehicle)])
    monkeypatch.setattr(reminder_mod, "enrich_vehicles", lambda vs, stores=None: [dict(v) for v in vs])

    res = reminder_mod.run_reminders(day="2026-12-29", dry_run=False)
    assert res["sent"] == 1
    assert len(posted_payloads) == 1
    text_body = json.loads(posted_payloads[0]["content"])["text"]
    assert "查看待回访名单：https://sso-after-sales.m-hero.com/nss/stores/MSCHUB002" in text_body
