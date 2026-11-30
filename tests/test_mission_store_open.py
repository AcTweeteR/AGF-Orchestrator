import sqlite3

import pytest

from agf_orchestrator.mission_store import MissionStore


def test_existing_store_retries_transient_cantopen(tmp_path, monkeypatch):
    store = MissionStore(tmp_path)
    mission = store.create_mission(objective="Preserve state", repository=str(tmp_path))
    connect = sqlite3.connect
    attempts = []

    def flaky_connect(*args, **kwargs):
        attempts.append(args[0])
        if len(attempts) == 1:
            error = sqlite3.OperationalError("unable to open database file")
            error.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
            raise error
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", flaky_connect)
    assert store.get_mission(mission.mission_id) == mission
    assert len(attempts) == 2


def test_live_store_does_not_replace_missing_database(tmp_path):
    store = MissionStore(tmp_path)
    saved = tmp_path / "preserved.sqlite3"
    store.db_path.rename(saved)
    with pytest.raises(sqlite3.OperationalError, match="unable to open database file"):
        store.list_missions()
    assert saved.is_file() and not store.db_path.exists()
