"""JSON 原子写入：同目录唯一临时文件、替换后清理。"""

import json
from pathlib import Path

import nss.jsonutil as jsonutil


def test_save_json_replaces_via_unique_temporary_file_in_same_directory(tmp_path, monkeypatch):
    path = tmp_path / "survey_participation.json"
    payload = {"participating_vins": ["ABC"], "participating_vin_count": 1}
    replaced = []
    original_replace = Path.replace

    def checked_replace(source, destination):
        replaced.append(Path(source))
        assert Path(source).parent == path.parent
        assert Path(source) != path
        assert Path(source) != path.with_suffix(path.suffix + ".tmp")
        assert json.loads(Path(source).read_text(encoding="utf-8")) == payload
        return original_replace(source, destination)

    monkeypatch.setattr(Path, "replace", checked_replace)
    jsonutil.save_json(path, payload)

    assert len(replaced) == 1
    assert not replaced[0].exists()
    assert jsonutil.load_json(path, None) == payload
    assert list(tmp_path.iterdir()) == [path]
