"""验证 NSS 在配置 MHERO_CONTACTS_EXPORT_PATH 时按文件 mtime 实时热读最新门店与督导。"""

from __future__ import annotations

import json
import time
from pathlib import Path

from nss import bitable


def test_load_stores_hot_reads_shared_contacts_export(tmp_path: Path, monkeypatch):
    c_file = tmp_path / "store_directory.json"
    c_file.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-29 09:00:00",
                "stores": [
                    {
                        "code": "MSCHUB002",
                        "name": "猛士汽车武汉光谷服务中心",
                        "region": "华中区",
                        "status": "active",
                        "supervisor": {"name": "张督导", "phone": "13800000001", "open_id": "ou_sup1"},
                        "service_managers": [{"name": "李经理", "phone": "13800000002", "open_id": "ou_mgr1"}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(c_file))
    monkeypatch.delenv("MHERO_GROUPS_EXPORT_PATH", raising=False)
    bitable._LIVE_CONTACTS_CACHE.update({"sig": None, "stores": [], "supervisors": [], "meta": {}})

    stores_1 = bitable.load_stores()
    assert len(stores_1) == 1
    assert stores_1[0]["code"] == "MSCHUB002"
    assert len(bitable.load_supervisors()) == 1

    time.sleep(0.02)
    c_file.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-29 09:01:00",
                "stores": [
                    {
                        "code": "MSCHUB002",
                        "name": "猛士汽车武汉光谷服务中心",
                        "region": "华中区",
                        "status": "active",
                        "supervisor": {"name": "张督导", "phone": "13800000001", "open_id": "ou_sup1"},
                        "service_managers": [{"name": "李经理", "phone": "13800000002", "open_id": "ou_mgr1"}],
                    },
                    {
                        "code": "MSCSCS099",
                        "name": "猛士汽车成都新开用户中心",
                        "region": "西南区",
                        "status": "active",
                        "supervisor": {"name": "王督导", "phone": "13800000003", "open_id": "ou_sup2"},
                        "service_managers": [{"name": "赵经理", "phone": "13800000004", "open_id": "ou_mgr2"}],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    stores_2 = bitable.load_stores()
    assert {s["code"] for s in stores_2} == {"MSCHUB002", "MSCSCS099"}
    st = bitable.load_sync_state()
    assert st["store_count"] == 2
    assert st["synced_at"] == "2026-12-29 09:01:00"
