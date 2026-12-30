"""验证 NSS「人 / 车 / 门店」三实体选群、门店分群自动关联展开、全页面门店直链与单店详情页 /stores/<store_code>。"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import app as app_module
import nss.cohorts as cohorts_mod
import nss.matching as matching_mod
import nss.paths as paths_mod
import nss.reminder as reminder_mod
import nss.settings as settings_mod


def test_templates_support_three_entities_and_store_links():
    cli = app_module.app.test_client()
    dash_html = cli.get("/").get_data(as_text=True)
    data_html = cli.get("/data").get_data(as_text=True)
    notif_html = cli.get("/notifications").get_data(as_text=True)

    for html in (dash_html, data_html, notif_html):
        assert '<option value="vehicle">车（VIN）</option>' in html
        assert '<option value="person">人（客户编号）</option>' in html
        assert '<option value="store">门店（门店编码）</option>' in html
        assert "▼" not in html and "▾" not in html
        assert 'class="ant-page-header-sub"' not in html
        assert re.search(r"`/api/", html) is None

    assert "renderStoreLinkHtml" in dash_html
    assert 'href="/stores/' in dash_html
    assert 'href="/stores/' in notif_html


def test_store_entity_cohort_expansion_rules_and_single_store_routes(tmp_path: Path, monkeypatch):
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
            "managers": [{"name": "李光谷", "open_id": "ou_mgr_wh", "phone": "13500001111"}],
            "supervisors": [{"name": "许督导", "open_id": "ou_sup_hz", "phone": "13600002222"}],
        },
        {
            "code": "MSCHUB009",
            "name": "猛士汽车长沙麓谷服务中心",
            "region": "华中区",
            "managers": [{"name": "周长沙", "open_id": "ou_mgr_cs", "phone": "13700003333"}],
            "supervisors": [{"name": "许督导", "open_id": "ou_sup_hz", "phone": "13600002222"}],
        },
    ]
    monkeypatch.setattr(app_module, "load_stores", lambda: stores)
    monkeypatch.setattr(matching_mod, "load_stores", lambda: stores)
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")
    monkeypatch.setenv("MHERO_GROUPS_TOKEN", "syn-store-tok")
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")

    # 写入一条历史发送日志供单店页面核验
    (tmp_path / "sent_log.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "key": "default-nss-90d:LSVSTORE000000001:2026-12-29",
                        "vin": "LSVSTORE000000001",
                        "owner_id": "OWN_ST_001",
                        "customer_name": "韩牧之",
                        "store_code": "MSCHUB002",
                        "due_date": "2026-12-29",
                        "sent_at": "2026-12-29 09:01:02",
                        "rule_id": "default-nss-90d",
                        "rule_name": "90天NSS调研前日提醒",
                        "recipients": [{"name": "李光谷", "open_id": "ou_mgr_wh", "phone": "13500001111"}],
                        "feishu_tasks": {"ou_mgr_wh": "task_guid_1"},
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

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
            "updated_at": "2026-12-30 14:00:00",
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
            "record_count": 3,
            "updated_at": "2026-12-30 14:00:00",
        },
        {
            "id": "base-store-directory",
            "name": "门店档案",
            "entity_type": "store",
            "entity_label": "门店",
            "id_field": "store_code",
            "id_label": "门店编码",
            "cohort_mode": "base",
            "is_base": True,
            "is_default": False,
            "record_count": 2,
            "updated_at": "2026-12-30 14:00:00",
        },
        {
            "id": "store-pilot-campaign",
            "name": "冬季关怀试点门店",
            "entity_type": "store",
            "entity_label": "门店",
            "id_field": "store_code",
            "id_label": "门店编码",
            "cohort_mode": "upload",
            "is_base": False,
            "is_default": False,
            "record_count": 2,
            "custom_headers": ["专项等级"],
            "updated_at": "2026-12-30 14:00:00",
        },
    ]

    delivery_records = [
        {
            "entity_type": "vehicle",
            "record_key": "LSVSTORE000000001",
            "vin": "LSVSTORE000000001",
            "owner_id": "OWN_ST_001",
            "customer_name": "韩牧之",
            "plate": "鄂A66001",
            "delivery_date": "2026-10-02",
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
            "store_code": "MSCHUB002",
            "store_name": "猛士汽车武汉光谷服务中心",
            "region": "华中区",
        },
        {
            "entity_type": "vehicle",
            "record_key": "LSVSTORE000000002",
            "vin": "LSVSTORE000000002",
            "owner_id": "OWN_ST_002",
            "customer_name": "程若雪",
            "plate": "湘A66002",
            "delivery_date": "2026-10-02",
            "series_name": "全新M817",
            "model": "全新M817 HERO",
            "data_type": "客户",
            "store_code": "MSCHUB009",
            "store_name": "猛士汽车长沙麓谷服务中心",
            "region": "华中区",
        },
        {
            "entity_type": "vehicle",
            "record_key": "LSVSTORE000000003",
            "vin": "LSVSTORE000000003",
            "owner_id": "OWN_ST_003",
            "customer_name": "顾怀安",
            "plate": "粤B66003",
            "delivery_date": "2026-10-02",
            "series_name": "全新M817",
            "model": "全新M817 HERO",
            "data_type": "客户",
            "store_code": "UNMAPPED_777",
            "store_name": "深圳未映射旧店",
            "region": "",
        },
    ]

    pilot_store_records = [
        {
            "entity_type": "store",
            "record_key": "MSCHUB002",
            "store_code": "MSCHUB002",
            "store_name": "猛士汽车武汉光谷服务中心",
            "region": "华中区",
            "store_type": "直营店",
            "store_func": "交付服务中心",
            "supervisor_name": "许督导",
            "tech_director": "华中技术大区",
            "city": "武汉市",
            "joined_at": "2025-05-01",
            "custom_fields": {"专项等级": "S级"},
        },
        {
            "entity_type": "store",
            "record_key": "MSCHUB009",
            "store_code": "MSCHUB009",
            "store_name": "猛士汽车长沙麓谷服务中心",
            "region": "华中区",
            "store_type": "代理店",
            "store_func": "用户中心",
            "supervisor_name": "许督导",
            "tech_director": "华中技术大区",
            "city": "长沙市",
            "joined_at": "2025-08-15",
            "custom_fields": {"专项等级": "A级"},
        },
    ]

    def fake_urlopen(req, timeout=15):
        url = req.full_url
        if url.endswith("/api/v1/user-cohorts"):
            return io.BytesIO(json.dumps({"ok": True, "cohorts": remote_cohorts}).encode("utf-8"))
        for c in remote_cohorts:
            if url.endswith(f"/api/v1/user-cohorts/{c['id']}"):
                return io.BytesIO(json.dumps({"ok": True, "cohort": c}).encode("utf-8"))
        if "/api/v1/user-cohorts/default-delivery/records" in url:
            return io.BytesIO(
                json.dumps({"ok": True, "records": delivery_records, "updated_at": "2026-12-30 14:00:00"}).encode("utf-8")
            )
        if "/api/v1/user-cohorts/store-pilot-campaign/records" in url:
            return io.BytesIO(
                json.dumps({"ok": True, "records": pilot_store_records, "updated_at": "2026-12-30 14:00:00"}).encode("utf-8")
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = app_module.app.test_client()

    # 1. /api/cohorts 支持三实体汇总与 ?entity_type=store 过滤
    c_all = client.get("/api/cohorts").get_json()
    assert set(c_all["entities_summary"].keys()) == {"person", "vehicle", "store"}
    assert c_all["entities_summary"]["store"]["base_id"] == "base-store-directory"
    c_store = client.get("/api/cohorts?entity_type=store").get_json()
    assert [x["id"] for x in c_store["cohorts"]] == ["base-store-directory", "store-pilot-campaign"]

    # 2. 门店分群在 /api/cohorts/<id>/vehicles 中自动展开为命中门店下的回访车辆，并携带 matched_store_code 与 store_url
    s_prev = client.get(
        "/api/cohorts/store-pilot-campaign/vehicles",
        headers={"Host": "sso-after-sales.m-hero.com"},
    ).get_json()
    assert s_prev["cohort"]["entity_type"] == "store"
    assert s_prev["cohort"]["entity_label"] == "门店"
    assert s_prev["summary"]["total"] == 2
    assert {x["vin"] for x in s_prev["items"]} == {"LSVSTORE000000001", "LSVSTORE000000002"}
    assert s_prev["items"][0]["matched_store_code"] in {"MSCHUB002", "MSCHUB009"}
    assert s_prev["items"][0]["store_url"].startswith("https://sso-after-sales.m-hero.com/nss/stores/MSCHUB00")

    # 校验未匹配门店记录的 matched_store_code 为空，不会生成死链
    d_prev = client.get("/api/cohorts/default-delivery/vehicles").get_json()
    by_vin = {x["vin"]: x for x in d_prev["items"]}
    assert by_vin["LSVSTORE000000001"]["matched_store_code"] == "MSCHUB002"
    assert by_vin["LSVSTORE000000003"]["unmatched"] is True
    assert by_vin["LSVSTORE000000003"]["matched_store_code"] == ""
    assert by_vin["LSVSTORE000000003"]["store_url"] == ""

    # 3. 门店分群的 /api/rules/schema 自动暴露 store:门店类型、store:门店功能、store:专项等级 等字段
    schema_json = client.get("/api/rules/schema?cohort_id=store-pilot-campaign").get_json()
    assert schema_json["dynamic_prefix"] == "store:"
    f_keys = {f["key"] for f in schema_json["fields"]}
    assert "store:门店类型" in f_keys
    assert "store:门店功能" in f_keys
    assert "store:专项等级" in f_keys

    # 4. 创建绑定「门店」实体分群且按 store:专项等级 == "S级" 筛选的通知规则，试算与 /api/due?entity_type=store 精准命中武汉光谷店车辆
    save_r = client.post(
        "/api/notifications/rules",
        json={
            "name": "冬季试点S级直营店专属提醒",
            "entity_type": "store",
            "cohort_id": "store-pilot-campaign",
            "enabled": True,
            "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:30"},
            "conditions": [{"field": "store:专项等级", "op": "eq", "value": "S级"}],
            "delivery_mode": "notify",
            "msg_format": "card",
            "recipient_roles": ["store"],
            "title_template": "试点门店回访 · {门店名称}",
            "body_template": "门店：{门店名称}（{store:门店类型} · {store:专项等级}）\n车架号：{车架号}\n客户：{客户姓名}",
        },
    )
    assert save_r.status_code == 200
    saved_rule = save_r.get_json()["rule"]
    assert saved_rule["entity_type"] == "store"

    trial = client.post("/api/rules/preview", json={"rule": saved_rule, "date": "2026-12-30"}).get_json()
    assert trial["eligible_count"] == 1
    hit = trial["sample_matched"][0]
    assert hit["vin"] == "LSVSTORE000000001"
    assert hit["matched_store_code"] == "MSCHUB002"
    assert "直营店 · S级" in hit["message_preview"]

    due_store = client.get("/api/due?date=2026-12-30&entity_type=store").get_json()
    assert due_store["count"] == 1
    assert due_store["items"][0]["vin"] == "LSVSTORE000000001"

    # 5. 验证单店路由 GET /stores/<store_code> 与 GET /api/stores/<store_code>（含 7 系统切换栏 + 人/车直链 + 无员工手机号）
    api_st = client.get(
        "/api/stores/mschub002?date=2026-12-30",
        headers={"Host": "sso-after-sales.m-hero.com"},
    ).get_json()
    assert api_st["ok"] is True and api_st["found"] is True
    assert api_st["store"]["code"] == "MSCHUB002"
    assert api_st["store"]["name"] == "猛士汽车武汉光谷服务中心"
    assert api_st["store"]["supervisor_name"] == "许督导"
    assert api_st["store"]["service_manager_names"] == ["李光谷"]
    assert len(api_st["cross_links"]) == 7
    active_links = [x for x in api_st["cross_links"] if x["active"]]
    assert len(active_links) == 1 and active_links[0]["id"] == "nss"
    assert active_links[0]["url"] == "https://sso-after-sales.m-hero.com/nss/stores/MSCHUB002"
    assert api_st["kpis"]["vehicle_total"] == 1
    assert api_st["kpis"]["due_today_count"] >= 1
    assert api_st["kpis"]["sent_total_count"] == 1
    assert "13500001111" not in json.dumps(api_st, ensure_ascii=False)
    assert "13600002222" not in json.dumps(api_st, ensure_ascii=False)

    page_resp = client.get(
        "/stores/MSCHUB002?date=2026-12-30",
        headers={"Host": "sso-after-sales.m-hero.com"},
    )
    assert page_resp.status_code == 200
    page_html = page_resp.get_data(as_text=True)
    assert "猛士汽车武汉光谷服务中心" in page_html
    assert "https://sso-after-sales.m-hero.com/segments/stores/MSCHUB002" in page_html
    assert "https://sso-after-sales.m-hero.com/contacts/stores/MSCHUB002" in page_html
    assert "https://sso-after-sales.m-hero.com/timeout/stores/MSCHUB002" in page_html
    assert "https://sso-after-sales.m-hero.com/report/stores/MSCHUB002" in page_html
    assert "https://sso-after-sales.m-hero.com/nss/stores/MSCHUB002" in page_html
    assert "https://sso-after-sales.m-hero.com/accident/stores/MSCHUB002" in page_html
    assert "https://sso-after-sales.m-hero.com/vip/stores/MSCHUB002" in page_html
    assert "https://sso-after-sales.m-hero.com/segments/vehicles/LSVSTORE000000001" in page_html
    assert "https://sso-after-sales.m-hero.com/segments/owners/OWN_ST_001" in page_html
    assert "▼" not in page_html and "▾" not in page_html
    assert 'class="ant-page-header-sub"' not in page_html

    # 模拟公网 /nss/ Nginx sub_filter 重写后绝无 /nss/https:// 或双前缀
    rewritten = page_html.replace('href="/', 'href="/nss/')
    assert "/nss/https://" not in rewritten
    assert "/nss/nss/" not in rewritten

    # 6. 未知门店码返回 HTTP 200 干净空态页并保留 7 系统切换栏
    unk_resp = client.get("/stores/UNKNOWN_CODE_999", headers={"Host": "sso-after-sales.m-hero.com"})
    assert unk_resp.status_code == 200
    unk_html = unk_resp.get_data(as_text=True)
    assert "UNKNOWN_CODE_999" in unk_html
    assert "https://sso-after-sales.m-hero.com/segments/stores/UNKNOWN_CODE_999" in unk_html
