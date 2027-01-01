"""Self-service credentials for the signed-in user (browser session only).

* `/account/llm` - a personal key for the LLM gateway (`/llm/v1`) and a ready
  setup for the agent that will use it (Cline, OpenCode, Hermes Agent, ...).
* `/account/tokens` - personal API tokens for `mcprack-sync-*`, mcprack-tui and the MCP relay.

Both mint only tokens that cannot reach the admin API (see WEB_SCOPES), so no
fresh-login check is needed here; the REST endpoint that can mint any scope
stays `api.tokens_create`. The raw token is shown once, in the response of the
POST that created it, and is never stored or put into the session.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required

from . import audit, llm_gateway, llm_usage, training
from .config_formats import LLM_CLIENTS, llm_client_label, llm_client_setup
from .extensions import db, limiter
from .models import API_TOKEN_SCOPES, ApiToken

bp = Blueprint("account", __name__)

# What a user may give a token from the web: nothing that reaches /api/v1/admin.
WEB_SCOPES = (
    "profile:read", "servers:read", "selections:manage", "overrides:manage", "config:read", "proxy:access",
    "llm:access", "chat:access",
)
# Purposes offered as presets (id, label, scopes).
TOKEN_PRESETS = (
    ("sync", _l("Client sync tool (mcprack-sync-*)"), ("config:read", "llm:access")),
    ("sync-oauth", _l("Client sync tool on an OAuth instance"), ("config:read", "llm:access", "proxy:access")),
    ("proxy", _l("MCP relay only"), ("proxy:access",)),
    ("llm", _l("LLM gateway only"), ("llm:access",)),
    (
        "tui",
        _l("Terminal application (mcprack-tui)"),
        # proxy:access: the agents mcprack-tui starts reach the relay with this token.
        # chat:access: server groups and chat with MCP tools.
        (
            "profile:read", "servers:read", "selections:manage", "overrides:manage", "config:read", "llm:access",
            "proxy:access", "chat:access",
        ),
    ),
)
assert set(WEB_SCOPES) <= set(API_TOKEN_SCOPES)


def _live_tokens():
    query = ApiToken.query.filter_by(user_id=current_user.id, revoked_at=None).order_by(ApiToken.created_at.desc())
    return [t for t in query.all() if not t.is_expired]


@bp.app_context_processor
def _account_context():
    """`llm_gateway_enabled` for the sidebar."""
    return {"llm_gateway_enabled": llm_gateway.enabled}


def _revoke(token_id):
    token = ApiToken.query.filter_by(id=token_id, user_id=current_user.id, revoked_at=None).first()
    if token is None:
        abort(404)
    token.revoked_at = datetime.now(timezone.utc)
    db.session.commit()
    audit.log_audit_event(
        "credential_access", "success", user=current_user, error_message=f"API token '{token.name}' revoked"
    )
    return token


def _llm_context(**extra):
    from .config_formats import recommended_llm

    llm = recommended_llm(current_app.config, user=current_user)
    return {
        "llm": llm,
        "clients": LLM_CLIENTS,
        "keys": [t for t in _live_tokens() if t.name.startswith("llm:")],
        "selected": extra.pop("selected", None) or request.args.get("client") or "cline",
        **extra,
    }


@bp.route("/account/llm", methods=["GET"])
@login_required
def llm():
    if not llm_gateway.enabled():
        abort(404)
    return render_template("account_llm.html", **_llm_context())


USAGE_GROUPS = ("model", "client", "day")


@bp.route("/account/usage", methods=["GET"])
@login_required
def usage():
    """The signed-in user's own LLM usage (tokens and price in USD) for one
    month. Needs no gateway: the web chat records into the same ledger."""
    group_by = request.args.get("group_by")
    if group_by not in USAGE_GROUPS:
        group_by = "model"
    month = request.args.get("month") or None
    try:
        start, end = llm_usage.month_range(month)
    except ValueError:
        month = None
        start, end = llm_usage.month_range()
    rows = llm_usage.summary(start, end, group_by=group_by, user_id=current_user.id)
    total = llm_usage.totals(rows)
    rows, total = llm_usage.without_upstream(rows, total)
    return render_template(
        "account_usage.html",
        rows=rows,
        total=total,
        group_by=group_by,
        groups=USAGE_GROUPS,
        month=start.strftime("%Y-%m"),
    )


@bp.app_context_processor
def _training_context():
    """`training_offered` for the navigation: an administrator allows this user
    to pay with data."""
    return {"training_offered": lambda: current_user.is_authenticated and training.allowed(current_user)}


@bp.route("/account/training", methods=["GET"])
@login_required
def training_page():
    # a user whose permission was taken away can still delete what was collected
    if not training.allowed(current_user) and not training.sample_count(current_user):
        abort(404)
    return render_template("account_training.html", state=training.status(current_user))


@bp.route("/account/training/consent", methods=["POST"])
@login_required
def training_consent():
    # the version shown on the page: terms that changed meanwhile are not accepted
    if request.form.get("agree") != "on" or request.form.get("version") != training.consent_version():
        flash(_("Read the terms and tick the box to agree."), "error")
    elif not training.consent(current_user):
        abort(404)
    else:
        flash(_("Training mode is on. Calls to local models are no longer billed."), "success")
    return redirect(url_for("account.training_page"))


@bp.route("/account/training/withdraw", methods=["POST"])
@login_required
def training_withdraw():
    delete = request.form.get("delete") == "1"
    removed = training.withdraw(current_user, delete=delete)
    if delete:
        flash(_("Consent withdrawn and %(count)s collected samples deleted.", count=removed), "success")
    else:
        flash(_("Consent withdrawn. Nothing more is collected."), "success")
    if training.allowed(current_user) or training.sample_count(current_user):
        return redirect(url_for("account.training_page"))
    return redirect(url_for("account.usage"))


@bp.route("/account/training/delete", methods=["POST"])
@login_required
def training_delete():
    removed = training.delete_samples(current_user, actor=current_user)
    flash(_("%(count)s collected samples deleted.", count=removed), "success")
    if training.allowed(current_user):
        return redirect(url_for("account.training_page"))
    return redirect(url_for("account.usage"))


@bp.route("/account/llm/key", methods=["POST"])
@limiter.limit("10 per minute")
@login_required
def llm_key_create():
    if not llm_gateway.enabled():
        abort(404)
    client = request.form.get("client", "")
    if llm_client_label(client) is None:
        flash(_("Choose the agent the key is for."), "error")
        return redirect(url_for("account.llm"))
    host = (request.form.get("host") or "").strip() or None
    raw, token = llm_gateway.mint_llm_key(current_user, client, host)
    ctx = _llm_context(selected=client)
    return render_template(
        "account_llm.html", new_key=raw, new_token=token, setup=llm_client_setup(client, ctx["llm"], raw),
        setup_windows=llm_client_setup(client, ctx["llm"], raw, shell="powershell"), **ctx
    )


@bp.route("/account/llm/key/<int:token_id>/revoke", methods=["POST"])
@login_required
def llm_key_revoke(token_id):
    token = ApiToken.query.filter_by(id=token_id, user_id=current_user.id, revoked_at=None).first()
    if token is None or not token.name.startswith("llm:"):
        abort(404)
    _revoke(token_id)
    flash(_("The key was revoked."), "success")
    return redirect(url_for("account.llm"))


@bp.route("/account/tokens", methods=["GET"])
@login_required
def tokens():
    return render_template("account_tokens.html", tokens=_live_tokens(), presets=TOKEN_PRESETS)


@bp.route("/account/tokens", methods=["POST"])
@limiter.limit("5 per minute")
@login_required
def tokens_create():
    name = (request.form.get("name") or "").strip()[:150]
    preset = {pid: scopes for pid, _label, scopes in TOKEN_PRESETS}.get(request.form.get("preset", ""))
    if not name or preset is None or not set(preset) <= set(WEB_SCOPES):
        flash(_("Give the token a name and choose its purpose."), "error")
        return redirect(url_for("account.tokens"))
    if name.startswith("llm:"):
        name = name.replace("llm:", "llm-", 1)  # "llm:*" is the namespace of gateway keys
    days = int(current_app.config.get("API_TOKEN_DEFAULT_EXPIRY_DAYS", 90))
    expires_at = datetime.now(timezone.utc) + timedelta(days=days) if days > 0 else None
    raw, token = ApiToken.generate(name, current_user.id, expires_at=expires_at, scopes=list(preset))
    db.session.add(token)
    db.session.commit()
    audit.log_audit_event(
        "credential_access", "success", user=current_user, error_message=f"API token '{name}' created"
    )
    return render_template(
        "account_tokens.html", tokens=_live_tokens(), presets=TOKEN_PRESETS, new_token=token, new_key=raw
    )


@bp.route("/account/tokens/<int:token_id>/revoke", methods=["POST"])
@login_required
def tokens_revoke(token_id):
    _revoke(token_id)
    flash(_("The token was revoked."), "success")
    return redirect(url_for("account.tokens"))
