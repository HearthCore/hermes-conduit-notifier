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

    monkeypatch.setitem(sys.modules, "hermes_cli", SimpleNamespace(active_sessions=SimpleNamespace(_prune_dead=live)))
    path = tmp_path / "runtime/active_sessions.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"entries": [{"session_id": key, "pid": pid} for key, pid in
                                            [("saved", 0), ("private", 10), ("private", 10), ("other", 10)]]}))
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
    assert result["source"]["host"] == "Hermes"
    assert result["state"] == "stale" and result["freshness"]["stale"]
    assert [r["status"] for r in result["items"]] == ["running", "done"]
    assert not result["bounds"]["has_more"]
    assert "secret" not in response.text and path.read_bytes() == before


def test_kanban_explicit_board_and_exact_assignee(shared, tmp_path, monkeypatch):
    path = tmp_path / "board.db"
    monkeypatch.setitem(sys.modules, "hermes_constants", SimpleNamespace(profile_name_for_home=lambda home: "alice"
                                                                       if home == tmp_path else None))
    monkeypatch.setattr(api.chat_tasks, "_boards", lambda: [("team", "", path), ("other", "", path)])
    assert read(shared, "kanban", {"board": "team"}).json()["result"]["state"] == "unsupported"
    assert not path.exists()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE tasks(id,assignee,status,created_at,title)")
        db.executemany("INSERT INTO tasks VALUES(?,?,?,1,'secret')",
                       [("one", "alice", "running"), ("two", "default", "done"), ("three", "alice", "archived")])
    assert read(shared, "kanban", {"board": "other"}).json()["result"]["state"] == "unsupported"
    response = read(shared, "kanban", {"board": "team"})
    assert [r["status"] for r in response.json()["result"]["items"]] == ["running"]
    assert "secret" not in response.text and "alice" not in response.text
