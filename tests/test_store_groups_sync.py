"""验证 NSS 门店匹配链路与「门店与用户分群 -> 门店关联」（mhero_auth.store_groups）实时热同步。"""

from __future__ import annotations

import json
import os
from pathlib import Path

from mhero_auth import store_groups
import app as app_module
import nss.matching as matching_mod
import nss.reminder as reminder_mod
import nss.settings as settings_mod


def _write_store_groups_snapshot(path: Path, payload: dict, *, bump_ns: int = 0) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if bump_ns:
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + bump_ns))


def test_realtime_store_groups_mapping_add_update_and_non_store(tmp_path: Path, monkeypatch):
    """覆盖完整实时闭环：
    1) 旧店名/销售店名/无店代码车辆初始未匹配 -> /api/unmatched 列出、到期提醒不误发；
    2) 更新 store_groups.json 新增「门店关联」映射（无重启、无重传车辆表）-> 立即归属目标标准门店、售后区域、服务经理与督导；
    3) 修改映射目标门店后 -> 立即切换至新门店、新区域与新负责人，规则构建器 Schema 同步刷新；
    4) 标记为 non_store（非门店）后 -> 即使携带旧店编码也绝不误匹配到错误门店。
    """
    sg_path = tmp_path / "store_groups.json"
    settings_path = tmp_path / "settings.json"
    sent_path = tmp_path / "sent_log.json"
    job_log_path = tmp_path / "jobs.jsonl"
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")
    monkeypatch.setattr(reminder_mod, "SENT_PATH", sent_path)
    monkeypatch.setattr(reminder_mod, "JOB_LOG_PATH", job_log_path)
    monkeypatch.setenv("NSS_DMS_REGION_DB", str(tmp_path / "no_reportdb.sqlite3"))
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(sg_path))
    store_groups.reset_cache()

    standard_stores = [
        {
            "code": "MSCHUB002",
            "name": "猛士汽车武汉光谷服务中心",
            "region": "华中区",
            "managers": [{"name": "李光谷", "open_id": "ou_mgr_wh"}],
            "supervisors": [{"name": "许督导", "open_id": "ou_sup_hz"}],
        },
        {
            "code": "MSCEAS008",
            "name": "猛士汽车上海虹桥用户中心",
            "region": "华东区",
            "managers": [{"name": "王虹桥", "open_id": "ou_mgr_sh"}],
            "supervisors": [{"name": "庄督导", "open_id": "ou_sup_hd"}],
        },
        {
            "code": "MSCSCS001",
            "name": "猛士汽车成都高新用户中心",
            "region": "西南区",
            "managers": [{"name": "赵成都", "open_id": "ou_mgr_cd"}],
            "supervisors": [{"name": "艾督导", "open_id": "ou_sup_xn"}],
        },
    ]
    monkeypatch.setattr(app_module, "load_stores", lambda: standard_stores)
    monkeypatch.setattr(matching_mod, "load_stores", lambda: standard_stores)

    # 3 台测试车辆：
    # - V1: 旧销售店编码 OLD_WH01 + 旧店名「武汉汉口商超体验店」
    # - V2: 无店代码 + 带尾缀别名「猛士成都高新体验店（T）」
    # - V3: 内部车队「猛士总部试制车队」（原误带 MSCHUB002 编码，后续在门店关联中标为 non_store）
    vehicles = [
        {
            "vin": "LSVGROUPS00000001",
            "delivery_date": "2026-10-01",
            "due_date": "2026-12-29",
            "store": "武汉汉口商超体验店",
            "store_code": "OLD_WH01",
            "plate": "鄂A12345",
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
        },
        {
            "vin": "LSVGROUPS00000002",
            "delivery_date": "2026-10-01",
            "due_date": "2026-12-29",
            "store": "猛士成都高新体验店（T）",
            "store_code": "",
            "plate": "川A67890",
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
        },
        {
            "vin": "LSVGROUPS00000003",
            "delivery_date": "2026-10-01",
            "due_date": "2026-12-29",
            "store": "猛士总部试制车队",
            "store_code": "HQ_FLEET",
            "plate": "鄂A99999",
            "series_name": "全新M817",
            "model": "全新M817 增程版",
            "data_type": "客户",
        },
    ]
    monkeypatch.setattr(app_module, "_vehicles_for_app", lambda cohort_id=None: [dict(v) for v in vehicles])
    monkeypatch.setattr(reminder_mod, "_vehicles_for_dataset", lambda ds_id: [dict(v) for v in vehicles])
    monkeypatch.setattr(
        app_module,
        "get_user_cohort",
        lambda cid, prefer_remote=True: {"id": "default-delivery", "name": "车辆交付明细（默认）", "is_default": True},
    )

    # 阶段 1：初始快照中尚未为旧店配置关联映射 -> V1、V2、V3 全部表现为未匹配
    base_stores_export = [
        {"code": "MSCHUB002", "name": "猛士汽车武汉光谷服务中心", "region": "华中区", "status": "active", "aliases": []},
        {"code": "MSCEAS008", "name": "猛士汽车上海虹桥用户中心", "region": "华东区", "status": "active", "aliases": []},
        {"code": "MSCSCS001", "name": "猛士汽车成都高新用户中心", "region": "西南区", "status": "active", "aliases": []},
    ]
    _write_store_groups_snapshot(
        sg_path,
        {
            "version": 1,
            "stores": base_stores_export,
            "store_mappings": {
                "武汉汉口商超体验店": {"raw_code": "OLD_WH01", "target_code": "", "status": "pending"},
            },
        },
    )

    client = app_module.app.test_client()
    r_unm_1 = client.get("/api/unmatched").get_json()
    assert r_unm_1["count"] == 3

    r_due_1 = client.get("/api/due?date=2026-12-29").get_json()
    assert r_due_1["count"] == 3
    assert all(item["unmatched"] is True and item["recipients"] == [] for item in r_due_1["items"])

    # 阶段 2：在「门店关联」中新增映射 + 标准店别名 + non_store（无重启、无重新导入车辆）
    _write_store_groups_snapshot(
        sg_path,
        {
            "version": 2,
            "stores": [
                base_stores_export[0],
                base_stores_export[1],
                {**base_stores_export[2], "aliases": ["猛士成都高新体验店"]},
            ],
            "store_mappings": {
                "武汉汉口商超体验店": {
                    "raw_code": "OLD_WH01",
                    "target_code": "MSCHUB002",
                    "target_name": "猛士汽车武汉光谷服务中心",
                    "region": "华中区",
                    "status": "mapped",
                },
                "猛士总部试制车队": {
                    "raw_code": "HQ_FLEET",
                    "target_code": "",
                    "target_name": "",
                    "region": "",
                    "status": "non_store",
                },
            },
        },
        bump_ns=1_000_000_000,
    )

    # 立即查询 /api/unmatched：仅剩 non_store 车队未归属门店，V1 与 V2 已自动归属
    r_unm_2 = client.get("/api/unmatched").get_json()
    assert r_unm_2["count"] == 1
    assert r_unm_2["items"][0]["store"] == "猛士总部试制车队"

    r_veh_2 = client.get("/api/cohorts/default-delivery/vehicles").get_json()
    assert r_veh_2["summary"]["matched_store_count"] == 2
    assert r_veh_2["summary"]["unmatched_store_count"] == 1

    r_due_2 = client.get("/api/due?date=2026-12-29").get_json()
    by_vin_2 = {it["vin"]: it for it in r_due_2["items"]}

    v1_item = by_vin_2["LSVGROUPS00000001"]
    assert v1_item["unmatched"] is False
    assert v1_item["store_code"] == "MSCHUB002"
    assert v1_item["matched_store"] == "猛士汽车武汉光谷服务中心"
    assert v1_item["store"] == "猛士汽车武汉光谷服务中心"
    assert v1_item["region"] == "华中区"
    assert [p["name"] for p in v1_item["recipients"]] == ["李光谷", "许督导"]
    assert "交付门店：猛士汽车武汉光谷服务中心" in v1_item["message_preview"]
    assert "门店服务经理：李光谷" in v1_item["message_preview"]

    v2_item = by_vin_2["LSVGROUPS00000002"]
    assert v2_item["unmatched"] is False
    assert v2_item["store_code"] == "MSCSCS001"
    assert v2_item["matched_store"] == "猛士汽车成都高新用户中心"
    assert v2_item["region"] == "西南区"
    assert [p["name"] for p in v2_item["recipients"]] == ["赵成都", "艾督导"]

    v3_item = by_vin_2["LSVGROUPS00000003"]
    assert v3_item["unmatched"] is True
    assert v3_item["matched_store"] == ""
    assert v3_item["recipients"] == []

    # 阶段 3：修改「武汉汉口商超体验店」的关联目标门店为上海虹桥（且即使 V3 原表误带标准店编码，non_store 仍可靠拦截）
    vehicles[2]["store_code"] = "MSCHUB002"
    _write_store_groups_snapshot(
        sg_path,
        {
            "version": 3,
            "stores": [
                base_stores_export[0],
                base_stores_export[1],
                {**base_stores_export[2], "aliases": ["猛士成都高新体验店"]},
            ],
            "store_mappings": {
                "武汉汉口商超体验店": {
                    "raw_code": "OLD_WH01",
                    "target_code": "MSCEAS008",
                    "target_name": "猛士汽车上海虹桥用户中心",
                    "region": "华东区",
                    "status": "mapped",
                },
                "猛士总部试制车队": {
                    "raw_code": "",
                    "target_code": "",
                    "target_name": "",
                    "region": "",
                    "status": "non_store",
                },
            },
        },
        bump_ns=2_000_000_000,
    )

    r_due_3 = client.get("/api/due?date=2026-12-29").get_json()
    by_vin_3 = {it["vin"]: it for it in r_due_3["items"]}
    v1_switched = by_vin_3["LSVGROUPS00000001"]
    assert v1_switched["unmatched"] is False
    assert v1_switched["store_code"] == "MSCEAS008"
    assert v1_switched["matched_store"] == "猛士汽车上海虹桥用户中心"
    assert v1_switched["store"] == "猛士汽车上海虹桥用户中心"
    assert v1_switched["region"] == "华东区"
    assert [p["name"] for p in v1_switched["recipients"]] == ["王虹桥", "庄督导"]

    # V3 即使车辆行带有 MSCHUB002，因门店名称在门店关联中标为 non_store，仍绝不误发到光谷店
    v3_blocked = by_vin_3["LSVGROUPS00000003"]
    assert v3_blocked["unmatched"] is True
    assert v3_blocked["recipients"] == []

    # 规则构建器 Schema 缓存亦随 store_groups 签名实时刷新，暴露最新映射后的华东区与 MSCEAS008
    r_schema = client.get("/api/rules/schema").get_json()
    fields_by_key = {f["key"]: f for f in r_schema["fields"]}
    region_opts = {o["value"] for o in fields_by_key["region"]["options"]}
    code_opts = {o["value"] for o in fields_by_key["store_code"]["options"]}
    assert "华东区" in region_opts and "西南区" in region_opts
    assert "MSCEAS008" in code_opts and "MSCSCS001" in code_opts

    # 实际执行提醒发送：仅向已关联的上海店与成都店负责人/督导投递，non_store 0 误发
    sent_messages: list[tuple[str, str]] = []
    monkeypatch.setattr(reminder_mod, "send_text_message", lambda oid, txt: sent_messages.append((oid, txt)))
    run_res = reminder_mod.run_reminders(day="2026-12-29", dry_run=False)
    assert run_res["sent"] == 2
    assert run_res["unmatched"] == 1
    sent_oids = [oid for oid, _ in sent_messages]
    assert sent_oids == ["ou_mgr_sh", "ou_sup_hd", "ou_mgr_cd", "ou_sup_xn"]
    assert any("猛士汽车上海虹桥用户中心" in txt for _, txt in sent_messages)
    assert any("猛士汽车成都高新用户中心" in txt for _, txt in sent_messages)

    store_groups.reset_cache()


def test_live_contacts_and_unknown_store_codes_respect_store_groups_hot_reload(tmp_path: Path, monkeypatch):
    """验证 bitable.load_stores 与 vehicles._unknown_store_codes 同样随 store_groups.json 实时同步。"""
    import nss.bitable as bitable_mod
    import nss.vehicles as vehicles_mod

    contacts_path = tmp_path / "store_directory.json"
    sg_path = tmp_path / "store_groups.json"
    contacts_path.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-30 09:00:00",
                "stores": [
                    {
                        "code": "MSCHUB002",
                        "name": "武汉光谷旧简称",
                        "region": "华中1区",
                        "status": "active",
                        "supervisor": {"name": "许督导", "open_id": "ou_sup_hz"},
                        "service_managers": [{"name": "李光谷", "open_id": "ou_mgr_wh"}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _write_store_groups_snapshot(
        sg_path,
        {
            "version": 1,
            "stores": [
                {
                    "code": "MSCHUB002",
                    "name": "猛士汽车武汉光谷服务中心",
                    "region": "华中区",
                    "status": "active",
                    "aliases": ["武汉光谷旧简称"],
                }
            ],
            "store_mappings": {
                "武汉汉口体验店": {
                    "raw_code": "OLD_WH01",
                    "target_code": "MSCHUB002",
                    "target_name": "猛士汽车武汉光谷服务中心",
                    "region": "华中区",
                    "status": "mapped",
                }
            },
        },
    )
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(contacts_path))
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(sg_path))
    store_groups.reset_cache()
    bitable_mod._LIVE_CONTACTS_CACHE.update({"sig": None, "stores": [], "supervisors": [], "meta": {}})

    stores = bitable_mod.load_stores()
    assert len(stores) == 1
    assert stores[0]["name"] == "猛士汽车武汉光谷服务中心"
    assert stores[0]["region"] == "华中区"
    assert stores[0]["aliases"] == ["武汉光谷旧简称"]

    unknown = vehicles_mod._unknown_store_codes(
        [
            {"vin": "V1", "store": "武汉汉口体验店", "store_code": "OLD_WH01"},
            {"vin": "V2", "store": "完全未知外星店", "store_code": "UNMAPPED_99"},
        ]
    )
    assert unknown == {"count": 1, "examples": ["UNMAPPED_99"]}
    store_groups.reset_cache()

