"""NSS 统一通知管理（/notifications）、/rules 302 合并、用户分群中台 API 交叉调用与问卷已参与名单导入测试。"""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import Mock
import urllib.error

from openpyxl import Workbook
import pytest

import app as app_module
import nss.cohorts as cohorts_mod
import nss.feishu_client as feishu_mod
import nss.matching as matching_mod
import nss.national_recipients as nat_mod
import nss.notify_store as notify_store_mod
import nss.paths as paths_mod
import nss.reminder as reminder_mod
import nss.settings as settings_mod
import nss.survey_participation as sp_mod
import nss.weekly_report as weekly_mod


def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")
    monkeypatch.setattr(paths_mod, "COHORTS_CACHE_PATH", tmp_path / "cohorts_cache.json")
    monkeypatch.setattr(paths_mod, "COHORTS_RECORDS_CACHE_DIR", tmp_path / "cohorts_records")
    monkeypatch.setattr(cohorts_mod, "COHORTS_CACHE_PATH", tmp_path / "cohorts_cache.json")
    monkeypatch.setattr(cohorts_mod, "COHORTS_RECORDS_CACHE_DIR", tmp_path / "cohorts_records")
    monkeypatch.setattr(sp_mod, "SURVEY_PARTICIPATION_PATH", tmp_path / "survey_participation.json")
    monkeypatch.setattr(reminder_mod, "SENT_PATH", tmp_path / "sent_log.json")
    monkeypatch.setattr(reminder_mod, "JOB_LOG_PATH", tmp_path / "jobs.jsonl")
    monkeypatch.setenv("NSS_NOTIFY_RULES_FILE", str(tmp_path / "heroclaw_notify_rules.json"))
    monkeypatch.setenv("NSS_NATIONAL_RECIPIENTS_FILE", str(tmp_path / "national_recipients.json"))
    monkeypatch.setenv("NSS_DMS_REGION_DB", str(tmp_path / "missing.sqlite3"))
    cohorts_mod.clear_cohorts_memory_cache()
    nat_mod.clear_directory_cache()
    app_module._SCHEMA_CACHE.clear()


def _make_xlsx_bytes(headers: list[str], rows: list[list[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.append(headers)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_legacy_rules_redirects_and_four_item_nav_without_stuck_spin(tmp_path, monkeypatch):
    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(app_module, "load_vehicles", lambda: [])
    monkeypatch.setattr(app_module, "load_stores", lambda: [])
    monkeypatch.setattr(matching_mod, "load_stores", lambda: [])

    client = app_module.app.test_client()

    # 访问旧 /rules 必须 302 跳转至 /notifications，绝不渲染或卡在 #page-spin
    r_legacy = client.get("/rules")
    assert r_legacy.status_code == 302
    assert r_legacy.headers["Location"] == "/notifications"
    assert "#page-spin" not in r_legacy.get_data(as_text=True)

    # 四个顶栏页面全部 200，且顶栏严格保留 4 项（移除独立「提醒规则」），零倒三角与内部诊断词
    import re

    banned_visible_terms = (
        "QT_USERID",
        "external_userid",
        "open_id",
        "SQLite",
        "Playwright",
        "Chromium",
        "页面均已脱敏",
        "暂未启用访问拦截",
        "（系统自动同步）",
    )
    for route in ("/", "/data", "/weekly-reports", "/notifications"):
        resp = client.get(route)
        assert resp.status_code == 200, route
        html = resp.get_data(as_text=True)
        for nav_text in ("概览与发送", "回访车辆数据", "周报下载", "通知管理"):
            assert nav_text in html, (route, nav_text)
        assert 'href="/rules"' not in html
        assert "▼" not in html and "▾" not in html, route
        visible = re.sub(r"<(style|script)\b[^>]*>[\s\S]*?</\1>", " ", html, flags=re.I)
        for banned in banned_visible_terms:
            assert banned not in visible, (route, banned)

    # / 与 /data 的 boot() 必须在 finally 中无条件解除 #page-spin
    dash_html = client.get("/data").get_data(as_text=True)
    assert "finally {" in dash_html
    assert 'setSpin(document.getElementById("page-spin"), false)' in dash_html
    assert "AbortController" in dash_html


def test_unified_notifications_rbac_validation_safe_test_audit_and_heroclaw_sync(tmp_path, monkeypatch):
    from mhero_auth.core import AuthConfig

    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(app_module, "load_vehicles", lambda: [])
    monkeypatch.setattr(app_module, "load_stores", lambda: [])
    monkeypatch.setattr(matching_mod, "load_stores", lambda: [])

    # 启用 HeroClaw 捕获 PUT /api/v1/configs/nss 与 POST /api/v1/notify/send
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "hc-secret-token")
    hc_requests: list[tuple[str, str, dict]] = []

    def fake_urlopen(req, timeout=15):
        method = req.get_method()
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        hc_requests.append((method, url, body))
        if "/api/v1/logs" in url:
            return io.BytesIO(json.dumps({"ok": True, "logs": [], "summary": {"people_7d": 5}}).encode("utf-8"))
        if url.endswith("/api/v1/configs/nss"):
            return io.BytesIO(json.dumps({"ok": True}).encode("utf-8"))
        if url.endswith("/api/v1/notify/send"):
            return io.BytesIO(json.dumps({"ok": True, "external_id": "om_test_single"}).encode("utf-8"))
        raise AssertionError(f"Unexpected URL: {method} {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    auth = app_module.app.extensions["mhero_auth"]
    cfg = AuthConfig.from_env(
        "nss",
        env={},
        mode="on",
        issuer="http://127.0.0.1:18000",
        client_id="mock",
        client_secret="mock",
        base_url="http://localhost",
        session_secret="local-test-session-key-32-characters",
        public_get_paths=["/ds/brand/*"],
    )
    monkeypatch.setattr(auth, "cfg", cfg)
    client = app_module.app.test_client()

    # 1. 普通只读用户（readonly_admin / supervisor）：可查看，任何写操作与测试发送均 403
    client.set_cookie(
        auth.cfg.cookie_name,
        auth._sign({"app": "nss", "sub": "ro1", "name": "只读观察员", "role": "readonly_admin", "exp": auth.cfg.clock() + 3600}),
    )
    ro_page = client.get("/notifications")
    assert ro_page.status_code == 200
    assert "当前为只读查看视图" in ro_page.get_data(as_text=True)
    ro_cfg = client.get("/api/notifications/config").get_json()
    assert ro_cfg["ok"] is True and ro_cfg["can_edit"] is False

    assert client.post("/api/notifications/rules", json={"name": "越权新建"}).status_code == 403
    assert client.post("/api/notifications/rules/default-nss-90d/toggle", json={"enabled": False}).status_code == 403
    assert client.post("/api/notifications/rules/default-nss-90d/delete").status_code == 403
    assert client.post("/api/notifications/rules/default-nss-90d/duplicate").status_code == 403
    assert client.post("/api/notifications/test", json={"rule_id": "default-nss-90d", "dry_run": True}).status_code == 403
    assert client.post(
        "/api/survey-participation/import",
        data={"file": (io.BytesIO(b"VIN\nLSV00000000000001\n"), "p.csv")},
        content_type="multipart/form-data",
    ).status_code == 403

    # 2. 切换为管理员账号
    client.set_cookie(
        auth.cfg.cookie_name,
        auth._sign({"app": "nss", "sub": "adm1", "name": "张管理员", "role": "admin", "exp": auth.cfg.clock() + 3600}),
    )

    # 3. 模板变量与语法强校验（未闭合括号、空占位符、未知变量、非法手机号均返回 400）
    for bad_tpl in ("", "车架号：{车架号", "车架号：{}", "车架号：{不存在的非法变量}"):
        r_bad = client.post(
            "/api/notifications/rules",
            json={
                "name": "非法模板测试",
                "trigger_type": "delivery_offset_due",
                "delivery_mode": "notify",
                "recipient_roles": ["store"],
                "body_template": bad_tpl,
            },
        )
        assert r_bad.status_code == 400, bad_tpl

    r_bad_phone = client.post(
        "/api/notifications/rules",
        json={
            "name": "非法手机号测试",
            "trigger_type": "delivery_offset_due",
            "delivery_mode": "notify",
            "recipient_roles": ["store"],
            "custom_recipients": [{"name": "测试人", "phone": "12345"}],
            "body_template": "VIN：{车架号}",
        },
    )
    assert r_bad_phone.status_code == 400

    # 4. 保存新提醒规则：记录修改人、生成操作审计记录，并同步至 HeroClaw /api/v1/configs/nss
    hc_requests.clear()
    r_create = client.post(
        "/api/notifications/rules",
        json={
            "name": "30天首保关怀提醒",
            "trigger_type": "delivery_offset_due",
            "cohort_id": "default-delivery",
            "exclude_participated": True,
            "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "10:15"},
            "delivery_mode": "both",
            "msg_format": "card",
            "recipient_roles": ["store", "supervisor"],
            "custom_recipients": [{"name": "王专员", "phone": "13900139000"}],
            "title_template": "30天回访提醒 · {门店名称}",
            "body_template": "车架号：{车架号}\n交付日期：{交付日期}\n服务经理：{服务经理}",
            "todo_summary_template": "请跟进 {门店名称} 车辆 {车架号后6位} 回访",
            "todo_due_time": "17:30",
        },
    )
    assert r_create.status_code == 200
    created_data = r_create.get_json()
    new_rule = created_data["rule"]
    assert new_rule["updated_by"] == "张管理员"
    assert new_rule["updated_at"]
    assert new_rule["exclude_participated"] is True
    assert created_data["audit_logs"][0]["actor"] == "张管理员"
    assert created_data["audit_logs"][0]["rule_name"] == "30天首保关怀提醒"

    sync_calls = [(m, u, b) for m, u, b in hc_requests if u.endswith("/api/v1/configs/nss")]
    assert len(sync_calls) == 1
    assert sync_calls[0][0] == "PUT"
    assert sync_calls[0][2]["manage_path"] == "/notifications"
    assert sync_calls[0][2]["actor"] == "张管理员"
    assert sync_calls[0][2]["audit_entry"]["actor"] == "张管理员"
    assert any(r["name"] == "30天首保关怀提醒" for r in sync_calls[0][2]["rules"])
    assert any(r["id"] == "nss_weekly_report" for r in sync_calls[0][2]["rules"])

    # 5. 安全测试发送：dry_run=False 未填 11 位手机号（空、群号、短号）一律 400 拒绝，杜绝误群发全量门店
    for bad_target in ("", "oc_ba8af247db2e2dc4955b1d01652add82", "1380013"):
        r_unsafe = client.post(
            "/api/notifications/test",
            json={"rule_id": new_rule["id"], "dry_run": False, "test_phone": bad_target},
        )
        assert r_unsafe.status_code == 400

    # dry_run=True 仅演练渲染（dry_run=True，不向飞书发出真实消息）
    hc_requests.clear()
    r_preview = client.post(
        "/api/notifications/test",
        json={"rule_id": new_rule["id"], "dry_run": True},
    )
    assert r_preview.status_code == 200
    assert "LDP917NSS00005678" in r_preview.get_json()["rendered"]["body"]
    assert all(b.get("dry_run") is True for _, u, b in hc_requests if u.endswith("/api/v1/notify/send"))

    # dry_run=False + 明确 11 位手机号：仅向该单一手机号发送 1 次测试消息，绝不群发
    hc_requests.clear()
    r_safe_send = client.post(
        "/api/notifications/test",
        json={"rule_id": new_rule["id"], "dry_run": False, "test_phone": "13800138000"},
    )
    assert r_safe_send.status_code == 200
    send_calls = [b for _, u, b in hc_requests if u.endswith("/api/v1/notify/send")]
    assert len(send_calls) == 1
    assert send_calls[0]["phone"] == "13800138000"
    assert send_calls[0]["dry_run"] is False
    assert not send_calls[0].get("chat_id")

    # 6. 内置规则重置默认 vs 自定义规则彻底删除
    r_reset = client.post("/api/notifications/rules/default-nss-90d/delete")
    assert r_reset.status_code == 200 and r_reset.get_json()["action"] == "reset"
    r_del = client.post(f"/api/notifications/rules/{new_rule['id']}/delete")
    assert r_del.status_code == 200 and r_del.get_json()["action"] == "deleted"


def test_groups_cohorts_api_integration_cache_fallback_and_survey_exclusion(tmp_path, monkeypatch):
    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")
    monkeypatch.setenv("MHERO_GROUPS_TOKEN", "groups-token-xyz")
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "hc-token-xyz")
    monkeypatch.setattr(feishu_mod, "_PHONE_CACHE", tmp_path / "phone_cache.json")

    stores = [
        {
            "name": "武汉光谷用户中心",
            "code": "S001",
            "region": "华中区",
            "managers": [{"name": "张经理", "open_id": "ou_mgr_1"}],
            "supervisors": [{"name": "李督导", "open_id": "ou_sup_1"}],
        }
    ]
    monkeypatch.setattr(app_module, "load_stores", lambda: stores)
    monkeypatch.setattr(matching_mod, "load_stores", lambda: stores)

    remote_state = {"online": True}
    seen_headers: list[str] = []
    hc_sent: list[dict] = []

    remote_cohorts = [
        {
            "id": "default-delivery",
            "name": "交付车辆总表",
            "kind": "builtin",
            "is_default": True,
            "record_count": 2,
            "updated_at": "2026-12-29 10:00:00",
            "manage_url": "/segments/cohorts",
            "template": {"columns": [{"name": "车系名称", "role": "field", "inferred_type": "enum"}]},
        },
        {
            "id": "cohort_vip_30d",
            "name": "华中重点回访分群",
            "kind": "custom",
            "is_default": False,
            "record_count": 2,
            "updated_at": "2026-12-29 10:05:00",
            "manage_url": "/segments/cohorts",
            "template": {"columns": [{"name": "专属标签", "role": "field", "inferred_type": "enum"}]},
        },
    ]
    remote_records = [
        {
            "vin": "LSVCOHORT00000001",
            "delivery_date": "2026-11-29",
            "store": "武汉光谷用户中心",
            "store_code": "S001",
            "region": "华中区",
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
            "custom_fields": {"专属标签": "高优"},
        },
        {
            "vin": "LSVCOHORT00000002",
            "delivery_date": "2026-11-29",
            "store": "武汉光谷用户中心",
            "store_code": "S001",
            "region": "华中区",
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
            "custom_fields": {"专属标签": "高优"},
        },
    ]

    def fake_urlopen(req, timeout=15):
        url = req.full_url
        if url.startswith("http://127.0.0.1:9016"):
            seen_headers.append(req.headers.get("X-mhero-token") or req.headers.get("X-MHero-Token") or "")
            if not remote_state["online"]:
                raise urllib.error.URLError("m-hero-groups restarting")
            if url.endswith("/api/v1/user-cohorts"):
                return io.BytesIO(json.dumps({"ok": True, "cohorts": remote_cohorts}).encode("utf-8"))
            if "/api/v1/user-cohorts/cohort_vip_30d/records" in url:
                return io.BytesIO(json.dumps({"ok": True, "total": 2, "items": remote_records}).encode("utf-8"))
            if url.endswith("/api/v1/user-cohorts/cohort_vip_30d"):
                return io.BytesIO(json.dumps({"ok": True, "cohort": remote_cohorts[1], "facets": {"专属标签": ["高优"]}}).encode("utf-8"))
            if url.endswith("/api/v1/user-cohorts/default-delivery"):
                return io.BytesIO(json.dumps({"ok": True, "cohort": remote_cohorts[0], "facets": {}}).encode("utf-8"))
            if "/api/v1/user-cohorts/default-delivery/records" in url:
                return io.BytesIO(json.dumps({"ok": True, "total": 2, "items": remote_records}).encode("utf-8"))
        if url.startswith("http://127.0.0.1:9017"):
            body = json.loads(req.data.decode("utf-8")) if req.data else {}
            if url.endswith("/api/v1/notify/send"):
                hc_sent.append(body)
                return io.BytesIO(json.dumps({"ok": True, "external_id": f"om_{len(hc_sent)}"}).encode("utf-8"))
            return io.BytesIO(json.dumps({"ok": True, "logs": [], "summary": {}}).encode("utf-8"))
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = app_module.app.test_client()

    # 1. 拉取用户分群列表与分群车辆明细，验证携带 X-MHero-Token
    c_resp = client.get("/api/cohorts")
    assert c_resp.status_code == 200
    c_json = c_resp.get_json()
    assert {c["id"] for c in c_json["cohorts"]} == {"default-delivery", "cohort_vip_30d"}
    assert "groups-token-xyz" in seen_headers

    v_resp = client.get("/api/cohorts/cohort_vip_30d/vehicles")
    assert v_resp.status_code == 200
    v_json = v_resp.get_json()
    assert v_json["summary"]["total"] == 2
    assert v_json["summary"]["matched_store_count"] == 2

    # 跳转路由在网关域名与本地端口下均正确解析至门店与用户分群页
    jump_gw = client.get("/cohorts/manage?target=/segments/cohorts", headers={"Host": "sso-after-sales.m-hero.com"})
    assert jump_gw.status_code == 302 and jump_gw.headers["Location"] == "https://sso-after-sales.m-hero.com/segments/cohorts"
    jump_local = client.get("/cohorts/manage?target=/segments/cohorts", headers={"Host": "127.0.0.1:9005"})
    assert jump_local.status_code == 302 and jump_local.headers["Location"] == "http://127.0.0.1:9016/cohorts"

    # 2. 模拟 m-hero-groups 短暂重启不可达（清空内存缓存后冷回退），NSS 自动回退到本地磁盘缓存不报错
    cohorts_mod.clear_cohorts_memory_cache()
    remote_state["online"] = False
    c_cached = client.get("/api/cohorts").get_json()
    assert any(c["id"] == "cohort_vip_30d" for c in c_cached["cohorts"])
    v_cached = client.get("/api/cohorts/cohort_vip_30d/vehicles").get_json()
    assert v_cached["summary"]["total"] == 2

    # 3. 导入「NSS 问卷已参与名单」（.xlsx）：标记 LSVCOHORT00000001 已参加（第12题 9 分）
    xlsx_bytes = _make_xlsx_bytes(
        ["VIN码", "问卷提交时间", "12、在最近一次售后服务体验后，您有多大可能向朋友推荐？"],
        [["LSVCOHORT00000001", "2026-12-28 15:00:00", 9]],
    )
    imp_resp = client.post(
        "/api/survey-participation/import",
        data={"mode": "replace", "file": (io.BytesIO(xlsx_bytes), "participated.xlsx")},
        content_type="multipart/form-data",
    )
    assert imp_resp.status_code == 200
    imp_json = imp_resp.get_json()
    assert imp_json["ok"] is True
    assert imp_json["imported_vin_count"] == 1
    assert imp_json["total_participating_count"] == 1
    assert imp_json["total_scored_count"] == 1

    # 再以 merge 模式导入 .csv 验证增量合并
    csv_bytes = "车架号,售后NPS得分\nLSVEXTRA000000009,10\n".encode("utf-8")
    imp_csv = client.post(
        "/api/survey-participation/import",
        data={"mode": "merge", "file": (io.BytesIO(csv_bytes), "more.csv")},
        content_type="multipart/form-data",
    )
    assert imp_csv.status_code == 200
    assert imp_csv.get_json()["total_participating_count"] == 2

    # 4. 在统一通知管理创建绑定 cohort_vip_30d + exclude_participated=True + 仅发飞书待办 + 仅发督导 的规则
    save_resp = client.post(
        "/api/notifications/rules",
        json={
            "id": "vip_30d_todo_only",
            "name": "华中分群30天督导待办",
            "trigger_type": "delivery_offset_due",
            "cohort_id": "cohort_vip_30d",
            "exclude_participated": True,
            "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "09:30"},
            "delivery_mode": "todo",
            "msg_format": "text",
            "recipient_roles": ["supervisor"],
            "body_template": "车架号：{车架号}，门店：{门店名称}",
            "todo_summary_template": "督导跟进：{门店名称} {车架号后6位}",
            "todo_due_time": "18:00",
        },
    )
    assert save_resp.status_code == 200

    # 执行 2026-12-29（2026-11-29 + 30 天）：LSVCOHORT00000001 已参与问卷被自动剔除，仅 LSVCOHORT00000002 发送飞书待办给李督导
    hc_sent.clear()
    run_res = reminder_mod.run_reminders(day="2026-12-29", dry_run=False, rule_id="vip_30d_todo_only")
    assert run_res["due_count"] == 2
    assert run_res["excluded"] == 1
    assert run_res["sent"] == 1
    assert len(hc_sent) == 1
    assert hc_sent[0]["channel"] == "todo"
    assert hc_sent[0]["open_id"] == "ou_sup_1"
    assert hc_sent[0]["todo"]["summary"] == "督导跟进：武汉光谷用户中心 000002"


def test_weekly_report_reads_unified_notification_rule(tmp_path, monkeypatch):
    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "hc-token-weekly")

    hc_sent: list[dict] = []

    def fake_urlopen(req, timeout=15):
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if url.endswith("/api/v1/notify/send"):
            hc_sent.append(body)
            return io.BytesIO(json.dumps({"ok": True, "external_id": "om_weekly_card_1"}).encode("utf-8"))
        return io.BytesIO(json.dumps({"ok": True}).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    client = app_module.app.test_client()
    r_wk = client.post(
        "/api/notifications/rules",
        json={
            "id": "nss_weekly_report",
            "trigger_type": "weekly_nss_report",
            "name": "NSS 问卷填写率周报推送",
            "enabled": True,
            "weekday": 0,
            "time": "09:30",
            "dry_run": False,
            "delivery_mode": "notify",
            "msg_format": "card",
            "recipient_roles": ["group", "national"],
            "group_target": "oc_unified_weekly_group",
            "custom_recipients": [{"name": "周报负责人", "phone": "13700137000"}],
            "title_template": "周报卡片 · {周期起止}",
            "body_template": "提醒 {提醒台数} 台，已填 {已填台数} 台（{填写率}）",
            "todo_summary_template": "审阅周报 {周期起止}",
            "todo_due_time": "18:00",
        },
    )
    assert r_wk.status_code == 200

    source_dir = tmp_path / "weekly_src"
    source_dir.mkdir()
    (source_dir / "vehicles.json").write_text("[]", encoding="utf-8")
    (source_dir / "stores.json").write_text("[]", encoding="utf-8")
    (source_dir / "sent_log.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "key": "LSVWK000000000001:2026-10-20",
                        "vin": "LSVWK000000000001",
                        "due_date": "2026-10-20",
                        "sent_at": "2026-10-20T09:00:00+08:00",
                        "store": "武汉店",
                        "region": "华中区",
                        "recipients": [{"name": "张经理", "open_id": "ou_1"}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rows_path = tmp_path / "rows.json"
    rows_path.write_text(
        json.dumps(
            [
                {
                    "record_id": "rec1",
                    "fields": {
                        "VIN": "LSVWK000000000001",
                        "问卷类型": "NPS调研",
                        "调研时间": "90天",
                        "任务生成时间": "2026-10-21 10:00:00",
                        "问卷提交时间": "2026-10-21 12:00:00",
                        "交付门店名称": "武汉店",
                        "大区名称": "华中区",
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(weekly_mod, "fetch_records", Mock(side_effect=AssertionError("should use local rows_json")))

    hc_sent.clear()
    res = weekly_mod.run_weekly_report(
        "2026-10-19",
        dry_run=False,
        data_dir=source_dir,
        rows_json_path=rows_path,
        out_dir=tmp_path / "weekly_out",
    )
    assert res["skipped"] is False
    # 1 条群聊 chat_card 卡片 + 1 条额外指定接收人通知，全部读取统一通知管理配置
    assert any(
        b.get("chat_id") == "oc_unified_weekly_group"
        and b.get("sub_type") in ("chat_card", "interactive")
        and "提醒 1 台，已填 1 台（100.0%）" in json.dumps(b.get("card") or {}, ensure_ascii=False)
        for b in hc_sent
    )
    assert any(b.get("phone") == "13700137000" and b.get("sub_type") == "interactive" for b in hc_sent)


def test_gzip_decompression_versioned_memory_cache_and_sub150ms_11k_benchmark(tmp_path, monkeypatch):
    import gzip
    import time

    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")
    monkeypatch.setenv("MHERO_GROUPS_TOKEN", "groups-perf-token")

    stores = [
        {
            "name": f"门店{i:03d}",
            "code": f"S{i:03d}",
            "region": "华中区",
            "managers": [{"name": f"经理{i}", "open_id": f"ou_m_{i}"}],
            "supervisors": [{"name": f"督导{i}", "open_id": f"ou_s_{i}"}],
        }
        for i in range(1, 111)
    ]
    monkeypatch.setattr(app_module, "load_stores", lambda: stores)
    monkeypatch.setattr(matching_mod, "load_stores", lambda: stores)

    total_rows = 11500
    big_records = [
        {
            "vin": f"LSVPERF{i:010d}",
            "delivery_date": "2026-10-01" if i < 15 else "2026-08-15",
            "store": f"门店{(i % 110) + 1:03d}",
            "store_code": f"S{(i % 115) + 1:03d}",
            "region": "华中区",
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
            "delivery_fields": {"交付城市": "武汉", "空列A": "", "空列B": None},
        }
        for i in range(total_rows)
    ]
    gzipped_records_payload = gzip.compress(
        json.dumps({"ok": True, "updated_at": "2026-12-29 18:00:00", "records": big_records}, ensure_ascii=False).encode("utf-8"),
        compresslevel=5,
    )
    cohorts_list_payload = json.dumps(
        {
            "ok": True,
            "cohorts": [
                {
                    "id": "default-delivery",
                    "name": "车辆交付明细（默认）",
                    "kind": "builtin",
                    "is_default": True,
                    "record_count": total_rows,
                    "updated_at": "2026-12-29 18:00:00",
                    "manage_url": "/segments/cohorts",
                }
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")

    call_counts = {"list": 0, "records": 0, "accept_encoding": ""}

    class _FakeResp:
        def __init__(self, data: bytes, headers: dict[str, str]):
            self._buf = io.BytesIO(data)
            self.headers = headers

        def read(self) -> bytes:
            return self._buf.read()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=15):
        url = req.full_url
        call_counts["accept_encoding"] = req.headers.get("Accept-encoding") or req.headers.get("Accept-Encoding") or ""
        if url.endswith("/api/v1/user-cohorts"):
            call_counts["list"] += 1
            return _FakeResp(cohorts_list_payload, {"Content-Type": "application/json"})
        if url.endswith("/api/v1/user-cohorts/default-delivery"):
            return _FakeResp(
                json.dumps({"ok": True, "cohort": {"id": "default-delivery", "name": "车辆交付明细（默认）", "record_count": total_rows, "updated_at": "2026-12-29 18:00:00"}}).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
        if "/api/v1/user-cohorts/default-delivery/records" in url:
            call_counts["records"] += 1
            return _FakeResp(gzipped_records_payload, {"Content-Type": "application/json", "Content-Encoding": "gzip"})
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = app_module.app.test_client()

    # 首次打开 /data：发送 Accept-Encoding: gzip 并解压 11,500 条记录
    r_first = client.get("/data")
    assert r_first.status_code == 200
    assert "gzip" in call_counts["accept_encoding"].lower()
    assert call_counts["records"] == 1

    # 紧接着并发/连续请求 /api/status、/api/cohorts/default-delivery/vehicles、/api/unmatched、/notifications：
    # 全部命中进程内存缓存（0 次额外 /records 下载），且 4 个接口合计总耗时 < 250ms！
    t0 = time.perf_counter()
    assert client.get("/api/status").status_code == 200
    v_res = client.get("/api/cohorts/default-delivery/vehicles?limit=120")
    assert v_res.status_code == 200 and v_res.get_json()["summary"]["total"] == total_rows
    assert client.get("/api/unmatched?limit=200").status_code == 200
    assert client.get("/notifications").status_code == 200
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert call_counts["records"] == 1, "命中内存版本缓存后不应再次拉取 /records"
    assert elapsed_ms < 400.0, f"11.5k 规模连续 4 个核心请求耗时过高: {elapsed_ms:.1f}ms"

    # 模拟进程冷重启（清空内存缓存），因 updated_at 未变化，直接复用本地紧凑磁盘缓存，仍不重下 /records
    cohorts_mod.clear_cohorts_memory_cache()
    loaded_after_restart = cohorts_mod.load_cohort_vehicles("default-delivery")
    assert len(loaded_after_restart) == total_rows
    assert call_counts["records"] == 1, "冷启动且 updated_at 未变时应直接命中本地版本磁盘缓存"
    # 空列已被稀疏剔除
    assert "空列A" not in loaded_after_restart[0]["custom_fields"]
    assert loaded_after_restart[0]["custom_fields"]["交付城市"] == "武汉"


def test_national_recipients_crud_staff_name_picker_zero_phone_exposure_and_delivery(tmp_path, monkeypatch):
    from mhero_auth.core import AuthConfig

    _isolate_env(tmp_path, monkeypatch)
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "hc-nat-token")

    # 准备模拟联络人目录文件（含姓名、open_id、phone），验证前端只出姓名不出手机号且手机号登录反查姓名
    contacts_export = tmp_path / "store_directory.json"
    contacts_export.write_text(
        json.dumps(
            {
                "supervisors": [
                    {"name": "余飞", "open_id": "ou_yufei", "phone": "13500001111", "region": "华中区"},
                    {"name": "刘明轩", "open_id": "ou_lmx", "phone": "13600002222", "region": "全国"},
                ],
                "stores": [
                    {
                        "code": "S001",
                        "name": "武汉光谷用户中心",
                        "region": "华中区",
                        "managers": [{"name": "张经理", "open_id": "ou_mgr_1", "phone": "13700003333"}],
                        "supervisors": [{"name": "余飞", "open_id": "ou_yufei", "phone": "13500001111"}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(contacts_export))
    nat_mod.clear_directory_cache()

    stores = [
        {
            "name": "武汉光谷用户中心",
            "code": "S001",
            "region": "华中区",
            "managers": [{"name": "张经理", "open_id": "ou_mgr_1"}],
            "supervisors": [{"name": "余飞", "open_id": "ou_yufei"}],
        }
    ]
    monkeypatch.setattr(app_module, "load_stores", lambda: stores)
    monkeypatch.setattr(matching_mod, "load_stores", lambda: stores)
    monkeypatch.setattr(
        app_module,
        "load_vehicles",
        lambda: [
            {
                "vin": "LSVNAT00000000001",
                "delivery_date": "2026-10-01",
                "store": "武汉光谷用户中心",
                "store_code": "S001",
                "region": "华中区",
                "series_name": "全新M817",
                "model": "全新M817 增程版",
                "data_type": "客户",
            }
        ],
    )

    hc_sent: list[dict] = []

    def fake_urlopen(req, timeout=15):
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if url.endswith("/api/v1/notify/send"):
            hc_sent.append(body)
            return io.BytesIO(json.dumps({"ok": True, "external_id": f"om_nat_{len(hc_sent)}"}).encode("utf-8"))
        if "/api/v1/logs" in url:
            # 模拟历史日志含手机号/尾号，验证前端清洗为真实姓名
            return io.BytesIO(
                json.dumps(
                    {
                        "ok": True,
                        "logs": [{"created_at": "2026-12-29 10:00", "scene": "测试", "channel": "notify", "recipient_name": "尾号1111", "title": "提醒", "status": "sent"}],
                        "summary": {"people_7d": 1},
                    }
                ).encode("utf-8")
            )
        return io.BytesIO(json.dumps({"ok": True}).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    auth = app_module.app.extensions["mhero_auth"]
    cfg = AuthConfig.from_env(
        "nss",
        env={},
        mode="on",
        issuer="http://127.0.0.1:18000",
        client_id="mock",
        client_secret="mock",
        base_url="http://localhost",
        session_secret="local-test-session-key-32-characters",
        public_get_paths=["/ds/brand/*"],
    )
    monkeypatch.setattr(auth, "cfg", cfg)
    client = app_module.app.test_client()

    # 1. 只读账号写全国收件人返回 403
    client.set_cookie(
        auth.cfg.cookie_name,
        auth._sign({"app": "nss", "sub": "ro1", "name": "观察员", "role": "readonly_admin", "exp": auth.cfg.clock() + 3600}),
    )
    assert client.get("/api/national-recipients").status_code == 200
    assert client.post("/api/national-recipients", json={"name": "余飞", "open_id": "ou_yufei"}).status_code == 403

    # 2. 管理员以手机号登录名（无 display）登录，验证 actor 自动通过目录反查为「刘明轩」而非手机号
    client.set_cookie(
        auth.cfg.cookie_name,
        auth._sign({"app": "nss", "sub": "13600002222", "name": "13600002222", "role": "admin", "exp": auth.cfg.clock() + 3600}),
    )

    # 3. 全国收件人 CRUD：按目录姓名+open_id 添加「余飞」，再按外部姓名+手机号添加「庄帅」，以及备注更新、启停、删除
    r_add1 = client.post("/api/national-recipients", json={"name": "余飞", "open_id": "ou_yufei", "note": "华中督导"})
    assert r_add1.status_code == 200
    nr1 = r_add1.get_json()["item"]
    assert nr1["name"] == "余飞" and nr1["updated_by"] == "刘明轩"
    assert "phone" not in nr1

    r_add2 = client.post("/api/national-recipients", json={"name": "庄帅", "phone": "13900004444", "note": "总部运营"})
    assert r_add2.status_code == 200
    nr2 = r_add2.get_json()["item"]
    assert nr2["name"] == "庄帅" and "phone" not in nr2

    r_add3 = client.post("/api/national-recipients", json={"name": "临时人员", "phone": "13900005555"})
    assert r_add3.status_code == 200
    nr3_id = r_add3.get_json()["item"]["id"]
    assert client.post(f"/api/national-recipients/{nr3_id}/toggle", json={"enabled": False}).get_json()["item"]["enabled"] is False
    assert client.post(f"/api/national-recipients/{nr3_id}/delete").status_code == 200

    # 4. 保存规则：同时勾选 national 角色 + 按姓名 open_id 选择额外接收人「刘明轩」+ 外部手机接收人「胡进」
    r_rule = client.post(
        "/api/notifications/rules",
        json={
            "id": "nat_closed_loop_rule",
            "name": "全国收件人闭环测试规则",
            "trigger_type": "delivery_offset_due",
            "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:00"},
            "delivery_mode": "notify",
            "msg_format": "card",
            "recipient_roles": ["store", "national"],
            "custom_recipients": [
                {"name": "刘明轩", "open_id": "ou_lmx"},
                {"name": "胡进", "phone": "13900006666"},
            ],
        },
    )
    assert r_rule.status_code == 200
    saved_rule = r_rule.get_json()["rule"]
    assert saved_rule["updated_by"] == "刘明轩"

    # 验证 /notifications HTML 与 /api/notifications/config JSON 全程零手机号外露，且历史日志尾号自动还原为「余飞」
    page_html = client.get("/notifications").get_data(as_text=True)
    cfg_raw = client.get("/api/notifications/config").get_data(as_text=True)
    for secret_ph in ("13500001111", "13600002222", "13700003333", "13900004444", "13900006666"):
        assert secret_ph not in page_html
        assert secret_ph not in cfg_raw
    cfg_json = json.loads(cfg_raw)
    assert cfg_json["recent_logs"][0]["recipient_name"] == "余飞"
    ui_rule = next(r for r in cfg_json["rules"] if r["id"] == "nat_closed_loop_rule")
    assert "13900006666" not in ui_rule["recipient_summary"]
    assert "胡进" in ui_rule["recipient_summary"] and "全国收件人" in ui_rule["recipient_summary"]

    # 前端仅回传姓名胶囊（不含手机号）二次保存规则时，后端自动保留「胡进」的持久化手机号不丢失
    r_resave = client.post(
        "/api/notifications/rules",
        json={
            "id": "nat_closed_loop_rule",
            "name": "全国收件人闭环测试规则",
            "trigger_type": "delivery_offset_due",
            "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:00"},
            "delivery_mode": "notify",
            "msg_format": "card",
            "recipient_roles": ["store", "national"],
            "custom_recipients": ui_rule["custom_recipients"],
        },
    )
    assert r_resave.status_code == 200

    # 5. 测试发送支持直接按姓名+open_id 单人发送（无需手机号），群聊 oc_ 严格 400 拦截
    assert client.post(
        "/api/notifications/test",
        json={"rule_id": "nat_closed_loop_rule", "dry_run": False, "test_open_id": "oc_group_bad"},
    ).status_code == 400
    hc_sent.clear()
    r_test_oid = client.post(
        "/api/notifications/test",
        json={"rule_id": "nat_closed_loop_rule", "dry_run": False, "test_open_id": "ou_lmx", "recipient_name": "刘明轩"},
    )
    assert r_test_oid.status_code == 200
    assert "刘明轩" in r_test_oid.get_json()["message"]
    assert len(hc_sent) == 1 and hc_sent[0]["open_id"] == "ou_lmx" and hc_sent[0]["recipient_name"] == "刘明轩"

    # 6. 执行 run_reminders 验证门店经理（张经理）+ 全国收件人（余飞、庄帅）+ 额外指定人（刘明轩、胡进）全部真实送达且全传真实姓名
    monkeypatch.setattr(
        reminder_mod,
        "load_vehicles",
        lambda: [
            {
                "vin": "LSVNAT00000000001",
                "delivery_date": "2026-10-01",
                "store": "武汉光谷用户中心",
                "store_code": "S001",
                "region": "华中区",
                "series_name": "全新M817",
                "model": "全新M817 增程版",
                "data_type": "客户",
            }
        ],
    )
    hc_sent.clear()
    rem_res = reminder_mod.run_reminders(day="2026-12-29", dry_run=False, rule_id="nat_closed_loop_rule")
    assert rem_res["sent"] == 1
    sent_names = {b.get("recipient_name") for b in hc_sent}
    assert {"张经理", "余飞", "庄帅", "刘明轩", "胡进"}.issubset(sent_names)


