"""Aggregations over the LLM usage ledger (`llm_usage`) for the API, the CLI
and the usage page - the basis for billing."""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import case, func

from .extensions import db
from .models import LlmUsage, User

GROUPS = ("user", "model", "client", "day", "month", "backend")
# say something about the installation, not about the caller: administrators only
ADMIN_GROUPS = ("user", "backend")


def month_range(month=None):
    """(start, end) datetimes (UTC, end exclusive) of 'YYYY-MM', default this month."""
    today = datetime.now(timezone.utc)
    if month:
        year, mon = (int(part) for part in month.split("-", 1))
    else:
        year, mon = today.year, today.month
    start = datetime(year, mon, 1, tzinfo=timezone.utc)
    end = datetime(year + (mon == 12), mon % 12 + 1, 1, tzinfo=timezone.utc)
    return start, end


def parse_range(start=None, end=None, month=None):
    """(start, end) from ISO dates ('2026-12-01') or a month; end exclusive."""
    if start or end:
        first, last = month_range(month)
        begin = datetime.combine(date.fromisoformat(start), datetime.min.time(), timezone.utc) if start else first
        finish = datetime.combine(date.fromisoformat(end), datetime.min.time(), timezone.utc) if end else last
        return begin, finish
    return month_range(month)


def _group_column(group_by):
    if group_by == "user":
        return User.username
    if group_by == "model":
        return LlmUsage.model_alias
    if group_by == "client":
        return func.coalesce(LlmUsage.client, "")
    if group_by == "day":
        return func.substr(func.cast(LlmUsage.created_at, db.String), 1, 10)
    if group_by == "month":
        return func.substr(func.cast(LlmUsage.created_at, db.String), 1, 7)
    if group_by == "backend":
        # "" = not through a local backend (OpenRouter) or from before the column
        return func.coalesce(LlmUsage.backend, "")
    raise ValueError(f"unknown group_by '{group_by}'")


def summary(start, end, group_by="model", user_id=None):
    """Rows {key, calls, prompt_tokens, cached_tokens, completion_tokens,
    cost_usd} for calls in [start, end)."""
    key = _group_column(group_by).label("key")
    query = db.session.query(
        key,
        func.count(LlmUsage.id),
        func.coalesce(func.sum(LlmUsage.prompt_tokens), 0),
        func.coalesce(func.sum(LlmUsage.cached_tokens), 0),
        func.coalesce(func.sum(LlmUsage.completion_tokens), 0),
        func.coalesce(func.sum(LlmUsage.cost_usd), 0.0),
        func.coalesce(func.sum(LlmUsage.upstream_cost_usd), 0.0),
        func.coalesce(func.sum(case((LlmUsage.billing_mode == "training", 1), else_=0)), 0),
        func.coalesce(func.sum(case((LlmUsage.provider == "mcp", LlmUsage.duration_ms), else_=0)), 0),
    ).filter(LlmUsage.created_at >= start, LlmUsage.created_at < end)
    if group_by == "user":
        query = query.outerjoin(User, User.id == LlmUsage.user_id)
    if user_id is not None:
        query = query.filter(LlmUsage.user_id == user_id)
    rows = query.group_by(key).order_by(key).all()
    return [
        {
            "key": row[0],
            "calls": int(row[1]),
            "prompt_tokens": int(row[2]),
            "cached_tokens": int(row[3]),
            "completion_tokens": int(row[4]),
            "cost_usd": round(float(row[5]), 6),
            # what the upstream reported charging (OpenRouter), for the margin check
            "upstream_cost_usd": round(float(row[6]), 6),
            # calls paid with data instead of money (training.py)
            "training_calls": int(row[7]),
            # image and video generation (mcp_billing.py)
            "gpu_seconds": round(float(row[8]) / 1000, 3),
        }
        for row in rows
    ]


def totals(rows):
    total = {"calls": 0, "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0,
             "upstream_cost_usd": 0.0, "training_calls": 0, "gpu_seconds": 0.0}
    for row in rows:
        for name in total:
            total[name] += row[name]
    total["cost_usd"] = round(total["cost_usd"], 6)
    total["upstream_cost_usd"] = round(total["upstream_cost_usd"], 6)
    total["gpu_seconds"] = round(total["gpu_seconds"], 3)
    return total


def without_upstream(rows, total):
    """Rows and total without `upstream_cost_usd` (what the upstream charged):
    an internal figure for checking our margin, not for users."""
    clean = [{k: v for k, v in row.items() if k != "upstream_cost_usd"} for row in rows]
    return clean, {k: v for k, v in total.items() if k != "upstream_cost_usd"}
