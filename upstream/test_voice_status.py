"""Exercise the private release and liveness filters with real Hermes leases."""

import os
import subprocess
import sys

from conftest import ROOT


PROBE = r"""
import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

from hermes_cli import active_sessions, kanban_db
from hermes_constants import get_hermes_home

home = Path(get_hermes_home())
assert home == Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("conduit_voice_probe", sys.argv[1])
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)
(home / "conduit").mkdir(exist_ok=True)
(home / "conduit/voice-status.json").write_text(json.dumps({"voice_readers": ["gpt-live"], "boards": ["team"]}))


def read(name, **args):
    return api.phone_data.signed_in_voice_read(
        {"reader": "gpt-live", "tool": "conduit_list_" + name, "args": args}, str(home))["result"]


lease, refusal = active_sessions.try_acquire_active_session(
    session_id="voice-probe", surface="desktop", config={}, registry_home=home, track_liveness=True)
assert lease and not refusal
path = home / "runtime/active_sessions.json"
before = path.read_bytes()
result = read("sessions")
assert result["state"] == "ok" and [r["status"] for r in result["items"]] == ["leased"], result
active_sessions.mark_release_queued(lease)
result = read("sessions")
assert result["state"] == "ok" and not result["items"], result
assert path.read_bytes() == before
lease.release()

# A recycled PID must not count even when the PID itself is ours.
data = json.loads(before)
entries = data["entries"] if isinstance(data, dict) else data
entries[0]["process_start_time"] -= 30
path.write_text(json.dumps(data))
result = read("sessions")
assert result["state"] == "ok" and not result["items"], result

board = kanban_db.kanban_db_path(board="team")
assert board == home / "kanban/boards/team/kanban.db"
board.parent.mkdir(parents=True, exist_ok=True)
with sqlite3.connect(board) as db:
    db.execute("CREATE TABLE tasks(id, assignee, status, created_at)")
    db.execute("INSERT INTO tasks VALUES('a','default','scheduled',1),('b','other','running',2)")
# A database alone is a stub (including after board removal).
assert read("kanban", board="team")["state"] == "unsupported"
kanban_db.write_board_metadata("team", name="Team")
assert any(meta["slug"] == "team" for meta in kanban_db.list_boards(include_archived=False))
result = read("kanban", board="team")
assert [r["status"] for r in result["items"]] == ["scheduled"], result
os.environ["HERMES_KANBAN_DB"] = str(home / "kanban.db")
assert read("kanban", board="team")["state"] == "unsupported"
"""


def test_voice_status_native_identity_and_board(tmp_path):
    env = dict(os.environ, HERMES_HOME=str(tmp_path))
    for key in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD"):
        env.pop(key, None)
    subprocess.run([sys.executable, "-c", PROBE, str(ROOT / "dashboard/plugin_api.py"), str(tmp_path)],
                   env=env, check=True, timeout=90)
