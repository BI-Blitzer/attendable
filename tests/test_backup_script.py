"""scripts/backup.py --auto: the copy the Update button makes before it changes anything."""
import importlib.util
import shutil
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "backup.py"


@pytest.fixture
def app(tmp_path):
    """An app folder with settings and a database that the running app has open."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(SCRIPT, tmp_path / "scripts")
    (tmp_path / "config.json").write_text("{}")
    with closing(sqlite3.connect(tmp_path / "event_agent.db")) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE events (title)")
        con.execute("INSERT INTO events VALUES ('saved')")
        con.commit()  # still in the -wal file, where a plain copy of the .db misses it
        con.execute("INSERT INTO events VALUES ('not saved yet')")
        yield tmp_path


def _load(app):
    spec = importlib.util.spec_from_file_location("backup_script", app / "scripts" / "backup.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_backup_holds_what_the_running_app_has_saved(app, tmp_path):
    _load(app).main(auto=True)
    [archive] = (app / "backups").iterdir()
    with zipfile.ZipFile(archive) as zf:
        assert sorted(zf.namelist()) == ["config.json", "event_agent.db"]
        zf.extract("event_agent.db", tmp_path / "out")
    with closing(sqlite3.connect(tmp_path / "out" / "event_agent.db")) as con:
        assert con.execute("SELECT title FROM events").fetchall() == [("saved",)]


def test_only_the_newest_automatic_backups_are_kept(app):
    backups = app / "backups"
    backups.mkdir()
    others = {"attendable_20200101_000000.zip", "event_agent_before_restore_20200101_000000_ab.db"}
    for name in others | {"auto_update_20200101_000000.zip"}:
        (backups / name).touch()
    for _ in range(6):
        _load(app).main(auto=True)
    names = {p.name for p in backups.iterdir()}
    assert others < names
    assert len(names - others) == 5
    assert "auto_update_20200101_000000.zip" not in names


@pytest.mark.parametrize("problem", ["damaged", "locked"])
def test_a_failed_backup_is_an_error_and_removes_nothing(app, monkeypatch, problem):
    script = _load(app)
    for _ in range(5):
        script.main(auto=True)
    before = sorted((app / "backups").iterdir())
    monkeypatch.setattr(script, "LOCK_SECONDS", 0.1)
    other = app / "other.db"
    with closing(sqlite3.connect(other)) as con:
        if problem == "locked":
            con.execute("BEGIN EXCLUSIVE")
        else:
            other.write_text("this is not a database" * 100)
        monkeypatch.setattr(script, "DATABASE", other.name)
        monkeypatch.setattr(script, "FILES", [other.name])
        with pytest.raises(SystemExit, match="Backup failed"):
            script.main(auto=True)
    assert sorted((app / "backups").iterdir()) == before


def test_nothing_to_back_up_is_not_an_error(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy(SCRIPT, tmp_path / "scripts")
    _load(tmp_path).main(auto=True)
    assert not list(tmp_path.glob("backups/*"))
