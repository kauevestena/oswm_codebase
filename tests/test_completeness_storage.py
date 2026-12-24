import json

import pytest

import completeness_storage as storage
from node_outputs import reset_derived


def test_completeness_history_adapts_to_size_and_survives_reset(tmp_path, monkeypatch):
    (tmp_path / "config.py").touch()
    (tmp_path / "oswm_codebase").mkdir()
    path = tmp_path / "quality_check/completeness/data.json"
    path.parent.mkdir(parents=True)
    legacy = {"timestamps": ["2026-12-23"], "metadata": {"city": "広島"}}
    path.write_text(json.dumps(legacy), encoding="utf-8")
    assert storage.load_completeness(path) == legacy

    monkeypatch.setattr(storage, "DATA_BUDGET_BYTES", 256)
    monkeypatch.setattr(storage, "PART_BYTES", 64)
    large = {**legacy, "zoom_levels": {"17": list(range(256))}}
    storage.save_completeness(path, large)
    index = json.loads(path.read_text(encoding="utf-8"))
    assert index["format"] == storage.ARCHIVE_FORMAT
    assert index["parts"] > 1
    history = path.parent / storage.HISTORY_DIR
    parts = sorted((history / index["archive"]).iterdir())
    assert len(parts) == index["parts"]
    assert all(part.stat().st_size <= 64 for part in parts)
    assert storage.load_completeness(path) == large

    monkeypatch.setenv("OSWM_REPLICATION_CHECKPOINT", "data/replication/city.osm.pbf")
    reset_derived(tmp_path)
    assert storage.load_completeness(path) == large
    storage.save_completeness(path, large)
    assert json.loads(path.read_text(encoding="utf-8")) == index

    parts[-1].unlink()
    with pytest.raises(FileNotFoundError):
        storage.load_completeness(path)

    storage.save_completeness(path, legacy)
    assert json.loads(path.read_text(encoding="utf-8")) == legacy
    assert not history.exists()
