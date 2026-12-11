"""Private, short-lived files owned by one web-chat tab."""

from __future__ import annotations

import base64
import binascii
import fcntl
import json
import mimetypes
import os
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from flask import current_app
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename

from .extensions import db
from .models import ChatHistory, User

_ARTIFACT_TOKEN_SALT = "mcprack-chat-artifact"
_MAX_FILENAME = 200


class ChatArtifactError(ValueError):
    pass


def validate_chat_id(value):
    if not isinstance(value, str) or len(value) != 36:
        raise ChatArtifactError("a valid chat_id is required")
    try:
        parsed = str(uuid.UUID(value))
    except ValueError as exc:
        raise ChatArtifactError("a valid chat_id is required") from exc
    return parsed


def validate_artifact_id(value):
    return validate_chat_id(value)


def root_dir():
    configured = current_app.config.get("CHAT_ARTIFACT_DIR")
    if configured:
        root = Path(configured)
    else:
        runtime = Path("/run/mcprack")
        root = (
            runtime / "chat-artifacts"
            if runtime.is_dir() and os.access(runtime, os.W_OK)
            else Path("/var/lib/mcprack/chat-artifacts")
        )
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def chat_dir(user_id, chat_id, create=False):
    chat_id = validate_chat_id(chat_id)
    path = root_dir() / f"u{int(user_id)}" / chat_id
    if create:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        os.chmod(path, 0o700)
    return path


def _safe_name(name):
    name = secure_filename(str(name or ""))[:_MAX_FILENAME]
    if not name:
        raise ChatArtifactError("the uploaded file needs a filename")
    return name


def _metadata_path(path):
    return path.with_suffix(path.suffix + ".json")


def _write_bytes(user_id, chat_id, name, mime_type, data, source):
    limit = int(current_app.config.get("CHAT_ARTIFACT_MAX_BYTES", 16 * 1024 * 1024))
    if not data:
        raise ChatArtifactError("the file is empty")
    if len(data) > limit:
        raise ChatArtifactError(f"the file is larger than {limit} bytes")
    mime_type = (mime_type or mimetypes.guess_type(name)[0] or "application/octet-stream")[:100]
    if "/" not in mime_type or "\n" in mime_type or "\r" in mime_type:
        mime_type = "application/octet-stream"
    directory = chat_dir(user_id, chat_id, create=True)
    lock_path = directory.parent / ".quota.lock"
    with lock_path.open("a+b") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if storage_usage(user_id) + len(data) > quota_bytes(user_id):
            raise ChatArtifactError("chat artifact quota exceeded")
        artifact_id = str(uuid.uuid4())
        path = directory / artifact_id
        metadata = {
            "id": artifact_id,
            "name": _safe_name(name),
            "mime_type": mime_type,
            "size": len(data),
            "source": source,
            "created_at": int(time.time()),
        }
        temp = directory / f".{artifact_id}.tmp"
        temp.write_bytes(data)
        os.chmod(temp, 0o600)
        temp.replace(path)
        _metadata_path(path).write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
        os.chmod(_metadata_path(path), 0o600)
    cleanup_expired()
    return metadata


def quota_bytes(user_id):
    user = db.session.get(User, int(user_id))
    if user is not None and user.chat_artifact_quota_mb is not None:
        return max(0, int(user.chat_artifact_quota_mb) * 1024 * 1024)
    return max(0, int(current_app.config.get("CHAT_ARTIFACT_DEFAULT_QUOTA_BYTES", 0)))


def storage_usage(user_id):
    parent = root_dir() / f"u{int(user_id)}"
    if not parent.is_dir():
        return 0
    return sum(path.stat().st_size for path in parent.glob("*/*") if path.is_file() and not path.name.endswith(".json"))


def storage_overview():
    """Per-user chat history and file storage for the administrator page and
    API. Conversation content is never included - only counts and sizes."""
    from sqlalchemy import func

    counts = dict(
        db.session.query(ChatHistory.user_id, func.count(ChatHistory.id))
        .group_by(ChatHistory.user_id)
        .all()
    )
    last_seen = dict(
        db.session.query(ChatHistory.user_id, func.max(ChatHistory.updated_at))
        .group_by(ChatHistory.user_id)
        .all()
    )
    root = root_dir()
    default_quota = int(current_app.config.get("CHAT_ARTIFACT_DEFAULT_QUOTA_BYTES", 0))
    rows = []
    for user in User.query.order_by(User.username).all():
        has_files = (root / f"u{int(user.id)}").is_dir()
        if not counts.get(user.id) and not has_files:
            continue
        quota = (
            max(0, int(user.chat_artifact_quota_mb)) * 1024 * 1024
            if user.chat_artifact_quota_mb is not None
            else default_quota
        )
        rows.append({
            "user": user,
            "user_id": user.id,
            "username": user.username,
            "chat_count": int(counts.get(user.id, 0)),
            "usage_bytes": storage_usage(user.id),
            "quota_bytes": quota,
            "retention_days": user.chat_history_retention_days,
            "last_activity": last_seen.get(user.id),
        })
    rows.sort(key=lambda row: row["usage_bytes"], reverse=True)
    return rows


def from_upload(user_id, chat_id, uploaded: FileStorage):
    limit = int(current_app.config.get("CHAT_ARTIFACT_MAX_BYTES", 16 * 1024 * 1024))
    data = uploaded.stream.read(limit + 1)
    return _write_bytes(
        user_id,
        chat_id,
        uploaded.filename,
        uploaded.mimetype,
        data,
        "user",
    )


def from_base64(user_id, chat_id, name, mime_type, encoded):
    if not isinstance(encoded, str):
        raise ChatArtifactError("artifact data is not base64 text")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ChatArtifactError("artifact data is not valid base64") from exc
    return _write_bytes(user_id, chat_id, name, mime_type, data, "mcp")


def from_text(user_id, chat_id, name, mime_type, text, source="agent"):
    """A file the chat itself creates (an LLM tool writing its output)."""
    if not isinstance(text, str):
        raise ChatArtifactError("file content must be text")
    return _write_bytes(
        user_id,
        chat_id,
        name,
        mime_type or "text/plain",
        text.encode("utf-8"),
        source,
    )


_TEXT_MIME_TYPES = {
    "application/json",
    "application/xml",
    "application/yaml",
    "application/x-yaml",
    "application/toml",
    "application/csv",
    "application/sql",
    "application/javascript",
    "application/x-javascript",
    "application/x-ndjson",
    "application/x-sh",
    "application/x-httpd-php",
    # SVG is XML text: the model reads and writes it as text, and a browser
    # must never run it from our origin (see _inline_safe in chat.py).
    "image/svg+xml",
}
_TEXT_MIME_SUFFIXES = ("+json", "+xml", "+yaml")


def is_text(mime_type):
    """Can this artifact be put into a prompt as text?"""
    mime = str(mime_type or "").split(";", 1)[0].strip().lower()
    return (
        mime.startswith("text/")
        or mime in _TEXT_MIME_TYPES
        or mime.endswith(_TEXT_MIME_SUFFIXES)
    )


def read_bytes(user_id, chat_id, artifact_id, limit):
    """(metadata, at most `limit` bytes) of a file the caller owns."""
    item, path = metadata(user_id, chat_id, artifact_id)
    limit = max(0, int(limit))
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    return item, data


def inline_text(user_id, chat_id, artifact_id, limit):
    """(metadata, text, truncated) for a text-like artifact, or (metadata,
    None, False) for binary content the prompt cannot carry."""
    item, data = read_bytes(user_id, chat_id, artifact_id, limit)
    if not is_text(item["mime_type"]):
        return item, None, False
    limit = max(0, int(limit))
    truncated = len(data) > limit
    return item, data[:limit].decode("utf-8", "replace"), truncated


def image_data_url(user_id, chat_id, artifact_id, limit):
    """(metadata, data URL) for an image small enough to send to a vision
    model, or (metadata, None)."""
    item, data = read_bytes(user_id, chat_id, artifact_id, limit)
    if not str(item["mime_type"]).startswith("image/") or len(data) > int(limit):
        return item, None
    encoded = base64.b64encode(data[: int(limit)]).decode("ascii")
    return item, f"data:{item['mime_type']};base64,{encoded}"


def metadata(user_id, chat_id, artifact_id):
    artifact_id = validate_artifact_id(artifact_id)
    path = chat_dir(user_id, chat_id) / artifact_id
    try:
        data = json.loads(_metadata_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ChatArtifactError("artifact not found") from exc
    if data.get("id") != artifact_id:
        raise ChatArtifactError("artifact metadata is invalid")
    saved = ChatHistory.query.filter_by(
        user_id=int(user_id), chat_id=validate_chat_id(chat_id)
    ).first() is not None
    if not saved and time.time() - int(data.get("created_at", 0)) > int(
        current_app.config.get("CHAT_ARTIFACT_TTL_SECONDS", 24 * 60 * 60)
    ):
        path.unlink(missing_ok=True)
        _metadata_path(path).unlink(missing_ok=True)
        raise ChatArtifactError("artifact not found")
    return data, path


def list_for_chat(user_id, chat_id):
    directory = chat_dir(user_id, chat_id)
    if not directory.is_dir():
        return []
    found = []
    for path in directory.glob("*.json"):
        if not path.name.endswith(".json"):
            continue
        artifact_id = path.name[:-5]
        try:
            item, _file = metadata(user_id, chat_id, artifact_id)
            found.append(item)
        except ChatArtifactError:
            continue
    return sorted(found, key=lambda item: item["created_at"])


def remove(user_id, chat_id, artifact_id):
    _item, path = metadata(user_id, chat_id, artifact_id)
    path.unlink(missing_ok=True)
    _metadata_path(path).unlink(missing_ok=True)


def remove_chat(user_id, chat_id):
    path = chat_dir(user_id, chat_id)
    if path.is_dir():
        shutil.rmtree(path)


def cleanup_expired():
    """Remove expired artifacts of chats that are not saved. Returns the
    number of bytes freed."""
    ttl = int(current_app.config.get("CHAT_ARTIFACT_TTL_SECONDS", 24 * 60 * 60))
    cutoff = time.time() - ttl
    root = root_dir()
    freed = 0
    saved = {
        (row.user_id, row.chat_id)
        for row in ChatHistory.query.with_entities(
            ChatHistory.user_id, ChatHistory.chat_id
        ).all()
    }
    for path in root.glob("u*/*/*.json"):
        try:
            created = int(json.loads(path.read_text(encoding="utf-8")).get("created_at", 0))
        except (OSError, ValueError):
            continue
        try:
            user_id = int(path.parts[-3][1:])
            chat_id = path.parts[-2]
        except (IndexError, ValueError):
            continue
        if created < cutoff and (user_id, chat_id) not in saved:
            content = path.with_name(path.name[:-5])
            try:
                freed += content.stat().st_size
            except OSError:
                pass
            content.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
    for chat in root.glob("u*/*"):
        if chat.is_dir():
            try:
                chat.rmdir()
            except OSError:
                pass
    return freed


def backend_reference(user_id, chat_id, artifact_id, base_url):
    from .catalog import _signing_keys

    payload = {
        "u": int(user_id),
        "c": validate_chat_id(chat_id),
        "a": validate_artifact_id(artifact_id),
    }
    serializer = URLSafeTimedSerializer(_signing_keys(), salt=_ARTIFACT_TOKEN_SALT)
    token = serializer.dumps(payload)
    parsed = urlsplit(base_url)
    return f"{parsed.scheme}://{parsed.netloc}/chat/artifacts/backend/{token}"


def parse_backend_reference(token):
    from .catalog import _signing_keys

    serializer = URLSafeTimedSerializer(_signing_keys(), salt=_ARTIFACT_TOKEN_SALT)
    max_age = int(current_app.config.get("CHAT_ARTIFACT_BACKEND_TOKEN_TTL", 300))
    try:
        payload = serializer.loads(token, max_age=max_age)
        return int(payload["u"]), validate_chat_id(payload["c"]), validate_artifact_id(payload["a"])
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError) as exc:
        raise ChatArtifactError("invalid or expired artifact reference") from exc
