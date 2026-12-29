#!/usr/bin/env python3
"""telegram-muse-bridge: connect a Telegram bot to Muse.

Pure Python 3.10+ standard library. No third-party dependencies.

Architecture (modeled on the WeChat iLink Muse bridge):
  Telegram --getUpdates long polling--> telegram.py poll
                                          | allowlisted messages land on disk
                                          v
                                  pending queue --> worker (Muse)
                                          | merge bursts, compose reply
                                          v
                                  telegram.py send --> Telegram
  proactive pushes: any local program --> telegram.py proactive --> owner

Safety properties:
  * Owner allowlist enforced in code at poll time. Unknown senders are
    dropped (never queued) and recorded in unknown_senders.json for
    manual approval from the main chat only. Unbound = deny everyone.
  * Send idempotency ledger keyed by caller-provided --key. A send whose
    outcome is unknown (network error after the request went out) is
    recorded as "uncertain" and never auto-retried.
  * Inbound dedupe by update_id / (chat_id, message_id), persisted.
  * getUpdates offset is committed only after the pending queue write
    succeeds, so a crash re-delivers instead of losing messages.
  * The bot token is never printed or logged; it is redacted from every
    error message and URL that could surface.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import mimetypes
import os
import stat
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

API_BASE = "https://api.telegram.org"
MAX_TEXT_LEN = 4096
DEFAULT_MEDIA_CAP = 20 * 1024 * 1024  # Bot API getFile download limit
SEEN_CAP = 5000
BIND_WINDOW_SECS = 600


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------

class BridgeError(Exception):
    """Local, definite failure (bad config, bad input, corrupt state)."""


class TelegramError(BridgeError):
    """Telegram answered with an error: the request definitely did not land."""

    def __init__(self, status: int, description: str, retry_after: int | None = None):
        super().__init__(f"Telegram API error {status}: {description}")
        self.status = status
        self.description = description
        self.retry_after = retry_after


class UncertainError(BridgeError):
    """Network failure: the request may or may not have landed."""


# --------------------------------------------------------------------------
# Paths / config
# --------------------------------------------------------------------------

def data_dir() -> Path:
    return Path(os.environ.get("TELEGRAM_BRIDGE_DATA_DIR", "./data")).expanduser()


def hook_state_dir() -> Path:
    env = os.environ.get("TELEGRAM_HOOK_STATE_DIR")
    return Path(env).expanduser() if env else data_dir()


def pending_path() -> Path:
    return hook_state_dir() / "telegram-pending.json"


def processing_path() -> Path:
    return hook_state_dir() / "telegram-processing.json"


def media_cap() -> int:
    try:
        return int(os.environ.get("TELEGRAM_MEDIA_MAX_BYTES", DEFAULT_MEDIA_CAP))
    except ValueError:
        return DEFAULT_MEDIA_CAP


def load_token() -> str:
    """Token from env first, then $DATA_DIR/token (chmod 600 expected)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if token:
        return token
    token_file = data_dir() / "token"
    if token_file.is_file():
        mode = stat.S_IMODE(token_file.stat().st_mode)
        if mode & 0o077:
            print(
                f"WARNING: {token_file} is mode {mode:o}; run: chmod 600 {token_file}",
                file=sys.stderr,
            )
        token = token_file.read_text(encoding="utf-8").strip()
        if token:
            return token
    raise BridgeError(
        "NO_TOKEN: set TELEGRAM_BOT_TOKEN or write the bot token to "
        f"{data_dir() / 'token'} (chmod 600)"
    )


def redact(text: str, token: str | None = None) -> str:
    if token:
        text = text.replace(token, "<redacted>")
    # Belt and braces: scrub anything that looks like a bot token in a URL.
    import re

    return re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot<redacted>", text)


# --------------------------------------------------------------------------
# Small state helpers (atomic JSON, file locks)
# --------------------------------------------------------------------------

def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BridgeError(f"CORRUPT_STATE: {path} is not valid JSON ({exc})") from exc


def write_json_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


@contextlib.contextmanager
def file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


# --------------------------------------------------------------------------
# Telegram Bot API client
# --------------------------------------------------------------------------

class TelegramClient:
    """Minimal Bot API client. `transport` is injectable for tests.

    transport(method, params, files, timeout) -> result (the `result`
    field of the API envelope). It raises TelegramError for API-level
    errors and UncertainError for network failures.
    files: {field_name: (filename, bytes, content_type)} for multipart.
    """

    def __init__(self, token: str | None, transport=None, vault_credential=None):
        self._token = token
        self._vault_credential = vault_credential
        self._transport = transport or self._urllib_transport

    def _surrogate(self) -> str:
        # Muse Secure Vault mode: the real token never enters this
        # process; a surrogate is swapped in on approved egress. The
        # surrogate must stay unquoted after the "bot" prefix or the
        # egress matcher misses it (verified 2026-12-29: quoted -> 404).
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import dynamic_credential_entry

        return dynamic_credential_entry(self._vault_credential)["surrogate"]

    def _api_url(self, method: str) -> str:
        if self._vault_credential:
            return f"{API_BASE}/bot{self._surrogate()}/{method}"
        return f"{API_BASE}/bot{self._token}/{method}"

    # -- low level ------------------------------------------------------
    def _urllib_transport(self, method, params, files, timeout):
        url = self._api_url(method)
        if files:
            body, content_type = _multipart_body(params or {}, files)
            headers = {"Content-Type": content_type}
        else:
            body = json.dumps(params or {}).encode("utf-8")
            headers = {"Content-Type": "application/json"}
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload = None
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except Exception:
                pass
            if payload and not payload.get("ok", True):
                raise _api_error(payload) from None
            raise TelegramError(exc.code, redact(str(exc.reason), self._token)) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise UncertainError(redact(f"network error: {exc}", self._token)) from None
        if not payload.get("ok"):
            raise _api_error(payload)
        return payload.get("result")

    def call(self, method, params=None, files=None, timeout=30):
        return self._transport(method, params or {}, files, timeout)

    # -- API surface ----------------------------------------------------
    def get_me(self):
        return self.call("getMe")

    def delete_webhook(self, drop_pending_updates=False):
        return self.call(
            "deleteWebhook", {"drop_pending_updates": drop_pending_updates}
        )

    def get_updates(self, offset=None, timeout=25):
        params = {"timeout": timeout,
                  "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", params, timeout=timeout + 15) or []

    def send_message(self, chat_id, text, options=None):
        params = {"chat_id": chat_id, "text": text}
        if options:
            params["reply_markup"] = {"inline_keyboard": [
                [{"text": label, "callback_data": label}] for label in options
            ]}
        return self.call("sendMessage", params)

    def answer_callback_query(self, callback_query_id):
        return self.call("answerCallbackQuery",
                         {"callback_query_id": callback_query_id})

    def send_chat_action(self, chat_id, action="typing"):
        return self.call("sendChatAction", {"chat_id": chat_id, "action": action})

    def send_media(self, kind, chat_id, path: Path, caption=None):
        method = {"photo": "sendPhoto", "document": "sendDocument",
                  "video": "sendVideo"}[kind]
        field = {"photo": "photo", "document": "document", "video": "video"}[kind]
        data = path.read_bytes()
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        params = {"chat_id": str(chat_id)}
        if caption:
            params["caption"] = caption[:1024]
        return self.call(method, params,
                         files={field: (path.name, data, ctype)}, timeout=120)

    def get_file(self, file_id):
        return self.call("getFile", {"file_id": file_id})

    def download_file(self, file_id, dest: Path) -> Path:
        info = self.get_file(file_id)
        file_path = (info or {}).get("file_path")
        if not file_path:
            raise TelegramError(400, "getFile returned no file_path")
        if self._vault_credential:
            url = f"{API_BASE}/file/bot{self._surrogate()}/{file_path}"
        else:
            url = f"{API_BASE}/file/bot{self._token}/{file_path}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            with urllib.request.urlopen(url, timeout=120) as resp, \
                    open(tmp, "wb") as fh:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            tmp.unlink(missing_ok=True)
            raise UncertainError(redact(f"download error: {exc}", self._token)) from None
        os.replace(tmp, dest)
        return dest


def _api_error(payload: dict) -> TelegramError:
    params = payload.get("parameters") or {}
    return TelegramError(
        int(payload.get("error_code", 0)),
        str(payload.get("description", "unknown error")),
        retry_after=params.get("retry_after"),
    )


def _multipart_body(params: dict, files: dict):
    boundary = "----tgbridge" + uuid.uuid4().hex
    chunks = []
    for name, value in params.items():
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )
    for name, (filename, data, ctype) in files.items():
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode("utf-8") + data + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def vault_credential() -> str | None:
    if os.environ.get("TELEGRAM_USE_VAULT", "").strip() in ("1", "true", "yes"):
        return os.environ.get(
            "TELEGRAM_CREDENTIAL_NAME", "custom.telegram-bot"
        ).strip()
    return None


def make_client() -> TelegramClient:
    cred = vault_credential()
    if cred:
        return TelegramClient(None, vault_credential=cred)
    return TelegramClient(load_token())


# --------------------------------------------------------------------------
# Owner allowlist / unknown senders
# --------------------------------------------------------------------------

def owner_file() -> Path:
    return data_dir() / "owner.json"


def load_owner() -> dict:
    return read_json(owner_file(), {})


def owner_ids() -> list[int]:
    owner = load_owner()
    ids = owner.get("owner_ids") or []
    out = []
    for value in ids:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out


def is_allowlisted(user_id) -> bool:
    try:
        return int(user_id) in owner_ids()
    except (TypeError, ValueError):
        return False


def unknown_file() -> Path:
    return data_dir() / "unknown_senders.json"


def record_unknown(sender: dict, chat_id) -> None:
    uid = str(sender.get("id"))
    with file_lock(data_dir() / ".unknown.lock"):
        unknown = read_json(unknown_file(), {})
        entry = unknown.get(uid, {"count": 0, "first_seen": now_iso()})
        entry.update(
            {
                "user_id": sender.get("id"),
                "username": sender.get("username"),
                "first_name": sender.get("first_name"),
                "last_chat_id": chat_id,
                "last_seen": now_iso(),
            }
        )
        entry["count"] = entry.get("count", 0) + 1
        unknown[uid] = entry
        write_json_atomic(unknown_file(), unknown)


def approve_sender(user_id: int) -> None:
    with file_lock(data_dir() / ".owner.lock"):
        owner = load_owner()
        ids = owner_ids()
        if user_id not in ids:
            ids.append(user_id)
        owner["owner_ids"] = ids
        if not owner.get("owner_id"):
            owner["owner_id"] = user_id
        write_json_atomic(owner_file(), owner)
        unknown = read_json(unknown_file(), {})
        if str(user_id) in unknown:
            del unknown[str(user_id)]
            write_json_atomic(unknown_file(), unknown)


# --------------------------------------------------------------------------
# Offset / seen / poll status
# --------------------------------------------------------------------------

def load_offset() -> int | None:
    state = read_json(data_dir() / "offset.json", {})
    value = state.get("offset")
    return int(value) if value is not None else None


def save_offset(offset: int) -> None:
    write_json_atomic(data_dir() / "offset.json",
                      {"offset": offset, "updated_at": now_iso()})


def load_seen() -> dict:
    seen = read_json(data_dir() / "seen.json", {})
    return {"updates": list(seen.get("updates", [])),
            "messages": list(seen.get("messages", []))}


def save_seen(seen: dict) -> None:
    write_json_atomic(data_dir() / "seen.json", {
        "updates": seen["updates"][-SEEN_CAP:],
        "messages": seen["messages"][-SEEN_CAP:],
    })


def record_poll_status(ok: bool, error: str | None = None, auth_failed=False):
    path = data_dir() / "poll_status.json"
    status = read_json(path, {"consecutive_failures": 0})
    if ok:
        status.update({"last_ok_at": now_iso(), "consecutive_failures": 0,
                       "last_error": None, "auth_failed": False,
                       "failing_since": None})
    else:
        status["consecutive_failures"] = status.get("consecutive_failures", 0) + 1
        status["last_error"] = error
        status["last_error_at"] = now_iso()
        status["auth_failed"] = bool(auth_failed)
        if not status.get("failing_since"):
            status["failing_since"] = now_iso()
    write_json_atomic(path, status)
    return status


# --------------------------------------------------------------------------
# Inbound message normalization + media
# --------------------------------------------------------------------------

MEDIA_FIELDS = [
    ("photo", "photo"), ("document", "document"), ("video", "video"),
    ("voice", "voice"), ("audio", "audio"), ("animation", "animation"),
    ("video_note", "video_note"), ("sticker", "sticker"),
]


def extract_media(message: dict):
    """Return (kind, file_id, file_size, file_name) or (kind, None, ...)."""
    for field, kind in MEDIA_FIELDS:
        value = message.get(field)
        if not value:
            continue
        if field == "photo":  # list of sizes, largest last
            best = max(value, key=lambda p: p.get("file_size") or 0)
            return kind, best.get("file_id"), best.get("file_size"), None
        return kind, value.get("file_id"), value.get("file_size"), \
            value.get("file_name")
    return "text", None, None, None


def normalize_message(update: dict) -> dict | None:
    message = update.get("message")
    if not message:
        return None
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    kind, file_id, file_size, file_name = extract_media(message)
    entry = {
        "message_id": message.get("message_id"),
        "update_id": update.get("update_id"),
        "chat_id": chat.get("id"),
        "chat_type": chat.get("type"),
        "from_user_id": sender.get("id"),
        "from_username": sender.get("username"),
        "kind": kind,
        "text": message.get("text"),
        "caption": message.get("caption"),
        "date": message.get("date"),
        "received_at": now_iso(),
    }
    reply = message.get("reply_to_message")
    if reply:
        entry["reply_to_message_id"] = reply.get("message_id")
        entry["reply_to_text"] = reply.get("text") or reply.get("caption")
    if file_id:
        entry["media_file_id"] = file_id
        entry["media_file_size"] = file_size
        entry["media_file_name"] = file_name
        entry["media_status"] = "pending"
    return entry


def normalize_callback(update: dict) -> dict | None:
    """Inline-keyboard button tap -> queue entry (kind='callback').

    text carries the button's callback_data, which for this bridge is
    the option label itself, so the worker reads it like a typed reply.
    """
    query = update.get("callback_query")
    if not query:
        return None
    message = query.get("message") or {}
    chat = message.get("chat") or {}
    sender = query.get("from") or {}
    return {
        "message_id": f"cb-{query.get('id')}",
        "update_id": update.get("update_id"),
        "chat_id": chat.get("id"),
        "chat_type": chat.get("type"),
        "from_user_id": sender.get("id"),
        "from_username": sender.get("username"),
        "kind": "callback",
        "text": query.get("data"),
        "caption": None,
        "date": message.get("date"),
        "received_at": now_iso(),
        "callback_query_id": query.get("id"),
        "button_message_id": message.get("message_id"),
        "button_message_text": message.get("text"),
    }


def media_dest(entry: dict) -> Path:
    ext = ""
    name = entry.get("media_file_name") or ""
    if "." in name:
        ext = "." + name.rsplit(".", 1)[-1][:10]
    elif entry["kind"] == "photo":
        ext = ".jpg"
    elif entry["kind"] == "voice":
        ext = ".ogg"
    elif entry["kind"] in ("video", "video_note", "animation"):
        ext = ".mp4"
    elif entry["kind"] == "audio":
        ext = ".mp3"
    safe_chat = str(entry["chat_id"]).replace("-", "m")
    return data_dir() / "media" / f"{safe_chat}_{entry['message_id']}{ext}"


def fetch_entry_media(client: TelegramClient, entry: dict) -> None:
    """Download one entry's media in place; sets media_status/media_path."""
    if not entry.get("media_file_id"):
        return
    size = entry.get("media_file_size")
    if size and size > media_cap():
        entry["media_status"] = "failed"
        entry["media_error"] = f"too large: {size} > cap {media_cap()}"
        return
    dest = media_dest(entry)
    try:
        client.download_file(entry["media_file_id"], dest)
    except BridgeError as exc:
        entry["media_status"] = "failed"
        entry["media_error"] = str(exc)
        return
    entry["media_status"] = "ready"
    entry["media_path"] = str(dest)
    entry.pop("media_error", None)


# --------------------------------------------------------------------------
# Pending queue
# --------------------------------------------------------------------------

def read_queue(path: Path) -> dict:
    queue = read_json(path, {"messages": []})
    if not isinstance(queue, dict) or not isinstance(queue.get("messages"), list):
        raise BridgeError(f"CORRUPT_STATE: {path} has no messages list")
    return queue


def merge_into_queue(entries: list[dict]) -> int:
    """Append entries to the pending queue atomically; returns queue size."""
    path = pending_path()
    with file_lock(hook_state_dir() / ".telegram-queue.lock"):
        queue = read_queue(path) if path.exists() else {"messages": []}
        existing = {(m.get("update_id"), m.get("chat_id"), m.get("message_id"))
                    for m in queue["messages"]}
        for entry in entries:
            key = (entry.get("update_id"), entry.get("chat_id"),
                   entry.get("message_id"))
            if key not in existing:
                queue["messages"].append(entry)
                existing.add(key)
        write_json_atomic(path, queue)
        return len(queue["messages"])


# --------------------------------------------------------------------------
# Poll / bind / daemon
# --------------------------------------------------------------------------

def poll_once(client: TelegramClient, timeout=25, fetch_media=True) -> dict:
    """One getUpdates round. Offset commits only after queue write lands."""
    offset = load_offset()
    try:
        updates = client.get_updates(offset=offset, timeout=timeout)
    except TelegramError as exc:
        record_poll_status(False, str(exc), auth_failed=(exc.status == 401))
        raise
    except UncertainError as exc:
        record_poll_status(False, str(exc))
        raise

    seen = load_seen()
    seen_updates = set(seen["updates"])
    seen_messages = set(seen["messages"])
    entries, dropped, dupes = [], 0, 0
    max_update_id = None

    for update in sorted(updates, key=lambda u: u.get("update_id", 0)):
        uid = update.get("update_id")
        if uid is not None:
            max_update_id = uid if max_update_id is None else max(max_update_id, uid)
        if uid in seen_updates:
            dupes += 1
            continue
        entry = normalize_message(update) or normalize_callback(update)
        if entry is None:
            continue
        msg_key = f"{entry['chat_id']}:{entry['message_id']}"
        if msg_key in seen_messages:
            dupes += 1
            continue
        if not is_allowlisted(entry["from_user_id"]):
            source = update.get("message") or update.get("callback_query") or {}
            record_unknown(source.get("from") or {}, entry["chat_id"])
            dropped += 1
            seen_updates.add(uid)
            seen_messages.add(msg_key)
            continue
        if fetch_media and entry.get("media_file_id"):
            fetch_entry_media(client, entry)
        entries.append(entry)
        seen_updates.add(uid)
        seen_messages.add(msg_key)

    queue_size = merge_into_queue(entries) if entries else \
        (len(read_queue(pending_path())["messages"])
         if pending_path().exists() else 0)

    # Commit point: queue is on disk, now it is safe to advance the offset
    # and persist dedupe history. A crash before here re-delivers.
    seen["updates"] = sorted(seen_updates)
    seen["messages"] = sorted(seen_messages)
    save_seen(seen)
    if max_update_id is not None:
        save_offset(max_update_id + 1)
    record_poll_status(True)
    # Stop the button spinner now that taps are safely queued.
    for entry in entries:
        if entry.get("callback_query_id"):
            try:
                client.answer_callback_query(entry["callback_query_id"])
            except BridgeError:
                pass
    # Auto typing: light the indicator the moment a message lands, so
    # the owner sees activity while the worker wakes and composes.
    # Telegram expires it in ~5s; the worker refreshes while composing.
    for chat_id in {e["chat_id"] for e in entries if e.get("chat_id")}:
        try:
            client.send_chat_action(chat_id, "typing")
        except BridgeError:
            pass
    return {"received": len(updates), "queued": len(entries),
            "dropped_unknown": dropped, "dupes": dupes,
            "queue_size": queue_size,
            "offset": (max_update_id + 1) if max_update_id is not None else offset}


WELCOME_TEXT = (
    "绑定成功 ✅ 你现在是这个 Telegram 机器人的主人（Owner）。\n"
    "之后只有白名单里的账号发消息我才会回复，其他人会被直接忽略。\n"
    "现在就可以直接跟我说话了。"
)


def bind(client: TelegramClient, window_secs=BIND_WINDOW_SECS,
         poll_timeout=10) -> dict:
    """First private-chat sender inside the window becomes owner."""
    if owner_ids():
        return {"status": "ALREADY_BOUND", "owner_id": owner_ids()[0]}
    deadline = time.time() + window_secs
    offset = load_offset()
    print(f"BIND_WAITING:{window_secs}", flush=True)
    while time.time() < deadline:
        remaining = max(1, int(deadline - time.time()))
        updates = client.get_updates(offset=offset,
                                     timeout=min(poll_timeout, remaining))
        for update in sorted(updates, key=lambda u: u.get("update_id", 0)):
            offset = update["update_id"] + 1
            message = update.get("message") or {}
            chat = message.get("chat") or {}
            sender = message.get("from") or {}
            if chat.get("type") != "private" or not sender.get("id"):
                continue
            owner_id = int(sender["id"])
            write_json_atomic(owner_file(),
                              {"owner_id": owner_id, "owner_ids": [owner_id],
                               "bound_at": now_iso()})
            save_offset(offset)
            welcome_ok = True
            try:
                client.send_message(chat["id"], WELCOME_TEXT)
            except BridgeError:
                welcome_ok = False
            return {"status": "BIND_OK", "owner_id": owner_id,
                    "welcome_sent": welcome_ok}
        if offset is not None:
            save_offset(offset)
    return {"status": "BIND_TIMEOUT"}


def daemon(client: TelegramClient, timeout=25) -> int:
    backoff = 1
    print("telegram bridge daemon polling (Ctrl-C to stop)", flush=True)
    while True:
        try:
            result = poll_once(client, timeout=timeout)
            if result["queued"]:
                print(f"queued {result['queued']} message(s)", flush=True)
            backoff = 1
        except TelegramError as exc:
            if exc.status == 401:
                print("AUTH_FAILED: bot token rejected (401); stopping",
                      file=sys.stderr)
                return 2
            wait = exc.retry_after or backoff
            print(f"poll error: {exc}; retry in {wait}s", file=sys.stderr)
            time.sleep(wait)
            backoff = min(backoff * 2, 60)
        except UncertainError as exc:
            print(f"poll network error: {exc}; retry in {backoff}s",
                  file=sys.stderr)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
        except KeyboardInterrupt:
            return 0


# --------------------------------------------------------------------------
# Sending with idempotency ledger
# --------------------------------------------------------------------------

def ledger_path() -> Path:
    return data_dir() / "send_ledger.json"


def load_ledger() -> dict:
    ledger = read_json(ledger_path(), {})
    if not isinstance(ledger, dict):
        raise BridgeError("CORRUPT_STATE: send ledger is not an object")
    return ledger


def _audit(record: dict) -> None:
    path = data_dir() / "send_audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def split_text(text: str, limit=MAX_TEXT_LEN) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, rest = [], text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].rstrip("\n"))
        rest = rest[cut:].lstrip("\n")
    if rest:
        chunks.append(rest)
    return chunks


def _content_hash(kind: str, chat_id, payload: str) -> str:
    return hashlib.sha256(f"{kind}|{chat_id}|{payload}".encode()).hexdigest()


def send_with_ledger(client, kind, chat_id, payload_desc, do_send, key=None):
    """Run do_send() once per key. Returns (status, result).

    status: SENT / SEND_ALREADY_SENT. Raises BridgeError on definite
    failure (recorded, key burned) and UncertainError when the outcome
    is unknown (recorded as uncertain, never auto-retried).
    """
    key = key or uuid.uuid4().hex
    digest = _content_hash(kind, chat_id, payload_desc)
    with file_lock(data_dir() / ".ledger.lock"):
        ledger = load_ledger()
        existing = ledger.get(key)
        if existing:
            if existing.get("hash") != digest:
                raise BridgeError(
                    "KEY_BINDING_MISMATCH: --key already used for different "
                    "content; give each distinct message its own key")
            return "SEND_ALREADY_SENT", existing
        ledger[key] = {"status": "sending", "kind": kind, "chat_id": chat_id,
                       "hash": digest, "at": now_iso()}
        write_json_atomic(ledger_path(), ledger)
    try:
        result = do_send()
    except TelegramError as exc:
        _finish_ledger(key, "failed", str(exc))
        _audit({"key": key, "kind": kind, "chat_id": chat_id,
                "status": "failed", "error": str(exc), "at": now_iso()})
        raise
    except UncertainError as exc:
        _finish_ledger(key, "uncertain", str(exc))
        _audit({"key": key, "kind": kind, "chat_id": chat_id,
                "status": "uncertain", "error": str(exc), "at": now_iso()})
        raise
    _finish_ledger(key, "sent", None)
    _audit({"key": key, "kind": kind, "chat_id": chat_id,
            "status": "sent", "at": now_iso()})
    return "SENT", result


def _finish_ledger(key, status, error):
    with file_lock(data_dir() / ".ledger.lock"):
        ledger = load_ledger()
        if key in ledger:
            ledger[key]["status"] = status
            ledger[key]["finished_at"] = now_iso()
            if error:
                ledger[key]["error"] = error
            write_json_atomic(ledger_path(), ledger)


def send_text(client, chat_id, text, key=None, options=None):
    for label in options or []:
        if len(label.encode("utf-8")) > 64:
            raise BridgeError(
                "OPTION_TOO_LONG: inline button labels are callback_data, "
                "max 64 bytes; shorten the option")
    if not text or not text.strip():
        raise BridgeError("EMPTY_TEXT: refusing to send an empty message")
    if text.lstrip().startswith("--"):
        raise BridgeError("SUSPICIOUS_TEXT: message starts with '--'; "
                          "did the body placeholder '-' get dropped?")
    chunks = split_text(text)
    results = []
    for i, chunk in enumerate(chunks):
        chunk_key = key if len(chunks) == 1 else f"{key}#{i + 1}" if key else None
        chunk_options = options if i == len(chunks) - 1 else None
        status, result = send_with_ledger(
            client, "text", chat_id, chunk,
            lambda c=chunk, o=chunk_options: client.send_message(
                chat_id, c, options=o), key=chunk_key)
        results.append((status, result))
        if status == "SEND_ALREADY_SENT" and len(chunks) == 1:
            return status, result
    return "SENT", [r for _, r in results]


def send_media(client, kind, chat_id, path: Path, caption=None, key=None):
    if not path.is_file():
        raise BridgeError(f"NO_FILE: {path} does not exist")
    desc = f"{path.name}:{path.stat().st_size}:{caption or ''}"
    return send_with_ledger(
        client, kind, chat_id, desc,
        lambda: client.send_media(kind, chat_id, path, caption), key=key)


# --------------------------------------------------------------------------
# fetch-media / health / stats / chatlog
# --------------------------------------------------------------------------

def fetch_media(client) -> dict:
    patched = 0
    for path in (pending_path(), processing_path()):
        if not path.exists():
            continue
        with file_lock(hook_state_dir() / ".telegram-queue.lock"):
            queue = read_queue(path)
            changed = False
            for entry in queue["messages"]:
                if entry.get("media_file_id") and \
                        entry.get("media_status") in ("pending", "failed"):
                    fetch_entry_media(client, entry)
                    changed = True
                    patched += 1
            if changed:
                write_json_atomic(path, queue)
    return {"patched": patched}


def health(client=None, offline=False) -> tuple[dict, int]:
    report = {"bound": bool(owner_ids()), "owner_count": len(owner_ids())}
    code = 0
    if vault_credential():
        report["token"] = "vault"
    else:
        try:
            load_token()
            report["token"] = "present"
        except BridgeError:
            report["token"] = "missing"
            code = 2
    if not report["bound"]:
        report["warning"] = "not bound yet; run: telegram.py bind"
        code = max(code, 1)
    report["offset"] = load_offset()
    report["queue_size"] = len(read_queue(pending_path())["messages"]) \
        if pending_path().exists() else 0
    status = read_json(data_dir() / "poll_status.json", {})
    report["poll"] = status
    if status.get("auth_failed"):
        code = 2
    elif status.get("consecutive_failures", 0) >= 3:
        code = max(code, 1)
    try:
        report["ledger_entries"] = len(load_ledger())
    except BridgeError as exc:
        report["ledger_error"] = str(exc)
        code = 2
    if not offline and client is not None and report["token"] in ("present", "vault"):
        try:
            me = client.get_me()
            report["bot"] = {"id": me.get("id"), "username": me.get("username")}
        except TelegramError as exc:
            report["bot_error"] = str(exc)
            code = 2 if exc.status == 401 else max(code, 1)
        except UncertainError as exc:
            report["bot_error"] = str(exc)
            code = max(code, 1)
    report["verdict"] = {0: "OK", 1: "WARN", 2: "BAD"}[code]
    return report, code


def stats() -> dict:
    return {
        "bound": bool(owner_ids()),
        "owner_count": len(owner_ids()),
        "unknown_senders": len(read_json(unknown_file(), {})),
        "offset": load_offset(),
        "queue_size": len(read_queue(pending_path())["messages"])
        if pending_path().exists() else 0,
        "ledger_entries": len(load_ledger()),
        "poll": read_json(data_dir() / "poll_status.json", {}),
    }


def append_chatlog(text: str) -> None:
    path = data_dir() / "chatlog.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(data_dir() / ".chatlog.lock"):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text if text.endswith("\n") else text + "\n")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _read_stdin_text(arg: str) -> str:
    if arg == "-":
        return sys.stdin.read()
    return arg


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="telegram.py",
                                description="Telegram <-> Muse bridge")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("bind", help="bind owner (10-minute window)")
    b.add_argument("--window", type=int, default=BIND_WINDOW_SECS)
    b.add_argument("--delete-webhook", action="store_true")

    po = sub.add_parser("poll", help="one getUpdates round")
    po.add_argument("--timeout", type=int, default=25)
    po.add_argument("--delete-webhook", action="store_true")
    po.add_argument("--no-fetch-media", action="store_true")

    d = sub.add_parser("daemon", help="loop poll forever")
    d.add_argument("--timeout", type=int, default=25)
    d.add_argument("--delete-webhook", action="store_true")

    s = sub.add_parser("send", help="send text (body via stdin with '-')")
    s.add_argument("chat_id", type=int)
    s.add_argument("text")
    s.add_argument("--key")
    s.add_argument("--option", action="append", default=[],
                   help="inline button label (repeatable); tap comes back "
                        "as a kind=callback queue entry")

    for name, kind in (("send-photo", "photo"), ("send-file", "document"),
                       ("send-video", "video")):
        m = sub.add_parser(name, help=f"send a {kind}")
        m.add_argument("chat_id", type=int)
        m.add_argument("path")
        m.add_argument("--caption")
        m.add_argument("--key")

    t = sub.add_parser("typing", help="typing indicator start|stop")
    t.add_argument("chat_id", type=int)
    t.add_argument("action", choices=["start", "stop"])

    pr = sub.add_parser("proactive", help="push text to the owner (stdin)")
    pr.add_argument("text", nargs="?", default="-")
    pr.add_argument("--key")
    pr.add_argument("--option", action="append", default=[],
                   help="inline button label (repeatable)")

    sub.add_parser("fetch-media", help="download pending media in queue")
    h = sub.add_parser("health", help="self-check (exit 0/1/2)")
    h.add_argument("--offline", action="store_true")

    a = sub.add_parser("approve", help="allowlist a sender (main chat only)")
    a.add_argument("user_id", type=int)
    sub.add_parser("unknown", help="list pending unknown senders")
    sub.add_parser("append-chatlog", help="append stdin text to chatlog.md")
    sub.add_parser("stats", help="local snapshot, no network")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "stats":
            print(json.dumps(stats(), ensure_ascii=False, indent=1))
            return 0
        if args.cmd == "unknown":
            unknown = read_json(unknown_file(), {})
            print(json.dumps(list(unknown.values()), ensure_ascii=False, indent=1))
            return 0
        if args.cmd == "approve":
            approve_sender(args.user_id)
            print(f"APPROVED:{args.user_id}")
            return 0
        if args.cmd == "append-chatlog":
            append_chatlog(sys.stdin.read())
            print("CHATLOG_APPENDED")
            return 0
        if args.cmd == "health":
            client = None
            if not args.offline:
                try:
                    client = make_client()
                except BridgeError:
                    client = None
            report, code = health(client, offline=args.offline)
            print(json.dumps(report, ensure_ascii=False, indent=1))
            return code

        client = make_client()
        if getattr(args, "delete_webhook", False):
            client.delete_webhook()

        if args.cmd == "bind":
            result = bind(client, window_secs=args.window)
            print(f"{result['status']}" +
                  (f":{result['owner_id']}" if result.get("owner_id") else ""))
            return 0 if result["status"] in ("BIND_OK", "ALREADY_BOUND") else 3
        if args.cmd == "poll":
            result = poll_once(client, timeout=args.timeout,
                               fetch_media=not args.no_fetch_media)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.cmd == "daemon":
            return daemon(client, timeout=args.timeout)
        if args.cmd == "send":
            status, _ = send_text(client, args.chat_id,
                                  _read_stdin_text(args.text), key=args.key,
                                  options=args.option or None)
            print(status)
            return 0
        if args.cmd in ("send-photo", "send-file", "send-video"):
            kind = {"send-photo": "photo", "send-file": "document",
                    "send-video": "video"}[args.cmd]
            status, _ = send_media(client, kind, args.chat_id,
                                   Path(args.path), args.caption, key=args.key)
            print(status)
            return 0
        if args.cmd == "typing":
            if args.action == "start":
                client.send_chat_action(args.chat_id, "typing")
                print("TYPING_STARTED")
            else:
                # Telegram has no stop action; the indicator expires in ~5s.
                print("TYPING_STOP_NOOP")
            return 0
        if args.cmd == "proactive":
            ids = owner_ids()
            if not ids:
                raise BridgeError("NOT_BOUND: run bind first")
            status, _ = send_text(client, load_owner().get("owner_id", ids[0]),
                                  _read_stdin_text(args.text), key=args.key,
                                  options=args.option or None)
            print(status)
            return 0
        if args.cmd == "fetch-media":
            print(json.dumps(fetch_media(client), ensure_ascii=False))
            return 0
    except UncertainError as exc:
        print(f"SEND_UNCERTAIN: {exc}", file=sys.stderr)
        return 4
    except BridgeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
