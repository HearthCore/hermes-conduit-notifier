"""Small signed-in GPT-Live projections. Never run a tool or recover a job."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from . import chat_tasks, core

TOOLS = {
    "conduit_list_sessions": ("session", 20, "Live session leases on this profile, not saved chats or proof of a running turn."),
    "conduit_list_workstreams": ("workstream", 50, "Stored open workstream statuses. Running is not proof of a live worker."),
    "conduit_list_kanban": ("kanban", 50, "Non-archived tasks assigned to this profile on one allowed board."),
}
TTL = 5
DENIED = "The user doesn't let this voice mode read that here"


def _file(root, path):
    """Require one ordinary file at the exact requested data path."""
    if not path.is_relative_to(root) or path.resolve(strict=True) != path:
        raise ValueError
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError
    return info


def _json_file(home, path):
    info = _file(home, path)
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError
    return json.loads(raw)


def _identity(home):
    try:
        from hermes_constants import get_default_hermes_root, profile_name_for_home
    except ImportError as exc:
        raise ValueError from exc
    root = Path(get_default_hermes_root())
    profile = profile_name_for_home(home)
    if not isinstance(profile, str) or not profile.strip() or Path(profile).name != profile:
        raise ValueError
    expected = root if profile == "default" else root / "profiles" / profile
    if home != expected or home.resolve(strict=True) != home:
        raise ValueError
    return root, profile


def _sharing(reader, ticket):
    if reader != "gpt-live":
        return None
    home = Path(core._calls_home())
    if ticket is not None and (not ticket or Path(ticket) != home):
        return None
    # Phone/health sharing never grants access to Hermes data.
    try:
        _identity(home)
        sharing = _json_file(home, home / "conduit" / "voice-status.json")
    except (OSError, ValueError, RuntimeError, TypeError):
        return None
    if not core._plugin_package_module("voice_readers").lets(sharing, reader):
        return None
    boards = sharing.get("boards")
    return home, boards if isinstance(boards, list) and all(_slug(b) for b in boards) else []


def discover(reader, ticket):
    scope = _sharing(reader, ticket)
    if scope is None:
        return []
    tools = []
    for name, (kind, maximum, description) in TOOLS.items():
        # Desktop gptLiveRule always illustrates the marker with an action.
        props = {"action": {"type": "string", "enum": ["overview"]},
                 "limit": {"type": "integer", "minimum": 1, "maximum": maximum}}
        required = []
        if kind == "kanban":
            if not scope[1]:
                continue
            description += " Always include board in the JSON object."
            props["board"] = {"type": "string", "enum": scope[1]}
            required.append("board")
        tools.append({"name": name, "key": "hermes", "description": description,
                      "parameters": {"type": "object", "properties": props, "required": required,
                                     "additionalProperties": False}})
    return tools


def _slug(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value)


def _board_path(root, board):
    # Worker pins can make a list of distinct slugs all point at one DB.
    if not _slug(board) or any(os.environ.get(k) for k in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME")):
        raise ValueError
    expected = (root if board == "default" else root / "kanban" / "boards" / board) / "kanban.db"
    boards = chat_tasks._boards()
    path, = [path for slug, _, path in boards if slug == board]
    if path != expected:
        raise ValueError
    info = _file(root, path)
    for slug, _, other in boards:
        if slug != board:
            try:
                if os.path.samestat(info, other.stat()):
                    raise ValueError
            except FileNotFoundError:
                continue  # Hermes lists default even before its DB exists.
    return path


def _query(root, path, sql, params):
    info = _file(root, path)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.is_symlink() or sidecar.exists():
            _file(root, sidecar)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        rows = db.execute(sql, params).fetchall()
        if not os.path.samestat(info, _file(root, path)):
            raise ValueError
        return rows


def _leases(home):
    try:
        from hermes_cli import active_sessions
    except ImportError as exc:
        raise ValueError from exc

    # _read_entries chmods files and snapshot can rewrite the registry.
    # Validate a private copy, then use the host's release and identity filters.
    path = home / "runtime" / "active_sessions.json"
    data = _json_file(home, path)
    entries = data["entries"] if isinstance(data, dict) else data
    if not isinstance(entries, list) or len(entries) > 1024:
        raise ValueError
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError
        for field in ("lease_id", "session_id"):
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                raise ValueError
        if entry["lease_id"] in seen:
            raise ValueError
        seen.add(entry["lease_id"])
        for field, cls in (("surface", str), ("track_liveness", bool), ("metadata", dict)):
            if field in entry and not isinstance(entry[field], cls):
                raise ValueError
        start = entry.get("process_start_time")
        if (type(entry.get("pid")) is not int or entry["pid"] <= 0
                or type(start) not in (float, int) or not math.isfinite(start) or start <= 0):
            raise ValueError
    visible = active_sessions._without_queued_releases(path, entries)
    return active_sessions._prune_dead(visible, strict=True)


def _rows(home, kind, board, limit):
    if kind == "session":
        return [(entry["session_id"], "leased") for entry in _leases(home)], {"leased"}
    if kind == "workstream":
        store = core._plugin_package_module("work_store")
        # app_list can sweep/restart work and Store can migrate its schema.
        marks = ", ".join("?" for _ in store.ACTIVE)
        rows = _query(home, store.path_for(home),
                      "SELECT ref,status FROM work WHERE kind='workstream' AND closed_at=0 "
                      f"ORDER BY (status IN ({marks})) DESC, updated_at DESC,ref LIMIT ?",
                      (*store.ACTIVE, limit + 1))
        return rows, store.STATUSES

    root, profile = _identity(home)
    path = _board_path(root, board)
    rows = _query(root, path, "SELECT id,status FROM tasks WHERE assignee=? COLLATE BINARY "
                  "AND status != 'archived' ORDER BY created_at DESC,id LIMIT ?", (profile, limit + 1))
    return rows, {"todo", "ready", "running", "blocked", "review", "done", "failed", "triage", "cancelled", "scheduled"}


def _ref(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:20]


def read(reader, ticket, body):
    scope = _sharing(reader, ticket)
    if scope is None:
        raise core.TokenError(404, DENIED)
    home, boards = scope
    name = body["tool"]
    kind, maximum, _ = TOOLS.get(name, ("unknown", 0, ""))
    args = body.get("args", {})
    allowed = {"action", "limit", "board"} if kind == "kanban" else {"action", "limit"}
    if (set(body) - {"reader", "tool", "args"} or not isinstance(args, dict) or set(args) - allowed
            or args.get("action", "overview") != "overview"
            or (kind == "kanban" and (not isinstance(args.get("board"), str) or not args["board"]))):
        raise core.TokenError(400, "Invalid voice status arguments")
    limit = args.get("limit", maximum)
    if not maximum:
        limit = 0
    if type(limit) is not int or (maximum and not 1 <= limit <= maximum):
        raise core.TokenError(400, "Invalid voice status limit")
    board = args.get("board")
    start = time.time()
    source = _ref(str(home), kind, board)
    items = {}
    state = "unsupported"
    if maximum and (kind != "kanban" or board in boards):
        try:
            rows, statuses = _rows(home, kind, board, limit)
            state = "ok"
            for key, status in rows:
                if not isinstance(key, str) or not key or status not in statuses:
                    state = "partial"
                    continue
                ref = _ref(source, key)
                if ref in items:
                    state = "partial"
                    continue
                items[ref] = {"ref": ref, "status": status}
                if len(items) > limit:
                    break
        except Exception:  # Host APIs and schemas vary. Never return their errors or paths.
            state = "unsupported"
            items.clear()
    age = max(0, int(time.time() - start))
    stale = age >= TTL
    more = len(items) > limit or (state == "partial" and kind != "session" and len(rows) > limit)
    result = list(items.values())[:limit]
    core.logger.info("Conduit GPT-Live status: %s (%s)", kind, state)
    return {"state": "stale" if stale and state == "ok" else state, "items": result,
            "source": {"host": "Hermes", "kind": kind, "id": source, "at": start,
                       "evidence": "process_lease" if kind == "session" else "persisted_status"},
            "freshness": {"as_of": start, "age_s": age, "ttl_s": TTL, "stale": stale},
            "bounds": {"limit": limit, "returned": len(result), "has_more": more,
                       "truncated_at": limit if more else None}}
