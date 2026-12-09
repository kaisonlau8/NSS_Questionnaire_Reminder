"""「用户是否参与调研」：缓存判定、只读同步、配置与调度挂钩测试（不联网）。"""

import json
from pathlib import Path

import pytest
from openpyxl import load_workbook

import app as app_module
import nss.matching as matching
import nss.scheduler as scheduler
import nss.settings as settings_mod
import nss.survey_participation as survey
import nss.weekly_report as weekly_model

ROOT = Path(__file__).resolve().parent.parent


def _fake_sync_payload(vins=("ABC",), **extra):
    return {
        "ok": True,
        "synced_at": "2026-12-09 00:00:05",
        "last_attempt_at": "2026-12-09 00:00:05",
        "last_error": "",
        "source": {
            "app_token": "app-test",
            "table_id": "tbl21UrApvymjWv9",
            "view_id": "vewlkVO06W",
        },
        "participating_vins": list(vins),
        "participating_vin_count": len(vins),
        "diagnostics": {
            "table_row_count": 4,
            "empty_vin_count": 1,
            "unique_vin_count": len(vins),
            "duplicate_vin_count": 0,
        },
        **extra,
    }


def test_build_participation_normalizes_vin_and_reports_diagnostics():
    records = [
        {"VIN": " ab c "},
        {"fields": {"VIN": "ABC"}},  # 归一化后重复
        {"VIN": ""},
        {"VIN": "   "},
        {"fields": {}},
        {"fields": {"VIN": "def\n"}},
    ]
    built = survey.build_participation(records)
    assert built["participating_vins"] == ["ABC", "DEF"]
    assert built["participating_vin_count"] == 2
    assert built["diagnostics"] == {
        "table_row_count": 6,
        "empty_vin_count": 3,
        "unique_vin_count": 2,
        "duplicate_vin_count": 1,
    }


def test_cache_decision_participated_not_participated_and_unsynced(tmp_path):
    assert survey.apply_participation(
        {"vin": "ABC"}, survey.load_survey_participation(tmp_path / "missing.json")
    )["用户是否参与调研"] == "未同步"
    assert survey.apply_participation(
        {"vin": "ABC"}, survey.load_survey_participation(tmp_path / "missing.json")
    )["survey_participated"] is None

    cache = survey.load_survey_participation(tmp_path / "missing.json")
    cache.update(_fake_sync_payload())
    joined = survey.apply_participation({"vin": " a b c "}, cache)
    assert joined["survey_participated"] is True
    assert joined["survey_participation_label"] == "参加"
    assert joined["用户是否参与调研"] == "参加"

    missing = survey.apply_participation({"vin": "XYZ"}, cache)
    assert missing["survey_participated"] is False
    assert missing["用户是否参与调研"] == "未参加"

    empty = survey.apply_participation({"vin": ""}, cache)
    assert empty["survey_participated"] is False
    assert empty["用户是否参与调研"] == "未参加"


def test_sync_uses_expected_readonly_source_and_writes_cache(tmp_path, monkeypatch):
    calls = []

    def fake_fetch(table_id, view_id="", *, app_token=None):
        calls.append((table_id, view_id, app_token))
        return [{"VIN": "abc"}, {"VIN": " "}, {"VIN": "DEF"}]

    monkeypatch.setattr(survey, "fetch_records", fake_fetch)
    path = tmp_path / "survey_participation.json"
    payload = survey.sync_survey_participation(
        source={
            "app_token": "app-test",
            "table_id": "tbl21UrApvymjWv9",
            "view_id": "vewlkVO06W",
        },
        path=path,
    )
    assert calls == [("tbl21UrApvymjWv9", "vewlkVO06W", "app-test")]
    assert payload["ok"] is True
    assert payload["synced_at"]
    assert payload["participating_vins"] == ["ABC", "DEF"]
    assert payload["diagnostics"]["empty_vin_count"] == 1
    loaded = survey.load_survey_participation(path)
    assert survey.is_synced(loaded)
    assert survey.participation_index(loaded) == {"ABC", "DEF"}
    assert json.loads(path.read_text(encoding="utf-8"))["participating_vins"] == ["ABC", "DEF"]


def test_sync_failure_preserves_last_success_and_records_error(tmp_path, monkeypatch):
    path = tmp_path / "survey_participation.json"
    monkeypatch.setattr(survey, "fetch_records", lambda *a, **k: [{"VIN": "abc"}])
    survey.sync_survey_participation(source={"app_token": "a", "table_id": "t", "view_id": "v"}, path=path)

    def fail(*args, **kwargs):
        raise RuntimeError("1254041 TableIdNotFound")

    monkeypatch.setattr(survey, "fetch_records", fail)
    with pytest.raises(RuntimeError, match="TableIdNotFound"):
        survey.sync_survey_participation(
            source={"app_token": "a", "table_id": "t", "view_id": "v"}, path=path
        )

    loaded = survey.load_survey_participation(path)
    assert loaded["ok"] is False
    assert "TableIdNotFound" in loaded["last_error"]
    assert survey.is_synced(loaded) is True  # 保留上次成功同步时间
    assert loaded["participating_vins"] == ["ABC"]  # 不清空成「全员未参加」


def test_sync_rejects_empty_result_when_previous_snapshot_was_large(tmp_path, monkeypatch):
    path = tmp_path / "survey_participation.json"
    old_synced_at = "2026-12-08 00:00:05"
    old_vins = [f"VIN{i:03d}" for i in range(50)]
    previous = _fake_sync_payload(vins=old_vins, synced_at=old_synced_at)
    previous["last_attempt_at"] = old_synced_at
    survey.save_json(path, previous)

    monkeypatch.setattr(survey, "fetch_records", lambda *a, **k: [{"VIN": ""}, {"VIN": "  "}])
    monkeypatch.setattr(survey, "beijing_strftime", lambda fmt: "2026-12-10 00:00:01")

    with pytest.raises(RuntimeError, match="拒绝用空结果覆盖旧快照"):
        survey.sync_survey_participation(
            source={"app_token": "a", "table_id": "t", "view_id": "v"}, path=path
        )

    loaded = survey.load_survey_participation(path)
    assert loaded["ok"] is False
    assert loaded["synced_at"] == old_synced_at  # 保留上次成功时间
    assert loaded["last_attempt_at"] == "2026-12-10 00:00:01"
    assert "unique_vin_count=0" in loaded["last_error"]
    assert "拒绝用空结果覆盖" in loaded["last_error"]
    assert loaded["participating_vins"] == old_vins  # 不把空集合写成成功快照
    assert loaded["participating_vin_count"] == 50
    assert loaded["diagnostics"]["unique_vin_count"] == 50
    assert survey.participation_index(loaded) == set(old_vins)


def test_sync_allows_empty_result_below_guard_threshold(tmp_path, monkeypatch):
    path = tmp_path / "survey_participation.json"
    previous = _fake_sync_payload(
        vins=[f"VIN{i:03d}" for i in range(49)],
        synced_at="2026-12-08 00:00:05",
    )
    survey.save_json(path, previous)

    monkeypatch.setattr(survey, "fetch_records", lambda *a, **k: [])
    monkeypatch.setattr(survey, "beijing_strftime", lambda fmt: "2026-12-10 00:00:01")

    payload = survey.sync_survey_participation(
        source={"app_token": "a", "table_id": "t", "view_id": "v"}, path=path
    )
    assert payload["ok"] is True
    assert payload["synced_at"] == "2026-12-10 00:00:01"
    assert payload["participating_vins"] == []
    assert payload["diagnostics"]["unique_vin_count"] == 0


def test_first_sync_failure_is_explicitly_unsynced(tmp_path, monkeypatch):
    path = tmp_path / "survey_participation.json"
    monkeypatch.setattr(
        survey,
        "fetch_records",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("permission denied")),
    )
    with pytest.raises(RuntimeError, match="permission denied"):
        survey.sync_survey_participation(
            source={"app_token": "a", "table_id": "t", "view_id": "v"}, path=path
        )
    loaded = survey.load_survey_participation(path)
    assert loaded["ok"] is False
    assert loaded["synced_at"] == ""
    assert loaded["participating_vins"] == []
    assert "permission denied" in loaded["last_error"]
    assert survey.apply_participation({"vin": "X"}, loaded)["用户是否参与调研"] == "未同步"


def test_default_source_is_new_90day_table_and_follows_weekly_env(tmp_path, monkeypatch):
    for name in (
        "NSS_WEEKLY_BITABLE_APP_TOKEN", "NSS_WEEKLY_BITABLE_TABLE_ID", "NSS_WEEKLY_BITABLE_VIEW_ID",
        "NSS_SURVEY_BITABLE_APP_TOKEN", "NSS_SURVEY_BITABLE_TABLE_ID", "NSS_SURVEY_BITABLE_VIEW_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")

    data = settings_mod.load_settings()
    expected = {
        "app_token": "J0BBb0z2ua4bzEs7gumc0YQXn80",
        "table_id": "tbl21UrApvymjWv9",
        "view_id": "vewlkVO06W",
    }
    assert data["weekly_report"]["source"] == expected
    assert data["survey_participation"]["source"] == expected

    monkeypatch.setenv("NSS_WEEKLY_BITABLE_TABLE_ID", "weekly-table")
    monkeypatch.setenv("NSS_WEEKLY_BITABLE_VIEW_ID", "weekly-view")
    followed = settings_mod.load_settings()
    assert followed["survey_participation"]["source"]["table_id"] == "weekly-table"
    assert followed["survey_participation"]["source"]["view_id"] == "weekly-view"

    monkeypatch.setenv("NSS_SURVEY_BITABLE_TABLE_ID", "survey-table")
    monkeypatch.setenv("NSS_SURVEY_BITABLE_VIEW_ID", "survey-view")
    dedicated = settings_mod.load_settings()
    assert dedicated["weekly_report"]["source"]["table_id"] == "weekly-table"
    assert dedicated["survey_participation"]["source"]["table_id"] == "survey-table"
    assert dedicated["survey_participation"]["source"]["view_id"] == "survey-view"


def test_survey_source_can_be_saved_independently(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")
    for name in (
        "NSS_WEEKLY_BITABLE_APP_TOKEN", "NSS_WEEKLY_BITABLE_TABLE_ID", "NSS_WEEKLY_BITABLE_VIEW_ID",
        "NSS_SURVEY_BITABLE_APP_TOKEN", "NSS_SURVEY_BITABLE_TABLE_ID", "NSS_SURVEY_BITABLE_VIEW_ID",
    ):
        monkeypatch.delenv(name, raising=False)

    saved = settings_mod.save_settings({
        "survey_participation": {"source": {"table_id": "survey-other", "view_id": "survey-view"}},
    })
    assert saved["weekly_report"]["source"]["table_id"] == "tbl21UrApvymjWv9"
    assert saved["survey_participation"]["source"] == {
        "app_token": "J0BBb0z2ua4bzEs7gumc0YQXn80",
        "table_id": "survey-other",
        "view_id": "survey-view",
    }


def test_example_settings_and_env_use_the_new_table_ids():
    example = json.loads((ROOT / "config" / "settings.example.json").read_text(encoding="utf-8"))
    assert example["weekly_report"]["source"]["table_id"] == "tbl21UrApvymjWv9"
    assert example["weekly_report"]["source"]["view_id"] == "vewlkVO06W"
    assert example["survey_participation"]["source"]["table_id"] == "tbl21UrApvymjWv9"
    env_text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "NSS_WEEKLY_BITABLE_TABLE_ID=tbl21UrApvymjWv9" in env_text
    assert "NSS_WEEKLY_BITABLE_VIEW_ID=vewlkVO06W" in env_text
    assert "NSS_SURVEY_BITABLE_TABLE_ID=" in env_text


def test_daily_sync_runs_participation_after_stores_even_if_stores_fail(monkeypatch):
    calls = []

    def fail_stores():
        calls.append("stores")
        raise RuntimeError("store sync failed")

    monkeypatch.setattr(scheduler, "sync_all", fail_stores)
    monkeypatch.setattr(scheduler, "sync_survey_participation", lambda: calls.append("survey"))
    monkeypatch.setitem(scheduler._state, "last_sync", "")
    monkeypatch.setitem(scheduler._state, "last_survey_participation", "")

    with pytest.raises(RuntimeError, match="门店同步"):
        scheduler._run_daily_sync()
    assert calls == ["stores", "survey"]
    assert scheduler._state["last_sync"] == ""
    assert scheduler._state["last_survey_participation"]


def test_api_sync_triggers_participation(monkeypatch):
    calls = []
    monkeypatch.setattr(
        app_module, "sync_all",
        lambda: calls.append("stores") or {"ok": True, "synced_at": "2026-12-09 00:00:01"},
    )
    monkeypatch.setattr(
        app_module, "sync_survey_participation",
        lambda: calls.append("survey") or _fake_sync_payload(),
    )
    monkeypatch.setattr(app_module, "load_vehicles", lambda: [{"vin": "ABC"}])

    response = app_module.app.test_client().post("/api/sync")
    assert response.status_code == 200
    data = response.get_json()
    assert calls == ["stores", "survey"]
    assert data["survey_participation"]["synced_at"] == "2026-12-09 00:00:05"
    assert data["survey_participation"]["participated_count"] == 1
    assert data["survey_participation"]["vehicle_count"] == 1


def test_api_due_includes_chinese_participation_field(monkeypatch, tmp_path):
    vehicles = [{
        "vin": "ABC",
        "store": "门店",
        "store_code": "S001",
        "delivery_date": "2026-09-01",
        "due_date": "2026-12-09",
        "series_name": "全新M817",
    }]
    monkeypatch.setattr(app_module, "load_vehicles", lambda: vehicles)
    monkeypatch.setattr(app_module, "load_survey_participation", lambda: _fake_sync_payload())
    monkeypatch.setattr(matching, "load_stores", lambda: [])
    monkeypatch.setenv("NSS_DMS_REGION_DB", str(tmp_path / "missing.sqlite3"))

    response = app_module.app.test_client().get("/api/due?date=2026-12-09")
    assert response.status_code == 200
    item = response.get_json()["items"][0]
    assert item["survey_participated"] is True
    assert item["用户是否参与调研"] == "参加"
    assert item["survey_participation_label"] == "参加"


def test_status_summary_counts_relative_to_current_vehicles():
    payload = _fake_sync_payload(vins=("ABC",))
    payload["diagnostics"].update({"table_row_count": 10, "empty_vin_count": 8, "unique_vin_count": 1})
    summary = survey.participation_summary(
        payload,
        [{"vin": "ABC"}, {"vin": " XYZ "}, {"vin": "abc"}, {"vin": ""}],
    )
    assert summary["table_row_count"] == 10
    assert summary["empty_vin_count"] == 8
    assert summary["unique_vin_count"] == 1
    assert summary["vehicle_count"] == 2
    assert summary["participated_count"] == 1
    assert summary["not_participated_count"] == 1
    assert summary["unsynced_vehicle_count"] == 0


def test_weekly_excel_adds_survey_column_without_changing_filled_semantics(tmp_path):
    report = weekly_model.build_weekly_report(
        "2026-10-19",
        {"items": [{"vin": "ABC", "sent_at": "2026-10-19T09:00:00+08:00", "recipients": []}]},
        [{
            "record_id": "rec-1",
            "fields": {
                "VIN": "ABC",
                "问卷类型": "NPS调研",
                "调研时间": "90天",
                "任务生成时间": "2026-10-20 10:00:00",
                "问卷提交时间": "",
            },
        }],
    )
    path = weekly_model.write_weekly_excel(
        report,
        tmp_path / "report.xlsx",
        participation=_fake_sync_payload(vins=("ABC",)),
    )
    workbook = load_workbook(path)
    try:
        detail = workbook["提醒明细"]
        assert detail["F1"].value == "是否填写"
        assert detail["F2"].value == "是"
        assert detail["J1"].value == "用户是否参与调研"
        assert detail["J2"].value == "参加"
        assert workbook["未提醒但已填写"]["H1"].value == "用户是否参与调研"
    finally:
        workbook.close()
