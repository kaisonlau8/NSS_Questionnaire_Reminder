"""自定义提醒规则引擎、多规则调度/发送/去重、规则 API 与权限测试。"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

import app as app_module
import nss.matching as matching
import nss.reminder as reminder
import nss.scheduler as scheduler
import nss.settings as settings_mod
from nss.rules import (
    DEFAULT_RULE_ID,
    build_default_rule,
    build_rules_schema,
    describe_rule_conditions,
    effective_rules,
    evaluate_rule_conditions,
    normalize_rule,
    render_rule_message,
    rule_due_date,
)
from nss.time_utils import BEIJING_TZ


def _isolate_settings(tmp_path, monkeypatch, raw=None):
    path = tmp_path / "settings.json"
    if raw is not None:
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", path)
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")
    return path


def _make_vehicle(**overrides):
    base = {
        "vin": "LSVRULE0000000001",
        "delivery_date": "2026-09-12",
        "due_date": "2026-12-10",
        "store": "猛士汽车武汉交付中心",
        "store_code": "S001",
        "delivery_store": "猛士汽车武汉交付中心",
        "delivery_store_code": "S001",
        "matched_store": "武汉交付中心",
        "region": "华中区",
        "plate": "鄂A88888",
        "series": "",
        "series_name": "全新M817",
        "model": "全新M817 HERO",
        "aftersales_series": "M817",
        "data_type": "客户",
        "manager_name": "张经理",
        "managers": [{"name": "张经理", "open_id": "ou_m1"}],
        "supervisors": [{"name": "李督导", "open_id": "ou_s1"}],
        "unmatched": False,
        "survey_participation_label": "参加",
        "aftersales_nps_score": 8,
    }
    base.update(overrides)
    return base


# -------------------- 1. 纯函数规则引擎测试 --------------------


def test_normalize_and_evaluate_text_enum_conditions():
    rule = normalize_rule({
        "id": "r-m817",
        "name": "M817 华中华东客户",
        "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:00"},
        "match_mode": "all",
        "conditions": [
            {"field": "series_name", "op": "in", "value": ["全新M817"]},
            {"field": "data_type", "op": "not_in", "value": ["试驾车"]},
            {"field": "region", "op": "in", "value": ["华中区", "华东区"]},
            {"field": "store_code", "op": "eq", "value": "s001"},
            {"field": "plate", "op": "starts_with", "value": "鄂a"},
        ],
    })
    assert evaluate_rule_conditions(_make_vehicle(), rule)["matched"] is True
    # NFKC + strip 归一化生效
    assert evaluate_rule_conditions(_make_vehicle(series_name=" 全新Ｍ８１７ "), rule)["matched"] is True
    # data_type 为空时 not_in 放行
    assert evaluate_rule_conditions(_make_vehicle(data_type=""), rule)["matched"] is True

    # 区域不匹配返回精确原因
    res = evaluate_rule_conditions(_make_vehicle(region="华北区"), rule)
    assert res["matched"] is False
    assert "所属大区" in res["reason"]
    assert res["failed_conditions"][0]["field"] == "region"


def test_number_condition_distinguishes_zero_from_empty():
    low_nps_rule = normalize_rule({
        "id": "r-low-nps",
        "name": "低分回访",
        "trigger": {"date_field": "delivery_date", "offset_days": 95, "time": "10:00"},
        "conditions": [
            {"field": "aftersales_nps_score", "op": "lte", "value": 6},
        ],
    })
    # 0 是真实有效低分，必须命中
    assert evaluate_rule_conditions(_make_vehicle(aftersales_nps_score=0), low_nps_rule)["matched"] is True
    assert evaluate_rule_conditions(_make_vehicle(aftersales_nps_score=6), low_nps_rule)["matched"] is True
    assert evaluate_rule_conditions(_make_vehicle(aftersales_nps_score=7), low_nps_rule)["matched"] is False
    # 未打分（None / ""）绝不能被当成 0 误命中
    assert evaluate_rule_conditions(_make_vehicle(aftersales_nps_score=None), low_nps_rule)["matched"] is False
    assert evaluate_rule_conditions(_make_vehicle(aftersales_nps_score=""), low_nps_rule)["matched"] is False

    empty_rule = normalize_rule({
        "id": "r-empty-nps",
        "name": "未打分提醒",
        "trigger": {"date_field": "delivery_date", "offset_days": 95, "time": "10:00"},
        "conditions": [{"field": "aftersales_nps_score", "op": "is_empty"}],
    })
    assert evaluate_rule_conditions(_make_vehicle(aftersales_nps_score=None), empty_rule)["matched"] is True
    assert evaluate_rule_conditions(_make_vehicle(aftersales_nps_score=0), empty_rule)["matched"] is False


def test_date_between_and_boolean_conditions():
    rule = normalize_rule({
        "id": "r-date",
        "name": "Q3交付匹配门店",
        "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "09:30"},
        "conditions": [
            {"field": "delivery_date", "op": "between", "value": ["2026-07-01", "2026-09-30"]},
            {"field": "unmatched", "op": "is_false"},
        ],
    })
    assert evaluate_rule_conditions(_make_vehicle(delivery_date="2026-09-12", unmatched=False), rule)["matched"] is True
    assert evaluate_rule_conditions(_make_vehicle(delivery_date="2026-10-01", unmatched=False), rule)["matched"] is False
    assert evaluate_rule_conditions(_make_vehicle(delivery_date="2026-09-12", unmatched=True), rule)["matched"] is False


def test_condition_groups_support_and_or_nesting():
    # (车系=全新M817 且 数据类型!=试驾车) 或 (车系=917 且 售后NPS<=6)
    rule = normalize_rule({
        "id": "r-groups",
        "name": "组合规则",
        "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:00"},
        "match_mode": "any",
        "condition_groups": [
            {
                "match_mode": "all",
                "conditions": [
                    {"field": "series_name", "op": "eq", "value": "全新M817"},
                    {"field": "data_type", "op": "not_in", "value": ["试驾车"]},
                ],
            },
            {
                "match_mode": "all",
                "conditions": [
                    {"field": "series_name", "op": "eq", "value": "917"},
                    {"field": "aftersales_nps_score", "op": "lte", "value": 6},
                ],
            },
        ],
    })
    assert evaluate_rule_conditions(_make_vehicle(series_name="全新M817", data_type="客户"), rule)["matched"] is True
    assert evaluate_rule_conditions(_make_vehicle(series_name="917", aftersales_nps_score=5), rule)["matched"] is True
    assert evaluate_rule_conditions(_make_vehicle(series_name="917", aftersales_nps_score=9), rule)["matched"] is False
    assert "或" in describe_rule_conditions(rule)


def test_dynamic_due_date_changes_without_reimport():
    vehicle = _make_vehicle(delivery_date="2026-09-12", due_date="2026-12-10")
    rule_30 = normalize_rule({
        "id": "r-30",
        "name": "30天关怀",
        "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "09:00"},
        "conditions": [],
    })
    assert rule_due_date(vehicle, rule_30) == "2026-10-12"


def test_rule_validation_rejects_bad_inputs():
    with pytest.raises(ValueError, match="00:00"):
        normalize_rule({"id": "r1", "name": "坏时间", "trigger": {"date_field": "delivery_date", "offset_days": 10, "time": "00:00"}})
    with pytest.raises(ValueError, match="不支持的规则字段"):
        normalize_rule({"id": "r2", "name": "坏字段", "trigger": {"date_field": "delivery_date", "offset_days": 10, "time": "09:00"}, "conditions": [{"field": "phone", "op": "eq", "value": "138"}]})
    with pytest.raises(ValueError, match="不支持的变量"):
        normalize_rule({"id": "r3", "name": "坏模板", "trigger": {"date_field": "delivery_date", "offset_days": 10, "time": "09:00"}, "message_template": "VIN: {vinn}"})
    with pytest.raises(ValueError, match="最小值不能大于最大值"):
        normalize_rule({"id": "r4", "name": "坏区间", "trigger": {"date_field": "delivery_date", "offset_days": 10, "time": "09:00"}, "conditions": [{"field": "aftersales_nps_score", "op": "between", "value": [9, 3]}]})


def test_render_message_and_schema_facets():
    rule = build_default_rule()
    v = _make_vehicle()
    msg = render_rule_message(rule, v)
    assert "车架号：LSVRULE0000000001" in msg
    assert "门店服务经理：张经理" in msg
    assert "该客户明日将收到 NSS 满意度调研问卷" in msg

    # 向后兼容：自定义模板使用 {vin} / {delivery_date} 等英文别名依然准确渲染
    custom_en = normalize_rule({
        "id": "r-en",
        "name": "英文变量兼容",
        "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:00"},
        "message_template": "VIN={vin} 交付={delivery_date}",
    })
    assert render_rule_message(custom_en, v) == "VIN=LSVRULE0000000001 交付=2026-09-12"

    # 未手工修改的旧版默认模板自动平滑升级为中文优化模板
    migrated = normalize_rule({
        "id": "r-legacy-tpl",
        "name": "旧默认迁移",
        "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:00"},
        "message_template": (
            "VIN：{vin}\n交付日期：{delivery_date}\n车牌号：{plate}\n车系：{series_name}\n"
            "车型：{model}\n交付门店：{store}\n门店服务经理：{manager_name}\n"
            "该用户明天将会收到 NSS 满意度调研问卷，请及时跟进！"
        ),
    })
    assert "{车架号}" in migrated["message_template"]

    schema = build_rules_schema(
        [v, _make_vehicle(vin="LSV2", series_name="917", region="华东区", store_code="S002")],
        [{"code": "S001", "name": "武汉交付中心", "region": "华中区"}],
    )
    series_field = next(f for f in schema["fields"] if f["key"] == "series_name")
    assert {o["value"] for o in series_field["options"]} == {"全新M817", "917"}
    store_field = next(f for f in schema["fields"] if f["key"] == "store_code")
    assert any("S001 · 武汉交付中心" == o["label"] for o in store_field["options"])


# -------------------- 2. 持久化 CRUD 与旧配置迁移 --------------------


def test_settings_migrates_legacy_and_supports_rule_crud(tmp_path, monkeypatch):
    _isolate_settings(tmp_path, monkeypatch, {
        "offset_days": 45,
        "remind_hour": 10,
        "remind_minute": 30,
        "eligibility": {"series_names": ["M817"], "excluded_data_types": ["质检"]},
    })
    loaded = settings_mod.load_settings()
    assert len(loaded["rules"]) == 1
    assert loaded["rules"][0]["id"] == DEFAULT_RULE_ID
    assert loaded["rules"][0]["trigger"]["offset_days"] == 45
    assert loaded["rules"][0]["trigger"]["time"] == "10:30"

    created, rules = settings_mod.create_rule({
        "name": "30天新车回访",
        "priority": 200,
        "trigger": {"date_field": "delivery_date", "offset_days": 29, "time": "10:00"},
        "conditions": [{"field": "region", "op": "in", "value": ["华中区"]}],
    })
    assert created["id"]
    assert rules[0]["id"] == created["id"]  # 按优先级降序

    updated, _ = settings_mod.update_rule(created["id"], {**created, "name": "30天华中回访"})
    assert updated["name"] == "30天华中回访"

    toggled, _ = settings_mod.toggle_rule(created["id"], enabled=False)
    assert toggled["enabled"] is False

    cloned, _ = settings_mod.duplicate_rule(created["id"])
    assert cloned["id"] != created["id"]
    assert cloned["enabled"] is False
    assert "副本" in cloned["name"]

    remaining = settings_mod.delete_rule(cloned["id"])
    assert all(r["id"] != cloned["id"] for r in remaining)


# -------------------- 3. 多规则发送、独立去重与兼容旧去重 --------------------


def test_multi_rule_run_and_independent_dedup(tmp_path, monkeypatch):
    sent_path = tmp_path / "sent_log.json"
    job_log_path = tmp_path / "jobs.jsonl"
    # 预先写入一条旧格式去重记录（默认规则对 VIN1 已发过）
    sent_path.write_text(json.dumps({
        "items": [{"key": "LSVVIN0000000001:2026-12-10", "vin": "LSVVIN0000000001", "due_date": "2026-12-10"}]
    }), encoding="utf-8")
    monkeypatch.setattr(reminder, "SENT_PATH", sent_path)
    monkeypatch.setattr(reminder, "JOB_LOG_PATH", job_log_path)

    rule_default = build_default_rule(offset_days=89, remind_hour=9, remind_minute=0)
    rule_30 = normalize_rule({
        "id": "r-30d-mgr-only",
        "name": "30天仅发服务经理",
        "priority": 90,
        "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "10:00"},
        "conditions": [{"field": "series_name", "op": "in", "value": ["917"]}],
        "recipients": {"roles": ["manager"], "require_matched_store": True},
        "message_template": "[{rule_name}] VIN={vin} 交付={delivery_date}",
    })

    vehicles = [
        # 2026-09-12 + 89 = 2026-12-10，已被旧格式 sent_log 覆盖 -> 默认规则应跳过
        _make_vehicle(vin="LSVVIN0000000001", delivery_date="2026-09-12", series_name="全新M817"),
        # 2026-11-10 + 30 = 2026-12-10，命中 30 天规则 -> 只发给服务经理
        _make_vehicle(vin="LSVVIN0000000002", delivery_date="2026-11-10", series_name="917"),
    ]
    monkeypatch.setattr(reminder, "load_settings", lambda: {"rules": [rule_default, rule_30]})
    monkeypatch.setattr(reminder, "load_vehicles", lambda: [dict(v) for v in vehicles])
    monkeypatch.setattr(reminder, "enrich_vehicles", lambda vs, stores=None: [dict(v) for v in vs])
    monkeypatch.setattr(reminder, "load_survey_participation", lambda: {"ok": False, "synced_at": "", "participating_vins": [], "aftersales_nps_scores": {}})

    sent_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(reminder, "send_text_message", lambda open_id, text: sent_calls.append((open_id, text)))

    res = reminder.run_reminders(day="2026-12-10", dry_run=False)
    assert res["due_count"] == 2
    assert res["skipped"] == 1
    assert res["sent"] == 1
    assert sent_calls == [("ou_m1", "[30天仅发服务经理] VIN=LSVVIN0000000002 交付=2026-11-10")]

    # 再次运行同一天，第二条也应按 rule_id 去重跳过
    sent_calls.clear()
    res2 = reminder.run_reminders(day="2026-12-10", dry_run=False)
    assert res2["sent"] == 0
    assert res2["skipped"] == 2
    assert sent_calls == []


def test_scheduler_fires_each_enabled_rule_at_its_own_time(monkeypatch):
    r1 = normalize_rule({
        "id": "rule-a",
        "name": "早班规则",
        "enabled": True,
        "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:00"},
    })
    r2 = normalize_rule({
        "id": "rule-b",
        "name": "午班规则",
        "enabled": True,
        "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "14:30"},
    })
    r3 = normalize_rule({
        "id": "rule-off",
        "name": "停用规则",
        "enabled": False,
        "trigger": {"date_field": "delivery_date", "offset_days": 15, "time": "09:00"},
    })
    triggered: list[str] = []
    monkeypatch.setattr(scheduler, "run_reminders", lambda *, dry_run=False, rule_id=None: triggered.append(str(rule_id)))

    fired_rules: dict[str, str] = {}
    settings = {"rules": [r1, r2, r3]}
    t0900 = datetime(2026, 12, 10, 9, 0, 10, tzinfo=BEIJING_TZ)
    scheduler._run_rules_if_due(t0900, settings, fired_rules)
    # 同一分钟内第二次 tick 不重复触发
    scheduler._run_rules_if_due(datetime(2026, 12, 10, 9, 0, 40, tzinfo=BEIJING_TZ), settings, fired_rules)
    assert triggered == ["rule-a"]

    t1430 = datetime(2026, 12, 10, 14, 30, 5, tzinfo=BEIJING_TZ)
    scheduler._run_rules_if_due(t1430, settings, fired_rules)
    assert triggered == ["rule-a", "rule-b"]


# -------------------- 4. Flask API、试算与页面路由测试 --------------------


def test_rules_api_crud_preview_and_pages(tmp_path, monkeypatch):
    _isolate_settings(tmp_path, monkeypatch)
    monkeypatch.setenv("NSS_DMS_REGION_DB", str(tmp_path / "missing.sqlite3"))
    monkeypatch.setattr(reminder, "SENT_PATH", tmp_path / "sent_log.json")

    vehicles = [
        _make_vehicle(vin="LSVAPI0000000001", delivery_date="2026-09-12", series_name="全新M817", data_type="客户"),
        _make_vehicle(vin="LSVAPI0000000002", delivery_date="2026-09-12", series_name="917", data_type="试驾车"),
        _make_vehicle(vin="LSVAPI0000000003", delivery_date="2026-11-10", series_name="917", data_type="客户"),
    ]
    stores = [{
        "name": "武汉交付中心",
        "code": "S001",
        "region": "华中区",
        "managers": [{"name": "张经理", "open_id": "ou_m1"}],
        "supervisors": [{"name": "李督导", "open_id": "ou_s1"}],
    }]
    monkeypatch.setattr(app_module, "load_vehicles", lambda: [dict(v) for v in vehicles])
    monkeypatch.setattr(app_module, "load_stores", lambda: stores)
    monkeypatch.setattr(matching, "load_stores", lambda: stores)
    monkeypatch.setattr(app_module, "load_survey_participation", lambda: {"ok": False, "synced_at": "", "participating_vins": [], "aftersales_nps_scores": {}})

    client = app_module.app.test_client()

    # 主导航页面路由全部 200，旧 /rules 自动 302 跳转至合并后的 /notifications
    for path in ("/", "/data", "/weekly-reports", "/notifications"):
        resp = client.get(path)
        assert resp.status_code == 200, path
    legacy_rules = client.get("/rules")
    assert legacy_rules.status_code == 302
    assert legacy_rules.headers["Location"].endswith("/notifications")

    # Schema API 返回真实候选值
    schema_resp = client.get("/api/rules/schema")
    assert schema_resp.status_code == 200
    schema = schema_resp.get_json()
    assert schema["ok"] is True
    series = next(f for f in schema["fields"] if f["key"] == "series_name")
    assert {o["value"] for o in series["options"]} == {"全新M817", "917"}

    # Preview API 不落盘试算草稿规则
    preview_resp = client.post("/api/rules/preview", json={
        "date": "2026-12-10",
        "rule": {
            "name": "30天917关怀",
            "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "10:00"},
            "conditions": [{"field": "series_name", "op": "eq", "value": "917"}],
        },
    })
    assert preview_resp.status_code == 200
    pv = preview_resp.get_json()
    assert pv["target_delivery_date"] == "2026-11-10"
    assert pv["due_count"] == 1
    assert pv["matched_count"] == 1
    assert pv["eligible_count"] == 1
    assert pv["sample_matched"][0]["vin"] == "LSVAPI0000000003"

    # 创建规则
    create_resp = client.post("/api/rules", json={
        "name": "30天917关怀",
        "priority": 150,
        "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "10:00"},
        "conditions": [{"field": "series_name", "op": "in", "value": ["917"]}],
    })
    assert create_resp.status_code == 201
    new_id = create_resp.get_json()["rule"]["id"]

    # /api/due 默认仅返回命中规则的结果（不包含被排除的 917 试驾车：默认规则1台 + 30天规则1台 = 2条）
    due_all = client.get("/api/due?date=2026-12-10").get_json()
    assert due_all["count"] == 2
    assert all(i["matched"] for i in due_all["items"])
    assert {i["vin"] for i in due_all["items"]} == {"LSVAPI0000000001", "LSVAPI0000000003"}

    # /api/due 按单条规则过滤
    due_one = client.get(f"/api/due?date=2026-12-10&rule_id={new_id}").get_json()
    assert due_one["count"] == 1
    assert due_one["items"][0]["rule_id"] == new_id
    assert due_one["items"][0]["vin"] == "LSVAPI0000000003"

    # 停用后 /api/due 默认不再包含该规则，且仍只返回默认规则命中的 1 台
    toggle_resp = client.post(f"/api/rules/{new_id}/toggle", json={"enabled": False})
    assert toggle_resp.status_code == 200
    assert toggle_resp.get_json()["rule"]["enabled"] is False
    due_after = client.get("/api/due?date=2026-12-10").get_json()
    assert due_after["count"] == 1
    assert due_after["items"][0]["vin"] == "LSVAPI0000000001"

    # 复制规则：生成默认停用的副本，包含 rule.name
    dup_resp = client.post(f"/api/rules/{new_id}/duplicate")
    assert dup_resp.status_code == 201
    dup_data = dup_resp.get_json()
    assert dup_data["ok"] is True
    assert dup_data["rule"]["enabled"] is False
    assert "副本" in dup_data["rule"]["name"]
    dup_id = dup_data["rule"]["id"]
    assert client.delete(f"/api/rules/{dup_id}").status_code == 200

    # 删除规则
    del_resp = client.delete(f"/api/rules/{new_id}")
    assert del_resp.status_code == 200
    assert client.delete(f"/api/rules/{new_id}").status_code == 404


def test_rules_endpoints_respect_sso_roles(tmp_path, monkeypatch):
    from mhero_auth.core import AuthConfig

    _isolate_settings(tmp_path, monkeypatch)
    monkeypatch.setenv("NSS_DMS_REGION_DB", str(tmp_path / "missing.sqlite3"))
    monkeypatch.setattr(app_module, "load_vehicles", lambda: [])
    monkeypatch.setattr(app_module, "load_stores", lambda: [])
    monkeypatch.setattr(matching, "load_stores", lambda: [])
    monkeypatch.setattr(app_module, "load_survey_participation", lambda: {"ok": False, "synced_at": "", "participating_vins": [], "aftersales_nps_scores": {}})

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
        admin_paths=app_module._NSS_ADMIN_PATHS,
        user_get_paths=app_module._NSS_USER_GET_PATHS,
    )
    monkeypatch.setattr(auth, "cfg", cfg)
    client = app_module.app.test_client()

    # 未登录：页面 302 跳转登录，JSON API 401
    assert client.get("/rules").status_code == 302
    assert client.get("/api/rules", headers={"Accept": "application/json"}).status_code == 401

    # 督导仅开放全国业务概览与车辆明细只读，不可访问全局提醒规则与通知管理，也不可增删改
    client.set_cookie(auth.cfg.cookie_name, auth._sign({
        "app": "nss", "sub": "sup1", "name": "督导", "role": "supervisor",
        "exp": auth.cfg.clock() + 3600,
    }))
    assert client.get("/rules").status_code == 403
    assert client.get("/notifications").status_code == 403
    assert client.get("/api/rules").status_code == 403
    assert client.get("/api/rules/schema").status_code == 403
    assert client.post("/api/rules", json={"name": "越权规则"}).status_code == 403
    assert client.delete(f"/api/rules/{DEFAULT_RULE_ID}").status_code == 403

    # 只读管理员可只读浏览通知管理、规则与 schema（旧 /rules 302 跳转至 /notifications），但不能增删改
    client.set_cookie(auth.cfg.cookie_name, auth._sign({
        "app": "nss", "sub": "ro1", "name": "只读管理员", "role": "readonly_admin",
        "exp": auth.cfg.clock() + 3600,
    }))
    ro_legacy = client.get("/rules")
    assert ro_legacy.status_code == 302
    assert ro_legacy.headers["Location"].endswith("/notifications")
    assert client.get("/notifications").status_code == 200
    assert client.get("/api/rules").status_code == 200
    assert client.get("/api/rules/schema").status_code == 200
    assert client.post("/api/rules", json={"name": "只读越权规则"}).status_code == 403
    assert client.delete(f"/api/rules/{DEFAULT_RULE_ID}").status_code == 403

    # 管理员可创建与删除规则
    client.set_cookie(auth.cfg.cookie_name, auth._sign({
        "app": "nss", "sub": "admin1", "name": "管理员", "role": "admin",
        "exp": auth.cfg.clock() + 3600,
    }))
    created = client.post("/api/rules", json={
        "name": "管理员规则",
        "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "10:00"},
    })
    assert created.status_code == 201
    rid = created.get_json()["rule"]["id"]
    assert client.delete(f"/api/rules/{rid}").status_code == 200


# -------------------- 5. 车辆交付明细全字段自定义与候选值测试 --------------------


def test_dual_import_captures_all_delivery_fields_and_filters_pii(tmp_path, monkeypatch):
    from openpyxl import Workbook
    import nss.bitable as bitable
    import nss.vehicles as vehicles_mod

    _isolate_settings(tmp_path, monkeypatch)
    monkeypatch.setattr(vehicles_mod, "VEHICLES_PATH", tmp_path / "vehicles.json")
    monkeypatch.setattr(reminder, "SENT_PATH", tmp_path / "sent_log.json")
    monkeypatch.setattr(bitable, "load_stores", lambda: [])

    rel_path = tmp_path / "客户车辆关系20261210.xlsx"
    wb_rel = Workbook()
    ws_rel = wb_rel.active
    ws_rel.title = "客户车辆关系20261210"
    ws_rel.append(["VIN", "车系名称", "数据类型", "所属门店编码", "所属门店名称", "创建时间"])
    ws_rel.append(["LSVDELIV000000001", "全新M817", "客户", "S001", "武汉交付中心", "2026-09-12"])
    ws_rel.append(["LSVDELIV000000002", "全新M817", "客户", "S001", "武汉交付中心", "2026-09-12"])
    wb_rel.save(rel_path)

    del_path = tmp_path / "预订订单_改版_明细.xlsx"
    wb_del = Workbook()
    ws_del = wb_del.active
    ws_del.title = "预订订单数据明细"
    ws_del.append([
        "VIN码", "交付时间", "订单状态", "交付城市", "购车性质", "车辆开票价", "锁单时间",
        "客户手机号", "车主姓名", "身份证号", "登录密码",
    ])
    ws_del.append([
        "LSVDELIV000000001", "2026年9月12日 10:00:00", "已交付", "武汉市", "个人零售", 358000, "2026年8月20日 09:30:00",
        "13800138000", "张三", "420100199001011234", "pw_secret_1",
    ])
    ws_del.append([
        "LSVDELIV000000002", "2026年9月12日 11:00:00", "已交付", "北京市", "大客户采购", 329000, "2026年8月25日 16:00:00",
        "13900139000", "李四", "11010019900101123X", "pw_secret_2",
    ])
    wb_del.save(del_path)

    res = vehicles_mod.import_dual(rel_path, del_path)
    expected_headers = [
        "VIN码", "交付时间", "订单状态", "交付城市", "购车性质", "车辆开票价", "锁单时间",
        "客户手机号", "车主姓名", "身份证号",
    ]
    assert res["stats"]["delivery_headers"] == expected_headers
    assert set(res["stats"]["skipped_pii_headers"]) == {"登录密码"}

    loaded = vehicles_mod.load_vehicles()
    dumped = json.dumps(loaded, ensure_ascii=False)
    # 仅手机号与 18 位身份证号脱敏（明文绝不落库，高危密码列剔除），车主姓名完整保留不做脱敏
    for secret in ("13800138000", "420100199001011234", "13900139000", "11010019900101123X", "pw_secret_1"):
        assert secret not in dumped
    assert loaded[0]["delivery_fields"]["车主姓名"] == "张三"
    assert loaded[1]["delivery_fields"]["车主姓名"] == "李四"
    assert loaded[0]["delivery_fields"]["客户手机号"] == "138****8000"
    assert loaded[0]["delivery_fields"]["身份证号"] == "420100********1234"
    assert loaded[1]["delivery_fields"]["身份证号"] == "110100********123X"

    assert loaded[0]["delivery_fields"]["交付城市"] == "武汉市"
    assert loaded[0]["delivery_fields"]["车辆开票价"] == "358000"
    assert vehicles_mod.load_delivery_headers() == expected_headers

    # Schema 应自动暴露所有交付明细列、推断类型与真实候选值
    schema = build_rules_schema(loaded, [], delivery_headers=vehicles_mod.load_delivery_headers())
    by_key = {f["key"]: f for f in schema["fields"]}
    city_f = by_key["delivery:交付城市"]
    assert city_f["group"] == "车辆交付明细"
    assert city_f["type"] == "enum"
    assert {o["value"] for o in city_f["options"]} == {"武汉市", "北京市"}

    price_f = by_key["delivery:车辆开票价"]
    assert price_f["type"] == "number"
    assert {o["value"] for o in price_f["options"]} == {"358000", "329000"}

    lock_f = by_key["delivery:锁单时间"]
    assert lock_f["type"] == "date"
    assert any(d["value"] == "delivery:锁单时间" for d in schema["date_fields"])
    assert any(t["key"] == "delivery:交付城市" for t in schema["template_vars"])

    # 使用交付明细自定义字段构建规则（文本枚举 + 数值比较 + 中文日期比较 + 模板变量）
    rule = normalize_rule({
        "id": "r-delivery-custom",
        "name": "武汉高配零售客户",
        "trigger": {"date_field": "delivery:锁单时间", "offset_days": 10, "time": "09:30"},
        "match_mode": "all",
        "conditions": [
            {"field": "delivery:交付城市", "op": "in", "value": ["武汉市"]},
            {"field": "delivery:购车性质", "op": "eq", "value": "个人零售"},
            {"field": "delivery:车辆开票价", "op": "gte", "value": 350000},
            {"field": "delivery:锁单时间", "op": "between", "value": ["2026-08-01", "2026-08-31"]},
        ],
        "message_template": "VIN:{vin} 城市:{delivery:交付城市} 性质:{delivery:购车性质}",
    })
    assert rule_due_date(loaded[0], rule) == "2026-08-30"
    assert evaluate_rule_conditions(loaded[0], rule)["matched"] is True
    assert evaluate_rule_conditions(loaded[1], rule)["matched"] is False
    assert render_rule_message(rule, loaded[0]) == "VIN:LSVDELIV000000001 城市:武汉市 性质:个人零售"


def test_legacy_production_templates_with_trigger_rule_line_auto_upgrade_and_sync(tmp_path, monkeypatch):
    """验证生产历史规则（含「触发规则：{rule_name}」/「触发提醒规则：{rule_name}」行）平滑升级为中文模板并同步 HeroClaw。"""
    import urllib.request
    import nss.notify_store as notify_store_mod
    from nss.rules import DEFAULT_MESSAGE_TEMPLATE

    prod_variants = [
        {
            "id": "default-nss-90d",
            "name": "全新M817 · 90天NSS调研前日提醒",
            "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:00"},
            "message_template": (
                "VIN：{vin}\n"
                "交付日期：{delivery_date}\n"
                "车牌号：{plate}\n"
                "车系：{series_name}\n"
                "车型：{model}\n"
                "交付门店：{store}\n"
                "门店服务经理：{manager_name}\n"
                "触发规则：{rule_name}\n"
                "该用户明天将会收到 NSS 满意度调研问卷，请及时跟进！"
            ),
        },
        {
            "id": "m817-90-nss-78d54f",
            "name": "M817 90天调研提醒",
            "trigger": {"date_field": "delivery_date", "offset_days": 89, "time": "09:00"},
            "message_template": (
                "VIN：{vin}\n"
                "交付日期：{delivery_date}\n"
                "车牌号：{plate}\n"
                "车系：{series_name}\n"
                "车型：{model}\n"
                "交付门店：{store}\n"
                "门店服务经理：{manager_name}\n"
                "触发规则：{rule_name}\n"
                "该用户明天将会收到 NSS 满意度调研问卷，请及时跟进！"
            ),
        },
        {
            "id": "m817-dms-180-978ff1",
            "name": "M817 180天调研提醒",
            "trigger": {"date_field": "delivery_date", "offset_days": 179, "time": "09:00"},
            "message_template": (
                "VIN：{vin}\n"
                "交付日期：{delivery_date}\n"
                "车牌号：{plate}\n"
                "车系：{series_name}\n"
                "车型：{model}\n"
                "交付门店：{store}\n"
                "门店服务经理：{manager_name}\n"
                "触发提醒规则：{rule_name}\n"
                "该用户明天将会收到 NSS 满意度调研问卷，请及时跟进！"
            ),
        },
    ]

    settings_path = _isolate_settings(
        tmp_path,
        monkeypatch,
        raw={"scheduler_enabled": False, "rules": prod_variants},
    )

    loaded_cfg = settings_mod.load_settings()
    upgraded_rules = effective_rules(loaded_cfg)
    assert len(upgraded_rules) == 3
    for item in upgraded_rules:
        assert item["message_template"] == DEFAULT_MESSAGE_TEMPLATE
        assert item["body_template"] == DEFAULT_MESSAGE_TEMPLATE
        assert "VIN：{vin}" not in item["message_template"]
        assert "车架号：{车架号}" in item["message_template"]

    # 用户真正自定义过的模板（非历史默认句式）不会被误覆盖
    custom_rule = normalize_rule({
        "id": "custom-vip",
        "name": "重点客户专享关怀",
        "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "10:00"},
        "message_template": "VIN：{vin} 交付满30天，请专属服务顾问致电回访。",
    })
    assert custom_rule["message_template"] == "VIN：{vin} 交付满30天，请专属服务顾问致电回访。"

    # 验证启动/加载同步到 HeroClaw 时，落盘文件与 HeroClaw 注册 payload 全部刷新为中文模板
    hc_synced_payloads: list[dict] = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps({"ok": True}).encode("utf-8")

    def _fake_urlopen(req, timeout=5):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        raw_body = req.data.decode("utf-8") if getattr(req, "data", None) else "{}"
        if url.endswith("/api/v1/configs/nss"):
            hc_synced_payloads.append(json.loads(raw_body))
        return _FakeResp()

    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    assert notify_store_mod.sync_unified_config_to_heroclaw(force=True, persist_migrated=True) is True
    assert len(hc_synced_payloads) == 1
    hc_rules = hc_synced_payloads[0]["rules"]
    rem_hc = [r for r in hc_rules if r["id"] != "nss_weekly_report"]
    assert len(rem_hc) == 3
    for r in rem_hc:
        assert r["body_template"] == DEFAULT_MESSAGE_TEMPLATE
        assert "VIN：{vin}" not in r["body_template"]

    persisted_disk = json.loads(settings_path.read_text(encoding="utf-8"))
    for r in persisted_disk["rules"]:
        assert r["message_template"] == DEFAULT_MESSAGE_TEMPLATE
        assert "VIN：{vin}" not in r["message_template"]

