"""`flask llm ...` / `mcprack llm ...`: models offered by the LLM gateway,
their prices and the usage ledger."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import click
from flask import current_app
from flask.cli import AppGroup

from . import audit, llm_backends, llm_gateway, llm_pricing, llm_usage
from .config_formats import parse_efforts
from .extensions import db
from .models import LlmBackend, LlmModel, User, UserLlmModel

llm_cli = AppGroup("llm", help="LLM gateway: models, prices and usage.")
model_cli = AppGroup("model", help="Manage the models the LLM gateway offers.")
llm_cli.add_command(model_cli, name="model")

_FIELDS = {
    "upstream": "upstream_model",
    "name": "display_name",
    "context_window": "context_window",
    "max_input_tokens": "max_input_tokens",
    "max_output_tokens": "max_output_tokens",
    "price_input": "price_input",
    "price_output": "price_output",
    "price_cache_read": "price_cache_read",
    "sort": "sort",
    "provider": "provider",
}


def _model_or_fail(alias):
    model = LlmModel.query.filter_by(alias=alias).first()
    if model is None:
        raise click.ClickException(f"no model '{alias}'")
    return model


def _set_default(model):
    LlmModel.query.filter(LlmModel.id != model.id).update({"is_default": False})
    model.is_default = True


def _model_options(command):
    for option in reversed((
        click.option("--upstream", help="Model id the upstream knows (llama-server preset name)."),
        click.option("--provider", type=click.Choice(llm_gateway.PROVIDERS),
                     help="Which upstream serves it: local (default) or openrouter."),
        click.option("--price-auto/--no-price-auto", "price_auto", default=None,
                     help="`llm sync` keeps the prices in step with the provider's list (+ margin)."),
        click.option("--name", help="Display name."),
        click.option("--context-window", type=int),
        click.option("--max-input-tokens", type=int),
        click.option("--max-output-tokens", type=int),
        click.option("--price-input", type=float, help="USD per 1M prompt tokens."),
        click.option("--price-output", type=float, help="USD per 1M generated tokens."),
        click.option("--price-cache-read", type=float, help="USD per 1M cached prompt tokens."),
        click.option("--sort", type=int),
        click.option("--vision/--no-vision", default=None),
        click.option("--reasoning-efforts", help="reasoning_effort values the web chat offers, comma separated "
                     "(e.g. low,medium,high); empty string = none."),
        click.option("--thinking-toggle/--no-thinking-toggle", "thinking_toggle", default=None,
                     help="The web chat may switch thinking off (chat_template_kwargs.enable_thinking)."),
        click.option("--enable/--disable", "enabled", default=None),
        click.option("--default", "make_default", is_flag=True, help="Offer it as the default model."),
    )):
        command = option(command)
    return command


def _apply(model, values):
    for option, column in _FIELDS.items():
        if values.get(option) is not None:
            setattr(model, column, values[option])
    if values.get("price_auto") is not None:
        model.price_auto = values["price_auto"]
    elif any(values.get(k) is not None for k in ("price_input", "price_output", "price_cache_read")):
        model.price_auto = False  # a manual price: sync must not overwrite it
    if values.get("vision") is not None:
        model.supports_vision = values["vision"]
    if values.get("reasoning_efforts") is not None:
        model.reasoning_efforts = ",".join(parse_efforts(values["reasoning_efforts"])) or None
    if values.get("thinking_toggle") is not None:
        model.thinking_toggle = values["thinking_toggle"]
    if values.get("enabled") is not None:
        model.enabled = values["enabled"]
    if values.get("make_default"):
        _set_default(model)


@model_cli.command("list")
@click.option("--json", "as_json", is_flag=True)
def model_list(as_json):
    models = llm_gateway.all_models(include_disabled=True)
    if as_json:
        click.echo(json.dumps([{**llm_gateway.model_view(m), "upstream_model": m.upstream_model,
                                "enabled": m.enabled, "available": m.available, "provider": m.provider,
                                "price_auto": m.price_auto} for m in models], indent=2))
        return
    for m in models:
        flags = ("*" if m.is_default else " ") + (" " if m.enabled else "x") + (" " if m.available else "!")
        click.echo(f"{flags} {m.provider or 'local':10} {m.alias:24} -> {m.upstream_model:40} ctx={m.context_window or '-':>7} "
                   f"in=${m.price_input:.4f} out=${m.price_output:.4f} cache=${m.price_cache_read:.4f} /1M"
                   + (f" reasoning={','.join(m.efforts()) or '-'}{'+off' if m.thinking_toggle else ''}"
                      if m.efforts() or m.thinking_toggle else ""))


@model_cli.command("add")
@click.argument("alias")
@_model_options
def model_add(alias, **values):
    if LlmModel.query.filter_by(alias=alias).first():
        raise click.ClickException(f"model '{alias}' exists; use 'llm model set'")
    model = LlmModel(alias=alias, upstream_model=values.get("upstream") or alias,
                     is_default=not LlmModel.query.count())
    _apply(model, values)
    db.session.add(model)
    db.session.commit()
    click.echo(f"Added {alias}")


@model_cli.command("set")
@click.argument("alias")
@_model_options
def model_set(alias, **values):
    model = _model_or_fail(alias)
    _apply(model, values)
    db.session.commit()
    click.echo(f"Updated {alias}")


@model_cli.command("remove")
@click.argument("alias")
def model_remove(alias):
    db.session.delete(_model_or_fail(alias))
    db.session.commit()
    click.echo(f"Removed {alias}")


@model_cli.command("grant")
@click.argument("username")
@click.argument("aliases", nargs=-1)
def model_grant(username, aliases):
    """Limit USERNAME to the given models (none given = every enabled model)."""
    user = User.query.filter_by(username=username).first()
    if user is None:
        raise click.ClickException(f"no user '{username}'")
    UserLlmModel.query.filter_by(user_id=user.id).delete()
    for alias in aliases:
        db.session.add(UserLlmModel(user_id=user.id, model_id=_model_or_fail(alias).id))
    db.session.commit()
    click.echo(f"{username}: {', '.join(aliases) or 'every enabled model'}")


@llm_cli.command("sync")
@click.option("--quiet", is_flag=True, help="Print only when something changed (for timers).")
@click.option("--provider", type=click.Choice(llm_gateway.PROVIDERS), help="Sync only this upstream.")
@click.option("--backend", "backend_name", help="Ask only this local backend.")
def sync(quiet, provider, backend_name):
    """Reconcile the models with the upstream `GET /models`: new models are
    added disabled, vanished ones are hidden (available=false), nothing else of
    an existing model is touched."""
    try:
        result = llm_gateway.sync_upstream_models(current_app.config, provider=provider, backend=backend_name)
    except RuntimeError as exc:
        raise click.ClickException(str(exc))
    for name, message in result["errors"].items():
        click.echo(f"{name}: {message}", err=True)
    changed = result["created"] or result["missing"] or result["restored"] or result["repriced"]
    if quiet and not changed:
        return
    click.echo(f"Upstream lists {result['total']} model(s).")
    for label, key in (("Added (disabled)", "created"), ("Hidden, gone upstream", "missing"),
                       ("Available again", "restored"), ("Repriced", "repriced")):
        if result[key]:
            click.echo(f"{label}: {', '.join(result[key])}")
    if result["created"]:
        click.echo("Enable and price them: mcprack llm model set <alias> --enable --price-input ... --price-output ...")


backend_cli = AppGroup("backend", help="The llama.cpp machines behind the local models.")
llm_cli.add_command(backend_cli, name="backend")


def _backend_options(command):
    for option in reversed((
        click.option("--url", "base_url", help="OpenAI-compatible base URL, e.g. http://10.0.0.2:8080/v1."),
        click.option("--api-key-file", type=click.File("r"), help="File holding the API key ('-' = stdin)."),
        click.option("--max-parallel", type=int, help="Calls it works on at once (llama-server --parallel)."),
        click.option("--priority", type=int, help="Lower is preferred when load is equal."),
        click.option("--timeout", type=float, help="Seconds (default LLM_UPSTREAM_TIMEOUT)."),
        click.option("--enable/--disable", "enabled", default=None),
    )):
        command = option(command)
    return command


def _find_backend(name):
    llm_backends.list_views()  # creates the row of LLM_UPSTREAM_* when missing
    row = LlmBackend.query.filter_by(name=name).first()
    if row is None:
        raise click.ClickException(f"backend '{name}' not found")
    return row


def _save_backend(row, values, api_key_file, **extra):
    data = {key: value for key, value in values.items() if value is not None}
    data.update(extra)
    if api_key_file is not None:
        data["api_key"] = api_key_file.read().strip()
    try:
        row = llm_backends.save_backend(row, data)
    except ValueError as exc:
        raise click.ClickException(str(exc))
    audit.log_audit_event("admin_change", "success", user=None,
                          error_message=f"LLM backend '{row.name}' saved (CLI)")
    return row


@backend_cli.command("list")
@click.option("--json", "as_json", is_flag=True)
def backend_list(as_json):
    """Configured backends, what they offer and their load."""
    views = llm_backends.list_views()
    if as_json:
        click.echo(json.dumps(views, indent=2))
        return
    if not views:
        click.echo("No backend: set LLM_UPSTREAM_BASE_URL or add one with 'llm backend add'.")
    for view in views:
        state = "enabled" if view["enabled"] else "disabled"
        click.echo(f"{view['name']}: {view['base_url']} [{state}] running {view['inflight']}/{view['max_parallel']}, "
                   f"priority {view['priority']}")
        click.echo(f"  models: {', '.join(view['models']) or '(run llm sync)'}")
        if view["last_error"]:
            click.echo(f"  last error: {view['last_error']}")


@backend_cli.command("add")
@click.argument("name")
@_backend_options
def backend_add(name, api_key_file, **values):
    """Add a backend. Then run 'llm sync' to read its models."""
    _save_backend(None, values, api_key_file, name=name)
    click.echo(f"Backend '{name}' added; run 'llm sync' to read its models.")


@backend_cli.command("set")
@click.argument("name")
@_backend_options
def backend_set(name, api_key_file, **values):
    """Change a backend; an empty key file removes the key."""
    _save_backend(_find_backend(name), values, api_key_file)
    click.echo(f"Backend '{name}' saved.")


@backend_cli.command("remove")
@click.argument("name")
def backend_remove(name):
    """Remove a backend."""
    try:
        llm_backends.delete_backend(_find_backend(name))
    except ValueError as exc:
        raise click.ClickException(str(exc))
    audit.log_audit_event("admin_change", "success", user=None, error_message=f"LLM backend '{name}' removed (CLI)")
    click.echo(f"Backend '{name}' removed.")


@backend_cli.command("test")
@click.argument("name")
def backend_test(name):
    """Ask a backend for its models (changes nothing)."""
    check = llm_backends.check_backend(_find_backend(name))
    if not check["ok"]:
        raise click.ClickException(f"{name}: {check['error']}")
    click.echo(f"{name}: OK in {check['latency_ms']} ms; models: {', '.join(check['models']) or '-'}; "
               f"loaded: {', '.join(check['loaded']) or '-'}")


@llm_cli.command("seed")
def seed():
    """Create the RECOMMENDED_LLM_* model when no model exists yet."""
    model = llm_gateway.seed_from_recommended(current_app.config)
    click.echo(f"Seeded {model.alias}" if model else "Nothing to seed (models exist or RECOMMENDED_LLM_MODEL empty)")


def _cost_options(command):
    for option in reversed((
        click.option("--power-w", type=float, help="Power draw of the server under load [W]."),
        click.option("--kwh-czk", type=float, help="Price of 1 kWh [CZK]."),
        click.option("--capex-czk", type=float, help="Hardware price [CZK]."),
        click.option("--lifetime-years", type=float),
        click.option("--utilization", type=float, help="Share of the time the server is busy (0-1)."),
        click.option("--margin", type=float, help="0.3 = +30 %."),
        click.option("--usd-czk", type=float, help="CZK for 1 USD (ČNB)."),
    )):
        command = option(command)
    return command


@llm_cli.command("price-calc")
@click.option("--prompt-tps", type=float, required=True, help="Prompt processing speed [tokens/s].")
@click.option("--generation-tps", type=float, required=True, help="Generation speed [tokens/s].")
@_cost_options
def price_calc(prompt_tps, generation_tps, **overrides):
    """Print cost-based prices for the given throughput."""
    cost = llm_pricing.CostModel.from_config(current_app.config, **overrides)
    click.echo(f"Hourly cost: {cost.hourly_cost_czk():.2f} CZK")
    for key, value in cost.prices(prompt_tps, generation_tps).items():
        click.echo(f"{key}: ${value:.4f} / 1M tokens")


@llm_cli.command("calibrate")
@click.option("--days", type=int, default=30, help="Use the ledger of the last N days.")
@click.option("--apply", "apply_", is_flag=True, help="Write the prices to the models.")
@click.option("--auto", "auto", is_flag=True,
              help="Write prices only to local models with automatic pricing (what the timer runs).")
@_cost_options
def calibrate(days, apply_, auto, **overrides):
    """Compute each model's price from the throughput measured in the ledger."""
    cost = llm_pricing.CostModel.from_config(current_app.config, **overrides)
    since = datetime.now(timezone.utc) - timedelta(days=days)
    if auto:
        changed = llm_pricing.auto_calibrate(llm_gateway.all_models(include_disabled=True), cost, since)
        db.session.commit()
        if changed:
            click.echo(f"Repriced: {', '.join(changed)}")
        return
    click.echo(f"Hourly cost: {cost.hourly_cost_czk():.2f} CZK")
    for model in llm_gateway.all_models(include_disabled=True):
        prompt_tps, gen_tps, calls = llm_pricing.measured_throughput(model.alias, since)
        if not prompt_tps or not gen_tps:
            click.echo(f"{model.alias}: not enough data ({calls})")
            continue
        prices = cost.prices(prompt_tps, gen_tps)
        click.echo(f"{model.alias}: {prompt_tps:.1f} / {gen_tps:.1f} tok/s ({calls}) -> "
                   f"in ${prices['price_input']:.4f} out ${prices['price_output']:.4f} "
                   f"cache ${prices['price_cache_read']:.4f} /1M")
        if apply_:
            for key, value in prices.items():
                setattr(model, key, value)
    if apply_:
        db.session.commit()
        click.echo("Prices written.")


@llm_cli.command("usage")
@click.option("--month", help="YYYY-MM (default: this month).")
@click.option("--group-by", type=click.Choice(llm_usage.GROUPS), default="user")
@click.option("--usd-czk", type=float, help="Also show CZK at this rate.")
def usage(month, group_by, usd_czk):
    """Usage and cost summary (the billing basis)."""
    start, end = llm_usage.month_range(month)
    rows = llm_usage.summary(start, end, group_by=group_by)
    click.echo(f"{start:%Y-%m-%d} .. {end:%Y-%m-%d}, by {group_by}")
    for row in rows:
        czk = f"  {row['cost_usd'] * usd_czk:10.2f} CZK" if usd_czk else ""
        click.echo(f"{str(row['key']):30} calls={row['calls']:6} in={row['prompt_tokens']:10} "
                   f"cached={row['cached_tokens']:10} out={row['completion_tokens']:9} "
                   f"${row['cost_usd']:10.4f}{czk}"
                   + (f"  (upstream ${row['upstream_cost_usd']:.4f})" if row["upstream_cost_usd"] else ""))
