"""Finance Sentinel, Phase 1: OpenRouter API spend (ACCOUNTING's founding engine).

Approved by Michael 2026-12-06 (Decision 3, via Mikey). Spec:
docs/accounting/finance-sentinel-spec-2026-12-06.md. Phase 2 (subscriptions) and
Phase 3 (failed payments) are NOT approved and are not built here.

Daily, read-only toward every provider, no LLM calls. Reads OpenRouter's credits
endpoint, compares against our own provider_spend_snapshots history, and files one
line per anomaly into the CEO Brief's "Needs you" ledger (services/brief_items,
kind="finance"), at most once per rule per day (fingerprint carries the CT date),
so a condition that persists re-files daily and never ages out of the Brief.
Quiet day = nothing filed. It never sends its own email.

Rules (Michael's thresholds, env-tunable):
  day_over      one day of OpenRouter spend over $10        FINANCE_DAY_OVER_USD
  spike         a day at 2x or more of the 7-day daily avg   FINANCE_SPIKE_MULT
  low_balance   OpenRouter credit balance under $10          FINANCE_LOW_BALANCE_USD
  unreadable    the credits endpoint could not be read (never a silent zero)

The only write besides brief_items is one row per run in provider_spend_snapshots
(our own table), which is how tomorrow's run knows today's spend.
"""
from __future__ import annotations

import datetime as _dt
import logging
import os
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_CT = ZoneInfo("America/Chicago")
PROVIDER = "openrouter"
KIND = "finance"
CREDITS_URL = "https://openrouter.ai/settings/credits"


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def thresholds() -> Dict[str, float]:
    return {"day_over_usd": _f("FINANCE_DAY_OVER_USD", 10.0),
            "spike_mult": _f("FINANCE_SPIKE_MULT", 2.0),
            "low_balance_usd": _f("FINANCE_LOW_BALANCE_USD", 10.0)}


def evaluate(usage: Optional[Dict[str, float]], day: Optional[Dict[str, Any]],
             avg_7d: Optional[float], today: str,
             th: Optional[Dict[str, float]] = None) -> List[Dict[str, str]]:
    """Pure rules. usage = {'total_usage','balance'} or None; day = {'spent_usd',
    'hours'} (spend since the newest snapshot >=20h old) or None; avg_7d = USD/day
    over the 7 days before that baseline, or None while history builds."""
    th = th or thresholds()
    out: List[Dict[str, str]] = []
    if usage is None:
        return [{"rule": "unreadable", "fingerprint": f"finance:openrouter:unreadable:{today}",
                 "title": "OpenRouter: usage unreadable today (credits endpoint failed)",
                 "detail": "Spend could not be checked. Treat as unknown, not as zero."}]

    bal = usage.get("balance")
    if bal is not None and bal < th["low_balance_usd"]:
        out.append({"rule": "low_balance", "fingerprint": f"finance:openrouter:low_balance:{today}",
                    "title": f"OpenRouter: balance low, ${bal:.2f} left "
                             f"(floor ${th['low_balance_usd']:.0f})",
                    "detail": f"balance_usd={bal:.4f}; a drained key stops every engine that "
                              "routes through OpenRouter."})

    if day is not None:
        hours = max(float(day.get("hours") or 24.0), 1.0)
        per_day = float(day["spent_usd"]) * (24.0 / hours) if hours > 30 else float(day["spent_usd"])
        window = "in 24h" if hours <= 30 else f"per day over the last {hours / 24:.1f} days"
        if per_day > th["day_over_usd"]:
            out.append({"rule": "day_over", "fingerprint": f"finance:openrouter:day_over:{today}",
                        "title": f"OpenRouter: ${per_day:.2f} {window} "
                                 f"(limit ${th['day_over_usd']:.0f}/day)",
                        "detail": f"spent_usd={day['spent_usd']:.4f} hours={hours:.1f} "
                                  f"avg_7d={avg_7d if avg_7d is not None else 'building'}"})
        if avg_7d is not None and avg_7d > 0 and per_day >= th["spike_mult"] * avg_7d:
            out.append({"rule": "spike", "fingerprint": f"finance:openrouter:spike:{today}",
                        "title": f"OpenRouter: ${per_day:.2f} {window}, "
                                 f"{per_day / avg_7d:.1f}x the 7-day average (${avg_7d:.2f}/day)",
                        "detail": f"spent_usd={day['spent_usd']:.4f} hours={hours:.1f} "
                                  f"avg_7d={avg_7d:.4f}"})
    return out


def _history(current_total: float):
    """(day, avg_7d) from provider_spend_snapshots. Either may be None."""
    from services.database import fetch_all
    rows = fetch_all(
        "SELECT total_usage, ts FROM provider_spend_snapshots WHERE provider = %s "
        "AND ts <= NOW() - INTERVAL '20 hours' ORDER BY ts DESC LIMIT 1", (PROVIDER,))
    if not rows:
        return None, None
    base_total, base_ts = float(rows[0][0]), rows[0][1]
    now = _dt.datetime.now(_dt.timezone.utc)
    day = {"spent_usd": max(0.0, current_total - base_total),
           "hours": (now - base_ts).total_seconds() / 3600.0}
    wk = fetch_all(
        "SELECT total_usage, ts FROM provider_spend_snapshots WHERE provider = %s "
        "AND ts <= %s - INTERVAL '6 days' AND ts >= %s - INTERVAL '14 days' "
        "ORDER BY ts DESC LIMIT 1", (PROVIDER, base_ts, base_ts))
    if not wk:
        return day, None
    days = (base_ts - wk[0][1]).total_seconds() / 86400.0
    avg = max(0.0, base_total - float(wk[0][0])) / days if days > 0 else None
    return day, avg


def run(commit: bool = True) -> Dict[str, Any]:
    """One sentinel pass. commit=False evaluates and returns without writing."""
    from services import brief_items
    from services.llm_ledger import openrouter_usage, snapshot_provider

    today = _dt.datetime.now(_CT).date().isoformat()
    usage = openrouter_usage()
    day = avg = None
    history_error = None
    if usage is not None:
        try:
            day, avg = _history(float(usage["total_usage"]))
        except Exception as e:  # history is a nice-to-have; balance still checks
            history_error = str(e)[:200]
            logger.warning("[finance-sentinel] history read failed: %s", e)

    anomalies = evaluate(usage, day, avg, today)
    filed = []
    if commit:
        for a in anomalies:
            if brief_items.add(KIND, a["title"], fingerprint=a["fingerprint"],
                               detail=a["detail"], url=CREDITS_URL):
                filed.append(a["rule"])
        if usage is not None:
            snapshot_provider(PROVIDER, float(usage["total_usage"]), usage.get("balance"))

    summary = {
        "date": today, "readable": usage is not None,
        "balance_usd": round(usage["balance"], 2) if usage and usage.get("balance") is not None else None,
        "day_spend_usd": round(day["spent_usd"], 4) if day else None,
        "day_window_h": round(day["hours"], 1) if day else None,
        "avg_7d_usd": round(avg, 4) if avg is not None else None,
        "anomalies": [a["title"] for a in anomalies], "filed_new": filed,
        "history_error": history_error, "committed": commit,
    }
    logger.info("[finance-sentinel] %s", summary)
    return summary
