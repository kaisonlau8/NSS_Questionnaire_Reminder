"""NSS_Questionnaire_Reminder 飞书 Todo 集成测试（全 Mock，不发真实请求）。"""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

import pytest

from mhero_auth import feishu_todo
from mhero_auth.feishu_todo import FeishuTodoClient
import nss.reminder as reminder
from nss.settings import DEFAULT_SETTINGS


@pytest.fixture(autouse=True)
def _clean_todo_caches():
    feishu_todo.clear_token_cache()
    feishu_todo.clear_permission_warning_cache()
    yield
    feishu_todo.clear_token_cache()
    feishu_todo.clear_permission_warning_cache()


class _FakeHTTPResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self.status = status
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _http_error(url: str, status: int, payload: dict) -> urllib.error.HTTPError:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return urllib.error.HTTPError(url, status, "error", {}, io.BytesIO(body))


def _make_vehicle(vin: str = "LSVTEST0000012345", **extra) -> dict:
    return {
        "vin": vin,
        "delivery_date": "2025-10-03",
        "due_date": "2026-01-01",
        "store": "猛士示例北京交付中心",
        "store_code": "DEMO001",
        "plate": "京A00001",
        "series": "全新M817",
        "series_name": "全新M817",
        "model": "全新M817 HERO",
        "aftersales_series": "全新M817",
        "data_type": "客户",
        "managers": [{"name": "示例经理", "open_id": "ou_mgr_1"}],
        "supervisors": [{"name": "示例督导", "open_id": "ou_sup_1"}],
        **extra,
    }


def _setup_isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, vehicles: list[dict], *, public_url: str = "https://sso-after-sales.m-hero.com/nss"):
    sent_file = tmp_path / "sent_log.json"
    job_log = tmp_path / "job_log.jsonl"
    monkeypatch.setattr(reminder, "SENT_PATH", sent_file)
    monkeypatch.setattr(reminder, "JOB_LOG_PATH", job_log)
    monkeypatch.setattr(reminder, "due_on", lambda day=None: [dict(v) for v in vehicles])
    monkeypatch.setattr(reminder, "enrich_vehicles", lambda vs, stores=None: [dict(v) for v in vs])
    monkeypatch.setattr(
        reminder,
        "load_settings",
        lambda: {
            "eligibility": DEFAULT_SETTINGS["eligibility"],
            "offset_days": 89,
            "public_base_url": public_url,
        },
    )
    im_sent: list[tuple[str, str]] = []
    monkeypatch.setattr(reminder, "send_text_message", lambda oid, txt: im_sent.append((oid, txt)))
    return sent_file, job_log, im_sent


def test_nss_creates_feishu_todos_and_persists_task_guids_and_force_upserts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    sent_file, _job_log, im_sent = _setup_isolated_env(monkeypatch, tmp_path, [_make_vehicle()])
    http_calls: list[dict] = []
    seq = {"n": 0}

    def fake_urlopen(req, timeout=15.0):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        rec = {"method": req.get_method(), "url": req.full_url, "body": body}
        http_calls.append(rec)
        if req.full_url.endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse({"code": 0, "tenant_access_token": "tok_nss", "expire": 7200})
        if rec["method"] == "POST" and "/task/v2/tasks" in rec["url"]:
            seq["n"] += 1
            return _FakeHTTPResponse({
                "code": 0,
                "data": {"task": {"guid": f"nss_guid_{seq['n']}", "url": f"https://todo/{seq['n']}"}},
            })
        if rec["method"] == "PATCH" and "/task/v2/tasks/" in rec["url"]:
            guid = rec["url"].split("/task/v2/tasks/")[1].split("?")[0]
            return _FakeHTTPResponse({"code": 0, "data": {"task": {"guid": guid, "url": f"https://todo/{guid}"}}})
        raise AssertionError(rec)

    monkeypatch.setattr(feishu_todo.urllib.request, "urlopen", fake_urlopen)
    cli = FeishuTodoClient("cli_nss_test", "sec_nss")

    # 第一次发送：为经理和督导各创建 1 条 Todo，并持久化到 sent_log.json
    res = reminder.run_reminders(day="2026-01-01", dry_run=False, todo_client=cli)
    assert res["sent"] == 1
    assert res["todo_created"] == 2
    assert res["todo_updated"] == 0
    assert res["todo_permission_missing"] is False
    assert [oid for oid, _ in im_sent] == ["ou_mgr_1", "ou_sup_1"]

    saved = json.loads(sent_file.read_text(encoding="utf-8"))
    assert len(saved["items"]) == 1
    entry = saved["items"][0]
    assert entry["feishu_tasks"] == {"ou_mgr_1": "nss_guid_1", "ou_sup_1": "nss_guid_2"}
    assert [r["task_guid"] for r in entry["recipients"]] == ["nss_guid_1", "nss_guid_2"]

    post_bodies = [c["body"] for c in http_calls if c["method"] == "POST" and "/task/v2/tasks" in c["url"]]
    assert len(post_bodies) == 2
    assert "猛士示例北京交付中心" in post_bodies[0]["summary"]
    assert "012345" in post_bodies[0]["summary"]
    assert post_bodies[0]["origin"]["href"]["url"] == "https://sso-after-sales.m-hero.com/nss/?date=2026-01-01"
    assert post_bodies[0]["origin"]["href"]["title"] == "进入 NSS 问卷提醒"
    assert "进入 NSS 问卷提醒：https://sso-after-sales.m-hero.com/nss/?date=2026-01-01" in post_bodies[0]["description"]
    assert post_bodies[0]["members"] == [{"id": "ou_mgr_1", "type": "user", "role": "assignee"}]

    # 第二次普通运行：已去重跳过，不新增 IM 也不新增 Todo
    res_dup = reminder.run_reminders(day="2026-01-01", dry_run=False, todo_client=cli)
    assert res_dup["skipped"] == 1
    assert res_dup["todo_created"] == 0
    assert res_dup["todo_updated"] == 0

    # force=True 重发：复用已有 task_guid 执行 PATCH 更新，不产生重复 Todo
    res_force = reminder.run_reminders(day="2026-01-01", dry_run=False, force=True, todo_client=cli)
    assert res_force["sent"] == 1
    assert res_force["todo_created"] == 0
    assert res_force["todo_updated"] == 2
    patch_calls = [c for c in http_calls if c["method"] == "PATCH"]
    assert len(patch_calls) == 2


def test_nss_dry_run_suppresses_todo_creation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _setup_isolated_env(monkeypatch, tmp_path, [_make_vehicle()])

    class _FailTodoClient:
        def upsert_todo(self, *args, **kwargs):
            raise AssertionError("dry_run must NEVER invoke todo_client")

    res = reminder.run_reminders(day="2026-01-01", dry_run=True, todo_client=_FailTodoClient())
    assert res["dry_run"] is True
    assert res["sent"] == 0
    assert res["todo_created"] == 0
    assert res["items"][0]["status"] == "dry_run"


def test_nss_permission_denied_99991672_does_not_block_im_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    sent_file, _job_log, im_sent = _setup_isolated_env(monkeypatch, tmp_path, [_make_vehicle()])

    def fake_urlopen(req, timeout=15.0):
        if req.full_url.endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse({"code": 0, "tenant_access_token": "tok_denied", "expire": 7200})
        raise _http_error(
            req.full_url,
            400,
            {
                "code": 99991672,
                "msg": "Access denied. Required scopes: [task:task:write]",
                "error": {"permission_violations": [{"subject": "task:task:write"}]},
            },
        )

    monkeypatch.setattr(feishu_todo.urllib.request, "urlopen", fake_urlopen)
    cli = FeishuTodoClient("cli_nss_denied", "sec")

    res = reminder.run_reminders(day="2026-01-01", dry_run=False, todo_client=cli)
    assert res["sent"] == 1
    assert res["failed"] == 0
    assert res["todo_created"] == 0
    assert res["todo_permission_missing"] is True
    assert len(im_sent) == 2
    assert res["items"][0]["status"] == "sent"
    saved = json.loads(sent_file.read_text(encoding="utf-8"))
    assert len(saved["items"]) == 1
    assert "feishu_tasks" not in saved["items"][0]


def test_nss_graceful_fallback_when_mhero_auth_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _setup_isolated_env(monkeypatch, tmp_path, [_make_vehicle()])
    monkeypatch.setattr(reminder, "_feishu_todo_from_env", None)
    assert reminder.get_todo_client() is None

    res = reminder.run_reminders(day="2026-01-01", dry_run=False)
    assert res["sent"] == 1
    assert res["todo_created"] == 0
    assert res["todo_errors"] == 0


@pytest.mark.parametrize(
    ("todo_for_supervisor", "todo_for_store", "expected_assignees"),
    [
        (True, True, ["ou_mgr_1", "ou_sup_1"]),
        (False, True, ["ou_mgr_1"]),
        (True, False, ["ou_sup_1"]),
        (False, False, []),
    ],
)
def test_nss_todo_target_config_gating_keeps_im_intact(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    todo_for_supervisor: bool,
    todo_for_store: bool,
    expected_assignees: list[str],
):
    _sent_file, _job_log, im_sent = _setup_isolated_env(monkeypatch, tmp_path, [_make_vehicle()])
    created_assignees: list[str] = []

    def fake_urlopen(req, timeout=15.0):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        if req.full_url.endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse({"code": 0, "tenant_access_token": "tok_cfg", "expire": 7200})
        if req.get_method() == "POST" and "/task/v2/tasks" in req.full_url:
            created_assignees.extend(m["id"] for m in body["members"])
            return _FakeHTTPResponse({
                "code": 0,
                "data": {"task": {"guid": f"g_{len(created_assignees)}", "url": ""}},
            })
        raise AssertionError(req.full_url)

    monkeypatch.setattr(feishu_todo.urllib.request, "urlopen", fake_urlopen)
    cli = FeishuTodoClient("cli_nss_cfg", "sec")

    res = reminder.run_reminders(
        day="2026-01-01",
        dry_run=False,
        todo_client=cli,
        todo_config={
            "todo_for_supervisor": todo_for_supervisor,
            "todo_for_store": todo_for_store,
        },
    )
    # 无论待办配置如何，两位收件人的 IM 私聊都照常发送
    assert [oid for oid, _ in im_sent] == ["ou_mgr_1", "ou_sup_1"]
    assert res["sent"] == 1
    assert created_assignees == expected_assignees
    assert res["todo_created"] == len(expected_assignees)
    assert res["todo_config"] == {
        "todo_for_supervisor": todo_for_supervisor,
        "todo_for_store": todo_for_store,
    }


def test_nss_api_settings_persists_feishu_todo_and_dashboard_renders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    import app as nss_app
    import nss.settings as settings_mod

    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", settings_file)
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")

    client = nss_app.app.test_client()

    # 默认 GET /api/settings 返回两个开关均为 True
    r_get0 = client.get("/api/settings")
    assert r_get0.status_code == 200
    d0 = r_get0.get_json()
    assert d0["ok"] is True
    assert d0["feishu_todo"] == {"todo_for_supervisor": True, "todo_for_store": True}
    assert d0["settings"]["feishu_todo"] == {"todo_for_supervisor": True, "todo_for_store": True}
    orig_offset = d0["settings"]["offset_days"]

    # POST /api/settings（嵌套 feishu_todo）
    r_post1 = client.post(
        "/api/settings",
        json={"feishu_todo": {"todo_for_supervisor": False, "todo_for_store": True}},
    )
    assert r_post1.status_code == 200
    d1 = r_post1.get_json()
    assert d1["feishu_todo"] == {"todo_for_supervisor": False, "todo_for_store": True}
    assert d1["settings"]["offset_days"] == orig_offset

    # 持久化校验
    r_get1 = client.get("/api/settings")
    assert r_get1.get_json()["feishu_todo"] == {"todo_for_supervisor": False, "todo_for_store": True}

    # 也支持顶层字段更新
    r_post2 = client.post(
        "/api/settings",
        json={"todo_for_supervisor": True, "todo_for_store": False},
    )
    assert r_post2.status_code == 200
    assert r_post2.get_json()["feishu_todo"] == {"todo_for_supervisor": True, "todo_for_store": False}

    # 首页与通知管理页统一收敛：首页不再重复放置双套待办开关，统一引导至 /notifications 管理发送方式与接收对象
    html = client.get("/").get_data(as_text=True)
    assert 'href="/notifications"' in html
    assert 'id="nss-todo-supervisor"' not in html
    notify_html = client.get("/notifications").get_data(as_text=True)
    assert "同时发飞书通知与待办" in notify_html
    assert "仅发飞书待办" in notify_html
    assert "区域服务督导" in notify_html
    assert "门店服务经理" in notify_html
