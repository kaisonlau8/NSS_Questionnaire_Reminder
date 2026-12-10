"""项目路径。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DATASETS_DIR = DATA_DIR / "datasets"
RUNTIME_DIR = ROOT / ".runtime"
UPLOAD_DIR = DATA_DIR / "uploads"
WEEKLY_REPORT_DIR = DATA_DIR / "weekly_reports"
DATASOURCE_DIR = ROOT / "dataSource"
CONFIG_DIR = ROOT / "config"
SETTINGS_PATH = CONFIG_DIR / "settings.json"
SETTINGS_EXAMPLE_PATH = CONFIG_DIR / "settings.example.json"
VEHICLES_PATH = DATA_DIR / "vehicles.json"
DATASETS_INDEX_PATH = DATA_DIR / "datasets.json"
RELATION_LATEST_PATH = DATA_DIR / "relation_latest.json"
STORES_PATH = DATA_DIR / "stores.json"
SUPERVISORS_PATH = DATA_DIR / "supervisors.json"
SENT_PATH = DATA_DIR / "sent_log.json"
SURVEY_PARTICIPATION_PATH = DATA_DIR / "survey_participation.json"
SYNC_STATE_PATH = RUNTIME_DIR / "bitable-sync-state.json"
JOB_LOG_PATH = RUNTIME_DIR / "jobs.jsonl"


def ensure_dirs() -> None:
    for path in (DATA_DIR, DATASETS_DIR, RUNTIME_DIR, UPLOAD_DIR, DATASOURCE_DIR, CONFIG_DIR):
        path.mkdir(parents=True, exist_ok=True)
