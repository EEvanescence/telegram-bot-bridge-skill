#!/usr/bin/env python3
"""Long-poll listener for the Telegram bot bridge.

One listener owns getUpdates. It writes each owner trigger durably to
the inbox before advancing the offset. In continuous mode it keeps
polling detached from any chat and the guardian hook wakes the agent
for pending triggers. Without continuous mode it exits after delivery
so the background handoff wakes the agent. Private messages are
accepted only from the owner. Group messages are accepted only when
addressed to the bot in an approved group. An unapproved group
produces a discovery
trigger only when the owner adds the bot or addresses it there, never
for other members. Everything else only advances the offset.

Exit codes: 0 trigger delivered, 2 fatal config or auth error,
3 another listener already holds the lock, 4 Telegram 409 conflict.
"""

from __future__ import annotations

import argparse
import fcntl
import random
import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path.home() / "workspace" / "custom-connectors" / "custom.telegram-bot" / "bin"))

import bridge_state as bs
from telegram import TelegramError, api

POLL_TIMEOUT = 50


def extract_media(message: dict) -> dict | None:
    if message.get("photo"):
        photo = max(message["photo"], key=lambda item: item.get("file_size") or 0)
        return {"type": "photo", "file_id": photo.get("file_id"), "file_size": photo.get("file_size")}
    for kind in ("document", "voice", "audio", "video", "video_note", "sticker", "animation"):
        item = message.get(kind)
        if item:
            return {
                "type": kind,
                "file_id": item.get("file_id"),
                "file_name": item.get("file_name"),
                "mime_type": item.get("mime_type"),
                "file_size": item.get("file_size"),
                "duration": item.get("duration"),
            }
    return None


def extract_mentions(message: dict) -> dict:
    """Mention entities from text and caption.

    A plain @username mention carries the username in the text, but a
    display-name mention (tapping the bot's name) is a text_mention
    entity whose visible text is just the display name. Both must count
    as addressing the bot. Entity offsets are UTF-16 code units.
    """
    mentions: list[str] = []
    user_ids: list[int] = []
    for text_key, entities_key in (("text", "entities"), ("caption", "caption_entities")):
        text = message.get(text_key) or ""
        encoded = text.encode("utf-16-le")
        for entity in message.get(entities_key) or []:
            if entity.get("type") == "mention":
                start = int(entity.get("offset") or 0) * 2
                end = start + int(entity.get("length") or 0) * 2
                mentions.append(encoded[start:end].decode("utf-16-le", errors="replace").lower())
            elif entity.get("type") == "text_mention":
                user_id = (entity.get("user") or {}).get("id")
                if isinstance(user_id, int):
                    user_ids.append(user_id)
    return {"entity_mentions": mentions, "entity_user_ids": user_ids}


def normalize(update: dict) -> dict | None:
    message = update.get("message")
    if not message:
        return None
    sender = message.get("from") or {}
    chat = message.get("chat") or {}
    reply_to = message.get("reply_to_message") or {}
    return {
        **extract_mentions(message),
        "update_id": update.get("update_id"),
        "message_id": message.get("message_id"),
        "chat_id": chat.get("id"),
        "chat_type": chat.get("type"),
        "chat_title": chat.get("title"),
        "from_id": sender.get("id"),
        "from_username": sender.get("username"),
        "from_name": sender.get("first_name"),
        "from_is_bot": bool(sender.get("is_bot")),
        "date": message.get("date"),
        "text": message.get("text"),
        "caption": message.get("caption"),
        "media": extract_media(message),
        "reply_to_message_id": reply_to.get("message_id"),
        "reply_to_from_id": (reply_to.get("from") or {}).get("id"),
        "new_chat_member_ids": [m.get("id") for m in message.get("new_chat_members") or []],
        "received_at": int(time.time()),
    }


def addressed_to_bot(trigger: dict, config: dict) -> bool:
    if trigger.get("reply_to_from_id") and trigger.get("reply_to_from_id") == config.get("bot_id"):
        return True
    username = str(config.get("bot_username") or "").lower()
    text = f"{trigger.get('text') or ''} {trigger.get('caption') or ''}".lower()
    if username and f"@{username}" in text:
        return True
    if username and f"@{username}" in (trigger.get("entity_mentions") or []):
        return True
    if config.get("bot_id") in (trigger.get("entity_user_ids") or []):
        return True
    # Owner-chosen keyword triggers (config keyword_triggers): the
    # whole word in text or caption counts as addressing the bot.
    keywords = [str(k).lower() for k in (config.get("keyword_triggers") or []) if str(k).strip()]
    if keywords:
        pattern = r"(?<![\w-])(?:" + "|".join(re.escape(k) for k in keywords) + r")(?![\w-])"
        if re.search(pattern, text):
            return True
    return False


def pick_reaction(trigger: dict) -> str:
    """A reaction that fits the message mood, picked locally with no
    model tokens. Keyword and emoji cues only; when nothing matches,
    one of 👀 🤪 👻 at random. Every emoji here is on Telegram's
    allowed reaction list.
    """
    text = f"{trigger.get('text') or ''} {trigger.get('caption') or ''}".lower()
    rules = [
        (("ممنون", "مرسی", "تشکر", "دمت گرم", "thanks", "thank you"), "🙏"),
        (("دوستت دارم", "عاشقتم", "❤", "🩶", "💜", "🥰", "😍"), "❤"),
        (("😂", "🤣", "خخخ", "هاها", "lol", "عرررررررر"), "🤣"),
        (("تبریک", "مبارک", "آفرین", "ایول", "🎉"), "🎉"),
        (("ناراحت", "غم", "گریه", "دلم گرفته", "عرررررر", "😢", "😭", "💔"), "😢"),
        (("عصبانی", "😡", "🤬"), "🤨"),
        (("خفن", "عالی", "فوق‌العاده", "فوق العاده", "🔥", "💯"), "🔥"),
        (("شب بخیر", "خواب", "😴", "🥱"), "😴"),
        (("سلام", "درود", "صبح بخیر", "عصر بخیر"), "🤪"),
        (("؟", "?", "چرا", "یعنی چطور", "چیه", "میشه"), "🤔"),
    ]
    for cues, emoji in rules:
        if any(cue in text for cue in cues):
            return emoji
    if trigger.get("media"):
        return "🤩"
    return random.choice(["👀", "🤪", "👻"])


def acknowledge(trigger: dict) -> None:
    """Best-effort instant receipt signal; never blocks or wakes the agent.

    A persistent reaction that fits the message tells the sender the
    trigger arrived while the agent is still waking up. The typing
    action covers the first seconds. Both calls are plain Bot API
    requests from the listener process, so they consume no model
    tokens. Any failure (for example a group that restricts reactions)
    is ignored: the durable inbox record is what matters.
    """
    chat_id = trigger.get("chat_id")
    message_id = trigger.get("message_id")
    if not chat_id or not message_id:
        return
    for emoji in dict.fromkeys([pick_reaction(trigger), "👀"]):
        try:
            api(
                "setMessageReaction",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reaction": [{"type": "emoji", "emoji": emoji}],
                    "is_big": False,
                },
                timeout=5,
            )
            break
        except Exception:
            continue
    try:
        api("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=5)
    except Exception:
        pass


def classify(trigger: dict, config: dict) -> str | None:
    if trigger.get("from_is_bot"):
        return None
    if trigger.get("chat_type") == "private":
        return "private_owner" if trigger.get("from_id") == config.get("owner_id") else None
    if trigger.get("chat_type") in ("group", "supergroup"):
        allowed = config.get("allowed_group_ids") or []
        bot_joined = config.get("bot_id") in (trigger.get("new_chat_member_ids") or [])
        if trigger.get("chat_id") in allowed:
            return "group" if addressed_to_bot(trigger, config) else None
        # Discovery is owner-only: a stranger adding or addressing the bot
        # in some other group must not wake the agent either.
        if trigger.get("from_id") == config.get("owner_id") and (
            bot_joined or addressed_to_bot(trigger, config)
        ):
            return "group_discovery"
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Telegram bridge listener")
    parser.add_argument("--continuous", action="store_true", help="keep polling after delivering triggers")
    args = parser.parse_args()

    config = bs.read_config()
    problems = []
    if not isinstance(config.get("owner_id"), int):
        problems.append("owner_id must be the owner's numeric Telegram id (a JSON number)")
    if not isinstance(config.get("bot_id"), int):
        problems.append("bot_id must be the bot's numeric id from getMe (a JSON number)")
    if not isinstance(config.get("bot_username"), str) or not config.get("bot_username"):
        problems.append("bot_username must be the bot username from getMe, without @")
    allowed = config.get("allowed_group_ids") or []
    if not isinstance(allowed, list) or any(not isinstance(x, int) for x in allowed):
        problems.append("allowed_group_ids must be a list of numeric group chat ids")
    keywords = config.get("keyword_triggers") or []
    if not isinstance(keywords, list) or any(not isinstance(x, str) or not x.strip() for x in keywords):
        problems.append("keyword_triggers must be a list of non-empty trigger words")
    if problems:
        # Fail loudly instead of silently swallowing or misrouting updates.
        for problem in problems:
            print(f"config error: {problem}", flush=True)
        print("refusing to consume updates until config is fixed", flush=True)
        return 2

    bs.TRANSPORT.mkdir(parents=True, exist_ok=True)
    lock_handle = bs.LISTENER_LOCK_PATH.open("w")
    try:
        fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another listener already holds the lock", flush=True)
        return 3

    backoff = 5
    bs.update_state(listener_started_at=int(time.time()), last_error=None)

    def heartbeat_loop() -> None:
        # Stamp independently of the 50-second long poll so the guardian
        # can tell a dead listener from a healthy poll cycle quickly.
        while True:
            time.sleep(30)
            try:
                bs.heartbeat()
            except Exception:
                pass

    threading.Thread(target=heartbeat_loop, daemon=True).start()
    while True:
        bs.heartbeat()
        offset = int(bs.read_state().get("offset") or 0)
        try:
            updates = api(
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": POLL_TIMEOUT,
                    "allowed_updates": ["message"],
                },
                timeout=POLL_TIMEOUT + 15,
            ) or []
        except TelegramError as exc:
            if exc.error_code == 409:
                bs.update_state(last_error="409 conflict, another poller owns getUpdates")
                print("409 conflict, another poller owns getUpdates", flush=True)
                return 4
            if exc.error_code in (401, 403, 404):
                bs.update_state(last_error=f"fatal Telegram error {exc.error_code}: {exc}")
                print(f"fatal Telegram error {exc.error_code}: {exc}", flush=True)
                return 2
            wait = exc.retry_after or backoff
            bs.update_state(last_error=f"transient Telegram error {exc.error_code}: {exc}")
            print(f"transient error, retrying in {wait}s: {exc}", flush=True)
            time.sleep(wait)
            backoff = min(backoff * 2, 60)
            continue
        except Exception as exc:
            # A network drop while reading the response body, or any
            # other unexpected poll failure, must not kill the listener.
            bs.update_state(last_error=f"transient poll error: {exc.__class__.__name__}: {exc}")
            print(f"transient poll error, retrying in {backoff}s: {exc!r}", flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
            continue

        backoff = 5
        delivered = 0
        config = bs.read_config()
        for update in updates:
            update_id = int(update.get("update_id") or 0)
            trigger = normalize(update)
            kind = classify(trigger, config) if trigger else None
            if kind:
                trigger["kind"] = kind
                trigger["is_owner"] = trigger.get("from_id") == config.get("owner_id")
                if bs.append_inbox(trigger):
                    delivered += 1
                    if kind in ("private_owner", "group") and config.get("ack_reaction", True):
                        threading.Thread(target=acknowledge, args=(trigger,), daemon=True).start()
            if update_id >= offset:
                offset = update_id + 1
        # Advance the offset once per batch, after every trigger in it is
        # durable in the inbox. A crash before this write redelivers the
        # batch and inbox dedupe by update_id absorbs it. One write per
        # batch also keeps a busy group from churning state.
        if updates:
            bs.update_state(offset=offset)
        bs.heartbeat()
        if delivered:
            print(f"delivered {delivered} owner trigger(s) to inbox", flush=True)
            if not args.continuous:
                return 0


if __name__ == "__main__":
    raise SystemExit(main())
