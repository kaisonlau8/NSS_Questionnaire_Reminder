"""多数据集管理、模板识别与锁定、复用客户车辆关系、同 VIN 多条及规则联动测试。"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

import app as app_mod
import nss.bitable as bitable_mod
import nss.datasets as datasets_mod
import nss.reminder as reminder_mod
import nss.settings as settings_mod
import nss.survey_participation as sp_mod
import nss.vehicles as vehicles_mod


def _make_relation_xlsx(path: Path, rows: list[list]) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "客户车辆关系20261210"
    ws.append(["VIN", "车牌号", "车系名称", "数据类型", "所属门店编码", "所属门店名称", "创建时间"])
    for r in rows:
        ws.append(r)
    wb.save(path)
    return path


def _make_custom_xlsx(
    path: Path,
    headers: list[str],
    rows: list[list],
    *,
    sheet_name: str = "Sheet1",
    preamble_rows: list[list] | None = None,
) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    for pre in (preamble_rows or []):
        ws.append(pre)
    ws.append(headers)
    for r in rows:
        ws.append(r)
    wb.save(path)
    return path


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """隔离所有数据与配置文件到 tmp_path，避免读写真实 data/ 或 config/。"""
    data_dir = tmp_path / "data"
    datasets_dir = data_dir / "datasets"
    upload_dir = data_dir / "uploads"
    cfg_dir = tmp_path / "config"
    datasets_dir.mkdir(parents=True, exist_ok=True)
    upload_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir.mkdir(parents=True, exist_ok=True)

    vehicles_path = data_dir / "vehicles.json"
    datasets_index = data_dir / "datasets.json"
    relation_latest = data_dir / "relation_latest.json"
    settings_path = cfg_dir / "settings.json"
    sent_path = data_dir / "sent_log.json"
    log_path = data_dir / "jobs.log"
    stores_path = data_dir / "stores.json"
    sup_path = data_dir / "supervisors.json"
    sp_path = data_dir / "survey_participation.json"

    monkeypatch.setattr(vehicles_mod, "VEHICLES_PATH", vehicles_path)
    monkeypatch.setattr(datasets_mod, "VEHICLES_PATH", vehicles_path)
    monkeypatch.setattr(datasets_mod, "DATASETS_DIR", datasets_dir)
    monkeypatch.setattr(datasets_mod, "DATASETS_INDEX_PATH", datasets_index)
    monkeypatch.setattr(datasets_mod, "RELATION_LATEST_PATH", relation_latest)
    monkeypatch.setattr(datasets_mod, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(app_mod, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(reminder_mod, "SENT_PATH", sent_path)
    monkeypatch.setattr(reminder_mod, "JOB_LOG_PATH", log_path)
    monkeypatch.setattr(bitable_mod, "STORES_PATH", stores_path)
    monkeypatch.setattr(bitable_mod, "SUPERVISORS_PATH", sup_path)
    monkeypatch.setattr(bitable_mod, "SYNC_STATE_PATH", data_dir / "sync_state.json")
    monkeypatch.setattr(sp_mod, "SURVEY_PARTICIPATION_PATH", sp_path)

    # 清空内存缓存
    datasets_mod._DATASET_DOC_CACHE.clear()
    datasets_mod._RELATION_CACHE.clear()
    app_mod._SCHEMA_CACHE.clear()

    # 写入测试门店与督导（供匹配与发送）
    stores_path.write_text(
        json.dumps(
            {
                "stores": [
                    {
                        "code": "S001",
                        "name": "武汉光谷体验中心",
                        "region": "华中大区",
                        "managers": [{"name": "王经理", "open_id": "ou_mgr_s001"}],
                        "supervisors": [{"name": "李督导", "open_id": "ou_sup_s001"}],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    sup_path.write_text(
        json.dumps(
            {
                "supervisors": [
                    {
                        "people": [{"name": "李督导", "open_id": "ou_sup_s001"}],
                        "stores": ["武汉光谷体验中心"],
                        "region": "华中大区",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    app_mod.app.config["TESTING"] = True
    return {
        "tmp": tmp_path,
        "client": app_mod.app.test_client(),
        "vehicles_path": vehicles_path,
        "datasets_dir": datasets_dir,
        "datasets_index": datasets_index,
        "relation_latest": relation_latest,
        "sent_path": sent_path,
    }


def test_default_dataset_auto_migrates_from_existing_vehicles(isolated_env):
    vp = isolated_env["vehicles_path"]
    vp.write_text(
        json.dumps(
            {
                "source": "legacy.xlsx",
                "imported_at": "2026-12-01 10:00:00",
                "delivery_headers": ["VIN码", "交付时间", "交付城市"],
                "skipped_pii_headers": ["购买人"],
                "vehicles": [
                    {
                        "vin": "LDP29H920SM000001",
                        "store_code": "S001",
                        "store_name": "武汉光谷体验中心",
                        "series_name": "M817",
                        "delivery_date": "2026-09-12",
                        "delivery_fields": {"交付城市": "武汉市"},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    items = datasets_mod.list_datasets()
    assert len(items) == 1
    ds = items[0]
    assert ds["id"] == datasets_mod.DEFAULT_DATASET_ID
    assert ds["is_default"] is True
    assert ds["record_count"] == 1
    assert ds["template"]["columns"] == ["VIN码", "交付时间", "交付城市"]
    assert ds["template"]["dedupe_mode"] == "vin"

    # /api/datasets 会附带绑定的规则统计（默认规则自动绑定 default-delivery）
    r_api = isolated_env["client"].get("/api/datasets")
    assert r_api.status_code == 200
    api_ds = r_api.get_json()["datasets"][0]
    assert api_ds["rule_count"] >= 1


def test_inspect_auto_detects_vin_by_regex_and_preamble_header_and_filters_pii(isolated_env):
    tmp = isolated_env["tmp"]
    rel = _make_relation_xlsx(
        tmp / "客户车辆关系.xlsx",
        [
            ["LDP29H920SM100001", "鄂A00001", "M817", "客户", "S001", "武汉光谷体验中心", "2026-09-01"],
            ["LDP29H920SM100002", "鄂A00002", "917", "客户", "S999", "未知测试店", "2026-09-02"],
        ],
    )
    # 表头在第 2 行，且 VIN 列故意用非标准列名「主体编号」测试正则自动识别
    custom = _make_custom_xlsx(
        tmp / "首保回访表.xlsx",
        ["主体编号", "工单号", "首保到期日", "结算金额", "工单类型", "车主姓名", "联系电话", "身份证号"],
        [
            ["LDP29H920SM100001", "WO-001", "2026-12-07", 1280, "首保", "张三", "13800138000", "420100199001011234"],
            ["LDP29H920SM100001", "WO-002", "2026-12-08", 2560, "常规保养", "张三", "13800138000", "420100199001011234"],
            ["LDP29H920SM100002", "WO-003", "2026-12-07", 980, "首保", "李四", "13900139000", "420100199001015678"],
        ],
        sheet_name="售后工单明细",
        preamble_rows=[["猛士售后工单导出报表（自动生成）"]],
    )

    info = datasets_mod.inspect_dataset_upload(custom_path=custom, relation_path=rel)
    assert info["selected_sheet"] == "售后工单明细"
    assert info["header_row"] == 2
    assert info["selected_vin_column"] == "主体编号"
    assert "首保到期日" in info["date_columns"]
    assert info["selected_date_column"] == "首保到期日"
    assert info["recommended_record_key_column"] == "工单号"
    assert info["column_types"]["结算金额"] == "number"
    assert info["column_types"]["首保到期日"] == "date"
    assert info["column_types"]["工单类型"] == "enum"
    assert info["skipped_pii_columns"] == []
    for col in ("车主姓名", "联系电话", "身份证号"):
        assert col in info["columns"]
    assert info["duplicate_vin_count"] == 1
    assert info["match_preview"]["matched_unique_vins"] == 2
    # 预览样本：车主姓名原样保留，手机号与 18 位身份证号全部强制脱敏
    dumped_samples = json.dumps(info["sample_rows"], ensure_ascii=False)
    assert "张三" in dumped_samples
    assert "138****8000" in dumped_samples
    assert "420100********1234" in dumped_samples
    for secret in ("13800138000", "13900139000", "420100199001011234", "420100199001015678"):
        assert secret not in dumped_samples


def test_api_create_reuse_relation_dedupe_multi_rules_and_independent_send(isolated_env, monkeypatch):
    tmp = isolated_env["tmp"]
    client = isolated_env["client"]

    rel = _make_relation_xlsx(
        tmp / "客户车辆关系.xlsx",
        [
            ["LDP29H920SM200001", "鄂A10001", "M817", "客户", "S001", "武汉光谷体验中心", "2026-09-01"],
            ["LDP29H920SM200002", "鄂A10002", "917", "客户", "S999", "未注册店", "2026-09-02"],
        ],
    )
    custom = _make_custom_xlsx(
        tmp / "售后首保工单.xlsx",
        ["VIN码", "工单号", "首保到期日", "上次进厂日期", "工单类型", "服务顾问手机"],
        [
            ["LDP29H920SM200001", "WO-101", "2026-12-07", "2026-11-20", "首保", "13811112222"],
            ["LDP29H920SM200001", "WO-102", "2026-12-07", "2026-11-21", "首保", "13811112222"],
            ["LDP29H920SM200001", "WO-103", "2026-12-07", "2026-11-22", "钣喷", "13811112222"],
            ["LDP29H920SM200002", "WO-104", "2026-12-07", "2026-11-20", "首保", "13833334444"],
        ],
        sheet_name="工单表",
    )

    # Step 1: 预检（双文件）
    with rel.open("rb") as fr, custom.open("rb") as fc:
        r_insp = client.post(
            "/api/datasets/inspect",
            data={
                "relation": (fr, rel.name),
                "custom": (fc, custom.name),
                "dedupe_mode": "multi",
            },
            content_type="multipart/form-data",
        )
    assert r_insp.status_code == 200
    insp = r_insp.get_json()
    assert insp["ok"] is True
    assert insp["selected_vin_column"] == "VIN码"
    assert insp["selected_date_column"] == "首保到期日"
    assert insp["temp_custom"] and insp["temp_relation"]

    # Step 2: 确认创建（允许同一 VIN 保留多条记录，按工单号区分）
    r_create = client.post(
        "/api/datasets",
        json={
            "name": "售后首保工单",
            "description": "同 VIN 多工单独立提醒",
            "temp_custom": insp["temp_custom"],
            "custom_name": insp["custom_name"],
            "temp_relation": insp["temp_relation"],
            "relation_name": insp["relation_name"],
            "sheet_name": insp["selected_sheet"],
            "vin_column": "VIN码",
            "default_date_column": "首保到期日",
            "dedupe_mode": "multi",
            "record_key_column": "工单号",
        },
    )
    assert r_create.status_code == 201
    created = r_create.get_json()
    ds = created["dataset"]
    ds_id = ds["id"]
    assert ds["template"]["dedupe_mode"] == "multi"
    assert ds["template"]["record_key_column"] == "工单号"
    assert created["stats"]["matched"] == 4
    assert created["relation_cache"]["available"] is True
    assert created["relation_cache"]["count"] == 2

    # 敏感列未落库
    ds_file = isolated_env["datasets_dir"] / f"{ds_id}.json"
    assert "13811112222" not in ds_file.read_text(encoding="utf-8")

    # 复用最近一次客户车辆关系创建第二个数据集（默认按 VIN 去重）
    custom2 = _make_custom_xlsx(
        tmp / "保险续保.xlsx",
        ["车架号", "续保到期日", "险企"],
        [
            ["LDP29H920SM200001", "2026-12-05", "平安"],
            ["LDP29H920SM200001", "2026-12-06", "人保"],  # 重复 VIN，应去重
        ],
    )
    with custom2.open("rb") as fc2:
        r_insp2 = client.post(
            "/api/datasets/inspect",
            data={"custom": (fc2, custom2.name), "reuse_relation": "1"},
            content_type="multipart/form-data",
        )
    assert r_insp2.status_code == 200
    insp2 = r_insp2.get_json()
    assert insp2["reuse_relation"] is True
    assert insp2["selected_vin_column"] == "车架号"

    r_create2 = client.post(
        "/api/datasets",
        json={
            "name": "保险续保",
            "temp_custom": insp2["temp_custom"],
            "custom_name": insp2["custom_name"],
            "reuse_relation": True,
            "sheet_name": insp2["selected_sheet"],
            "vin_column": "车架号",
            "default_date_column": "续保到期日",
            "dedupe_mode": "vin",
        },
    )
    assert r_create2.status_code == 201
    c2 = r_create2.get_json()
    assert c2["stats"]["matched"] == 1
    assert c2["stats"]["duplicates"] == 1

    # 获取自定义数据集的规则 Schema
    r_schema = client.get(f"/api/rules/schema?dataset_id={ds_id}")
    assert r_schema.status_code == 200
    schema = r_schema.get_json()
    assert schema["dataset"]["id"] == ds_id
    by_key = {f["key"]: f for f in schema["fields"]}
    assert "custom:工单类型" in by_key
    assert {o["value"] for o in by_key["custom:工单类型"]["options"]} == {"首保", "钣喷"}
    # 主日期列映射为 delivery_date，其余日期列以 custom:<列名> 暴露
    assert any(d["value"] == "delivery_date" and "首保到期日" in d["label"] for d in schema["date_fields"])
    assert any(d["value"] == "custom:上次进厂日期" for d in schema["date_fields"])
    assert any(t["key"] == "custom:工单号" for t in schema["template_vars"])

    # 为自定义数据集创建规则（首保到期日 +3 天 = 2026-12-10，仅工单类型=首保）
    r_rule = client.post(
        "/api/rules",
        json={
            "dataset_id": ds_id,
            "name": "首保到期+3天回访",
            "enabled": True,
            "trigger": {"date_field": "custom:首保到期日", "offset_days": 3, "time": "09:30"},
            "match_mode": "all",
            "conditions": [{"field": "custom:工单类型", "op": "in", "value": ["首保"]}],
            "recipients": {"roles": ["manager", "supervisor"], "require_matched_store": True},
            "message_template": "工单提醒 VIN:{vin} 工单:{custom:工单号} 类型:{custom:工单类型}",
        },
    )
    assert r_rule.status_code == 201
    rule = r_rule.get_json()["rule"]
    rule_id = rule["id"]
    assert rule["dataset_id"] == ds_id

    # 试算预览：同一 VIN 的 WO-101 与 WO-102 均应命中且独立可发；WO-103(钣喷)不命中；WO-104(S999)未匹配门店
    r_prev = client.post("/api/rules/preview", json={"rule": rule, "date": "2026-12-10"})
    assert r_prev.status_code == 200
    prev = r_prev.get_json()
    assert prev["eligible_count"] == 2
    assert prev["unmatched_count"] == 1
    assert prev["matched_count"] == 3
    previews_text = [x["message_preview"] for x in prev["sample_matched"]]
    assert any("WO-101" in t for t in previews_text)
    assert any("WO-102" in t for t in previews_text)

    # /api/due?dataset_id=... 与 /api/unmatched?dataset_id=...
    r_due = client.get(f"/api/due?date=2026-12-10&dataset_id={ds_id}")
    assert r_due.status_code == 200
    due_data = r_due.get_json()
    assert due_data["count"] == 3
    assert sum(1 for x in due_data["items"] if not x.get("unmatched") and not x.get("already_sent")) == 2
    assert sum(1 for x in due_data["items"] if x.get("unmatched")) == 1
    assert {x["record_key"] for x in due_data["items"]} == {
        "LDP29H920SM200001#WO-101",
        "LDP29H920SM200001#WO-102",
        "LDP29H920SM200002#WO-104",
    }

    r_unm = client.get(f"/api/unmatched?dataset_id={ds_id}")
    assert r_unm.status_code == 200
    assert r_unm.get_json()["count"] == 1

    # Mock 飞书发送，验证同 VIN 两条工单均发送成功，且第二次执行全部去重跳过
    sent_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(reminder_mod, "send_text_message", lambda open_id, text: sent_calls.append((open_id, text)))

    r_run1 = client.post("/api/run", json={"date": "2026-12-10", "dry_run": False, "dataset_id": ds_id})
    assert r_run1.status_code == 200
    run1 = r_run1.get_json()
    assert run1["sent"] == 2
    assert run1["skipped"] == 0
    assert run1["unmatched"] == 1
    # 2 条工单 × 2 收件人(manager + supervisor) = 4 条消息
    assert len(sent_calls) == 4
    assert any("WO-101" in txt for _, txt in sent_calls)
    assert any("WO-102" in txt for _, txt in sent_calls)

    # 第二次运行应全部去重跳过，不重复发任何消息
    sent_calls.clear()
    r_run2 = client.post("/api/run", json={"date": "2026-12-10", "dry_run": False, "dataset_id": ds_id})
    assert r_run2.status_code == 200
    run2 = r_run2.get_json()
    assert run2["sent"] == 0
    assert run2["skipped"] == 2
    assert len(sent_calls) == 0

    # next_due_date 应能跨自定义数据集扫描出 2026-12-10
    from datetime import date as _date

    monkeypatch.setattr(vehicles_mod, "beijing_today", lambda: _date(2026, 12, 9))
    assert vehicles_mod.next_due_date() == "2026-12-10"

    # 模板 .xlsx 下载校验
    r_tpl = client.get(f"/api/datasets/{ds_id}/template.xlsx")
    assert r_tpl.status_code == 200
    wb_tpl = load_workbook(io.BytesIO(r_tpl.data))
    ws_tpl = wb_tpl.active
    tpl_headers = [cell.value for cell in ws_tpl[1]]
    assert tpl_headers[0] == "VIN码"
    assert "工单号" in tpl_headers and "首保到期日" in tpl_headers and "工单类型" in tpl_headers

    # 删除校验：默认数据集不可删；有绑定规则的自定义数据集不可删；删掉规则后可删
    assert client.delete(f"/api/datasets/{datasets_mod.DEFAULT_DATASET_ID}").status_code == 400
    r_del_blocked = client.delete(f"/api/datasets/{ds_id}")
    assert r_del_blocked.status_code == 400
    assert "规则" in r_del_blocked.get_json()["error"]

    assert client.delete(f"/api/rules/{rule_id}").status_code == 200
    r_del_ok = client.delete(f"/api/datasets/{ds_id}")
    assert r_del_ok.status_code == 200
    assert not ds_file.exists()


def test_template_validation_missing_cols_swapped_files_and_one_click_expand(isolated_env):
    tmp = isolated_env["tmp"]
    client = isolated_env["client"]

    rel = _make_relation_xlsx(
        tmp / "客户车辆关系.xlsx",
        [["LDP29H920SM300001", "鄂A30001", "M817", "客户", "S001", "武汉光谷体验中心", "2026-09-01"]],
    )
    custom_v1 = _make_custom_xlsx(
        tmp / "回访表v1.xlsx",
        ["VIN码", "回访日期", "渠道"],
        [["LDP29H920SM300001", "2026-12-01", "直营"]],
    )
    # 先创建数据集锁定模板（含 回访日期、渠道）
    with rel.open("rb") as fr, custom_v1.open("rb") as fc:
        insp = client.post(
            "/api/datasets/inspect",
            data={"relation": (fr, rel.name), "custom": (fc, custom_v1.name)},
            content_type="multipart/form-data",
        ).get_json()
    ds_id = client.post(
        "/api/datasets",
        json={
            "name": "回访数据集",
            "temp_custom": insp["temp_custom"],
            "custom_name": insp["custom_name"],
            "temp_relation": insp["temp_relation"],
            "relation_name": insp["relation_name"],
            "sheet_name": insp["selected_sheet"],
            "vin_column": "VIN码",
            "default_date_column": "回访日期",
            "dedupe_mode": "vin",
        },
    ).get_json()["dataset"]["id"]

    # 绑定一条引用 custom:渠道 的规则
    assert client.post(
        "/api/rules",
        json={
            "dataset_id": ds_id,
            "name": "直营回访规则",
            "trigger": {"date_field": "custom:回访日期", "offset_days": 5, "time": "09:00"},
            "conditions": [{"field": "custom:渠道", "op": "eq", "value": "直营"}],
        },
    ).status_code == 201

    # 1) 上传缺失 VIN 列的表 -> 400
    bad_no_vin = _make_custom_xlsx(tmp / "缺VIN.xlsx", ["回访日期", "渠道"], [["2026-12-01", "直营"]])
    with bad_no_vin.open("rb") as fb:
        r1 = client.post(
            f"/api/datasets/{ds_id}/import",
            data={"custom": (fb, bad_no_vin.name), "reuse_relation": "1"},
            content_type="multipart/form-data",
        )
    assert r1.status_code == 400
    assert "VIN" in r1.get_json()["error"]

    # 2) 上传缺失规则引用列（渠道）的表 -> 400 并点名规则与列名
    bad_no_channel = _make_custom_xlsx(tmp / "缺渠道.xlsx", ["VIN码", "回访日期"], [["LDP29H920SM300001", "2026-12-01"]])
    with bad_no_channel.open("rb") as fb:
        r2 = client.post(
            f"/api/datasets/{ds_id}/import",
            data={"custom": (fb, bad_no_channel.name), "reuse_relation": "1"},
            content_type="multipart/form-data",
        )
    assert r2.status_code == 400
    err2 = r2.get_json()["error"]
    assert "渠道" in err2 and "直营回访规则" in err2

    # 3) 两份文件放反 -> 400
    with custom_v1.open("rb") as fr_wrong, rel.open("rb") as fc_wrong:
        r3 = client.post(
            f"/api/datasets/{ds_id}/import",
            data={"relation": (fr_wrong, custom_v1.name), "custom": (fc_wrong, rel.name)},
            content_type="multipart/form-data",
        )
    assert r3.status_code == 400

    # 4) 上传含新增业务列「回访评分」「大区标签」「客户手机号」及高危口令列「登录口令」的表
    custom_v2 = _make_custom_xlsx(
        tmp / "回访表v2.xlsx",
        ["VIN码", "回访日期", "渠道", "回访评分", "大区标签", "客户手机号", "登录口令"],
        [["LDP29H920SM300001", "2026-12-02", "直营", 98, "华中重点", "13800009999", "top_secret_pw"]],
    )
    with custom_v2.open("rb") as fc2:
        r4 = client.post(
            f"/api/datasets/{ds_id}/import",
            data={"custom": (fc2, custom_v2.name), "reuse_relation": "1"},
            content_type="multipart/form-data",
        )
    assert r4.status_code == 200
    st4 = r4.get_json()["stats"]
    assert set(st4["new_columns"]) == {"回访评分", "大区标签", "客户手机号"}
    assert "登录口令" not in st4["new_columns"]
    assert "登录口令" in st4["skipped_pii_headers"]
    # 尚未扩展模板，custom_fields 中暂不含新增列
    recs_before = datasets_mod.load_dataset_vehicles(ds_id)
    assert "回访评分" not in recs_before[0]["custom_fields"]

    # 一键追加进模板并重新导入（手机号列保留且自动脱敏为 138****9999，绝不存明文）
    r5 = client.post(f"/api/datasets/{ds_id}/expand-template")
    assert r5.status_code == 200
    res5 = r5.get_json()
    assert set(res5["stats"]["expanded_columns"]) == {"回访评分", "大区标签", "客户手机号"}
    assert res5["stats"]["new_columns"] == []
    assert "回访评分" in res5["dataset"]["template"]["columns"]
    recs_after = datasets_mod.load_dataset_vehicles(ds_id)
    assert recs_after[0]["custom_fields"]["回访评分"] == "98"
    assert recs_after[0]["custom_fields"]["大区标签"] == "华中重点"
    assert recs_after[0]["custom_fields"]["客户手机号"] == "138****9999"
    assert "13800009999" not in json.dumps(recs_after, ensure_ascii=False)


def test_status_exposes_datasets_and_relation_cache(isolated_env):
    client = isolated_env["client"]
    r = client.get("/api/status")
    assert r.status_code == 200
    data = r.get_json()
    assert isinstance(data["datasets"], list)
    assert any(d["id"] == datasets_mod.DEFAULT_DATASET_ID for d in data["datasets"])
    assert "relation_cache" in data


def test_update_dataset_meta_auto_expand_and_secondary_custom_date_rule(isolated_env):
    tmp = isolated_env["tmp"]
    client = isolated_env["client"]

    rel = _make_relation_xlsx(
        tmp / "客户车辆关系.xlsx",
        [["LDP29H920SM400001", "鄂A40001", "M817", "客户", "S001", "武汉光谷体验中心", "2026-09-01"]],
    )
    c1 = _make_custom_xlsx(
        tmp / "延保清单.xlsx",
        ["VIN码", "开票日期", "延保到期日", "延保套餐"],
        [["LDP29H920SM400001", "2026-01-10", "2026-12-05", "三年无忧"]],
    )
    with rel.open("rb") as fr, c1.open("rb") as fc:
        insp = client.post(
            "/api/datasets/inspect",
            data={"relation": (fr, rel.name), "custom": (fc, c1.name)},
            content_type="multipart/form-data",
        ).get_json()
    ds_id = client.post(
        "/api/datasets",
        json={
            "name": "延保清单",
            "temp_custom": insp["temp_custom"],
            "custom_name": insp["custom_name"],
            "temp_relation": insp["temp_relation"],
            "relation_name": insp["relation_name"],
            "sheet_name": insp["selected_sheet"],
            "vin_column": "VIN码",
            "default_date_column": "开票日期",
            "dedupe_mode": "vin",
        },
    ).get_json()["dataset"]["id"]

    # 更新名称和说明
    r_upd = client.put(f"/api/datasets/{ds_id}", json={"name": "延保续期清单", "description": "次级日期触发测试"})
    assert r_upd.status_code == 200
    assert r_upd.get_json()["dataset"]["name"] == "延保续期清单"

    # 带新列且勾选 expand_template=1，一次导入即自动追加进模板
    c2 = _make_custom_xlsx(
        tmp / "延保清单v2.xlsx",
        ["VIN码", "开票日期", "延保到期日", "延保套餐", "销售大区"],
        [["LDP29H920SM400001", "2026-01-10", "2026-12-05", "三年无忧", "华中"]],
    )
    with c2.open("rb") as fc2:
        r_imp = client.post(
            f"/api/datasets/{ds_id}/import",
            data={"custom": (fc2, c2.name), "reuse_relation": "1", "expand_template": "1"},
            content_type="multipart/form-data",
        )
    assert r_imp.status_code == 200
    st = r_imp.get_json()["stats"]
    assert st["expanded_columns"] == ["销售大区"]
    assert st["new_columns"] == []

    # 用第二日期列「custom:延保到期日」+ 5 天 = 2026-12-10 建规则并预览
    r_rule = client.post(
        "/api/rules",
        json={
            "dataset_id": ds_id,
            "name": "延保到期+5天提醒",
            "trigger": {"date_field": "custom:延保到期日", "offset_days": 5, "time": "09:00"},
            "conditions": [{"field": "custom:销售大区", "op": "eq", "value": "华中"}],
            "message_template": "VIN:{vin} 套餐:{custom:延保套餐} 大区:{custom:销售大区}",
        },
    )
    assert r_rule.status_code == 201
    prev = client.post("/api/rules/preview", json={"rule": r_rule.get_json()["rule"], "date": "2026-12-10"}).get_json()
    assert prev["eligible_count"] == 1
    assert "套餐:三年无忧 大区:华中" in prev["sample_matched"][0]["message_preview"]
