"""Shared durable state for the Telegram bot bridge.

State lives in files so a VM replacement or listener crash loses
nothing: config.json holds the owner and bot identity, state.json
holds the getUpdates offset, replied update IDs and heartbeat, and
inbox.jsonl holds owner triggers waiting for an answer.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path.home() / "workspace" / "telegram-bot"
TRANSPORT = ROOT / "transport"
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = TRANSPORT / "state.json"
INBOX_PATH = TRANSPORT / "inbox.jsonl"
LOG_PATH = ROOT / "conversation.md"
STATE_LOCK_PATH = TRANSPORT / "state.lock"
LISTENER_LOCK_PATH = TRANSPORT / "listener.lock"


def _read_json(path: Path, default: dict) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return dict(default)


def _write_json_atomic(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with tmp.open("rb") as handle:
        os.fsync(handle.fileno())
    os.replace(tmp, path)


@contextmanager
def state_lock():
    TRANSPORT.mkdir(parents=True, exist_ok=True)
    with STATE_LOCK_PATH.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_config() -> dict:
    return _read_json(CONFIG_PATH, {"owner_id": None, "bot_id": None, "bot_username": None})


def write_config(config: dict) -> None:
    with state_lock():
        _write_json_atomic(CONFIG_PATH, config)


def read_state() -> dict:
    return _read_json(
        STATE_PATH,
        {"offset": 0, "replied_update_ids": [], "heartbeat_at": 0, "last_error": None},
    )


def update_state(**changes) -> dict:
    with state_lock():
        state = read_state()
        state.update(changes)
        _write_json_atomic(STATE_PATH, state)
        return state


def heartbeat() -> None:
    update_state(heartbeat_at=int(time.time()))


def append_inbox(trigger: dict) -> bool:
    """Append a trigger unless its update_id is already recorded."""
    with state_lock():
        existing = {item.get("update_id") for item in read_inbox()}
        if trigger.get("update_id") in existing:
            return False
        INBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
        with INBOX_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(trigger, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return True


def read_inbox() -> list[dict]:
    try:
        lines = INBOX_PATH.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    items: list[dict] = []
    seen: set = set()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        update_id = item.get("update_id")
        if update_id in seen:
            continue
        seen.add(update_id)
        items.append(item)
    return items


def pending_triggers() -> list[dict]:
    replied = set(read_state().get("replied_update_ids") or [])
    return [item for item in read_inbox() if item.get("update_id") not in replied]


def mark_replied(update_id: int) -> dict:
    with state_lock():
        state = read_state()
        replied = list(state.get("replied_update_ids") or [])
        if update_id not in replied:
            replied.append(update_id)
        state["replied_update_ids"] = replied[-1000:]
        _write_json_atomic(STATE_PATH, state)
        return state
