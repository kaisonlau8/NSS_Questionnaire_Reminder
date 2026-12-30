"""验证 NSS 全平台统一脱敏规范：仅手机号与 18 位身份证号脱敏，VIN/姓名/车牌/地址/客户编号等全部保留不脱敏。"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

from openpyxl import load_workbook

import app as app_module
import nss.cohorts as cohorts_mod
import nss.matching as matching_mod
import nss.paths as paths_mod
import nss.reminder as reminder_mod
import nss.settings as settings_mod
from nss.weekly_report import build_weekly_report, write_weekly_excel

PLAIN_PHONE_RE = re.compile(r"(?<![0-9A-Za-z])1[3-9]\d{9}(?![0-9A-Za-z])")
PLAIN_ID_CARD_RE = re.compile(
    r"(?<![0-9A-Za-z])[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![0-9A-Za-z])"
)


def _assert_zero_plain_phone_and_id_card(text: str, *, label: str) -> None:
    assert PLAIN_PHONE_RE.search(text) is None, f"{label} 泄露明文 11 位手机号: {PLAIN_PHONE_RE.search(text)}"
    assert PLAIN_ID_CARD_RE.search(text) is None, f"{label} 泄露明文 18 位身份证号: {PLAIN_ID_CARD_RE.search(text)}"


def test_nss_apis_pages_and_previews_mask_only_phone_and_id_card_while_keeping_vin_and_names(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")
    monkeypatch.setattr(paths_mod, "NOTIFY_RULES_PATH", tmp_path / "heroclaw_notify_rules.json")
    monkeypatch.setattr(cohorts_mod, "COHORTS_CACHE_PATH", tmp_path / "cohorts_cache.json")
    monkeypatch.setattr(cohorts_mod, "COHORTS_RECORDS_CACHE_DIR", tmp_path / "cohorts_records")
    monkeypatch.setattr(reminder_mod, "SENT_PATH", tmp_path / "sent_log.json")
    monkeypatch.setattr(reminder_mod, "JOB_LOG_PATH", tmp_path / "jobs.jsonl")
    cohorts_mod.clear_cohorts_memory_cache()

    stores = [
        {
            "code": "MSCHUB002",
            "name": "猛士汽车武汉光谷服务中心",
            "region": "华中区",
            "managers": [{"name": "李光谷", "open_id": "ou_mgr_wh", "phone": "13512340001"}],
            "supervisors": [{"name": "许督导", "open_id": "ou_sup_hz", "phone": "13612340002"}],
        }
    ]
    monkeypatch.setattr(app_module, "load_stores", lambda: stores)
    monkeypatch.setattr(matching_mod, "load_stores", lambda: stores)
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")
    monkeypatch.setenv("MHERO_GROUPS_TOKEN", "syn-tok")

    # 写入一条历史任务日志，模拟错误摘要中意外夹带手机号与 18 位身份证号
    (tmp_path / "jobs.jsonl").write_text(
        json.dumps(
            {
                "at": "2026-12-30 09:00:00",
                "dry_run": True,
                "date": "2026-12-30",
                "rule_id": "default_90d",
                "rule_names": ["90天回访"],
                "due_count": 1,
                "matched_count": 1,
                "sent": 0,
                "todo_errors": ["回访备注含 13812345678 与证件 42010119900307123X，VIN=LSVPRIVACY0000001"],
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    remote_cohorts = [
        {
            "id": "default-delivery",
            "name": "已交付车辆明细（默认）",
            "entity_type": "vehicle",
            "entity_label": "车",
            "id_field": "vin",
            "id_label": "VIN",
            "cohort_mode": "builtin",
            "is_base": False,
            "is_default": True,
            "record_count": 2,
            "updated_at": "2026-12-30 12:15:00",
        }
    ]
    remote_records = [
        {
            "entity_type": "vehicle",
            "record_key": "LSVPRIVACY0000001",
            "vin": "LSVPRIVACY0000001",
            "owner_id": "CUST_PRIV_001",
            "customer_name": "陆云帆",
            "phone": "13812345678",
            "plate": "鄂A88990",
            "delivery_date": "2026-10-02",
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
            "store_code": "MSCHUB002",
            "store_name": "猛士汽车武汉光谷服务中心",
            "region": "华中区",
            "custom_fields": {
                "客户地址": "湖北省武汉市洪山区光谷大道88号1栋",
                "客户邮箱": "luyunfan@example.com",
                "联系电话": "+86 138-1234-5678",
                "身份证号": "42010119900307123X",
                "跟进备注": "备用联系人 13987654321，证件号 110105198806154321",
            },
        },
        {
            "entity_type": "vehicle",
            "record_key": "LSVPRIVACY0000002",
            "vin": "LSVPRIVACY0000002",
            "owner_id": "CUST_PRIV_002",
            "customer_name": "沈知秋",
            "phone": "13711223344",
            "plate": "鄂A77665",
            "delivery_date": "2026-10-02",
            "series_name": "全新M817",
            "model": "全新M817 HERO",
            "data_type": "客户",
            "store_code": "UNMAPPED_999",
            "store_name": "武汉测试外店",
            "region": "",
        },
    ]

    def fake_urlopen(req, timeout=15):
        url = req.full_url
        if url.endswith("/api/v1/user-cohorts"):
            return io.BytesIO(json.dumps({"ok": True, "cohorts": remote_cohorts}).encode("utf-8"))
        if url.endswith("/api/v1/user-cohorts/default-delivery"):
            return io.BytesIO(json.dumps({"ok": True, "cohort": remote_cohorts[0]}).encode("utf-8"))
        if "/api/v1/user-cohorts/default-delivery/records" in url:
            return io.BytesIO(
                json.dumps({"ok": True, "records": remote_records, "updated_at": "2026-12-30 12:15:00"}).encode("utf-8")
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = app_module.app.test_client()

    # 保存一条包含自定义员工收件人及引用自定义字段的通知规则
    save_res = client.post(
        "/api/notifications/rules",
        json={
            "name": "90天隐私合规校验规则",
            "entity_type": "vehicle",
            "cohort_id": "default-delivery",
            "enabled": True,
            "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:00"},
            "conditions": [],
            "delivery_mode": "notify",
            "msg_format": "card",
            "recipient_roles": ["store"],
            "custom_recipients": [{"name": "赵运营", "phone": "13400009999"}],
            "title_template": "回访提醒 · {vin}",
            "body_template": "VIN：{vin}\n车主：{客户姓名}（{客户编号}）\n地址：{custom:客户地址}\n电话：{custom:联系电话}\n证件：{custom:身份证号}\n备注：{custom:跟进备注}",
        },
    )
    assert save_res.status_code == 200
    saved_rule = save_res.get_json()["rule"]

    # 1. 全量扫描所有 HTML 页面与 JSON API：0 明文 11 位手机号，0 明文 18 位身份证号，且无“已脱敏”自白文案
    endpoints = [
        ("GET", "/"),
        ("GET", "/data"),
        ("GET", "/notifications"),
        ("GET", "/weekly-reports"),
        ("GET", "/api/status"),
        ("GET", "/api/cohorts"),
        ("GET", "/api/cohorts/default-delivery/vehicles"),
        ("GET", "/api/due?date=2026-12-30"),
        ("GET", "/api/unmatched"),
        ("GET", "/api/rules?date=2026-12-30"),
        ("GET", "/api/notifications/config"),
        ("GET", "/api/settings"),
        ("GET", "/api/logs"),
        ("POST", "/api/rules/preview"),
        ("POST", "/api/run"),
    ]
    for method, path in endpoints:
        if method == "POST" and path == "/api/rules/preview":
            resp = client.post(path, json={"rule": saved_rule, "date": "2026-12-30"})
        elif method == "POST" and path == "/api/run":
            resp = client.post(path, json={"date": "2026-12-30", "dry_run": True, "rule_id": saved_rule["id"]})
        else:
            resp = client.get(path)
        assert resp.status_code == 200, f"{method} {path} returned {resp.status_code}"
        body_text = resp.get_data(as_text=True)
        _assert_zero_plain_phone_and_id_card(body_text, label=f"{method} {path}")
        assert "已脱敏" not in body_text and "页面均已脱敏" not in body_text

    # 2. 核验 VIN、客户姓名、车牌、客户地址、客户编号、客户邮箱 100% 完整保留不脱敏
    v_preview = client.get("/api/cohorts/default-delivery/vehicles").get_json()
    item0 = v_preview["items"][0]
    assert item0["vin"] == "LSVPRIVACY0000001"
    assert item0["customer_name"] == "陆云帆"
    assert item0["owner_id"] == "CUST_PRIV_001"
    assert item0["plate"] == "鄂A88990"
    assert item0["phone"] == "138****5678"

    unm = client.get("/api/unmatched").get_json()
    assert unm["items"][0]["vin"] == "LSVPRIVACY0000002"
    assert unm["items"][0]["customer_name"] == "沈知秋"
    assert unm["items"][0]["owner_id"] == "CUST_PRIV_002"

    trial = client.post("/api/rules/preview", json={"rule": saved_rule, "date": "2026-12-30"}).get_json()
    hit = trial["sample_matched"][0]
    assert hit["vin"] == "LSVPRIVACY0000001"
    assert hit["customer_name"] == "陆云帆"
    assert hit["custom_fields"]["客户地址"] == "湖北省武汉市洪山区光谷大道88号1栋"
    assert hit["custom_fields"]["客户邮箱"] == "luyunfan@example.com"
    assert hit["custom_fields"]["联系电话"] == "138****5678"
    assert hit["custom_fields"]["身份证号"] == "420101********123X"
    assert "LSVPRIVACY0000001" in hit["message_preview"]
    assert "陆云帆（CUST_PRIV_001）" in hit["message_preview"]
    assert "湖北省武汉市洪山区光谷大道88号1栋" in hit["message_preview"]
    assert "138****5678" in hit["message_preview"]
    assert "420101********123X" in hit["message_preview"]
    assert "139****4321" in hit["message_preview"]
    assert "110105********4321" in hit["message_preview"]

    # 内部员工收件人只返回姓名与可达状态，绝不暴露 phone 字段
    assert all("phone" not in r for r in hit["recipients"])
    assert any(r["name"] == "李光谷" and r["reachable"] is True for r in hit["recipients"])


def test_weekly_excel_export_masks_phone_and_id_card_and_keeps_full_vin(tmp_path: Path):
    sent_log = {
        "items": [
            {
                "vin": "LSVWEEKLY00000001",
                "store": "猛士汽车武汉光谷服务中心（联系人 13812345678）",
                "store_code": "MSCHUB002",
                "region": "华中区",
                "sent_at": "2026-12-21T09:05:00+08:00",
                "recipients": [
                    {"name": "13987654321", "role": "服务经理"},
                    {"name": "李光谷 42010119900307123X", "role": "督导"},
                ],
            }
        ]
    }
    report = build_weekly_report("2026-12-21", sent_log, [])
    xlsx_path = write_weekly_excel(report, tmp_path / "2026-12-21_weekly.xlsx")

    wb = load_workbook(xlsx_path, data_only=True)
    try:
        all_cells_text: list[str] = []
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                for val in row:
                    if val is not None:
                        all_cells_text.append(str(val))
    finally:
        wb.close()

    joined = "\n".join(all_cells_text)
    _assert_zero_plain_phone_and_id_card(joined, label="weekly_excel")
    # 完整 17 位 VIN 与门店名保留不脱敏，手机号与 18 位身份证号已静默脱敏
    assert "LSVWEEKLY00000001" in joined
    assert "猛士汽车武汉光谷服务中心" in joined
    assert "138****5678" in joined
    assert "420101********123X" in joined
