#!/usr/bin/env python3
"""Agent-facing state commands for the Telegram bot bridge."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge_state as bs


def print_json(value) -> None:
    print(json.dumps(value, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description="Telegram bridge transport state")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status")
    sub.add_parser("pending")

    mark = sub.add_parser("mark-replied")
    mark.add_argument("--update-id", type=int, required=True)

    owner = sub.add_parser("set-owner")
    owner.add_argument("--owner-id", type=int, required=True)
    owner.add_argument("--bot-id", type=int)
    owner.add_argument("--bot-username")

    group = sub.add_parser("allow-group")
    group.add_argument("--chat-id", type=int, required=True)
    group.add_argument("--title")

    keywords = sub.add_parser("set-keywords")
    keywords.add_argument("--keywords", default="",
                          help="comma-separated trigger words; empty clears them")

    sub.add_parser("groups")

    log = sub.add_parser("append-log")
    log.add_argument("--role", choices=["owner", "agent"], required=True)
    log.add_argument("--text-stdin", action="store_true")

    args = parser.parse_args()

    if args.command == "status":
        state = bs.read_state()
        heartbeat_at = int(state.get("heartbeat_at") or 0)
        print_json(
            {
                "owner_configured": bool(bs.read_config().get("owner_id")),
                "bot_id": bs.read_config().get("bot_id"),
                "bot_username": bs.read_config().get("bot_username"),
                "offset": state.get("offset"),
                "heartbeat_age_secs": int(time.time()) - heartbeat_at if heartbeat_at else None,
                "pending": len(bs.pending_triggers()),
                "replied": len(state.get("replied_update_ids") or []),
                "last_error": state.get("last_error"),
            }
        )
    elif args.command == "pending":
        print_json(bs.pending_triggers())
    elif args.command == "mark-replied":
        bs.mark_replied(args.update_id)
        print_json({"ok": True, "update_id": args.update_id, "pending": len(bs.pending_triggers())})
    elif args.command == "set-owner":
        config = bs.read_config()
        config["owner_id"] = args.owner_id
        if args.bot_id:
            config["bot_id"] = args.bot_id
        if args.bot_username:
            config["bot_username"] = args.bot_username
        bs.write_config(config)
        print_json({"ok": True, "owner_configured": bool(config.get("owner_id")), "bot_id": config.get("bot_id"), "bot_username": config.get("bot_username")})
    elif args.command == "allow-group":
        config = bs.read_config()
        allowed = list(config.get("allowed_group_ids") or [])
        if args.chat_id not in allowed:
            allowed.append(args.chat_id)
        config["allowed_group_ids"] = allowed
        titles = dict(config.get("allowed_group_titles") or {})
        if args.title:
            titles[str(args.chat_id)] = args.title
        config["allowed_group_titles"] = titles
        bs.write_config(config)
        print_json({"ok": True, "allowed_group_ids": allowed, "allowed_group_titles": titles})
    elif args.command == "set-keywords":
        config = bs.read_config()
        words = [w.strip().lower() for w in args.keywords.split(",") if w.strip()]
        config["keyword_triggers"] = words
        bs.write_config(config)
        print_json({"ok": True, "keyword_triggers": words})
    elif args.command == "groups":
        config = bs.read_config()
        print_json(
            {
                "allowed_group_ids": config.get("allowed_group_ids") or [],
                "allowed_group_titles": config.get("allowed_group_titles") or {},
                "keyword_triggers": config.get("keyword_triggers") or [],
            }
        )
    elif args.command == "append-log":
        text = sys.stdin.read().strip()
        stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
        bs.LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with bs.LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"\n## {stamp} {args.role}\n\n{text}\n")
        print_json({"ok": True, "path": str(bs.LOG_PATH)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
