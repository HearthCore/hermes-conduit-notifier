"""Drive the same discovery and read requests as desktop phoneReads.ts."""

import json
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from test_voice_tools import BASE, api, client

URL = f"{BASE}/voice-tools"


@pytest.fixture
def shared(client, tmp_path, monkeypatch):
    monkeypatch.setattr(api.phone_data, "_signed_in_sources", lambda reader: {})
    monkeypatch.setitem(sys.modules, "hermes_constants", SimpleNamespace(
        get_default_hermes_root=lambda: tmp_path,
        profile_name_for_home=lambda home: "default" if home == tmp_path else None))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    path = tmp_path / "conduit"
    path.mkdir(exist_ok=True)
    (path / "voice-status.json").write_text(json.dumps({"voice_readers": ["gpt-live"], "boards": ["team"]}))
    return client


def read(client, tool, args=None, **extra):
    return client.post(URL + "/read", json={"reader": "gpt-live", "tool": "conduit_list_" + tool,
                                           "args": {} if args is None else args, **extra})


def test_discovery_and_revocation(shared, tmp_path):
    def names(reader):
        return [t["name"] for t in shared.get(URL, params={"reader": reader}).json()["tools"]]

    assert set(names("gpt-live")) == set(api.voice_status.TOOLS)
    assert names("gemini-live") == []
    assert read(shared, "sessions", reader="gemini-live").status_code == 404
    (tmp_path / "conduit/voice-status.json").unlink()
    assert names("gpt-live") == []
    assert read(shared, "sessions").status_code == 404


@pytest.mark.parametrize("principal", [{}, {"profile_id": "/unrelated"}])
def test_unbound_or_foreign_ticket(shared, principal):
    @shared.app.middleware("http")
    async def ticket(request, call_next):
        request.state.native_http_principal = principal
        return await call_next(request)

    assert shared.get(URL + "?reader=gpt-live").json()["tools"] == []
    assert read(shared, "sessions").status_code == 404
    assert shared.post(URL + "/read?profile=a&conduit_profile=b", json={}).status_code == 400


@pytest.mark.parametrize("args", [[], "x", {"limit": True}, {"limit": 0}, {"limit": 21},
                                  {"action": "stop"}, {"limit": 1.5}, {"profile": "other"}, {"board": "team"}])
def test_invalid_args(shared, args):
    assert read(shared, "sessions", args).status_code == 400


def test_unknown_missing_and_forged(shared, tmp_path):
    assert read(shared, "delete").json()["result"]["state"] == "unsupported"
    assert read(shared, "sessions").json()["result"]["state"] == "unsupported"
    assert read(shared, "workstreams").json()["result"]["state"] == "unsupported"
    assert read(shared, "sessions", profile="other").status_code == 400
    assert read(shared, "kanban").status_code == 400
    assert not api.core._plugin_package_module("work_store").path_for(tmp_path).exists()


def test_sessions_only_live_unique_and_bounded(shared, tmp_path, monkeypatch):
    def live(entries, *, strict):
        assert strict
        return [e for e in entries if e["pid"] == 10]

    monkeypatch.setitem(sys.modules, "hermes_cli", SimpleNamespace(active_sessions=SimpleNamespace(
        _prune_dead=live, _without_queued_releases=lambda path, entries: entries)))
    path = tmp_path / "runtime/active_sessions.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"entries": [
        {"session_id": key, "pid": pid, "lease_id": str(i), "process_start_time": 1.5}
        for i, (key, pid) in enumerate([("saved", 1), ("private", 10), ("private", 10), ("other", 10)])]}))
    before = path.read_bytes()
    response = read(shared, "sessions", {"limit": 1})
    assert response.headers["cache-control"] == "no-store"
    result = response.json()["result"]
    assert result["state"] == "partial"
    assert result["bounds"]["has_more"] and result["bounds"]["returned"] == 1
    assert result["items"][0]["status"] == "leased"
    assert "private" not in response.text and path.read_bytes() == before
    assert len(read(shared, "sessions").json()["result"]["items"]) == 2


def test_workstream_projection_and_stale(shared, tmp_path, monkeypatch):
    path = api.core._plugin_package_module("work_store").path_for(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE work(ref,kind,status,updated_at,closed_at,goal)")
        db.executemany("INSERT INTO work VALUES(?, 'workstream', ?, ?, ?, 'secret')",
                       [("a", "running", 5, 0), ("b", "done", 4, 0), ("c", "stopped", 3, 1)])
    before = path.read_bytes()
    clock = iter([100, 131])
    monkeypatch.setattr(api.voice_status, "time", SimpleNamespace(time=lambda: next(clock)))
    response = read(shared, "workstreams", {"action": "overview"})
    result = response.json()["result"]
    assert result["source"]["evidence"] == "persisted_status"
    assert result["source"]["host"] == "Hermes"
    assert result["state"] == "stale" and result["freshness"]["stale"]
    assert [r["status"] for r in result["items"]] == ["running", "done"]
    assert not result["bounds"]["has_more"]
    assert "secret" not in response.text and path.read_bytes() == before


def test_kanban_explicit_board_and_exact_assignee(shared, tmp_path, monkeypatch):
    path = tmp_path / "kanban/boards/team/kanban.db"
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(api.chat_tasks, "_boards", lambda: [("team", "", path), ("other", "", tmp_path / "other")])
    assert read(shared, "kanban", {"board": "team"}).json()["result"]["state"] == "unsupported"
    assert not path.exists()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE tasks(id,assignee,status,created_at,title)")
        db.executemany("INSERT INTO tasks VALUES(?,?,?,1,'secret')",
                       [("one", "default", "scheduled"), ("two", "alice", "done"), ("three", "default", "archived")])
    assert read(shared, "kanban", {"board": "other"}).json()["result"]["state"] == "unsupported"
    response = read(shared, "kanban", {"board": "team"})
    assert [r["status"] for r in response.json()["result"]["items"]] == ["scheduled"]
    assert "secret" not in response.text and "alice" not in response.text


@pytest.mark.parametrize("target", ["home", "conduit", "sharing", "hardlink"])
def test_cross_profile_consent_alias(shared, tmp_path, monkeypatch, target):
    outside = tmp_path / "profiles/other"
    outside.mkdir(parents=True)
    directory = tmp_path / "conduit"
    sharing = directory / "voice-status.json"
    if target == "home":
        alias = tmp_path / "alias"
        alias.symlink_to(tmp_path)
        monkeypatch.setattr(api.core, "_calls_home", lambda: alias)
    elif target == "conduit":
        directory.rename(outside / "conduit")
        directory.symlink_to(outside / "conduit")
    else:
        original = sharing.rename(outside / sharing.name)
        if target == "sharing":
            sharing.symlink_to(original)
        else:
            sharing.hardlink_to(original)
    assert shared.get(URL + "?reader=gpt-live").json()["tools"] == []
    assert read(shared, "sessions").status_code == 404


@pytest.mark.parametrize("target", ["runtime", "registry", "work", "sidecar"])
def test_foreign_status_files_are_never_opened(shared, tmp_path, monkeypatch, target):
    outside = tmp_path / "profiles/other"
    outside.mkdir(parents=True)
    if target in ("work", "sidecar"):
        path = api.core._plugin_package_module("work_store").path_for(tmp_path)
        if target == "sidecar":
            path.touch()
            path = path.with_name(path.name + "-wal")
        (outside / path.name).touch()
        path.symlink_to(outside / path.name)
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("opened foreign DB"))
        tool = "workstreams"
    else:
        runtime = tmp_path / "runtime"
        (outside / "active_sessions.json").write_text("[]")
        if target == "runtime":
            runtime.symlink_to(outside)
        else:
            runtime.mkdir()
            (runtime / "active_sessions.json").symlink_to(outside / "active_sessions.json")
        monkeypatch.setitem(sys.modules, "hermes_cli", SimpleNamespace(active_sessions=SimpleNamespace(
            _without_queued_releases=lambda path, entries: pytest.fail("accepted foreign registry"))))
        tool = "sessions"
    assert read(shared, tool).json()["result"]["state"] == "unsupported"


@pytest.mark.parametrize("case", ["pin", "root_override", "alias", "symlink", "hardlink", "wrong_path", "duplicate"])
def test_ambiguous_board_never_opened(shared, tmp_path, monkeypatch, case):
    path = tmp_path / "kanban/boards/team/kanban.db"
    path.parent.mkdir(parents=True)
    path.touch()
    other = tmp_path / "kanban.db"
    boards = [("team", "", path)]
    if case in ("pin", "root_override"):
        monkeypatch.setenv("HERMES_KANBAN_DB" if case == "pin" else "HERMES_KANBAN_HOME", str(path))
    elif case == "wrong_path":
        other.touch()
        boards = [("team", "", other)]
    elif case == "duplicate":
        boards *= 2
    else:
        if case == "symlink":
            other.symlink_to(path)
        elif case == "hardlink":
            other.hardlink_to(path)
        else:
            other = path
        boards.append(("default", "", other))
    monkeypatch.setattr(api.chat_tasks, "_boards", lambda: boards)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("opened ambiguous board"))
    assert read(shared, "kanban", {"board": "team"}).json()["result"]["state"] == "unsupported"


@pytest.mark.parametrize("change", [{"process_start_time": None}, {"process_start_time": 0},
                                    {"process_start_time": float("nan")}, {"pid": True}, {"lease_id": ""},
                                    {"metadata": []}, {"session_id": " "}, {"surface": 42}, {}])
def test_invalid_or_duplicate_lease_never_live(shared, tmp_path, monkeypatch, change):
    row = {"lease_id": "one", "pid": 123, "session_id": "a", "process_start_time": 1.5}
    path = tmp_path / "runtime/active_sessions.json"
    path.parent.mkdir()
    path.write_text(json.dumps([dict(row, **change)] if change else [row, row]))
    monkeypatch.setitem(sys.modules, "hermes_cli", SimpleNamespace(active_sessions=SimpleNamespace(
        _without_queued_releases=lambda path, entries: entries, _prune_dead=lambda *a, **kw: pytest.fail("bad lease"))))
    assert read(shared, "sessions").json()["result"]["state"] == "unsupported"
