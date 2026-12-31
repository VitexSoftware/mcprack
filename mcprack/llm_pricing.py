"""Cost-based LLM prices: what a million tokens costs to produce on our own
hardware, plus margin.

    hourly cost [CZK] = power [kW] x price of 1 kWh
                      + capex / (lifetime [h] x utilization)
    input  [USD/Mtok] = hourly cost / (prompt tokens per hour)     x (1 + margin) / USD_CZK
    output [USD/Mtok] = hourly cost / (generated tokens per hour)  x (1 + margin) / USD_CZK
    cache read        = input x cache-read share

The server works on one request at a time (llama-server -np 1), so an hour of
its time is spent either reading the prompt or generating; the throughputs are
measured per model - `calibrate()` takes them from the ledger, where every
call through the gateway stores llama-server's prompt_ms / predicted_ms.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func

from .extensions import db
from .models import LlmUsage

HOURS_PER_YEAR = 8760
# Short prompts mostly measure the fixed overhead of a request, not the
# throughput: calibrate only from calls that processed at least this many.
MIN_CALIBRATION_PROMPT_TOKENS = 256
MIN_CALIBRATION_COMPLETION_TOKENS = 32
# The timer changes what users pay: not on the strength of a few calls.
MIN_AUTO_CALIBRATION_CALLS = 10


@dataclass
class CostModel:
    power_w: float
    kwh_czk: float
    capex_czk: float
    lifetime_years: float
    utilization: float
    margin: float
    cache_read_share: float
    usd_czk: float

    @classmethod
    def from_config(cls, cfg, **overrides):
        values = {
            "power_w": cfg.get("LLM_PRICE_POWER_W", 450),
            "kwh_czk": cfg.get("LLM_PRICE_KWH_CZK", 6),
            "capex_czk": cfg.get("LLM_PRICE_CAPEX_CZK", 60000),
            "lifetime_years": cfg.get("LLM_PRICE_LIFETIME_YEARS", 3),
            "utilization": cfg.get("LLM_PRICE_UTILIZATION", 0.3),
            "margin": cfg.get("LLM_PRICE_MARGIN", 0.3),
            "cache_read_share": cfg.get("LLM_PRICE_CACHE_READ_SHARE", 0.1),
            "usd_czk": cfg.get("LLM_PRICE_USD_CZK", 21),
        }
        values.update({key: value for key, value in overrides.items() if value is not None})
        return cls(**{key: float(value) for key, value in values.items()})

    def hourly_cost_czk(self):
        energy = self.power_w / 1000 * self.kwh_czk
        hours = max(self.lifetime_years * HOURS_PER_YEAR * self.utilization, 1.0)
        return energy + self.capex_czk / hours

    def price_per_mtok_usd(self, tokens_per_second):
        """USD per million tokens processed at `tokens_per_second`."""
        if not tokens_per_second or tokens_per_second <= 0:
            return 0.0
        czk = self.hourly_cost_czk() / (tokens_per_second * 3600) * 1_000_000
        return round(czk * (1 + self.margin) / self.usd_czk, 4)

    def prices(self, prompt_tps, generation_tps):
        price_input = self.price_per_mtok_usd(prompt_tps)
        return {
            "price_input": price_input,
            "price_output": self.price_per_mtok_usd(generation_tps),
            "price_cache_read": round(price_input * self.cache_read_share, 4),
        }


def measured_throughput(model_alias, since=None):
    """(prompt tokens/s, generated tokens/s, calls used) of `model_alias`
    from the ledger, weighted by tokens; None where there is no data."""
    fresh = LlmUsage.prompt_tokens - LlmUsage.cached_tokens

    def query(*columns):
        q = db.session.query(*columns).filter(LlmUsage.model_alias == model_alias, LlmUsage.status == "ok")
        if since is not None:
            q = q.filter(LlmUsage.created_at >= since)
        return q

    prompt_tokens, prompt_ms, prompt_calls = query(
        func.sum(fresh), func.sum(LlmUsage.prompt_ms), func.count(LlmUsage.id)
    ).filter(fresh >= MIN_CALIBRATION_PROMPT_TOKENS, LlmUsage.prompt_ms > 0).one()
    gen_tokens, gen_ms, gen_calls = query(
        func.sum(LlmUsage.completion_tokens), func.sum(LlmUsage.predicted_ms), func.count(LlmUsage.id)
    ).filter(LlmUsage.completion_tokens >= MIN_CALIBRATION_COMPLETION_TOKENS, LlmUsage.predicted_ms > 0).one()
    prompt_tps = prompt_tokens / (prompt_ms / 1000) if prompt_tokens and prompt_ms else None
    gen_tps = gen_tokens / (gen_ms / 1000) if gen_tokens and gen_ms else None
    return prompt_tps, gen_tps, {"prompt_calls": prompt_calls or 0, "generation_calls": gen_calls or 0}


def auto_calibrate(models, cost, since=None):
    """Price the local `price_auto` models among `models` from the ledger.
    A model with too few measured calls keeps its prices. Returns the aliases
    whose price changed; does not commit."""
    changed = []
    for model in models:
        if not model.price_auto or (model.provider or "local") != "local":
            continue
        prompt_tps, gen_tps, calls = measured_throughput(model.alias, since)
        if not prompt_tps or not gen_tps or min(calls.values()) < MIN_AUTO_CALIBRATION_CALLS:
            continue
        prices = cost.prices(prompt_tps, gen_tps)
        if any(getattr(model, key) != value for key, value in prices.items()):
            for key, value in prices.items():
                setattr(model, key, value)
            changed.append(model.alias)
    return changed
