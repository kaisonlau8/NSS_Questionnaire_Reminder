"""NSS 五级角色权限控制（RBAC）、门店行级数据隔离与 1360px/24px 版式统一单元测试（100% 合成脱敏数据）。"""

from __future__ import annotations

import io
import json
from datetime import timedelta
from pathlib import Path

from openpyxl import load_workbook
import pytest

import app as app_module
from mhero_auth import policy as auth_policy
from mhero_auth import store_groups as sg_module
from mhero_auth.core import AuthConfig
import nss.bitable as bitable_module
import nss.cohorts as cohorts_module
import nss.matching as matching_module
import nss.notify_store as notify_store_module
import nss.paths as paths_module
import nss.reminder as reminder_module
import nss.settings as settings_module
import nss.survey_participation as sp_module
from nss.time_utils import beijing_today
from nss.weekly_report import build_weekly_report, write_weekly_excel


VIN_STORE_A = "LMH917SYNTH000101"
VIN_STORE_A_ALIAS = "LMH917SYNTH000102"
VIN_STORE_B = "LMH917SYNTH000202"
VIN_UNMATCHED = "LMH917SYNTH000999"


@pytest.fixture()
def isolated_nss_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """构建带真实 mhero_auth Cookie + permissions-policy.json + 合成车辆/门店/周报的隔离测试环境。"""
    settings_path = tmp_path / "settings.json"
    rules_path = tmp_path / "notify_rules.json"
    nat_path = tmp_path / "national_recipients.json"
    sent_path = tmp_path / "sent.json"
    logs_path = tmp_path / "jobs.jsonl"
    weekly_dir = tmp_path / "weekly_reports"
    weekly_dir.mkdir(parents=True, exist_ok=True)
    cohorts_cache = tmp_path / "cohorts_cache.json"
    cohorts_rec_dir = tmp_path / "cohort_records"
    cohorts_rec_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(paths_module, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(paths_module, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")
    monkeypatch.setattr(paths_module, "NOTIFY_RULES_PATH", rules_path)
    monkeypatch.setattr(paths_module, "NATIONAL_RECIPIENTS_PATH", nat_path)
    monkeypatch.setattr(paths_module, "SENT_PATH", sent_path)
    monkeypatch.setattr(paths_module, "JOB_LOG_PATH", logs_path)
    monkeypatch.setattr(settings_module, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(settings_module, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")
    monkeypatch.setattr(notify_store_module, "sync_unified_config_to_heroclaw", lambda *a, **kw: True)
    monkeypatch.setattr(app_module, "sync_unified_config_to_heroclaw", lambda *a, **kw: True)
    monkeypatch.setattr(reminder_module, "SENT_PATH", sent_path)
    monkeypatch.setattr(reminder_module, "JOB_LOG_PATH", logs_path)
    monkeypatch.setattr(app_module, "WEEKLY_REPORT_DIR", weekly_dir)
    monkeypatch.setattr(cohorts_module, "COHORTS_CACHE_PATH", cohorts_cache)
    monkeypatch.setattr(cohorts_module, "COHORTS_RECORDS_CACHE_DIR", cohorts_rec_dir)
    monkeypatch.setattr(cohorts_module, "_should_call_remote", lambda: False)
    cohorts_module._MEM_LIST_CACHE.clear()
    monkeypatch.setenv("MHERO_GROUPS_URL", "")
    monkeypatch.setenv("NSS_DMS_REGION_DB", str(tmp_path / "missing.sqlite3"))

    # 合成 store_groups.json（含旧称别名映射至 MSCHUB002）
    sg_path = tmp_path / "store_groups.json"
    sg_doc = {
        "version": 1,
        "stores": [
            {
                "code": "MSCHUB002",
                "name": "合成江城用户中心",
                "full_name": "合成江城汽车销售服务有限公司",
                "region": "华中测试区",
                "status": "active",
                "store_type": "直营",
                "store_func": "全功能",
                "supervisor_name": "赵测试",
                "service_manager_names": ["钱经理"],
                "aliases": ["江城旧交付中心"],
            },
            {
                "code": "MSCHUB009",
                "name": "合成锦城用户中心",
                "full_name": "合成锦城汽车销售服务有限公司",
                "region": "西南测试区",
                "status": "active",
                "store_type": "代理",
                "store_func": "全功能",
                "supervisor_name": "孙测试",
                "service_manager_names": ["李经理"],
                "aliases": [],
            },
        ],
        "groups": [],
    }
    sg_path.write_text(json.dumps(sg_doc, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("MHERO_STORE_GROUPS_FILE", str(sg_path))
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(sg_path))
    if hasattr(sg_module, "reset_cache"):
        sg_module.reset_cache()
    matching_module._SQLITE_REGION_CACHE.clear()
    app_module._SCHEMA_CACHE.clear()

    stores = [
        {
            "code": "MSCHUB002",
            "name": "合成江城用户中心",
            "region": "华中测试区",
            "managers": [{"name": "钱经理", "open_id": "ou_mgr_a"}],
            "supervisors": [{"name": "赵测试", "open_id": "ou_sup_a"}],
            "aliases": ["江城旧交付中心"],
        },
        {
            "code": "MSCHUB009",
            "name": "合成锦城用户中心",
            "region": "西南测试区",
            "managers": [{"name": "李经理", "open_id": "ou_mgr_b"}],
            "supervisors": [{"name": "孙测试", "open_id": "ou_sup_b"}],
            "aliases": [],
        },
    ]
    supervisors = [
        {"name": "赵测试", "region": "华中测试区", "open_id": "ou_sup_a"},
        {"name": "孙测试", "region": "西南测试区", "open_id": "ou_sup_b"},
    ]

    today = beijing_today()
    due_delivery_iso = (today - timedelta(days=89)).isoformat()
    vehicles = [
        {
            "vin": VIN_STORE_A,
            "owner_id": "OWN_SYNTH_A1",
            "customer_name": "测试车主甲",
            "plate": "鄂A00001",
            "delivery_date": due_delivery_iso,
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
            "store_code": "MSCHUB002",
            "store": "合成江城用户中心",
        },
        {
            "vin": VIN_STORE_A_ALIAS,
            "owner_id": "OWN_SYNTH_A2",
            "customer_name": "测试车主乙",
            "plate": "鄂A00002",
            "delivery_date": due_delivery_iso,
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
            "store_code": "",
            "store": "江城旧交付中心",
        },
        {
            "vin": VIN_STORE_B,
            "owner_id": "OWN_SYNTH_B1",
            "customer_name": "测试车主丙",
            "plate": "川A00009",
            "delivery_date": due_delivery_iso,
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
            "store_code": "MSCHUB009",
            "store": "合成锦城用户中心",
        },
        {
            "vin": VIN_UNMATCHED,
            "owner_id": "OWN_SYNTH_U1",
            "customer_name": "测试车主丁",
            "plate": "京A00999",
            "delivery_date": due_delivery_iso,
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
            "store_code": "UNKNOWN999",
            "store": "未知店外网点",
        },
    ]
    participation = {
        "ok": True,
        "synced_at": "2026-12-30 08:00:00",
        "participating_vins": [VIN_STORE_A],
        "participating_vin_count": 1,
        "aftersales_nps_scores": {VIN_STORE_A: 10},
    }

    for mod in (app_module, matching_module, reminder_module, bitable_module):
        if hasattr(mod, "load_stores"):
            monkeypatch.setattr(mod, "load_stores", lambda: stores)
    monkeypatch.setattr(app_module, "load_supervisors", lambda: supervisors)
    monkeypatch.setattr(app_module, "load_vehicles", lambda: vehicles)
    monkeypatch.setattr(reminder_module, "load_vehicles", lambda: vehicles)
    monkeypatch.setattr(cohorts_module, "load_vehicles", lambda: vehicles)
    monkeypatch.setattr(app_module, "load_survey_participation", lambda: participation)
    monkeypatch.setattr(reminder_module, "load_survey_participation", lambda: participation)
    monkeypatch.setattr(sp_module, "load_survey_participation", lambda: participation)

    sent_path.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "vin": VIN_STORE_A,
                        "store": "合成江城用户中心",
                        "store_code": "MSCHUB002",
                        "region": "华中测试区",
                        "due_date": today.isoformat(),
                        "sent_at": f"{today.isoformat()}T09:05:00+08:00",
                        "rule_id": "default-89d",
                        "rule_name": "默认规则",
                        "recipients": [{"name": "钱经理", "role": "store", "open_id": "ou_mgr_a"}],
                    },
                    {
                        "vin": VIN_STORE_B,
                        "store": "合成锦城用户中心",
                        "store_code": "MSCHUB009",
                        "region": "西南测试区",
                        "due_date": today.isoformat(),
                        "sent_at": f"{today.isoformat()}T09:06:00+08:00",
                        "rule_id": "default-89d",
                        "rule_name": "默认规则",
                        "recipients": [{"name": "李经理", "role": "store", "open_id": "ou_mgr_b"}],
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    logs_path.write_text(
        json.dumps({"at": "2026-12-30 09:00:00", "date": today.isoformat(), "due_count": 4, "sent": 2, "unmatched": 1}, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )

    # 生成含两家门店明细与汇总的合成周报 Excel
    monday = today - timedelta(days=today.weekday())
    weekly_filename = f"{monday.isoformat()}_weekly.xlsx"
    rep = build_weekly_report(
        monday,
        json.loads(sent_path.read_text(encoding="utf-8")),
        [
            {
                "record_id": "rec_a",
                "fields": {
                    "调研类型": "NPS调研",
                    "调研期数": "90天",
                    "VIN": VIN_STORE_A,
                    "交付门店名称": "合成江城用户中心",
                    "大区名称": "华中测试区",
                    "任务生成时间": f"{today.isoformat()}T10:00:00+08:00",
                    "问卷提交时间": f"{today.isoformat()}T11:00:00+08:00",
                    "1.推荐可能性": "10",
                },
            },
            {
                "record_id": "rec_b_unreminded",
                "fields": {
                    "调研类型": "NPS调研",
                    "调研期数": "90天",
                    "VIN": "LMH917SYNTH000299",
                    "交付门店名称": "合成锦城用户中心",
                    "大区名称": "西南测试区",
                    "任务生成时间": f"{today.isoformat()}T10:30:00+08:00",
                    "问卷提交时间": f"{today.isoformat()}T11:30:00+08:00",
                    "1.推荐可能性": "8",
                },
            },
        ],
    )
    write_weekly_excel(rep, weekly_dir / weekly_filename, participation=participation)

    # 配置真实 mhero_auth + permissions-policy.json
    overrides_path = tmp_path / "account-overrides.json"
    overrides_path.write_text("{}", encoding="utf-8")
    policy_path = tmp_path / "permissions-policy.json"
    base_pol = auth_policy.default_policy_doc()
    base_pol["accounts"] = {
        "store_bound_a": {"store_codes": ["MSCHUB002"], "regions": [], "use_template_apps": True, "custom_apps": []},
        "store_unbound": {"store_codes": [], "regions": [], "use_template_apps": True, "custom_apps": []},
    }
    policy_path.write_text(json.dumps(base_pol, ensure_ascii=False), encoding="utf-8")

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
        overrides_file=str(overrides_path),
        policy_file=str(policy_path),
        public_get_paths=["/ds/brand/*"],
        admin_paths=app_module._NSS_ADMIN_PATHS,
        user_get_paths=app_module._NSS_USER_GET_PATHS,
    )
    monkeypatch.setattr(auth, "cfg", cfg)

    def make_client(username: str, role: str, *, display: str = "", ga: bool = False, gr: bool = False):
        c = app_module.app.test_client()
        token = auth._sign(
            {
                "app": "nss",
                "sub": f"sub_{username}",
                "name": username,
                "dn": display or username,
                "role": role,
                "ga": ga,
                "gr": gr,
                "apps": ["nss", "groups"] if role in ("admin", "readonly_admin", "supervisor") else ["nss"],
                "ha": True,
                "exp": auth.cfg.clock() + 3600,
            }
        )
        c.set_cookie(auth.cfg.cookie_name, token)
        return c

    return {
        "make_client": make_client,
        "today": today.isoformat(),
        "weekly_filename": weekly_filename,
    }


def test_admin_full_read_write_access(isolated_nss_env):
    client = isolated_nss_env["make_client"]("admin_user", "admin", display="张管理员", ga=True)
    today = isolated_nss_env["today"]

    r_home = client.get("/")
    assert r_home.status_code == 200
    html = r_home.get_data(as_text=True)
    assert 'href="/notifications"' in html
    assert 'id="btn-send"' in html
    assert 'id="btn-sync"' not in html
    assert 'id="btn-due"' not in html

    assert client.get("/data").status_code == 200
    assert client.get("/notifications").status_code == 200
    assert client.get("/rules").status_code == 302
    assert client.get("/stores/MSCHUB002").status_code == 200
    assert client.get("/stores/MSCHUB009").status_code == 200
    assert client.get("/weekly-reports").status_code == 200
    assert client.get(f"/weekly-reports/{isolated_nss_env['weekly_filename']}").status_code == 200

    due = client.get(f"/api/due?date={today}").get_json()
    assert due["ok"] is True
    due_vins = {it["vin"] for it in due["items"]}
    assert {VIN_STORE_A, VIN_STORE_A_ALIAS, VIN_STORE_B}.issubset(due_vins)

    # 管理员允许新建与删除规则
    created = client.post(
        "/api/rules",
        json={"name": "合成测试新规则", "trigger": {"date_field": "delivery_date", "offset_days": 30, "time": "10:00"}},
    )
    assert created.status_code == 201
    rid = created.get_json()["rule"]["id"]
    assert client.delete(f"/api/rules/{rid}").status_code == 200


def test_readonly_admin_reads_all_including_notifications_but_zero_writes(isolated_nss_env):
    client = isolated_nss_env["make_client"]("ro_user", "readonly_admin", display="王只读", gr=True)
    today = isolated_nss_env["today"]

    r_home = client.get("/")
    assert r_home.status_code == 200
    home_html = r_home.get_data(as_text=True)
    assert 'href="/notifications"' in home_html
    assert 'id="btn-send"' not in home_html
    assert 'id="btn-dry"' not in home_html
    assert 'id="btn-sync"' not in home_html

    assert client.get("/data").status_code == 200
    assert client.get("/rules").status_code == 302
    r_notif = client.get("/notifications")
    assert r_notif.status_code == 200
    notif_html = r_notif.get_data(as_text=True)
    assert "当前为只读查看视图" in notif_html
    assert 'id="btn-new-reminder-rule"' not in notif_html

    assert client.get("/api/rules").status_code == 200
    assert client.get("/api/notifications/config").status_code == 200
    assert client.get(f"/api/due?date={today}").status_code == 200
    assert client.get("/stores/MSCHUB009").status_code == 200
    assert client.get("/weekly-reports").status_code == 200

    # 任何写/触发接口一律 403
    for path, body in (
        ("/api/rules", {"name": "禁止新建"}),
        ("/api/rules/preview", {"rule": {"name": "禁止试算"}}),
        ("/api/notifications/rules", {"name": "禁止保存"}),
        ("/api/notifications/test", {"rule_id": "default-89d", "dry_run": True}),
        ("/api/national-recipients", {"name": "测试", "phone": "13800001111"}),
        ("/api/run", {"date": today, "dry_run": True}),
        ("/api/run", {"date": today, "dry_run": False}),
        ("/api/sync", {}),
        ("/api/settings", {}),
        ("/api/scheduler/start", {}),
    ):
        resp = client.post(path, json=body)
        assert resp.status_code == 403, f"expected 403 for readonly_admin POST {path}, got {resp.status_code}"


def test_supervisor_national_read_benchmarked_but_no_global_config_or_writes(isolated_nss_env):
    client = isolated_nss_env["make_client"]("sup_user", "supervisor", display="赵测试")
    today = isolated_nss_env["today"]

    r_home = client.get("/")
    assert r_home.status_code == 200
    html = r_home.get_data(as_text=True)
    # 顶栏与页面隐藏通知管理及一切写/同步/发送按钮
    assert 'href="/notifications"' not in html
    assert 'id="btn-send"' not in html
    assert 'id="btn-dry"' not in html
    assert 'id="btn-sync"' not in html

    # 全国业务数据可读可对标（含跨区门店、回访底表、周报）
    st = client.get("/api/status").get_json()
    assert st["store_count"] == 2
    due = client.get(f"/api/due?date={today}").get_json()
    assert {VIN_STORE_A, VIN_STORE_A_ALIAS, VIN_STORE_B}.issubset({x["vin"] for x in due["items"]})
    assert client.get("/data").status_code == 200
    assert client.get("/stores/MSCHUB002").status_code == 200
    assert client.get("/stores/MSCHUB009").status_code == 200
    assert client.get("/weekly-reports").status_code == 200
    assert client.get(f"/weekly-reports/{isolated_nss_env['weekly_filename']}").status_code == 200

    # 全局配置与所有写操作全部 403
    for blocked_get in (
        "/rules",
        "/notifications",
        "/notifications/heroclaw",
        "/api/rules",
        "/api/rules/schema",
        "/api/notifications/config",
        "/api/national-recipients",
        "/api/settings",
        "/api/datasets",
    ):
        assert client.get(blocked_get).status_code == 403, f"expected 403 on {blocked_get}"
    for blocked_post in ("/api/run", "/api/sync", "/api/rules", "/api/notifications/rules"):
        assert client.post(blocked_post, json={}).status_code == 403


def test_store_strict_row_level_isolation_and_scoped_weekly_export(isolated_nss_env):
    client = isolated_nss_env["make_client"]("store_bound_a", "store", display="钱经理")
    today = isolated_nss_env["today"]

    # 1. 首页与 /api/status 严格仅统计已绑定的 MSCHUB002（含通过 store_groups 旧称映射的 VIN_STORE_A_ALIAS）
    r_home = client.get("/")
    assert r_home.status_code == 200
    home_html = r_home.get_data(as_text=True)
    assert 'href="/notifications"' not in home_html
    assert 'id="btn-send"' not in home_html
    assert VIN_STORE_B not in home_html
    assert "合成锦城用户中心" not in home_html

    st = client.get("/api/status").get_json()
    assert st["auth_scope"]["role"] == "store"
    assert st["auth_scope"]["store_codes"] == ["MSCHUB002"]
    assert st["vehicles"]["count"] == 2
    assert st["store_count"] == 1
    assert [s["code"] for s in st["stores"]] == ["MSCHUB002"]
    assert st["sent_today"] == 1

    # 2. /api/due、/api/cohorts/default-delivery/vehicles、/api/unmatched 严禁泄露他店或未匹配车辆
    due = client.get(f"/api/due?date={today}").get_json()
    assert {x["vin"] for x in due["items"]} == {VIN_STORE_A, VIN_STORE_A_ALIAS}

    preview = client.get("/api/cohorts/default-delivery/vehicles").get_json()
    assert preview["summary"]["total"] == 2
    assert preview["summary"]["unmatched_store_count"] == 0
    assert {x["vin"] for x in preview["items"]} == {VIN_STORE_A, VIN_STORE_A_ALIAS}

    unm = client.get("/api/unmatched").get_json()
    assert unm["count"] == 0 and unm["items"] == []

    # 3. 单店详情：访问本店 200，访问非绑定门店 MSCHUB009 严格 403
    r_my_store = client.get("/stores/MSCHUB002")
    assert r_my_store.status_code == 200
    assert VIN_STORE_A in r_my_store.get_data(as_text=True)
    assert client.get("/stores/MSCHUB009").status_code == 403
    assert client.get("/api/stores/MSCHUB009").status_code == 403

    # 4. 周报导出：仅保留 MSCHUB002 的明细与汇总，绝不包含 MSCHUB009 的 VIN 或门店行
    dl = client.get(f"/weekly-reports/{isolated_nss_env['weekly_filename']}")
    assert dl.status_code == 200
    wb = load_workbook(io.BytesIO(dl.data))
    det_rows = list(wb["提醒明细"].iter_rows(min_row=2, values_only=True))
    assert [r[0] for r in det_rows] == [VIN_STORE_A]
    unr_rows = list(wb["未提醒但已填写"].iter_rows(min_row=2, values_only=True))
    assert unr_rows == []
    sum_text = json.dumps(list(wb["汇总"].iter_rows(min_row=2, values_only=True)), ensure_ascii=False)
    assert "合成锦城用户中心" not in sum_text
    assert "MSCHUB009" not in sum_text
    wb.close()

    # 5. 配置页、分群跳转与全部写接口一律 403
    assert client.get("/notifications").status_code == 403
    assert client.get("/cohorts/manage").status_code == 403
    assert client.post("/api/run", json={"date": today, "dry_run": True}).status_code == 403


def test_unbound_store_account_never_falls_back_to_all_data(isolated_nss_env):
    client = isolated_nss_env["make_client"]("store_unbound", "store", display="未绑店账号")
    today = isolated_nss_env["today"]

    r_home = client.get("/")
    assert r_home.status_code == 200
    html = r_home.get_data(as_text=True)
    assert "尚未绑定所属门店" in html

    st = client.get("/api/status").get_json()
    assert st["auth_scope"]["store_unbound"] is True
    assert st["vehicles"]["count"] == 0
    assert st["stores"] == []
    assert st["due_eligible_today"] == 0

    due = client.get(f"/api/due?date={today}").get_json()
    assert due["count"] == 0 and due["items"] == []

    preview = client.get("/api/cohorts/default-delivery/vehicles").get_json()
    assert preview["summary"]["total"] == 0 and preview["items"] == []

    assert client.get("/stores/MSCHUB002").status_code == 403
    assert client.get(f"/weekly-reports/{isolated_nss_env['weekly_filename']}").status_code == 403


def test_ordinary_user_sees_summary_overview_only_and_zero_single_vehicle_details(isolated_nss_env):
    client = isolated_nss_env["make_client"]("normal_user", "user", display="普通员工")
    today = isolated_nss_env["today"]

    r_home = client.get("/")
    assert r_home.status_code == 200
    html = r_home.get_data(as_text=True)
    assert "各售后区域回访汇总" in html
    assert "各考核门店回访汇总" in html
    # 严禁在首页暴露任何单车 VIN、车主明细或管理导航
    for forbidden in (VIN_STORE_A, VIN_STORE_B, "测试车主甲", 'href="/data"', 'href="/weekly-reports"', 'href="/notifications"'):
        assert forbidden not in html

    st = client.get("/api/status").get_json()
    st_raw = json.dumps(st, ensure_ascii=False)
    assert st["vehicles"]["count"] == 4
    assert len(st["region_summary"]) == 2
    assert VIN_STORE_A not in st_raw and "测试车主甲" not in st_raw

    # 单店页面与 API 仅返回门店汇总头与 KPI，零车辆/车主/日志明细行
    r_store_html = client.get("/stores/MSCHUB002")
    assert r_store_html.status_code == 200
    s_html = r_store_html.get_data(as_text=True)
    assert "合成江城用户中心" in s_html
    assert VIN_STORE_A not in s_html and "测试车主甲" not in s_html
    s_api = client.get("/api/stores/MSCHUB002").get_json()
    assert s_api["detail_restricted"] is True
    assert s_api["kpis"]["vehicle_total"] == 2
    assert s_api["vehicles"] == [] and s_api["due_items"] == [] and s_api["recent_logs"] == []

    # 所有单车/单客明细页、列表 API、周报导出与配置页一律 403
    for blocked in (
        "/data",
        f"/api/due?date={today}",
        "/api/cohorts",
        "/api/cohorts/default-delivery/vehicles",
        "/api/unmatched",
        "/weekly-reports",
        f"/weekly-reports/{isolated_nss_env['weekly_filename']}",
        "/rules",
        "/notifications",
        "/api/rules",
    ):
        assert client.get(blocked).status_code == 403, f"expected 403 for user GET {blocked}"
    assert client.post("/api/run", json={"date": today, "dry_run": True}).status_code == 403


def test_unified_1360px_24px_layout_and_zero_legacy_width_overrides(isolated_nss_env):
    root = Path(app_module.__file__).resolve().parent
    templates_dir = root / "templates"
    for tpl_name in ("dashboard.html", "notifications.html", "weekly_reports.html", "store_detail.html"):
        content = (templates_dir / tpl_name).read_text(encoding="utf-8")
        assert "1180px" not in content, f"{tpl_name} still contains legacy 1180px override"
        assert "1240px" not in content, f"{tpl_name} still contains legacy 1240px override"
        assert "▼" not in content and "▾" not in content
        assert "ant-page-header-sub" not in content

    ds_css = (root / "ds" / "antd-lite.css").read_text(encoding="utf-8")
    assert "--ds-page-max: 1360px" in ds_css
    assert "--ds-page-pad: 24px" in ds_css
    assert "--ant-header-height: 56px" in ds_css

    client = isolated_nss_env["make_client"]("admin_layout", "admin", display="版式核验员", ga=True)
    for route in ("/", "/data", "/notifications", "/weekly-reports", "/stores/MSCHUB002"):
        resp = client.get(route)
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert "--ds-page-max: 1360px" in body
        assert 'id="mhero-userbar"' in body
