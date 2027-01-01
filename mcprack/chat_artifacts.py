"""Private files owned by one web-chat tab.

Layout under the root directory::

    u<user>/<chat>/<file name>           the files, under their real names
    .meta/u<user>/<chat>/<id>.json       what the chat knows about each file

`u<user>` is handed to agents as their filesystem root (the
``{MCPRACK_CHAT_FILES}`` macro), so anything in there may be created, changed
or removed behind our back: metadata lives outside their reach and
:func:`sync_chat` reconciles the two.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import fcntl
import filecmp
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
# more new files than this from one call is a checkout or an archive, not output
_MAX_ADOPTED = 20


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
    # Not under /run: that is a tmpfs cleared on every restart of the service,
    # which would lose the files of saved chats.
    root = Path(configured or "/var/lib/mcprack/chat-artifacts")
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    _migrate_legacy(root)
    return root


def _private_dir(path):
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    os.chmod(path, 0o700)
    return path


def user_dir(user_id, create=False):
    """Everything agents working for this user may see."""
    path = root_dir() / f"u{int(user_id)}"
    if create:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    return path


def _meta_dir(user_id, chat_id=None):
    path = root_dir() / ".meta" / f"u{int(user_id)}"
    return path / chat_id if chat_id else path


def chat_dir(user_id, chat_id, create=False):
    chat_id = validate_chat_id(chat_id)
    path = user_dir(user_id) / chat_id
    if create:
        # an agent may have put a link here, to have us write somewhere else
        if path.is_symlink():
            raise ChatArtifactError("the chat folder is a symbolic link; delete it")
        _private_dir(path)
        _private_dir(_meta_dir(user_id, chat_id))
    return path


@contextlib.contextmanager
def _locked(user_id):
    lock_path = _private_dir(_meta_dir(user_id)) / ".quota.lock"
    with lock_path.open("a+b") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def _safe_name(name):
    name = secure_filename(str(name or ""))[:_MAX_FILENAME]
    if not name:
        raise ChatArtifactError("the uploaded file needs a filename")
    return name


def _free_name(directory, name):
    stem, suffix = os.path.splitext(name)
    candidate, number = name, 1
    while os.path.lexists(directory / candidate):
        number += 1
        candidate = f"{stem} ({number}){suffix}"
    return candidate


def _clean_mime(mime_type, name):
    mime_type = (mime_type or mimetypes.guess_type(name)[0] or "application/octet-stream")[:100]
    if "/" not in mime_type or "\n" in mime_type or "\r" in mime_type:
        mime_type = "application/octet-stream"
    return mime_type


def _save_metadata(user_id, chat_id, item):
    _write_record(_meta_dir(user_id, chat_id), item)


def _write_record(meta, item):
    path = _private_dir(meta) / f"{item['id']}.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")
    os.chmod(temp, 0o600)
    temp.replace(path)


def _load_metadata(path):
    try:
        item = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(item, dict) or item.get("id") != path.stem or not isinstance(item.get("path"), str):
        return None
    if not all(type(item.get(key, 0)) is int for key in ("created_at", "updated_at")):
        return None
    return item


def _content_path(user_id, chat_id, item):
    """The file a metadata record points at, or None when it is gone or would
    lead out of the chat's folder."""
    directory = user_dir(user_id) / chat_id
    path = directory / item["path"]
    try:
        if path.is_symlink() or directory.is_symlink() or not path.is_file():
            return None
        if not path.resolve().is_relative_to(directory.resolve()):
            return None
    except OSError:
        return None
    return path


def _walk_files(directory):
    """All regular files below `directory`, hidden ones included (they take
    space too); no symlinks."""
    for current, _folders, files in os.walk(directory):
        for name in files:
            path = Path(current) / name
            if not path.is_symlink() and path.is_file():
                yield path


def _display_name(name):
    """A name agents chose, made safe to show and to put into a prompt."""
    return "".join(ch if ch.isprintable() else "_" for ch in name)[:_MAX_FILENAME]


def _migrate_legacy(root):
    """Convert chats stored by mcprack < 1.14 (`<id>` next to `<id>.json`).

    Runs once, before any folder is handed to an agent: a `<id>.json` that
    appears there later is an ordinary file and is never trusted."""
    marker = root / ".meta" / ".migrated"
    if marker.exists():
        return
    _private_dir(marker.parent)
    with (marker.parent / ".migrate.lock").open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if marker.exists():
            return
        for directory in sorted(root.glob("u*/*")):
            user = directory.parent.name[1:]
            if (user.isdigit() and _is_chat_id(directory.name)
                    and not directory.parent.is_symlink() and not directory.is_symlink()):
                _migrate_chat(directory, marker.parent / f"u{user}" / directory.name)
        marker.touch(mode=0o600)


def _migrate_chat(directory, meta):
    for sidecar in sorted(directory.glob("*.json")):
        content = sidecar.with_suffix("")
        try:
            old = json.loads(sidecar.read_text(encoding="utf-8"))
            artifact_id = validate_artifact_id(content.name)
            if old["id"] != artifact_id or content.is_symlink() or not content.is_file():
                continue
            name = _free_name(directory, _safe_name(old["name"]))
            stat = content.stat()
            item = {
                "id": artifact_id,
                "name": name,
                "path": name,
                "mime_type": _clean_mime(str(old.get("mime_type") or ""), name),
                "size": stat.st_size,
                "source": old["source"] if old.get("source") in ("user", "mcp", "agent") else "agent",
                "created_at": min(int(old["created_at"]), int(time.time())),
                "mtime_ns": stat.st_mtime_ns,
            }
            content.rename(directory / name)
            _write_record(meta, item)
            sidecar.unlink()
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            continue


def sync_chat(user_id, chat_id):
    """Bring the metadata in line with the files an agent wrote, changed or
    removed. Returns the records of the new and the changed files."""
    chat_id = validate_chat_id(chat_id)
    directory = chat_dir(user_id, chat_id)
    meta = _meta_dir(user_id, chat_id)
    if not directory.is_dir() and not meta.is_dir():
        return []
    changed = []
    with _locked(user_id):
        known = {}
        for record in meta.glob("*.json"):
            item = _load_metadata(record)
            if item is None or item["path"] in known or _content_path(user_id, chat_id, item) is None:
                record.unlink(missing_ok=True)
                continue
            known[item["path"]] = item
        if directory.is_dir() and not directory.is_symlink():
            for path in _walk_files(directory):
                relative = path.relative_to(directory).as_posix()
                if any(part.startswith(".") for part in relative.split("/")):
                    continue  # counted and expired, but not offered in the chat
                try:
                    relative.encode("utf-8")
                    stat = path.stat()
                except (UnicodeError, OSError):
                    continue
                item = known.get(relative)
                if item is None:
                    item = {
                        "id": str(uuid.uuid4()),
                        "name": _display_name(path.name),
                        "path": relative,
                        "mime_type": _clean_mime(None, path.name),
                        "size": stat.st_size,
                        "source": "agent",
                        # when the chat got it: a copy may keep an old mtime,
                        # which must not make it expire at once
                        "created_at": int(time.time()),
                        "mtime_ns": stat.st_mtime_ns,
                    }
                elif (item.get("size"), item.get("mtime_ns")) != (stat.st_size, stat.st_mtime_ns):
                    item.update(size=stat.st_size, mtime_ns=stat.st_mtime_ns, updated_at=int(stat.st_mtime))
                else:
                    continue
                _save_metadata(user_id, chat_id, item)
                changed.append(item)
    return sorted(changed, key=lambda item: item["path"])


def _signature(stat):
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _scan(user_id, chat_id):
    """({path: signature} of the visible files outside every chat folder,
    [signature] of the files of this chat)."""
    parent = user_dir(user_id)
    outside, inside = {}, []
    for path in _walk_files(parent):
        parts = path.relative_to(parent).parts
        in_chat = len(parts) > 1 and _is_chat_id(parts[0])
        if (in_chat and parts[0] != chat_id) or (not in_chat and any(p.startswith(".") for p in parts)):
            continue
        with contextlib.suppress(OSError):
            if in_chat:
                inside.append(_signature(path.stat()))
            else:
                outside[path] = _signature(path.stat())
    return outside, inside


def file_snapshot(user_id, chat_id):
    """What the user's files look like before a tool call, for adopt_new():
    (size, mtime) of each, which a rename and most copies keep."""
    outside, inside = _scan(user_id, validate_chat_id(chat_id))
    return {signature[1:] for signature in [*outside.values(), *inside]}


def adopt_new(user_id, chat_id, before):
    """Hard link into the chat's folder what a call wrote outside every chat
    folder, so the chat offers it and a saved chat keeps it. The original
    stays where the server expects it. Renamed and copied files are not new."""
    chat_id = validate_chat_id(chat_id)
    directory = chat_dir(user_id, chat_id, create=True)
    with _locked(user_id):
        outside, inside = _scan(user_id, chat_id)
        linked = {signature[0] for signature in inside}
        new = sorted(path for path, signature in outside.items() if signature[1:] not in before)
        # a generator's <name>.json next to <name>.ogg describes it, no more
        media = {
            path.with_suffix("") for path in new
            if _clean_mime(None, path.name).split("/")[0] in ("audio", "video", "image")
        }
        new = [
            path for path in new
            if outside[path][0] not in linked
            and not (path.suffix == ".json" and path.with_suffix("") in media)
        ]
        for path in new[:_MAX_ADOPTED]:
            try:
                name = _free_name(directory, _display_name(path.name))
                os.link(path, directory / name, follow_symlinks=False)
            except (OSError, UnicodeError) as exc:
                current_app.logger.warning("chat file not adopted: %s", exc)


def same_content(user_id, chat_id, first, second):
    """Do two records of this chat hold the same bytes?"""
    if first.get("size") != second.get("size"):
        return False
    paths = [_content_path(user_id, chat_id, item) for item in (first, second)]
    if None in paths:
        return False
    return filecmp.cmp(*paths, shallow=False)


def _write_bytes(user_id, chat_id, name, mime_type, data, source):
    limit = int(current_app.config.get("CHAT_ARTIFACT_MAX_BYTES", 16 * 1024 * 1024))
    if not data:
        raise ChatArtifactError("the file is empty")
    if len(data) > limit:
        raise ChatArtifactError(f"the file is larger than {limit} bytes")
    name = _safe_name(name)
    chat_id = validate_chat_id(chat_id)
    directory = chat_dir(user_id, chat_id, create=True)
    with _locked(user_id):
        if storage_usage(user_id) + len(data) > quota_bytes(user_id):
            raise ChatArtifactError("chat artifact quota exceeded")
        artifact_id = str(uuid.uuid4())
        temp = directory / f".{artifact_id}.tmp"
        temp.write_bytes(data)
        os.chmod(temp, 0o600)
        name = _free_name(directory, name)
        path = temp.replace(directory / name)
        item = {
            "id": artifact_id,
            "name": name,
            "path": name,
            "mime_type": _clean_mime(mime_type, name),
            "size": len(data),
            "source": source,
            "created_at": int(time.time()),
            "mtime_ns": path.stat().st_mtime_ns,
        }
        _save_metadata(user_id, chat_id, item)
    cleanup_expired()
    return item


def quota_bytes(user_id):
    user = db.session.get(User, int(user_id))
    if user is not None and user.chat_artifact_quota_mb is not None:
        return max(0, int(user.chat_artifact_quota_mb) * 1024 * 1024)
    return max(0, int(current_app.config.get("CHAT_ARTIFACT_DEFAULT_QUOTA_BYTES", 0)))


def storage_usage(user_id):
    parent = user_dir(user_id)
    if not parent.is_dir():
        return 0
    sizes = {}  # by inode: an adopted file has two names
    for path in _walk_files(parent):
        with contextlib.suppress(OSError):  # removed while we were counting
            stat = path.stat()
            sizes[stat.st_dev, stat.st_ino] = stat.st_size
    return sum(sizes.values())


def _is_chat_id(value):
    try:
        return validate_chat_id(value) == value
    except ChatArtifactError:
        return False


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
    default_quota = int(current_app.config.get("CHAT_ARTIFACT_DEFAULT_QUOTA_BYTES", 0))
    rows = []
    for user in User.query.order_by(User.username).all():
        usage = storage_usage(user.id)
        if not counts.get(user.id) and not usage:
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
            "usage_bytes": usage,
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


def _ttl():
    return int(current_app.config.get("CHAT_ARTIFACT_TTL_SECONDS", 24 * 60 * 60))


def ttl_hours():
    return max(1, _ttl() // 3600)


def _last_change(item):
    return max(int(item.get("created_at", 0)), int(item.get("updated_at", 0)))


def metadata(user_id, chat_id, artifact_id):
    artifact_id = validate_artifact_id(artifact_id)
    chat_id = validate_chat_id(chat_id)
    chat_dir(user_id, chat_id)
    record = _meta_dir(user_id, chat_id) / f"{artifact_id}.json"
    item = _load_metadata(record)
    path = _content_path(user_id, chat_id, item) if item else None
    if path is None:
        raise ChatArtifactError("artifact not found")
    saved = ChatHistory.query.filter_by(
        user_id=int(user_id), chat_id=chat_id
    ).first() is not None
    if not saved and time.time() - _last_change(item) > _ttl():
        path.unlink(missing_ok=True)
        record.unlink(missing_ok=True)
        raise ChatArtifactError("artifact not found")
    return item, path


def list_for_chat(user_id, chat_id):
    chat_id = validate_chat_id(chat_id)
    sync_chat(user_id, chat_id)
    found = []
    for record in _meta_dir(user_id, chat_id).glob("*.json"):
        try:
            item, _file = metadata(user_id, chat_id, record.stem)
            found.append(item)
        except ChatArtifactError:
            continue
    return sorted(found, key=lambda item: (item["created_at"], item["name"]))


def remove(user_id, chat_id, artifact_id):
    item, path = metadata(user_id, chat_id, artifact_id)
    path.unlink(missing_ok=True)
    (_meta_dir(user_id, validate_chat_id(chat_id)) / f"{item['id']}.json").unlink(missing_ok=True)


def remove_chat(user_id, chat_id):
    chat_id = validate_chat_id(chat_id)
    for path in (user_dir(user_id) / chat_id, _meta_dir(user_id, chat_id)):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)


def remove_user(user_id):
    """Drop every file of an account that is being deleted: its id may be
    given to somebody else."""
    for path in (user_dir(user_id), _meta_dir(user_id)):
        if path.is_dir():
            shutil.rmtree(path)


def cleanup_expired():
    """Remove expired files of chats that are not saved, including files
    agents left outside any chat folder. Returns the number of bytes freed."""
    cutoff = time.time() - _ttl()
    freed = 0
    saved = {
        (row.user_id, row.chat_id)
        for row in ChatHistory.query.with_entities(
            ChatHistory.user_id, ChatHistory.chat_id
        ).all()
    }
    for parent in root_dir().glob("u*"):
        try:
            user_id = int(parent.name[1:])
        except ValueError:
            continue
        records = {}
        for record in _meta_dir(user_id).glob("*/*.json"):
            item = _load_metadata(record)
            if item is not None:
                records[(record.parent.name, item["path"])] = (record, item)
        for path in list(_walk_files(parent)):
            parts = path.relative_to(parent).parts
            chat_id = parts[0] if len(parts) > 1 else None
            if (user_id, chat_id) in saved:
                continue
            record, item = records.get((chat_id, "/".join(parts[1:])), (None, None))
            try:
                stat = path.stat()
                changed = _last_change(item) if item else stat.st_mtime
                if changed >= cutoff:
                    continue
                path.unlink()
            except OSError:
                continue
            if stat.st_nlink == 1:
                freed += stat.st_size
            if record is not None:
                record.unlink(missing_ok=True)
        # empty folders go; u<user> stays, a running server has it as its root
        for base in (parent, _meta_dir(user_id)):
            for current, _folders, _files in os.walk(base, topdown=False):
                if Path(current) != base:
                    with contextlib.suppress(OSError):
                        os.rmdir(current)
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
