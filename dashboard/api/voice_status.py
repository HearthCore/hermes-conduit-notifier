"""Small signed-in GPT-Live projections. Never run a tool or recover a job."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from . import chat_tasks, core

TOOLS = {
    "conduit_list_sessions": ("session", 20, "Live session leases on this profile, not saved chats or proof of a running turn."),
    "conduit_list_workstreams": ("workstream", 50, "Open workstreams on this profile, including finished work awaiting review."),
    "conduit_list_kanban": ("kanban", 50, "Non-archived tasks assigned to this profile on one allowed board."),
}
TTL = 5
DENIED = "The user doesn't let this voice mode read that here"


def _sharing(reader, ticket):
    if reader != "gpt-live":
        return None
    home = Path(core._calls_home())
    if ticket is not None and not core._home_matches(home, ticket):
        return None
    # Phone/health sharing never grants access to Hermes data.
    try:
        sharing = json.loads((home / "conduit" / "voice-status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not core._plugin_package_module("voice_readers").lets(sharing, reader):
        return None
    boards = sharing.get("boards")
    return home, boards if isinstance(boards, list) and all(isinstance(b, str) for b in boards) else []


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


def _query(path, sql, params):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        return db.execute(sql, params).fetchall()


def _rows(home, kind, board, limit):
    if kind == "session":
        try:
            from hermes_cli import active_sessions
        except ImportError as exc:
            raise ValueError("No active session registry") from exc

        # The public snapshot prunes the registry on disk. Use only its
        # liveness check on a private copy. Never infer activity from state.db.
        path = home / "runtime" / "active_sessions.json"
        with path.open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError
        data = json.loads(raw)
        entries = data["entries"] if isinstance(data, dict) else data
        if not isinstance(entries, list) or len(entries) > 1024:
            raise ValueError
        live = active_sessions._prune_dead(entries, strict=True)
        return [(entry["session_id"], "leased") for entry in live], {"leased"}
    if kind == "workstream":
        store = core._plugin_package_module("work_store")
        # app_list can sweep/restart work and Store can migrate its schema.
        marks = ", ".join("?" for _ in store.ACTIVE)
        rows = _query(store.path_for(home),
                      "SELECT ref,status FROM work WHERE kind='workstream' AND closed_at=0 "
                      f"ORDER BY (status IN ({marks})) DESC, updated_at DESC,ref LIMIT ?",
                      (*store.ACTIVE, limit + 1))
        return rows, store.STATUSES

    try:
        from hermes_constants import profile_name_for_home
    except ImportError as exc:
        raise ValueError("No canonical profile lookup") from exc

    profile = profile_name_for_home(home)
    if not isinstance(profile, str) or not profile.strip():
        raise ValueError
    path, = [path for slug, _, path in chat_tasks._boards() if slug == board]
    rows = _query(path, "SELECT id,status FROM tasks WHERE assignee=? COLLATE BINARY "
                  "AND status != 'archived' ORDER BY created_at DESC,id LIMIT ?", (profile, limit + 1))
    return rows, {"todo", "ready", "running", "blocked", "review", "done", "failed", "triage", "cancelled"}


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
            "source": {"host": "Hermes", "kind": kind, "id": source, "at": start},
            "freshness": {"as_of": start, "age_s": age, "ttl_s": TTL, "stale": stale},
            "bounds": {"limit": limit, "returned": len(result), "has_more": more,
                       "truncated_at": limit if more else None}}
