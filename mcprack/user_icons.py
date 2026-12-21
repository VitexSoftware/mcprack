"""A user's own icons for servers (vitex#332).

The bytes live in the database; they are only ever served back to the user who
uploaded them, with headers that keep an SVG from running anything even when
opened directly (catalog.server_icon).
"""

import hashlib

from flask import g, url_for
from flask_login import current_user

from .extensions import db
from .models import UserServerIcon

MAX_BYTES = 256 * 1024
SVG = "image/svg+xml"

# what may precede the root element of an SVG file
_SVG_PROLOG = (("<?xml", "?>"), ("<!--", "-->"), ("<!DOCTYPE", ">"))


class IconError(ValueError):
    pass


def _is_svg(text):
    """Whether the root element is <svg>. A linear scan on purpose: the text is
    uploaded by a user, and a backtracking regex could be made to hang on it."""
    pos = 0
    while True:
        while pos < len(text) and text[pos].isspace():
            pos += 1
        for opening, closing in _SVG_PROLOG:
            if text.startswith(opening, pos):
                end = text.find(closing, pos + len(opening))
                # an internal DTD subset could declare entities: refused
                if end < 0 or (opening == "<!DOCTYPE" and "[" in text[pos:end]):
                    return False
                pos = end + len(closing)
                break
        else:
            after = text[pos + 4 : pos + 5]
            return text.startswith("<svg", pos) and (after in ("/", ">") or after.isspace())


def detect_mimetype(data):
    """The image type by content - never by file name or declared type."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    return SVG if _is_svg(text) else None


def save(user, server, data):
    """Store `data` as the user's icon for `server`. Caller commits."""
    if not data:
        raise IconError("The icon file is empty")
    if len(data) > MAX_BYTES:
        raise IconError(f"The icon is larger than {MAX_BYTES // 1024} KB")
    mimetype = detect_mimetype(data)
    if mimetype is None:
        raise IconError("The icon must be a PNG, JPEG, GIF, WebP or SVG image")
    row = db.session.get(UserServerIcon, (user.id, server.id))
    if row is None:
        row = UserServerIcon(user_id=user.id, server_id=server.id)
        db.session.add(row)
    row.mimetype = mimetype
    row.data = data
    row.sha256 = hashlib.sha256(data).hexdigest()
    g.pop("icon_versions", None)
    return row


def reset(user, server):
    """Back to the default icon. Returns whether there was one. Caller commits."""
    row = db.session.get(UserServerIcon, (user.id, server.id))
    if row is None:
        return False
    db.session.delete(row)
    g.pop("icon_versions", None)
    return True


def resolve(user, server):
    """The row to show `user` for `server`: their own icon for it, else (for an
    instance) their icon for the parent. None means the default icon."""
    row = db.session.get(UserServerIcon, (user.id, server.id))
    if row is None and server.is_instance:
        row = db.session.get(UserServerIcon, (user.id, server.parent_id))
    return row


def url(server, kind="service"):
    """Icon URL for the signed-in user. The version parameter makes a browser
    fetch again after an upload or a reset. kind="package" asks for the icon of
    the MCP server package, which a user's own icon does not replace."""
    if kind == "package":
        return url_for("catalog.server_icon", server_id=server.id, kind=kind)
    if "icon_versions" not in g:
        rows = db.session.query(UserServerIcon.server_id, UserServerIcon.sha256).filter(
            UserServerIcon.user_id == current_user.id
        )
        g.icon_versions = {server_id: sha[:8] for server_id, sha in rows}
    version = g.icon_versions.get(server.id) or g.icon_versions.get(server.parent_id)
    return url_for("catalog.server_icon", server_id=server.id, v=version)
