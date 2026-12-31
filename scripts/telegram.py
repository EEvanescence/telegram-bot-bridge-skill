#!/usr/bin/env python3
"""Telegram Bot API helper for the custom.telegram-bot connector.

The bot token never appears here. dynamic_credential_entry returns an
hsurr: surrogate and Muse swaps in the real token only on approved
egress to api.telegram.org. The surrogate must be inserted raw into
the URL path: the percent-encoded form produced by
url_with_surrogate_path_segment is not swapped at egress and Telegram
answers 404.
"""

from __future__ import annotations

import argparse
import http.client
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import dynamic_credential_entry, read_json_response, read_response_body

CONNECTOR = "custom.telegram-bot"
HOST = "api.telegram.org"


class TelegramError(RuntimeError):
    def __init__(self, message: str, error_code: int | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.retry_after = retry_after


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise TelegramError("redirect refused, verify the endpoint")


def _surrogate() -> str:
    entry = dynamic_credential_entry(CONNECTOR)
    return str(entry["surrogate"]).strip()


def _url(method: str) -> str:
    return f"https://{HOST}/bot{_surrogate()}/{method}"


def _file_url(file_path: str) -> str:
    if ".." in Path(file_path).parts or file_path.startswith("/"):
        raise TelegramError("unsafe file_path returned by Telegram")
    return f"https://{HOST}/file/bot{_surrogate()}/{file_path}"


def _open(request: urllib.request.Request, timeout: float):
    try:
        return urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8", errors="replace"))
        except Exception:
            payload = {}
        description = payload.get("description") or f"HTTP {exc.code}"
        params = payload.get("parameters") or {}
        raise TelegramError(
            str(description),
            error_code=payload.get("error_code") or exc.code,
            retry_after=params.get("retry_after"),
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TelegramError(f"network error: {exc.__class__.__name__}") from None


def api(method: str, params: dict | None = None, timeout: float = 30.0):
    body = json.dumps(params or {}).encode("utf-8")
    request = urllib.request.Request(
        _url(method),
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _open(request, timeout) as response:
            payload = read_json_response(response)
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise TelegramError(f"network error: {exc.__class__.__name__}") from None
    if not payload.get("ok"):
        params_out = payload.get("parameters") or {}
        raise TelegramError(
            str(payload.get("description") or "Telegram API error"),
            error_code=payload.get("error_code"),
            retry_after=params_out.get("retry_after"),
        )
    return payload.get("result")


def api_multipart(method: str, fields: dict, file_field: str, file_path: Path, timeout: float = 120.0):
    boundary = f"----muse-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        if value is None:
            continue
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'.encode()
    )
    chunks.append(f"Content-Type: {mime}\r\n\r\n".encode())
    chunks.append(file_path.read_bytes())
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    request = urllib.request.Request(
        _url(method),
        data=b"".join(chunks),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with _open(request, timeout) as response:
            payload = read_json_response(response)
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise TelegramError(f"network error: {exc.__class__.__name__}") from None
    if not payload.get("ok"):
        params_out = payload.get("parameters") or {}
        raise TelegramError(
            str(payload.get("description") or "Telegram API error"),
            error_code=payload.get("error_code"),
            retry_after=params_out.get("retry_after"),
        )
    return payload.get("result")


def download_file(file_id: str, out_path: Path) -> dict:
    info = api("getFile", {"file_id": file_id})
    file_path = info.get("file_path")
    if not file_path:
        raise TelegramError("getFile returned no file_path")
    request = urllib.request.Request(_file_url(str(file_path)), method="GET")
    try:
        with _open(request, 120.0) as response:
            data = read_response_body(response)
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise TelegramError(f"network error: {exc.__class__.__name__}") from None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, out_path)
    return {"path": str(out_path), "bytes": len(data), "file_path": file_path}


def _print(value) -> None:
    print(json.dumps(value, ensure_ascii=False))



def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def split_text(text: str, limit: int = 3900) -> list[str]:
    """Split text into Telegram-sized chunks (4096 UTF-16 code units max).

    Splits on line boundaries first and hard-splits only overlong lines,
    counting UTF-16 code units because that is what Telegram counts.
    A 3900 limit leaves headroom. Note: with a parse_mode, a split can
    land inside markup; prefer plain text for very long messages.
    """
    if _utf16_len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        pieces = [line]
        while _utf16_len(pieces[-1]) > limit:
            piece = pieces.pop()
            cut = limit
            while _utf16_len(piece[:cut]) > limit:
                cut -= 1
            # Never split a surrogate pair.
            while cut > 0 and 0xD800 <= ord(piece[cut - 1]) <= 0xDBFF:
                cut -= 1
            pieces.extend([piece[:cut], piece[cut:]])
        for piece in pieces:
            candidate = f"{current}\n{piece}" if current else piece
            if _utf16_len(candidate) <= limit:
                current = candidate
            else:
                if current:
                    chunks.append(current)
                current = piece
    if current or not chunks:
        chunks.append(current)
    return chunks



def send_rich_markdown(chat_id, text: str, reply_to=None, message_thread_id=None,
                       is_rtl: bool = True, fallback: bool = True):
    """Send a Rich Markdown message (Bot API 10.1+ sendRichMessage).

    One API call, no chunking: rich messages allow 32,768 characters.
    On an explicit Bad Request rejection (unsupported client path, bad
    markup) and only then, fall back to plain sendMessage chunks so the
    answer still lands. Other errors (auth, rate limit, network) raise,
    because the rich request may already have been delivered.
    """
    if len(text) > 32768:
        raise TelegramError("rich markdown exceeds the 32768 character limit")
    params: dict = {
        "chat_id": chat_id,
        "rich_message": {"markdown": text, "is_rtl": bool(is_rtl)},
    }
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to}
    if message_thread_id:
        params["message_thread_id"] = message_thread_id
    try:
        result = api("sendRichMessage", params)
        if isinstance(result, dict):
            result = {**result, "_rich": True}
        return result
    except TelegramError as exc:
        if not fallback or exc.error_code != 400:
            raise
        chunks = split_text(text)
        result = None
        for index, chunk in enumerate(chunks):
            plain: dict = {"chat_id": chat_id, "text": chunk}
            if reply_to and index == 0:
                plain["reply_parameters"] = {"message_id": reply_to}
            if message_thread_id:
                plain["message_thread_id"] = message_thread_id
            result = api("sendMessage", plain)
        if isinstance(result, dict):
            result = {**result, "_rich": False, "_rich_fallback": True,
                      "_rich_error": str(exc), "_chunks_sent": len(chunks)}
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Telegram Bot API helper")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("get-me")

    send = sub.add_parser("send-message")
    send.add_argument("--chat-id", required=True)
    send.add_argument("--text")
    send.add_argument("--text-stdin", action="store_true")
    send.add_argument("--reply-to", type=int)
    send.add_argument("--parse-mode")
    send.add_argument("--message-thread-id", type=int)

    rich = sub.add_parser("send-rich-message")
    rich.add_argument("--chat-id", required=True)
    rich.add_argument("--text")
    rich.add_argument("--text-stdin", action="store_true")
    rich.add_argument("--reply-to", type=int)
    rich.add_argument("--message-thread-id", type=int)
    rich.add_argument("--rtl", action=argparse.BooleanOptionalAction, default=True)
    rich.add_argument("--fallback", action=argparse.BooleanOptionalAction, default=True)

    profile = sub.add_parser("set-profile-photo")
    profile.add_argument("--file", required=True)

    for name in ("set-short-description", "set-description"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--text")
        cmd.add_argument("--text-stdin", action="store_true")

    chat = sub.add_parser("get-chat")
    chat.add_argument("--chat-id", required=True)

    member = sub.add_parser("get-chat-member")
    member.add_argument("--chat-id", required=True)
    member.add_argument("--user-id", type=int, required=True)

    sub.add_parser("get-short-description")
    sub.add_parser("get-description")

    photos = sub.add_parser("get-profile-photos")
    photos.add_argument("--user-id", type=int, required=True)
    photos.add_argument("--limit", type=int, default=1)

    download = sub.add_parser("download-file")
    download.add_argument("--file-id", required=True)
    download.add_argument("--out", required=True)

    for name, method, field in (
        ("send-photo", "sendPhoto", "photo"),
        ("send-document", "sendDocument", "document"),
    ):
        cmd = sub.add_parser(name)
        cmd.add_argument("--chat-id", required=True)
        cmd.add_argument("--file", required=True)
        cmd.add_argument("--caption")
        cmd.add_argument("--reply-to", type=int)
        cmd.add_argument("--parse-mode")
        cmd.add_argument("--message-thread-id", type=int)
        cmd.set_defaults(method=method, field=field)

    args = parser.parse_args()
    try:
        if args.command == "get-me":
            _print(api("getMe"))
        elif args.command == "send-message":
            text = sys.stdin.read() if args.text_stdin else args.text
            if not text:
                parser.error("send-message needs --text or --text-stdin")
            chunks = split_text(text)
            result = None
            for index, chunk in enumerate(chunks):
                params = {"chat_id": args.chat_id, "text": chunk}
                if args.reply_to and index == 0:
                    params["reply_parameters"] = {"message_id": args.reply_to}
                if args.parse_mode:
                    params["parse_mode"] = args.parse_mode
                if args.message_thread_id:
                    params["message_thread_id"] = args.message_thread_id
                try:
                    result = api("sendMessage", params)
                except TelegramError as exc:
                    # Report progress so a retry resumes instead of
                    # duplicating chunks that already landed.
                    raise TelegramError(
                        f"{exc} (chunks_sent={index}/{len(chunks)})",
                        error_code=exc.error_code,
                        retry_after=exc.retry_after,
                    ) from None
            if isinstance(result, dict):
                result = {**result, "_chunks_sent": len(chunks)}
            _print(result)
        elif args.command == "send-rich-message":
            text = sys.stdin.read() if args.text_stdin else args.text
            if not text:
                parser.error("send-rich-message needs --text or --text-stdin")
            _print(send_rich_markdown(
                args.chat_id, text, reply_to=args.reply_to,
                message_thread_id=args.message_thread_id,
                is_rtl=args.rtl, fallback=args.fallback,
            ))
        elif args.command == "set-profile-photo":
            # InputProfilePhotoStatic: the photo parameter is a JSON object
            # referencing the uploaded JPG through attach://<field name>.
            fields = {"photo": json.dumps({"type": "static", "photo": "attach://profile_photo"})}
            _print(
                api_multipart(
                    "setMyProfilePhoto",
                    fields,
                    "profile_photo",
                    Path(args.file).expanduser(),
                )
            )
        elif args.command in ("set-short-description", "set-description"):
            text = sys.stdin.read().strip() if args.text_stdin else args.text
            if text is None:
                parser.error(f"{args.command} needs --text or --text-stdin")
            method = (
                "setMyShortDescription"
                if args.command == "set-short-description"
                else "setMyDescription"
            )
            field = "short_description" if args.command == "set-short-description" else "description"
            _print(api(method, {field: text}))
        elif args.command == "get-chat":
            _print(api("getChat", {"chat_id": args.chat_id}))
        elif args.command == "get-chat-member":
            _print(api("getChatMember", {"chat_id": args.chat_id, "user_id": args.user_id}))
        elif args.command == "get-short-description":
            _print(api("getMyShortDescription"))
        elif args.command == "get-description":
            _print(api("getMyDescription"))
        elif args.command == "get-profile-photos":
            _print(api("getUserProfilePhotos", {"user_id": args.user_id, "limit": args.limit}))
        elif args.command == "download-file":
            _print(download_file(args.file_id, Path(args.out).expanduser()))
        elif args.command in ("send-photo", "send-document"):
            fields: dict = {
                "chat_id": args.chat_id,
                "caption": args.caption,
                "parse_mode": args.parse_mode,
                "message_thread_id": args.message_thread_id,
            }
            if args.reply_to:
                fields["reply_parameters"] = json.dumps({"message_id": args.reply_to})
            _print(api_multipart(args.method, fields, args.field, Path(args.file).expanduser()))
    except TelegramError as exc:
        _print({"ok": False, "error_code": exc.error_code, "description": str(exc), "retry_after": exc.retry_after})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
