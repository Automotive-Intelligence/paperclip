"""Engine consolidation cuts (2026-12-06, Michael via Mikey as AVO Team Principal).

Deregister-only: every job below stays defined in app.py (code untouched, on-demand
admin routes still work). At boot, after all jobs register and before the scheduler
starts, `apply_cuts(scheduler)` removes these ids from the running scheduler, so
they never fire. The live Pit Wall /inventory page then shows them gone.

Cut 1, the persona crew. Reason on the record: revenue path paused since
2026-10-24, zero proven output, and the source of October's OpenRouter cost
pile-up (CrewAI singletons re-sending every prior run, $90/30d).

Kept on purpose (not persona jobs, or something live depends on them):
  ape_persona_executor_tick / ape_post_snapshot_sweep -- the CEO Brief reads the
  APE digest queue (services/ceo_brief.py), so cutting APE would blank a brief
  section. cto_daily_sweep -- Operations engine in the target org.

Re-enable: set PERSONA_CREW_ENABLED=1 on Railway and redeploy (no code change).
"""
from __future__ import annotations

import logging
import os
from typing import List

CUT_DATE = "2026-12-06"
CUT_REASON = ("persona crew off: revenue path paused since 2026-10-24, zero proven "
              "output, source of October's OpenRouter cost pile-up")

# Exact job ids.
PERSONA_CREW_IDS = frozenset({
    # CEO-persona briefings
    "alex_daily_briefing", "dek_daily_briefing", "michael_meta_daily_briefing",
    "axiom_ceo_nightly",
    # content / retention / intel / delivery personas
    "zoe_daily_content", "sofia_daily_content", "chase_daily_content",
    "jennifer_daily_retention", "carlos_daily_retention",
    "atlas_daily_intel", "phoenix_daily_delivery",
    # RevOps / pit wall
    "randy_revops_4h", "brenda_revops_2h", "joshua_pitwall_2h",
    # Book'd fleet
    "marshall_weekly_brief", "sutton_daily_marketing", "quinn_daily_cs",
    "reid_daily_intel",
    # Agent Empire / Customer Advocate personas
    "tammy_community_6h", "wade_sponsors_mon9am", "debra_content_mon6am",
    "clint_build_daily", "sherry_design_daily", "sterling_web_daily",
    # persona LLM wakes (output lands in owner_brief_queue, which nothing reads)
    "persona_wake_every_4h", "persona_wake_hourly", "persona_wake_twice_daily",
    "persona_wake_daily",
})

# Id prefixes for personas registered once per hour slot.
PERSONA_CREW_PREFIXES = (
    "tyler_prospecting_", "marcus_prospecting_", "ryan_data_prospecting_",
    "cole_outbound_", "hayes_revops_",
)


# Single-engine cuts, each with its own re-enable env flag and reason on the record.
ENGINE_CUTS = {
    # 2026-12-06, Michael (Decision 2, via Mikey): all four Instantly keys return
    # HTTP 402, so TP Daily was blind on every brand while headlining "nothing is
    # sending". If outbound returns on a new tool, rebuild the monitor against it.
    "tp_daily_railway": ("TP_DAILY_ENABLED",
                         "TP Daily cut: watches Instantly, which returns 402 on all four "
                         "brands; rebuild against the new tool if outbound returns"),
    # 2026-12-26, Michael (layoff pass CUT 4, via Mikey/CTO)
    "stack_inventory_weekly": ("STACK_INVENTORY_ENABLED",
                               "Stack Inventory weekly commit cut (Dec 26 layoff pass, "
                               "Michael's CUT): nothing reads stack_inventory.md; the Pit "
                               "Wall /inventory page builds live via snapshot()"),
}


def is_persona_crew(job_id: str) -> bool:
    return job_id in PERSONA_CREW_IDS or job_id.startswith(PERSONA_CREW_PREFIXES)


def is_cut(job_id: str) -> bool:
    """True when `job_id` is deregistered at boot by apply_cuts, i.e. it is cut and its
    re-enable flag is not set to 1. The watchdog and auto-remediation read this so a
    rail retired on purpose is neither alarmed on nor revived."""
    if job_id in ENGINE_CUTS:
        return (os.getenv(ENGINE_CUTS[job_id][0]) or "").strip() != "1"
    if is_persona_crew(job_id):
        return (os.getenv("PERSONA_CREW_ENABLED") or "").strip() != "1"
    return False


def apply_cuts(scheduler) -> List[str]:
    """Remove the persona crew from `scheduler`. Returns the removed ids."""
    if (os.getenv("PERSONA_CREW_ENABLED") or "").strip() == "1":
        logging.warning("[engine-cuts] PERSONA_CREW_ENABLED=1: persona crew left registered")
        return apply_engine_cuts(scheduler)
    removed = []
    for job in list(scheduler.get_jobs()):
        if is_persona_crew(job.id):
            try:
                scheduler.remove_job(job.id)
                removed.append(job.id)
            except Exception as e:  # never block startup on a cut
                logging.error("[engine-cuts] could not remove %s: %s", job.id, e)
    logging.info("[engine-cuts] %s: deregistered %d persona jobs: %s",
                 CUT_DATE, len(removed), ", ".join(sorted(removed)))
    return sorted(removed) + apply_engine_cuts(scheduler)


def apply_engine_cuts(scheduler) -> List[str]:
    """Remove each ENGINE_CUTS job unless its own env flag is set to 1."""
    removed = []
    ids = {j.id for j in scheduler.get_jobs()}
    for job_id, (flag, reason) in ENGINE_CUTS.items():
        if (os.getenv(flag) or "").strip() == "1" or job_id not in ids:
            continue
        try:
            scheduler.remove_job(job_id)
            removed.append(job_id)
            logging.info("[engine-cuts] deregistered %s (%s)", job_id, reason)
        except Exception as e:
            logging.error("[engine-cuts] could not remove %s: %s", job_id, e)
    return removed
