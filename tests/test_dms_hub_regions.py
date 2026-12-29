"""验证 NSS 问卷提醒在未显式覆盖 NSS_DMS_REGION_DB 时优先从 DMS 数据中台读取门店区域映射。"""

from __future__ import annotations

import json
import time
from pathlib import Path

from nss import matching


def test_nss_loads_store_regions_from_dms_hub_dir(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("NSS_DMS_REGION_DB", raising=False)
    monkeypatch.delenv("MHERO_DMS_URL", raising=False)
    hub_dir = tmp_path / "dms_hub"
    hub_dir.mkdir()
    sr_file = hub_dir / "store_regions.json"
    sr_file.write_text(
        json.dumps(
            {
                "dataset": "store_regions",
                "synced_at": "2026-12-29 08:30:00",
                "regions": {"MSCHUB002": "华中1区", "MSCGDS001": "华南区"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))
    matching._HUB_REGION_CACHE.update({"sig": None, "regions": None})

    r1 = matching.load_dms_regions()
    assert r1 == {"MSCHUB002": "华中", "MSCGDS001": "华南区"}

    time.sleep(0.02)
    sr_file.write_text(
        json.dumps(
            {
                "dataset": "store_regions",
                "synced_at": "2026-12-29 08:35:00",
                "regions": {"MSCHUB002": "华中区", "MSCSCS099": "西南区"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    r2 = matching.load_dms_regions()
    assert r2 == {"MSCHUB002": "华中", "MSCSCS099": "西南区"}
