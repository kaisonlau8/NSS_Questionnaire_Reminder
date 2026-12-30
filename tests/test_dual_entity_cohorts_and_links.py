"""验证 NSS 双实体（人/车）用户分群两步级联选择、无 VIN 车主分群评估与全页面人/车专属档案直链闭环。"""

from __future__ import annotations

import io
import json
import re
import sqlite3
from pathlib import Path

import app as app_module
import nss.cohorts as cohorts_mod
import nss.matching as matching_mod
import nss.paths as paths_mod
import nss.reminder as reminder_mod
import nss.settings as settings_mod


def _make_synthetic_groups_sqlite(db_path: Path) -> Path:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE canonical_stores (
                code TEXT PRIMARY KEY,
                name TEXT,
                region TEXT
            );
            CREATE TABLE owner_profiles (
                owner_id TEXT PRIMARY KEY,
                customer_name TEXT,
                name_masked TEXT,
                phone TEXT,
                primary_store_code TEXT,
                primary_store_name TEXT,
                primary_region TEXT
            );
            CREATE TABLE vehicle_attribution (
                vin TEXT PRIMARY KEY,
                plate_no TEXT,
                owner_id TEXT,
                owner_name TEXT,
                user_id TEXT,
                user_name TEXT,
                aftersales_series TEXT,
                series TEXT,
                model TEXT,
                target_code TEXT,
                own_store_name TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO canonical_stores (code, name, region) VALUES (?, ?, ?)",
            ("MSCHUB002", "猛士汽车武汉光谷服务中心", "华中区"),
        )
        conn.execute(
            "INSERT INTO owner_profiles (owner_id, customer_name, name_masked, phone, primary_store_code, primary_store_name, primary_region) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("CUST_SYN_8001", "陈景明", "陈*明", "13800008001", "MSCHUB002", "猛士汽车武汉光谷服务中心", "华中区"),
        )
        conn.execute(
            "INSERT INTO vehicle_attribution (vin, plate_no, owner_id, owner_name, user_id, user_name, aftersales_series, series, model, target_code, own_store_name) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "LSVSYNTH000008001",
                "鄂A80001",
                "CUST_SYN_8001",
                "陈景明",
                "",
                "",
                "全新M817",
                "全新M817",
                "全新M817 增程版",
                "MSCHUB002",
                "猛士汽车武汉光谷服务中心",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_templates_enforce_two_step_entity_cascade_and_no_backtick_api_literals():
    cli = app_module.app.test_client()
    dash_html = cli.get("/").get_data(as_text=True)
    data_html = cli.get("/data").get_data(as_text=True)
    notif_html = cli.get("/notifications").get_data(as_text=True)

    # 1. 三处两步级联选择器均已就位
    assert 'id="due-entity-filter"' in dash_html and 'id="due-cohort-filter"' in dash_html
    assert 'id="data-entity-select"' in data_html and 'id="data-cohort-select"' in data_html
    assert 'id="ed-entity-type"' in notif_html and 'id="ed-cohort"' in notif_html

    # 2. 直链样式（不折行 + target="_blank" + data-ds-link="off"）与零倒三角、零反引号 /api/
    for html in (dash_html, notif_html):
        assert ".entity-link.is-vin" in html
        assert "white-space: nowrap" in html
        assert 'data-ds-link="off"' in html
        assert "▼" not in html and "▾" not in html
        assert re.search(r"`/api/", html) is None


def test_dual_entity_cohorts_person_base_rules_and_profile_links(tmp_path: Path, monkeypatch):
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
            "managers": [{"name": "李光谷", "open_id": "ou_mgr_wh"}],
            "supervisors": [{"name": "许督导", "open_id": "ou_sup_hz"}],
        }
    ]
    monkeypatch.setattr(app_module, "load_stores", lambda: stores)
    monkeypatch.setattr(matching_mod, "load_stores", lambda: stores)
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")
    monkeypatch.setenv("MHERO_GROUPS_TOKEN", "syn-groups-tok")
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")

    remote_cohorts = [
        {
            "id": "base-person-owners",
            "name": "车主档案",
            "entity_type": "person",
            "entity_label": "人",
            "id_field": "owner_id",
            "id_label": "客户编号",
            "cohort_mode": "base",
            "is_base": True,
            "is_default": False,
            "record_count": 2,
            "updated_at": "2026-12-30 11:30:00",
            "cross_analysis": {"total": 2, "matched": 2, "match_rate": 100.0},
        },
        {
            "id": "base-vehicle-files",
            "name": "车辆档案",
            "entity_type": "vehicle",
            "entity_label": "车",
            "id_field": "vin",
            "id_label": "VIN",
            "cohort_mode": "base",
            "is_base": True,
            "is_default": False,
            "record_count": 1,
            "updated_at": "2026-12-30 11:30:00",
            "cross_analysis": {"total": 1, "matched": 1, "match_rate": 100.0},
        },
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
            "record_count": 1,
            "updated_at": "2026-12-30 11:30:00",
        },
    ]

    person_records = [
        {
            "entity_type": "person",
            "record_key": "OWN_SYN_001",
            "owner_id": "OWN_SYN_001",
            "customer_name": "周明远",
            "vin": "LSVPERSON00000001",
            "plate": "鄂A10001",
            "delivery_date": "2026-11-30",
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "vip_level": "黑金卡",
            "owner_type": "首购车主",
            "customer_type": "个人",
            "store_code": "MSCHUB002",
            "store_name": "猛士汽车武汉光谷服务中心",
            "region": "华中区",
            "in_group": True,
            "owner_url": "https://sso-after-sales.m-hero.com/segments/owners/OWN_SYN_001",
            "vehicle_url": "https://sso-after-sales.m-hero.com/segments/vehicles/LSVPERSON00000001",
        },
        # 无 VIN 的待交车车主记录：绝不能被静默丢弃，且同样可按基准日触发提醒
        {
            "entity_type": "person",
            "record_key": "OWN_SYN_002",
            "owner_id": "OWN_SYN_002",
            "customer_name": "林清雅",
            "vin": "",
            "plate": "",
            "delivery_date": "2026-11-30",
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "vip_level": "白金卡",
            "owner_type": "待交车客户",
            "customer_type": "个人",
            "store_code": "MSCHUB002",
            "store_name": "猛士汽车武汉光谷服务中心",
            "region": "华中区",
            "in_group": False,
        },
    ]

    vehicle_records = [
        {
            "entity_type": "vehicle",
            "record_key": "LSVVEH00000000001",
            "vin": "LSVVEH00000000001",
            "owner_id": "OWN_SYN_009",
            "customer_name": "赵天宇",
            "plate": "鄂A90009",
            "delivery_date": "2026-10-02",
            "series_name": "全新M817",
            "model": "全新M817 HERO",
            "data_type": "客户",
            "store_code": "MSCHUB002",
            "store_name": "猛士汽车武汉光谷服务中心",
            "region": "华中区",
        }
    ]

    def fake_urlopen(req, timeout=15):
        url = req.full_url
        if url.endswith("/api/v1/user-cohorts"):
            return io.BytesIO(json.dumps({"ok": True, "cohorts": remote_cohorts}).encode("utf-8"))
        if url.endswith("/api/v1/user-cohorts/base-person-owners"):
            return io.BytesIO(json.dumps({"ok": True, "cohort": remote_cohorts[0]}).encode("utf-8"))
        if "/api/v1/user-cohorts/base-person-owners/records" in url:
            return io.BytesIO(json.dumps({"ok": True, "records": person_records, "updated_at": "2026-12-30 11:30:00"}).encode("utf-8"))
        if url.endswith("/api/v1/user-cohorts/default-delivery"):
            return io.BytesIO(json.dumps({"ok": True, "cohort": remote_cohorts[2]}).encode("utf-8"))
        if "/api/v1/user-cohorts/default-delivery/records" in url:
            return io.BytesIO(json.dumps({"ok": True, "records": vehicle_records, "updated_at": "2026-12-30 11:30:00"}).encode("utf-8"))
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = app_module.app.test_client()

    # 1. /api/cohorts 暴露完整双实体契约与 ?entity_type=person|vehicle 过滤
    cohorts_json = client.get("/api/cohorts").get_json()
    by_id = {c["id"]: c for c in cohorts_json["cohorts"]}
    assert by_id["base-person-owners"]["entity_type"] == "person"
    assert by_id["base-person-owners"]["entity_label"] == "人"
    assert by_id["base-person-owners"]["id_field"] == "owner_id"
    assert by_id["base-person-owners"]["is_base"] is True
    assert by_id["base-vehicle-files"]["entity_type"] == "vehicle"
    assert by_id["base-vehicle-files"]["is_base"] is True
    assert by_id["default-delivery"]["entity_type"] == "vehicle"
    assert cohorts_json["entities_summary"]["person"]["base_id"] == "base-person-owners"
    assert cohorts_json["entities_summary"]["vehicle"]["base_id"] == "base-vehicle-files"
    person_only = client.get("/api/cohorts?entity_type=person").get_json()
    assert [c["id"] for c in person_only["cohorts"]] == ["base-person-owners"]
    assert client.get("/api/cohorts?entity_type=invalid").status_code == 400

    # 2. /api/cohorts/base-person-owners/vehicles 保留无 VIN 车主记录并生成人/车直链
    p_preview = client.get("/api/cohorts/base-person-owners/vehicles", headers={"Host": "sso-after-sales.m-hero.com"}).get_json()
    assert p_preview["cohort"]["entity_type"] == "person"
    assert p_preview["summary"]["total"] == 2
    assert len(p_preview["items"]) == 2
    rec1, rec2 = p_preview["items"][0], p_preview["items"][1]
    assert rec1["owner_id"] == "OWN_SYN_001" and rec1["customer_name"] == "周明远"
    assert rec1["owner_url"] == "https://sso-after-sales.m-hero.com/segments/owners/OWN_SYN_001"
    assert rec1["vehicle_url"] == "https://sso-after-sales.m-hero.com/segments/vehicles/LSVPERSON00000001"
    assert rec2["owner_id"] == "OWN_SYN_002" and rec2["vin"] == ""
    assert rec2["owner_url"] == "https://sso-after-sales.m-hero.com/segments/owners/OWN_SYN_002"
    assert rec2["vehicle_url"] == ""

    # 3. 新建基于「人 -> 车主档案」的提醒规则（+30 天），试算与到期列表同时命中 2 位车主（含无 VIN 待交车车主）
    person_rule_payload = {
        "name": "车主档案30天专属关怀",
        "entity_type": "person",
        "cohort_id": "base-person-owners",
        "enabled": True,
        "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "10:00"},
        "conditions": [{"field": "customer_name", "op": "is_not_empty"}],
        "delivery_mode": "notify",
        "msg_format": "card",
        "recipient_roles": ["store"],
        "title_template": "车主回访提醒 · {客户姓名}",
        "body_template": "客户：{客户姓名}（{客户编号}）\n门店：{门店名称}\n请及时开展30天专属回访。",
    }
    r_save = client.post("/api/notifications/rules", json=person_rule_payload)
    assert r_save.status_code == 200
    saved_rule = r_save.get_json()["rule"]
    assert saved_rule["entity_type"] == "person"
    assert saved_rule["cohort_id"] == "base-person-owners"

    r_trial = client.post(
        "/api/rules/preview",
        json={"rule": saved_rule, "date": "2026-12-30", "limit": 10},
    ).get_json()
    assert r_trial["eligible_count"] == 2
    assert {x["owner_id"] for x in r_trial["sample_matched"]} == {"OWN_SYN_001", "OWN_SYN_002"}
    assert all(x["owner_url"].endswith(x["owner_id"]) for x in r_trial["sample_matched"])

    # 按 entity_type 筛选 /api/due：person 命中 2 条车主记录，vehicle 命中 1 条车辆记录
    due_person = client.get("/api/due?date=2026-12-30&entity_type=person", headers={"Host": "sso-after-sales.m-hero.com"}).get_json()
    assert due_person["count"] == 2
    assert {x["owner_id"] for x in due_person["items"]} == {"OWN_SYN_001", "OWN_SYN_002"}
    assert any("周明远（OWN_SYN_001）" in x["message_preview"] for x in due_person["items"])
    assert any("林清雅（OWN_SYN_002）" in x["message_preview"] for x in due_person["items"])

    due_vehicle = client.get("/api/due?date=2026-12-30&entity_type=vehicle", headers={"Host": "sso-after-sales.m-hero.com"}).get_json()
    assert due_vehicle["count"] == 1
    assert due_vehicle["items"][0]["vin"] == "LSVVEH00000000001"
    assert due_vehicle["items"][0]["owner_url"] == "https://sso-after-sales.m-hero.com/segments/owners/OWN_SYN_009"
    assert due_vehicle["items"][0]["vehicle_url"] == "https://sso-after-sales.m-hero.com/segments/vehicles/LSVVEH00000000001"


def test_local_fallback_vehicles_backfill_owner_and_vehicle_links_from_groups_sqlite(tmp_path: Path, monkeypatch):
    """验证本地兜底无 owner_id 的车辆记录通过 mhero_auth.store_groups.lookup_vehicles_owners 自动补齐车主与直链。"""
    db_path = _make_synthetic_groups_sqlite(tmp_path / "store_groups.sqlite3")
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(db_path))
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")
    monkeypatch.delenv("MHERO_GROUPS_URL", raising=False)
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")
    monkeypatch.setattr(paths_mod, "NOTIFY_RULES_PATH", tmp_path / "heroclaw_notify_rules.json")
    monkeypatch.setattr(cohorts_mod, "COHORTS_CACHE_PATH", tmp_path / "cohorts_cache.json")
    monkeypatch.setattr(cohorts_mod, "COHORTS_RECORDS_CACHE_DIR", tmp_path / "cohorts_records")
    cohorts_mod.clear_cohorts_memory_cache()

    local_vehicles = [
        {
            "vin": "LSVSYNTH000008001",
            "delivery_date": "2026-10-02",
            "due_date": "2026-12-30",
            "store": "未知旧店",
            "store_code": "UNMAPPED_CODE",
            "series_name": "全新M817",
            "data_type": "客户",
        }
    ]
    monkeypatch.setattr(cohorts_mod, "load_vehicles", lambda: [dict(v) for v in local_vehicles])
    monkeypatch.setattr(app_module, "_REAL_APP_LOAD_VEHICLES", app_module.load_vehicles)
    monkeypatch.setattr(matching_mod, "load_stores", lambda: [])

    client = app_module.app.test_client()

    # 1. /api/cohorts/default-delivery/vehicles 自动反查补齐陈景明 + 人/车直链
    v_json = client.get("/api/cohorts/default-delivery/vehicles", headers={"Host": "sso-after-sales.m-hero.com"}).get_json()
    assert len(v_json["items"]) == 1
    row = v_json["items"][0]
    assert row["vin"] == "LSVSYNTH000008001"
    assert row["owner_id"] == "CUST_SYN_8001"
    assert row["customer_name"] == "陈景明"
    assert row["vehicle_url"] == "https://sso-after-sales.m-hero.com/segments/vehicles/LSVSYNTH000008001"
    assert row["owner_url"] == "https://sso-after-sales.m-hero.com/segments/owners/CUST_SYN_8001"

    # 2. /api/unmatched 完整保留未脱敏 17 位 VIN 与车主姓名，并提供真实人/车专属档案直链
    unm_json = client.get("/api/unmatched", headers={"Host": "sso-after-sales.m-hero.com"}).get_json()
    assert unm_json["count"] == 1
    unm_item = unm_json["items"][0]
    assert unm_item["vin"] == "LSVSYNTH000008001"
    assert unm_item["full_vin"] == "LSVSYNTH000008001"
    assert unm_item["owner_id"] == "CUST_SYN_8001"
    assert unm_item["customer_name"] == "陈景明"
    assert unm_item["vehicle_url"] == "https://sso-after-sales.m-hero.com/segments/vehicles/LSVSYNTH000008001"
    assert unm_item["owner_url"] == "https://sso-after-sales.m-hero.com/segments/owners/CUST_SYN_8001"
