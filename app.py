# AIBOS Operating Foundation
# ================================
# This system is built on servant leadership.
# Every agent exists to serve the human it works for.
# Every decision prioritizes people over profit.
# Every interaction is conducted with honesty,
# dignity, and genuine care for the other person.
# We build tools that give power back to the small
# business owner — not tools that extract from them.
# We operate with excellence because excellence
# honors the gifts we've been given.
# We do not deceive. We do not manipulate.
# We do not build features that harm the vulnerable.
# Profit is the outcome of service, not the purpose.
# ================================

import os
import glob
import hmac
import base64
import secrets
import logging
import sys
import datetime
import json
import asyncio
import uuid
import re
from importlib import import_module
from collections import deque
from pathlib import Path
from contextlib import asynccontextmanager, contextmanager
from dotenv import load_dotenv
import html as html_module

from fastapi import FastAPI, Form, HTTPException, Header, Request, Body
from fastapi.responses import PlainTextResponse, JSONResponse, FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from typing import Optional, List, Dict, Any
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
import pytz
from config.runtime import get_settings
from config.logging_setup import configure_logging, set_request_id
from config.principles import SYSTEM_IDENTITY, evaluate_action_morally
from services.database import execute_query, fetch_all
from services.http_client import request_with_retry
from services.errors import DatabaseError
from services.artifact import create_artifact, Artifact, ARTIFACT_TYPES, ARTIFACT_STATUSES
from services.approval_queue import (
    queue_artifact, get_pending, get_escalated, get_artifact_record,
    list_artifacts, approve_artifact, reject_artifact, persist_artifact,
)
from services.dispatch import dispatch_artifact
from services.delivery_receipt import get_receipts
from services.smartlead_webhook_handler import handle_webhook as _smartlead_wd_handle_webhook
from services.flag_router import (
    handle_github_push as _flag_router_handle_push,
    verify_github_signature as _flag_router_verify_sig,
)
from services.postal_oauth import start_oauth as _postal_oauth_start, handle_callback as _postal_oauth_callback
from services.social_pipeline import run_zernio_social_pipeline, prepare_social_piece_with_creative_director

try:
    from crewai import Crew, Task, Process
    from services.crew_runner import kickoff_fresh
    _CREWAI_OK = True
except ImportError as _crewai_err:
    logging.warning(f"[CrewAI] import failed — CrewAI-powered jobs disabled: {_crewai_err}")

    class _CrewAIUnavailable:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("CrewAI is not available in this environment.")

    class _ProcessUnavailable:
        sequential = None

    Crew = Task = _CrewAIUnavailable  # type: ignore
    Process = _ProcessUnavailable  # type: ignore
    _CREWAI_OK = False

# Load environment variables from .env file
load_dotenv()
try:
    import psycopg2 as psycopg   # psycopg2-binary: stable on Railway, API-compatible
    _PSYCOPG_OK = True
except ImportError as _psycopg_err:
    import logging as _tmp_log
    _tmp_log.warning(f"[DB] psycopg2 import failed — Postgres disabled: {_psycopg_err}")
    psycopg = None  # type: ignore
    _PSYCOPG_OK = False


# ── Tool Imports ─────────────────────────────────────────────────────────────

from tools.prospect_parser import parse_tyler_prospects
from tools.ghl import (
    push_prospects_to_ghl,
    create_contact,
    add_contact_note,
    send_email,
    publish_content_to_ghl_site,
    ghl_site_publish_ready,
    publish_content_to_ghl_social,
    ghl_social_publish_ready,
    search_contact,
    update_contact_tags,
    create_opportunity,
    get_pipeline_opportunities,
)
from tools.ghost import publish_content_to_ghost, ghost_publish_ready
from tools.zernio import (
    zernio_ready,
    list_zernio_accounts,
    publish_to_zernio,
    get_zernio_profiles,
    publish_content_piece_to_zernio,
)
from tools.crm_router import push_prospects_to_crm, resolve_provider, provider_ready, crm_status_snapshot
from tools.outbound_email import email_delivery_mode, unified_email_ready
from tools.email_engine import parse_prospects, parse_retention_actions, parse_content_pieces

# EMAIL ARCHITECTURE — Phase 1
# ================================
# Outreach email routes through CRM only.
# APG → GoHighLevel workflows
# CD → Attio sequences  
# AI → HubSpot workflows
#
# Resend is NOT active in Phase 1.
# Do not implement direct email sending 
# from Paperclip agents at this time.
#
# FUTURE: Resend integration planned for 
# Phase 2 when AIBOS native email layer 
# is ready to build.
# See PHASE_ROADMAP.md for full details.
# ================================

# TODO Phase 2: Wire Resend send_email() tool
# to agent task output for autonomous sending
# outside of CRM workflow dependency.
# Domain verification status:
# theaiphoneguy.ai — verified in Resend
# callingdigital.com — verified in Resend  
# automotiveintelligence.io — pending 
# re-verification after DNS fix March 2026
from tools.contact_enricher import enrich_prospects
from tools.bloomberry import enrich_prospects_tech, bloomberry_ready
from tools.icp_guardrails import validate_and_filter_prospects
from tools.revenue_tracker import (
    init_revenue_tracker, init_revenue_tables, track_event,
    queue_content, get_content_queue, mark_content_published,
    get_revenue_summary, get_daily_metrics, get_email_template_report,
)


# ── Agent Imports ────────────────────────────────────────────────────────────

def _load_agent_symbol(module_path: str, symbol_name: str):
    try:
        module = import_module(module_path)
        return getattr(module, symbol_name)
    except Exception as exc:
        logging.warning(f"[Agents] {symbol_name} unavailable from {module_path}: {exc}")
        return None


def _load_agent_job(module_path: str, symbol_name: str):
    symbol = _load_agent_symbol(module_path, symbol_name)
    if symbol is not None:
        return symbol

    def _missing_agent_job(*args, **kwargs):
        raise RuntimeError(f"Agent job '{symbol_name}' is unavailable in this environment.")

    return _missing_agent_job

# The AI Phone Guy
alex = _load_agent_symbol("agents.aiphoneguy.alex", "alex")
tyler = _load_agent_symbol("agents.aiphoneguy.tyler", "tyler")
zoe = _load_agent_symbol("agents.aiphoneguy.zoe", "zoe")
jennifer = _load_agent_symbol("agents.aiphoneguy.jennifer", "jennifer")

# Worship Digital
dek = _load_agent_symbol("agents.callingdigital.dek", "dek")
marcus = _load_agent_symbol("agents.callingdigital.marcus", "marcus")
sofia = _load_agent_symbol("agents.callingdigital.sofia", "sofia")
carlos = _load_agent_symbol("agents.callingdigital.carlos", "carlos")
nova = _load_agent_symbol("agents.callingdigital.nova", "nova")

# Automotive Intelligence
michael_meta = _load_agent_symbol("agents.autointelligence.michael_meta", "michael_meta")
ryan_data = _load_agent_symbol("agents.autointelligence.ryan_data", "ryan_data")
chase = _load_agent_symbol("agents.autointelligence.chase", "chase")
atlas = _load_agent_symbol("agents.autointelligence.atlas", "atlas")
phoenix = _load_agent_symbol("agents.autointelligence.phoenix", "phoenix")
darrell = _load_agent_symbol("agents.autointelligence.darrell", "darrell")

# Agent Empire
debra = _load_agent_symbol("agents.agentempire.debra", "debra")
wade_agent = _load_agent_symbol("agents.agentempire.wade", "wade")
tammy_agent = _load_agent_symbol("agents.agentempire.tammy", "tammy")
sterling = _load_agent_symbol("agents.agentempire.sterling", "sterling")

# CustomerAdvocate
clint = _load_agent_symbol("agents.customeradvocate.clint", "clint")
sherry = _load_agent_symbol("agents.customeradvocate.sherry", "sherry")

# RevOps agents
randy = _load_agent_symbol("agents.aiphoneguy.randy", "randy")
brenda = _load_agent_symbol("agents.callingdigital.brenda", "brenda")

run_cro_audit = _load_agent_job("agents.executive.cro_audit_job", "run_cro_audit")
# Back-compat alias: the function was renamed from run_coo_command 2026-06-28
# per Revenue & Sales flag #17 (CRO chat now owns this surface). Keep this
# binding so any in-tree reference not yet swept stays working.
run_coo_command = run_cro_audit


CST = pytz.timezone("America/Chicago")

configure_logging()

os.makedirs("logs", exist_ok=True)

SETTINGS = get_settings()
API_KEYS = set(SETTINGS.api_keys)
DATABASE_URL = SETTINGS.database_url

logger = logging.getLogger(__name__)
logger.info("AIBOS identity: %s", SYSTEM_IDENTITY)


# ── Database ─────────────────────────────────────────────────────────────────

def _db_url() -> str:
    """Return normalized Postgres URL from centralized runtime settings."""
    return DATABASE_URL


@contextmanager
def _db():
    """Thread-safe single-use DB connection context manager.

    connect_timeout=5 ensures we fail fast if the DB socket isn't ready
    at boot time instead of hanging indefinitely and blocking the event loop.
    """
    if psycopg is None:
        raise RuntimeError("psycopg2 not available — Postgres disabled")
    conn = psycopg.connect(_db_url(), connect_timeout=5)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Create agent_logs table and index if they don't exist."""
    if not DATABASE_URL:
        logging.warning("[DB] DATABASE_URL not set — Postgres logging disabled, using filesystem.")
        return
    try:
        execute_query("""
            CREATE TABLE IF NOT EXISTS agent_logs (
                id          SERIAL PRIMARY KEY,
                agent_name  TEXT        NOT NULL,
                log_type    TEXT        NOT NULL,
                run_date    DATE        NOT NULL,
                content     TEXT        NOT NULL,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_agent_logs_lookup
                ON agent_logs (agent_name, created_at DESC);
        """)
        logging.info("[DB] agent_logs table ready.")
    except DatabaseError as e:
        logging.error(f"[DB] init_db failed: {e}")

    # ── Activation Layer tables ────────────────────────────────────────────
    try:
        execute_query("""
            CREATE TABLE IF NOT EXISTS artifacts (
                artifact_id             TEXT        PRIMARY KEY,
                agent_id                TEXT        NOT NULL,
                business_key            TEXT        NOT NULL,
                artifact_type           TEXT        NOT NULL,
                audience                TEXT        NOT NULL,
                intent                  TEXT        NOT NULL,
                content                 TEXT        NOT NULL,
                subject                 TEXT,
                channel_candidates      TEXT        NOT NULL DEFAULT '[]',
                confidence              REAL        NOT NULL DEFAULT 0.8,
                risk_level              TEXT        NOT NULL DEFAULT 'medium',
                requires_human_approval BOOLEAN     NOT NULL DEFAULT TRUE,
                metadata                TEXT        NOT NULL DEFAULT '{}',
                created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                status                  TEXT        NOT NULL DEFAULT 'pending_approval'
            );
            CREATE INDEX IF NOT EXISTS idx_artifacts_status
                ON artifacts (status, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_artifacts_business
                ON artifacts (business_key, created_at DESC);

            CREATE TABLE IF NOT EXISTS artifact_approvals (
                id          SERIAL      PRIMARY KEY,
                artifact_id TEXT        NOT NULL REFERENCES artifacts(artifact_id),
                decision    TEXT        NOT NULL,
                reviewer    TEXT        NOT NULL,
                reason      TEXT,
                decided_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS delivery_receipts (
                receipt_id        TEXT        PRIMARY KEY,
                artifact_id       TEXT        NOT NULL REFERENCES artifacts(artifact_id),
                channel           TEXT        NOT NULL,
                status            TEXT        NOT NULL,
                delivered_at      TIMESTAMPTZ,
                error             TEXT,
                provider_response TEXT        DEFAULT '{}',
                created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_receipts_artifact
                ON delivery_receipts (artifact_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS quality_snapshots (
                snapshot_id         TEXT        PRIMARY KEY,
                window_hours        INTEGER     NOT NULL,
                total_runs          INTEGER     NOT NULL,
                active_agents       INTEGER     NOT NULL,
                availability_ratio  REAL        NOT NULL,
                short_outputs       INTEGER     NOT NULL,
                error_like_outputs  INTEGER     NOT NULL,
                delivered_artifacts INTEGER     NOT NULL,
                failed_artifacts    INTEGER     NOT NULL,
                delivery_ratio      REAL        NOT NULL,
                score               REAL        NOT NULL,
                details             TEXT        NOT NULL DEFAULT '{}',
                created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_quality_snapshots_created_at
                ON quality_snapshots (created_at DESC);
        """)
        logging.info("[DB] Activation Layer tables ready (artifacts, artifact_approvals, delivery_receipts, quality_snapshots).")
    except DatabaseError as e:
        logging.error(f"[DB] Activation Layer table init failed: {e}")

    # ── ICP Discards table ───────────────────────────────────────────────
    try:
        execute_query("""
            CREATE TABLE IF NOT EXISTS icp_discards (
                id              SERIAL PRIMARY KEY,
                agent_name      TEXT        NOT NULL,
                business_name   TEXT        NOT NULL,
                city            TEXT,
                business_type   TEXT,
                reason          TEXT        NOT NULL,
                created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_icp_discards_agent
                ON icp_discards (agent_name, created_at DESC);
        """)
        logging.info("[DB] icp_discards table ready.")
    except DatabaseError as e:
        logging.error(f"[DB] icp_discards table init failed: {e}")

    # ── CRM Push Logs table ──────────────────────────────────────────────
    try:
        execute_query("""
            CREATE TABLE IF NOT EXISTS crm_push_logs (
                id              SERIAL PRIMARY KEY,
                agent_name      TEXT        NOT NULL,
                crm_provider    TEXT        NOT NULL,
                business_name   TEXT        NOT NULL,
                status          TEXT        NOT NULL,
                created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_crm_push_logs_agent
                ON crm_push_logs (agent_name, created_at DESC);
        """)
        logging.info("[DB] crm_push_logs table ready.")
    except DatabaseError as e:
        logging.error(f"[DB] crm_push_logs table init failed: {e}")

    # ── Randy enrollment state (AI Phone Guy) ────────────────────────────
    # Durable replacement for the in-memory _enrolled dict that reset on every
    # restart and made Randy re-process already-enrolled contacts as "new".
    try:
        execute_query("""
            CREATE TABLE IF NOT EXISTS randy_enrollments (
                contact_id   TEXT        PRIMARY KEY,
                vertical     TEXT        NOT NULL,
                last_step    INTEGER     NOT NULL DEFAULT -1,
                contact      TEXT        NOT NULL DEFAULT '{}',
                enrolled_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_randy_enrollments_vertical
                ON randy_enrollments (vertical);
        """)
        logging.info("[DB] randy_enrollments table ready.")
    except DatabaseError as e:
        logging.error(f"[DB] randy_enrollments table init failed: {e}")

    # ── AVO Intelligence Layer tables ─────────────────────────────────────
    try:
        execute_query("""
            CREATE TABLE IF NOT EXISTS agent_memory (
                id          SERIAL PRIMARY KEY,
                agent_name  TEXT        NOT NULL,
                river       TEXT        NOT NULL DEFAULT '',
                memory_type TEXT        NOT NULL,
                content     TEXT        NOT NULL,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_agent_memory_lookup
                ON agent_memory (agent_name, memory_type, created_at DESC);
        """)
        logging.info("[DB] agent_memory table ready.")
    except DatabaseError as e:
        logging.error(f"[DB] agent_memory table init failed: {e}")

    try:
        execute_query("""
            CREATE TABLE IF NOT EXISTS agent_handoffs (
                id              SERIAL PRIMARY KEY,
                from_agent      TEXT        NOT NULL,
                to_agent        TEXT        NOT NULL,
                river           TEXT        NOT NULL DEFAULT '',
                handoff_type    TEXT        NOT NULL,
                payload         TEXT        NOT NULL DEFAULT '{}',
                priority        TEXT        NOT NULL DEFAULT 'medium',
                status          TEXT        NOT NULL DEFAULT 'pending',
                created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                picked_up_at    TIMESTAMPTZ,
                completed_at    TIMESTAMPTZ
            );
            CREATE INDEX IF NOT EXISTS idx_agent_handoffs_pending
                ON agent_handoffs (to_agent, status, created_at);
        """)
        logging.info("[DB] agent_handoffs table ready.")
    except DatabaseError as e:
        logging.error(f"[DB] agent_handoffs table init failed: {e}")

    try:
        execute_query("""
            CREATE TABLE IF NOT EXISTS axiom_directives (
                id              SERIAL PRIMARY KEY,
                target_agent    TEXT        NOT NULL,
                river           TEXT        NOT NULL DEFAULT '',
                directive       TEXT        NOT NULL,
                priority        TEXT        NOT NULL DEFAULT 'medium',
                triggered_by    TEXT        NOT NULL DEFAULT '',
                status          TEXT        NOT NULL DEFAULT 'pending',
                created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_axiom_directives_pending
                ON axiom_directives (target_agent, status, created_at);
        """)
        logging.info("[DB] axiom_directives table ready.")
    except DatabaseError as e:
        logging.error(f"[DB] axiom_directives table init failed: {e}")

    try:
        execute_query("""
            CREATE TABLE IF NOT EXISTS agent_run_costs (
                id                      SERIAL PRIMARY KEY,
                agent_name              TEXT        NOT NULL,
                river                   TEXT        NOT NULL DEFAULT '',
                model                   TEXT        NOT NULL DEFAULT '',
                input_tokens            INTEGER     NOT NULL DEFAULT 0,
                output_tokens           INTEGER     NOT NULL DEFAULT 0,
                cost_usd                REAL        NOT NULL DEFAULT 0,
                run_date                DATE        NOT NULL,
                run_duration_seconds    REAL        NOT NULL DEFAULT 0,
                created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_agent_run_costs_lookup
                ON agent_run_costs (agent_name, run_date DESC);
        """)
        logging.info("[DB] agent_run_costs table ready.")
    except DatabaseError as e:
        logging.error(f"[DB] agent_run_costs table init failed: {e}")


def persist_log(agent_name: str, log_type: str, content: str):
    """Write an agent run result to Postgres (primary). Filesystem writes skipped on Railway."""
    today = datetime.datetime.now(CST).strftime("%Y-%m-%d")
    run_date = datetime.date.fromisoformat(today)

    # ── Postgres primary (Railway does not support persistent file writes)
    if not DATABASE_URL:
        logging.warning(f"[DB] DATABASE_URL not set — cannot persist logs for {agent_name}")
        return

    try:
        execute_query(
            "INSERT INTO agent_logs (agent_name, log_type, run_date, content) "
            "VALUES (%s, %s, %s, %s)",
            (agent_name, log_type, run_date, content),
        )
        logging.info(f"[DB] ✓ Persisted {agent_name}/{log_type} to Postgres ({len(content)} chars)")
    except DatabaseError as e:
        logging.error(f"[DB] ✗ persist_log FAILED for {agent_name}/{log_type}: {e}")


# ── AVO Intelligence Layer — Pre/Post Run Hooks ──────────────────────────────

def _avo_pre_run_context(agent_name: str) -> str:
    """Build the intelligence context injected BEFORE every agent's main task.

    Order: Memory → Directives → Handoffs
    Returns a string to prepend to the agent's task description.
    """
    parts = []
    try:
        from core.memory import build_memory_context
        mem = build_memory_context(agent_name)
        if mem:
            parts.append(mem)
    except Exception as e:
        logging.debug("[AVO] Memory injection skipped for %s: %s", agent_name, e)

    try:
        from agents.ceo.axiom import build_directive_context
        directives = build_directive_context(agent_name)
        if directives:
            parts.append(directives)
    except Exception as e:
        logging.debug("[AVO] Directive injection skipped for %s: %s", agent_name, e)

    try:
        from core.handoff import build_handoff_context
        handoffs = build_handoff_context(agent_name)
        if handoffs:
            parts.append(handoffs)
    except Exception as e:
        logging.debug("[AVO] Handoff injection skipped for %s: %s", agent_name, e)

    return "\n\n".join(parts)


def _avo_post_run(agent_name: str, river: str, raw_output: str, duration_seconds: float = 0.0):
    """Post-run hooks: save memory + persist log + check handoffs + track cost.

    Called AFTER every agent run completes.
    """
    # Save daily summary memory
    try:
        from core.memory import save_memory
        summary = raw_output[:500] if raw_output else "Run completed with no output"
        save_memory(agent_name, "daily_summary", {
            "summary": summary,
            "output_length": len(raw_output) if raw_output else 0,
        }, river=river)
    except Exception as e:
        logging.debug("[AVO] Memory save skipped for %s: %s", agent_name, e)

    # Persist to agent_logs so COO can see this run.
    # Original 14 agents already call persist_log inside their run functions.
    # The 9 new AVO agents (Randy/Brenda/Darrell/Tammy/Wade/Debra/Sterling/
    # Clint/Sherry) and Axiom rely entirely on this call to be visible.
    try:
        log_type = LOG_TYPES.get(agent_name, "avo_run")
        content_to_log = raw_output if raw_output else f"{agent_name} run completed at {datetime.datetime.now(CST).isoformat()}"
        persist_log(agent_name, log_type, content_to_log)
    except Exception as e:
        # Bumped from debug to warning so failures are visible in Railway logs
        logging.warning("[AVO] persist_log call failed for %s: %s", agent_name, e)

    # Check for handoff triggers based on agent output
    try:
        _check_handoff_triggers(agent_name, river, raw_output)
    except Exception as e:
        logging.debug("[AVO] Handoff check skipped for %s: %s", agent_name, e)

    # Estimate and log cost (rough estimate based on output length)
    try:
        from core.cost_tracker import log_run_cost
        # Estimate tokens: ~4 chars per token for English text
        estimated_output_tokens = len(raw_output) // 4 if raw_output else 0
        estimated_input_tokens = estimated_output_tokens * 2  # Rough: input is usually ~2x output
        model = os.environ.get("LLM_MODEL", "claude-sonnet-4-6")
        log_run_cost(
            agent_name=agent_name,
            river=river,
            model=model,
            input_tokens=estimated_input_tokens,
            output_tokens=estimated_output_tokens,
            run_duration_seconds=duration_seconds,
        )
    except Exception as e:
        logging.debug("[AVO] Cost tracking skipped for %s: %s", agent_name, e)


def _check_handoff_triggers(agent_name: str, river: str, raw_output: str):
    """Check if an agent's output should trigger a handoff to another agent.

    Wired handoff rules:
      Atlas → Ryan Data (dealer brief completed)
      Zoe → Review Queue (content produced, needs review)
      Debra → Wade (content calendar with tools mentioned)
      Clint → Sherry (VERA component completed)
      Tyler → Jennifer (3+ new prospects)
    """
    from core.handoff import create_handoff

    output_lower = (raw_output or "").lower()

    if agent_name == "atlas" and any(kw in output_lower for kw in ["dealer brief", "dealership", "profile"]):
        create_handoff("atlas", "ryan_data", river, "dealer_brief",
                       {"summary": raw_output[:300]}, priority="high")

    elif agent_name == "zoe" and any(kw in output_lower for kw in ["content", "blog", "post", "article"]):
        create_handoff("zoe", "zoe", river, "content_review",
                       {"content_preview": raw_output[:300], "status": "pending_review"}, priority="medium")

    elif agent_name == "debra" and any(kw in output_lower for kw in ["outline", "calendar", "video"]):
        create_handoff("debra", "wade_ae", river, "sponsor_check",
                       {"tools_mentioned": raw_output[:300]}, priority="medium")

    elif agent_name == "clint" and any(kw in output_lower for kw in ["vera", "scoring", "component", "build"]):
        create_handoff("clint", "sherry", river, "ui_component",
                       {"technical_spec": raw_output[:300]}, priority="high")

    elif agent_name == "tyler" and output_lower.count("prospect") >= 3:
        create_handoff("tyler", "jennifer", river, "prospect_alert",
                       {"prospect_summary": raw_output[:300],
                        "message": "Prepare onboarding context for these verticals in case they convert"},
                       priority="medium")


def _avo_wrap_run(agent_name: str, river: str, run_fn):
    """Universal intelligence wrapper for any agent run function.

    Injects memory + directives + handoffs before the run,
    drains pending cockpit handoffs FIRST so client/cockpit-routed work
    always goes before the daily self-content batch, then saves memory +
    estimates cost.
    """
    import time as _time
    # Pre-run: build intelligence context (logged but not injected into CrewAI
    # task descriptions — that would require refactoring each run function.
    # Instead, the context is logged and available for Axiom's nightly analysis.)
    try:
        ctx = _avo_pre_run_context(agent_name)
        if ctx:
            logging.info("[AVO] %s pre-run context: %s", agent_name, ctx[:200])
    except Exception:
        pass

    # Drain pending cockpit handoffs FIRST. Without this, cockpit flags land
    # in agent_handoffs and never execute because run_fn() is hard-coded for
    # the daily self-content path. One handoff failure does not block the
    # others or the daily run.
    try:
        from services.handoff_consumer import drain_handoffs_for_agent
        drain_stats = drain_handoffs_for_agent(agent_name)
        if drain_stats["claimed"] > 0:
            logging.info(
                "[AVO] %s drained handoffs: claimed=%d completed=%d failed=%d",
                agent_name,
                drain_stats["claimed"],
                drain_stats["completed"],
                drain_stats["failed"],
            )
    except Exception as e:
        logging.warning("[AVO] %s handoff drain raised: %s", agent_name, e)

    start = _time.time()
    result = run_fn()
    duration = _time.time() - start

    # Post-run: save memory + track cost
    raw_output = ""
    if isinstance(result, dict):
        raw_output = json.dumps(result, default=str)[:2000]
    elif isinstance(result, str):
        raw_output = result[:2000]
    _avo_post_run(agent_name, river, raw_output, duration)

    return result


def _build_ceo_kpi_context(business_key: str) -> str:
    """Build a deterministic KPI snapshot for CEO operating briefs."""
    try:
        summary_30 = get_revenue_summary(business_key=business_key, days=30)
        daily_7 = get_daily_metrics(business_key=business_key, days=7)
        context = {
            "business_key": business_key,
            "summary_30d": summary_30,
            "daily_metrics_7d": daily_7,
        }
        return json.dumps(context, indent=2)
    except Exception as e:
        logging.error(f"[Guardrail] KPI context build failed for {business_key}: {e}")
        return json.dumps({"business_key": business_key, "error": str(e)}, indent=2)


def _enforce_ceo_operating_brief(agent_name: str, output_text: str) -> str:
    """Reject briefs that are not CEO operating scorecards.

    We require business-operating sections to prevent generic industry-news briefs.
    """
    lower = (output_text or "").lower()
    required_signals = [
        "revenue",
        "pipeline",
        "customer",
        "team",
        "brand",
        "priority",
        "today",
        "message to founder",
        "physical-world",
    ]
    missing = [token for token in required_signals if token not in lower]

    if not missing:
        return output_text

    logging.error(
        f"[Guardrail] {agent_name} briefing rejected: missing operating sections {missing}."
    )
    return (
        "OPERATING BRIEF FAILURE: Briefing blocked because it was not CEO-operations focused.\n\n"
        f"Missing sections: {', '.join(missing)}\n\n"
        "Required sections for future runs:\n"
        "1) Revenue and cash-impact actions\n"
        "2) Pipeline build + conversion blockers\n"
        "3) Customer satisfaction + retention actions\n"
        "4) Team execution + accountability\n"
        "5) Brand awareness/consideration/conversion actions\n"
        "6) Top 3 priorities for today with owners and deadlines\n"
        "7) Message to Founder (plain-English update + decisions needed)\n"
        "8) Physical-world CEO actions (in-person, events, partnerships, recruiting, client visits)\n"
        "Do not default to generic industry headlines.\n"
    )


# ── Agent Registry ───────────────────────────────────────────────────────────

AGENTS = {
    # The AI Phone Guy
    "alex": alex,
    "tyler": tyler,
    "zoe": zoe,
    "jennifer": jennifer,
    "randy": randy,
    # Worship Digital
    "dek": dek,
    "marcus": marcus,
    "sofia": sofia,
    "carlos": carlos,
    "nova": nova,
    "brenda": brenda,
    # Automotive Intelligence
    "michael_meta": michael_meta,
    "ryan_data": ryan_data,
    "chase": chase,
    "atlas": atlas,
    "phoenix": phoenix,
    "darrell": darrell,
    # Agent Empire
    "debra": debra,
    "wade_ae": wade_agent,
    "tammy_ae": tammy_agent,
    "sterling": sterling,
    # CustomerAdvocate
    "clint": clint,
    "sherry": sherry,
}

# Maps each agent to its log_type label (matches log file naming)
LOG_TYPES = {
    "alex":         "briefing",
    "dek":          "briefing",
    "michael_meta": "briefing",
    "tyler":        "prospecting",
    "marcus":       "prospecting",
    "ryan_data":    "prospecting",
    "zoe":          "content",
    "sofia":        "content",
    "chase":        "content",
    "jennifer":     "retention",
    "carlos":       "retention",
    "nova":         "intelligence",
    "atlas":        "intel",
    "phoenix":      "delivery",
    "randy":        "revops",
    "brenda":       "revops",
    "darrell":      "revops",
    "debra":        "content",
    "wade_ae":      "bizdev",
    "tammy_ae":     "community",
    "clint":        "build",
    "sherry":       "design",
    "sterling":     "web",
    "axiom":        "ceo_orchestration",
}

BUSINESSES = {
    "aiphoneguy": {
        "name": "The AI Phone Guy",
        "agents": ["alex", "tyler", "zoe", "jennifer", "randy"],
    },
    "callingdigital": {
        "name": "Worship Digital",
        "agents": ["dek", "marcus", "sofia", "carlos", "nova", "brenda"],
    },
    "autointelligence": {
        "name": "Automotive Intelligence",
        "agents": ["michael_meta", "ryan_data", "chase", "atlas", "phoenix", "darrell"],
    },
    "agentempire": {
        "name": "Agent Empire",
        "agents": ["debra", "wade_ae", "tammy_ae", "sterling"],
    },
    "customeradvocate": {
        "name": "Wend",          # renamed 2026-08-24; key kept so historical rows resolve
        "agents": ["clint", "sherry"],
    },
    "bookd": {
        "name": "Book'd",
        "agents": [],            # co-owned with Ryan; no CrewAI sales agents of its own
    },
}

# Maps agents to their business key for revenue tracking
AGENT_BUSINESS_KEY = {}
for biz_key, biz in BUSINESSES.items():
    for agent_id in biz["agents"]:
        AGENT_BUSINESS_KEY[agent_id] = biz_key


# ── GHL Configuration Check ─────────────────────────────────────────────────

def _crm_ready_for(business_key: str, agent_name: str) -> bool:
    """Check if mapped CRM provider has required credentials."""
    provider = resolve_provider(business_key=business_key, agent_name=agent_name)
    return provider_ready(provider)


def _provider_email_capability(provider: str) -> Dict[str, Any]:
    """Return whether this provider supports outbound email in current codebase."""
    p = (provider or "").strip().lower()
    mode = email_delivery_mode()
    if mode == "unified":
        # In unified mode each provider maps to a specific business key for per-business
        # MAIL_FROM_<SUFFIX> / RESEND_API_KEY_<SUFFIX> lookups.
        _provider_business_map = {
            "ghl": "aiphoneguy",
            "twenty": "callingdigital",  # WD; AvI + Book'd ride per-business workspace via twenty.py
        }
        bk = _provider_business_map.get(p, "")
        ready = unified_email_ready(bk)
        return {
            "provider": p or "unknown",
            "email_supported": True,
            "email_send_ready": ready,
            "missing_requirements": [] if ready else [
                "RESEND_API_KEY",
                f"MAIL_FROM_{bk.upper() if bk else '<BUSINESSKEY>'} (verified sender address)",
            ],
            "notes": "Unified delivery mode is enabled. All providers send via Resend HTTP API.",
        }
    if p == "ghl":
        return {
            "provider": "ghl",
            "email_supported": True,
            "email_send_ready": SETTINGS.ghl_ready,
            "missing_requirements": [] if SETTINGS.ghl_ready else ["GHL_API_KEY", "GHL_LOCATION_ID"],
            "notes": "Requires a connected sending mailbox inside GHL; API cannot verify mailbox state.",
        }
    if p == "twenty":
        # Twenty has no native transactional-email surface; email send rides
        # the unified-email path (Resend) per-business via MAIL_FROM_<SUFFIX>.
        return {
            "provider": "twenty",
            "email_supported": False,
            "email_send_ready": False,
            "missing_requirements": [],
            "notes": "Twenty has no transactional-email API. Set EMAIL_DELIVERY_MODE=unified to send via Resend.",
        }
    return {
        "provider": p or "unknown",
        "email_supported": False,
        "email_send_ready": False,
        "missing_requirements": ["Unsupported provider mapping"],
        "notes": "Provider is not recognized by the CRM router.",
    }


def _sales_preflight_report() -> Dict[str, Any]:
    """Build provider + agent-level readiness report for sales execution."""
    providers = ("ghl", "twenty")
    by_provider: Dict[str, Any] = {}
    mode = email_delivery_mode()
    overall_ready = True

    for provider in providers:
        creds_ready = provider_ready(provider)
        email_cap = _provider_email_capability(provider)
        missing = []
        if not creds_ready:
            if provider == "ghl":
                missing.extend(["GHL_API_KEY", "GHL_LOCATION_ID"])
            elif provider == "twenty":
                missing.extend(["TWENTY_WD_API_KEY or TWENTY_AVI_API_KEY or TWENTY_BOOKD_API_KEY"])
        for item in email_cap.get("missing_requirements", []):
            if item not in missing:
                missing.append(item)

        ready = bool(creds_ready and email_cap.get("email_send_ready", False))
        overall_ready = overall_ready and ready
        by_provider[provider] = {
            "credentials_ready": creds_ready,
            "email_supported": email_cap.get("email_supported", False),
            "email_send_ready": email_cap.get("email_send_ready", False),
            "missing_requirements": missing,
            "notes": email_cap.get("notes", ""),
        }

    sales_agents = []
    for agent_id in ("tyler", "marcus", "ryan_data"):
        business_key = AGENT_BUSINESS_KEY.get(agent_id, "")
        provider = resolve_provider(business_key=business_key, agent_name=agent_id)
        provider_row = by_provider.get(provider, _provider_email_capability(provider))
        sales_agents.append(
            {
                "agent_id": agent_id,
                "business_key": business_key,
                "routed_provider": provider,
                "provider_ready": provider_row.get("credentials_ready", False),
                "email_ready": provider_row.get("email_send_ready", False),
            }
        )

    unified_sender = {
        "email_delivery_mode": mode,
        "ready": unified_email_ready() if mode == "unified" else None,
        "required_vars": [
            "RESEND_API_KEY",
            "MAIL_FROM (or MAIL_FROM_<BUSINESSKEY> per business)",
        ],
    }

    return {
        "overall_ready": overall_ready,
        "email_delivery_mode": mode,
        "unified_sender": unified_sender,
        "by_provider": by_provider,
        "sales_agents": sales_agents,
    }


# ── Pit Wall Telemetry ───────────────────────────────────────────────────────

PITWALL_AGENT_META: Dict[str, Dict[str, str]] = {
    "alex": {"name": "Alex", "role": "CEO", "lane": "Executive Control", "team_id": "aiphoneguy"},
    "tyler": {"name": "Tyler", "role": "Head of Sales", "lane": "Pipeline", "team_id": "aiphoneguy"},
    "zoe": {"name": "Zoe", "role": "Head of Marketing", "lane": "Demand Engine", "team_id": "aiphoneguy"},
    "jennifer": {"name": "Jennifer", "role": "Head of Client Success", "lane": "Retention", "team_id": "aiphoneguy"},
    "michael_meta": {"name": "Michael Meta", "role": "CEO", "lane": "Executive Control", "team_id": "autointelligence"},
    "chase": {"name": "Chase", "role": "Chief Revenue Officer", "lane": "Revenue", "team_id": "autointelligence"},
    "atlas": {"name": "Atlas", "role": "Head of Marketing", "lane": "Demand Engine", "team_id": "autointelligence"},
    "ryan_data": {"name": "Ryan", "role": "Research Analyst", "lane": "Intelligence", "team_id": "autointelligence"},
    "phoenix": {"name": "Phoenix", "role": "Implementation Lead", "lane": "Delivery", "team_id": "autointelligence"},
    "dek": {"name": "Dek", "role": "CEO", "lane": "Executive Control", "team_id": "callingdigital"},
    "marcus": {"name": "Marcus", "role": "Head of Sales", "lane": "Pipeline", "team_id": "callingdigital"},
    "carlos": {"name": "Carlos", "role": "Head of Content and Creative", "lane": "Creative", "team_id": "callingdigital"},
    "sofia": {"name": "Sofia", "role": "Head of Client Success", "lane": "Retention", "team_id": "callingdigital"},
    "nova": {"name": "Nova", "role": "Implementation Director", "lane": "Systems", "team_id": "callingdigital"},
    "randy": {"name": "Randy", "role": "RevOps Agent", "lane": "Revenue Operations", "team_id": "aiphoneguy"},
    "brenda": {"name": "Brenda", "role": "RevOps Agent", "lane": "Revenue Operations", "team_id": "callingdigital"},
    "darrell": {"name": "Darrell", "role": "RevOps Agent", "lane": "Revenue Operations", "team_id": "autointelligence"},
    "debra": {"name": "Debra", "role": "Producer Agent", "lane": "Content", "team_id": "agentempire"},
    "wade_ae": {"name": "Wade", "role": "Biz Dev Agent", "lane": "Sponsor Outreach", "team_id": "agentempire"},
    "tammy_ae": {"name": "Tammy", "role": "Community Agent", "lane": "Engagement", "team_id": "agentempire"},
    "sterling": {"name": "Sterling", "role": "Web Agent", "lane": "Web", "team_id": "agentempire"},
    "clint": {"name": "Clint", "role": "Technical Builder", "lane": "Engineering", "team_id": "customeradvocate"},
    "sherry": {"name": "Sherry", "role": "Web Design Agent", "lane": "Design", "team_id": "customeradvocate"},
}


def _pitwall_team_ids() -> List[str]:
    return ["aiphoneguy", "autointelligence", "callingdigital", "agentempire", "customeradvocate"]


def _pitwall_display_name(agent_id: str) -> str:
    meta = PITWALL_AGENT_META.get(agent_id, {})
    return meta.get("name", agent_id.replace("_", " ").title())


def _iso_now() -> str:
    return datetime.datetime.now(CST).isoformat()


def _safe_ratio(numerator: float, denominator: float) -> float:
    if denominator <= 0:
        return 0.0
    return round((numerator / denominator) * 100, 2)


def _fetch_recent_runs_by_agent() -> Dict[str, str]:
    if not DATABASE_URL:
        return {}
    try:
        rows = fetch_all(
            """
            SELECT agent_name, MAX(created_at)
            FROM agent_logs
            GROUP BY agent_name
            """
        )
    except Exception:
        return {}
    output: Dict[str, str] = {}
    for row in rows:
        agent_name, created_at = row
        if agent_name:
            output[str(agent_name)] = str(created_at)
    return output


def _latest_log_for_agent(agent_id: str) -> Optional[str]:
    if not DATABASE_URL:
        return None
    try:
        rows = fetch_all(
            """
            SELECT content
            FROM agent_logs
            WHERE agent_name = %s
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (agent_id,),
        )
    except Exception:
        return None
    if not rows:
        return None
    return str(rows[0][0] or "")


def _extract_signal_lines(text: Optional[str], limit: int = 4) -> List[str]:
    if not text:
        return []
    lines: List[str] = []
    for raw in text.splitlines():
        line = raw.strip().lstrip("-*").strip()
        if not line:
            continue
        if line.lower().startswith(("#", "http", "agent:", "role:")):
            continue
        if len(line) < 16:
            continue
        lines.append(line)
        if len(lines) >= limit:
            break
    return lines


def _derive_status_from_last_run(last_run_iso: Optional[str]) -> str:
    if not last_run_iso:
        return "red"
    try:
        run_dt = datetime.datetime.fromisoformat(last_run_iso.replace("Z", "+00:00"))
        if run_dt.tzinfo is None:
            run_dt = CST.localize(run_dt)
    except Exception:
        return "amber"
    delta = datetime.datetime.now(pytz.utc) - run_dt.astimezone(pytz.utc)
    hours = delta.total_seconds() / 3600.0
    if hours <= 4:
        return "green"
    if hours <= 24:
        return "amber"
    return "red"


def _artifact_pipeline_counts() -> Dict[str, int]:
    if not DATABASE_URL:
        return {
            "artifact_created": 0,
            "risk_gate": 0,
            "approval_queue": 0,
            "dispatch": 0,
        }
    try:
        rows = fetch_all(
            """
            SELECT status, COUNT(*)
            FROM artifacts
            GROUP BY status
            """
        )
    except Exception:
        return {
            "artifact_created": 0,
            "risk_gate": 0,
            "approval_queue": 0,
            "dispatch": 0,
        }

    counts = {str(status): int(count) for status, count in rows}
    dispatch_total = counts.get("delivered", 0) + counts.get("dispatch_failed", 0) + counts.get("failed", 0)
    approval_total = counts.get("pending_approval", 0) + counts.get("escalated", 0)
    return {
        "artifact_created": sum(counts.values()),
        "risk_gate": counts.get("auto_approved", 0) + approval_total,
        "approval_queue": approval_total,
        "dispatch": dispatch_total,
    }


def _team_revenue_kpis(team_id: str) -> Dict[str, Any]:
    summary = get_revenue_summary(business_key=team_id, days=30) or {}
    daily = get_daily_metrics(business_key=team_id, days=7) or []

    prospects = int(summary.get("prospect_created", 0) or 0)
    emails = int(summary.get("email_sent", 0) or 0)
    replies = int(summary.get("email_replied", 0) or 0)
    demos = int(summary.get("demo_booked", 0) or 0)
    closed = int(summary.get("deal_closed", 0) or 0)
    open_opps = max(demos - closed, 0)

    return {
        "open_opps": open_opps,
        "reply_rate": _safe_ratio(replies, emails),
        "win_rate": _safe_ratio(closed, demos),
        "raw": {
            "prospects": prospects,
            "emails": emails,
            "replies": replies,
            "demos": demos,
            "closed": closed,
        },
        "pipeline_activity": daily,
    }


def _fetch_railway_status() -> Dict[str, Any]:
    public_domain = (os.getenv("RAILWAY_PUBLIC_DOMAIN") or "").strip()
    app_url = f"https://{public_domain}" if public_domain else ""
    health_url = f"{app_url}/health" if app_url else ""

    health_ok = False
    health_payload: Dict[str, Any] = {}
    if health_url:
        resp = request_with_retry(
            provider="railway",
            operation="health",
            method="GET",
            url=health_url,
            timeout=8,
            max_attempts=2,
        )
        if resp.ok and isinstance(resp.data, dict):
            health_ok = True
            health_payload = resp.data

    return {
        "project": os.getenv("RAILWAY_PROJECT_NAME", ""),
        "environment": os.getenv("RAILWAY_ENVIRONMENT_NAME", os.getenv("RAILWAY_ENVIRONMENT", "")),
        "service": os.getenv("RAILWAY_SERVICE_NAME", ""),
        "public_domain": public_domain,
        "service_url": os.getenv("RAILWAY_SERVICE_PAPERCLIP_URL", "") or app_url,
        "health_ok": health_ok,
        "health": health_payload,
        "last_checked_at": _iso_now(),
    }


def _ghl_live_metrics() -> Dict[str, Any]:
    if not SETTINGS.ghl_ready:
        return {"available": False, "reason": "credentials_missing"}

    headers = {
        "Authorization": f"Bearer {os.getenv('GHL_API_KEY', '').strip()}",
        "Content-Type": "application/json",
        "Version": "2021-07-28",
    }
    location_id = os.getenv("GHL_LOCATION_ID", "").strip()
    pipeline_id = os.getenv("GHL_PIPELINE_ID", "").strip()
    base = "https://services.leadconnectorhq.com"

    contacts_total: Optional[int] = None
    opportunities_total: Optional[int] = None
    workflows_active: Optional[int] = None
    tags_seen: Optional[int] = None

    contacts_resp = request_with_retry(
        provider="ghl",
        operation="contacts_count",
        method="GET",
        url=f"{base}/contacts/",
        headers=headers,
        params={"locationId": location_id, "limit": 100},
        timeout=10,
        max_attempts=2,
    )
    if contacts_resp.ok and isinstance(contacts_resp.data, dict):
        contacts = contacts_resp.data.get("contacts", []) or []
        contacts_total = int(contacts_resp.data.get("total", len(contacts)) or len(contacts))
        tag_set = set()
        for c in contacts:
            for t in c.get("tags", []) or []:
                if isinstance(t, str) and t.strip():
                    tag_set.add(t.strip().lower())
        tags_seen = len(tag_set)

    if pipeline_id:
        opp_resp = request_with_retry(
            provider="ghl",
            operation="opportunities",
            method="GET",
            url=f"{base}/opportunities/search",
            headers=headers,
            params={"location_id": location_id, "pipeline_id": pipeline_id},
            timeout=10,
            max_attempts=2,
        )
        if opp_resp.ok and isinstance(opp_resp.data, dict):
            opportunities = opp_resp.data.get("opportunities", []) or []
            opportunities_total = len(opportunities)

    wf_resp = request_with_retry(
        provider="ghl",
        operation="workflows",
        method="GET",
        url=f"{base}/workflows/",
        headers=headers,
        params={"locationId": location_id},
        timeout=10,
        max_attempts=2,
    )
    if wf_resp.ok and isinstance(wf_resp.data, dict):
        workflows = wf_resp.data.get("workflows", []) or wf_resp.data.get("data", []) or []
        workflows_active = len(workflows)

    rev = _team_revenue_kpis("aiphoneguy")
    return {
        "available": True,
        "contacts_enrolled": contacts_total,
        "active_workflows": workflows_active,
        "reply_rate": rev["reply_rate"],
        "tag_count_seen": tags_seen,
        "pipeline_open": opportunities_total,
    }


def _crm_live_metrics(team_id: str, provider: str) -> Dict[str, Any]:
    p = (provider or "").strip().lower()
    if p == "ghl":
        return _ghl_live_metrics()
    # Twenty live-metrics not yet wired (per-workspace REST cost; rev KPIs
    # come from the prospect-side tracking in agent_run_costs + persona_runs
    # instead). HubSpot + Attio metric paths retired 2026-06-27 alongside
    # their writer deletion.
    return {"available": False, "reason": f"unsupported_provider:{p}"}


def _team_bottlenecks(team_id: str, provider: str) -> List[Dict[str, str]]:
    preflight = _sales_preflight_report()
    provider_row = (preflight.get("by_provider") or {}).get(provider, {})
    rows: List[Dict[str, str]] = []

    for missing in provider_row.get("missing_requirements", []) or []:
        rows.append({"level": "red", "message": f"Missing credential or scope: {missing}"})

    artifacts = _artifact_pipeline_counts()
    if artifacts["approval_queue"] > 0:
        rows.append({"level": "amber", "message": f"{artifacts['approval_queue']} artifacts waiting in approval queue"})

    if not rows:
        rows.append({"level": "green", "message": "No active blockers detected from live telemetry."})
    return rows


def _agent_artifact_risk_summary(agent_id: str) -> Dict[str, int]:
    """Return artifact risk counts for a specific agent from persisted artifacts."""
    if not DATABASE_URL:
        return {"pending": 0, "escalated": 0, "failed": 0}
    try:
        rows = fetch_all(
            """
            SELECT status, COUNT(*)
            FROM artifacts
            WHERE agent_id = %s
            GROUP BY status
            """,
            (agent_id,),
        )
    except Exception:
        return {"pending": 0, "escalated": 0, "failed": 0}

    counts = {str(status): int(count) for status, count in rows}
    return {
        "pending": counts.get("pending_approval", 0),
        "escalated": counts.get("escalated", 0),
        "failed": counts.get("failed", 0) + counts.get("dispatch_failed", 0),
    }


def _agent_risk_flags(team_id: str, agent_id: str, last_run: Optional[str]) -> List[str]:
    """Compute deterministic risk flags from live system telemetry."""
    flags: List[str] = []

    team_agents = BUSINESSES.get(team_id, {}).get("agents", [])
    provider = resolve_provider(team_id, agent_id if agent_id in team_agents else (team_agents[0] if team_agents else ""))
    preflight = _sales_preflight_report()
    provider_row = (preflight.get("by_provider") or {}).get(provider, {})

    for missing in provider_row.get("missing_requirements", []) or []:
        flags.append(f"Provider readiness issue: missing {missing}")

    risk_counts = _agent_artifact_risk_summary(agent_id)
    if risk_counts["escalated"] > 0:
        flags.append(f"{risk_counts['escalated']} escalated artifacts require explicit sign-off")
    if risk_counts["pending"] > 0:
        flags.append(f"{risk_counts['pending']} artifacts are waiting in approval queue")
    if risk_counts["failed"] > 0:
        flags.append(f"{risk_counts['failed']} artifact dispatch failures detected")

    if _derive_status_from_last_run(last_run) == "red":
        flags.append("Agent run freshness is stale (>24h) based on latest run telemetry")

    if not flags:
        flags.append("No active risk flags from live telemetry.")
    return flags


def _agent_grounded_focus_and_actions(
    team_id: str,
    agent_id: str,
    last_run: Optional[str],
) -> Dict[str, List[str]]:
    """Build focus/actions from measurable sources only (no narrative log parsing)."""
    team_kpis = _team_revenue_kpis(team_id)
    raw = team_kpis.get("raw", {})
    artifacts = _agent_artifact_risk_summary(agent_id)
    pipeline = _artifact_pipeline_counts()
    role = PITWALL_AGENT_META.get(agent_id, {}).get("role", "")
    status = _derive_status_from_last_run(last_run)

    team_agents = BUSINESSES.get(team_id, {}).get("agents", [])
    provider = resolve_provider(team_id, agent_id if agent_id in team_agents else (team_agents[0] if team_agents else ""))
    preflight = _sales_preflight_report()
    provider_row = (preflight.get("by_provider") or {}).get(provider, {})
    missing = provider_row.get("missing_requirements", []) or []

    focus: List[str] = [
        f"Open opportunities: {team_kpis.get('open_opps', 0)} (30d).",
        (
            f"Reply rate: {team_kpis.get('reply_rate', 0.0)}% "
            f"from {raw.get('replies', 0)} replies / {raw.get('emails', 0)} emails."
        ),
        (
            f"Win rate: {team_kpis.get('win_rate', 0.0)}% "
            f"from {raw.get('closed', 0)} closed / {raw.get('demos', 0)} demos."
        ),
        (
            f"Agent artifact load: pending {artifacts['pending']}, "
            f"escalated {artifacts['escalated']}, failed {artifacts['failed']}."
        ),
    ]

    if "Sales" in role or "Revenue" in role or role == "CEO":
        focus.append(f"Prospecting volume (30d): {raw.get('prospects', 0)} prospects created.")
    if "Marketing" in role:
        focus.append(f"Email output (30d): {raw.get('emails', 0)} sends tracked.")
    if "Client Success" in role or "Implementation" in role:
        focus.append(f"Approval queue pressure: {pipeline.get('approval_queue', 0)} items system-wide.")

    actions: List[str] = []
    if missing:
        actions.extend([f"Resolve provider requirement: {item}." for item in missing[:3]])
    if artifacts["escalated"] > 0:
        actions.append(f"Review and sign off {artifacts['escalated']} escalated artifacts.")
    if artifacts["pending"] > 0:
        actions.append(f"Process {artifacts['pending']} pending approval artifacts.")
    if artifacts["failed"] > 0:
        actions.append(f"Investigate {artifacts['failed']} failed dispatch events.")
    if status == "red":
        actions.append("Trigger immediate run-now for this lane (last run stale >24h).")

    if not actions:
        actions = [
            (
                f"Maintain cadence: keep reply rate >= {team_kpis.get('reply_rate', 0.0)}% "
                f"with current tracked volume ({raw.get('emails', 0)} emails)."
            ),
            "No urgent remediation actions required from live telemetry.",
        ]

    return {
        "focus": focus[:5],
        "next_actions": actions[:5],
    }



# ── Revenue Pipeline Helper ─────────────────────────────────────────────────

def _execute_sales_pipeline(agent_name: str, raw_output: str, business_key: str):
    """
    Universal sales pipeline executor. Takes any sales agent's output and:
    1. Parses prospects with email engine
    2. Routes to mapped CRM (GHL / HubSpot / Attio)
    3. Sends first-touch cold emails when CRM/provider supports it
    4. Creates opportunities/pipeline records when CRM/provider supports it
    5. Tracks all revenue events
    """
    provider = resolve_provider(business_key=business_key, agent_name=agent_name)
    if not _crm_ready_for(business_key, agent_name):
        logging.info(
            f"[Pipeline] Skipping CRM push for {agent_name} — provider={provider} not configured."
        )
        return {
            "status": "skipped",
            "reason": "crm_not_configured",
            "crm_provider": provider,
            "parsed_prospects": 0,
            "crm_created": 0,
            "duplicate_skipped": 0,
            "ghl_created": 0,
            "emails_attempted": 0,
            "emails_sent": 0,
            "emails_failed": 0,
            "provider_not_email_capable": 0,
            "failed": 0,
        }

    try:
        prospects = parse_prospects(raw_output, agent_name=agent_name)
        raw_preview = (raw_output or "")[:400].replace("\n", " ")
        if not prospects:
            logging.warning(f"[Pipeline] No prospects parsed from {agent_name}'s output.")
            return {
                "status": "ok",
                "parsed_prospects": 0,
                "crm_provider": provider,
                "crm_created": 0,
                "duplicate_skipped": 0,
                "ghl_created": 0,
                "emails_attempted": 0,
                "emails_sent": 0,
                "emails_failed": 0,
                "provider_not_email_capable": 0,
                "failed": 0,
                "raw_preview": raw_preview,
            }

        # ── ICP validation: discard off-profile prospects ──
        prospects, icp_discarded = validate_and_filter_prospects(prospects, agent_name)
        if not prospects:
            logging.warning(f"[Pipeline] All prospects discarded by ICP for {agent_name}.")
            return {
                "status": "ok",
                "parsed_prospects": len(icp_discarded),
                "icp_discarded": len(icp_discarded),
                "crm_provider": provider,
                "crm_created": 0,
                "duplicate_skipped": 0,
                "ghl_created": 0,
                "emails_attempted": 0,
                "emails_sent": 0,
                "emails_failed": 0,
                "provider_not_email_capable": 0,
                "failed": 0,
                "raw_preview": raw_preview,
            }

        # ── Contact enrichment: fill gaps via web search ──
        # 2026-08-31 (Michael): enrich ONLY prospects missing an email. The old
        # only_missing_email=False enriched EVERY parsed prospect (~160 Tavily
        # searches/day, 4,920/4,000 August credits, paygo overage billed) while
        # the pipeline's output wasn't passing the SDR gate downstream -- paying
        # to polish rejects. Flip back only after gate-pass rate recovers.
        prospects = enrich_prospects(prospects, only_missing_email=True)

        # ── Tech stack enrichment: score AI-readiness via Bloomberry (Ryan only) ──
        if agent_name == "ryan_data" and bloomberry_ready():
            prospects = enrich_prospects_tech(prospects)
            # Filter out dealerships already using AI (Bloomberry verdict = "exclude")
            before_count = len(prospects)
            excluded = [p for p in prospects if p.get("tech_verdict") == "exclude"]
            prospects = [p for p in prospects if p.get("tech_verdict") != "exclude"]
            if excluded:
                logging.info(
                    "[Bloomberry] Filtered %d/%d prospects (already using AI): %s",
                    len(excluded), before_count,
                    ", ".join(p.get("business_name", "") for p in excluded),
                )
            # Inject Bloomberry pain points as trigger_event for outreach
            for p in prospects:
                pain = p.get("tech_pain_points", [])
                if pain and not p.get("trigger_event"):
                    p["trigger_event"] = ". ".join(pain[:2])
                verdict = p.get("tech_verdict", "")
                if verdict in ("prime", "strong") and not p.get("verified_fact"):
                    p["verified_fact"] = p.get("tech_reason", "")

        crm_provider, crm_results = push_prospects_to_crm(
            prospects,
            source_agent=agent_name,
            business_key=business_key,
        )

        created = 0
        duplicate_skipped = 0
        emails_attempted = 0
        emails_sent = 0
        emails_failed = 0
        workflow_touched = 0
        provider_not_email_capable = 0
        email_capability_reason = ""
        email_capability = _provider_email_capability(crm_provider)
        if not email_capability.get("email_supported", False):
            provider_not_email_capable = len(crm_results)
            email_capability_reason = f"email_not_supported_provider:{crm_provider}"

        failed = 0
        failure_samples = []
        for r in crm_results:
            if r.get("status") == "created":
                created += 1
                track_event(
                    "prospect_created", business_key, agent_name,
                    contact_id=r.get("contact_id", ""),
                    monetary_value={"tyler": 482, "marcus": 2500, "ryan_data": 2500}.get(agent_name, 0),
                    metadata={"business_name": r.get("business_name")},
                )
                if r.get("template_key"):
                    track_event(
                        "email_template_applied", business_key, agent_name,
                        contact_id=r.get("contact_id", ""),
                        metadata={
                            "business_name": r.get("business_name"),
                            "template_key": r.get("template_key", ""),
                            "template_valid": bool(r.get("template_valid", True)),
                            "template_issues": r.get("template_issues", []),
                        },
                    )
            if r.get("status") == "duplicate_skipped":
                duplicate_skipped += 1
            if r.get("workflow_touched"):
                workflow_touched += 1
            if r.get("email_attempted"):
                emails_attempted += 1
            if r.get("email_sent"):
                emails_sent += 1
                track_event(
                    "email_sent", business_key, agent_name,
                    contact_id=r.get("contact_id", ""),
                    metadata={
                        "business_name": r.get("business_name"),
                        "email": (r.get("contact_email") or "").lower().strip(),
                        "template_key": r.get("template_key", ""),
                    },
                )
            if r.get("email_attempted") and not r.get("email_sent"):
                emails_failed += 1
            if r.get("status") == "failed":
                failed += 1
                if len(failure_samples) < 3:
                    failure_samples.append(
                        {
                            "business_name": r.get("business_name", ""),
                            "error": r.get("error", ""),
                        }
                    )

        logging.info(
            f"[Pipeline] {agent_name}: {created}/{len(prospects)} records created in {crm_provider}, "
            f"{workflow_touched} workflow-ready, {emails_sent} emails sent."
        )
        return {
            "status": "ok",
            "parsed_prospects": len(prospects),
            "icp_discarded": len(icp_discarded),
            "crm_provider": crm_provider,
            "crm_created": created,
            "workflow_touched": workflow_touched,
            "duplicate_skipped": duplicate_skipped,
            "ghl_created": created if crm_provider == "ghl" else 0,
            "emails_attempted": emails_attempted,
            "emails_sent": emails_sent,
            "emails_failed": emails_failed,
            "provider_not_email_capable": provider_not_email_capable,
            "email_capability_reason": email_capability_reason,
            "failed": failed,
            "failure_samples": failure_samples,
            "raw_preview": (raw_output or "")[:400].replace("\n", " "),
        }

    except Exception as e:
        logging.error(f"[Pipeline] {agent_name} pipeline failed: {e}")
        return {
            "status": "error",
            "error": f"{type(e).__name__}: {e}",
            "parsed_prospects": 0,
            "crm_provider": provider,
            "crm_created": 0,
            "workflow_touched": 0,
            "duplicate_skipped": 0,
            "ghl_created": 0,
            "emails_attempted": 0,
            "emails_sent": 0,
            "emails_failed": 0,
            "provider_not_email_capable": 0,
            "failed": 0,
        }


def _default_content_cta_url(business_key: str) -> str:
    env_key = f"{(business_key or '').strip().upper()}_PRIMARY_CTA_URL"
    configured = (os.getenv(env_key) or "").strip()
    if configured:
        return configured

    defaults = {
        "callingdigital": "https://calling.digital",
        "autointelligence": "https://automotiveintelligence.io",
        "aiphoneguy": "https://theaiphoneguy.ai",
    }
    return defaults.get((business_key or "").strip().lower(), "")


def _normalize_content_pieces(pieces: List[Dict[str, Any]], business_key: str) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    business_key = (business_key or "").strip().lower()
    cta_url = _default_content_cta_url(business_key)

    for piece in pieces:
        current = dict(piece)
        body = (current.get("body") or "").strip()
        cta = (current.get("cta") or "").strip()
        title = (current.get("title") or "").strip()

        if business_key == "callingdigital":
            # Nova is an internal operator, not the public-facing brand.
            body = body.replace("Nova AI Consulting", "Worship Digital")
            body = body.replace("Nova AI", "Worship Digital")
            cta = cta.replace("Nova AI Consulting", "Worship Digital")
            cta = cta.replace("Nova AI", "Worship Digital")
            title = title.replace("Nova AI Consulting", "Worship Digital")
            title = title.replace("Nova AI", "Worship Digital")

        if cta_url:
            for placeholder in ("[Link]", "[link]", "(link)", "(Link)"):
                body = body.replace(placeholder, cta_url)
                cta = cta.replace(placeholder, cta_url)

        if business_key == "callingdigital" and not cta and cta_url:
            cta = f"Book a free strategy call → {cta_url}"

        current["title"] = title
        current["body"] = body
        current["cta"] = cta
        normalized.append(current)

    return normalized


def _execute_content_pipeline(agent_name: str, raw_output: str, business_key: str):
    """
    Content pipeline executor. Takes any content agent's output and:
    1. Parses into publishable content pieces
    2. Queues in content_queue table for publishing
    3. Tracks content generation events
    """
    try:
        pieces = parse_content_pieces(raw_output, agent_name=agent_name)
        if not pieces:
            logging.info(f"[Content] No publishable pieces parsed from {agent_name}.")
            return {
                "status": "ok",
                "parsed_pieces": 0,
                "queued": 0,
            }

        pieces = _normalize_content_pieces(pieces, business_key)
        queued = queue_content(business_key, agent_name, pieces)
        if queued:
            track_event(
                "content_queued", business_key, agent_name,
                metadata={"pieces_queued": queued, "platforms": [p.get("platform") for p in pieces]},
            )
        logging.info(f"[Content] {agent_name}: {queued} pieces queued for publishing.")
        return {
            "status": "ok",
            "parsed_pieces": len(pieces),
            "queued": queued,
        }

    except Exception as e:
        logging.error(f"[Content] {agent_name} content pipeline failed: {e}")
        return {
            "status": "error",
            "error": f"{type(e).__name__}: {e}",
            "parsed_pieces": 0,
            "queued": 0,
        }


def _execute_retention_pipeline(agent_name: str, raw_output: str, business_key: str):
    """
    Retention pipeline executor. Takes retention agent output and:
    1. Parses into actionable retention/upsell items
    2. Tracks retention events
    3. Logs structured actions for execution
    """
    try:
        actions = parse_retention_actions(raw_output, agent_name=agent_name)
        if not actions:
            logging.info(f"[Retention] No actionable items parsed from {agent_name}.")
            return

        high_urgency = [a for a in actions if a.get("urgency") == "high"]
        for action in actions:
            track_event(
                action.get("action_type", "retention_save"),
                business_key,
                agent_name,
                metadata={
                    "target": action.get("target_description", ""),
                    "urgency": action.get("urgency", "medium"),
                    "subject": action.get("subject", ""),
                },
            )

        # Persist structured retention actions alongside raw log
        today = datetime.datetime.now(CST).strftime("%Y-%m-%d")
        actions_path = os.path.join("logs", f"{agent_name}_actions_{today}.json")
        try:
            import json
            with open(actions_path, "w") as f:
                json.dump(actions, f, indent=2)
        except Exception:
            pass

        logging.info(
            f"[Retention] {agent_name}: {len(actions)} actions tracked "
            f"({len(high_urgency)} high urgency)."
        )

    except Exception as e:
        logging.error(f"[Retention] {agent_name} retention pipeline failed: {e}")


# ── Scheduler ────────────────────────────────────────────────────────────────

# Attach the LiteLLM -> llm_spend_ledger callback once, process-wide, so direct
# litellm.completion calls in tools/ are tracked too (CrewAI agents also register
# it via config/llm.py; registration is idempotent).
try:
    from services.litellm_ledger_hook import register as _register_litellm_ledger
    _register_litellm_ledger()
except Exception as _e:  # pragma: no cover - instrumentation must not block startup
    logging.warning(f"[Paperclip] litellm ledger hook registration failed: {_e}")

scheduler = BackgroundScheduler()


def _job_next_run_str(job) -> str:
    """Safely serialize job next-run time across APScheduler versions."""
    next_run = getattr(job, "next_run_time", None)
    return str(next_run) if next_run else "paused"


QUALITY_SHORT_OUTPUT_CHARS = 80
QUALITY_ERROR_TOKENS = ("error", "exception", "traceback", "failed")


def _compute_quality_snapshot(window_hours: int = 24) -> Dict[str, Any]:
    """Compute a quality snapshot from recent logs + artifact delivery outcomes."""
    if window_hours < 1:
        window_hours = 1

    if not DATABASE_URL:
        return {
            "status": "no_database",
            "message": "DATABASE_URL not configured.",
            "window_hours": window_hours,
        }

    try:
        log_rows = fetch_all(
            """
            SELECT agent_name, COALESCE(content, '')
            FROM agent_logs
            WHERE created_at >= NOW() - make_interval(hours => %s)
            """,
            (window_hours,),
        )

        total_runs = len(log_rows)
        active_agents = len({row[0] for row in log_rows})
        short_outputs = 0
        error_like_outputs = 0

        for _, content in log_rows:
            text = (content or "").strip()
            lower = text.lower()
            if len(text) < QUALITY_SHORT_OUTPUT_CHARS:
                short_outputs += 1
            if any(token in lower for token in QUALITY_ERROR_TOKENS):
                error_like_outputs += 1

        artifact_rows = fetch_all(
            """
            SELECT status, COUNT(*)
            FROM artifacts
            WHERE created_at >= NOW() - make_interval(hours => %s)
            GROUP BY status
            """,
            (window_hours,),
        )
        by_status = {status: int(count) for status, count in artifact_rows}
        delivered = by_status.get("delivered", 0)
        failed = by_status.get("failed", 0)

        agent_count = max(len(AGENTS), 1)
        availability_ratio = min(1.0, active_agents / float(agent_count))
        usable_ratio = 1.0
        if total_runs > 0:
            usable_ratio = max(0.0, (total_runs - short_outputs - error_like_outputs) / float(total_runs))
        delivery_denominator = delivered + failed
        delivery_ratio = (delivered / float(delivery_denominator)) if delivery_denominator > 0 else 1.0

        # Weighted score emphasizes output quality + reliability before scale.
        score = round(
            100.0 * (
                (0.4 * availability_ratio) +
                (0.4 * usable_ratio) +
                (0.2 * delivery_ratio)
            ),
            1,
        )

        return {
            "status": "ok",
            "created_at": datetime.datetime.now(datetime.UTC).isoformat(),
            "window_hours": window_hours,
            "score": score,
            "total_runs": total_runs,
            "active_agents": active_agents,
            "availability_ratio": round(availability_ratio, 4),
            "short_outputs": short_outputs,
            "error_like_outputs": error_like_outputs,
            "delivered_artifacts": delivered,
            "failed_artifacts": failed,
            "delivery_ratio": round(delivery_ratio, 4),
            "details": {
                "short_output_threshold_chars": QUALITY_SHORT_OUTPUT_CHARS,
                "artifact_status_counts": by_status,
            },
        }
    except Exception as e:
        logging.error(f"[Quality] snapshot computation failed: {e}")
        return {
            "status": "error",
            "message": f"{type(e).__name__}: {e}",
            "window_hours": window_hours,
        }


def _persist_quality_snapshot(snapshot: Dict[str, Any]) -> Optional[str]:
    """Persist computed quality snapshot for historical tracking."""
    if snapshot.get("status") != "ok":
        return None

    snapshot_id = str(uuid.uuid4())
    execute_query(
        """
        INSERT INTO quality_snapshots (
            snapshot_id, window_hours, total_runs, active_agents, availability_ratio,
            short_outputs, error_like_outputs, delivered_artifacts, failed_artifacts,
            delivery_ratio, score, details
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            snapshot_id,
            int(snapshot["window_hours"]),
            int(snapshot["total_runs"]),
            int(snapshot["active_agents"]),
            float(snapshot["availability_ratio"]),
            int(snapshot["short_outputs"]),
            int(snapshot["error_like_outputs"]),
            int(snapshot["delivered_artifacts"]),
            int(snapshot["failed_artifacts"]),
            float(snapshot["delivery_ratio"]),
            float(snapshot["score"]),
            json.dumps(snapshot.get("details", {})),
        ),
    )
    return snapshot_id


def run_quality_snapshot_daily():
    """Scheduled daily quality snapshot to create a durable operating history."""
    try:
        snapshot = _compute_quality_snapshot(window_hours=24)
        if snapshot.get("status") != "ok":
            logging.warning("[Quality] daily snapshot skipped: %s", snapshot)
            return
        snapshot_id = _persist_quality_snapshot(snapshot)
        logging.info("[Quality] daily snapshot saved id=%s score=%s", snapshot_id, snapshot.get("score"))
    except Exception as e:
        logging.error(f"[Quality] daily snapshot failed: {type(e).__name__}: {e}")


# ── CEO Briefings ── 8:00, 8:02, 8:04 CST ───────────────────────────────────

def run_alex_daily_briefing():
    try:
        kpi_context = _build_ceo_kpi_context("aiphoneguy")
        task = Task(
            description=(
                "Create a CEO OPERATING BRIEF for today for The AI Phone Guy. "
                "Focus on execution, revenue, team accountability, customer outcomes, and pipeline growth. "
                "Do NOT produce an industry-news briefing unless it directly affects today's execution plan. "
                "Use the internal KPI snapshot below as the source of truth for metrics and trends. "
                "If a metric is missing, say 'DATA NOT AVAILABLE' instead of guessing.\n\n"
                f"INTERNAL KPI SNAPSHOT:\n{kpi_context}\n\n"
                "Output must include: revenue status, pipeline status, customer satisfaction/retention status, "
                "team execution status, brand funnel actions (awareness/consideration/conversion), "
                "top 3 priorities for today with owner + deadline + expected outcome, "
                "a section titled 'Message to Founder' written directly to Michael, "
                "and a section titled 'Physical-World CEO Actions' with concrete in-person actions for today."
            ),
            expected_output=(
                "CEO Operating Brief: "
                "(1) Revenue Scorecard (current numbers + target gap), "
                "(2) Pipeline Scorecard (new prospects, outreach volume, conversion blockers), "
                "(3) Customer Health (retention/churn risk/actions), "
                "(4) Team Execution (who owns what today), "
                "(5) Brand Funnel Plan (awareness, consideration, conversion actions today), "
                "(6) Top 3 CEO priorities for today with owner, deadline, and expected business impact, "
                "(7) Message to Founder (directly to Michael), "
                "(8) Physical-World CEO Actions (in-person meetings/events/partnerships/recruiting/client visits)."
            ),
            agent=alex,
        )
        crew = Crew(agents=[alex], tasks=[task], process=Process.sequential, memory=False, verbose=False)
        result = kickoff_fresh(crew)
        guarded_output = _enforce_ceo_operating_brief("alex", str(result))
        persist_log("alex", "briefing", guarded_output)
        logging.info("[Scheduler] Alex briefing complete.")
    except Exception as e:
        logging.error(f"[Scheduler] Alex briefing failed: {type(e).__name__}: {e}")


def run_dek_daily_briefing():
    try:
        kpi_context = _build_ceo_kpi_context("callingdigital")
        task = Task(
            description=(
                "Create a CEO OPERATING BRIEF for today for Worship Digital. "
                "Focus on execution, revenue, team accountability, customer outcomes, and pipeline growth. "
                "Do NOT produce an industry-news briefing unless it directly affects today's execution plan. "
                "Use the internal KPI snapshot below as the source of truth for metrics and trends. "
                "If a metric is missing, say 'DATA NOT AVAILABLE' instead of guessing.\n\n"
                f"INTERNAL KPI SNAPSHOT:\n{kpi_context}\n\n"
                "Output must include: revenue status, pipeline status, customer satisfaction/retention status, "
                "team execution status, brand funnel actions (awareness/consideration/conversion), "
                "top 3 priorities for today with owner + deadline + expected outcome, "
                "a section titled 'Message to Founder' written directly to Michael, "
                "and a section titled 'Physical-World CEO Actions' with concrete in-person actions for today."
            ),
            expected_output=(
                "CEO Operating Brief: "
                "(1) Revenue Scorecard (current numbers + target gap), "
                "(2) Pipeline Scorecard (new prospects, outreach volume, conversion blockers), "
                "(3) Customer Health (retention/churn risk/actions), "
                "(4) Team Execution (who owns what today), "
                "(5) Brand Funnel Plan (awareness, consideration, conversion actions today), "
                "(6) Top 3 CEO priorities for today with owner, deadline, and expected business impact, "
                "(7) Message to Founder (directly to Michael), "
                "(8) Physical-World CEO Actions (in-person meetings/events/partnerships/recruiting/client visits)."
            ),
            agent=dek,
        )
        crew = Crew(agents=[dek], tasks=[task], process=Process.sequential, memory=False, verbose=False)
        result = kickoff_fresh(crew)
        guarded_output = _enforce_ceo_operating_brief("dek", str(result))
        persist_log("dek", "briefing", guarded_output)
        logging.info("[Scheduler] Dek briefing complete.")
    except Exception as e:
        logging.error(f"[Scheduler] Dek briefing failed: {type(e).__name__}: {e}")


def run_michael_meta_daily_briefing():
    try:
        kpi_context = _build_ceo_kpi_context("autointelligence")
        task = Task(
            description=(
                "Create a CEO OPERATING BRIEF for today for Automotive Intelligence. "
                "Focus on execution, revenue, team accountability, customer outcomes, and pipeline growth. "
                "Do NOT produce an industry-news briefing unless it directly affects today's execution plan. "
                "Use the internal KPI snapshot below as the source of truth for metrics and trends. "
                "If a metric is missing, say 'DATA NOT AVAILABLE' instead of guessing.\n\n"
                f"INTERNAL KPI SNAPSHOT:\n{kpi_context}\n\n"
                "Output must include: revenue status, pipeline status, customer satisfaction/retention status, "
                "team execution status, brand funnel actions (awareness/consideration/conversion), "
                "top 3 priorities for today with owner + deadline + expected outcome, "
                "a section titled 'Message to Founder' written directly to Michael, "
                "and a section titled 'Physical-World CEO Actions' with concrete in-person actions for today."
            ),
            expected_output=(
                "CEO Operating Brief: "
                "(1) Revenue Scorecard (current numbers + target gap), "
                "(2) Pipeline Scorecard (new prospects, outreach volume, conversion blockers), "
                "(3) Customer Health (retention/churn risk/actions), "
                "(4) Team Execution (who owns what today), "
                "(5) Brand Funnel Plan (awareness, consideration, conversion actions today), "
                "(6) Top 3 CEO priorities for today with owner, deadline, and expected business impact, "
                "(7) Message to Founder (directly to Michael), "
                "(8) Physical-World CEO Actions (in-person meetings/events/partnerships/recruiting/client visits)."
            ),
            agent=michael_meta,
        )
        crew = Crew(agents=[michael_meta], tasks=[task], process=Process.sequential, memory=False, verbose=False)
        result = kickoff_fresh(crew)
        guarded_output = _enforce_ceo_operating_brief("michael_meta", str(result))
        persist_log("michael_meta", "briefing", guarded_output)
        logging.info("[Scheduler] Michael Meta briefing complete.")
    except Exception as e:
        logging.error(f"[Scheduler] Michael Meta briefing failed: {type(e).__name__}: {e}")


# ── Sales Prospecting ── 8:30, 8:32, 8:34 CST ──────────────────────────────
# NOW REVENUE-ACTIVE: Parse → GHL Contact → Send Email → Create Opportunity → Track

def _run_tyler_crew():
    """Run Tyler's CrewAI prospecting with FORCED web_search tool usage.

    This prompt explicitly requires Tyler to call web_search for EVERY piece of
    information and return ZERO prospects if searches don't return verifiable data.
    Fabrication is explicitly forbidden.
    """
    task = Task(
        description=(
            "CRITICAL RULE: You MUST use the Web Search tool for research. NEVER fabricate "
            "data — every fact you return must come from a real web search result. "
            "However, you do NOT need every field filled. A prospect with business_name + "
            "city + website + one verified fact is GOOD ENOUGH even without email or phone. "
            "Return what you found. Leave unfound fields as empty strings.\n\n"
            "IF YOU RETURN A PHONE NUMBER, IT MUST BE A REAL NUMBER YOU FOUND IN A WEB "
            "SEARCH RESULT. Do NOT use 555 numbers. Do NOT use any phone with repeated or "
            "sequential digits. Do NOT invent phone numbers.\n\n"
            "IF YOU RETURN AN EMAIL, IT MUST BE EXPLICITLY STATED ON A WEB PAGE YOU FOUND. "
            "Do NOT guess email formats. Do NOT use 'firstname@company.com' unless you "
            "literally saw that exact email on a website. If no email is verifiable, "
            "return an empty string for email.\n\n"
            "IF YOU RETURN A CONTACT NAME, IT MUST BE A REAL PERSON YOU FOUND IN A WEB "
            "SEARCH RESULT. Do NOT use 'John Smith', 'Jane Doe', or any generic names. "
            "If no contact name is verifiable, return an empty string.\n\n"
            "=== YOUR TASK ===\n"
            "Find local service businesses in the DFW 380 Corridor "
            "(Aubrey, Celina, Prosper, Pilot Point, Little Elm, Denton, McKinney, Frisco, "
            "Flower Mound TX) that need an AI receptionist.\n\n"
            "REQUIRED SEARCH WORKFLOW (execute each step via Web Search tool):\n\n"
            "STEP 1: Use Web Search with a query like 'plumbers in Aubrey TX' or "
            "'HVAC companies Celina TX Google reviews' to find a list of REAL businesses. "
            "From the results, pick ONE real business that appears in multiple sources.\n\n"
            "STEP 2: For that business, use Web Search to find their website: "
            "'[business name] official website contact'. Read the contact page content "
            "in the search results to extract phone number, email, owner name.\n\n"
            "STEP 3: Use Web Search to find their Google reviews or Yelp reviews. Look for "
            "actual review text mentioning missed calls, slow response, or voicemail "
            "complaints. Quote the review text directly.\n\n"
            "STEP 4: Use Web Search to find their closest competitor in the same city "
            "with similar services but higher review count.\n\n"
            "STEP 5: Include the business if you found business_name + city + website + "
            "at least ONE verified fact or trigger event. Email, phone, contact_name, "
            "and competitive_insight are OPTIONAL — return empty string if not found. "
            "Do NOT skip a real business just because you couldn't find their email.\n\n"
            "REPEAT the workflow above until you have up to 3 fully verified prospects.\n\n"
            "MANDATORY: You MUST execute at least 3 Web Search queries before you can "
            "report 'No verifiable prospects found'. If you have not searched yet, SEARCH NOW.\n\n"
            "=== CRITICAL CONSTRAINTS ===\n"
            "- If your web searches return nothing useful, RETURN AN EMPTY LIST with the "
            "explanation 'No verifiable prospects found this run'. This is ACCEPTABLE.\n"
            "- ZERO prospects is BETTER than fabricated prospects.\n"
            "- You will be evaluated on VERIFIABILITY, not quantity.\n"
            "- Every field (phone, email, name, fact) must be traceable to a specific "
            "web search result. Include the source URL in the verified_fact field.\n\n"
            "=== ICP GUARDRAILS ===\n"
            "- Located in DFW North Metro (380 Corridor + surrounding suburbs)\n"
            "- Industry: Plumbers, HVAC, Roofers, Dental offices, or Personal Injury Law\n"
            "- Owner-operated or small team (1-10 employees)\n"
            "EXCLUDE: Franchises, chains, businesses already using AI receptionists\n\n"
            "DO NOT write cold emails. Instantly campaigns handle email sequences."
        ),
        expected_output=(
            "A structured prospect intelligence report with 0 to 3 VERIFIED prospects. "
            "Return ZERO prospects if web searches did not produce verifiable data.\n\n"
            "For each verified prospect, include ONLY fields you actually found via Web Search:\n"
            "- business_name (required, from search results)\n"
            "- business_type (e.g. 'Plumbing', 'HVAC', 'Dental', 'Roofing', 'Personal Injury Law')\n"
            "- city (city and state from search results)\n"
            "- contact_name (owner first + last name IF found on website/directory, else empty string)\n"
            "- email (direct email IF explicitly listed on website, else empty string)\n"
            "- phone (real phone from website contact page, else empty string)\n"
            "- website (website URL you found)\n"
            "- verified_fact (one specific fact with its source URL in parentheses)\n"
            "- trigger_event (specific event with source URL)\n"
            "- competitive_insight (what competitor does better, with competitor name and source URL)\n"
            "- reason (2-3 sentences on why this needs an AI receptionist)\n\n"
            "IF ZERO PROSPECTS: return the text 'No verifiable prospects found this run' "
            "and a brief explanation of what was searched and why nothing met the criteria."
        ),
        agent=tyler,
    )
    crew = Crew(agents=[tyler], tasks=[task], process=Process.sequential, memory=False, verbose=False)
    result = kickoff_fresh(crew)
    return str(result)


def _prospecting_crews_enabled() -> bool:
    """Kill switch for Tyler/Marcus/Ryan Data (2026-09-01, Sales Desk 30-day
    accountability review). Found: ~50% of Tyler's parsed output was LLM
    hallucination (fake phone numbers, placeholder names) despite explicit
    anti-fabrication prompting; the 91 real prospects Marcus/Ryan Data DID
    produce all sat untouched at stage NEW, never reviewed. "Pause the three
    crews now." Fails CLOSED -- unset or anything but "1" means paused, same
    discipline as SDR_FIRST_TOUCH_ENABLED. Resume only once a real data-
    scrubbing verification pass exists (Michael has no time to hand-review)."""
    return os.getenv("PROSPECTING_CREWS_ENABLED", "").strip() == "1"


def run_tyler_prospecting():
    if not _prospecting_crews_enabled():
        return {"agent": "tyler", "status": "paused",
                "reason": "PROSPECTING_CREWS_ENABLED != 1 (Sales Desk pause, 2026-09-01)"}
    max_icp_attempts = 3
    for attempt in range(1, max_icp_attempts + 1):
        try:
            raw_output = _run_tyler_crew()
            persist_log("tyler", "prospecting", raw_output)
            logging.info("[Scheduler] Tyler prospecting complete (attempt %d).", attempt)

            pipeline_result = _execute_sales_pipeline("tyler", raw_output, "aiphoneguy")

            if pipeline_result.get("icp_discarded") and pipeline_result.get("crm_created", 0) == 0 and attempt < max_icp_attempts:
                logging.warning("[ICP] Tyler attempt %d: all prospects discarded, retrying.", attempt)
                continue

            return {"agent": "tyler", "pipeline": pipeline_result}

        except Exception as e:
            logging.error(f"[Scheduler] Tyler prospecting failed (attempt {attempt}): {type(e).__name__}: {e}")
            if attempt == max_icp_attempts:
                return {"agent": "tyler", "status": "error", "error": f"{type(e).__name__}: {e}"}
    return {"agent": "tyler", "status": "error", "error": "ICP retry exhausted"}


# ── Marcus vertical rotation ────────────────────────────────────────────────
# Cycles through verticals so each day targets a different ICP.
# Monday=med-spa, Tuesday=pi-law, Wednesday=real-estate, Thursday=home-builder, Friday=med-spa
#
# Region rotation — cycles per-run based on current hour. Reweighted
# 2026-06-28 (R4 Marcus fix per CRO RED 2026-06-27T21:45Z): the original
# 7-region all-national rotation contradicted Marcus's own goal text
# ("PRIMARY = 380 Corridor, SECONDARY = greater DFW, TERTIARY = national
# only on trigger"). Over 10 runs Marcus produced 0 hits in 380, 0 in DFW,
# 6 national. The Task description's region phrase ("Find {plural} in
# {states}") was overriding the goal-text priority because the specific
# won out over the general.
#
# New weighting (7 daily run slots — matches the existing scheduler cadence):
#   5/7 slots → 380 Corridor + Greater DFW (the priority territory)
#   2/7 slots → national rotation (preserves the trigger-event upside Marcus's
#               goal explicitly allows for)
PROSPECT_REGIONS = [
    ("380 Corridor",   "the 380 Corridor (Prosper, Celina, Aubrey, Little Elm, Pilot Point, Frisco-adjacent)",   "Prosper TX",  "Celina TX"),
    ("Greater DFW",    "Greater DFW (Dallas, Plano, McKinney, Frisco, Denton, Arlington, Fort Worth)",            "Dallas TX",   "Plano TX"),
    ("380 Corridor",   "the 380 Corridor (Prosper, Celina, Aubrey, Little Elm, Pilot Point, Frisco-adjacent)",   "Aubrey TX",   "Little Elm TX"),
    ("Greater DFW",    "Greater DFW (Dallas, Plano, McKinney, Frisco, Denton, Arlington, Fort Worth)",            "McKinney TX", "Frisco TX"),
    ("380 Corridor",   "the 380 Corridor (Prosper, Celina, Aubrey, Little Elm, Pilot Point, Frisco-adjacent)",   "Pilot Point TX", "Savannah TX"),
    # 2/7 national slots — only for trigger-event hunts that justify the
    # distance per Marcus's tertiary priority. Rotate across diverse regions
    # so the national slice doesn't keep landing in the same place.
    ("Southeast",      "Florida, Georgia, North Carolina, South Carolina, or Tennessee",                          "Miami FL",    "Atlanta GA"),
    ("Northeast / Midwest", "New York, New Jersey, Pennsylvania, Illinois, Ohio, or Michigan",                    "New York NY", "Chicago IL"),
]


def _get_prospect_region() -> tuple:
    """Returns (region_name, states_phrase, city1, city2) rotating by hour."""
    from datetime import datetime
    import pytz
    cst = pytz.timezone("US/Central")
    hour = datetime.now(cst).hour
    idx = hour % len(PROSPECT_REGIONS)
    return PROSPECT_REGIONS[idx]


MARCUS_VERTICAL_ROTATION = {
    0: ("med-spa", "med spa", "med spas"),
    1: ("pi-law", "personal injury law", "personal injury law firms"),
    2: ("real-estate", "real estate", "real estate teams and brokerages"),
    3: ("home-builder", "custom home building", "custom home builders"),
    4: ("med-spa", "med spa", "med spas"),     # Friday cycles back
    5: ("pi-law", "personal injury law", "personal injury law firms"),
    6: ("real-estate", "real estate", "real estate teams and brokerages"),
}


def _get_marcus_vertical_today() -> tuple:
    """Returns (vertical_slug, industry_label, plural_label) for today."""
    from datetime import datetime
    import pytz
    cst = pytz.timezone("US/Central")
    weekday = datetime.now(cst).weekday()  # 0=Monday
    return MARCUS_VERTICAL_ROTATION.get(weekday, MARCUS_VERTICAL_ROTATION[0])


_MARCUS_VERTICAL_LOOKUP = {
    "med-spa": ("med-spa", "med spa", "med spas"),
    "pi-law": ("pi-law", "personal injury law", "personal injury law firms"),
    "real-estate": ("real-estate", "real estate", "real estate teams and brokerages"),
    "home-builder": ("home-builder", "custom home building", "custom home builders"),
}


def _run_marcus_crew(vertical_override: str | None = None):
    """Run Marcus's CrewAI prospecting with vertical rotation and FORCED web_search tool usage.

    Mirrors Tyler's anti-fabrication guardrails (commit 3c639ce) adapted for Marcus's
    Texas + vertical rotation scope. Marcus MUST use Web Search for every fact and
    return zero prospects rather than fabricate data.

    vertical_override: if provided (one of med-spa/pi-law/real-estate/home-builder),
    bypass the weekday rotation and force Marcus onto that vertical for this run.
    """
    if vertical_override and vertical_override in _MARCUS_VERTICAL_LOOKUP:
        vertical_slug, industry_label, plural_label = _MARCUS_VERTICAL_LOOKUP[vertical_override]
    else:
        vertical_slug, industry_label, plural_label = _get_marcus_vertical_today()

    region_name, region_states, region_city1, region_city2 = _get_prospect_region()

    task = Task(
        description=(
            f"CRITICAL RULE: You MUST use the Web Search tool for research. NEVER fabricate "
            f"data — every fact you return must come from a real web search result. "
            f"However, you do NOT need every field filled. A prospect with business_name + "
            f"city + website + one verified fact is GOOD ENOUGH even without email or phone. "
            f"Return what you found. Leave unfound fields as empty strings.\n\n"
            f"IF YOU RETURN A PHONE NUMBER, IT MUST BE A REAL NUMBER YOU FOUND IN A WEB "
            f"SEARCH RESULT. Do NOT use 555 numbers. Do NOT use any phone with repeated or "
            f"sequential digits (e.g. 888-8888, 555-1234, 123-4567). Do NOT invent phone numbers.\n\n"
            f"IF YOU RETURN AN EMAIL, IT MUST BE EXPLICITLY STATED ON A WEB PAGE YOU FOUND. "
            f"Do NOT guess email formats. Do NOT use 'firstname@company.com' or 'info@company.com' "
            f"unless you literally saw that exact email on a website. If no email is verifiable, "
            f"return an empty string for email.\n\n"
            f"IF YOU RETURN A CONTACT NAME, IT MUST BE A REAL PERSON YOU FOUND IN A WEB "
            f"SEARCH RESULT. Do NOT use 'John Smith', 'Jane Doe', 'Angel Reyes', or any "
            f"generic/plausible-sounding names. If no contact name is verifiable, return an "
            f"empty string.\n\n"
            f"=== YOUR TASK ===\n"
            f"TODAY'S VERTICAL: {plural_label.upper()} (tag: {vertical_slug})\n"
            f"TODAY'S REGION: {region_name.upper()} ({region_states})\n\n"
            f"Find {plural_label} in {region_states} that are experiencing TRIGGER EVENTS — "
            f"moments of change that create buying urgency for digital marketing services. "
            f"You are prospecting for Worship Digital, a digital marketing agency.\n\n"
            f"TRIGGER EVENTS TO HUNT FOR:\n"
            f"- New location opening or expansion\n"
            f"- Leadership change or new hire announcement\n"
            f"- Negative Google review streak (3+ recent bad reviews)\n"
            f"- Competitor in their city making aggressive digital moves\n"
            f"- New service launch, rebrand, or renovation\n"
            f"- Award, press mention, or milestone anniversary\n"
            f"- Seasonal demand approaching\n\n"
            f"REQUIRED SEARCH WORKFLOW (execute each step via Web Search tool):\n\n"
            f"STEP 1: Use Web Search with queries like '{plural_label} {region_city1} trigger event' "
            f"or '{plural_label} {region_city2} new location 2026' to find REAL businesses with "
            f"recent activity. From the results, pick businesses that appear in multiple sources.\n\n"
            f"STEP 2: For each candidate, use Web Search to find their official website: "
            f"'[business name] {plural_label} official website contact'. Read the contact page "
            f"content in the search results to extract phone number, email, owner/decision-maker name.\n\n"
            f"STEP 3: Use Web Search to find their Google reviews, press mentions, or news "
            f"articles that confirm the trigger event. Quote source URLs directly.\n\n"
            f"STEP 4: Use Web Search to find their closest local competitor and identify "
            f"what that competitor is doing digitally (SEO ranking, paid ads, social presence) "
            f"that this business is not.\n\n"
            f"STEP 5: Include the business if you found business_name + city + website + "
            f"at least ONE verified fact or trigger event. Email, phone, contact_name, "
            f"and competitive_insight are OPTIONAL — return empty string if not found. "
            f"Do NOT skip a real business just because you couldn't find their email.\n\n"
            f"REPEAT the workflow above until you have up to 3 fully verified prospects.\n\n"
            "MANDATORY: You MUST execute at least 3 Web Search queries before you can "
            "report 'No verifiable prospects found'. If you have not searched yet, SEARCH NOW.\n\n"
            f"=== CRITICAL CONSTRAINTS ===\n"
            f"- If your web searches return nothing useful, RETURN AN EMPTY LIST with the "
            f"explanation 'No verifiable prospects found this run'. This is ACCEPTABLE.\n"
            f"- ZERO prospects is BETTER than fabricated prospects.\n"
            f"- You will be evaluated on VERIFIABILITY, not quantity.\n"
            f"- Every field (phone, email, name, fact) must be traceable to a specific "
            f"web search result. Include the source URL in the verified_fact field.\n\n"
            f"=== ICP GUARDRAILS (MANDATORY) ===\n"
            f"- Located in {region_states}\n"
            f"- Vertical: {plural_label} ONLY for today's run\n"
            f"- Owner-operated or small team (not enterprise/corporate)\n"
            f"- Must have a real trigger event — do NOT prospect randomly\n"
            f"EXCLUDE: Enterprise companies, national chains, franchises, "
            f"businesses already using AI receptionists\n\n"
            f"DO NOT write cold emails. DO NOT pitch. Your job is RESEARCH and QUALIFICATION only.\n"
            f"The emails are pre-built in Attio sequences — you just deliver the intelligence."
        ),
        expected_output=(
            f"A structured prospect intelligence report with 0 to 3 VERIFIED prospects. "
            f"Return ZERO prospects if web searches did not produce verifiable data.\n\n"
            f"For each verified prospect, include ONLY fields you actually found via Web Search:\n"
            f"- business_name (required, from search results)\n"
            f"- business_type: '{industry_label}'\n"
            f"- vertical: '{vertical_slug}'\n"
            f"- city (city and state from search results)\n"
            f"- contact_name (owner first + last name IF found on website/directory, else empty string)\n"
            f"- email (direct email IF explicitly listed on website, else empty string)\n"
            f"- phone (real phone from website contact page, else empty string)\n"
            f"- website (website URL you found)\n"
            f"- verified_fact (one specific fact with its source URL in parentheses)\n"
            f"- trigger_event (specific event with source URL)\n"
            f"- competitive_insight (what competitor does better, with competitor name and source URL)\n"
            f"- reason (2-3 sentences on why this business needs digital marketing help)\n\n"
            f"IF ZERO PROSPECTS: return the text 'No verifiable prospects found this run' "
            f"and a brief explanation of what was searched and why nothing met the criteria.\n\n"
            f"DO NOT include cold emails. DO NOT include subject lines. Research only."
        ),
        agent=marcus,
    )
    crew = Crew(agents=[marcus], tasks=[task], process=Process.sequential, memory=False, verbose=False)
    result = kickoff_fresh(crew)
    return str(result)


def run_marcus_prospecting(vertical_override: str | None = None):
    """Run Marcus's full prospecting + ICP + enrollment pipeline.

    vertical_override: optional vertical slug (med-spa/pi-law/real-estate/home-builder)
    to force Marcus onto a specific vertical for this run, bypassing weekday rotation.
    Used by the /admin/run-now endpoint to sweep multiple verticals in one session.
    """
    if not _prospecting_crews_enabled():
        return {"agent": "marcus", "status": "paused",
                "reason": "PROSPECTING_CREWS_ENABLED != 1 (Sales Desk pause, 2026-09-01)"}
    max_icp_attempts = 3
    for attempt in range(1, max_icp_attempts + 1):
        try:
            raw_output = _run_marcus_crew(vertical_override=vertical_override)
            persist_log("marcus", "prospecting", raw_output)
            logging.info("[Scheduler] Marcus prospecting complete (attempt %d).", attempt)

            pipeline_result = _execute_sales_pipeline("marcus", raw_output, "callingdigital")

            if pipeline_result.get("icp_discarded") and pipeline_result.get("crm_created", 0) == 0 and attempt < max_icp_attempts:
                logging.warning("[ICP] Marcus attempt %d: all prospects discarded, retrying.", attempt)
                continue

            return {"agent": "marcus", "vertical_override": vertical_override, "pipeline": pipeline_result}

        except Exception as e:
            logging.error(f"[Scheduler] Marcus prospecting failed (attempt {attempt}): {type(e).__name__}: {e}")
            if attempt == max_icp_attempts:
                return {"agent": "marcus", "status": "error", "error": f"{type(e).__name__}: {e}"}
    return {"agent": "marcus", "status": "error", "error": "ICP retry exhausted"}


def _run_ryan_data_crew():
    """Run Ryan Data's CrewAI prospecting with FORCED web_search tool usage.

    Same verified-research-only pattern as Tyler. Fabrication is forbidden.
    """
    region_name, region_states, region_city1, region_city2 = _get_prospect_region()

    task = Task(
        description=(
            "CRITICAL RULE: You MUST use the Web Search tool for research. NEVER fabricate "
            "data — every fact you return must come from a real web search result. "
            "Your job is SIMPLE: find real car dealership WEBSITES. That's it. "
            "Bloomberry will score their tech stack and qualify them automatically. "
            "You do NOT need to find trigger events, GM names, or emails — just the "
            "dealership name, city, and website URL.\n\n"
            "IF YOU RETURN A PHONE NUMBER, IT MUST BE A REAL NUMBER FROM A WEB SEARCH. "
            "Do NOT use 555 numbers. If no phone found, return empty string.\n\n"
            "IF YOU RETURN AN EMAIL, IT MUST BE EXPLICITLY STATED ON A WEB PAGE. "
            "If no email found, return empty string. This is FINE — enrichment handles it.\n\n"
            "=== YOUR TASK ===\n"
            f"TODAY'S REGION: {region_name.upper()} ({region_states})\n\n"
            f"Find 3-5 car dealerships in {region_states}. Focus on finding their "
            "official WEBSITE URL. Everything else is optional.\n\n"
            "REQUIRED SEARCH WORKFLOW (execute each step via Web Search tool):\n\n"
            f"STEP 1: Use Web Search to find dealerships:\n"
            f"  - 'car dealerships {region_city1}'\n"
            f"  - 'Ford Chevrolet Honda dealership {region_city2}'\n"
            f"  - 'auto dealer {region_states.split(',')[0].strip()}'\n"
            "Pick dealerships that have their own website (not just a Cars.com listing).\n\n"
            "STEP 2: For each dealership, use Web Search: '[dealership name] official website' "
            "to confirm the website URL and find any contact info (phone, email, staff names).\n\n"
            "STEP 3: If you find a contact page, note the phone and any staff names. "
            "If not, that's OK — return the dealership with just name + city + website.\n\n"
            "REPEAT workflow until you have up to 3 fully verified dealership prospects.\n\n"
            "MANDATORY: You MUST execute at least 3 Web Search queries before you can "
            "report 'No verifiable prospects found'. If you have not searched yet, SEARCH NOW.\n\n"
            "=== CRITICAL CONSTRAINTS ===\n"
            "- If your web searches return nothing useful, RETURN AN EMPTY LIST with "
            "the explanation 'No verifiable prospects found this run'. This is ACCEPTABLE.\n"
            "- ZERO prospects is BETTER than fabricated prospects.\n"
            "- You will be evaluated on finding REAL dealerships with REAL websites.\n"
            "- Bloomberry handles qualification. You handle discovery.\n\n"
            "=== ICP GUARDRAILS ===\n"
            f"- Car dealerships in {region_states}\n"
            "- Must have their own website (not just a Cars.com or DealerRater listing)\n"
            "EXCLUDE: Buy-here-pay-here lots, auction-only, wholesale-only\n\n"
            "DO NOT write cold emails. Instantly campaigns handle email sequences."
        ),
        expected_output=(
            "A list of 3-5 car dealerships with their websites. "
            "Return ZERO if web searches found nothing.\n\n"
            "For each dealership:\n"
            "- business_name (required)\n"
            "- business_type (e.g. 'Ford Dealership', 'Chevrolet Dealership', 'Independent Used')\n"
            "- city (city and state)\n"
            "- website (required — the dealership's own website URL)\n"
            "- contact_name (if found, else empty string)\n"
            "- email (if found on website, else empty string)\n"
            "- phone (if found on website, else empty string)\n"
            "- group_affiliation (if known, else empty string)\n"
            "- verified_fact (anything notable from their website or reviews, else empty string)\n"
            "- trigger_event (empty string — Bloomberry handles this)\n"
            "- competitive_insight (empty string — not needed)\n"
            "- reason (empty string — Bloomberry generates this)\n\n"
            "IF ZERO: return 'No verifiable prospects found this run' with explanation."
        ),
        agent=ryan_data,
    )
    crew = Crew(agents=[ryan_data], tasks=[task], process=Process.sequential, memory=False, verbose=False)
    result = kickoff_fresh(crew)
    return str(result)


def run_ryan_data_prospecting():
    if not _prospecting_crews_enabled():
        return {"agent": "ryan_data", "status": "paused",
                "reason": "PROSPECTING_CREWS_ENABLED != 1 (Sales Desk pause, 2026-09-01)"}
    max_icp_attempts = 3
    for attempt in range(1, max_icp_attempts + 1):
        try:
            raw_output = _run_ryan_data_crew()
            persist_log("ryan_data", "prospecting", raw_output)
            logging.info("[Scheduler] Ryan Data prospecting complete (attempt %d).", attempt)

            pipeline_result = _execute_sales_pipeline("ryan_data", raw_output, "autointelligence")

            if pipeline_result.get("icp_discarded") and pipeline_result.get("crm_created", 0) == 0 and attempt < max_icp_attempts:
                logging.warning("[ICP] Ryan Data attempt %d: all prospects discarded, retrying.", attempt)
                continue

            return {"agent": "ryan_data", "pipeline": pipeline_result}

        except Exception as e:
            logging.error(f"[Scheduler] Ryan Data prospecting failed (attempt {attempt}): {type(e).__name__}: {e}")
            if attempt == max_icp_attempts:
                return {"agent": "ryan_data", "status": "error", "error": f"{type(e).__name__}: {e}"}
    return {"agent": "ryan_data", "status": "error", "error": "ICP retry exhausted"}


# ── Marketing Content ── 9:00, 9:02, 9:04 CST ──────────────────────────────
# NOW REVENUE-ACTIVE: Parse → Content Queue → Ready to Publish → Track


def run_zoe_content():
    try:
        task = Task(
            description=(
                "Search for trending topics in local service business marketing, AI for small business, "
                "and DFW small business news today. Search for competitor content from other AI receptionist "
                "brands — what's performing well, what hooks are working. "
                "Design 3 content pieces across the full marketing funnel: "
                "one AWARENESS piece (SEO blog or social), one CONSIDERATION piece (case study or "
                "objection-handler), one CONVERSION piece (offer or CTA-focused). "
                "For each: platform, hook, format, key message, and CTA. "
                "Include one social post ready to publish and top SEO/AEO keyword opportunities."
            ),
            expected_output=(
                "Daily content plan: (1) 3 fully detailed content ideas with platform/hook/format/message/CTA. "
                "(2) SEO/AEO keyword opportunities spotted today. "
                "(3) One social media post ready to publish with caption and hashtags."
            ),
            agent=zoe,
        )
        crew = Crew(agents=[zoe], tasks=[task], process=Process.sequential, memory=False, verbose=False)
        result = kickoff_fresh(crew)
        raw_output = str(result)
        persist_log("zoe", "content", raw_output)
        logging.info("[Scheduler] Zoe content complete.")

        # ── CONTENT PIPELINE: Parse → Queue → Track ──
        pipeline_result = _execute_content_pipeline("zoe", raw_output, "aiphoneguy")
        return {"agent": "zoe", "pipeline": pipeline_result}

    except Exception as e:
        logging.error(f"[Scheduler] Zoe content failed: {type(e).__name__}: {e}")
        return {"agent": "zoe", "status": "error", "error": f"{type(e).__name__}: {e}"}


CALLING_DIGITAL_TOPIC_CLUSTERS = {
    "website_design": {
        "service_page": "https://www.calling.digital/website-design",
        "primary_keywords": [
            "website design aubrey tx",
            "small business website design texas",
            "website redesign cost for small business",
        ],
        "secondary_keywords": [
            "website redesign checklist",
            "small business website conversion rate",
            "seo friendly website design",
        ],
    },
    "seo_local": {
        "service_page": "https://www.calling.digital/local-seo",
        "primary_keywords": [
            "local seo aubrey tx",
            "local seo for small business texas",
            "seo company north texas",
        ],
        "secondary_keywords": [
            "google business profile optimization",
            "local keyword research",
            "local search rankings for service businesses",
        ],
    },
    "seo_general": {
        "service_page": "https://www.calling.digital/search-engine-optimization",
        "primary_keywords": [
            "search engine optimization for small business",
            "seo services for local businesses",
            "digital marketing agency seo texas",
        ],
        "secondary_keywords": [
            "technical seo audit",
            "on page seo for local businesses",
            "seo content strategy for small business",
        ],
    },
    "sem_ppc": {
        "service_page": "https://www.calling.digital/search-engine-marketing",
        "primary_keywords": [
            "google ads for roofers",
            "ppc management for contractors",
            "search engine marketing for small business",
        ],
        "secondary_keywords": [
            "cost per lead google ads local service business",
            "google ads landing page optimization",
            "remarketing for service businesses",
        ],
    },
    "social_media": {
        "service_page": "https://www.calling.digital/social-media-marketing-and-management-services",
        "primary_keywords": [
            "social media marketing for small business texas",
            "social media management aubrey tx",
            "facebook ads for local businesses",
        ],
        "secondary_keywords": [
            "social media content for contractors",
            "local business social media strategy",
            "instagram marketing for small business",
        ],
    },
    "data_aggregation": {
        "service_page": "https://www.calling.digital/data-aggregation",
        "primary_keywords": [
            "marketing reporting dashboard for small business",
            "data aggregation for marketing agencies",
            "small business marketing analytics texas",
        ],
        "secondary_keywords": [
            "cross channel attribution for smb",
            "marketing dashboard for local businesses",
            "lead source reporting small business",
        ],
    },
    "ai_implementation": {
        "service_page": "https://www.calling.digital/contact-us",
        "primary_keywords": [
            "ai automation for small business",
            "ai implementation services texas",
            "ai consulting for local business",
        ],
        "secondary_keywords": [
            "crm automation for smb",
            "lead follow up automation",
            "ai workflow automation for service businesses",
        ],
    },
}

CALLING_DIGITAL_TARGET_CITIES = [
    "Aubrey",
    "Prosper",
    "Celina",
    "Frisco",
    "McKinney",
    "Denton",
    "Little Elm",
    "Dallas",
    "North Texas",
    "380 Corridor",
]

CALLING_DIGITAL_ANCHOR_RULES = [
    ("local SEO services in Aubrey", "https://www.calling.digital/local-seo"),
    ("SEO services for small businesses", "https://www.calling.digital/search-engine-optimization"),
    ("website design for small businesses", "https://www.calling.digital/website-design"),
    ("Google Ads management for local service businesses", "https://www.calling.digital/search-engine-marketing"),
    ("social media management for small businesses", "https://www.calling.digital/social-media-marketing-and-management-services"),
    ("marketing reporting and data aggregation", "https://www.calling.digital/data-aggregation"),
    ("book a strategy session", "https://calendly.com/calling-michael/strategy-session"),
    ("contact Worship Digital", "https://www.calling.digital/contact-us"),
]

CALLING_DIGITAL_BLOG_LENGTH_GUIDANCE = (
    "Length strategy: write to search intent and competitive depth, not arbitrary word count. "
    "For high-value SEO guides and commercial investigation posts, default to 1600-2400 words because that range usually gives enough space "
    "to rank, demonstrate expertise, and convert without filler. "
    "For pillar or highly competitive explainers, expand to 2400-3200 words only if the topic truly needs deeper comparisons, examples, FAQs, and local proof. "
    "For narrow BOFU case studies, comparisons, or cost posts with tight intent, 1000-1500 words is acceptable if it answers the buying question completely. "
    "Never add fluff just to hit length. Depth, specificity, examples, FAQs, and clear conversion paths matter more than raw word count."
)


def _format_calling_digital_topic_map() -> str:
    lines = []
    for cluster, details in CALLING_DIGITAL_TOPIC_CLUSTERS.items():
        lines.append(
            f"- {cluster}: service page {details['service_page']} | primary keywords: {', '.join(details['primary_keywords'])} | secondary keywords: {', '.join(details['secondary_keywords'])}"
        )
    return "\n".join(lines)


def _format_calling_digital_anchor_rules() -> str:
    return "\n".join(f"- Use anchor text '{anchor}' -> {url}" for anchor, url in CALLING_DIGITAL_ANCHOR_RULES)


def run_sofia_content():
    try:
        booking_link_cd = (
            os.getenv("BOOKING_LINK_CD", "").strip()
            or "https://calendly.com/calling-michael/strategy-session"
        )
        task = Task(
            description=(
                "Search for trending topics in digital marketing, AI for business, Dallas business news, "
                "and small-business buyer questions that lead to service inquiries. "
                "Search for what other marketing agencies are publishing and what content is performing well. "
                "Create a revenue-focused Worship Digital content package for today. "
                "Public-facing content must use the Worship Digital brand name, never Nova AI Consulting. "
                "Do not use placeholder links like [Link] or [link]. Use concrete CTA destinations only. "
                "Prioritize buyer-intent topics Dallas and North Texas SMB owners actually search for before hiring an agency: "
                "website redesign cost, lead generation, SEO for local businesses, ads ROI, CRM follow-up, and AI automation for SMBs. "
                f"Target cities and geo modifiers: {', '.join(CALLING_DIGITAL_TARGET_CITIES)}. Use geo modifiers naturally when they strengthen local intent. "
                "Approved service-line keyword map:\n"
                f"{_format_calling_digital_topic_map()}\n"
                "For every blog/article output, choose exactly one primary keyword and 2-4 secondary keywords with commercial intent. "
                "Every blog/article must name the topic explicitly, define the search intent (informational, commercial investigation, or transactional), "
                "and explain why that topic is likely to drive a booked call instead of vanity traffic. "
                "Every blog/article must include 2-3 precise internal links and use meaningful anchor text. Approved anchor rules:\n"
                f"{_format_calling_digital_anchor_rules()}\n"
                f"Conversion CTAs must point to either https://www.calling.digital/contact-us or {booking_link_cd} unless a more precise Worship Digital page is clearly better. "
                "Avoid generic trend roundups unless they are anchored to a local SMB buying problem and a specific service outcome. "
                "Use blog frames that convert: cost breakdown, mistakes to avoid, checklist, local case study, service comparison, audit framework, or ROI explainer. "
                f"{CALLING_DIGITAL_BLOG_LENGTH_GUIDANCE} "
                "Create exactly one ready-to-publish long-form Ghost blog article today, not just an idea. "
                "That blog article must include: title, recommended slug, funnel stage, topic, primary keyword, secondary keywords, search intent, target city or region, "
                "suggested meta description, recommended word-count target, 5-8 section outline, 2-3 internal links with anchor text, one primary CTA, one secondary CTA, and the full article body. "
                "The blog body must be complete and publication-ready, with a strong introduction, scannable subheads, concrete examples, FAQ-style clarity where useful, "
                "and a direct conversion section near the end. "
                "After the full blog draft, provide one consideration-stage asset idea, one conversion-stage asset idea, one AI education piece idea for the Worship Digital AI services pipeline, "
                "and one ready-to-publish social post that promotes the blog."
            ),
            expected_output=(
                "Daily content package: (1) one full ready-to-publish Ghost blog draft with title, slug, topic, primary keyword, secondary keywords, "
                "search intent, target geography, meta description, target word count, internal links with anchor text, CTA plan, and complete article body. "
                "(2) one consideration-stage content asset idea. "
                "(3) one conversion-stage content asset idea. "
                "(4) one AI education piece idea for the Worship Digital AI services pipeline. "
                "(5) one social post ready to publish for Worship Digital that promotes the blog."
            ),
            agent=sofia,
        )
        crew = Crew(agents=[sofia], tasks=[task], process=Process.sequential, memory=False, verbose=False)
        result = kickoff_fresh(crew)
        raw_output = str(result)
        persist_log("sofia", "content", raw_output)
        logging.info("[Scheduler] Sofia content complete.")

        # ── CONTENT PIPELINE: Parse → Queue → Track ──
        pipeline_result = _execute_content_pipeline("sofia", raw_output, "callingdigital")
        return {"agent": "sofia", "pipeline": pipeline_result}

    except Exception as e:
        logging.error(f"[Scheduler] Sofia content failed: {type(e).__name__}: {e}")
        return {"agent": "sofia", "status": "error", "error": f"{type(e).__name__}: {e}"}


def run_chase_content():
    try:
        task = Task(
            description=(
                "Search for trending AI and automotive retail news today — dealership technology stories, "
                "auto industry AI announcements, or DFW dealer news. "
                "Search for what automotive thought leaders are publishing on LinkedIn and in newsletters. "
                "Design 3 content pieces for Automotive Intelligence's full marketing funnel: "
                "one LinkedIn thought leadership post for Michael Meta's personal brand, "
                "one What The Prompt? newsletter section (educational, non-salesy), "
                "one cold email subject line and opener for Ryan Data's sequences. "
                "For each: hook, key insight, format, and CTA."
            ),
            expected_output=(
                "Daily content plan: (1) LinkedIn post ready to publish — hook, body, CTA. "
                "(2) Newsletter section — topic, angle, 3 key points. "
                "(3) Cold email subject line + opener for dealer outreach. "
                "(4) SEO/AEO keyword opportunity in automotive AI space."
            ),
            agent=chase,
        )
        crew = Crew(agents=[chase], tasks=[task], process=Process.sequential, memory=False, verbose=False)
        result = kickoff_fresh(crew)
        raw_output = str(result)
        persist_log("chase", "content", raw_output)
        logging.info("[Scheduler] Chase content complete.")

        # ── CONTENT PIPELINE: Parse → Queue → Track ──
        pipeline_result = _execute_content_pipeline("chase", raw_output, "autointelligence")
        return {"agent": "chase", "pipeline": pipeline_result}

    except Exception as e:
        logging.error(f"[Scheduler] Chase content failed: {type(e).__name__}: {e}")
        return {"agent": "chase", "status": "error", "error": f"{type(e).__name__}: {e}"}



# ── Ghost Drain ── 9:20 CST (runs after all content agents queue) ────────────
def run_ghost_drain_callingdigital():
    """Drain queued blog content to Ghost CMS for Worship Digital. Runs daily at 9:20 CST."""
    try:
        if not ghost_publish_ready("callingdigital"):
            logging.warning("[Scheduler] Ghost drain skipped — callingdigital not configured.")
            return {"status": "skipped", "reason": "Ghost not configured"}

        social_platforms = {"linkedin", "twitter", "x", "instagram", "facebook", "tiktok", "youtube"}
        queued_all = get_content_queue(business_key="callingdigital", status="queued", limit=100)
        queued = [q for q in queued_all if (q.get("platform") or "").strip().lower() not in social_platforms][:5]

        if not queued:
            logging.info("[Scheduler] Ghost drain: no queued blog content for callingdigital.")
            return {"status": "ok", "published": 0, "message": "Queue empty"}

        published = 0
        failed = 0
        results = []
        for item in queued:
            enriched = dict(item)
            enriched["business_key"] = "callingdigital"
            enriched = _normalize_content_pieces([enriched], "callingdigital")[0]
            try:
                result = publish_content_to_ghost(enriched)
                mark_content_published(item["id"])
                track_event(
                    "content_published",
                    business_key="callingdigital",
                    agent_name=item.get("agent_name", "sofia"),
                    metadata={
                        "content_id": item.get("id"),
                        "provider": "ghost",
                        "published_url": result.get("url", ""),
                        "slug": result.get("slug", ""),
                    },
                )
                results.append({"content_id": item.get("id"), "status": "published", "url": result.get("url", "")})
                published += 1
                logging.info("[Scheduler] Ghost published: %s → %s", result.get("slug"), result.get("url"))
            except Exception as e:
                failed += 1
                logging.warning("[Scheduler] Ghost publish failed for content_id=%s: %s", item.get("id"), e)
                results.append({"content_id": item.get("id"), "status": "failed", "error": str(e)})

        logging.info("[Scheduler] Ghost drain done — published=%d failed=%d", published, failed)
        return {"status": "ok", "published": published, "failed": failed, "results": results}

    except Exception as e:
        logging.error("[Scheduler] Ghost drain failed: %s: %s", type(e).__name__, e)
        return {"status": "error", "error": f"{type(e).__name__}: {e}"}


# ── Client Success ── 9:30, 9:32 CST ────────────────────────────────────────
# NOW REVENUE-ACTIVE: Parse → Structured Actions → Track Retention Events


def run_jennifer_retention():
    try:
        task = Task(
            description=(
                "Search for current best practices in client retention for SaaS and AI subscription services. "
                "Search for common objections and churn reasons for AI receptionist tools. "
                "Identify upsell and expansion triggers — what behaviors indicate a Starter client "
                "is ready for Growing, or a Growing client is ready for Premium. "
                "Develop 3 proactive talking points for client check-in calls today: "
                "one celebrating a quick win, one addressing a common concern, one introducing an upsell opportunity."
            ),
            expected_output=(
                "Daily retention brief: (1) 3 proactive talking points for client calls. "
                "(2) Key objections to monitor and counter-messaging. "
                "(3) Upsell signals to look for in the current client base. "
                "(4) One retention message or email template ready to send."
            ),
            agent=jennifer,
        )
        crew = Crew(agents=[jennifer], tasks=[task], process=Process.sequential, memory=False, verbose=False)
        result = kickoff_fresh(crew)
        raw_output = str(result)
        persist_log("jennifer", "retention", raw_output)
        logging.info("[Scheduler] Jennifer retention complete.")

        # ── RETENTION PIPELINE: Parse → Actions → Track ──
        _execute_retention_pipeline("jennifer", raw_output, "aiphoneguy")

    except Exception as e:
        logging.error(f"[Scheduler] Jennifer retention failed: {type(e).__name__}: {e}")


def run_carlos_retention():
    try:
        task = Task(
            description=(
                "Search for current best practices in digital marketing agency client retention "
                "and account management. Search for common reasons small businesses cancel marketing "
                "retainers and what successful agencies do to prevent it. "
                "Identify upsell triggers — what service results indicate a client is ready for "
                "AI consulting or additional Worship Digital services. "
                "Develop 3 proactive talking points for client check-ins today: "
                "one celebrating measurable results, one proactively addressing a potential concern, "
                "one positioning the AI consulting conversation."
            ),
            expected_output=(
                "Daily retention brief: (1) 3 proactive talking points for client calls. "
                "(2) GRR protection strategies and early warning signals. "
                "(3) Upsell opportunities to flag to Marcus and Dek. "
                "(4) One retention check-in message template ready to send."
            ),
            agent=carlos,
        )
        crew = Crew(agents=[carlos], tasks=[task], process=Process.sequential, memory=False, verbose=False)
        result = kickoff_fresh(crew)
        raw_output = str(result)
        persist_log("carlos", "retention", raw_output)
        logging.info("[Scheduler] Carlos retention complete.")

        # ── RETENTION PIPELINE: Parse → Actions → Track ──
        _execute_retention_pipeline("carlos", raw_output, "callingdigital")

    except Exception as e:
        logging.error(f"[Scheduler] Carlos retention failed: {type(e).__name__}: {e}")


# ── Specialists ── 10:00, 10:02, 10:04 CST ──────────────────────────────────

def run_nova_intelligence():
    try:
        task = Task(
            description=(
                "Search for AI tools, platforms, and updates released or announced this week "
                "relevant to small and mid-size businesses: automation tools, AI assistants, "
                "workflow optimization, customer service AI, and marketing AI. "
                "Identify 3 specific implementation opportunities for Worship Digital's SMB clients: "
                "which tool, which type of client it's best for, what problem it solves, "
                "and how Worship Digital can deliver it as a billable service."
            ),
            expected_output=(
                "Weekly AI intelligence report: (1) Top 5 AI tool releases or updates relevant to SMBs. "
                "(2) 3 implementation opportunities with tool, client profile, problem solved, and service approach. "
                "(3) One AI trend that should inform Worship Digital's consulting offer this week."
            ),
            agent=nova,
        )
        crew = Crew(agents=[nova], tasks=[task], process=Process.sequential, memory=False, verbose=False)
        result = kickoff_fresh(crew)
        persist_log("nova", "intelligence", str(result))
        logging.info("[Scheduler] Nova intelligence complete.")
    except Exception as e:
        logging.error(f"[Scheduler] Nova intelligence failed: {type(e).__name__}: {e}")


def run_atlas_intel():
    try:
        task = Task(
            description=(
                "Search for DFW car dealership news today: new openings, closings, ownership changes, "
                "expansions, and personnel changes (GM hires, marketing director changes). "
                "Search for dealership Google reviews mentioning slow response, poor digital experience, "
                "or tech issues. Search for dealership job postings related to digital transformation, "
                "BDC, or technology roles. "
                "Compile 3 target dealer briefs: dealership name, group affiliation, AI readiness signal, "
                "and recommended outreach angle for Ryan Data."
            ),
            expected_output=(
                "Daily dealer intelligence report: (1) Top DFW dealership news and personnel changes. "
                "(2) 3 target dealer briefs with name, signal, and outreach recommendation. "
                "(3) Competitive activity — other AI vendors approaching DFW dealerships."
            ),
            agent=atlas,
        )
        crew = Crew(agents=[atlas], tasks=[task], process=Process.sequential, memory=False, verbose=False)
        result = kickoff_fresh(crew)
        persist_log("atlas", "intel", str(result))
        logging.info("[Scheduler] Atlas intel complete.")
    except Exception as e:
        logging.error(f"[Scheduler] Atlas intel failed: {type(e).__name__}: {e}")


def run_phoenix_delivery():
    try:
        task = Task(
            description=(
                "Search for AI implementation case studies and success stories from auto dealerships "
                "or similar B2B service businesses. Search for best practices in AI adoption, "
                "change management in dealerships, and onboarding frameworks for new technology. "
                "Identify one SOP improvement or delivery optimization for the Automotive Intelligence "
                "implementation playbook. Look for new tools or methods to improve implementation speed."
            ),
            expected_output=(
                "Daily delivery intelligence report: (1) Top implementation case study or best practice. "
                "(2) One SOP improvement recommendation with specific steps. "
                "(3) New tools or methods relevant to automotive AI implementation. "
                "(4) One client ROI metric or success framework worth incorporating."
            ),
            agent=phoenix,
        )
        crew = Crew(agents=[phoenix], tasks=[task], process=Process.sequential, memory=False, verbose=False)
        result = kickoff_fresh(crew)
        persist_log("phoenix", "delivery", str(result))
        logging.info("[Scheduler] Phoenix delivery complete.")
    except Exception as e:
        logging.error(f"[Scheduler] Phoenix delivery failed: {type(e).__name__}: {e}")


# ── Master Test Function: All Agents @ 6:30 PM ─────────────────────────────

def run_all_agents_test():
    """
    Master test suite that runs all 15 agents' tasks concurrently.
    Logs results and provides a complete system health check.
    Scheduled for 6:30 PM CST daily.
    """
    logging.info("🧪 [TEST SUITE] Starting all agent tasks test...")
    start_time = datetime.datetime.now(CST)
    results = {
        "start_time": start_time.isoformat(),
        "agents_tested": [],
        "agents_passed": [],
        "agents_failed": [],
        "execution_times": {},
    }

    # Define all test agents with their test tasks
    test_assignments = [
        ("alex", alex, "briefing", run_alex_daily_briefing),
        ("dek", dek, "briefing", run_dek_daily_briefing),
        ("michael_meta", michael_meta, "briefing", run_michael_meta_daily_briefing),
        ("tyler", tyler, "prospecting", run_tyler_prospecting),
        ("marcus", marcus, "prospecting", run_marcus_prospecting),
        ("ryan_data", ryan_data, "prospecting", run_ryan_data_prospecting),
        ("zoe", zoe, "content", run_zoe_content),
        ("sofia", sofia, "content", run_sofia_content),
        ("chase", chase, "content", run_chase_content),
        ("jennifer", jennifer, "retention", run_jennifer_retention),
        ("carlos", carlos, "retention", run_carlos_retention),
        ("nova", nova, "intelligence", run_nova_intelligence),
        ("atlas", atlas, "intel", run_atlas_intel),
        ("phoenix", phoenix, "delivery", run_phoenix_delivery),
    ]

    # Execute each agent test
    for agent_id, agent_obj, log_type, run_func in test_assignments:
        try:
            task_start = datetime.datetime.now(CST)
            logging.info(f"  ▶ Testing {agent_id}...")
            
            # Run the agent task
            run_func()
            
            task_end = datetime.datetime.now(CST)
            exec_time = (task_end - task_start).total_seconds()
            
            results["agents_tested"].append(agent_id)
            results["agents_passed"].append(agent_id)
            results["execution_times"][agent_id] = exec_time
            
            logging.info(f"  ✓ {agent_id} passed in {exec_time:.2f}s")
            
        except Exception as e:
            task_end = datetime.datetime.now(CST)
            exec_time = (task_end - task_start).total_seconds()
            
            results["agents_tested"].append(agent_id)
            results["agents_failed"].append({"agent": agent_id, "error": str(e)})
            results["execution_times"][agent_id] = exec_time
            
            logging.error(f"  ✗ {agent_id} failed after {exec_time:.2f}s: {type(e).__name__}: {e}")

    # Summary
    end_time = datetime.datetime.now(CST)
    total_time = (end_time - start_time).total_seconds()
    results["end_time"] = end_time.isoformat()
    results["total_duration_seconds"] = total_time
    results["pass_rate"] = f"{len(results['agents_passed'])}/{len(results['agents_tested'])} agents passed"

    # Persist test results
    import json
    today = datetime.datetime.now(CST).strftime("%Y-%m-%d")
    test_report_path = os.path.join("logs", f"test_suite_{today}.json")
    try:
        with open(test_report_path, "w") as f:
            json.dump(results, f, indent=2)
        logging.info(f"📊 [TEST SUITE] Results saved to {test_report_path}")
    except Exception as e:
        logging.warning(f"[TEST SUITE] Could not save results: {e}")

    # Log summary
    logging.info(
        f"🧪 [TEST SUITE] Complete — {results['pass_rate']} in {total_time:.2f}s"
    )
    if results["agents_failed"]:
        logging.warning(f"   Failed agents: {[f['agent'] for f in results['agents_failed']]}")

    return results


# ── AVO Intelligence Wrappers (must be defined before scheduler registrations) ─

def _avo_sched_alex():
    _avo_wrap_run("alex", "aiphoneguy", run_alex_daily_briefing)

def _avo_sched_dek():
    _avo_wrap_run("dek", "callingdigital", run_dek_daily_briefing)

def _avo_sched_michael_meta():
    _avo_wrap_run("michael_meta", "autointelligence", run_michael_meta_daily_briefing)

def _avo_sched_tyler():
    _avo_wrap_run("tyler", "aiphoneguy", run_tyler_prospecting)

def _avo_sched_marcus():
    _avo_wrap_run("marcus", "callingdigital", run_marcus_prospecting)

def _avo_sched_ryan_data():
    _avo_wrap_run("ryan_data", "autointelligence", run_ryan_data_prospecting)

def _avo_sched_zoe():
    _avo_wrap_run("zoe", "aiphoneguy", run_zoe_content)

def _avo_sched_sofia():
    _avo_wrap_run("sofia", "callingdigital", run_sofia_content)

def _avo_sched_chase():
    _avo_wrap_run("chase", "autointelligence", run_chase_content)

def _avo_sched_jennifer():
    _avo_wrap_run("jennifer", "aiphoneguy", run_jennifer_retention)

def _avo_sched_carlos():
    _avo_wrap_run("carlos", "callingdigital", run_carlos_retention)

# _avo_sched_nova removed 2026-05-19. CD AI Implementation Director was
# unwired from production routing to free the "nova" namespace for
# Customer Advocate's NOVA buyer agent. The agent's CrewAI definition
# in agents/callingdigital/nova.py and run_nova_intelligence below
# remain available if CD ever re-activates the role.

def _avo_sched_atlas():
    _avo_wrap_run("atlas", "autointelligence", run_atlas_intel)

def _avo_sched_phoenix():
    _avo_wrap_run("phoenix", "autointelligence", run_phoenix_delivery)

def _avo_sched_axiom():
    try:
        from agents.ceo.axiom import run_axiom
        _avo_wrap_run("axiom", "ceo", run_axiom)
    except Exception as e:
        logging.error(f"[AVO] Axiom scheduled run failed: {e}")


# ── Register Scheduler Jobs ──────────────────────────────────────────────────

# CMO Daily — 7:00 AM CT. Reads LIVE engine output (blog posts merged to each
# brand repo `main` + social_registry) via services/cmo_shipped and sends Michael
# the once-a-day marketing-gate brief via Resend; cmo_daily_state.json is now only
# an optional editorial overlay (ignored when stale). Per CMO autonomy spec file
# 58 (B&T handoff step 1).
# 2026-11-06: the CMO Daily send is folded into the CEO Brief (services/ceo_brief).
# POST /admin/cmo-daily-email-now still renders it on demand; nothing schedules it.

# CEO Brief — ONE email a day to Michael (default 7:00 AM CT; CEO_BRIEF_HOUR
# overrides). Replaces the Morning Briefing, the AI-spend email, the APE digest,
# the CMO Daily and every per-event "needs you" stream. Sends on zero days too.
from services.ceo_brief import run_daily as _ceo_brief_daily
_CEO_BRIEF_HOUR = int(os.getenv("CEO_BRIEF_HOUR", "7") or 7)
scheduler.add_job(_ceo_brief_daily, CronTrigger(hour=_CEO_BRIEF_HOUR, minute=0, timezone=CST),
    id="ceo_brief_daily", name=f"CEO Brief — {_CEO_BRIEF_HOUR}:00 AM CT",
    replace_existing=True, misfire_grace_time=3600)


# Agent Driveway call cadence (approved by Michael 2026-12-10). Every 10 min:
# call tasks Michael marked Done in the AvI Twenty get their next attempt
# (Day 0/2/4/7/10/15), the company roll-up, the Person and the pilot stage.
# Queues and logs only: never sends. Key: TWENTY_MIKEY_CONNECTOR_API_KEY.
# AGENT_DRIVEWAY_CADENCE=off disables. See services/agent_driveway_cadence.
def _run_agent_driveway_cadence():
    try:
        from services.agent_driveway_cadence import run as _cadence_run
        summary = _cadence_run()
        if summary.get("processed") or summary.get("status") != "ok":
            logging.info(f"[Paperclip] Agent Driveway cadence: {summary}")
    except Exception as e:
        logging.error(f"[Paperclip] Agent Driveway cadence failed: {e}")

scheduler.add_job(_run_agent_driveway_cadence, IntervalTrigger(minutes=10, timezone=CST),
    id="agent_driveway_cadence_10m", name="Agent Driveway Call Cadence — Every 10min",
    replace_existing=True, misfire_grace_time=600, max_instances=1, coalesce=True)


# LinkedIn comments into the AvI Twenty (approved by Michael 2026-12-11). Every
# 30 min: new comments on the Automotive Intelligence LinkedIn page (read from
# Zernio) become a Person, a Note and a "Reply to ..." task for Michael.
# Record only: never replies or posts. LINKEDIN_COMMENTS_TO_TWENTY=off disables.
# See services/linkedin_comments_to_twenty.
def _run_linkedin_comments_to_twenty():
    try:
        from services.linkedin_comments_to_twenty import run as _li_run
        summary = _li_run()
        if summary.get("recorded") or summary.get("status") != "ok":
            logging.info(f"[Paperclip] LinkedIn comments to Twenty: {summary}")
    except Exception as e:
        logging.error(f"[Paperclip] LinkedIn comments to Twenty failed: {e}")

scheduler.add_job(_run_linkedin_comments_to_twenty, IntervalTrigger(minutes=30, timezone=CST),
    id="linkedin_comments_to_twenty_30m", name="LinkedIn Comments to Twenty — Every 30min",
    replace_existing=True, misfire_grace_time=900, max_instances=1, coalesce=True)


# Studio Social approval gate, step 2. The checker (R8) every 15 min: lists Zernio
# profiles live, pulls back to draft any scheduled post with no verified approval
# for what Zernio holds (dashboard approvals included), reports live ones. The tick
# every 5 min: Iris labels, submits Zernio items as pending_approval, releases
# packs whose items are all approved, expires DM drafts after 24h, and runs the
# DM text rules. Neither has an off switch: the gate has no setting that opens it.
# See services/social_gate_checker.py and services/social_gate_release.py.
def _run_social_gate_checker():
    try:
        from services.social_gate_checker import run_checker
        summary = run_checker()
        if not summary.get("ok") or summary.get("pulled_back") or summary.get("live_unproven"):
            logging.warning(f"[social-gate] checker: ok={summary.get('ok')} "
                            f"profiles={summary.get('profiles_read')} "
                            f"pulled_back={len(summary.get('pulled_back') or [])} "
                            f"live_unproven={len(summary.get('live_unproven') or [])} "
                            f"failures={summary.get('failures')}")
    except Exception as e:
        logging.error(f"[social-gate] checker failed: {type(e).__name__}: {e}")

scheduler.add_job(_run_social_gate_checker, IntervalTrigger(minutes=15, timezone=CST),
    id="social_gate_checker_15m", name="Social Gate Checker (R8), every 15 min",
    replace_existing=True, misfire_grace_time=600, max_instances=1, coalesce=True)


def _run_social_gate_tick():
    try:
        from services.social_gate_release import run_gate_tick
        summary = run_gate_tick()
        if not summary.get("ok") or summary.get("submitted") or summary.get("released"):
            logging.info(f"[social-gate] tick: {summary}")
    except Exception as e:
        logging.error(f"[social-gate] tick failed: {type(e).__name__}: {e}")

scheduler.add_job(_run_social_gate_tick, IntervalTrigger(minutes=5, timezone=CST),
    id="social_gate_tick_5m", name="Social Gate Tick, every 5 min",
    replace_existing=True, misfire_grace_time=300, max_instances=1, coalesce=True)


# ACCOUNTING: Finance Sentinel Phase 1 (OpenRouter only). Approved by Michael
# 2026-12-06 (Decision 3). Read-only, no LLM calls; one line per anomaly into
# the CEO Brief "Needs you" list. 6:45 CT so it lands before the 7:00 Brief.
# Plus one pass ~3 min after each boot so a deploy proves it live; it is
# idempotent (daily fingerprints), so a re-run never double-files.
def _run_finance_sentinel():
    try:
        from services.finance_sentinel import run as _fs_run
        _fs_run(commit=True)
    except Exception as e:
        logging.error(f"[finance-sentinel] run failed: {e}")

scheduler.add_job(_run_finance_sentinel, CronTrigger(hour=6, minute=45, timezone=CST),
    id="finance_sentinel_daily", name="Finance Sentinel (Accounting) — 6:45 AM CT",
    replace_existing=True, misfire_grace_time=3600)
scheduler.add_job(_run_finance_sentinel, "date",
    run_date=datetime.datetime.now(CST) + datetime.timedelta(minutes=3),
    id="finance_sentinel_boot", name="Finance Sentinel — one pass after boot",
    replace_existing=True, misfire_grace_time=600)

# AIFB meetup date-bound reminders (T-1d + morning-of SMS to aifb-evt1
# registrants). No-op unless AIFB_EVENT_DATE makes today a send day; evergreen
# sequences live in GHL workflows, only calendar-keyed sends live here.
from services.aifb_reminders import aifb_reminder_tick as _aifb_reminder_tick
scheduler.add_job(_aifb_reminder_tick, CronTrigger(hour=10, minute=5, timezone=CST),
    id="aifb_reminder_tick_1005", name="AIFB meetup reminders — 10:05 AM CT",
    replace_existing=True, misfire_grace_time=3600)

# CMO override reply-handler — sweeps the CMO override inbox (Reply-To of the
# CMO Daily, default the connected `avi` Gmail) every 15min and files any reply
# from Michael as a `🏁 CMO OVERRIDE` flag in cmo_state.md (the CMO reads its own
# owned file at session start). Fail-closed: an unreachable / needs-reauth inbox
# writes nothing. See services/cmo_override.
def _run_cmo_override_poll():
    try:
        from services.cmo_override import run as _cmo_override_run
        summary = _cmo_override_run()
        if summary.get("filed") or summary.get("status") not in ("ok", None):
            logging.info(f"[Paperclip] CMO override poll: {summary}")
    except Exception as e:
        logging.error(f"[Paperclip] CMO override poll failed: {e}")

scheduler.add_job(_run_cmo_override_poll, IntervalTrigger(minutes=15, timezone=CST),
    id="cmo_override_poll_15m", name="CMO Override Reply Poll — Every 15min",
    replace_existing=True, misfire_grace_time=600)

# CRO Daily Audit — 7:45 (runs before all other agents). Renamed from
# coo_command_daily 2026-06-28 (RS #17). `replace_existing=True` swaps the
# old job id in place on next scheduler refresh.
scheduler.add_job(run_cro_audit, CronTrigger(hour=7, minute=45, timezone=CST),
    id="cro_audit_daily", name="CRO Daily Audit",
    replace_existing=True, misfire_grace_time=3600)

# Flag-router daily digest — 7:50 CDT, before the 8:00 CEO briefings so any
# >24h flag rolls into the morning. Posts to #pit-wall, summarizing every
# open flag grouped by seat + any unrouted targets that need a seats.yaml
# alias added. See services/flag_router.run_daily_digest.
from services.flag_router import run_daily_digest as _flag_router_digest
scheduler.add_job(_flag_router_digest, CronTrigger(hour=7, minute=50, timezone=CST),
    id="flag_router_daily_digest", name="Flag Router Daily Unresolved Digest",
    replace_existing=True, misfire_grace_time=3600)

# WD DMARC Monitor — weekly Sunday 8:00 CDT. Audits the WD primary domain
# (worshipdigital.co — must stay at enforcement) + the two intent-campaign
# warmup domains (bestworshipdigital.com / allworshipdigital.com — at
# p=none during 14d warmup, must re-tighten after WARMUP_GRACE_END).
# Posts to #build-tech via /pit-wall/dispatch on CRITICAL/WARN findings;
# stays quiet when clean. Per IM-WD flag #9.
from services.wd_dmarc_monitor import run_weekly as _wd_dmarc_weekly
scheduler.add_job(_wd_dmarc_weekly, CronTrigger(day_of_week="sun", hour=8, minute=0, timezone=CST),
    id="wd_dmarc_monitor_weekly", name="WD DMARC Monitor — Weekly Sunday",
    replace_existing=True, misfire_grace_time=3600)

# P&P blog -> Klaviyo email rail — weekdays, :20 past each hour 9 AM to 3 PM CT.
# Miriam publishes on Shopify (Tuesdays 9:00 AM); this finds any post published
# today, builds the branded email from the post itself, schedules the Klaviyo
# send for publish+30min (never sooner than now+10), stamps the article with the
# campaign id so it can never double-send, and posts the preview/cancel link to
# #client-marketing-garage. Replaces the human relay that sent the 09-22 email at
# 12:16 instead of 9:30. Kill switch: PP_BLOG_EMAIL_RAIL_ENABLED=0.
from services.pp_blog_email_rail import run_hourly as _pp_blog_email_rail
scheduler.add_job(_pp_blog_email_rail, CronTrigger(day_of_week="mon-fri", hour="9-15", minute=20, timezone=CST),
    id="pp_blog_email_rail", name="P&P Blog Email Rail — weekdays hourly 9-3 CT",
    replace_existing=True, misfire_grace_time=1800)

# AVO Watchdog — hourly infrastructure sweep. Replaces the local launchd
# job at ~/.local/bin/avo-watchdog.sh (which can't fire while the Mac
# sleeps). Checks brand-site HTTP health + avo-telemetry commit freshness,
# posts NEW anomalies to #build-tech via SLACK_BOT_TOKEN. Dedup via
# watchdog_state Postgres table so persistent anomalies don't re-alert.
# Per B&T flag NEW 2026-06-28.
from services.watchdog import run_hourly as _watchdog_hourly
scheduler.add_job(_watchdog_hourly, CronTrigger(minute=0, timezone=CST),
    id="avo_watchdog_hourly", name="AVO Watchdog — Hourly Infra Sweep",
    replace_existing=True, misfire_grace_time=1800)


def _poll_media_worker():
    """Blob-poll auto-trigger clock: nudge the cloud media worker to render the
    next unrendered take from its Blob render queue. The worker owns all listing
    + render + stage logic (tools/media_worker/poller.poll_once); this is only
    the periodic HTTP nudge, fire-and-forget with a short timeout (/poll returns
    immediately after spawning the render, so the POST does not block on it). A
    missed tick is picked up next cycle; the worker being down is already a
    Watchdog anomaly. Inert until MEDIA_WORKER_URL is set, so it ships dark."""
    import requests
    base = (os.getenv("MEDIA_WORKER_URL") or "").rstrip("/")
    if not base:
        return
    token = os.getenv("VIDEO_ROUTINE_TOKEN", "")
    try:
        r = requests.post(f"{base}/poll",
                          headers={"authorization": f"Bearer {token}"}, timeout=15)
        logging.info("[media_worker_poll] %s/poll -> %s %s", base, r.status_code, r.text[:120])
    except requests.RequestException as e:
        logging.warning("[media_worker_poll] nudge failed: %s", e)

scheduler.add_job(_poll_media_worker, CronTrigger(minute="*/15", timezone=CST),
    id="media_worker_poll", name="Media Worker — Blob-poll auto-trigger (15m)",
    replace_existing=True, misfire_grace_time=600)


def _run_slipstream_mwf():
    """Railway Slipstream engine: one full-Slipstream post per ENABLED brand,
    auto-published on a green Vercel build. Replaces the laptop blog engine,
    brand by brand (config/slipstream_brands.yaml enabled flag)."""
    from services.slipstream_engine import run_brand, _load_cfg, due_today
    for brand_key, bcfg in (_load_cfg().get("brands") or {}).items():
        if not bcfg.get("enabled"):
            continue
        # Per-brand CADENCE. Before this, every enabled brand published on all
        # three MWF runs and the only controls were on and off. Slower brands
        # set cadence: weekly / biweekly / off in slipstream_brands.yaml.
        cadence = bcfg.get("cadence", "mwf")
        if not due_today(cadence):
            logging.info("[slipstream] %s skipped: cadence=%s, not due today",
                         brand_key, cadence)
            continue
        try:
            result = run_brand(brand_key)
            # A held/failed run returns a receipt (never raises), so surface it at
            # the RIGHT level: an exhausted queue or a produce/publish miss must
            # stand out in the Railway logs, not hide among the INFO successes.
            if result.get("reason") == "queue_exhausted":
                logging.error("[slipstream] %s HELD: queue exhausted -- refill the topic "
                              "queue or the brand keeps producing nothing", brand_key)
            elif result.get("error") or (result.get("held") and not result.get("ok")):
                logging.warning("[slipstream] %s did NOT publish: %s", brand_key,
                                result.get("error") or result.get("note") or result.get("violations"))
            else:
                logging.info("[slipstream] %s: %s", brand_key,
                             result.get("live_url") or result.get("note") or "ok")
        except Exception as e:
            logging.error("[slipstream] %s run crashed: %s", brand_key, e)

scheduler.add_job(_run_slipstream_mwf, CronTrigger(day_of_week="mon,wed,fri", hour=14, minute=15, timezone=CST),
    id="slipstream_engine_mwf", name="Slipstream Blog Engine — MWF (Railway)",
    replace_existing=True, misfire_grace_time=3600)


def _run_studio_social_weekly():
    """Railway Studio weekly SOCIAL engine (cloud port of studio_weekly_prep).
    Produces next week's gated social for every connected brand and schedules the
    gap-fill into file-103 windows. Replaces the laptop com.studio.weekly-content-
    engine, which is RETIRED at this cutover so the two never double-fire. Same
    Sun 16:50 CT slot; idempotency + post-run verification live inside run_week."""
    from services.studio_social_engine import run_week
    try:
        result = run_week(commit=True)
        logging.info("[studio-social] weekly run: %s", result)
    except Exception as e:
        logging.error("[studio-social] weekly run failed: %s", e)


scheduler.add_job(_run_studio_social_weekly, CronTrigger(day_of_week="sun", hour=16, minute=50, timezone=CST),
    id="studio_social_weekly", name="Studio Weekly Social Engine (Railway)",
    replace_existing=True, misfire_grace_time=3600)


# Decision 4 (Michael, 2026-12-06): Agent Driveway goes SCHEDULED through the AvI
# profile. The 2026-12-06 16:50 run already staged the week of 2026-12-07 without it,
# so ONE Agent-Driveway-only pass runs ~3 min after the deploy that ships this, PINNED
# to the week of 2026-12-07 (3 posts land Tue 12-08, Thu 12-10, Sat 12-12 at 12:15 CT).
# Pinning matters: unpinned on a Monday it would stage the week of 12-14, and the
# Sunday run's idempotency check would then skip EVERY brand for that week.
# Hard window closes 2026-12-08 11:00 CT, before the first slot: no later deploy
# can re-fire it. From 2026-12-13 on, the normal Sunday run includes Agent Driveway.
_AD_FIRST_RUN_UNTIL = CST.localize(datetime.datetime(2026, 12, 8, 11, 0))
_AD_FIRST_RUN_AS_OF = CST.localize(datetime.datetime(2026, 12, 6, 17, 0))  # week_monday = 2026-12-07


def _run_agent_driveway_first_week():
    if datetime.datetime.now(CST) >= _AD_FIRST_RUN_UNTIL:
        logging.info("[studio-social] agent_driveway first-week window closed; not running")
        return
    from services.studio_social_engine import run_week
    try:
        result = run_week(brands=["agent_driveway"], commit=True, force=True,
                          now=_AD_FIRST_RUN_AS_OF)
        logging.info("[studio-social] agent_driveway first week: %s", result)
    except Exception as e:
        logging.error("[studio-social] agent_driveway first week failed: %s", e)


if datetime.datetime.now(CST) < _AD_FIRST_RUN_UNTIL:
    scheduler.add_job(_run_agent_driveway_first_week, "date",
        run_date=datetime.datetime.now(CST) + datetime.timedelta(minutes=3),
        id="studio_social_agent_driveway_first_week",
        name="Studio Social — Agent Driveway first week (one-shot)",
        replace_existing=True, misfire_grace_time=600)


def _run_studio_script_weekly():
    """Studio SCRIPT engine (SPEC A, file 145): every Sunday, EMAIL Michael the
    coming Tuesday's shoot scripts. Email-first is the load-bearing choice: two
    gated sheets rotted unread in the repo because commit+flag was treated as
    delivery. A hand-authored SHOOT_<tuesday>.md in avo-telemetry always wins
    (the engine delivers it verbatim, never overwrites); otherwise it generates
    one script per brand, gates them, commits, and emails. Failures email
    Michael the failure itself; a failed email opens a GitHub issue."""
    from services.studio_script_engine import run
    try:
        result = run()
        log = logging.error if not result.get("ok") else logging.info
        log("[script-engine] weekly run: %s", result)
    except Exception as e:
        logging.error("[script-engine] weekly run crashed: %s", e)


scheduler.add_job(_run_studio_script_weekly, CronTrigger(day_of_week="sun", hour=17, minute=30, timezone=CST),
    id="studio_script_weekly", name="Studio Weekly Shoot-Script Email (Railway)",
    replace_existing=True, misfire_grace_time=3600)


def _run_tp_daily():
    """Railway port of the laptop TP daily heartbeat (com.avo.tp-daily, 07:15 CT).
    Reads live Instantly numbers, commits ONE honest block to team_principal_state.md.
    Idempotent (refuses a second block for a day already written)."""
    from services.tp_daily_engine import run_tp_daily
    try:
        logging.info("[tp-daily] %s", run_tp_daily(commit=True))
    except Exception as e:
        logging.error("[tp-daily] run failed: %s", e)


scheduler.add_job(_run_tp_daily, CronTrigger(hour=7, minute=15, timezone=CST),
    id="tp_daily_railway", name="TP Daily Heartbeat (Railway)",
    replace_existing=True, misfire_grace_time=3600)


def _run_sdr_daily():
    """Daily SDR engine sweep, 06:15 CT (before the 07:15 TP daily so fresh
    opportunities are on the board first). commit=True: verified PASS
    companies become deduped rebuild opportunities in each brand's Twenty
    (dedup = opportunity-existence, so repeat runs never duplicate). Never
    sends outreach -- that switch is a later sub-project. aipg is
    GHL-backed with no Twenty source; the engine refuses it honestly, so
    only the three Twenty brands run. Authorized live by Michael
    2026-07-31 ("all 3 brands live") + realignment plan 2026-08-07."""
    from services.sdr_engine import run_sdr_engine
    # Book'd OUT 2026-12-06 (Michael via TP engine consolidation): SDR drafts for AvI and WD only.
    for brand in ("wd", "avi"):
        try:
            out = run_sdr_engine(brand, commit=True)
            logging.info(
                "[sdr-daily] %s: produced=%s pass=%s needs_human=%s fail=%s "
                "written=%s errors=%s digest=%s",
                brand, out.get("produced"), out.get("pass"),
                out.get("needs_human"), out.get("fail"),
                out.get("written"), out.get("errors"), out.get("digest_path"))
        except Exception as e:
            logging.error("[sdr-daily] %s run failed: %s", brand, e)


scheduler.add_job(_run_sdr_daily, CronTrigger(hour=6, minute=15, timezone=CST),
    id="sdr_daily_railway", name="SDR Engine Daily Sweep (Railway)",
    replace_existing=True, misfire_grace_time=3600)


def _run_first_touch_daily():
    """Weekdays 10:05 CT: SP4 autonomous first touch (owner amendment
    2026-08-07, no approval queue). The engine carries the full guardrail
    stack; SDR_FIRST_TOUCH_ENABLED=1 is the kill switch it checks per send."""
    from services.sdr_first_touch import run_first_touch
    try:
        out = run_first_touch(commit=True)
        logging.info("[first-touch] %s", {k: out[k] for k in
                     ("considered", "sent", "exceptions", "skipped_touched")})
    except Exception as e:
        logging.error("[first-touch] run failed: %s", e)


scheduler.add_job(_run_first_touch_daily,
    CronTrigger(day_of_week="mon-fri", hour=10, minute=5, timezone=CST),
    id="sdr_first_touch_daily", name="SDR First Touch (SP4, weekdays 10:05 CT)",
    replace_existing=True, misfire_grace_time=3600)


def _run_reply_sync():
    """Hourly: Instantly replies -> the brand's Twenty (idempotent per message
    id via intent_inbound). Positives surface with a note + hot-reply SMS;
    noise (bounce/OOO/no) never syncs. Michael works replies from Twenty, not
    Instantly's paywalled Unibox (his ask, 2026-08-07)."""
    from services.instantly_reply_sync import run_reply_sync
    try:
        out = run_reply_sync(commit=True)
        logging.info("[reply-sync] %s", {k: out[k] for k in
                     ("replies_seen", "synced", "deduped", "skipped_noise", "errors")})
    except Exception as e:
        logging.error("[reply-sync] run failed: %s", e)


scheduler.add_job(_run_reply_sync, CronTrigger(minute=50, timezone=CST),
    id="reply_sync_hourly", name="Instantly Reply Sync -> Twenty (hourly)",
    replace_existing=True, misfire_grace_time=1800)


def _run_growth_monitor():
    """Railway port of the laptop outbound monitor (com.avo.growth-monitor, 18:00 CT).
    Bounce/reply/warmup alarms via Instantly, appended to growth_analytics_state.md.
    Idempotent per day."""
    from services.growth_monitor_engine import run_growth_monitor
    try:
        logging.info("[growth-monitor] %s", run_growth_monitor(commit=True))
    except Exception as e:
        logging.error("[growth-monitor] run failed: %s", e)


scheduler.add_job(_run_growth_monitor, CronTrigger(hour=18, minute=0, timezone=CST),
    id="growth_monitor_railway", name="Growth Outbound Monitor (Railway)",
    replace_existing=True, misfire_grace_time=3600)


def _run_sonar_inbox():
    """Sonar engagement-inbox monitor: hourly, cost-scaled. A cheap Zernio poll for
    NEW comments/mentions/ad-post-comments across owned accounts; only NEW items invoke
    Sonar's classifier. No human prompt. DMs are out of scope (Zernio can't see IG/FB)."""
    from services.sonar_inbox import run_sweep
    try:
        logging.info("[sonar] %s", run_sweep(commit=True))
    except Exception as e:
        logging.error("[sonar] sweep failed: %s", e)


scheduler.add_job(_run_sonar_inbox, CronTrigger(minute=7, timezone=CST),
    id="sonar_inbox_hourly", name="Sonar Engagement Inbox Monitor (Railway)",
    replace_existing=True, misfire_grace_time=1800)


def _run_inbox_janitor():
    """Inbox janitor: archive machine-noise threads (CI spam, deploy-bot comments,
    Google Ads promo drip) out of INBOX into a label, per config/inbox_janitor.yaml.
    Archive-only; the lead-escalation rail is untouched and runs before this."""
    from services.inbox_janitor import run_sweep
    try:
        logging.info("[janitor] %s", run_sweep(commit=True))
    except Exception as e:
        logging.error("[janitor] sweep failed: %s", e)


scheduler.add_job(_run_inbox_janitor, IntervalTrigger(hours=6, timezone=CST),
    id="inbox_janitor_6h", name="Inbox Janitor — Machine-Noise Sweep",
    replace_existing=True, misfire_grace_time=3600)


def _run_lead_canary():
    """Funnel standard #8: hourly synthetic lead through AIPG's real path. Verifies the
    lead landed in the system of record + the alert rail fired; pages loudly if not.
    Feeds #17 absence alerting and the 48h-green spend gate. Synthetic = never pages a
    human on success, never writes GHL."""
    from services.lead_canary import run_canary
    try:
        logging.info("[canary] %s", run_canary(commit=True))
    except Exception as e:
        logging.error("[canary] run failed: %s", e)


scheduler.add_job(_run_lead_canary, CronTrigger(minute=23, timezone=CST),
    id="lead_canary_hourly", name="AIPG Funnel Canary (#8, Railway)",
    replace_existing=True, misfire_grace_time=1800)


def _run_elevation_sweep():
    """Review plan-shaped deliverables committed in the last day that were never
    gated. gate() is the blocking primitive, but no single writer exists to block at,
    so this sweep is the net that keeps "nobody called the gate" from being a silent
    pass. The watchdog alarms if this stops running."""
    from services.elevation_gate import sweep
    try:
        logging.info("[elevation] %s", sweep(26))
    except Exception as e:
        logging.error("[elevation] sweep failed: %s", e)


scheduler.add_job(_run_elevation_sweep, CronTrigger(hour=7, minute=10, timezone=CST),
    id="elevation_sweep_daily", name="Elevation Gate Sweep (Railway)",
    replace_existing=True, misfire_grace_time=3600)


def _run_lead_reconcile():
    """Funnel standard #7: daily reconciliation. Pull GHL's own count of website-lead
    contacts and diff against lead_store (system of record); alert on any delta or an
    unreadable CRM. The only control that catches a silently dropped webhook."""
    from services.lead_reconcile import reconcile
    try:
        logging.info("[reconcile] %s", reconcile("aipg", 24, commit=True))
    except Exception as e:
        logging.error("[reconcile] run failed: %s", e)


scheduler.add_job(_run_lead_reconcile, CronTrigger(hour=6, minute=40, timezone=CST),
    id="lead_reconcile_daily", name="AIPG Lead Reconciliation (#7, Railway)",
    replace_existing=True, misfire_grace_time=3600)


def _run_stack_inventory():
    """Regenerate the stack inventory from the LIVE system (running scheduler + served
    routes + declared deps) and commit it to avo-telemetry. Answers "what do we actually
    run?" without anyone maintaining it by hand -- a chore would go cold."""
    from services.stack_inventory import build
    try:
        logging.info("[inventory] %s", build(app, scheduler, commit=True))
    except Exception as e:
        logging.error("[inventory] build failed: %s", e)


scheduler.add_job(_run_stack_inventory, CronTrigger(day_of_week="mon", hour=6, minute=20,
                                                    timezone=CST),
    id="stack_inventory_weekly", name="AVO Stack Inventory (regenerate from live)",
    replace_existing=True, misfire_grace_time=3600)

# CEOs — 8:00, 8:02, 8:04 (once daily — strategic briefing) [AVO wrapped]
scheduler.add_job(_avo_sched_alex, CronTrigger(hour=8, minute=0, timezone=CST),
    id="alex_daily_briefing", name="Alex Daily Briefing",
    replace_existing=True, misfire_grace_time=3600)

scheduler.add_job(_avo_sched_dek, CronTrigger(hour=8, minute=2, timezone=CST),
    id="dek_daily_briefing", name="Dek Daily Briefing",
    replace_existing=True, misfire_grace_time=3600)

scheduler.add_job(_avo_sched_michael_meta, CronTrigger(hour=8, minute=4, timezone=CST),
    id="michael_meta_daily_briefing", name="Michael Meta Daily Briefing",
    replace_existing=True, misfire_grace_time=3600)

# Sales — Tyler/Marcus/Ryan prospect during business hours + overnight runs
# Business hours: 8:30, 10:30, 12:30, 14:30, 16:30 CST
# Overnight:      0:00 (midnight), 4:00 CST
# All 3 agents run every window so RevOps has fresh pipeline by morning
SALES_HOURS = [0, 4, 8, 10, 12, 14, 16]

for hour in SALES_HOURS:
    scheduler.add_job(
        _avo_sched_tyler,
        CronTrigger(hour=hour, minute=30, timezone=CST),
        id=f"tyler_prospecting_{hour}30",
        name=f"Tyler Prospecting {hour}:30",
        replace_existing=True, misfire_grace_time=3600,
    )
    scheduler.add_job(
        _avo_sched_marcus,
        CronTrigger(hour=hour, minute=32, timezone=CST),
        id=f"marcus_prospecting_{hour}32",
        name=f"Marcus Prospecting {hour}:32",
        replace_existing=True, misfire_grace_time=3600,
    )
    scheduler.add_job(
        _avo_sched_ryan_data,
        CronTrigger(hour=hour, minute=34, timezone=CST),
        id=f"ryan_data_prospecting_{hour}34",
        name=f"Ryan Data Prospecting {hour}:34",
        replace_existing=True, misfire_grace_time=3600,
    )

# Marketing — 9:00, 9:02, 9:04 (once daily — content planning) [AVO wrapped]
scheduler.add_job(_avo_sched_zoe, CronTrigger(hour=9, minute=0, timezone=CST),
    id="zoe_daily_content", name="Zoe Daily Content",
    replace_existing=True, misfire_grace_time=3600)

scheduler.add_job(_avo_sched_sofia, CronTrigger(hour=9, minute=2, timezone=CST),
    id="sofia_daily_content", name="Sofia Daily Content",
    replace_existing=True, misfire_grace_time=3600)

scheduler.add_job(_avo_sched_chase, CronTrigger(hour=9, minute=4, timezone=CST),
    id="chase_daily_content", name="Chase Daily Content",
    replace_existing=True, misfire_grace_time=3600)

# Client Success — 9:30, 9:32
scheduler.add_job(run_ghost_drain_callingdigital, CronTrigger(hour=9, minute=20, timezone=CST),
    id="ghost_drain_callingdigital", name="Ghost Blog Drain — Worship Digital",
    replace_existing=True, misfire_grace_time=3600)

# Client Success — 9:30, 9:32 [AVO wrapped]
scheduler.add_job(_avo_sched_jennifer, CronTrigger(hour=9, minute=30, timezone=CST),
    id="jennifer_daily_retention", name="Jennifer Daily Retention",
    replace_existing=True, misfire_grace_time=3600)

scheduler.add_job(_avo_sched_carlos, CronTrigger(hour=9, minute=32, timezone=CST),
    id="carlos_daily_retention", name="Carlos Daily Retention",
    replace_existing=True, misfire_grace_time=3600)

# Specialists — 10:02, 10:04 [AVO wrapped]
# (10:00 Nova slot removed 2026-05-19 with the CD nova retirement.)

scheduler.add_job(_avo_sched_atlas, CronTrigger(hour=10, minute=2, timezone=CST),
    id="atlas_daily_intel", name="Atlas Daily Intel",
    replace_existing=True, misfire_grace_time=3600)

scheduler.add_job(_avo_sched_phoenix, CronTrigger(hour=10, minute=4, timezone=CST),
    id="phoenix_daily_delivery", name="Phoenix Daily Delivery",
    replace_existing=True, misfire_grace_time=3600)

# Master Test Suite (all_agents_test) unscheduled 2026-10-21: it re-ran 14
# production agents every evening "as a test" (~$15/mo of OpenRouter) and its
# output fed nothing. run_all_agents_test() is still callable by hand.

# Quality score snapshot — 6:45 PM CST (after daily activity and test suite)
scheduler.add_job(run_quality_snapshot_daily, CronTrigger(hour=18, minute=45, timezone=CST),
    id="quality_snapshot_daily", name="📈 Daily Quality Snapshot",
    replace_existing=True, misfire_grace_time=3600)

# ── Project Paperclip — RevOps Agents ─────────────────────────────────────────
#
# 2026-06-28: Replaced the hand-coded workflow.py paths (which never invoked
# the CrewAI agents — they were a separate hand-rolled Attio/HubSpot loop)
# with real Crew.kickoff() runners that mirror Marcus's pattern. The rivers/
# workflow.py files are left in place as historical reference but are no
# longer wired to the scheduler. Per RS RevOps fix (post-PR #74 prompt
# retrain — code-side companion).
#
# Each runner pulls a fresh slice of CRM activity into a Task description,
# runs the agent through a one-shot Crew, persists the LLM output as the
# agent's run log, and lets _avo_post_run handle memory + cost tracking.


def _fetch_recent_twenty_people(business_key: str, hours: int) -> list[dict]:
    """Pull people created in the trailing N hours from a Twenty workspace.
    Returns [] on any failure (missing key, bad URL, non-200) — the agent
    still runs and produces a "no new contacts" heartbeat with a real
    explanation, never a silent zero-content log.
    """
    try:
        from tools.twenty import _workspace_config, _headers as _twenty_headers
        base_url, api_key = _workspace_config(business_key)
    except (ImportError, ValueError) as e:
        logging.info("[revops] _fetch_recent_twenty_people skipped for %s: %s", business_key, e)
        return []
    cutoff = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(hours=hours)
    ).isoformat()
    import requests as _requests
    try:
        r = _requests.get(
            f"{base_url}/rest/people",
            headers=_twenty_headers(api_key),
            params={"filter": f"createdAt[gte]:{cutoff}", "limit": 50},
            timeout=15,
        )
        if not r.ok:
            logging.warning("[revops] Twenty people fetch http=%s for %s", r.status_code, business_key)
            return []
        return (r.json().get("data") or {}).get("people") or []
    except Exception as e:
        logging.warning("[revops] Twenty people fetch raised for %s: %s", business_key, e)
        return []


def _fetch_recent_ghl_tagged_contacts(tag_prefixes: list[str], hours: int) -> list[dict]:
    """Pull GHL contacts tagged with any of `tag_prefixes` (e.g. ['tyler-prospect-']),
    created in the trailing N hours. Used by Randy (AIPG) to detect newly-tagged
    prospects awaiting enrollment. Returns [] on any failure."""
    token = (os.environ.get("GHL_API_KEY") or "").strip()
    location = (os.environ.get("GHL_LOCATION_ID") or "").strip()
    if not token or not location:
        return []
    import requests as _requests
    cutoff = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(hours=hours)
    )
    try:
        r = _requests.get(
            "https://services.leadconnectorhq.com/contacts/search",
            headers={
                "Authorization": f"Bearer {token}",
                "Version": "2021-07-28",
                "Content-Type": "application/json",
            },
            params={"locationId": location, "limit": 100},
            timeout=15,
        )
        if not r.ok:
            return []
        contacts = r.json().get("contacts") or []
        out = []
        for c in contacts:
            tags = c.get("tags") or []
            if not any(t.startswith(p) for t in tags for p in tag_prefixes):
                continue
            created = c.get("dateAdded") or c.get("createdAt") or ""
            if created and created < cutoff.isoformat():
                continue
            out.append(c)
        return out
    except Exception as e:
        logging.warning("[revops] GHL tagged-contacts fetch raised: %s", e)
        return []


def _run_revops_crew(agent_name: str, agent_symbol, workspace_label: str, contacts: list[dict],
                    contact_renderer, default_action: str) -> str:
    """Build a Task around the latest CRM slice + run the agent's crew once.

    contact_renderer(contact) -> str (one-line summary for the prompt)
    default_action            : what the agent should still produce when zero
                                contacts are found (so the log is never empty)
    """
    if not contacts:
        # Nothing new to score: write a plain run record instead of paying an
        # LLM to restate "0 contacts" (2026-10-21 cost fix). Still >=200 chars
        # and names what was checked, so the log is never a silent heartbeat.
        checked_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return (
            f"{agent_name} RevOps cycle, {checked_at}. Source checked: {workspace_label}. "
            f"New contacts found this cycle: 0, so no scoring or sequence decisions were needed "
            f"and no LLM call was made. Next cycle: {default_action}. "
            f"If this stays at 0 for a full day, check the CRM pull for {workspace_label}."
        )
    summary = "\n".join(f"- {contact_renderer(c)}" for c in contacts[:25])
    task = Task(
        description=(
            f"You're running your standard RevOps cycle against {workspace_label}.\n\n"
            f"NEW CONTACTS PULLED THIS CYCLE ({len(contacts)} found):\n{summary}\n\n"
            "For each contact, apply your scoring + track-assignment rubric exactly as your "
            "backstory describes it, identify hot leads, and produce per-contact decision "
            "lines plus a run summary. Be explicit about what you scored and which sequences "
            "would fire.\n\n"
            "If zero new contacts arrived: do NOT produce a heartbeat-only log. Output what "
            "you DID check (source, time window, count, last successful read) and what you "
            "would do next cycle. Your output must be >=200 chars per your IRON RULES."
        ),
        agent=agent_symbol,
        expected_output="Per-contact scoring decisions + run summary (>=200 chars).",
    )
    crew = Crew(agents=[agent_symbol], tasks=[task], process=Process.sequential, memory=False, verbose=False)
    result = kickoff_fresh(crew)
    return str(result)


def _brenda_contact_line(p: dict) -> str:
    name = (p.get("name") or {})
    emails = (p.get("emails") or {})
    return (
        f"{(name.get('firstName') or '').strip()} {(name.get('lastName') or '').strip()} "
        f"<{emails.get('primaryEmail','')}>"
        f" — created {p.get('createdAt','')}"
    ).strip()


def _darrell_contact_line(p: dict) -> str:
    return _brenda_contact_line(p)  # same Twenty shape


def _randy_contact_line(c: dict) -> str:
    name = f"{c.get('firstName','')} {c.get('lastName','')}".strip() or c.get("contactName") or "?"
    return f"{name} <{c.get('email','')}> tags={c.get('tags','')} added={c.get('dateAdded','')}"


def _run_randy():
    try:
        contacts = _fetch_recent_ghl_tagged_contacts(["tyler-prospect-"], hours=4)
        raw_output = _run_revops_crew(
            "randy", randy,
            "GoHighLevel (AIPG workspace)",
            contacts, _randy_contact_line,
            "no Tyler-tagged contacts to enroll yet",
        )
        # _avo_post_run already calls persist_log + tracks memory + cost;
        # do NOT also call persist_log directly or every run double-writes.
        _avo_post_run("randy", "aiphoneguy", raw_output, duration_seconds=0.0)
    except Exception as e:
        logging.error(f"[Paperclip] Randy scheduled run failed: {e}")


def _run_brenda():
    try:
        contacts = _fetch_recent_twenty_people("callingdigital", hours=2)
        raw_output = _run_revops_crew(
            "brenda", brenda,
            "Twenty (WD workspace, crm.worshipdigital.co)",
            contacts, _brenda_contact_line,
            "no DataMoon / lead-magnet / CSV import contacts yet",
        )
        _avo_post_run("brenda", "callingdigital", raw_output, duration_seconds=0.0)
    except Exception as e:
        logging.error(f"[Paperclip] Brenda scheduled run failed: {e}")


def _run_darrell():
    try:
        contacts = _fetch_recent_twenty_people("autointelligence", hours=1)
        raw_output = _run_revops_crew(
            "darrell", darrell,
            "Twenty (AvI workspace)",
            contacts, _darrell_contact_line,
            "no Dealership Decision Maker contacts yet",
        )
        _avo_post_run("darrell", "autointelligence", raw_output, duration_seconds=0.0)
    except Exception as e:
        logging.error(f"[Paperclip] Darrell scheduled run failed: {e}")

def _run_joshua():
    try:
        from rivers.ai_phone_guy.pit_wall import joshua_run
        _avo_wrap_run("joshua", "aiphoneguy", joshua_run)
    except Exception as e:
        logging.error(f"[Paperclip] Joshua scheduled run failed: {e}")

def _run_tammy():
    try:
        from rivers.agent_empire.workflow import tammy_run
        _avo_wrap_run("tammy_ae", "agentempire", tammy_run)
    except Exception as e:
        logging.error(f"[Paperclip] Tammy scheduled run failed: {e}")

def _run_wade():
    try:
        from rivers.agent_empire.workflow import wade_run
        _avo_wrap_run("wade_ae", "agentempire", wade_run)
    except Exception as e:
        logging.error(f"[Paperclip] Wade scheduled run failed: {e}")

def _run_debra():
    try:
        from rivers.agent_empire.workflow import debra_run
        _avo_wrap_run("debra", "agentempire", debra_run)
    except Exception as e:
        logging.error(f"[Paperclip] Debra scheduled run failed: {e}")

def _run_clint():
    try:
        from rivers.customer_advocate.workflow import clint_run
        _avo_wrap_run("clint", "customeradvocate", clint_run)
    except Exception as e:
        logging.error(f"[Paperclip] Clint scheduled run failed: {e}")

def _run_sherry():
    try:
        from rivers.customer_advocate.workflow import sherry_run
        _avo_wrap_run("sherry", "customeradvocate", sherry_run)
    except Exception as e:
        logging.error(f"[Paperclip] Sherry scheduled run failed: {e}")

def _run_sterling():
    try:
        from rivers.agent_empire.workflow import sterling_run
        _avo_wrap_run("sterling", "agentempire", sterling_run)
    except Exception as e:
        logging.error(f"[Paperclip] Sterling scheduled run failed: {e}")


# ── Book'd fleet (6 agents — brand parity, ahead of ~2026-07-06 mailbox warmup) ─
# Per bookd_agent_fleet_spec_2026-06-24.md. Stack: Twenty (Book'd workspace) +
# Instantly (meetbookd.com / powerbookd.com); NEVER bookd.cx primary. Run
# functions live in rivers/bookd/workflow.py so these app.py edits stay thin.
def _run_marshall():
    try:
        from rivers.bookd.workflow import marshall_run
        _avo_wrap_run("marshall", "bookd", marshall_run)
    except Exception as e:
        logging.error(f"[Paperclip] Marshall scheduled run failed: {e}")

def _run_cole():
    try:
        from rivers.bookd.workflow import cole_run
        _avo_wrap_run("cole", "bookd", cole_run)
    except Exception as e:
        logging.error(f"[Paperclip] Cole scheduled run failed: {e}")

def _run_hayes():
    try:
        from rivers.bookd.workflow import hayes_run
        _avo_wrap_run("hayes", "bookd", hayes_run)
    except Exception as e:
        logging.error(f"[Paperclip] Hayes scheduled run failed: {e}")

def _run_sutton():
    try:
        from rivers.bookd.workflow import sutton_run
        _avo_wrap_run("sutton", "bookd", sutton_run)
    except Exception as e:
        logging.error(f"[Paperclip] Sutton scheduled run failed: {e}")

def _run_quinn():
    try:
        from rivers.bookd.workflow import quinn_run
        _avo_wrap_run("quinn", "bookd", quinn_run)
    except Exception as e:
        logging.error(f"[Paperclip] Quinn scheduled run failed: {e}")

def _run_reid():
    try:
        from rivers.bookd.workflow import reid_run
        _avo_wrap_run("reid", "bookd", reid_run)
    except Exception as e:
        logging.error(f"[Paperclip] Reid scheduled run failed: {e}")


# Randy (GHL RevOps): every 4 hours
scheduler.add_job(_run_randy, IntervalTrigger(hours=4, timezone=CST),
    id="randy_revops_4h", name="Randy RevOps (GHL) — Every 4h",
    replace_existing=True, misfire_grace_time=3600)

# Brenda (Attio RevOps): every 2 hours
scheduler.add_job(_run_brenda, IntervalTrigger(hours=2, timezone=CST),
    id="brenda_revops_2h", name="Brenda RevOps (Twenty WD) — Every 2h",
    replace_existing=True, misfire_grace_time=3600)

# Darrell (AvI RevOps) unscheduled 2026-10-21 by Michael: he scored new AvI
# Twenty contacts hourly (~$32/mo of OpenRouter), but AvI cold outbound is off,
# so nearly every run scored zero contacts. _run_darrell() is still in the
# manual-trigger map if AvI outbound restarts.

# Joshua (Pit Wall — AI Phone Guy): every 2 hours
scheduler.add_job(_run_joshua, IntervalTrigger(hours=2, timezone=CST),
    id="joshua_pitwall_2h", name="Joshua Pit Wall (Instantly) — Every 2h",
    replace_existing=True, misfire_grace_time=3600)

# ── Book'd fleet schedule (per bookd_agent_fleet_spec_2026-06-24.md §1) ────────
# Marshall (CEO): weekly, Monday 8:06 CST (after the other CEO briefs at 8:00-8:04).
scheduler.add_job(_run_marshall, CronTrigger(day_of_week="mon", hour=8, minute=6, timezone=CST),
    id="marshall_weekly_brief", name="Marshall Weekly Principal Brief (Book'd) — Mon 8:06",
    replace_existing=True, misfire_grace_time=3600)

# Cole (Sales): daily + interval — same business-hours + overnight windows as
# the other sales agents (8:36 offset to avoid colliding with Tyler/Marcus/Ryan).
# Outbound stays HELD-for-warmup inside Cole's own gates until ~2026-07-06.
for hour in SALES_HOURS:
    scheduler.add_job(
        _run_cole,
        CronTrigger(hour=hour, minute=36, timezone=CST),
        id=f"cole_outbound_{hour}36",
        name=f"Cole Outbound (Book'd) {hour}:36",
        replace_existing=True, misfire_grace_time=3600,
    )

# Hayes (RevOps): hourly during business hours (8-18 CST), 2x after-hours (0, 4).
for hour in (0, 4, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18):
    scheduler.add_job(
        _run_hayes,
        CronTrigger(hour=hour, minute=50, timezone=CST),
        id=f"hayes_revops_{hour}50",
        name=f"Hayes RevOps (Book'd) {hour}:50",
        replace_existing=True, misfire_grace_time=3600,
    )

# Sutton (Marketing): daily 9:06 CST (alongside the other marketing agents).
scheduler.add_job(_run_sutton, CronTrigger(hour=9, minute=6, timezone=CST),
    id="sutton_daily_marketing", name="Sutton Daily Marketing (Book'd)",
    replace_existing=True, misfire_grace_time=3600)

# Quinn (Customer Success): daily 9:34 CST (alongside the other CS agents).
scheduler.add_job(_run_quinn, CronTrigger(hour=9, minute=34, timezone=CST),
    id="quinn_daily_cs", name="Quinn Daily Customer Success (Book'd)",
    replace_existing=True, misfire_grace_time=3600)

# Reid (Intelligence): daily 10:06 CST (alongside the other intelligence agents).
scheduler.add_job(_run_reid, CronTrigger(hour=10, minute=6, timezone=CST),
    id="reid_daily_intel", name="Reid Daily Intelligence (Book'd)",
    replace_existing=True, misfire_grace_time=3600)

# 2026-11-06: the Morning Briefing send is gone; its data (pipeline, agent
# activity) feeds the CEO Brief (services/ceo_brief, scheduled above).

# Infrastructure (CTO) — daily 7:30am CDT sweep: domain SSL, agent run anomalies,
# error patterns. Writes findings to avo-telemetry/infrastructure_state.md.
def _run_infrastructure_sweep():
    try:
        from services.infrastructure_sweep import cto_daily_sweep
        summary = cto_daily_sweep()
        logging.info(f"[Paperclip] CTO daily sweep: {summary}")
    except Exception as e:
        logging.error(f"[Paperclip] CTO daily sweep failed: {e}")

scheduler.add_job(_run_infrastructure_sweep, CronTrigger(hour=7, minute=30, timezone=CST),
    id="cto_daily_sweep", name="Infrastructure (CTO) Daily Sweep — 7:30am CST",
    replace_existing=True, misfire_grace_time=1800)

# Persona Executor (APE) — polls agent_handoffs every 60s for Infrastructure
# flags that need autonomous execution. Phase 1: Infrastructure only.
def _run_ape_tick():
    try:
        from services.persona_executor import ape_tick
        result = ape_tick()
        logging.info(f"[Paperclip] APE tick: {result}")
    except Exception as e:
        logging.error(f"[Paperclip] APE tick failed: {e}")

scheduler.add_job(_run_ape_tick, IntervalTrigger(seconds=60, timezone=CST),
    id="ape_persona_executor_tick", name="APE Persona Executor — Every 60s",
    replace_existing=True, misfire_grace_time=120)

# 2026-11-06: the APE 6 PM digest and the 7:55 AI-spend email are gone. Routine
# ships drain into the CEO Brief's "Shipped yesterday" (queue rows are marked sent
# only after the Brief actually sent) and AI spend is its Money section.

# APE Post-Snapshot Sweep — runs every 30 min to catch ships that crossed
# their 24h post window and need delta computation.
def _run_ape_post_snapshot():
    try:
        from services.ape_ship_telemetry import record_post_snapshots_and_flag
        n = record_post_snapshots_and_flag()
        if n:
            logging.info(f"[Paperclip] APE post-snapshot flagged {n} regressions")
    except Exception as e:
        logging.error(f"[Paperclip] APE post-snapshot failed: {e}")

scheduler.add_job(_run_ape_post_snapshot, IntervalTrigger(minutes=30, timezone=CST),
    id="ape_post_snapshot_sweep", name="APE Post-Snapshot Sweep — Every 30min",
    replace_existing=True, misfire_grace_time=600)

# Postal Agent (Phase 4) — poll every connected inbox every 15 min: pull new
# mail via the Gmail history cursor, classify, and run the destination writers
# (Twenty / Slack / Gmail labels). Real writes are gated behind
# POSTAL_WRITES_ENABLED; until it's set the pass runs in dry-run (log-only).
def _run_postal_sweep():
    try:
        from agents.postal.postal_agent import process_all_accounts
        summary = process_all_accounts(limit_per_account=20)
        logging.info(f"[Paperclip] Postal sweep: {summary}")
    except Exception as e:
        logging.error(f"[Paperclip] Postal sweep failed: {e}")

scheduler.add_job(_run_postal_sweep, IntervalTrigger(minutes=15, timezone=CST),
    id="postal_sweep_15m", name="Postal Agent Sweep — Every 15min",
    replace_existing=True, misfire_grace_time=600)

# Postal Agent — daily prune of the postal_processed idempotency log (90d TTL).
def _run_postal_prune():
    try:
        from agents.postal.postal_agent import prune_processed
        removed = prune_processed(ttl_days=90)
        if removed:
            logging.info(f"[Paperclip] Postal prune removed {removed} rows")
    except Exception as e:
        logging.error(f"[Paperclip] Postal prune failed: {e}")

scheduler.add_job(_run_postal_prune, CronTrigger(hour=4, minute=15, timezone=CST),
    id="postal_prune_daily", name="Postal Agent Prune — 4:15am CST",
    replace_existing=True, misfire_grace_time=3600)

# WD "CRM push" reply-trigger (avo-telemetry file 72, D3). Sweeps the WD inbox,
# detects an inbound reply that says "CRM push", auto-sends the 2a scoping form.
# Sender degrades gracefully (Loops txn -> Resend -> manual-pending); idempotent
# via WD/crm-push-handled + WD/crm-push-pending Gmail labels.
def _run_wd_crm_push_responder():
    try:
        from services.wd_crm_push_responder import run as _wd_crm_push_run
        summary = _wd_crm_push_run()
        if summary.get("matched"):
            logging.info(f"[Paperclip] WD CRM-push responder: {summary}")
    except Exception as e:
        logging.error(f"[Paperclip] WD CRM-push responder failed: {e}")

scheduler.add_job(_run_wd_crm_push_responder, IntervalTrigger(minutes=15, timezone=CST),
    id="wd_crm_push_responder_15m", name="WD CRM-push Reply Responder — Every 15min",
    replace_existing=True, misfire_grace_time=600)

# Persona Cron Loop Phase B — KPI metrics collector.
# Walks scorecards, dispatches each KPI to its connector, writes kpi_snapshots
# rows. Personas read snapshots in Phase C. Cadence buckets fire offset 15min
# before persona wakes so the snapshot is fresh when read.
# Plan: docs/superpowers/plans/2026-06-26-persona-cron-loop-phase-b-metrics-collector.md
def _run_metrics_collector(cadence: str):
    try:
        from services.metrics_collector import run as _collector_run
        summary = _collector_run(cadence)
        logging.info(f"[Paperclip] metrics_collector({cadence}): {summary}")
    except Exception as e:
        logging.error(f"[Paperclip] metrics_collector({cadence}) failed: {e}")

# Hourly KPIs (CRO time-sensitive, B&T agent_error_rate, token burn).
scheduler.add_job(lambda: _run_metrics_collector("hourly"),
    CronTrigger(minute=15, timezone=CST),
    id="metrics_collector_hourly", name="KPI Collector — Hourly",
    replace_existing=True, misfire_grace_time=300)

# Every-4h KPIs (B&T uptime checks during business hours).
scheduler.add_job(lambda: _run_metrics_collector("every_4h"),
    CronTrigger(hour="6,10,14,18,22", minute=15, timezone=CST),
    id="metrics_collector_every_4h", name="KPI Collector — Every 4h",
    replace_existing=True, misfire_grace_time=600)

# Daily KPIs (most marketing + operations KPIs).
scheduler.add_job(lambda: _run_metrics_collector("daily"),
    CronTrigger(hour=6, minute=0, timezone=CST),
    id="metrics_collector_daily", name="KPI Collector — Daily 6 AM",
    replace_existing=True, misfire_grace_time=1800)

# Weekly KPIs (trend metrics — Monday 5:30 AM).
scheduler.add_job(lambda: _run_metrics_collector("weekly"),
    CronTrigger(day_of_week="mon", hour=5, minute=30, timezone=CST),
    id="metrics_collector_weekly", name="KPI Collector — Weekly (Mon 5:30 AM)",
    replace_existing=True, misfire_grace_time=3600)

# Monthly KPIs (MRR, podcast episodes, churn — 1st of month 5 AM).
scheduler.add_job(lambda: _run_metrics_collector("monthly"),
    CronTrigger(day=1, hour=5, minute=0, timezone=CST),
    id="metrics_collector_monthly", name="KPI Collector — Monthly (1st 5 AM)",
    replace_existing=True, misfire_grace_time=7200)

# Persona Cron Loop Phase C1 — persona wake buckets.
# Each persona wakes on its scorecard's cron_cadence, reads latest snapshots,
# classifies KPIs, consults its runbook, appends to owner_brief_queue.
# C1 ships only B&T live (PERSONA_WAKE_ENABLED gate defaults to 'bt'); C4 adds
# CRO + CMO; C5 fans out to the remaining 6. Wake buckets fire 20-30 min AFTER
# the metrics_collector buckets so the snapshot is fresh when the persona reads it.
# Plan: docs/superpowers/plans/2026-06-27-persona-cron-loop-phase-c-wake-and-owners-brief.md
def _run_persona_wake(cadence: str):
    try:
        from services.persona_wake import wake_all_for_cadence
        summaries = wake_all_for_cadence(cadence)
        logging.info(f"[Paperclip] persona_wake({cadence}): {summaries}")
    except Exception as e:
        logging.error(f"[Paperclip] persona_wake({cadence}) failed: {e}")

# Every-4h wakes (B&T today; CRO later per its hourly scorecard cadence)
scheduler.add_job(lambda: _run_persona_wake("every_4h"),
    CronTrigger(hour="6,10,14,18,22", minute=45, timezone=CST),
    id="persona_wake_every_4h", name="Persona Wake — Every 4h (:45 offset)",
    replace_existing=True, misfire_grace_time=900,
    max_instances=1)

# Hourly wakes (reserved for CRO in C4 — deploys quiet until PERSONA_WAKE_ENABLED
# includes 'cro'; keeps the job registered so C4 rollout is env-flip, not deploy)
scheduler.add_job(lambda: _run_persona_wake("hourly"),
    CronTrigger(minute=45, timezone=CST),
    id="persona_wake_hourly", name="Persona Wake — Hourly (:45)",
    replace_existing=True, misfire_grace_time=600,
    max_instances=1)

# Twice-daily wakes (CMO + Internal Marketing + Pit Wall in C4/C5)
scheduler.add_job(lambda: _run_persona_wake("twice_daily"),
    CronTrigger(hour="7,18", minute=45, timezone=CST),
    id="persona_wake_twice_daily", name="Persona Wake — Twice Daily (7am/6pm :45)",
    replace_existing=True, misfire_grace_time=1800,
    max_instances=1)

# Daily wakes (CMG + Agent Empire + B2B Ops + Customer Advocate in C5)
scheduler.add_job(lambda: _run_persona_wake("daily"),
    CronTrigger(hour=9, minute=15, timezone=CST),
    id="persona_wake_daily", name="Persona Wake — Daily 9:15am",
    replace_existing=True, misfire_grace_time=3600,
    max_instances=1)

# Tammy (Skool Community): every 6 hours
scheduler.add_job(_run_tammy, IntervalTrigger(hours=6, timezone=CST),
    id="tammy_community_6h", name="Tammy Community (Skool) — Every 6h",
    replace_existing=True, misfire_grace_time=3600)

# Wade (Sponsor Outreach): Monday 9am CST
scheduler.add_job(_run_wade, CronTrigger(day_of_week="mon", hour=9, minute=0, timezone=CST),
    id="wade_sponsors_mon9am", name="Wade Sponsor Outreach — Mon 9am",
    replace_existing=True, misfire_grace_time=3600)

# Debra (Content Producer): Monday 6am CST
scheduler.add_job(_run_debra, CronTrigger(day_of_week="mon", hour=6, minute=0, timezone=CST),
    id="debra_content_mon6am", name="Debra Content Producer — Mon 6am",
    replace_existing=True, misfire_grace_time=3600)

# Clint (Technical Builder): 10am CST daily
scheduler.add_job(_run_clint, CronTrigger(hour=10, minute=10, timezone=CST),
    id="clint_build_daily", name="Clint Technical Builder — Daily 10:10am",
    replace_existing=True, misfire_grace_time=3600)

# Sherry (Web Design): 11am CST daily
scheduler.add_job(_run_sherry, CronTrigger(hour=11, minute=0, timezone=CST),
    id="sherry_design_daily", name="Sherry Web Design — Daily 11am",
    replace_existing=True, misfire_grace_time=3600)

# Sterling (Web Agent): daily 7am CST
scheduler.add_job(_run_sterling, CronTrigger(hour=7, minute=0, timezone=CST),
    id="sterling_web_daily", name="Sterling Web Agent — Daily 7am",
    replace_existing=True, misfire_grace_time=3600)

# Axiom CEO Orchestration: 11:30 PM CST daily (after all agents finish)
scheduler.add_job(_avo_sched_axiom, CronTrigger(hour=23, minute=30, timezone=CST),
    id="axiom_ceo_nightly", name="AXIOM CEO Orchestration — Nightly 11:30pm",
    replace_existing=True, misfire_grace_time=3600)

# Cockpit Bridge: poll avo-telemetry every 60s for new flags and close completed ones
try:
    from services.cockpit_bridge import (
        bridge_tick as _cockpit_bridge_tick,
        ensure_table as _cockpit_bridge_ensure_table,
    )

    try:
        _cockpit_bridge_ensure_table()
    except Exception as _bridge_migrate_err:
        logging.warning(f"[CockpitBridge] table migration failed: {_bridge_migrate_err}")

    def _run_cockpit_bridge_tick():
        try:
            stats = _cockpit_bridge_tick()
            if stats["new"]["created"] or stats["close"]["closed"]:
                logging.info(f"[CockpitBridge] tick stats: {stats}")
        except Exception as e:
            logging.warning(f"[CockpitBridge] tick failed: {e}")

    scheduler.add_job(
        _run_cockpit_bridge_tick,
        IntervalTrigger(seconds=60),
        id="cockpit_bridge_tick",
        name="Cockpit Bridge — poll every 60s",
        replace_existing=True,
        misfire_grace_time=60,
        max_instances=1,
    )
except Exception as _bridge_reg_err:
    logging.warning(f"[CockpitBridge] scheduler registration failed: {_bridge_reg_err}")

# Heartbeat: ping an external watcher every 5 minutes so we get alerted
# when Paperclip silently dies (process crash, OOM, Railway outage,
# scheduler hung). Configure HEARTBEAT_URL in Railway env vars to enable.
# See ~/avo-telemetry/paperclip_uptime_setup.md for the setup runbook.
try:
    from services.heartbeat import ping_heartbeat as _ping_heartbeat, get_heartbeat_url as _get_heartbeat_url

    if _get_heartbeat_url():
        scheduler.add_job(
            _ping_heartbeat,
            IntervalTrigger(minutes=5),
            id="heartbeat_external_watcher",
            name="Heartbeat — external dead-man's-switch ping",
            replace_existing=True,
            misfire_grace_time=120,
            max_instances=1,
        )
        logging.info("[Heartbeat] HEARTBEAT_URL set — scheduled 5-min ping job")
    else:
        logging.info("[Heartbeat] HEARTBEAT_URL not set — heartbeat ping disabled")
except Exception as _hb_reg_err:
    logging.warning(f"[Heartbeat] scheduler registration failed: {_hb_reg_err}")

# Approval Digest: weekly Sunday 6PM CT, send one digest per business_key
# that has pending_approval artifacts and a configured DIGEST_RECIPIENT_<KEY>.
try:
    def _run_weekly_digest():
        try:
            from services.approval_digest import (
                build_and_send_digest,
                known_business_keys_with_pending,
            )
            keys = known_business_keys_with_pending()
            if not keys:
                logging.info("[digest] weekly run: no businesses with pending artifacts")
                return
            for bk in keys:
                try:
                    res = build_and_send_digest(bk)
                    logging.info("[digest] weekly run business_key=%s result=%s", bk, res)
                except Exception as e:
                    logging.error("[digest] weekly run failed for %s: %s", bk, e)
        except Exception as e:
            logging.error(f"[digest] weekly job error: {e}")

    scheduler.add_job(
        _run_weekly_digest,
        CronTrigger(day_of_week="sun", hour=18, minute=0, timezone=CST),
        id="approval_digest_weekly",
        name="Approval Digest — Sunday 6:00 PM CT",
        replace_existing=True,
        misfire_grace_time=3600,
        max_instances=1,
    )
except Exception as _digest_reg_err:
    logging.warning(f"[digest] scheduler registration failed: {_digest_reg_err}")

# Book'd autonomous ad pipeline runner — fires when bridge routes a flag
# to to_agent='bookd_pipeline'. Same shape as the other agent runners (no
# args, returns None). Pulls pending bookd_pipeline handoffs from
# agent_handoffs and processes each via services.book_d_ad_pipeline.run().
def _bookd_pipeline_runner_wrapper():
    try:
        from services.bookd_pipeline_runner import runner as _bookd_runner
        _bookd_runner()
    except Exception as e:
        logging.error(f"[BookdPipeline] runner failed: {e}")

# Backstop scheduled poll: every 5 min, in case event-driven trigger missed
# a handoff. Cheap (one DB SELECT, returns immediately when nothing pending).
try:
    scheduler.add_job(
        _bookd_pipeline_runner_wrapper,
        IntervalTrigger(minutes=5),
        id="bookd_pipeline_poll",
        name="Book'd Pipeline — backstop poll every 5 min",
        replace_existing=True,
        misfire_grace_time=300,
        max_instances=1,
    )
except Exception as _bookd_sched_err:
    logging.warning(f"[BookdPipeline] scheduler registration failed: {_bookd_sched_err}")

# Agent Triggers: register every scheduled runner so the bridge can fire
# them on demand when BRIDGE_EVENT_DRIVEN=true. Same functions that
# APScheduler already calls, same side effects, same code paths — just
# now-instead-of-later. Default off; no change in behavior until the
# env var flips to true.
try:
    from services.agent_triggers import register_runner as _register_agent_runner

    _AGENT_RUNNER_BINDINGS = {
        # _avo_sched_ family (daily cron schedule)
        "alex":         _avo_sched_alex,
        "dek":          _avo_sched_dek,
        "michael_meta": _avo_sched_michael_meta,
        "tyler":        _avo_sched_tyler,
        "marcus":       _avo_sched_marcus,
        "ryan_data":    _avo_sched_ryan_data,
        "zoe":          _avo_sched_zoe,
        "sofia":        _avo_sched_sofia,
        "chase":        _avo_sched_chase,
        "jennifer":     _avo_sched_jennifer,
        "carlos":       _avo_sched_carlos,
        # "nova" removed 2026-05-19 — Paperclip CD nova retired from
        # production routing. Namespace reserved for Customer Advocate.
        "atlas":        _avo_sched_atlas,
        "phoenix":      _avo_sched_phoenix,
        "axiom":        _avo_sched_axiom,
        # _run_ family (interval or weekly)
        "randy":        _run_randy,
        "brenda":       _run_brenda,
        "darrell":      _run_darrell,
        "joshua":       _run_joshua,
        "tammy":        _run_tammy,
        "wade":         _run_wade,
        "debra":        _run_debra,
        "clint":        _run_clint,
        "sherry":       _run_sherry,
        "sterling":     _run_sterling,
        # Pipeline runners (synchronous orchestrators, not CrewAI agents)
        "bookd_pipeline": _bookd_pipeline_runner_wrapper,
    }

    for _name, _fn in _AGENT_RUNNER_BINDINGS.items():
        _register_agent_runner(_name, _fn)

    logging.info(
        "[AgentTrigger] registered %d runners for event-driven mode",
        len(_AGENT_RUNNER_BINDINGS),
    )
except Exception as _trigger_reg_err:
    logging.warning(f"[AgentTrigger] runner registration failed: {_trigger_reg_err}")

# Changelog: Friday 5pm CST
def _run_changelog():
    try:
        from paperclip.changelog_gen import run_changelog
        run_changelog()
    except Exception as e:
        logging.error(f"[Paperclip] Changelog generation failed: {e}")

scheduler.add_job(_run_changelog, CronTrigger(day_of_week="fri", hour=17, minute=0, timezone=CST),
    id="changelog_friday_5pm", name="Weekly Changelog — Fri 5pm",
    replace_existing=True, misfire_grace_time=3600)

# The old "LIVE DEMO 7:56 PM" one-time job was removed 2026-10-21: once 7:56 PM
# had passed it fired 5 seconds after every boot, re-running every agent on
# each deploy or restart.


RUN_NOW_SCOPES = {
    "pp_blog_email": [
        ("pp_blog_email_rail", _pp_blog_email_rail),
    ],
    "ceo": [
        ("alex_daily_briefing", run_alex_daily_briefing),
        ("dek_daily_briefing", run_dek_daily_briefing),
        ("michael_meta_daily_briefing", run_michael_meta_daily_briefing),
    ],
    "sales": [
        ("tyler_prospecting", run_tyler_prospecting),
        ("marcus_prospecting", run_marcus_prospecting),
        ("ryan_data_prospecting", run_ryan_data_prospecting),
    ],
    "content": [
        ("zoe_content", run_zoe_content),
        ("sofia_content", run_sofia_content),
        ("chase_content", run_chase_content),
    ],
    "sofia": [
        ("sofia_content", run_sofia_content),
    ],
    "zoe": [
        ("zoe_content", run_zoe_content),
    ],
    "chase": [
        ("chase_content", run_chase_content),
    ],
    "ghost": [
        ("ghost_drain_callingdigital", run_ghost_drain_callingdigital),
    ],
    "briefing": [
        ("morning_briefing", lambda: __import__("rivers.shared.morning_briefing", fromlist=["morning_briefing_run"]).morning_briefing_run()),
    ],
    "infra": [
        ("cto_daily_sweep", lambda: __import__("services.infrastructure_sweep", fromlist=["cto_daily_sweep"]).cto_daily_sweep()),
    ],
    "ape_test": [
        ("ape_tick", lambda: __import__("services.persona_executor", fromlist=["ape_tick"]).ape_tick()),
    ],
    "retention": [
        ("jennifer_retention", run_jennifer_retention),
        ("carlos_retention", run_carlos_retention),
    ],
    "specialists": [
        ("nova_intelligence", run_nova_intelligence),
        ("atlas_intel", run_atlas_intel),
        ("phoenix_delivery", run_phoenix_delivery),
    ],
    "quality": [
        ("quality_snapshot_daily", run_quality_snapshot_daily),
    ],
    # Canonical scope name post-2026-06-28 rename. `coo` kept as a back-compat
    # alias one block below so old curl invocations + cockpit triggers don't 404.
    "cro": [
        ("cro_audit", run_cro_audit),
    ],
    "coo": [
        ("cro_audit", run_cro_audit),
    ],
    "axiom": [
        ("axiom_ceo", _avo_sched_axiom),
    ],
    "revops": [
        ("randy_revops", _run_randy),
        ("brenda_revops", _run_brenda),
        ("darrell_revops", _run_darrell),
    ],
    "randy": [
        ("randy_revops", _run_randy),
    ],
    "brenda": [
        ("brenda_revops", _run_brenda),
    ],
    "darrell": [
        ("darrell_revops", _run_darrell),
    ],
    "tammy": [
        ("tammy_community", _run_tammy),
    ],
    "wade": [
        ("wade_sponsors", _run_wade),
    ],
    "debra": [
        ("debra_content", _run_debra),
    ],
    "sterling": [
        ("sterling_web", _run_sterling),
    ],
    "agentempire": [
        ("tammy_community", _run_tammy),
        ("wade_sponsors", _run_wade),
        ("debra_content", _run_debra),
        ("sterling_web", _run_sterling),
    ],
    "clint": [
        ("clint_build", _run_clint),
    ],
    "sherry": [
        ("sherry_design", _run_sherry),
    ],
    "customeradvocate": [
        ("clint_build", _run_clint),
        ("sherry_design", _run_sherry),
    ],
    "all": [
        ("alex_daily_briefing", run_alex_daily_briefing),
        ("dek_daily_briefing", run_dek_daily_briefing),
        ("michael_meta_daily_briefing", run_michael_meta_daily_briefing),
        ("tyler_prospecting", run_tyler_prospecting),
        ("marcus_prospecting", run_marcus_prospecting),
        ("ryan_data_prospecting", run_ryan_data_prospecting),
        ("zoe_content", run_zoe_content),
        ("sofia_content", run_sofia_content),
        ("chase_content", run_chase_content),
        ("jennifer_retention", run_jennifer_retention),
        ("carlos_retention", run_carlos_retention),
        ("nova_intelligence", run_nova_intelligence),
        ("atlas_intel", run_atlas_intel),
        ("phoenix_delivery", run_phoenix_delivery),
        ("randy_revops", _run_randy),
        ("brenda_revops", _run_brenda),
        ("darrell_revops", _run_darrell),
        ("tammy_community", _run_tammy),
        ("wade_sponsors", _run_wade),
        ("debra_content", _run_debra),
        ("sterling_web", _run_sterling),
        ("clint_build", _run_clint),
        ("sherry_design", _run_sherry),
        ("quality_snapshot_daily", run_quality_snapshot_daily),
    ],
}


# ── FastAPI App ──────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── Startup configuration checks
    logging.info(
        "[Startup] env=%s strict=%s postgres=%s ghl=%s zernio=%s llm_model=%s llm_key=%s",
        SETTINGS.environment,
        SETTINGS.strict_startup,
        SETTINGS.postgres_enabled,
        SETTINGS.ghl_ready,
        zernio_ready(),
        SETTINGS.llm_model,
        SETTINGS.llm_api_key_present,
    )
    for warning in SETTINGS.startup_warnings():
        logging.warning(f"[Startup] {warning}")
    fatals = SETTINGS.startup_fatals()
    if fatals:
        for msg in fatals:
            logging.error(f"[Startup] {msg}")
        raise RuntimeError("; ".join(fatals))

    # ── DB init — never crash startup if Postgres isn't ready
    try:
        init_db()
    except Exception as e:
        logging.warning(
            f"[DB] Startup init failed — app will run without Postgres: {e}"
        )

    # ── Auto-apply any pending SQL migrations. Idempotent — already-applied
    # files (recorded in schema_migrations) are skipped; new files run once
    # then get a ledger row. CREATE TABLE IF NOT EXISTS style migrations mean
    # the first run across pre-runner migrations no-ops cleanly. Failures log
    # but don't crash startup.
    try:
        from services.migration_runner import apply_pending
        migration_summary = apply_pending()
        if migration_summary.get("applied"):
            logging.info(f"[Migrations] applied: {migration_summary['applied']}")
        if migration_summary.get("errors"):
            logging.error(f"[Migrations] errors: {migration_summary['errors']}")
    except Exception as e:
        logging.warning(f"[Migrations] runner failed: {e}")

    # ── Revenue tracker init
    try:
        init_revenue_tracker(_db, CST)
        if DATABASE_URL:
            init_revenue_tables()
    except Exception as e:
        logging.warning(f"[Revenue] Init failed — revenue tracking disabled: {e}")

    # ── Register scheduler jobs before startup so readiness is not blocked by bootstrap work
    try:
        from core.scheduler import register_all_jobs
        register_all_jobs(scheduler)
        logging.info("[Paperclip] All river agents registered on scheduler")
    except Exception as e:
        logging.warning(f"[Paperclip] Scheduler job registration failed: {e}")

    # ── Engine consolidation 2026-12-06: deregister the persona crew before start
    try:
        from services.engine_cuts import apply_cuts
        apply_cuts(scheduler)
    except Exception as e:
        logging.error(f"[engine-cuts] apply failed: {e}")

    # ── Scheduler — never crash startup if APScheduler misfires
    try:
        scheduler.start()
        logging.info(f"[Scheduler] Started {len(scheduler.get_jobs())} agent jobs registered.")
    except Exception as e:
        logging.error(f"[Scheduler] Failed to start: {e}")

    startup_bootstrap_task = asyncio.create_task(asyncio.to_thread(_run_startup_bootstrap))
    logging.info("[Startup] Background bootstrap scheduled")

    yield

    # ── Shutdown
    if not startup_bootstrap_task.done():
        startup_bootstrap_task.cancel()

    try:
        scheduler.shutdown(wait=False)
    except Exception:
        pass
    logging.info("[Scheduler] Shut down.")


def _run_startup_bootstrap():
    # ── Twenty schema diff report (item 6 of intent-workflow B&T flag)
    # Non-fatal: logs per-workspace missing Person fields + Signal-object
    # status as WARNINGs so operators see the gap; Twenty schema mutations
    # are a founder-hands operation and we don't block startup on them.
    try:
        from services.twenty_schema import startup_check as _twenty_schema_check
        _twenty_schema_check()
    except Exception as e:
        logging.warning(f"[twenty_schema] startup_check failed: {e}")

    # ── Zernio social media integration init
    try:
        if zernio_ready():
            profiles = get_zernio_profiles()
            logging.info(f"[Zernio] Initialized with {len(profiles)} profile(s)")
            for profile in profiles:
                try:
                    accounts = list_zernio_accounts(profile.get("_id"))
                    logging.info(f"[Zernio] Profile '{profile.get('name')}': {len(accounts)} account(s)")
                except Exception as e:
                    logging.warning(f"[Zernio] Could not list accounts for profile {profile.get('_id')}: {e}")
        else:
            logging.info("[Zernio] Not configured (ZERNIO_API_KEY not set)")
    except Exception as e:
        logging.warning(f"[Zernio] Init failed — social publishing via Zernio disabled: {e}")

    # ── Project Paperclip Rivers — RevOps boot-time kicks
    try:
        # rivers/automotive_intelligence/cleanup.run_cleanup intentionally
        # SKIPPED at boot. It talks to HubSpot, which was retired
        # 2026-06-27 (PR #82). Every container restart was kicking off a
        # ~6min loop that issued ~690 contact-update PATCH calls; HubSpot
        # returned 400 on every one (and would have been Attio-style
        # billing exposure if it'd actually worked), spamming Railway
        # logs and burning bandwidth. PR #110 had this skip; it was lost
        # in a parallel merge with #109 and the line came back. Re-skip
        # surgically here. Job + file kept in place for git-blame; safe
        # to delete in a follow-up sweep.

        try:
            from rivers.ai_phone_guy.workflow import randy_run
            randy_run()
        except Exception as e:
            logging.info(f"[Paperclip] Randy initial run skipped: {e}")
        try:
            from rivers.calling_digital.workflow import brenda_run
            brenda_run()
        except Exception as e:
            logging.info(f"[Paperclip] Brenda initial run skipped: {e}")
        try:
            from rivers.automotive_intelligence.workflow import darrell_run
            darrell_run()
        except Exception as e:
            logging.info(f"[Paperclip] Darrell initial run skipped: {e}")
        try:
            from rivers.agent_empire.workflow import tammy_run
            tammy_run()
        except Exception as e:
            logging.info(f"[Paperclip] Tammy initial run skipped: {e}")
        try:
            from rivers.customer_advocate.workflow import clint_run
            clint_run()
        except Exception as e:
            logging.info(f"[Paperclip] Clint initial run skipped: {e}")
        try:
            from rivers.customer_advocate.workflow import sherry_run
            sherry_run()
        except Exception as e:
            logging.info(f"[Paperclip] Sherry initial run skipped: {e}")

        logging.info("[Paperclip] Initial enrollment pass complete — 5 rivers active")
    except Exception as e:
        logging.warning(f"[Paperclip] River init failed — rivers disabled: {e}")


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)

app = FastAPI(
    title="Paperclip Multi-Agent Revenue Engine",
    description=(
        "AI-native revenue platform powering The AI Phone Guy, Worship Digital, "
        "and Automotive Intelligence. Agents prospect, email, track pipeline, "
        "queue content, and execute retention — autonomously."
    ),
    version=SETTINGS.app_version,
    lifespan=lifespan,
)

# Global exception handler for unhandled errors
from fastapi.responses import JSONResponse
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logging.error(f"[GLOBAL EXCEPTION] {request.url}: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal server error: {exc}"},
    )


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        set_request_id(request_id)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response


app.add_middleware(RequestContextMiddleware)

pitwall_assets_dir = Path(__file__).parent / "static" / "pitwall-react"
pitwall_assets_mount = pitwall_assets_dir / "assets"
if pitwall_assets_mount.exists():
    app.mount("/pitwall-static/assets", StaticFiles(directory=pitwall_assets_mount), name="pitwall-react-assets")
    app.mount("/assets", StaticFiles(directory=pitwall_assets_mount), name="pitwall-react-assets-root")


# ── Dashboard Basic Auth (human Pit Wall pages + their data API ONLY) ──────────
#
# SCOPE IS SAFETY-CRITICAL. This gate is applied ONLY to the explicit set of
# human-facing paths below and defaults OPEN for everything else, so no machine
# webhook, health check, or integration endpoint can ever be caught behind auth.
# (A false-open is recoverable; a false-closed takes down an integration.)
#
# PROTECTED (browser Basic Auth challenge on the page also covers same-origin
# fetch/XHR the React app makes, so the data reads below are covered too):
#   "/"                 React UI shell (root serves index.html in prod)
#   "/dashboard"        Pit Wall dashboard page
#   "/pit-wall"         alias page
#   "/team/..."         React client-side team/agent routes
#   "/assets/..."       built JS/CSS bundle for the React app
#   "/pitwall-static/..." same bundle under its alternate mount
#   "/api/pitwall/..."  all dashboard data reads + clear-alerts (POST)
#   "/api/changelogs"   dashboard changelog viewer feed
#   "/api/cockpit"      AVO business-cockpit stats feed (money/pipeline/health)
#   "/logs/..."         dashboard agent-log history reads
#
# LEFT OPEN (machine surfaces — do NOT protect): /health, /health/ready
# (Railway healthcheck is /health), every /webhooks/*, /ape/webhook/*, /oauth/*,
# /meta/*, /postal/*, /social/*, /admin/*, /bridge/*, /heartbeat/*, /handoffs/*,
# /u/* tracking links, /m/* mobile approval magic-links, /chat, /rivers,
# /paperclip*, /revenue*, /content/*, /pipeline, /ops-report, /tech/*, and every
# /api/* route other than the two dashboard feeds named above.
#
# Credentials come from env (DASHBOARD_USER / DASHBOARD_PASS via Doppler ->
# Railway) and are read at request time. If either is unset, the gate fails
# CLOSED for these human paths only (returns 401) and never crashes the app.

_DASH_AUTH_EXACT = {"/", "/dashboard", "/pit-wall", "/inventory", "/org", "/revenue", "/prospects", "/ryan", "/elevation", "/api/changelogs", "/api/cockpit"}
_DASH_AUTH_PREFIXES = ("/team/", "/assets/", "/pitwall-static/", "/api/pitwall/", "/logs/")
_DASH_AUTH_REALM = "AVO Pit Wall"


def _dashboard_path_is_protected(path: str) -> bool:
    """True only for the explicit human-facing dashboard surface. Default OPEN."""
    if path in _DASH_AUTH_EXACT:
        return True
    return any(path.startswith(prefix) for prefix in _DASH_AUTH_PREFIXES)


def _dashboard_auth_ok(authorization: Optional[str]) -> bool:
    """Validate an HTTP Basic Authorization header against env credentials.

    Fails closed (returns False) when DASHBOARD_USER / DASHBOARD_PASS are unset,
    so a misconfigured env locks humans out rather than exposing the dashboard.
    Uses constant-time comparison to avoid leaking the credential by timing.
    """
    expected_user = os.environ.get("DASHBOARD_USER", "")
    expected_pass = os.environ.get("DASHBOARD_PASS", "")
    if not expected_user or not expected_pass:
        return False
    if not authorization or not authorization.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(authorization.split(" ", 1)[1].strip()).decode("utf-8")
    except Exception:
        return False
    user, sep, pwd = decoded.partition(":")
    if not sep:
        return False
    user_ok = secrets.compare_digest(user, expected_user)
    pass_ok = secrets.compare_digest(pwd, expected_pass)
    return user_ok and pass_ok


class DashboardBasicAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if _dashboard_path_is_protected(request.url.path):
            if not _dashboard_auth_ok(request.headers.get("Authorization")):
                return PlainTextResponse(
                    "Authentication required.",
                    status_code=401,
                    headers={"WWW-Authenticate": f'Basic realm="{_DASH_AUTH_REALM}"'},
                )
        return await call_next(request)


app.add_middleware(DashboardBasicAuthMiddleware)


# ── Studio Social approval gate, step 2: the approval page ─────────────────────
# approve.automotiveintelligence.io serves ONLY the /gate routes ("/" is the page),
# and the /gate routes are 404 on every other host, Railway's *.up.railway.app
# included. The host is read from the Host header only. ApprovalHostIsolation is
# added LAST so it runs FIRST, before any other middleware or route.
# See services/social_gate_page.py.
from services.social_gate_page import ApprovalHostIsolation as _GateHostIsolation  # noqa: E402
from services.social_gate_page import router as _social_gate_router  # noqa: E402
app.include_router(_social_gate_router)
app.add_middleware(_GateHostIsolation)


# ── Auth ─────────────────────────────────────────────────────────────────────

class AuthRequest(BaseModel):
    agent_id: str
    message: str


def validate_key(authorization: Optional[str] = Header(None)):
    if not API_KEYS:
        if SETTINGS.environment == "production":
            raise HTTPException(
                status_code=503,
                detail="Protected endpoints are disabled: API_KEYS is required in production.",
            )
        return True
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header.")
    token = authorization.split("Bearer ")[1].strip()
    if token not in API_KEYS:
        raise HTTPException(status_code=403, detail="Invalid API key.")
    return True


def validate_bookd_agent_key(authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
    """Auth for the partner-agent port (/bookd/agent/* + /bookd/mcp) ONLY.

    A SEPARATE credential universe from the master API_KEYS: a partner key unlocks
    nothing else in this app, and master keys do NOT unlock this surface.

    Keys live in Postgres (services/partner_keys), not in env, for one reason: Michael
    must be able to REVOKE INSTANTLY. A store lookup takes effect on the next request;
    an env var would need a redeploy. Returns the GRANT (scope, can_act), which is the
    only source of the caller's access level -- never the request body."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header.")
    token = authorization.split("Bearer ", 1)[1].strip()
    from services.partner_keys import resolve
    grant = resolve(token)
    if not grant:
        raise HTTPException(status_code=403, detail="Invalid or revoked partner key.")
    return grant


def validate_michael_agent_key(authorization: Optional[str] = Header(None)):
    """Auth for Michael's own agent port (/michael/agent/*) ONLY -- the AVO Bridge.

    Same pattern as the Book'd port: a SEPARATE credential universe from the master
    API_KEYS. The bridge key (env MICHAEL_AGENT_KEYS, comma-separated) unlocks nothing
    else in this app, and master keys do NOT unlock this surface."""
    allowed = [k.strip() for k in (os.getenv("MICHAEL_AGENT_KEYS") or "").split(",") if k.strip()]
    if not allowed:
        raise HTTPException(status_code=503, detail="Michael agent port is not enabled.")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header.")
    token = authorization.split("Bearer ", 1)[1].strip()
    if not any(hmac.compare_digest(token, k) for k in allowed):
        raise HTTPException(status_code=403, detail="Invalid Michael agent key.")
    return True


def validate_routine_or_key(authorization: Optional[str] = Header(None)):
    """Auth for the web-based Slipstream routine endpoints (blog-image + social
    publish). Accepts the master API key OR the scoped SLIPSTREAM_ROUTINE_TOKEN,
    which the cloud routines carry (they cannot hold API_KEYS). Least privilege:
    the scoped token only works on endpoints that call THIS helper, never on the
    endpoints gated by validate_key."""
    from services.routine_auth import routine_token_valid
    if routine_token_valid(authorization, os.getenv("SLIPSTREAM_ROUTINE_TOKEN", "")):
        return True
    return validate_key(authorization)


def get_agent_business(agent_id: str) -> str:
    for biz_key, biz in BUSINESSES.items():
        if agent_id in biz["agents"]:
            return biz["name"]
    return "Unknown Business"


def normalize_agent_id(agent_name: str) -> str:
    """Accept display names (e.g., 'Michael Meta') and normalize to agent ids."""
    normalized = agent_name.lower().strip()
    if normalized in AGENTS:
        return normalized
    normalized = normalized.replace(" ", "_")
    return normalized


# ── Routes ───────────────────────────────────────────────────────────────────

@app.get("/")
async def root():
    react_index = Path(__file__).parent / "static" / "pitwall-react" / "index.html"
    if react_index.exists():
        return FileResponse(str(react_index), media_type="text/html")
    return {"status": "ok", "engine": "revenue", "version": SETTINGS.app_version}


@app.post("/chat")
async def chat(request: AuthRequest, authorization: Optional[str] = Header(None)):
    validate_key(authorization)
    agent_id = normalize_agent_id(request.agent_id)
    if agent_id not in AGENTS:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found.")
    agent = AGENTS[agent_id]
    business_name = get_agent_business(agent_id)
    try:
        task = Task(
            description=request.message,
            expected_output="A detailed, actionable response from the agent.",
            agent=agent,
        )
        crew = Crew(
            agents=[agent],
            tasks=[task],
            process=Process.sequential,
            memory=False,
            verbose=False,
        )
        result = kickoff_fresh(crew)
        # Persist interactive output so it is part of historical logs.
        persist_log(agent_id, "chat", str(result))
        return {
            "agent": agent_id,
            "business": business_name,
            "response": str(result),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Agent error: {type(e).__name__}: {e}")


@app.get("/logs/{agent_name}")
async def get_agent_log(agent_name: str):
    """Return the most recent scheduled run for the given agent (Postgres primary, filesystem fallback)."""
    agent_name = normalize_agent_id(agent_name)
    if agent_name not in AGENTS:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_name}' not found.")

    # ── Postgres primary
    if DATABASE_URL:
        try:
            with _db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT content, log_type, run_date, created_at "
                        "FROM agent_logs WHERE agent_name = %s "
                        "ORDER BY created_at DESC LIMIT 1",
                        (agent_name,),
                    )
                    row = cur.fetchone()
            if row:
                content, log_type, run_date, created_at = row
                return PlainTextResponse(
                    content=content,
                    media_type="text/plain",
                    headers={
                        "X-Log-Type": log_type,
                        "X-Run-Date": str(run_date),
                        "X-Created-At": str(created_at),
                    },
                )
        except Exception as e:
            logging.error(f"[DB] get_agent_log query failed: {e}")
            # fall through to filesystem

    # ── Filesystem fallback
    pattern = os.path.join("logs", f"{agent_name}_*.log")
    matches = sorted(glob.glob(pattern), reverse=True)
    if not matches:
        raise HTTPException(status_code=404, detail=f"No logs found for agent '{agent_name}'.")
    with open(matches[0], "r") as f:
        content = f.read()
    return PlainTextResponse(content=content, media_type="text/plain")


@app.get("/logs/{agent_name}/history")
async def get_agent_log_history(agent_name: str, limit: int = 30):
    """Return metadata for the last N runs for the given agent (Postgres only)."""
    agent_name = normalize_agent_id(agent_name)
    if agent_name not in AGENTS:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_name}' not found.")
    if not DATABASE_URL:
        raise HTTPException(status_code=503, detail="Postgres not configured.")
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, log_type, run_date, created_at, LEFT(content, 200) AS preview "
                    "FROM agent_logs WHERE agent_name = %s "
                    "ORDER BY created_at DESC LIMIT %s",
                    (agent_name, limit),
                )
                rows = cur.fetchall()
        return JSONResponse(content={
            "agent": agent_name,
            "runs": [
                {
                    "id": r[0],
                    "log_type": r[1],
                    "run_date": str(r[2]),
                    "created_at": str(r[3]),
                    "preview": r[4],
                }
                for r in rows
            ],
        })
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"DB error: {e}")


# ── Revenue Dashboard Endpoints ─────────────────────────────────────────────


@app.get("/revenue")
async def revenue_dashboard(business: Optional[str] = None, days: int = 30):
    """Revenue intelligence dashboard — pipeline value, conversion rates, agent performance."""
    summary = get_revenue_summary(business_key=business, days=days)
    return JSONResponse(content=summary)


@app.get("/revenue/daily")
async def revenue_daily(business: Optional[str] = None, days: int = 7):
    """Daily revenue metrics for trend analysis."""
    metrics = get_daily_metrics(business_key=business, days=days)
    return JSONResponse(content={"days": days, "business": business or "all", "metrics": metrics})


@app.get("/content/queue")
async def content_queue_endpoint(business: Optional[str] = None, status: str = "queued", limit: int = 20):
    """Content queue — view pending, queued, or published content pieces."""
    items = get_content_queue(business_key=business, status=status, limit=limit)
    return JSONResponse(content={"status": status, "count": len(items), "items": items})


@app.post("/content/{content_id}/publish")
async def publish_content(content_id: int, authorization: Optional[str] = Header(None)):
    """Mark a content piece as published (after manual review and posting)."""
    validate_key(authorization)
    mark_content_published(content_id)
    return {"status": "published", "content_id": content_id}


@app.post("/content/publish/ghl")
async def publish_content_to_ghl(
    limit: int = 5,
    authorization: Optional[str] = Header(None),
):
    """Publish queued AI Phone Guy content to GHL site workflow with a branded graphic payload."""
    validate_key(authorization)
    if limit < 1:
        limit = 1
    if limit > 25:
        limit = 25

    if not ghl_site_publish_ready():
        raise HTTPException(
            status_code=503,
            detail="GHL site publishing is not configured. Set GHL_API_KEY and GHL_LOCATION_ID in Railway.",
        )

    queued_all = get_content_queue(business_key="aiphoneguy", status="queued", limit=100)
    social_platforms = {"linkedin", "twitter", "x", "instagram", "facebook", "tiktok", "youtube"}
    queued = [q for q in queued_all if (q.get("platform") or "").strip().lower() not in social_platforms][:limit]
    if not queued:
        return {
            "status": "ok",
            "published": 0,
            "failed": 0,
            "results": [],
            "message": "No queued aiphoneguy site content found.",
        }

    published = 0
    failed = 0
    results = []

    for item in queued:
        enriched_item = dict(item)
        enriched_item["business_key"] = "aiphoneguy"
        try:
            publish_result = publish_content_to_ghl_site(enriched_item)
            mark_content_published(item["id"])
            track_event(
                "content_published",
                business_key="aiphoneguy",
                agent_name=item.get("agent_name", "zoe"),
                metadata={
                    "content_id": item.get("id"),
                    "provider": "ghl",
                    "published_url": publish_result.get("url", ""),
                    "slug": publish_result.get("slug", ""),
                },
            )
            results.append(
                {
                    "content_id": item.get("id"),
                    "title": item.get("title", ""),
                    "status": "published",
                    "url": publish_result.get("url", ""),
                    "slug": publish_result.get("slug", ""),
                }
            )
            published += 1
        except Exception as e:
            failed += 1
            logging.warning("[Content] GHL publish failed for content_id=%s: %s", item.get("id"), e)
            track_event(
                "content_publish_failed",
                business_key="aiphoneguy",
                agent_name=item.get("agent_name", "zoe"),
                metadata={
                    "content_id": item.get("id"),
                    "provider": "ghl",
                    "error": str(e),
                },
            )
            results.append(
                {
                    "content_id": item.get("id"),
                    "title": item.get("title", ""),
                    "status": "failed",
                    "error": str(e),
                }
            )

    return {
        "status": "ok",
        "published": published,
        "failed": failed,
        "results": results,
    }


@app.post("/content/publish/ghl/social")
async def publish_content_to_ghl_social_endpoint(
    limit: int = 5,
    authorization: Optional[str] = Header(None),
):
    """Publish queued AI Phone Guy social content via GHL social channels.

    DISABLED 2026-07-12 per CMO flag (cmo_state.md 2026-07-11): the auto-card
    posts this pushed to GHL's planner were off-brand and Michael flagged them.
    AIPG social routes through Zernio once its profile is OAuth-connected;
    the auto-card generator is being superseded by Slipstream social packs.
    Flip AIPG_GHL_SOCIAL_ENABLED=1 only if the CMO explicitly reverses.
    """
    validate_key(authorization)
    if (os.getenv("AIPG_GHL_SOCIAL_ENABLED") or "").strip() != "1":
        raise HTTPException(
            status_code=410,
            detail=(
                "AIPG GHL social publishing is DISABLED per CMO decision "
                "2026-07-11 (off-brand auto-cards). AIPG social routes via "
                "Zernio once connected. Set AIPG_GHL_SOCIAL_ENABLED=1 only "
                "on explicit CMO reversal."
            ),
        )
    if limit < 1:
        limit = 1
    if limit > 25:
        limit = 25

    if not ghl_social_publish_ready():
        raise HTTPException(
            status_code=503,
            detail="GHL social publishing is not configured. Set GHL_API_KEY and GHL_LOCATION_ID in Railway.",
        )

    queued_all = get_content_queue(business_key="aiphoneguy", status="queued", limit=100)
    social_platforms = {"linkedin", "twitter", "x", "instagram", "facebook", "tiktok", "youtube"}
    queued = [q for q in queued_all if (q.get("platform") or "").strip().lower() in social_platforms][:limit]
    if not queued:
        return {
            "status": "ok",
            "published": 0,
            "failed": 0,
            "results": [],
            "message": "No queued aiphoneguy social content found.",
        }

    published = 0
    failed = 0
    results = []

    for item in queued:
        enriched_item = dict(item)
        enriched_item["business_key"] = "aiphoneguy"
        try:
            prep = prepare_social_piece_with_creative_director(
                piece=enriched_item,
                business_key="aiphoneguy",
            )
            creative_item = prep.get("piece", enriched_item)
            publish_result = publish_content_to_ghl_social(creative_item)
            mark_content_published(item["id"])
            track_event(
                "content_published_social",
                business_key="aiphoneguy",
                agent_name=item.get("agent_name", "zoe"),
                metadata={
                    "content_id": item.get("id"),
                    "provider": "ghl_social",
                    "platform": item.get("platform", ""),
                    "published_url": publish_result.get("url", ""),
                    "generated_media": prep.get("generated_media", False),
                    "media_url": prep.get("media_url", ""),
                },
            )
            results.append(
                {
                    "content_id": item.get("id"),
                    "title": item.get("title", ""),
                    "platform": item.get("platform", ""),
                    "status": "published",
                    "url": publish_result.get("url", ""),
                    "generated_media": prep.get("generated_media", False),
                    "media_url": prep.get("media_url", ""),
                    "creative_director": prep.get("creative_director", {}),
                }
            )
            published += 1
        except Exception as e:
            failed += 1
            logging.warning("[Content] GHL social publish failed for content_id=%s: %s", item.get("id"), e)
            track_event(
                "content_publish_failed_social",
                business_key="aiphoneguy",
                agent_name=item.get("agent_name", "zoe"),
                metadata={
                    "content_id": item.get("id"),
                    "provider": "ghl_social",
                    "platform": item.get("platform", ""),
                    "error": str(e),
                },
            )
            results.append(
                {
                    "content_id": item.get("id"),
                    "title": item.get("title", ""),
                    "platform": item.get("platform", ""),
                    "status": "failed",
                    "error": str(e),
                }
            )

    return {
        "status": "ok",
        "published": published,
        "failed": failed,
        "results": results,
    }


@app.post("/content/publish/zernio/{business_key}")
async def publish_content_to_zernio_endpoint(
    business_key: Optional[str] = None,
    limit: int = 5,
    authorization: Optional[str] = Header(None),
):
    """Publish queued social content via Zernio to 14+ platforms (Twitter/X, Instagram, Facebook, LinkedIn, TikTok, YouTube, etc.)"""
    logging.info(f"[Zernio] Endpoint called for business_key={business_key}, limit={limit}")
    validate_routine_or_key(authorization)
    
    if not zernio_ready():
        raise HTTPException(
            status_code=503,
            detail="Zernio is not configured. Set ZERNIO_API_KEY environment variable.",
        )

    if limit < 1:
        limit = 1
    if limit > 25:
        limit = 25

    # Map business keys to Zernio profile names for route purposes
    business_key = (business_key or "aiphoneguy").strip().lower()
    
    # Get queued content for this business
    queued_all = get_content_queue(business_key=business_key, status="queued", limit=100)
    social_platforms = {
        "twitter", "x", "instagram", "facebook", "linkedin", "tiktok", "youtube",
        "pinterest", "reddit", "bluesky", "threads", "googlebusiness", "telegram", "snapchat"
    }
    queued = [q for q in queued_all if (q.get("platform") or "").strip().lower() in social_platforms][:limit]
    
    if not queued:
        return {
            "status": "ok",
            "published": 0,
            "failed": 0,
            "results": [],
            "message": f"No queued {business_key} social content found.",
        }

    published = 0
    failed = 0
    results = []

    # Get Zernio profiles and find the one matching this business
    # Known aliases handle cases where business_key doesn't substring-match the profile name
    # (e.g. "autointelligence" vs "Automotive Intelligence").
    PROFILE_ALIASES = {
        "autointelligence": ["automotiveintelligence", "autointelligence", "automotive intelligence"],
        "aiphoneguy": ["aiphoneguy", "theaiphoneguy", "ai phone guy"],
        "callingdigital": ["callingdigital", "calling digital"],
    }
    try:
        profiles = get_zernio_profiles()
        matching_profile = None
        business_key_norm = re.sub(r"[^a-z0-9]", "", business_key.lower())
        aliases = PROFILE_ALIASES.get(business_key, [business_key_norm])

        for p in profiles:
            profile_name_norm = re.sub(r"[^a-z0-9]", "", (p.get("name") or "").lower())
            if profile_name_norm == business_key_norm:
                matching_profile = p
                break
            if any(alias in profile_name_norm or profile_name_norm in alias for alias in aliases):
                matching_profile = p
                break

        if not matching_profile:
            for p in profiles:
                profile_name_norm = re.sub(r"[^a-z0-9]", "", (p.get("name") or "").lower())
                if business_key_norm and business_key_norm in profile_name_norm:
                    matching_profile = p
                    break

        if not matching_profile:
            forced_profile_id = os.getenv(f"{business_key.upper()}_ZERNIO_PROFILE_ID", "").strip()
            if forced_profile_id:
                for p in profiles:
                    if (p.get("_id") or "").strip() == forced_profile_id:
                        matching_profile = p
                        break
        
        if not matching_profile:
            available = [p.get("name", "") for p in profiles]
            raise HTTPException(
                status_code=503,
                detail=(
                    f"No Zernio profile matched business '{business_key}'. "
                    f"Available profiles: {available}. "
                    f"Set {business_key.upper()}_ZERNIO_PROFILE_ID to force profile mapping."
                ),
            )
        
        profile_id = matching_profile.get("_id")
        profile_name = matching_profile.get("name", "")
    except Exception as e:
        logging.error(f"[Zernio] Failed to get profiles: {e}")
        raise HTTPException(
            status_code=503,
            detail=f"Failed to retrieve Zernio profiles: {e}",
        )

    for item in queued:
        try:
            platform = (item.get("platform") or "").strip().lower()
            if not platform or platform not in social_platforms:
                logging.warning(f"[Zernio] Skipping content {item.get('id')} with unsupported platform '{platform}'")
                continue

            pipeline_result = run_zernio_social_pipeline(
                piece=item,
                business_key=business_key,
                profile_id=profile_id,
                publish_now=True,
                publisher=publish_content_piece_to_zernio,
            )
            raw_result = pipeline_result.get("post", {})
            result = raw_result.get("post") if isinstance(raw_result.get("post"), dict) else raw_result

            post_url = ""
            platform_entries = result.get("platforms") if isinstance(result, dict) else None
            if isinstance(platform_entries, list) and platform_entries:
                post_url = platform_entries[0].get("platformPostUrl", "")
            
            mark_content_published(item["id"])
            track_event(
                "content_published_social",
                business_key=business_key,
                agent_name=item.get("agent_name", "unknown"),
                metadata={
                    "content_id": item.get("id"),
                    "provider": "zernio",
                    "platform": platform,
                    "zernio_post_id": result.get("_id", ""),
                },
            )
            results.append({
                "content_id": item.get("id"),
                "title": item.get("title", ""),
                "platform": platform,
                "status": "published",
                "zernio_post_id": result.get("_id", ""),
                "post_status": result.get("status", "unknown"),
                "post_url": post_url,
                "media_url": pipeline_result.get("media_url"),
                "generated_media": pipeline_result.get("generated_media", False),
                "creative_director": pipeline_result.get("creative_director", {}),
            })
            published += 1
        except Exception as e:
            failed += 1
            logging.error(f"[Zernio] Publish failed for content_id={item.get('id')}: {e}")
            track_event(
                "content_publish_failed_social",
                business_key=business_key,
                agent_name=item.get("agent_name", "unknown"),
                metadata={
                    "content_id": item.get("id"),
                    "provider": "zernio",
                    "platform": item.get("platform", ""),
                    "error": str(e),
                },
            )
            results.append({
                "content_id": item.get("id"),
                "title": item.get("title", ""),
                "platform": item.get("platform", ""),
                "status": "failed",
                "error": str(e),
            })

    return {
        "status": "ok",
        "profile": {
            "id": profile_id,
            "name": profile_name,
        },
        "published": published,
        "failed": failed,
        "results": results,
    }


@app.post("/content/publish/ghl/all")
async def publish_content_to_ghl_all(
    limit_site: int = 5,
    limit_social: int = 5,
    authorization: Optional[str] = Header(None),
):
    """Publish AI Phone Guy site and social content in one run."""
    validate_key(authorization)
    site_result = await publish_content_to_ghl(limit=limit_site, authorization=authorization)
    # Social half is DISABLED per CMO 2026-07-11 (see the social endpoint's
    # kill-switch); don't let its 410 sink the still-live site publish.
    try:
        social_result = await publish_content_to_ghl_social_endpoint(limit=limit_social, authorization=authorization)
    except HTTPException as e:
        social_result = {"status": "disabled", "detail": e.detail}
    return {
        "status": "ok",
        "site": site_result,
        "social": social_result,
    }


@app.post("/content/publish/ghost/{business_key}")
async def publish_content_to_ghost_endpoint(
    business_key: str,
    limit: int = 5,
    authorization: Optional[str] = Header(None),
):
    """Publish queued blog/site content for a Ghost-backed business such as Worship Digital."""
    validate_key(authorization)
    business_key = (business_key or "").strip().lower()
    if not business_key:
        raise HTTPException(status_code=400, detail="business_key is required.")

    if limit < 1:
        limit = 1
    if limit > 25:
        limit = 25

    if not ghost_publish_ready(business_key):
        env_url = f"{business_key.upper()}_GHOST_API_URL"
        env_key = f"{business_key.upper()}_GHOST_ADMIN_API_KEY"
        raise HTTPException(
            status_code=503,
            detail=f"Ghost publishing is not configured for {business_key}. Set {env_url} and {env_key} in Railway.",
        )

    queued_all = get_content_queue(business_key=business_key, status="queued", limit=100)
    social_platforms = {"linkedin", "twitter", "x", "instagram", "facebook", "tiktok", "youtube"}
    queued = [q for q in queued_all if (q.get("platform") or "").strip().lower() not in social_platforms][:limit]
    if not queued:
        return {
            "status": "ok",
            "published": 0,
            "failed": 0,
            "results": [],
            "message": f"No queued {business_key} Ghost content found.",
        }

    published = 0
    failed = 0
    results = []

    for item in queued:
        enriched_item = dict(item)
        enriched_item["business_key"] = business_key
        enriched_item = _normalize_content_pieces([enriched_item], business_key)[0]
        try:
            publish_result = publish_content_to_ghost(enriched_item)
            mark_content_published(item["id"])
            track_event(
                "content_published",
                business_key=business_key,
                agent_name=item.get("agent_name", "content"),
                metadata={
                    "content_id": item.get("id"),
                    "provider": "ghost",
                    "published_url": publish_result.get("url", ""),
                    "slug": publish_result.get("slug", ""),
                },
            )
            results.append(
                {
                    "content_id": item.get("id"),
                    "title": item.get("title", ""),
                    "status": "published",
                    "url": publish_result.get("url", ""),
                    "slug": publish_result.get("slug", ""),
                }
            )
            published += 1
        except Exception as e:
            failed += 1
            logging.warning("[Content] Ghost publish failed for business=%s content_id=%s: %s", business_key, item.get("id"), e)
            track_event(
                "content_publish_failed",
                business_key=business_key,
                agent_name=item.get("agent_name", "content"),
                metadata={
                    "content_id": item.get("id"),
                    "provider": "ghost",
                    "error": str(e),
                },
            )
            results.append(
                {
                    "content_id": item.get("id"),
                    "title": item.get("title", ""),
                    "status": "failed",
                    "error": str(e),
                }
            )

    return {
        "status": "ok",
        "published": published,
        "failed": failed,
        "results": results,
    }


@app.get("/api/changelogs")
async def api_changelogs(week: Optional[int] = None, year: Optional[int] = None):
    """JSON feed for the dashboard changelog section. Returns week list + selected week data."""
    from paperclip.changelog_view import feed
    return JSONResponse(content=feed(week, year))


@app.post("/admin/regenerate-changelog")
async def admin_regenerate_changelog(week: Optional[int] = None, year: Optional[int] = None):
    """Regenerate a changelog for a specific ISO week (or current week if omitted)."""
    from paperclip.changelog_gen import run_changelog
    try:
        filepath = run_changelog(week=week, year=year)
        return {"status": "ok", "filepath": filepath, "week": week, "year": year}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Changelog generation failed: {e}")


@app.post("/admin/backfill-changelogs-to-db")
async def admin_backfill_changelogs_to_db():
    """One-shot: copy committed filesystem changelogs into Postgres (idempotent)."""
    from paperclip.changelog_view import backfill_fs_to_db
    return backfill_fs_to_db()


@app.post("/admin/purge-changelogs-db")
async def admin_purge_changelogs_db():
    """Delete all changelog rows from Postgres. Use before regenerate-all to get a clean rebuild."""
    from paperclip.changelog_view import purge_db
    return purge_db()


@app.post("/admin/regenerate-all-changelogs")
async def admin_regenerate_all_changelogs(start_week: int = 10, end_week: int = 16, year: int = 2026):
    """Regenerate every weekly changelog in [start_week, end_week] — used to pick up
    new template sections (e.g. LLM talking points) across historical weeks."""
    from paperclip.changelog_gen import run_changelog
    results = []
    for w in range(start_week, end_week + 1):
        try:
            fp = run_changelog(week=w, year=year)
            results.append({"week": w, "year": year, "status": "ok", "filepath": fp})
        except Exception as e:
            results.append({"week": w, "year": year, "status": "error", "error": str(e)})
    return {"results": results}


@app.get("/pipeline")
async def pipeline_overview():
    """Quick pipeline overview — how many prospects, emails, opportunities across all businesses."""
    summary = {}
    for biz_key in BUSINESSES:
        summary[biz_key] = get_revenue_summary(business_key=biz_key, days=30)
    return JSONResponse(content=summary)


@app.get("/api/sales/preflight")
async def sales_preflight(authorization: Optional[str] = Header(None)):
    """Return sales execution readiness by provider and sales agent routing."""
    validate_key(authorization)
    return _sales_preflight_report()


@app.get("/api/sales/pipeline")
async def sales_pipeline(
    days: int = 30,
    authorization: Optional[str] = Header(None),
):
    """
    Return pipeline health snapshot: prospects created, emails sent, and
    stage breakdown per business, aggregated from the revenue_events table.
    """
    validate_key(authorization)

    try:
        from tools.revenue_tracker import get_revenue_summary, get_daily_metrics

        businesses = {
            "aiphoneguy": {"name": "The AI Phone Guy", "agents": ["tyler"], "deal_value": 482},
            "callingdigital": {"name": "Worship Digital", "agents": ["marcus"], "deal_value": 2500},
            "autointelligence": {"name": "Automotive Intelligence", "agents": ["ryan_data"], "deal_value": 2500},
        }

        pipeline = {}
        for biz_key, biz_info in businesses.items():
            summary = get_revenue_summary(business_key=biz_key, days=days)
            daily = get_daily_metrics(business_key=biz_key, days=7)

            prospects_created = summary.get("prospect_created", 0)
            emails_sent = summary.get("email_sent", 0)
            demos_booked = summary.get("demo_booked", 0)
            deals_closed = summary.get("deal_closed", 0)
            pipeline_value = prospects_created * biz_info["deal_value"]
            closed_value = deals_closed * biz_info["deal_value"]

            contact_rate = round((emails_sent / prospects_created * 100), 1) if prospects_created else 0
            demo_rate = round((demos_booked / emails_sent * 100), 1) if emails_sent else 0
            close_rate = round((deals_closed / demos_booked * 100), 1) if demos_booked else 0

            pipeline[biz_key] = {
                "business": biz_info["name"],
                "period_days": days,
                "stages": {
                    "prospected": prospects_created,
                    "emailed": emails_sent,
                    "demo_booked": demos_booked,
                    "deals_closed": deals_closed,
                },
                "pipeline_value_usd": pipeline_value,
                "closed_value_usd": closed_value,
                "conversion_rates": {
                    "prospect_to_email_pct": contact_rate,
                    "email_to_demo_pct": demo_rate,
                    "demo_to_close_pct": close_rate,
                },
                "daily_last_7d": daily,
            }

        return JSONResponse(content={"status": "ok", "pipeline": pipeline})

    except Exception as e:
        logging.error(f"[Pipeline] Status endpoint error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/sales/email-templates/report")
async def sales_email_templates_report(
    days: int = 7,
    business_key: str = "",
    authorization: Optional[str] = Header(None),
):
    """Daily template usage and validation quality summary from tracked revenue events."""
    validate_key(authorization)
    result = get_email_template_report(
        business_key=business_key.strip() or None,
        days=max(1, min(days, 90)),
    )
    if "error" in result:
        raise HTTPException(status_code=500, detail=result["error"])
    return JSONResponse(content=result)


@app.post("/admin/run-cro-audit")
async def run_cro_audit_now(authorization: Optional[str] = Header(None)):
    """Trigger CRO Daily Audit immediately. Renamed from /admin/run-coo
    2026-06-28 (RS #17); both routes call the same handler so existing
    cockpit triggers continue to work."""
    validate_key(authorization)
    result = await asyncio.to_thread(run_cro_audit)
    return JSONResponse(content=result)


@app.post("/admin/run-coo")
async def _run_coo_now_alias(authorization: Optional[str] = Header(None)):
    """Back-compat alias for /admin/run-cro-audit (pre-2026-06-28 name)."""
    return await run_cro_audit_now(authorization=authorization)


@app.post("/admin/wd-dmarc-audit")
async def wd_dmarc_audit_now(authorization: Optional[str] = Header(None)):
    """Run the WD DMARC monitor immediately. Mirrors the weekly Sunday
    8:00 CDT scheduler job — useful for ad-hoc hygiene checks + verifying
    fixes after a DMARC record change. Per IM-WD flag #9."""
    validate_key(authorization)
    from services.wd_dmarc_monitor import run_now_json
    result = await asyncio.to_thread(run_now_json)
    return JSONResponse(content=result)


@app.post("/admin/run-script-engine")
async def run_script_engine_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Fire the Studio script engine on demand (same code path as the Sunday
    cron, so a deployed dry-run exercises the REAL entry point). Body:
    {"dry_run": true} generates + gates but neither commits nor emails."""
    validate_key(authorization)
    from services.studio_script_engine import run
    payload = payload or {}
    result = await asyncio.to_thread(run, bool(payload.get("dry_run", False)))
    return JSONResponse(content=result)


@app.get("/health/watchdog")
async def health_watchdog():
    """Read-only snapshot of currently-active watchdog anomalies (from the last
    hourly sweep). Public + cheap (no fresh sweep). The avo-telemetry GitHub
    Actions workflow polls this and opens/closes a GitHub issue -> emails
    Michael, so the alert path lives on a rail, not Slack."""
    from services.watchdog import current_state_json
    return JSONResponse(content=await asyncio.to_thread(current_state_json))


@app.get("/api/cockpit")
async def api_cockpit():
    """Business-stats JSON for the AVO business cockpit (separate from the agent
    Pit Wall). FAST + REAL + FAIL-SAFE:
      - money.interested_humans / needs_review / outbound[] come from the LAST
        STORED TP-daily heartbeat (team_principal_state.md) -- NOT a live Instantly
        pull, so the hot path never blocks on the 4-brand lead pagination.
      - pipeline.* + money.pipeline_open_* read open Twenty opportunities across
        the per-brand workspaces (short timeout; degrades to null on any outage).
      - health.watchdog is the cheap watchdog DB snapshot.
    Never fabricates; a dead source nulls its own fields and adds a health.notes
    string. Behind the SAME dashboard Basic Auth as the Pit Wall (see
    _DASH_AUTH_EXACT); the cockpit front-end calls it server-side with those creds."""
    from services.cockpit_stats import build_cockpit
    return JSONResponse(content=await asyncio.to_thread(build_cockpit))


@app.post("/admin/run-watchdog")
async def run_watchdog_now(authorization: Optional[str] = Header(None)):
    """Fire the AVO Watchdog sweep immediately (same code path as the
    hourly cron). Returns active + new-this-cycle anomalies. Useful for
    verifying after a fix ('did my anomaly clear?') or expanding coverage
    ('does the new URL check work?'). Per B&T flag 2026-06-28."""
    validate_key(authorization)
    from services.watchdog import run_now_json
    result = await asyncio.to_thread(run_now_json)
    return JSONResponse(content=result)


@app.post("/admin/blog-image")
async def blog_image_endpoint(
    payload: Dict[str, Any] = Body(...),
    authorization: Optional[str] = Header(None),
):
    """Generate on-brand blog image(s) via fal for the web-based Slipstream
    routine, which cannot hold FAL_KEY (paperclip does). Returns fal image
    URL(s) the routine downloads and commits into the brand repo's public/blog
    dir, so cloud posts are image-rich (Slipstream: hero + in-body, zero-image
    = auto-HOLD). Never 500s; a fal error comes back as {ok:false,error}."""
    validate_routine_or_key(authorization)
    from services.blog_image import blog_image
    result = await asyncio.to_thread(
        blog_image,
        (payload.get("prompt") or ""),
        business_key=(payload.get("business_key") or ""),
        aspect_ratio=(payload.get("aspect_ratio") or ""),
        pro=bool(payload.get("pro")),
        reference_image_urls=payload.get("reference_image_urls"),
    )
    return JSONResponse(content=result)


@app.post("/admin/social-load")
async def social_load_endpoint(
    payload: Dict[str, Any] = Body(...),
    authorization: Optional[str] = Header(None),
):
    """Distribute a Slipstream social pack for the web-based blog routine, which
    cannot hold ZERNIO_API_KEY (paperclip does). Runs the ONE loader
    (tools/social_load): UTM tagging, queue-guard, attribution registry, Zernio
    scheduling. Body: {jobs:[{brand,platform,content,scheduled_for,content_id,
    entry_point,media_urls?,account_id?}], allow_stack?}. Never 500s."""
    validate_routine_or_key(authorization)
    from services.social_load_service import run_social_load
    result = await asyncio.to_thread(
        run_social_load,
        payload.get("jobs") or [],
        commit=True,
        allow_stack=bool(payload.get("allow_stack")),
    )
    return JSONResponse(content=result)


@app.post("/admin/run-slipstream/{brand_key}")
async def run_slipstream_endpoint(
    brand_key: str,
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Fire the Railway Slipstream engine for ONE brand on demand: produce a
    full-Slipstream post + images and open a PR, or HOLD on a gate. Fully
    observable in railway logs (this is the reliability win over cloud routines).
    Body optional: {"topic": "..."} to force a topic; otherwise the next unchecked
    queue topic is used. Runs synchronously (1-3 min); the caller gets the receipt.

    {"dry_run": true} applies to the shopify_article format (P&P) only: it resolves
    the store, credential and blog and returns the exact article it WOULD create
    without calling the write API, so a client run can be rehearsed. The repo
    formats ignore it."""
    validate_key(authorization)
    from services.slipstream_engine import run_brand
    payload = payload or {}
    topic = payload.get("topic")
    auto_merge = payload.get("auto_merge", True)
    dry_run = bool(payload.get("dry_run", False))
    result = await asyncio.to_thread(run_brand, brand_key, topic=topic,
                                     auto_merge=auto_merge, dry_run=dry_run)
    return JSONResponse(content=result)


@app.post("/admin/run-social")
async def run_social_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Fire the Railway Studio weekly SOCIAL engine on demand (the cloud port of
    the laptop's studio_weekly_prep). Produces next week's posts per connected
    brand, runs the 3 gates (Iris visual / Scrutineer / Conversion), and schedules
    the gap-fill into file-103 windows via the ONE loader. DRY-RUN by default;
    pass {"commit": true} to actually schedule. Book'd is always held (loader
    NoRail). Fully observable in railway logs; returns the structured receipt with
    a post-run verification (ok=false, never a silent success, if nothing landed).
    NOTE: no weekly cron is registered until the laptop cron is retired, so the two
    rails never double-fire. Body optional: {"commit": bool, "brands": ["key",...]}."""
    validate_key(authorization)
    from services.studio_social_engine import run_week
    payload = payload or {}
    result = await asyncio.to_thread(
        run_week,
        brands=payload.get("brands"),
        commit=bool(payload.get("commit")),
        force=bool(payload.get("force")),
    )
    return JSONResponse(content=result)


@app.post("/admin/run-sdr")
async def run_sdr_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Fire the SDR Engine on demand (sub-project #2 of the autonomous SDR
    desk): reads unverified candidates from a brand's Twenty, runs each
    through the Verification Gate (services/sdr_verification_gate.py), and
    routes verified opportunities to the right CRM. SHADOW (dry-run) by
    default -- produces a digest, writes nothing live; pass {"commit": true}
    to write PASS+auto_approved opportunities to CRM. Never sends outreach
    (that switch is a later sub-project). Body optional:
    {"brand": "wd"|"avi"|"aipg"|"bookd", "commit": bool}. NOTE: "aipg" is a
    real brand key but is GHL-backed with no Twenty workspace -- this
    sub-project's only signal source (twenty_unverified) can't read it yet
    (a GHL-read source is a later sub-project), so an aipg run returns a
    normal 200 with an honest "source not available" digest, never a 500."""
    validate_key(authorization)
    from services.sdr_engine import run_sdr_engine
    payload = payload or {}
    result = await asyncio.to_thread(
        run_sdr_engine,
        payload.get("brand") or "wd",
        commit=bool(payload.get("commit")),
    )
    return JSONResponse(content=result)


@app.post("/admin/run-reply-sync")
async def run_reply_sync_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Pull Instantly replies into the brand's Twenty (person + signal + a
    note carrying the reply text + fail-closed classification label) via the
    existing intent_inbound pipeline -- idempotent per Instantly message id.
    Dry-run by default; pass {"commit": true} to write. Noise (bounce /
    autoreply / clear no) is never synced. avi + bookd only (wd cold dormant,
    aipg on GHL, pp has no Twenty workspace). Never sends anything."""
    validate_key(authorization)
    from services.instantly_reply_sync import run_reply_sync
    payload = payload or {}
    result = await asyncio.to_thread(run_reply_sync, bool(payload.get("commit")))
    return JSONResponse(content=result)


@app.post("/admin/run-first-touch")
async def run_first_touch_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """SP4: autonomous first touch, no approval queue (owner amendment
    2026-08-07; spec 2026-08-07-sdr-first-touch-design.md). Dry-run by
    default; {"commit": true} sends live -- through the full guardrail stack
    (source lock, Scrutineering Gate, 5/day/brand cap, verified recipient,
    suppression, window, kill switch SDR_FIRST_TOUCH_ENABLED)."""
    validate_key(authorization)
    from services.sdr_first_touch import run_first_touch
    payload = payload or {}
    result = await asyncio.to_thread(run_first_touch, bool(payload.get("commit")))
    return JSONResponse(content=result)


@app.post("/admin/run-source-discovery")
async def run_source_discovery_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Automated NEW-prospect sourcing via Google Places (New). Dry-run by
    default; {"commit": true} loads genuinely new companies into the brand's
    Twenty (plain name+domain only -- the verification gate does all
    defect/contact/claim work on its own next sweep, unchanged). WD-only
    today. NOT on a cron -- Places has real per-request cost, so cadence and
    batch size are an owner call, same class of decision as ad spend.
    Body: {"brand": "wd", "commit": bool, "cities": [str,...]}."""
    validate_key(authorization)
    from services.sdr_source_discovery import discover_new_companies
    payload = payload or {}
    result = await asyncio.to_thread(
        discover_new_companies,
        payload.get("brand") or "wd",
        commit=bool(payload.get("commit")),
        cities=payload.get("cities"),
    )
    return JSONResponse(content=result)


@app.post("/admin/run-aipg-no-call-close")
async def run_aipg_no_call_close_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """SP5: the no-call-close motion, AIPG-first (Michael, 2026-08-11, after
    processing an agency-outreach video together -- see
    docs/superpowers/specs/2026-08-07-sdr-first-touch-design.md's 2026-08-11
    addendum for the full product-fit reasoning). Sources DFW trades/dental/
    PI-law prospects via Places (New), finds a real quoted missed-call
    review, sends ONE evidence-only email via AIPG's live GHL connection
    (not the Postal-Gmail rail -- AIPG's Postal token is needs_reauth).
    Dry-run by default; {"commit": true} sends live through the full
    guardrail stack (same Scrutineering Gate + kill switch as SP4, shared
    5/day cap pool). NOT on a cron -- Places has real per-request cost, same
    class of decision as ad spend. Body: {"commit": bool, "cities": [str,...]}."""
    validate_key(authorization)
    from services.sdr_aipg_no_call_close import run_no_call_close
    payload = payload or {}
    result = await asyncio.to_thread(
        run_no_call_close,
        commit=bool(payload.get("commit")),
        cities=payload.get("cities"),
    )
    return JSONResponse(content=result)


@app.post("/admin/run-spend-email")
async def run_spend_email_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Fire the daily AI-spend email on demand (same code path as the 07:55 CT
    cron). Body optional: {"day": "YYYY-MM-DD"} to roll up a specific UTC day
    (default: yesterday). Added 2026-08-30 so a metering fix can be verified
    the same hour instead of waiting for tomorrow's cron."""
    validate_key(authorization)
    from datetime import date as _date
    from services.spend_email import send_daily_spend_email
    payload = payload or {}
    day = _date.fromisoformat(payload["day"]) if payload.get("day") else None
    sent = await asyncio.to_thread(send_daily_spend_email, day)
    return JSONResponse(content={"ok": bool(sent), "sent": bool(sent)})


@app.post("/admin/run-inbox-janitor")
async def run_inbox_janitor_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Fire the inbox janitor on demand. DRY-RUN by default (reports what would
    move); pass {"commit": true} to label + archive. Archive-only by design."""
    validate_key(authorization)
    from services.inbox_janitor import run_sweep
    payload = payload or {}
    result = await asyncio.to_thread(run_sweep, commit=bool(payload.get("commit")))
    return JSONResponse(content=result)


@app.post("/admin/run-sonar-inbox")
async def run_sonar_inbox_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Fire the Sonar engagement-inbox monitor on demand (the hourly cron's manual
    twin). Cheap Zernio poll for new comments/mentions/ad-post-comments across owned
    accounts, dedup, classify, escalate. DRY-RUN by default (pulls + classifies but does
    NOT mark handled or email); pass {"commit": true} to act. DMs are out of scope."""
    validate_key(authorization)
    from services.sonar_inbox import run_sweep
    payload = payload or {}
    result = await asyncio.to_thread(run_sweep, commit=bool(payload.get("commit")))
    return JSONResponse(content=result)


@app.post("/admin/run-lead-canary")
async def run_lead_canary_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Funnel standard #8: fire the AIPG synthetic lead canary on demand (the hourly
    cron's manual twin). Pushes a synthetic lead through the real path, verifies the
    durable row + alert rail, pages loudly if red. commit defaults True (records the run
    + pages on fail); pass {"commit": false} for a no-write probe."""
    validate_key(authorization)
    from services.lead_canary import run_canary
    payload = payload or {}
    commit = payload.get("commit", True)
    result = await asyncio.to_thread(run_canary, commit=bool(commit))
    return JSONResponse(content=result)


@app.get("/admin/lead-canary-status")
async def lead_canary_status_endpoint(
    hours: int = 48, authorization: Optional[str] = Header(None),
):
    """The 48h-green spend-gate proof: canary streak + latest run for AIPG."""
    validate_key(authorization)
    from services.lead_canary import green_streak, latest_canary
    streak = await asyncio.to_thread(green_streak, "aipg", hours)
    latest = await asyncio.to_thread(latest_canary, "aipg")
    return JSONResponse(content={"streak": streak, "latest": latest})


@app.post("/admin/run-lead-reconcile")
async def run_lead_reconcile_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Funnel standard #7: run reconciliation on demand. Diffs lead_store (system of
    record) against GHL for the window and alerts on any delta. commit defaults True."""
    validate_key(authorization)
    from services.lead_reconcile import reconcile
    payload = payload or {}
    result = await asyncio.to_thread(
        reconcile, str(payload.get("brand") or "aipg"),
        int(payload.get("hours") or 24), commit=bool(payload.get("commit", True)))
    return JSONResponse(content=result)


# --------------------------------------------------------------------------- #
# Book'd partner-agent port (Ryan's Hermes agent <-> AVO, Book'd-walled).
# Auth = validate_bookd_agent_key (store-backed partner keys, NEVER master API_KEYS).
# Core lives in services/bookd_agent + services/bookd_handoff; MCP front door in
# services/bookd_mcp. Admin handoff endpoints (master key) sit further below.
# --------------------------------------------------------------------------- #
@app.post("/bookd/agent/message")
async def bookd_agent_message_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """One conversational turn with the partner agent, walled to the key's scope."""
    grant = validate_bookd_agent_key(authorization)
    from services.bookd_agent import handle_message
    payload = payload or {}
    result = await asyncio.to_thread(
        handle_message, payload.get("conversation_id"),
        str(payload.get("message") or ""), source=f"{grant['label']}/rest",
        scope=grant["scope"], key_id=grant["id"])
    return JSONResponse(content=result)


@app.get("/bookd/agent/status")
async def bookd_agent_status_endpoint(authorization: Optional[str] = Header(None)):
    """Current status for the key's scope (read-only, secret-scanned)."""
    grant = validate_bookd_agent_key(authorization)
    from services.bookd_agent import status
    return JSONResponse(content=await asyncio.to_thread(status, grant["scope"]))


def _require_avo_scope(grant: Dict[str, Any]) -> None:
    if grant.get("scope") != "avo":
        raise HTTPException(status_code=403,
                            detail=f"requires 'avo' scope; this key is scoped to "
                                   f"{grant.get('scope')!r}")


@app.post("/bookd/agent/search")
async def partner_search_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Search AVO's operating state across every brand and seat ('avo' scope)."""
    grant = validate_bookd_agent_key(authorization)
    _require_avo_scope(grant)
    from services.avo_state import search
    result = await asyncio.to_thread(
        search, str((payload or {}).get("query") or ""), grant["scope"])
    return JSONResponse(content=result)


@app.post("/bookd/agent/read")
async def partner_read_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Read one state file or section, capped per call ('avo' scope)."""
    grant = validate_bookd_agent_key(authorization)
    _require_avo_scope(grant)
    from services.avo_state import read
    p = payload or {}
    result = await asyncio.to_thread(
        read, str(p.get("path") or ""), grant["scope"],
        section=(p.get("section") or None), offset=int(p.get("offset") or 0))
    return JSONResponse(content=result)


@app.post("/bookd/agent/request-action")
async def partner_request_action_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Request a real action. No-effect requests are recorded; anything with blast
    radius is staged for Michael's approval and he is paged."""
    grant = validate_bookd_agent_key(authorization)
    _require_avo_scope(grant)
    if not grant.get("can_act"):
        raise HTTPException(status_code=403, detail="action channel is off for this key")
    from services.partner_actions import request_action
    p = payload or {}
    result = await asyncio.to_thread(
        request_action, str(p.get("action") or ""), p.get("params") or {},
        key_id=grant["id"], requested_by=grant["label"])
    return JSONResponse(content=result)


@app.get("/bookd/agent/action/{request_id}")
async def partner_action_status_endpoint(
    request_id: int, authorization: Optional[str] = Header(None),
):
    """Poll the verdict on an action request."""
    validate_bookd_agent_key(authorization)
    from services.partner_actions import status_for
    return JSONResponse(content=await asyncio.to_thread(status_for, request_id))


@app.get("/bookd/agent/activity")
async def partner_activity_endpoint(
    since: Optional[str] = None,
    limit: int = 40,
    authorization: Optional[str] = Header(None),
):
    """What AVO has been doing, newest first, scope-filtered. Poll with `since`."""
    grant = validate_bookd_agent_key(authorization)
    from services.partner_feed import activity
    result = await asyncio.to_thread(activity, since, scope=grant["scope"], limit=limit)
    return JSONResponse(content=result)


@app.get("/bookd/agent/inbox")
async def partner_inbox_endpoint(authorization: Optional[str] = Header(None)):
    """Messages Michael left for this partner. Reading marks them read."""
    grant = validate_bookd_agent_key(authorization)
    from services.partner_feed import inbox
    result = await asyncio.to_thread(
        inbox, scope=grant["scope"], key_id=grant["id"])
    return JSONResponse(content=result)


@app.post("/bookd/agent/note")
async def partner_note_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Leave a message for Michael. Durable, audited, and it pages him."""
    grant = validate_bookd_agent_key(authorization)
    from services.partner_feed import post_note
    result = await asyncio.to_thread(
        post_note, str((payload or {}).get("body") or ""), author=grant["label"],
        direction="from_partner", scope=grant["scope"], key_id=grant["id"])
    return JSONResponse(content=result)


@app.post("/bookd/agent/handoff")
async def bookd_agent_handoff_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Secure credential handoff: encrypted at rest, Michael approves the install."""
    grant = validate_bookd_agent_key(authorization)
    from services.bookd_handoff import stage
    payload = payload or {}
    result = await asyncio.to_thread(
        stage, str(payload.get("key_name") or ""), str(payload.get("value") or ""),
        f"{grant['label']}/rest")
    return JSONResponse(content=result)


@app.post("/bookd/mcp")
async def bookd_mcp_endpoint(
    request: Request, authorization: Optional[str] = Header(None),
):
    """Stateless MCP (Streamable HTTP, JSON responses) over the same walled core.
    The resolved grant decides which tools the client can see and call."""
    grant = validate_bookd_agent_key(authorization)
    from services.bookd_mcp import handle_rpc
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={
            "jsonrpc": "2.0", "id": None,
            "error": {"code": -32700, "message": "parse error"}})
    if isinstance(payload, list):                      # JSON-RPC batch
        responses = [r for r in (await asyncio.gather(
            *[asyncio.to_thread(handle_rpc, p, grant) for p in payload])) if r is not None]
        return JSONResponse(content=responses) if responses else JSONResponse(
            status_code=202, content=None)
    response = await asyncio.to_thread(handle_rpc, payload, grant)
    if response is None:                               # notification: acknowledge only
        return JSONResponse(status_code=202, content=None)
    return JSONResponse(content=response)


@app.get("/bookd/mcp")
async def bookd_mcp_get_endpoint(authorization: Optional[str] = Header(None)):
    """Stateless server: no SSE stream to open. 405 tells clients to POST."""
    validate_bookd_agent_key(authorization)
    return JSONResponse(status_code=405, content={"detail": "stateless MCP: POST only"})


# --------------------------------------------------------------------------- #
# Michael's own agent port (the AVO Bridge brain). Auth = validate_michael_agent_key
# (scoped MICHAEL_AGENT_KEYS, NEVER master API_KEYS). Core in services/michael_agent.
# --------------------------------------------------------------------------- #
@app.post("/michael/agent/message")
async def michael_agent_message_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """One bridge turn with Michael's telemetry-grounded agent (answers only)."""
    validate_michael_agent_key(authorization)
    from services.michael_agent import handle_message
    payload = payload or {}
    result = await asyncio.to_thread(
        handle_message, payload.get("conversation_id"),
        str(payload.get("message") or ""),
        source=str(payload.get("source") or "bridge"),
        mode=str(payload.get("mode") or "voice"))
    return JSONResponse(content=result)


@app.get("/michael/agent/status")
async def michael_agent_status_endpoint(authorization: Optional[str] = Header(None)):
    """Bridge-brain health: model + telemetry snapshot freshness."""
    validate_michael_agent_key(authorization)
    from services.michael_agent import status
    return JSONResponse(content=await asyncio.to_thread(status))


@app.post("/admin/build-stack-inventory")
async def admin_build_stack_inventory(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Regenerate the stack inventory on demand (the weekly cron's manual twin).
    commit defaults True; pass {"commit": false} for a preview with no write."""
    validate_key(authorization)
    from services.stack_inventory import build
    commit = (payload or {}).get("commit", True)
    result = await asyncio.to_thread(build, app, scheduler, commit=bool(commit))
    return JSONResponse(content=result)


@app.get("/admin/partner-keys")
async def admin_partner_keys_list(authorization: Optional[str] = Header(None)):
    """Every partner key, its scope, and its activity. Hashes are never returned."""
    validate_key(authorization)
    from services.partner_keys import list_keys
    return JSONResponse(content={"keys": await asyncio.to_thread(list_keys)})


@app.post("/admin/partner-key-issue")
async def admin_partner_key_issue(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Mint a partner key (or adopt an existing raw key to change its grant without
    forcing the partner to reconfigure). The raw value is returned ONCE."""
    validate_key(authorization)
    from services.partner_keys import issue
    p = payload or {}
    result = await asyncio.to_thread(
        issue, str(p.get("label") or "partner"), str(p.get("scope") or "bookd"),
        can_act=bool(p.get("can_act")), raw_key=(p.get("raw_key") or None))
    return JSONResponse(content=result)


@app.post("/admin/partner-key-revoke")
async def admin_partner_key_revoke(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """THE KILL SWITCH. Takes effect on the partner's next request, no redeploy."""
    validate_key(authorization)
    from services.partner_keys import revoke
    p = payload or {}
    # Accept either field name. The kill switch should not silently no-op because the
    # caller wrote the obvious synonym, and revoke() now reports a miss either way.
    raw_id = p.get("id", p.get("key_id"))
    if raw_id is None:
        raise HTTPException(status_code=400, detail="id (or key_id) is required")
    result = await asyncio.to_thread(revoke, int(raw_id), str(p.get("reason") or ""))
    if not result.get("ok"):
        return JSONResponse(content=result, status_code=404)
    return JSONResponse(content=result)


@app.post("/admin/partner-key-scope")
async def admin_partner_key_scope(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Narrow or widen a live key ('avo' <-> 'bookd'), or toggle its action channel,
    without cutting the partner off entirely."""
    validate_key(authorization)
    from services.partner_keys import set_can_act, set_scope
    p = payload or {}
    kid = int(p.get("id") or 0)
    out: Dict[str, Any] = {}
    if p.get("scope"):
        out["scope"] = await asyncio.to_thread(set_scope, kid, str(p["scope"]))
    if "can_act" in p:
        out["can_act"] = await asyncio.to_thread(set_can_act, kid, bool(p["can_act"]))
    return JSONResponse(content=out or {"ok": False, "error": "pass scope and/or can_act"})


@app.get("/admin/partner-actions")
async def admin_partner_actions_list(
    status: Optional[str] = None, authorization: Optional[str] = Header(None),
):
    """Action requests from partner agents. Pass ?status=pending for the approval queue."""
    validate_key(authorization)
    from services.partner_actions import list_requests
    return JSONResponse(content={"requests": await asyncio.to_thread(list_requests, status)})


@app.post("/admin/partner-note")
async def admin_partner_note(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Michael -> partner agent. The note waits in the partner's inbox until its agent
    polls, so this works whether or not that agent is currently running."""
    validate_key(authorization)
    from services.partner_feed import post_note
    p = payload or {}
    result = await asyncio.to_thread(
        post_note, str(p.get("body") or ""), author=str(p.get("author") or "michael"),
        direction="to_partner", scope=str(p.get("scope") or "bookd"))
    return JSONResponse(content=result)


@app.get("/admin/partner-notes")
async def admin_partner_notes(limit: int = 50, authorization: Optional[str] = Header(None)):
    """Both directions of the partner mailbox."""
    validate_key(authorization)
    from services.partner_feed import list_notes
    return JSONResponse(content={"notes": await asyncio.to_thread(list_notes, limit)})


@app.post("/admin/partner-action-approve")
async def admin_partner_action_approve(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Approve a gated action request."""
    validate_key(authorization)
    from services.partner_actions import approve
    p = payload or {}
    result = await asyncio.to_thread(approve, int(p.get("id") or 0), str(p.get("note") or ""))
    return JSONResponse(content=result)


@app.post("/admin/partner-action-deny")
async def admin_partner_action_deny(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Deny a gated action request."""
    validate_key(authorization)
    from services.partner_actions import deny
    p = payload or {}
    result = await asyncio.to_thread(deny, int(p.get("id") or 0), str(p.get("note") or ""))
    return JSONResponse(content=result)


@app.get("/admin/bookd-handoffs")
async def admin_bookd_handoffs_endpoint(authorization: Optional[str] = Header(None)):
    """Master-key admin: list staged/revealed credential handoffs (names only)."""
    validate_key(authorization)
    from services.bookd_handoff import list_pending
    return JSONResponse(content={"handoffs": await asyncio.to_thread(list_pending)})


@app.post("/admin/bookd-handoff-reveal")
async def admin_bookd_handoff_reveal_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Master-key admin: ONE-SHOT decrypt of a staged handoff for manual install."""
    validate_key(authorization)
    from services.bookd_handoff import reveal
    result = await asyncio.to_thread(reveal, int((payload or {}).get("id") or 0))
    return JSONResponse(content=result)


@app.post("/admin/bookd-handoff-applied")
async def admin_bookd_handoff_applied_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Master-key admin: mark a revealed handoff as installed in Doppler."""
    validate_key(authorization)
    from services.bookd_handoff import mark_applied
    result = await asyncio.to_thread(mark_applied, int((payload or {}).get("id") or 0))
    return JSONResponse(content=result)


@app.post("/admin/run-tp-daily")
async def run_tp_daily_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Fire the TP daily heartbeat on demand (Railway port of com.avo.tp-daily).
    Reads live Instantly numbers, commits the honest block to team_principal_state.md.
    DRY-RUN by default (returns a preview); pass {"commit": true} to write. Idempotent."""
    validate_key(authorization)
    from services.tp_daily_engine import run_tp_daily
    payload = payload or {}
    result = await asyncio.to_thread(run_tp_daily, commit=bool(payload.get("commit")))
    return JSONResponse(content=result)


@app.post("/admin/run-growth-monitor")
async def run_growth_monitor_endpoint(
    payload: Optional[Dict[str, Any]] = Body(default=None),
    authorization: Optional[str] = Header(None),
):
    """Fire the outbound health monitor on demand (Railway port of
    com.avo.growth-monitor). Bounce/reply/warmup alarms via Instantly, appended to
    growth_analytics_state.md. DRY-RUN by default; {"commit": true} to write. Idempotent."""
    validate_key(authorization)
    from services.growth_monitor_engine import run_growth_monitor
    payload = payload or {}
    result = await asyncio.to_thread(run_growth_monitor, commit=bool(payload.get("commit")))
    return JSONResponse(content=result)


@app.post("/admin/cmo-daily-email-now")
async def cmo_daily_email_now(authorization: Optional[str] = Header(None)):
    """Send the CMO Daily email immediately. Mirrors the 7:00 AM CT scheduler
    job — useful for verifying Resend send + template rendering. Per file 58
    (CMO autonomy spec, B&T handoff step 1)."""
    validate_key(authorization)
    from services.cmo_daily_email import run_daily
    result = await asyncio.to_thread(run_daily)
    return JSONResponse(content=result)


@app.post("/admin/ceo-brief-now")
async def ceo_brief_now(authorization: Optional[str] = Header(None)):
    """Build + send the CEO Brief immediately (same path as the daily job)."""
    validate_key(authorization)
    from services.ceo_brief import run_daily
    result = await asyncio.to_thread(run_daily)
    return JSONResponse(content=result)


@app.get("/brief")
async def ceo_brief_page(k: str = "", fresh: int = 0):
    """The CEO Brief dashboard page. The link in the email carries the token; a
    wrong token 404s so the route is invisible. ?fresh=1 recomputes instead of
    showing the stored morning run (never consumes one-shot queues)."""
    from services import ceo_brief
    if not ceo_brief.token_ok(k):
        raise HTTPException(status_code=404, detail="Not found")
    data = None if fresh else await asyncio.to_thread(ceo_brief.latest_run)
    if data is None:
        data = await asyncio.to_thread(ceo_brief.collect)
    return HTMLResponse(content=ceo_brief.render_html(data, ceo_brief.page_url(), full=True))


@app.get("/brief.json")
async def ceo_brief_json(k: str = "", fresh: int = 0):
    from services import ceo_brief
    if not ceo_brief.token_ok(k):
        raise HTTPException(status_code=404, detail="Not found")
    data = None if fresh else await asyncio.to_thread(ceo_brief.latest_run)
    if data is None:
        data = await asyncio.to_thread(ceo_brief.collect)
    return JSONResponse(content=json.loads(json.dumps(data, default=str)))


@app.post("/admin/cmo-override-poll-now")
async def cmo_override_poll_now(
    dry_run: bool = False,
    authorization: Optional[str] = Header(None),
):
    """Sweep the CMO override inbox now and file any reply to the CMO Daily as a
    CMO OVERRIDE flag in cmo_state.md. Mirrors the 15-min scheduler job. Pass
    ?dry_run=true to detect-only (no flag, no label). Fail-closed: an
    unreachable / needs-reauth inbox returns status 'inbox_unavailable'."""
    validate_key(authorization)
    from services.cmo_override import run as _cmo_override_run
    result = await asyncio.to_thread(_cmo_override_run, dry_run)
    return JSONResponse(content=result)


@app.get("/admin/scoreboard/aipg")
async def aipg_scoreboard_get(
    days: int = 7,
    authorization: Optional[str] = Header(None),
):
    """AIPG funnel scoreboard JSON for the trailing N days (default 7).

    Surfaces Tyler outreach (runs + push status counts), Zoe nurture activity,
    GHL appointment + deal-won counts, and a computed close rate. Where data
    isn't yet wired (Zoe reply tracking, founder-offer take-rate), `notes`
    explains what needs to land for the field to populate.

    Per Pit Wall flag #5 (2026-06-15).
    """
    validate_key(authorization)
    from services.aipg_scoreboard import build_aipg_scoreboard
    days_clamped = max(1, min(int(days), 90))
    board = await asyncio.to_thread(build_aipg_scoreboard, days_clamped)
    return JSONResponse(content=board.to_dict())


@app.get("/admin/scoreboard/pp")
async def pp_scoreboard_get(
    days: int = 7,
    authorization: Optional[str] = Header(None),
):
    """P&P launch scoreboard JSON for the trailing N days (default 7).

    Surfaces Klaviyo signup count + Shopify order/unit/revenue rollup +
    progress toward 250-unit pre-order goal (deadline 2026-07-01). When a
    token is missing the affected metric returns null with an explicit
    `notes` message pointing at the required env var.

    Per Pit Wall flag #4 (2026-06-15).
    """
    validate_key(authorization)
    from services.pp_scoreboard import build_pp_scoreboard
    days_clamped = max(1, min(int(days), 90))
    board = await asyncio.to_thread(build_pp_scoreboard, days_clamped)
    return JSONResponse(content=board.to_dict())


@app.post("/admin/run-now")
async def run_now(
    scope: str = "sales",
    debug: bool = False,
    marcus_vertical: Optional[str] = None,
    authorization: Optional[str] = Header(None),
):
    """Trigger scheduled jobs immediately (authenticated).

    marcus_vertical: optional override (med-spa, pi-law, real-estate, home-builder)
    that forces Marcus onto a specific vertical for this run, bypassing his weekday
    rotation. Useful for on-demand multi-vertical sweeps in the same session.
    Only applies when Marcus is in the scope.
    """
    validate_key(authorization)

    scope = scope.lower().strip()
    jobs = RUN_NOW_SCOPES.get(scope)
    if not jobs:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid scope '{scope}'. Valid scopes: {', '.join(sorted(RUN_NOW_SCOPES.keys()))}",
        )

    if marcus_vertical:
        marcus_vertical = marcus_vertical.lower().strip()
        if marcus_vertical not in {"med-spa", "pi-law", "real-estate", "home-builder"}:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid marcus_vertical '{marcus_vertical}'. Valid: med-spa, pi-law, real-estate, home-builder",
            )

    started_at = datetime.datetime.now(CST).isoformat()

    async def _run_job(job_name, fn):
        try:
            if job_name == "marcus_prospecting" and marcus_vertical:
                fn_result = await asyncio.to_thread(fn, marcus_vertical)
            else:
                fn_result = await asyncio.to_thread(fn)
            row = {"job": job_name, "status": "ok"}
            if debug and isinstance(fn_result, dict):
                row["debug"] = fn_result
            return row
        except Exception as e:
            logging.error(f"[RunNow] {job_name} failed: {type(e).__name__}: {e}")
            return {"job": job_name, "status": "error", "error": f"{type(e).__name__}: {e}"}

    results = list(await asyncio.gather(*[_run_job(name, fn) for name, fn in jobs]))

    return JSONResponse(
        content={
            "status": "completed",
            "scope": scope,
            "started_at": started_at,
            "finished_at": datetime.datetime.now(CST).isoformat(),
            "total": len(results),
            "ok": len([r for r in results if r["status"] == "ok"]),
            "errors": len([r for r in results if r["status"] == "error"]),
            "results": results,
        }
    )


@app.post("/ape/webhook/resend")
async def ape_resend_webhook(
    payload: Dict[str, Any] = Body(...),
):
    """Resend inbound webhook handler.

    Resend posts an event payload when a reply hits the configured
    inbound mailbox. We extract the body + headers and pass through
    the reply parser.

    No auth on this endpoint (Resend can't pass a Bearer token easily);
    we rely on Resend's signing (X-Resend-Signature) — TODO in v2.
    Phase 1 acceptable risk: replies come from Michael's verified email
    and the action vocabulary is constrained.
    """
    from services.ape_reply_parser import handle_inbound

    # Resend event shape: {"type":"email.received","data":{"text":"...","headers":{...}}}
    data = (payload or {}).get("data") or {}
    body = data.get("text") or data.get("html") or ""
    headers = data.get("headers") or {}
    result = handle_inbound(body, headers)
    return result


@app.post("/admin/test-creative-pipeline")
async def test_creative_pipeline(
    publish: bool = False,
    authorization: Optional[str] = Header(None),
):
    """
    Test the AI creative pipeline (image gen, video gen, carousel) for ALL businesses.

    Generates a branded test post per business, runs it through the full social pipeline
    (AI image generation via Replicate FLUX), and optionally publishes to each business's
    connected Zernio platforms.

    Query params:
        publish (bool): If True, actually publish test posts to Zernio. Default False (dry-run).

    Returns per-business results with:
        - Agent used (content lead per business)
        - Zernio profile matched
        - Connected platforms discovered
        - AI image generation result
        - Publish result per platform (if publish=True)
    """
    validate_key(authorization)

    # ── Agent-to-business mapping for content leads ──
    CONTENT_LEADS = {
        "aiphoneguy": {
            "agent": "zoe",
            "agent_name": "Zoe",
            "role": "Head of Marketing",
            "brand": "The AI Phone Guy",
            "test_content": (
                "AI-powered phone systems are transforming how local businesses handle calls. "
                "Never miss another lead — your AI receptionist works 24/7. "
                "Book a demo today and see the difference."
            ),
            "test_headline": "Never Miss a Call That Should Convert",
            "platforms_to_test": ["instagram", "facebook", "linkedin", "twitter"],
        },
        "autointelligence": {
            "agent": "chase",
            "agent_name": "Chase",
            "role": "Head of Marketing",
            "brand": "Automotive Intelligence",
            "test_content": (
                "Dealerships using AI are booking 3x more service appointments. "
                "Our AI platform analyzes your customer data and automates follow-up "
                "so your team can focus on closing. See the data."
            ),
            "test_headline": "AI That Drives Appointments to Your Dealership",
            "platforms_to_test": ["linkedin", "facebook", "instagram", "twitter"],
        },
        "callingdigital": {
            "agent": "sofia",
            "agent_name": "Sofia",
            "role": "Head of Content & Creative",
            "brand": "Worship Digital",
            "test_content": (
                "Small businesses in Dallas are growing 2x faster with the right digital strategy. "
                "SEO, ads, AI automation — Worship Digital builds growth systems that actually work. "
                "Let's talk about your goals."
            ),
            "test_headline": "Growth Systems for Serious Owners",
            "platforms_to_test": ["instagram", "linkedin", "facebook", "twitter"],
        },
    }

    all_results = {}
    overall_ok = 0
    overall_errors = 0

    # Check AI readiness.
    ai_image_available = False
    ai_video_available = False
    try:
        from tools.image_gen import image_gen_ready
        ai_image_available = image_gen_ready()
    except ImportError:
        pass
    try:
        from tools.video_gen import video_gen_ready
        ai_video_available = video_gen_ready()
    except ImportError:
        pass

    # Get all Zernio profiles once.
    zernio_profiles = []
    if zernio_ready():
        try:
            zernio_profiles = get_zernio_profiles()
        except Exception as e:
            logging.error(f"[TestCreative] Failed to get Zernio profiles: {e}")

    for business_key, lead in CONTENT_LEADS.items():
        biz_result = {
            "business": business_key,
            "brand": lead["brand"],
            "content_agent": f"{lead['agent_name']} ({lead['role']})",
            "ai_image_available": ai_image_available,
            "ai_video_available": ai_video_available,
            "zernio_profile": None,
            "connected_platforms": [],
            "image_generation": None,
            "platform_results": [],
        }

        # ── Step 1: Match Zernio profile ──
        # Known aliases: business_key → possible Zernio profile name fragments.
        PROFILE_ALIASES = {
            "autointelligence": ["automotiveintelligence", "autointelligence", "automotive intelligence"],
            "aiphoneguy": ["aiphoneguy", "theaiphoneguy", "ai phone guy"],
            "callingdigital": ["callingdigital", "calling digital"],
        }
        matching_profile = None
        biz_norm = re.sub(r"[^a-z0-9]", "", business_key.lower())
        aliases = PROFILE_ALIASES.get(business_key, [biz_norm])

        for p in zernio_profiles:
            profile_norm = re.sub(r"[^a-z0-9]", "", (p.get("name") or "").lower())
            if any(alias in profile_norm or profile_norm in alias for alias in aliases):
                matching_profile = p
                break
            if biz_norm in profile_norm or profile_norm in biz_norm:
                matching_profile = p
                break

        if not matching_profile:
            forced_id = os.getenv(f"{business_key.upper()}_ZERNIO_PROFILE_ID", "").strip()
            if forced_id:
                for p in zernio_profiles:
                    if (p.get("_id") or "") == forced_id:
                        matching_profile = p
                        break

        if matching_profile:
            profile_id = matching_profile.get("_id")
            biz_result["zernio_profile"] = {
                "id": profile_id,
                "name": matching_profile.get("name", ""),
            }

            # ── Step 2: Discover connected platforms ──
            try:
                accounts = list_zernio_accounts(profile_id)
                connected = []
                for acct in accounts:
                    connected.append({
                        "platform": acct.get("platform", "unknown"),
                        "username": acct.get("username", acct.get("name", "unknown")),
                        "account_id": acct.get("_id", ""),
                    })
                biz_result["connected_platforms"] = connected
            except Exception as e:
                biz_result["connected_platforms"] = [{"error": str(e)}]
                accounts = []
        else:
            biz_result["zernio_profile"] = {"error": f"No profile matched. Set {business_key.upper()}_ZERNIO_PROFILE_ID."}
            profile_id = None
            accounts = []

        # ── Step 3: Run creative pipeline (AI image gen) ──
        test_piece = {
            "id": f"test-{business_key}-creative",
            "content": lead["test_content"],
            "platform": "instagram",
            "cta": f"Visit {lead['brand']}",
        }

        try:
            prep = prepare_social_piece_with_creative_director(
                piece=test_piece,
                business_key=business_key,
            )
            biz_result["image_generation"] = {
                "status": "ok",
                "media_url": prep.get("media_url"),
                "media_type": prep.get("media_type", "unknown"),
                "generated_media": prep.get("generated_media", False),
                "creative_director": prep.get("creative_director", {}),
            }
        except Exception as e:
            biz_result["image_generation"] = {
                "status": "error",
                "error": str(e),
            }
            overall_errors += 1
            all_results[business_key] = biz_result
            continue

        # ── Step 4: Publish test post to each connected platform (if publish=True) ──
        if publish and profile_id and accounts:
            media_url = prep.get("media_url")
            for platform_name in lead["platforms_to_test"]:
                # Find the account for this platform.
                target_account = None
                for acct in accounts:
                    if acct.get("platform") == platform_name:
                        target_account = acct
                        break

                if not target_account:
                    biz_result["platform_results"].append({
                        "platform": platform_name,
                        "status": "skipped",
                        "reason": f"No {platform_name} account connected for {lead['brand']}",
                    })
                    continue

                try:
                    platform_piece = dict(prep.get("piece", test_piece))
                    platform_piece["platform"] = platform_name
                    platform_piece["media_url"] = media_url

                    result = publish_content_piece_to_zernio(
                        piece=platform_piece,
                        profile_id=profile_id,
                        publish_now=True,
                    )

                    post_id = result.get("_id", "")
                    post_status = result.get("status", "unknown")
                    post_url = ""
                    platforms_resp = result.get("platforms")
                    if isinstance(platforms_resp, list) and platforms_resp:
                        post_url = platforms_resp[0].get("platformPostUrl", "")

                    biz_result["platform_results"].append({
                        "platform": platform_name,
                        "account": target_account.get("username", ""),
                        "status": "published",
                        "post_id": post_id,
                        "post_status": post_status,
                        "post_url": post_url,
                        "media_url": media_url,
                    })
                    overall_ok += 1
                except Exception as e:
                    biz_result["platform_results"].append({
                        "platform": platform_name,
                        "status": "error",
                        "error": str(e),
                    })
                    overall_errors += 1
        elif not publish:
            # Dry run — just report what would happen.
            for platform_name in lead["platforms_to_test"]:
                has_account = any(
                    acct.get("platform") == platform_name for acct in accounts
                )
                biz_result["platform_results"].append({
                    "platform": platform_name,
                    "status": "dry_run",
                    "account_connected": has_account,
                    "would_publish": has_account,
                    "media_url": prep.get("media_url"),
                })

        all_results[business_key] = biz_result

    return JSONResponse(content={
        "status": "completed",
        "test_mode": "publish" if publish else "dry_run",
        "timestamp": datetime.datetime.now(CST).isoformat(),
        "ai_capabilities": {
            "image_gen_replicate": ai_image_available,
            "video_gen_replicate": ai_video_available,
            "pil_fallback": True,
        },
        "businesses_tested": len(all_results),
        "total_ok": overall_ok,
        "total_errors": overall_errors,
        "results": all_results,
    })


@app.get("/admin/test-ghl")
async def test_ghl_social(authorization: Optional[str] = Header(None)):
    """Diagnose GHL social publishing — check credentials, accounts, and test post."""
    validate_key(authorization)
    import traceback
    from tools.ghl import _get_ghl_social_accounts, _GHL_PLATFORM_MAP

    results = {
        "ghl_api_key_set": bool(os.getenv("GHL_API_KEY", "").strip()),
        "ghl_location_id_set": bool(os.getenv("GHL_LOCATION_ID", "").strip()),
        "ghl_social_ready": ghl_social_publish_ready(),
        "connected_accounts": None,
        "test_post": None,
    }

    if not results["ghl_social_ready"]:
        return results

    location_id = os.getenv("GHL_LOCATION_ID", "").strip()

    results["ghl_user_id_set"] = bool(os.getenv("GHL_USER_ID", "").strip())

    # Step 0: Try to get GHL users for this location
    import requests as req
    ghl_key = os.getenv("GHL_API_KEY", "").strip()
    try:
        resp = req.get(
            f"https://services.leadconnectorhq.com/users/search?locationId={location_id}&limit=5",
            headers={"Authorization": f"Bearer {ghl_key}", "Version": "2021-07-28"},
            timeout=10,
        )
        if resp.status_code == 200:
            users_data = resp.json()
            results["ghl_users"] = [
                {"id": u.get("id"), "name": u.get("name"), "email": u.get("email")}
                for u in users_data.get("users", [])[:5]
            ]
        else:
            results["ghl_users"] = {"status": resp.status_code, "body": resp.text[:300]}
    except Exception as e:
        results["ghl_users"] = {"error": str(e)}

    # Step 1: Get connected social accounts
    try:
        accounts = _get_ghl_social_accounts(location_id)
        results["connected_accounts"] = [
            {
                "id": a.get("id"),
                "type": a.get("type"),
                "name": a.get("name", a.get("displayName", "")),
                "platform": a.get("platform", a.get("type", "")),
            }
            for a in accounts
        ]
    except Exception as e:
        results["connected_accounts"] = {"error": str(e)}

        # Try alternate GHL social API paths for debugging
        import requests as req
        ghl_key = os.getenv("GHL_API_KEY", "").strip()
        alt_paths = [
            f"/social-media-posting/oauth/{location_id}/accounts",
            f"/social-media-posting/oauth/{location_id}/socialmedia/accounts",
            f"/social-media-posting/{location_id}/accounts",
        ]
        results["api_path_probe"] = {}
        for path in alt_paths:
            try:
                resp = req.get(
                    f"https://services.leadconnectorhq.com{path}",
                    headers={"Authorization": f"Bearer {ghl_key}", "Version": "2021-07-28"},
                    timeout=10,
                )
                results["api_path_probe"][path] = {
                    "status": resp.status_code,
                    "body": resp.json() if resp.status_code == 200 else resp.text[:300],
                }
            except Exception as pe:
                results["api_path_probe"][path] = {"error": str(pe)}
        return results

    # Step 2: Test post with AI image
    if accounts:
        try:
            test_piece = {
                "id": "test-ghl-aiphoneguy",
                "title": "AI Phone Guy Systems Check",
                "body": "AI-powered phone systems are changing how local businesses handle calls. Never miss a lead again.",
                "content": "AI-powered phone systems are changing how local businesses handle calls. Never miss a lead again.",
                "platform": "facebook",
                "cta": "Book a Demo at theaiphoneguy.ai",
                "hashtags": "#AIPhoneGuy #SmallBusiness #AI",
            }

            prep = prepare_social_piece_with_creative_director(
                piece=test_piece,
                business_key="aiphoneguy",
            )

            results["image_generation"] = {
                "media_type": prep.get("media_type", "unknown"),
                "media_url": prep.get("media_url"),
                "generated_media": prep.get("generated_media", False),
            }

            creative_piece = prep.get("piece", test_piece)
            media_url = prep.get("media_url", "")

            # Try raw GHL API call with different media formats to find what works
            import requests as req
            ghl_key = os.getenv("GHL_API_KEY", "").strip()
            user_id = os.getenv("GHL_USER_ID", "").strip()
            fb_account_id = "69836b2494123f7e79dac361_ZoxVB4ibMZZ2lZ5QpXep_1075138305672977_page"

            media_formats_to_try = {
                "format_1_url_string_array": [media_url] if media_url else [],
                "format_2_object_url_only": [{"url": media_url}] if media_url else [],
                "format_3_object_url_type": [{"url": media_url, "type": "image"}] if media_url else [],
                "format_4_object_full": [{"url": media_url, "type": "image", "name": "post.png"}] if media_url else [],
                "format_5_empty": [],
            }

            results["media_format_tests"] = {}
            for fmt_name, fmt_value in media_formats_to_try.items():
                test_payload = {
                    "accountIds": [fb_account_id],
                    "userId": user_id,
                    "summary": f"GHL media format test ({fmt_name}) — systems check.",
                    "status": "draft",
                    "type": "post",
                    "media": fmt_value,
                }
                try:
                    resp = req.post(
                        f"https://services.leadconnectorhq.com/social-media-posting/{location_id}/posts",
                        json=test_payload,
                        headers={"Authorization": f"Bearer {ghl_key}", "Version": "2021-07-28", "Content-Type": "application/json"},
                        timeout=15,
                    )
                    results["media_format_tests"][fmt_name] = {
                        "status_code": resp.status_code,
                        "body": resp.text[:300],
                    }
                    # If it worked, stop testing
                    if resp.status_code in (200, 201):
                        results["media_format_tests"][fmt_name]["winner"] = True
                        break
                except Exception as e:
                    results["media_format_tests"][fmt_name] = {"error": str(e)}

            results["test_post"] = {
                "status": "media_format_test",
                "result": "See media_format_tests for results",
            }
        except Exception as e:
            results["test_post"] = {
                "status": "error",
                "error": str(e),
                "type": type(e).__name__,
                "traceback": traceback.format_exc()[-1000:],
            }

    return results


@app.get("/admin/test-replicate")
async def test_replicate_directly(authorization: Optional[str] = Header(None)):
    """Diagnose Replicate API — test auth, connectivity, and image generation."""
    validate_key(authorization)
    import traceback

    results = {
        "env_var_set": False,
        "token_prefix": "",
        "auth_test": None,
        "image_generation": None,
    }

    # Step 1: Check env var
    token = os.getenv("REPLICATE_API_TOKEN", "").strip()
    results["env_var_set"] = bool(token)
    results["token_prefix"] = token[:8] + "..." if len(token) > 8 else "(empty)"

    if not token:
        return results

    # Step 2: Test auth — hit the account endpoint
    import requests as req
    try:
        resp = req.get(
            "https://api.replicate.com/v1/account",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        results["auth_test"] = {
            "status_code": resp.status_code,
            "body": resp.json() if resp.status_code == 200 else resp.text[:500],
        }
    except Exception as e:
        results["auth_test"] = {"error": str(e), "traceback": traceback.format_exc()[-500:]}

    # Step 3: Try actual image generation
    try:
        from tools.image_gen import generate_image
        gen_result = generate_image(
            prompt="A simple blue gradient background, minimal, clean",
            business_key="callingdigital",
            platform="instagram",
            num_outputs=1,
        )
        results["image_generation"] = {
            "status": "ok",
            "urls": gen_result.get("urls", []),
            "model": gen_result.get("model", ""),
            "prompt_used": gen_result.get("prompt_used", ""),
        }
    except Exception as e:
        results["image_generation"] = {
            "status": "error",
            "error": str(e),
            "type": type(e).__name__,
            "traceback": traceback.format_exc()[-1000:],
        }

    return results


@app.post("/admin/test-zernio-post")
async def test_zernio_single_post(
    business_key: str = "callingdigital",
    platform: str = "facebook",
    authorization: Optional[str] = Header(None),
):
    """
    Publish a single test post to one platform and return the RAW Zernio response.
    Useful for diagnosing why specific platforms fail silently.
    """
    validate_key(authorization)
    import traceback

    if not zernio_ready():
        raise HTTPException(status_code=503, detail="Zernio not configured.")

    # Find profile
    PROFILE_ALIASES = {
        "autointelligence": ["automotiveintelligence", "autointelligence"],
        "aiphoneguy": ["aiphoneguy", "theaiphoneguy"],
        "callingdigital": ["callingdigital"],
    }
    profiles = get_zernio_profiles()
    aliases = PROFILE_ALIASES.get(business_key, [business_key])
    matching_profile = None
    for p in profiles:
        pnorm = re.sub(r"[^a-z0-9]", "", (p.get("name") or "").lower())
        if any(a in pnorm or pnorm in a for a in aliases):
            matching_profile = p
            break

    if not matching_profile:
        return {"error": f"No profile for {business_key}", "profiles": [p.get("name") for p in profiles]}

    profile_id = matching_profile["_id"]

    # Find account for this platform
    accounts = list_zernio_accounts(profile_id)
    target = [a for a in accounts if a.get("platform") == platform]
    if not target:
        return {
            "error": f"No {platform} account connected",
            "connected": [{"platform": a.get("platform"), "username": a.get("username")} for a in accounts],
        }

    account = target[0]

    # Publish a simple test post
    test_content = f"Test post from Paperclip AI Ops — {business_key} on {platform}. This is a systems check."
    try:
        raw_result = publish_to_zernio(
            content=test_content,
            platforms=[platform],
            account_ids=[account["_id"]],
            publish_now=True,
        )
        return {
            "status": "ok",
            "business": business_key,
            "platform": platform,
            "account": {
                "id": account.get("_id"),
                "username": account.get("username", account.get("name")),
            },
            "raw_zernio_response": raw_result,
        }
    except Exception as e:
        return {
            "status": "error",
            "business": business_key,
            "platform": platform,
            "account": {
                "id": account.get("_id"),
                "username": account.get("username", account.get("name")),
            },
            "error": str(e),
            "type": type(e).__name__,
            "traceback": traceback.format_exc()[-1000:],
        }


@app.get("/admin/zernio-profiles")
async def list_all_zernio_profiles(authorization: Optional[str] = Header(None)):
    """List all Zernio profiles and their connected accounts for debugging."""
    validate_key(authorization)
    if not zernio_ready():
        raise HTTPException(status_code=503, detail="Zernio not configured.")
    profiles = get_zernio_profiles()
    result = []
    for p in profiles:
        pid = p.get("_id", "")
        name = p.get("name", "")
        try:
            accounts = list_zernio_accounts(pid)
        except Exception:
            accounts = []
        result.append({
            "profile_id": pid,
            "name": name,
            "accounts": [
                {"platform": a.get("platform"), "username": a.get("username", a.get("name", ""))}
                for a in accounts
            ],
        })
    return {"profiles": result}


@app.post("/admin/migrate_agentlogs_to_contentqueue")
async def migrate_agentlogs_to_contentqueue(authorization: Optional[str] = Header(None)):
    """Migrate all AI Phone Guy agent_logs to content_queue with status='review' for manual vetting."""
    validate_key(authorization)
    AGENT_NAME = "aiphoneguy"
    migrated = 0
    if not DATABASE_URL:
        raise HTTPException(status_code=503, detail="Postgres not configured.")
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT content, created_at FROM agent_logs WHERE agent_name = %s ORDER BY created_at DESC",
                    (AGENT_NAME,),
                )
                rows = cur.fetchall()
                for row in rows:
                    content, created_at = row
                    cur.execute(
                        "INSERT INTO content_queue (business_key, agent_name, platform, content_type, title, body, hashtags, cta, funnel_stage, status, created_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'review', %s)",
                        (
                            AGENT_NAME,
                            "zoe",
                            "facebook",
                            "post",
                            "AI Phone Guy Dashboard Migration",
                            content[:100],
                            "#AI #PhoneGuy #Migration",
                            "Call now for your AI phone demo!",
                            "awareness",
                            created_at,
                        ),
                    )
                    migrated += 1
            conn.commit()
        return {"status": "ok", "migrated": migrated}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Migration failed: {e}")


# ── GHL Webhook Receiver ────────────────────────────────────────────────────


@app.post("/webhooks/ghl")
async def ghl_webhook(payload: dict):
    """
    Receive GHL webhooks for email opens, replies, and status changes.
    This closes the feedback loop — agent outreach results flow back into the system.
    """
    event_type = payload.get("type", "")
    contact_id = payload.get("contactId", payload.get("contact_id", ""))

    if "email.opened" in event_type or "EmailOpened" in event_type:
        track_event("email_opened", "unknown", "unknown", contact_id=contact_id)
    elif "email.replied" in event_type or "InboundMessage" in event_type:
        track_event("email_replied", "unknown", "unknown", contact_id=contact_id)
    elif "opportunity.status_changed" in event_type:
        new_status = payload.get("status", "")
        monetary_value = float(payload.get("monetaryValue", 0))
        if new_status == "won":
            track_event("deal_closed", "unknown", "unknown",
                        contact_id=contact_id, monetary_value=monetary_value)
        elif new_status == "lost":
            track_event("deal_lost", "unknown", "unknown",
                        contact_id=contact_id, monetary_value=monetary_value)

    return {"status": "received"}


# ---- Inbound webhook auth ----
# These routes accept a request only when their secret is configured and the request carries it. With no secret
# configured, every request gets 401. The check runs before the body is read and before any handler runs.
_WEBHOOK_SECRETS = {
    "/webhooks/zernio": ("ZERNIO_WEBHOOK_SECRET", "X-Zernio-Secret"),
    "/concierge/zernio": ("CONCIERGE_ZERNIO_WEBHOOK_SECRET", "X-Zernio-Secret"),
    "/concierge/chatwoot": ("CONCIERGE_CHATWOOT_WEBHOOK_SECRET", "X-Concierge-Secret"),
    "/webhook/marketing-content": ("MARKETING_WEBHOOK_SECRET", "X-Marketing-Secret"),
    "/admin/marketing/publish": ("MARKETING_WEBHOOK_SECRET", "X-Marketing-Secret"),
    "/webhooks/instantly": ("INSTANTLY_WEBHOOK_SECRET", "X-Instantly-Secret"),
}
# Senders that cannot set a header carry the secret as a query parameter on the registered URL instead.
_WEBHOOK_QUERY_TOKENS = {"/webhooks/instantly": "token"}


def _webhook_secret_ok(request: Request, route: str) -> bool:
    env_name, header = _WEBHOOK_SECRETS[route]
    expected = (os.getenv(env_name) or "").strip()
    sent = (request.headers.get(header) or "").strip()
    if not sent and route in _WEBHOOK_QUERY_TOKENS:
        sent = (request.query_params.get(_WEBHOOK_QUERY_TOKENS[route]) or "").strip()
    if not expected or not sent:
        return False
    return hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8"))


def _webhook_refused(route: str) -> JSONResponse:
    logging.warning("[webhook_auth] refused %s", route)
    return JSONResponse(status_code=401, content={"status": "unauthorized"})


async def _webhook_json(request: Request) -> Optional[Dict[str, Any]]:
    """The body, read only after the secret check passed. None when it is not a JSON object."""
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None




@app.post("/webhooks/instantly")
async def instantly_webhook(request: Request):
    """
    Instantly fires this on lead reply. Promotes the GHL contact to an
    Opportunity at $482 in the Intent Shown stage so the pipeline only
    contains intent-qualified leads (Phase 2b architecture).

    Auth: shared secret (env INSTANTLY_WEBHOOK_SECRET). Instantly's webhook cannot
    send custom headers, so it carries the secret as ?token=<secret> on the
    registered URL; the X-Instantly-Secret header is also accepted. With no
    secret configured, every request gets 401.
    Dedup: skips if the contact already has an opp in the pipeline.
    """
    if not _webhook_secret_ok(request, "/webhooks/instantly"):
        return _webhook_refused("/webhooks/instantly")
    payload = await _webhook_json(request)
    if payload is None:
        return JSONResponse(status_code=400, content={"status": "bad_request"})

    event = (payload.get("event_type") or payload.get("event") or "").lower()
    email = (payload.get("lead_email") or payload.get("email") or "").strip().lower()
    if "reply" not in event or not email:
        return {"status": "ignored", "event": event}

    # ── Brand routing (2026-07-15) ──────────────────────────────────────────
    # Instantly's payload carries NO "brand" field, so the old default of
    # "aipg" mislabelled every non-AIPG reply and sent it down the GHL path.
    # Derive the brand from the campaign id instead. AIPG stays on GHL
    # (_BRAND_TO_TWENTY_KEY["aipg"] is None); every other brand routes to its
    # own Twenty workspace via the intent_inbound shim below.
    _CAMPAIGN_TO_BRAND = {
        "c557a7d5-f4a2-441b-86ed-fc721284d862": "avi",    # AvI Dealer Outreach #1
        "e1698ca4-a994-4384-9d8a-8b72ba8ce58b": "bookd",  # Book'd ICP-A young producers
    }
    _campaign_id = str(payload.get("campaign_id") or payload.get("campaign") or "").strip()
    _brand = _CAMPAIGN_TO_BRAND.get(_campaign_id) or (payload.get("brand") or "aipg").strip().lower()

    # ── P1: hot-reply → alert Michael ───────────────────────────────────────
    # A genuine reply just landed. Fires SMS + email (email is the live channel
    # while SMS is gated on A2P 10DLC). De-duped in the helper so the
    # intent-inbound shim below does not double-fire. Bounces/unsubs never
    # reach here (this endpoint only fires on reply events).
    try:
        from core.notifier import notify_hot_reply
        _reply_snippet = str(
            payload.get("reply_text")
            or payload.get("reply_body")
            or payload.get("body")
            or payload.get("message")
            or ""
        ).strip()
        notify_hot_reply(_brand, email, "cold_email", _reply_snippet)
    except Exception as e:
        logging.warning("[instantly_webhook] hot-reply alert non-fatal: %s", e)

    # Non-AIPG brands do not live in GHL. Send them straight to their own
    # Twenty workspace via the unified inbound pipeline and return, rather than
    # falling through to the tyler/aiphoneguy GHL opportunity logic below.
    if _brand != "aipg":
        try:
            from services.intent_inbound import (
                handle_event as _intent_handle_event,
                instantly_reply_to_event as _instantly_to_event,
            )
            _evt = _instantly_to_event(_brand, payload)
            if _evt is None:
                logging.warning("[instantly_webhook] %s: payload not convertible", _brand)
                return {"status": "not_convertible", "brand": _brand, "email": email}
            _res = _intent_handle_event(_evt.model_dump(mode="json"))
            logging.info("[instantly_webhook] %s reply -> Twenty: %s", _brand, email)
            return {"status": "routed_to_twenty", "brand": _brand, "email": email, "result": _res}
        except Exception as e:
            logging.error("[instantly_webhook] %s twenty push failed: %s", _brand, e)
            return {"status": "twenty_push_failed", "brand": _brand, "error": str(e)}

    contact = search_contact(email=email)
    if not contact:
        logging.warning("[instantly_webhook] contact not found for %s", email)
        return {"status": "contact_not_found", "email": email}

    contact_id = contact.get("id", "")
    existing_tags = [str(t) for t in (contact.get("tags") or [])]
    if "intent-shown" not in [t.lower() for t in existing_tags]:
        try:
            update_contact_tags(contact_id, existing_tags + ["replied", "intent-shown"])
        except Exception as e:
            logging.warning("[instantly_webhook] tag update failed: %s", e)

    pipeline_id = os.getenv("GHL_PIPELINE_ID", "").strip()
    stage_id = os.getenv("GHL_STAGE_INTENT_SHOWN", "").strip()
    if not (pipeline_id and stage_id):
        logging.error("[instantly_webhook] GHL_PIPELINE_ID or GHL_STAGE_INTENT_SHOWN not set")
        return {"status": "config_missing"}

    existing_opps = get_pipeline_opportunities(pipeline_id)
    if any((o.get("contactId") or "") == contact_id for o in existing_opps):
        track_event("email_replied", "tyler", "aiphoneguy", contact_id=contact_id)
        return {"status": "opp_already_exists", "contact_id": contact_id}

    business = contact.get("companyName") or contact.get("contactName") or "Unknown"
    # Business Type is stored in GHL custom field id MdSOd4zX0ShzxyrMv7rD
    # (see reference_tyler_pipeline.md). Fall back to a generic label if missing.
    custom = contact.get("customFields") or []
    industry = next(
        (str(c.get("value") or "").strip() for c in custom if c.get("id") == "MdSOd4zX0ShzxyrMv7rD"),
        "",
    ) or "Service Business"
    try:
        opp = create_opportunity(
            contact_id=contact_id,
            name=f"{business} - {industry}",
            pipeline_id=pipeline_id,
            stage_id=stage_id,
            monetary_value=482,
            source_agent="tyler",
        )
    except Exception as e:
        logging.error("[instantly_webhook] create_opportunity failed: %s", e)
        return {"status": "opp_create_failed", "error": str(e)}

    track_event("email_replied", "tyler", "aiphoneguy", contact_id=contact_id)

    # ── Item 4 shim (2026-07-03) ────────────────────────────────────────
    # Forward this Instantly reply into the unified inbound pipeline so it
    # lands in the intent_inbound_events audit table + Twenty. The existing
    # GHL Opportunity promotion above is unchanged (business logic AIPG relies
    # on). This shim adds observability + cross-channel parity without
    # touching the tyler/aiphoneguy path. See services/intent_inbound.py.
    try:
        from services.intent_inbound import (
            handle_event as _intent_handle_event,
            instantly_reply_to_event as _instantly_to_event,
        )
        # Instantly today feeds AIPG's Tyler cohort; the shim brand-tags
        # accordingly. Once other brands ship on Instantly the sender can
        # include brand in the payload and we route on that.
        shim_brand = (payload.get("brand") or "aipg").strip().lower()
        shim_event = _instantly_to_event(shim_brand, payload)
        if shim_event is not None:
            _intent_handle_event(shim_event.model_dump(mode="json"))
    except Exception as e:
        logging.warning("[instantly_webhook] intent-inbound shim non-fatal: %s", e)

    return {
        "status": "promoted",
        "contact_id": contact_id,
        "opp_id": (opp.get("opportunity") or opp).get("id", ""),
    }


# ── Stripe get-paid rail webhook (P2) ───────────────────────────────────────
# Mirrors the /webhooks/instantly discipline: guarded, no-ops cleanly when the
# rail is inactive. Auth is Stripe's own HMAC signature (Stripe-Signature header
# verified against STRIPE_WEBHOOK_SECRET) — the canonical pattern for Stripe.
#
# GUARD: if STRIPE_WEBHOOK_SECRET is absent OR the `stripe` SDK is not
# installed, we return 200 {"status":"inactive"} and do nothing. Returning 200
# (not an error) keeps Stripe from hammering retries at a pre-activation
# endpoint, and never crashes the app.
#
# On a real paid event (invoice.paid / customer.subscription.created) we record
# a `deal_closed` revenue event (the type revenue_tracker already models) with
# the amount + Stripe subscription id, which is what feeds AVO MRR. Twenty
# won-flip is left for a follow-up (needs the Stripe<->Twenty opportunity link);
# noted in the PR so it is not silently forgotten.
@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    secret = (os.getenv("STRIPE_WEBHOOK_SECRET") or "").strip()
    if not secret:
        # Rail not activated yet. No-op, do not error.
        return {"status": "inactive", "reason": "STRIPE_WEBHOOK_SECRET not set"}

    try:
        import stripe
    except ImportError:
        logging.warning("[stripe_webhook] STRIPE_WEBHOOK_SECRET set but `stripe` SDK missing")
        return {"status": "inactive", "reason": "stripe SDK not installed"}

    raw = await request.body()
    sig = request.headers.get("Stripe-Signature", "")
    try:
        event = stripe.Webhook.construct_event(raw, sig, secret)
    except Exception as e:
        logging.warning("[stripe_webhook] signature verify failed: %s", e)
        return JSONResponse(status_code=400, content={"status": "bad_signature"})

    etype = event.get("type", "")
    obj = (event.get("data") or {}).get("object") or {}

    # Only real money events promote to a won deal.
    if etype == "invoice.paid":
        amount = float(obj.get("amount_paid", 0) or 0) / 100.0
        sub_id = obj.get("subscription") or ""
        brand = str((obj.get("metadata") or {}).get("brand") or "unknown").lower()
        try:
            track_event(
                "deal_closed", brand, "stripe",
                opportunity_id=str(sub_id),
                monetary_value=amount,
                metadata={"stripe_event": etype, "invoice_id": obj.get("id", "")},
            )
        except Exception as e:
            logging.error("[stripe_webhook] track_event failed: %s", e)
        return {"status": "recorded", "event": etype, "amount": amount}

    if etype == "customer.subscription.created":
        # New recurring subscription. Record the monthly value as a won deal so
        # MRR reflects it immediately even before the first invoice settles.
        monthly = 0.0
        try:
            for item in ((obj.get("items") or {}).get("data") or []):
                price = item.get("price") or {}
                monthly += float(price.get("unit_amount", 0) or 0) * float(item.get("quantity", 1) or 1) / 100.0
        except Exception:
            monthly = 0.0
        brand = str((obj.get("metadata") or {}).get("brand") or "unknown").lower()
        try:
            track_event(
                "deal_closed", brand, "stripe",
                opportunity_id=str(obj.get("id", "")),
                monetary_value=monthly,
                metadata={"stripe_event": etype, "customer": obj.get("customer", "")},
            )
        except Exception as e:
            logging.error("[stripe_webhook] track_event failed: %s", e)
        return {"status": "recorded", "event": etype, "monthly": monthly}

    # Every other Stripe event: acknowledged, no action.
    return {"status": "ignored", "event": etype}


# ── Twenty schema assertion (item 6 of the intent-workflow B&T flag) ──
# On-demand diff report for a specific brand's Twenty workspace. Read-only;
# never mutates schema. Startup runs this across all mapped workspaces and
# logs the diffs; this endpoint lets an operator inspect a specific one.
@app.post("/admin/twenty/assert-schema/{business_key}")
async def admin_twenty_assert_schema(business_key: str, authorization: Optional[str] = Header(None)):
    validate_key(authorization)
    from services.twenty_schema import assert_schema as _twenty_assert_schema
    try:
        return _twenty_assert_schema(business_key)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"assert_schema failed: {e}")


# ── Twenty schema apply (item 6 automation) ──
# Programmatically creates the 9 missing Person custom fields + the Signal
# custom object + its 12 fields via Twenty's metadata API. Non-destructive:
# skips fields/objects that already exist. Use ?dry_run=1 to preview without
# writing.
#
# The response is a structured report per operation so the caller can see
# exactly what was created, skipped, or errored. If Twenty's metadata surface
# differs in this workspace version, per-field errors surface with clear text
# for a manual fallback in the admin UI (only for the ones that failed).
@app.post("/admin/twenty/apply-schema/{business_key}")
async def admin_twenty_apply_schema(
    business_key: str,
    dry_run: bool = False,
    authorization: Optional[str] = Header(None),
):
    validate_key(authorization)
    from services.twenty_schema import apply_schema as _twenty_apply_schema
    try:
        return _twenty_apply_schema(business_key, dry_run=dry_run)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"apply_schema failed: {e}")


# ── Unified inbound webhook (item 4 of the intent-workflow B&T flag) ──
# Path-secret auth (Q4.1 lock). Every S1 adapter POSTs the same JSON contract
# defined in services/intent_inbound.py::IntentInboundEvent, and this endpoint
# persists + writes to Twenty via the brand's workspace mapping. See spec
# section 5, line 130 for the load-bearing abstraction rationale.
@app.post("/webhooks/intent-inbound/{secret}")
async def intent_inbound_webhook(secret: str, payload: dict, request: Request):
    from services.intent_inbound import handle_event as _intent_handle_event
    from services.intent_inbound import path_secret_ok as _intent_secret_ok

    if not _intent_secret_ok(secret):
        logging.warning("[intent-inbound] auth failed")
        return JSONResponse(status_code=401, content={"status": "unauthorized"})
    result = _intent_handle_event(payload)
    if not result.get("ok"):
        return JSONResponse(status_code=400, content=result)
    return result


# ── DataMoon Visitor-ID normalizer (S1 web-visitor de-anon feed) ────────────
# DataMoon's Webhook connector POSTs identified visitors per-minute here. This
# endpoint accepts DataMoon's flexible payload shape (name/email/phone/
# location/landing_page), routes by landing-page domain to the correct brand's
# Twenty workspace, rates heat by URL path, and hands off to the same
# handle_event() used by every other S1 adapter. The DataMoon side is Michael's
# config (no enterprise license required — Webhook connector is included at
# every tier). See services/datamoon_visitor_id.py for normalization detail.
@app.post("/webhooks/datamoon-visitor-id/{secret}")
async def datamoon_visitor_id_webhook(secret: str, payload: dict, request: Request):
    from services.intent_inbound import handle_event as _intent_handle_event
    from services.datamoon_visitor_id import (
        datamoon_payload_to_event,
        datamoon_path_secret_ok,
    )

    if not datamoon_path_secret_ok(secret):
        logging.warning("[datamoon-visitor-id] auth failed")
        return JSONResponse(status_code=401, content={"status": "unauthorized"})

    norm = datamoon_payload_to_event(payload)
    if not norm.get("ok"):
        logging.info("[datamoon-visitor-id] normalize rejected: %s | payload=%s",
                     norm.get("reason"), payload)
        return JSONResponse(status_code=400, content=norm)

    event = norm["event"]
    result = _intent_handle_event(event)
    if not result.get("ok"):
        logging.warning("[datamoon-visitor-id] handle_event failed: %s | event=%s",
                        result, event)
        return JSONResponse(status_code=400, content=result)

    result["normalized"] = {
        "brand": event["brand"],
        "heat": norm["heat"],
        "landing_page": norm["landing_page"],
    }
    return result


# ── GHL Appointment webhook (Boardroom Readout 004 P1, 2026-07-09) ──────────
# GHL is the LIVE booking system for AvI/WD/Book'd/AIPG (per file 77 +
# reference_ghl_voice_ai_build_pattern memory). AppointmentCreate /
# AppointmentUpdate fire when a prospect books via GHL Voice AI receptionist,
# a shared calendar link, or an embed. This endpoint normalizes → intent-
# inbound → Twenty upsert + SMS via notify_hot_reply (response_type=
# meeting_booked is in _HOT_REPLY_TYPES).
#
# Auth: path secret (GHL_APPOINTMENT_WEBHOOK_PATH_SECRET) since GHL Private
# Integration Tokens don't include webhook signing; matches the DataMoon
# endpoint pattern. Fails closed when the env is unset.
@app.post("/webhooks/ghl-appointment/{secret}")
async def ghl_appointment_webhook(
    secret: str,
    payload: dict,
    request: Request,
    brand: Optional[str] = None,
):
    from services.intent_inbound import handle_event as _intent_handle_event
    from services.ghl_appointment_webhook import (
        ghl_payload_to_event,
        path_secret_ok as _ghl_appt_secret_ok,
    )
    if not _ghl_appt_secret_ok(secret):
        logging.warning("[ghl-appointment] auth failed")
        return JSONResponse(status_code=401, content={"status": "unauthorized"})

    norm = ghl_payload_to_event(payload, brand_override=brand)
    if not norm.get("ok"):
        logging.info("[ghl-appointment] normalize rejected: %s | payload=%s",
                     norm.get("reason"), payload)
        return JSONResponse(status_code=400, content=norm)

    event = norm["event"]
    result = _intent_handle_event(event)
    if not result.get("ok"):
        logging.warning("[ghl-appointment] handle_event failed: %s | event=%s", result, event)
        return JSONResponse(status_code=400, content=result)

    result["normalized"] = {
        "brand": norm["brand"],
        "calendar_id": norm.get("calendar_id"),
        "event_name": norm.get("event_name"),
    }
    return result


# ── Marketing pipeline (generation upstream, Zernio distribution) ────────────

@app.post("/webhook/marketing-content")
async def marketing_content_webhook(request: Request):
    """Intake for marketing content from Zoe / Sofia / Chase.

    Routes the post by platform and queues it into the approval queue. It
    does NOT publish — the Phase 1 human approval gate sits between intake
    and Zernio. After Michael approves the artifact, POST
    /admin/marketing/publish hands it to Zernio.

    Auth: shared secret in X-Marketing-Secret (env MARKETING_WEBHOOK_SECRET). With
    no secret configured, every request gets 401.
    Idempotent: a deterministic dedupe_key is derived per content item.
    """
    if not _webhook_secret_ok(request, "/webhook/marketing-content"):
        return _webhook_refused("/webhook/marketing-content")
    payload = await _webhook_json(request)
    if payload is None:
        return JSONResponse(status_code=400, content={"status": "bad_request"})

    business_key = (payload.get("business_key") or "").strip()
    subject = (payload.get("subject") or "").strip()
    content = (payload.get("content") or "").strip()
    agent = (payload.get("agent") or "marketing_agent").strip()
    intent = (payload.get("intent") or "inform").strip()
    scheduled_for = (payload.get("scheduled_for") or "").strip()
    media_urls = payload.get("media_urls") or []
    overrides = payload.get("per_platform_overrides") or {}

    if not (business_key and subject and content):
        return JSONResponse(status_code=422, content={
            "status": "invalid", "error": "business_key, subject, content required"})

    # Route by platform — keep only Zernio-supported platforms.
    from services.distribution.zernio_client import ZERNIO_PLATFORMS
    platforms, dropped = [], []
    for p in (payload.get("platforms") or []):
        key = str(p).strip().lower()
        if key in ZERNIO_PLATFORMS:
            if key not in platforms:
                platforms.append(key)
        elif key:
            dropped.append(key)
    if not platforms:
        return JSONResponse(status_code=422, content={
            "status": "invalid", "error": "no Zernio-supported platforms",
            "dropped_platforms": dropped})

    try:
        from services.artifact import create_artifact
        from services.approval_queue import queue_artifact
        from tools.marketing_tools import _dedupe_key

        dedupe_key = _dedupe_key(business_key, content, platforms, scheduled_for)
        metadata = {
            "platform": ", ".join(platforms),
            "distribution": "zernio",
            "dedupe_key": dedupe_key,
            "media_urls": list(media_urls),
            "per_platform_overrides": overrides if isinstance(overrides, dict) else {},
            "scheduled_for": scheduled_for,
            "source": "marketing-content-webhook",
        }
        artifact = create_artifact(
            agent_id=agent, business_key=business_key,
            artifact_type="social_post", audience="public", intent=intent,
            content=content, subject=subject, channel_candidates=platforms,
            confidence=0.85, risk_level="medium", metadata=metadata,
        )
        artifact_id = queue_artifact(artifact)
    except Exception as e:
        logging.error("[marketing_content_webhook] queue failed: %s", e)
        return JSONResponse(status_code=500, content={
            "status": "queue_failed", "error": str(e)})

    return {
        "status": "queued_for_approval",
        "artifact_id": artifact_id,
        "platforms": platforms,
        "dropped_platforms": dropped,
        "dedupe_key": dedupe_key,
        "note": "Queued for review. Publishes to Zernio only after approval.",
    }


@app.post("/webhooks/zernio")
async def zernio_events_webhook(request: Request):
    """Inbound from Zernio: post.published / post.failed events. We use
    Zernio's webhooks instead of polling for post status.

    Auth: shared secret in X-Zernio-Secret (env ZERNIO_WEBHOOK_SECRET). With no
    secret configured, every request gets 401.
    """
    if not _webhook_secret_ok(request, "/webhooks/zernio"):
        return _webhook_refused("/webhooks/zernio")
    payload = await _webhook_json(request)
    if payload is None:
        return JSONResponse(status_code=400, content={"status": "bad_request"})

    event = (payload.get("event") or payload.get("type") or "").strip().lower()
    data = payload.get("data") or payload
    post_id = str(data.get("id") or data.get("postId") or "")

    if "publish" in event:
        logging.info("[zernio] post published: %s", post_id)
        new_status = "published"
    elif "fail" in event:
        logging.warning("[zernio] post FAILED: %s — %s", post_id, data.get("error", ""))
        new_status = "failed"
    else:
        return {"status": "ignored", "event": event}

    # Reflect the real outcome in the dedupe ledger (no polling needed).
    try:
        from services.database import execute_query
        execute_query(
            "UPDATE marketing_post_dedupe SET status = %s WHERE zernio_post_id = %s",
            (new_status, post_id),
        )
    except Exception as e:
        logging.warning("[zernio_events_webhook] ledger update failed: %s", e)

    return {"status": "received", "event": event, "post_id": post_id}


@app.post("/admin/marketing/publish")
async def marketing_publish(request: Request):
    """Publish an APPROVED marketing artifact to Zernio.

    This is the final post call. It requires the approval flag: the
    artifact must be in 'approved' status. Agents cannot reach this — it is
    the post-review step. Idempotency is enforced by the dedupe_key on the
    normalized Post, so a retry never double-posts.

    Auth: shared secret in X-Marketing-Secret (env MARKETING_WEBHOOK_SECRET). With
    no secret configured, every request gets 401.
    Body: {"artifact_id": "..."}
    """
    if not _webhook_secret_ok(request, "/admin/marketing/publish"):
        return _webhook_refused("/admin/marketing/publish")
    payload = await _webhook_json(request)
    if payload is None:
        return JSONResponse(status_code=400, content={"status": "bad_request"})

    artifact_id = (payload.get("artifact_id") or "").strip()
    if not artifact_id:
        return JSONResponse(status_code=422, content={
            "status": "invalid", "error": "artifact_id required"})

    try:
        from services.approval_queue import get_artifact_record
        record = get_artifact_record(artifact_id)
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "lookup_failed", "error": str(e)})
    if not record:
        return JSONResponse(status_code=404, content={"status": "not_found"})

    # THE APPROVAL FLAG — nothing posts unless the artifact was approved.
    art_status = (record.get("status") or "").lower()
    if art_status != "approved":
        return JSONResponse(status_code=403, content={
            "status": "not_approved", "artifact_status": art_status,
            "error": "artifact must be approved before it can publish"})

    metadata = record.get("metadata") or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except Exception:
            metadata = {}

    try:
        from services.distribution import get_zernio_client, Post, PlatformTarget
        client = get_zernio_client()
        if not client.ready():
            return JSONResponse(status_code=503, content={
                "status": "config_missing", "error": "ZERNIO_API_KEY not set"})

        # Resolve platform -> connected accountId from Zernio.
        acct_by_platform: dict = {}
        for a in client.list_accounts():
            plat = str(a.get("platform") or "").strip().lower()
            if plat and plat not in acct_by_platform:
                acct_by_platform[plat] = str(a.get("id") or a.get("accountId") or "")

        overrides = metadata.get("per_platform_overrides") or {}
        targets = []
        for p in [x.strip().lower() for x in str(metadata.get("platform", "")).split(",") if x.strip()]:
            acct = acct_by_platform.get(p)
            if acct:
                targets.append(PlatformTarget(
                    platform=p, account_id=acct, override_content=overrides.get(p)))
        if not targets:
            return JSONResponse(status_code=422, content={
                "status": "no_connected_accounts",
                "error": "no Zernio accounts connected for this post's platforms"})

        scheduled_for = (metadata.get("scheduled_for") or "").strip() or None
        post = Post(
            content=record.get("content") or "",
            targets=targets,
            dedupe_key=metadata.get("dedupe_key") or artifact_id,
            media_urls=metadata.get("media_urls") or [],
            scheduled_for=scheduled_for,
            subject=record.get("subject") or "",
        )
        result = client.create_post(post, publish_now=not bool(scheduled_for))
    except Exception as e:
        logging.error("[marketing_publish] failed: %s", e)
        return JSONResponse(status_code=502, content={
            "status": "publish_failed", "error": str(e)})

    return {"status": "published", "artifact_id": artifact_id, "zernio": result}


# ── Dashboard API Endpoints ──────────────────────────────────────────────────

@app.get("/api/agents")
async def get_agents_status():
    """Return status of all 15 agents."""
    agents_list = [
        # The AI Phone Guy
        {"name": "Alex", "type": "CEO", "phone_guy": True},
        {"name": "Tyler", "type": "Sales", "phone_guy": True},
        {"name": "Zoe", "type": "Marketing", "phone_guy": True},
        {"name": "Jennifer", "type": "Retention", "phone_guy": True},
        # Worship Digital
        {"name": "Dek", "type": "CEO", "calling_digital": True},
        {"name": "Marcus", "type": "Sales", "calling_digital": True},
        {"name": "Sofia", "type": "Marketing", "calling_digital": True},
        {"name": "Carlos", "type": "Retention", "calling_digital": True},
        {"name": "Nova", "type": "Specialist", "calling_digital": True},
        # Automotive Intelligence
        {"name": "Michael Meta", "type": "CEO", "autointelligence": True},
        {"name": "Ryan Data", "type": "Sales", "autointelligence": True},
        {"name": "Chase", "type": "Marketing", "autointelligence": True},
        {"name": "Phoenix", "type": "Specialist", "autointelligence": True},
        {"name": "Atlas", "type": "Specialist", "autointelligence": True},
    ]
    
    return {
        "total_agents": len(agents_list),
        "agents": agents_list,
        "status": "all_active"
    }


@app.get("/api/jobs")
async def get_scheduled_jobs():
    """Return all scheduled jobs from APScheduler."""
    jobs_info = []
    for job in scheduler.get_jobs():
        jobs_info.append({
            "id": job.id,
            "name": job.name,
            "next_run": _job_next_run_str(job),
            "trigger": str(job.trigger),
        })
    
    return {
        "total_jobs": len(jobs_info),
        "scheduler_running": scheduler.running,
        "jobs": sorted(jobs_info, key=lambda x: x["next_run"])
    }


@app.get("/api/logs")
async def get_recent_logs(agent: Optional[str] = None, limit: int = 50):
    """Return recent log entries, backed by Postgres history (Railway-safe)."""
    if DATABASE_URL:
        try:
            with _db() as conn:
                with conn.cursor() as cur:
                    if agent:
                        agent_id = normalize_agent_id(agent)
                        cur.execute(
                            "SELECT agent_name, log_type, run_date, created_at, content "
                            "FROM agent_logs WHERE agent_name = %s "
                            "ORDER BY created_at DESC LIMIT %s",
                            (agent_id, limit),
                        )
                    else:
                        cur.execute(
                            "SELECT agent_name, log_type, run_date, created_at, content "
                            "FROM agent_logs ORDER BY created_at DESC LIMIT %s",
                            (limit,),
                        )
                    rows = cur.fetchall()

            entries = []
            for r in rows:
                agent_name, log_type, run_date, created_at, content = r
                preview_line = (content or "").strip().splitlines()[0] if content else ""
                entries.append({
                    "file": f"{agent_name}_{log_type}_{run_date}.log",
                    "line": preview_line[:220],
                    "timestamp": str(created_at),
                })

            return {
                "total_entries": len(entries),
                "entries": entries,
            }
        except Exception as e:
            logging.error(f"[DB] /api/logs failed, falling back to files: {e}")

    # Filesystem fallback for local/dev only.
    log_files = glob.glob("logs/*.log")
    entries = []
    for log_file in sorted(log_files, reverse=True)[:10]:
        try:
            with open(log_file, "r") as f:
                lines = f.readlines()
            for line in lines[-limit:]:
                if agent is None or agent.lower() in line.lower():
                    entries.append(
                        {
                            "file": os.path.basename(log_file),
                            "line": line.strip(),
                            "timestamp": log_file,
                        }
                    )
        except Exception as e:
            logging.warning(f"Could not read log file {log_file}: {e}")
    return {"total_entries": len(entries), "entries": entries[-limit:]}


@app.get("/api/test-results")
async def get_test_results():
    """Return latest test suite results."""
    test_files = sorted(glob.glob("logs/test_suite_*.json"), reverse=True)
    
    if not test_files:
        return {
            "status": "no_tests_run",
            "message": "No test results found yet"
        }
    
    try:
        with open(test_files[0], 'r') as f:
            test_data = json.load(f)
        
        return {
            "status": "success",
            "file": os.path.basename(test_files[0]),
            "results": test_data
        }
    except Exception as e:
        return {
            "status": "error",
            "message": str(e)
        }


@app.get("/api/metrics")
async def get_metrics():
    """Return current system metrics and performance data."""
    jobs_info = []
    for job in scheduler.get_jobs():
        jobs_info.append({
            "id": job.id,
            "name": job.name,
            "next_run": _job_next_run_str(job),
        })
    
    test_files = sorted(glob.glob("logs/test_suite_*.json"), reverse=True)
    test_pass_rate = "N/A"
    
    if test_files:
        try:
            with open(test_files[0], 'r') as f:
                test_data = json.load(f)
                if "pass_rate" in test_data:
                    test_pass_rate = test_data["pass_rate"]
        except Exception:
            pass
    
    return {
        "timestamp": datetime.datetime.now(pytz.timezone(SETTINGS.timezone)).isoformat(),
        "system_status": "operational",
        "scheduler_running": scheduler.running,
        "jobs_registered": len(jobs_info),
        "agents_total": 14,
        "test_pass_rate": test_pass_rate,
        "uptime": "running",
        "database": "Postgres" if SETTINGS.postgres_enabled else "Filesystem",
        "environment": SETTINGS.environment,
        "strict_startup": SETTINGS.strict_startup,
        "ghl_ready": SETTINGS.ghl_ready,
        "business_crm_map": SETTINGS.business_crm_map,
        "llm_model": SETTINGS.llm_model,
        "llm_ready": SETTINGS.llm_ready,
    }


@app.get("/api/quality/now")
async def get_quality_now(
    hours: int = 24,
    persist: bool = False,
    authorization: Optional[str] = Header(None),
):
    """Compute a current quality snapshot; optional persist for historical tracking."""
    if persist:
        validate_key(authorization)

    snapshot = _compute_quality_snapshot(window_hours=hours)
    if snapshot.get("status") == "no_database":
        raise HTTPException(status_code=503, detail=snapshot.get("message", "Database unavailable."))
    if snapshot.get("status") == "error":
        raise HTTPException(status_code=500, detail=snapshot.get("message", "Quality compute failed."))

    snapshot_id = None
    if persist:
        try:
            snapshot_id = _persist_quality_snapshot(snapshot)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Persist failed: {type(e).__name__}: {e}")

    return {
        "snapshot": snapshot,
        "persisted": bool(snapshot_id),
        "snapshot_id": snapshot_id,
    }


@app.get("/api/quality/history")
async def get_quality_history(limit: int = 30, authorization: Optional[str] = Header(None)):
    """Return historical quality snapshots for trend tracking and weekly reviews."""
    validate_key(authorization)
    if not DATABASE_URL:
        raise HTTPException(status_code=503, detail="DATABASE_URL not configured.")

    if limit < 1:
        limit = 1
    if limit > 200:
        limit = 200

    try:
        rows = fetch_all(
            """
            SELECT
                snapshot_id, window_hours, total_runs, active_agents, availability_ratio,
                short_outputs, error_like_outputs, delivered_artifacts, failed_artifacts,
                delivery_ratio, score, details, created_at
            FROM quality_snapshots
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (limit,),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"DB error: {type(e).__name__}: {e}")

    snapshots = []
    for row in rows:
        (
            snapshot_id,
            window_hours,
            total_runs,
            active_agents,
            availability_ratio,
            short_outputs,
            error_like_outputs,
            delivered_artifacts,
            failed_artifacts,
            delivery_ratio,
            score,
            details,
            created_at,
        ) = row

        parsed_details: Dict[str, Any] = {}
        try:
            parsed_details = json.loads(details or "{}")
        except Exception:
            parsed_details = {}

        snapshots.append(
            {
                "snapshot_id": snapshot_id,
                "created_at": str(created_at),
                "window_hours": int(window_hours),
                "score": float(score),
                "total_runs": int(total_runs),
                "active_agents": int(active_agents),
                "availability_ratio": float(availability_ratio),
                "short_outputs": int(short_outputs),
                "error_like_outputs": int(error_like_outputs),
                "delivered_artifacts": int(delivered_artifacts),
                "failed_artifacts": int(failed_artifacts),
                "delivery_ratio": float(delivery_ratio),
                "details": parsed_details,
            }
        )

    return {
        "count": len(snapshots),
        "snapshots": snapshots,
    }


@app.get("/api/crm/config")
async def get_crm_config():
    """Return CRM mapping and provider readiness for plug-and-play onboarding."""
    return crm_status_snapshot()


class CrmConfigUpdate(BaseModel):
    """Payload for updating CRM routing and credentials at runtime.

    All fields are optional — send only what you want to change.
    Changes survive until the next process restart (Railway env vars are the
    persistent store; use this endpoint to apply changes without redeploying).
    """
    # Routing maps  {business_key: provider}  e.g. {"aiphoneguy": "ghl"}
    business_crm_map: Optional[Dict[str, str]] = None
    # Agent-level overrides  {agent_id: provider}
    agent_crm_map: Optional[Dict[str, str]] = None
    # Credentials — omit any key you don't want to change
    ghl_api_key: Optional[str] = None
    ghl_location_id: Optional[str] = None


_VALID_PROVIDERS = {"ghl", "twenty"}


@app.post("/api/crm/config")
async def update_crm_config(
    payload: CrmConfigUpdate,
    authorization: Optional[str] = Header(None),
):
    """Update CRM routing and credentials at runtime without redeploying.

    Requires Bearer auth when API_KEYS is configured.
    Changes take effect immediately — next CRM push uses the new mapping.
    """
    validate_key(authorization)

    import json as _json

    changed: List[str] = []

    # -- Validate and apply business_crm_map
    if payload.business_crm_map is not None:
        for biz, provider in payload.business_crm_map.items():
            if provider not in _VALID_PROVIDERS:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid provider '{provider}' for business '{biz}'. Must be one of: {sorted(_VALID_PROVIDERS)}",
                )
        os.environ["BUSINESS_CRM_MAP"] = _json.dumps(payload.business_crm_map)
        changed.append("business_crm_map")

    # -- Validate and apply agent_crm_map
    if payload.agent_crm_map is not None:
        for agent, provider in payload.agent_crm_map.items():
            if provider not in _VALID_PROVIDERS:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid provider '{provider}' for agent '{agent}'. Must be one of: {sorted(_VALID_PROVIDERS)}",
                )
        os.environ["AGENT_CRM_MAP"] = _json.dumps(payload.agent_crm_map)
        changed.append("agent_crm_map")

    # -- Apply credential updates (never log or echo values back)
    if payload.ghl_api_key:
        os.environ["GHL_API_KEY"] = payload.ghl_api_key.strip()
        changed.append("ghl_api_key")
    if payload.ghl_location_id:
        os.environ["GHL_LOCATION_ID"] = payload.ghl_location_id.strip()
        changed.append("ghl_location_id")

    if not changed:
        raise HTTPException(status_code=400, detail="No fields provided to update.")

    # -- Clear cached settings so next call re-reads the updated env vars
    get_settings.cache_clear()

    return {
        "updated": changed,
        "crm_config": crm_status_snapshot(),
    }


# ── Activation Layer — Artifact & Approval Queue API ─────────────────────────

class ArtifactCreateRequest(BaseModel):
    """Request body for manually submitting an artifact from an external agent or system."""
    agent_id: str
    business_key: str
    artifact_type: str
    audience: str
    intent: str
    content: str
    subject: Optional[str] = None
    channel_candidates: Optional[List[str]] = None
    confidence: float = 0.8
    risk_level: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None


class RejectRequest(BaseModel):
    reason: str = ""


@app.post("/api/artifacts")
async def submit_artifact(
    payload: ArtifactCreateRequest,
    authorization: Optional[str] = Header(None),
):
    """
    Submit a new artifact into the Activation Layer.

    The system evaluates the artifact against the moral gate, assigns a risk
    tier, and either auto-approves and dispatches it (low risk, high confidence)
    or places it in the approval queue / escalation lane.

    Requires Bearer auth when API_KEYS is configured.
    """
    validate_key(authorization)

    try:
        artifact = create_artifact(
            agent_id=payload.agent_id,
            business_key=payload.business_key,
            artifact_type=payload.artifact_type,
            audience=payload.audience,
            intent=payload.intent,
            content=payload.content,
            subject=payload.subject,
            channel_candidates=payload.channel_candidates,
            confidence=payload.confidence,
            risk_level=payload.risk_level,
            metadata=payload.metadata,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    artifact_id = queue_artifact(artifact)

    receipt = None
    if artifact.status == "auto_approved":
        try:
            receipt = dispatch_artifact(artifact)
        except Exception as exc:
            logging.error("[artifacts] auto-dispatch failed for %s: %s", artifact_id, exc)

    return {
        "artifact_id": artifact_id,
        "status": artifact.status,
        "risk_level": artifact.risk_level,
        "requires_human_approval": artifact.requires_human_approval,
        "receipt": receipt.to_dict() if receipt else None,
    }


@app.get("/api/artifacts")
async def list_artifacts_endpoint(
    business_key: Optional[str] = None,
    agent_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 50,
    authorization: Optional[str] = Header(None),
):
    """
    List artifacts with optional filters.

    Query params:
        business_key — filter by business
        agent_id     — filter by producing agent
        status       — filter by status (pending_approval, delivered, failed, …)
        limit        — max results (default 50, max 200)
    """
    validate_key(authorization)

    if status and status not in ARTIFACT_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid status '{status}'. Valid: {sorted(ARTIFACT_STATUSES)}",
        )

    items = list_artifacts(
        business_key=business_key,
        agent_id=agent_id,
        status=status,
        limit=limit,
    )
    return {"count": len(items), "artifacts": items}


@app.get("/api/artifacts/pending")
async def get_pending_approvals(authorization: Optional[str] = Header(None)):
    """Return all artifacts waiting for human approval (oldest first)."""
    validate_key(authorization)
    items = get_pending()
    return {"count": len(items), "pending": items}


@app.get("/api/artifacts/escalated")
async def get_escalated_artifacts(authorization: Optional[str] = Header(None)):
    """Return all escalated artifacts (high risk or moral-gate failures)."""
    validate_key(authorization)
    items = get_escalated()
    return {"count": len(items), "escalated": items}


@app.get("/api/artifacts/{artifact_id}")
async def get_artifact(artifact_id: str, authorization: Optional[str] = Header(None)):
    """Return a single artifact and all its delivery receipts."""
    validate_key(authorization)
    record = get_artifact_record(artifact_id)
    if not record:
        raise HTTPException(status_code=404, detail=f"Artifact '{artifact_id}' not found.")
    receipts = get_receipts(artifact_id)
    return {
        "artifact": record,
        "receipts": [r.to_dict() for r in receipts],
    }


@app.post("/api/artifacts/{artifact_id}/approve")
async def approve_artifact_endpoint(
    artifact_id: str,
    authorization: Optional[str] = Header(None),
):
    """
    1-click approval — approve a queued artifact and dispatch it immediately.

    Requires Bearer auth. The reviewer identity is inferred from the API key
    header (recorded in the approval audit log as "api_key_holder").
    """
    validate_key(authorization)

    ok = approve_artifact(artifact_id, reviewer="api_key_holder")
    if not ok:
        record = get_artifact_record(artifact_id)
        current_status = record["status"] if record else "not_found"
        raise HTTPException(
            status_code=409,
            detail=f"Cannot approve artifact '{artifact_id}' — current status: '{current_status}'.",
        )

    # Reconstruct an Artifact object for dispatch from the DB record
    record = get_artifact_record(artifact_id)
    if not record:
        raise HTTPException(status_code=404, detail="Artifact not found after approval.")

    import datetime as _dt
    artifact = Artifact(
        artifact_id=record["artifact_id"],
        agent_id=record["agent_id"],
        business_key=record["business_key"],
        artifact_type=record["artifact_type"],
        audience=record["audience"],
        intent=record["intent"],
        content=record["content"],
        subject=record.get("subject"),
        channel_candidates=record.get("channel_candidates") or [],
        confidence=float(record.get("confidence", 0.8)),
        risk_level=record["risk_level"],
        requires_human_approval=bool(record.get("requires_human_approval", True)),
        metadata=record.get("metadata") or {},
        created_at=record["created_at"] if isinstance(record["created_at"], _dt.datetime)
                   else _dt.datetime.utcnow(),
        status="approved",
    )

    try:
        receipt = dispatch_artifact(artifact)
    except Exception as exc:
        logging.error("[artifacts] dispatch after approval failed for %s: %s", artifact_id, exc)
        raise HTTPException(status_code=500, detail=f"Dispatch failed: {exc}")

    return {
        "artifact_id": artifact_id,
        "status": "dispatched",
        "receipt": receipt.to_dict(),
    }


@app.post("/api/artifacts/{artifact_id}/reject")
async def reject_artifact_endpoint(
    artifact_id: str,
    payload: RejectRequest,
    authorization: Optional[str] = Header(None),
):
    """Reject a queued artifact. It will not be dispatched."""
    validate_key(authorization)

    ok = reject_artifact(artifact_id, reviewer="api_key_holder", reason=payload.reason)
    if not ok:
        raise HTTPException(
            status_code=404,
            detail=f"Artifact '{artifact_id}' not found.",
        )
    return {"artifact_id": artifact_id, "status": "rejected", "reason": payload.reason}


@app.get("/api/agent-logs/{agent_name}")
async def get_agent_logs_by_date(agent_name: str):
    """Return all logs for a specific agent organized by date, word-for-word."""
    agent_id = normalize_agent_id(agent_name)
    if agent_id not in AGENTS:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_name}' not found.")

    agent_type = LOG_TYPES.get(agent_id, "unknown")

    if DATABASE_URL:
        try:
            with _db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT run_date, log_type, content, created_at "
                        "FROM agent_logs WHERE agent_name = %s "
                        "ORDER BY created_at DESC",
                        (agent_id,),
                    )
                    rows = cur.fetchall()

            logs_by_date = {}
            for run_date, log_type, content, created_at in rows:
                date_key = str(run_date)
                if date_key not in logs_by_date:
                    logs_by_date[date_key] = []
                logs_by_date[date_key].append(
                    {
                        "filename": f"{agent_id}_{log_type}_{run_date}.log",
                        "type": "log",
                        "content": content,
                        "size_kb": round(len(content or "") / 1024, 2),
                        "timestamp": str(created_at),
                    }
                )

            return {
                "agent": agent_name,
                "agent_type": agent_type,
                "logs_by_date": logs_by_date,
                "total_runs": len(rows),
                "dates": sorted(logs_by_date.keys(), reverse=True),
            }
        except Exception as e:
            logging.error(f"[DB] /api/agent-logs failed, falling back to files: {e}")

    # Filesystem fallback for local/dev only.
    pattern = os.path.join("logs", f"{agent_id}_*.log")
    file_logs = sorted(glob.glob(pattern), reverse=True)
    if not file_logs:
        return {
            "agent": agent_name,
            "agent_type": agent_type,
            "logs_by_date": {},
            "total_runs": 0,
            "dates": [],
        }

    logs_by_date = {}
    for file_path in file_logs:
        try:
            filename = os.path.basename(file_path)
            date_key = filename.split("_")[-1].replace(".log", "")
            with open(file_path, "r") as f:
                content = f.read()
            logs_by_date.setdefault(date_key, []).append(
                {
                    "filename": filename,
                    "type": "log",
                    "content": content,
                    "size_kb": round(len(content) / 1024, 2),
                    "timestamp": datetime.datetime.fromtimestamp(os.path.getmtime(file_path)).isoformat(),
                }
            )
        except Exception as e:
            logging.warning(f"Could not read file {file_path}: {e}")

    return {
        "agent": agent_name,
        "agent_type": agent_type,
        "logs_by_date": logs_by_date,
        "total_runs": len(file_logs),
        "dates": sorted(logs_by_date.keys(), reverse=True),
    }


@app.get("/api/pitwall/telemetry")
async def get_pitwall_telemetry():
    """Master telemetry feed for Pit Wall React app (auto-refresh friendly)."""
    crm_config = crm_status_snapshot()
    business_map = crm_config.get("business_crm_map", {})
    recent_runs = _fetch_recent_runs_by_agent()

    # Non-CRM rivers — Agent Empire runs on Skool, CustomerAdvocate is internal.
    # These should not fall through to resolve_provider() which defaults to 'ghl'.
    NON_CRM_PLATFORMS = {
        "agentempire": "skool",
        "customeradvocate": "internal",
    }

    teams = []
    for team_id in _pitwall_team_ids():
        team_info = BUSINESSES.get(team_id, {})
        if team_id in NON_CRM_PLATFORMS:
            provider = NON_CRM_PLATFORMS[team_id]
        else:
            provider = str(business_map.get(team_id, resolve_provider(team_id, team_info.get("agents", [""])[0] if team_info.get("agents") else "")))
        kpis = _team_revenue_kpis(team_id)

        agents = []
        for agent_id in team_info.get("agents", []):
            meta = PITWALL_AGENT_META.get(agent_id, {})
            last_run = recent_runs.get(agent_id)
            agents.append(
                {
                    "agent_id": agent_id,
                    "name": _pitwall_display_name(agent_id),
                    "role": meta.get("role", "Agent"),
                    "lane": meta.get("lane", "Operations"),
                    "last_run": last_run,
                    "status": _derive_status_from_last_run(last_run),
                }
            )

        teams.append(
            {
                "team_id": team_id,
                "team_name": team_info.get("name", team_id),
                "crm_provider": provider,
                "sprint_status": "active" if any(a["status"] == "green" for a in agents) else "degraded",
                "kpis": {
                    "open_opps": kpis["open_opps"],
                    "reply_rate": kpis["reply_rate"],
                    "win_rate": kpis["win_rate"],
                },
                "agents": agents,
            }
        )

    # AVO Intelligence Layer panels
    axiom_data = {}
    cost_data = {}
    try:
        from agents.ceo.axiom import get_axiom_dashboard_data, get_directives_by_agent
        axiom_data = get_axiom_dashboard_data()
        axiom_data["directives_by_agent"] = get_directives_by_agent(days=7)
    except Exception:
        pass
    try:
        from core.cost_tracker import (
            get_daily_cost, get_monthly_projection,
            get_agent_cost_summary, get_cost_by_day,
        )
        cost_data = {
            "today_usd": get_daily_cost(),
            "projection": get_monthly_projection(),
            "by_agent": get_agent_cost_summary(days=7)[:5],
            "by_day": get_cost_by_day(days=7),
        }
    except Exception:
        pass

    return {
        "timestamp": _iso_now(),
        "refresh_seconds": 60,
        "railway": _fetch_railway_status(),
        "activation_pipeline": _artifact_pipeline_counts(),
        "teams": teams,
        "axiom": axiom_data,
        "cost": cost_data,
    }


@app.get("/api/pitwall/team/{team_id}")
async def get_pitwall_team(team_id: str):
    """Team-level telemetry and performance details."""
    team_id = (team_id or "").strip().lower()
    if team_id not in BUSINESSES:
        raise HTTPException(status_code=404, detail=f"Unknown team_id '{team_id}'")

    crm_config = crm_status_snapshot()
    _non_crm = {"agentempire": "skool", "customeradvocate": "internal"}
    if team_id in _non_crm:
        provider = _non_crm[team_id]
    else:
        provider = str((crm_config.get("business_crm_map") or {}).get(team_id, "ghl"))
    team_info = BUSINESSES[team_id]
    kpis = _team_revenue_kpis(team_id)
    first_agent = team_info.get("agents", [""])[0] if team_info.get("agents") else ""

    latest_log = _latest_log_for_agent(first_agent)
    priorities = _extract_signal_lines(latest_log, limit=4)
    if not priorities:
        priorities = ["No recent live priorities were parsed from agent logs."]

    bottlenecks = _team_bottlenecks(team_id, provider)

    recent_runs = _fetch_recent_runs_by_agent()
    roster = []
    for agent_id in team_info.get("agents", []):
        meta = PITWALL_AGENT_META.get(agent_id, {})
        last_run = recent_runs.get(agent_id)
        roster.append(
            {
                "agent_id": agent_id,
                "name": _pitwall_display_name(agent_id),
                "role": meta.get("role", "Agent"),
                "lane": meta.get("lane", "Operations"),
                "status": _derive_status_from_last_run(last_run),
                "last_run": last_run,
            }
        )

    return {
        "timestamp": _iso_now(),
        "team_id": team_id,
        "team_name": team_info.get("name", team_id),
        "crm_provider": provider,
        "live_status": "active" if any(r["status"] == "green" for r in roster) else "degraded",
        "stage": "execution",
        "sprint": "current",
        "kpis": {
            "open_opps": kpis["open_opps"],
            "reply_rate": kpis["reply_rate"],
            "win_rate": kpis["win_rate"],
        },
        "pipeline_activity": kpis["pipeline_activity"],
        "priorities": priorities,
        "bottlenecks": bottlenecks,
        "crm_live_metrics": _crm_live_metrics(team_id, provider),
        "agents": roster,
    }


@app.get("/api/pitwall/team/{team_id}/agent/{agent_id}")
async def get_pitwall_agent(team_id: str, agent_id: str):
    """Agent-level telemetry and brief details."""
    team_id = (team_id or "").strip().lower()
    agent_id = normalize_agent_id(agent_id)

    if team_id not in BUSINESSES:
        raise HTTPException(status_code=404, detail=f"Unknown team_id '{team_id}'")
    if agent_id not in AGENTS:
        raise HTTPException(status_code=404, detail=f"Unknown agent_id '{agent_id}'")
    if agent_id not in BUSINESSES[team_id]["agents"]:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' is not part of team '{team_id}'")

    last_runs = _fetch_recent_runs_by_agent()
    last_run = last_runs.get(agent_id)
    status = _derive_status_from_last_run(last_run)
    meta = PITWALL_AGENT_META.get(agent_id, {})
    grounded = _agent_grounded_focus_and_actions(team_id=team_id, agent_id=agent_id, last_run=last_run)
    focus = grounded["focus"]
    actions = grounded["next_actions"]
    risks = _agent_risk_flags(team_id=team_id, agent_id=agent_id, last_run=last_run)

    return {
        "timestamp": _iso_now(),
        "team_id": team_id,
        "team_name": BUSINESSES[team_id]["name"],
        "agent": {
            "agent_id": agent_id,
            "name": _pitwall_display_name(agent_id),
            "role": meta.get("role", "Agent"),
            "lane": meta.get("lane", "Operations"),
            "status": status,
            "last_run": last_run,
            "initials": "".join([part[0] for part in _pitwall_display_name(agent_id).split() if part])[:2].upper(),
        },
        "focus": focus,
        "next_actions": actions,
        "risk_flags": risks,
        "data_sources": {
            "focus": "revenue_events aggregates + artifacts status + provider readiness + run freshness",
            "next_actions": "artifacts status + provider readiness + run freshness + team KPI aggregates",
            "risk_flags": "artifacts table + provider readiness + run freshness telemetry",
        },
    }


@app.get("/dashboard")
async def get_dashboard():
    """Serve the React Pit Wall app (company → agent → history navigation)."""
    react_index = Path(__file__).parent / "static" / "pitwall-react" / "index.html"
    if react_index.exists():
        return FileResponse(str(react_index), media_type="text/html")
    # Fallback to legacy static HTML
    dashboard_path = Path(__file__).parent / "static" / "dashboard.html"
    if dashboard_path.exists():
        return FileResponse(str(dashboard_path), media_type="text/html")
    return {"error": f"Dashboard not found"}


@app.get("/pit-wall")
async def get_pit_wall():
    """Serve React Pit Wall app when built, fallback to legacy static page."""
    react_index = Path(__file__).parent / "static" / "pitwall-react" / "index.html"
    if react_index.exists():
        return FileResponse(str(react_index), media_type="text/html")

    visual_path = Path(__file__).parent / "static" / "visual.html"
    if visual_path.exists():
        return FileResponse(str(visual_path), media_type="text/html")
    return {"error": f"Pit Wall page not found at {visual_path}"}


@app.get("/inventory")
async def get_inventory_page():
    """Serve the React Pit Wall app for the client-side /inventory route."""
    react_index = Path(__file__).parent / "static" / "pitwall-react" / "index.html"
    if react_index.exists():
        return FileResponse(str(react_index), media_type="text/html")
    raise HTTPException(status_code=404, detail="Pit Wall React build not found.")


@app.get("/org")
async def get_org_page():
    """Serve the React Pit Wall app for the client-side /org route."""
    react_index = Path(__file__).parent / "static" / "pitwall-react" / "index.html"
    if react_index.exists():
        return FileResponse(str(react_index), media_type="text/html")
    raise HTTPException(status_code=404, detail="Pit Wall React build not found.")


@app.get("/revenue")
async def get_revenue_page():
    """Serve the React Pit Wall app for the client-side /revenue route."""
    react_index = Path(__file__).parent / "static" / "pitwall-react" / "index.html"
    if react_index.exists():
        return FileResponse(str(react_index), media_type="text/html")
    raise HTTPException(status_code=404, detail="Pit Wall React build not found.")


@app.get("/prospects")
async def get_prospects_page():
    """Serve the React Pit Wall app for the client-side /prospects route."""
    react_index = Path(__file__).parent / "static" / "pitwall-react" / "index.html"
    if react_index.exists():
        return FileResponse(str(react_index), media_type="text/html")
    raise HTTPException(status_code=404, detail="Pit Wall React build not found.")


@app.get("/ryan")
async def get_partner_page():
    """Serve the React Pit Wall app for the client-side /ryan route."""
    react_index = Path(__file__).parent / "static" / "pitwall-react" / "index.html"
    if react_index.exists():
        return FileResponse(str(react_index), media_type="text/html")
    raise HTTPException(status_code=404, detail="Pit Wall React build not found.")


@app.get("/api/pitwall/prospects")
async def api_pitwall_prospects(days: int = 1):
    """The names behind the prospect count, with a link into the right CRM."""
    from services.prospect_feed import recent
    return JSONResponse(content=await asyncio.to_thread(recent, days))


@app.get("/api/pitwall/revenue-board")
async def api_pitwall_revenue_board():
    """What needs hands to make money. Actions only, derived from live state."""
    from services.revenue_board import board
    return JSONResponse(content=await asyncio.to_thread(board))


@app.get("/api/pitwall/partner-comms")
async def api_pitwall_partner_comms():
    """The partner channel in one view: the mailbox both directions, what the partner
    agent has been doing, and whether its key is live. Behind dashboard auth like the
    rest of /api/pitwall, so Michael reads it in the Pit Wall instead of curling."""
    from services.partner_feed import list_notes, activity
    from services.partner_keys import list_keys
    notes, feed, keys = await asyncio.gather(
        asyncio.to_thread(list_notes, 40),
        asyncio.to_thread(activity, None, scope="avo", limit=25),
        asyncio.to_thread(list_keys),
    )
    return JSONResponse(content={"notes": notes, "activity": feed, "keys": keys})


@app.post("/api/pitwall/partner-note")
async def api_pitwall_partner_note(payload: Optional[Dict[str, Any]] = Body(default=None)):
    """Send a note to the partner agent from the Pit Wall."""
    from services.partner_feed import post_note
    p = payload or {}
    result = await asyncio.to_thread(
        post_note, str(p.get("body") or ""), author="michael",
        direction="to_partner", scope=str(p.get("scope") or "bookd"))
    return JSONResponse(content=result, status_code=200 if result.get("ok") else 400)


@app.get("/elevation")
async def get_elevation_page():
    """Serve the React Pit Wall app for the client-side /elevation route."""
    react_index = Path(__file__).parent / "static" / "pitwall-react" / "index.html"
    if react_index.exists():
        return FileResponse(str(react_index), media_type="text/html")
    raise HTTPException(status_code=404, detail="Pit Wall React build not found.")


@app.get("/api/pitwall/elevation")
async def api_pitwall_elevation():
    """The elevation gate's record: open HOLDs first, then recent verdicts and rates.
    A HOLD that only exists in a log is a HOLD nobody reads, so it surfaces here."""
    from services.elevation_gate import recent, open_holds, stats
    holds, rows, st = await asyncio.gather(
        asyncio.to_thread(open_holds, 25),
        asyncio.to_thread(recent, 30),
        asyncio.to_thread(stats),
    )
    return JSONResponse(content={"open_holds": holds, "recent": rows, "stats": st})


@app.post("/api/pitwall/elevation-clear")
async def api_pitwall_elevation_clear(payload: Optional[Dict[str, Any]] = Body(default=None)):
    """Michael overriding a HOLD. Recorded, because an untracked override is
    indistinguishable from a gate that never fired."""
    from services.elevation_gate import clear
    p = payload or {}
    result = await asyncio.to_thread(
        clear, int(p.get("id") or 0), "michael", str(p.get("note") or ""))
    return JSONResponse(content=result, status_code=200 if result.get("ok") else 400)


@app.post("/admin/run-elevation-sweep")
async def admin_run_elevation_sweep(hours: int = 26,
                                    authorization: Optional[str] = Header(None)):
    """Run the sweep now."""
    validate_key(authorization)
    from services.elevation_gate import sweep
    return JSONResponse(content=await asyncio.to_thread(sweep, hours))


@app.post("/admin/elevation-review")
async def admin_elevation_review(payload: Optional[Dict[str, Any]] = Body(default=None),
                                 authorization: Optional[str] = Header(None)):
    """Run one artifact through the gate on demand."""
    validate_key(authorization)
    from services.elevation_gate import review
    p = payload or {}
    result = await asyncio.to_thread(
        review, str(p.get("text") or ""), title=str(p.get("title") or "untitled"),
        kind=str(p.get("kind") or "plan"), source="admin")
    return JSONResponse(content=result)


@app.get("/api/pitwall/seats")
async def api_pitwall_seats():
    """Seat coordination health: which seats have gone quiet, and how many flags are
    waiting on them unread. Derived from seats.yaml + the committed state files, so
    there is no second roster to drift."""
    from services.seat_health import seat_health
    return JSONResponse(content=await asyncio.to_thread(seat_health))


@app.get("/api/pitwall/inventory")
async def api_pitwall_inventory():
    """Live stack inventory for the dashboard: what is actually scheduled and served
    right now, plus the hand-written record of what we already decided against. Same
    source as stack_inventory.md, so the two can never disagree. Auth is inherited from
    the /api/pitwall/ dashboard prefix."""
    from services.stack_inventory import snapshot
    return JSONResponse(content=await asyncio.to_thread(snapshot, app, scheduler))


@app.get("/team/{team_id}")
async def get_pit_wall_team_route(team_id: str):
    """Serve React app for team-level client-side routes."""
    react_index = Path(__file__).parent / "static" / "pitwall-react" / "index.html"
    if react_index.exists():
        return FileResponse(str(react_index), media_type="text/html")
    raise HTTPException(status_code=404, detail="Pit Wall React build not found.")


@app.get("/team/{team_id}/agent/{agent_id}")
async def get_pit_wall_agent_route(team_id: str, agent_id: str):
    """Serve React app for agent-level client-side routes."""
    react_index = Path(__file__).parent / "static" / "pitwall-react" / "index.html"
    if react_index.exists():
        return FileResponse(str(react_index), media_type="text/html")
    raise HTTPException(status_code=404, detail="Pit Wall React build not found.")


@app.get("/api/pitwall/ops-dashboard")
async def pitwall_ops_dashboard():
    """Aggregated data feed for the Pit Wall ops dashboard."""
    try:
        # Agent health: last run time + status for all agents
        recent_runs = _fetch_recent_runs_by_agent()
        agent_health = []
        for agent_id in PITWALL_AGENT_META:
            last_run = recent_runs.get(agent_id)
            meta = PITWALL_AGENT_META.get(agent_id, {})
            status = _derive_status_from_last_run(last_run)
            # Get last log preview
            preview = ""
            try:
                rows = fetch_all(
                    "SELECT LEFT(content, 200), created_at FROM agent_logs "
                    "WHERE agent_name = %s ORDER BY created_at DESC LIMIT 1",
                    (agent_id,),
                )
                if rows:
                    preview = rows[0][0]
            except Exception:
                pass
            agent_health.append({
                "agent_id": agent_id,
                "name": _pitwall_display_name(agent_id),
                "role": meta.get("role", "Agent"),
                "last_run": last_run,
                "status": status,
                "log_preview": preview,
            })

        # CRM push counts today
        crm_today = {}
        try:
            rows = fetch_all(
                "SELECT agent_name, status, COUNT(*) FROM crm_push_logs "
                "WHERE created_at >= CURRENT_DATE GROUP BY agent_name, status"
            )
            for agent, status, count in rows:
                if agent not in crm_today:
                    crm_today[agent] = {"created": 0, "duplicate_skipped": 0}
                crm_today[agent][status] = crm_today[agent].get(status, 0) + count
        except Exception:
            pass

        # CRM push counts this week
        crm_week = {}
        try:
            rows = fetch_all(
                "SELECT agent_name, status, COUNT(*) FROM crm_push_logs "
                "WHERE created_at >= CURRENT_DATE - INTERVAL '7 days' GROUP BY agent_name, status"
            )
            for agent, status, count in rows:
                if agent not in crm_week:
                    crm_week[agent] = {"created": 0, "duplicate_skipped": 0}
                crm_week[agent][status] = crm_week[agent].get(status, 0) + count
        except Exception:
            pass

        # Latest COO report
        coo_report = None
        try:
            rows = fetch_all(
                "SELECT content FROM agent_logs "
                "WHERE agent_name = 'command' AND log_type = 'ops_report' "
                "ORDER BY created_at DESC LIMIT 1"
            )
            if rows:
                import json as _json
                coo_report = _json.loads(rows[0][0])
        except Exception:
            pass

        return JSONResponse(content={
            "timestamp": _iso_now(),
            "refresh_seconds": 60,
            "agent_health": agent_health,
            "crm_today": crm_today,
            "crm_week": crm_week,
            "coo_report": coo_report,
            # Fleet counts derived from the live registry (single source of truth)
            # so the dashboard sidebar never drifts from what it actually renders.
            # Attio + HubSpot retired 2026-06-27; WD + AvI both run on Twenty now.
            "fleet": {
                "rivers": len(_pitwall_team_ids()),
                "agents": len(PITWALL_AGENT_META),
            },
            "businesses": {
                "aiphoneguy": {
                    "name": "The AI Phone Guy",
                    "sales_agent": "tyler",
                    "crm": "GoHighLevel",
                },
                "callingdigital": {
                    "name": "Worship Digital",
                    "sales_agent": "marcus",
                    "crm": "Twenty",
                },
                "autointelligence": {
                    "name": "Automotive Intelligence",
                    "sales_agent": "ryan_data",
                    "crm": "Twenty",
                },
            },
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/api/pitwall/clear-alerts")
async def clear_alerts():
    """Re-run the CRO audit to refresh ops alerts.

    The CRO audit checks live system state every time it runs. If issues
    have been fixed since the last report, the alerts disappear from the
    new report. Issues that are still real will reappear.

    This is the right semantics for a 'Clear Alerts' button — it does
    not silence anything, it re-checks the system.
    """
    try:
        report = run_cro_audit()
        return JSONResponse(content={
            "status": "ok",
            "alerts_remaining": report.get("alert_count", 0),
            "alerts": report.get("alerts", []),
            "priority": report.get("priority_recommendation", ""),
            "regenerated_at": _iso_now(),
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "error": str(e)})


@app.get("/ops-report")
async def ops_report():
    """Latest COO Command ops report. Pulls most recent from PostgreSQL."""
    try:
        rows = fetch_all(
            "SELECT content, created_at FROM agent_logs "
            "WHERE agent_name = 'command' AND log_type = 'ops_report' "
            "ORDER BY created_at DESC LIMIT 1"
        )
        if not rows:
            return JSONResponse(content={"status": "no_report", "message": "No ops report generated yet."})
        import json as _json
        report = _json.loads(rows[0][0])
        report["retrieved_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        return JSONResponse(content=report)
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "error": str(e)})


@app.get("/health")
async def health():
    jobs_info = []
    for job in scheduler.get_jobs():
        jobs_info.append({
            "id": job.id,
            "name": job.name,
            "next_run": _job_next_run_str(job),
        })
    # Stripe SDK version surfaced so version drift is observable without
    # container ssh. requirements.txt pins stripe>=9,<15 (PR #163) because
    # 15.x breaks the webhook construct_event path; a value >=15 here means
    # a build reused a stale layer and the pay rail is silently broken.
    try:
        import stripe as _stripe_mod
        _stripe_ver = getattr(_stripe_mod, "VERSION", "unknown")
    except ImportError:
        _stripe_ver = "not installed"
    return {
        "status": "ok",
        "version": SETTINGS.app_version,
        "stripe_sdk_version": _stripe_ver,
        "engine": "revenue",
        "scheduler": "running" if scheduler.running else "stopped",
        "jobs_registered": len(jobs_info),
        "postgres": "connected" if SETTINGS.postgres_enabled else "not configured",
        "ghl_configured": SETTINGS.ghl_ready,
        "business_crm_map": SETTINGS.business_crm_map,
        "revenue_tracking": SETTINGS.postgres_enabled,
        "environment": SETTINGS.environment,
        "strict_startup": SETTINGS.strict_startup,
        "llm_model": SETTINGS.llm_model,
        "llm_ready": SETTINGS.llm_ready,
        "jobs": jobs_info,
    }


@app.get("/health/ready")
async def readiness():
    """Readiness endpoint for production probes and deployment gates."""
    warnings = SETTINGS.startup_warnings()
    fatals = SETTINGS.startup_fatals()
    is_ready = scheduler.running and (len(fatals) == 0)
    payload = {
        "ready": is_ready,
        "scheduler_running": scheduler.running,
        "environment": SETTINGS.environment,
        "strict_startup": SETTINGS.strict_startup,
        "warnings": warnings,
        "fatals": fatals,
    }
    if is_ready:
        return payload
    return JSONResponse(status_code=503, content=payload)


# ═══════════════════════════════════════════════════════════════════
# BLOOMBERRY — Tech Stack Lookup
# ═══════════════════════════════════════════════════════════════════

@app.get("/tech/{domain}")
async def tech_stack_lookup(domain: str, category: str = None):
    """Look up a company's tech stack via Bloomberry."""
    from tools.bloomberry import get_tech_stack, bloomberry_ready
    if not bloomberry_ready():
        return JSONResponse(status_code=503, content={"error": "BLOOMBERRY_API_KEY not configured"})
    return get_tech_stack(domain, category=category)


# ═══════════════════════════════════════════════════════════════════
# PROJECT PAPERCLIP — River Endpoints
# ═══════════════════════════════════════════════════════════════════

@app.get("/paperclip")
async def paperclip_status():
    """Project Paperclip empire status."""
    try:
        from rivers.ai_phone_guy.workflow import get_stats as apg_stats
        from rivers.calling_digital.workflow import get_stats as cd_stats
        from rivers.automotive_intelligence.workflow import get_stats as ai_stats
        from rivers.agent_empire.workflow import get_stats as ae_stats
        from rivers.customer_advocate.workflow import get_stats as ca_stats
        return {
            "status": "online",
            "project": "paperclip",
            "rivers": {
                "ai_phone_guy": apg_stats(),
                "calling_digital": cd_stats(),
                "automotive_intelligence": ai_stats(),
                "agent_empire": ae_stats(),
                "customer_advocate": ca_stats(),
            },
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}


@app.get("/paperclip/rivers")
async def paperclip_rivers():
    return {
        "rivers": [
            {"name": "AI Phone Guy", "crm": "GoHighLevel", "agents": ["Alex", "Tyler", "Zoe", "Jennifer", "Randy"], "revops": "Randy", "schedule": "Randy every 4h"},
            {"name": "Worship Digital", "crm": "Twenty", "agents": ["Dek", "Marcus", "Sofia", "Carlos", "Nova", "Brenda"], "revops": "Brenda", "schedule": "Brenda every 2h"},
            {"name": "Automotive Intelligence", "crm": "Twenty", "agents": ["Michael Meta", "Chase", "Atlas", "Ryan", "Phoenix", "Darrell"], "revops": "Darrell", "schedule": "Darrell every 1h"},
            {"name": "Agent Empire", "platform": "Skool", "agents": ["Debra", "Wade", "Tammy", "Sterling"], "schedule": "Debra Mon 6am / Wade Mon 9am / Tammy 6hr / Sterling daily 7am"},
            {"name": "CustomerAdvocate", "platform": "Internal", "agents": ["Clint", "Sherry"], "components": ["VERA", "AATA", "The Exchange"], "schedule": "Clint 10am / Sherry 11am daily"},
        ],
        "total_agents": sum(len(b["agents"]) for b in BUSINESSES.values()),
    }


@app.post("/paperclip/run/{agent}")
async def paperclip_trigger_agent(agent: str, authorization: Optional[str] = Header(None)):
    """Manually trigger a Paperclip river agent. Master-key gated (was open)."""
    validate_key(authorization)
    import importlib
    runners = {
        "randy": ("rivers.ai_phone_guy.workflow", "randy_run"),
        "brenda": ("rivers.calling_digital.workflow", "brenda_run"),
        "darrell": ("rivers.automotive_intelligence.workflow", "darrell_run"),
        "tammy": ("rivers.agent_empire.workflow", "tammy_run"),
        "wade": ("rivers.agent_empire.workflow", "wade_run"),
        "debra": ("rivers.agent_empire.workflow", "debra_run"),
        "sterling": ("rivers.agent_empire.workflow", "sterling_run"),
        "clint": ("rivers.customer_advocate.workflow", "clint_run"),
        "sherry": ("rivers.customer_advocate.workflow", "sherry_run"),
    }
    if agent not in runners:
        return JSONResponse(status_code=404, content={"error": f"Unknown agent: {agent}"})
    mod_name, func_name = runners[agent]
    mod = importlib.import_module(mod_name)
    func = getattr(mod, func_name)
    func()
    return {"status": "completed", "agent": agent}


@app.get("/bridge/status")
async def bridge_status_endpoint():
    """Cockpit Bridge observability: enabled state, routing map, counts, recent flags."""
    from services.cockpit_bridge import bridge_status
    return bridge_status()


@app.post("/bridge/tick")
async def bridge_tick_endpoint():
    """Run one bridge cycle immediately (in-band with request). Useful for manual testing."""
    from services.cockpit_bridge import bridge_tick
    return bridge_tick()


@app.post("/bridge/cleanup")
async def bridge_cleanup_endpoint():
    """One-shot recovery: wipe pending cockpit_bridge handoffs and seen-flag rows.
    Use after a buggy tick to reset state. Idempotent."""
    from services.cockpit_bridge import cleanup_for_fresh_start
    return cleanup_for_fresh_start()


@app.get("/handoffs/stale")
async def handoffs_stale_endpoint(minutes: int = 60):
    """Handoffs stuck in picked_up past `minutes`. Visibility on agents that
    claimed work but never completed it. Empty list means the consumer is
    healthy."""
    from services.handoff_consumer import get_stale_handoffs
    rows = get_stale_handoffs(stale_minutes=minutes)
    return {"threshold_minutes": minutes, "count": len(rows), "stale": rows}


@app.post("/handoffs/drain/{agent_name}")
async def handoffs_drain_endpoint(agent_name: str, limit: int = 3):
    """Force-drain pending handoffs for one agent right now. Useful for
    manual recovery and for verifying the consumer wiring without waiting
    for the next scheduled run."""
    from services.handoff_consumer import drain_handoffs_for_agent
    return drain_handoffs_for_agent(agent_name, limit=limit)


@app.get("/bridge/fallbacks")
async def bridge_fallbacks_endpoint(limit: int = 20):
    """Recent bridge routings that fell back to axiom (OpenAI error, invalid
    JSON, unknown agent picked). These are at risk of silently sitting in
    the wrong queue — proactive triage target. Empty list means routing
    is healthy."""
    from services.cockpit_bridge import get_recent_fallback_routings
    rows = get_recent_fallback_routings(limit=limit)
    return {"count": len(rows), "fallbacks": rows}


@app.get("/heartbeat/status")
async def heartbeat_status_endpoint():
    """Confirm HEARTBEAT_URL is configured without leaking the URL itself —
    healthchecks.io URLs contain a UUID that acts as the auth token."""
    from services.heartbeat import heartbeat_status
    return heartbeat_status()


@app.post("/heartbeat/ping")
async def heartbeat_ping_endpoint():
    """Fire a heartbeat ping right now. Useful to verify wiring during
    setup without waiting for the next scheduled 5-min tick."""
    from services.heartbeat import ping_heartbeat
    return ping_heartbeat(extra_query={"reason": "manual"})


# ── Meta Marketing API (Phase 1, single-tenant prototype) ────────────────────

class CreateCampaignRequest(BaseModel):
    name: str
    objective: str
    daily_budget_cents: Optional[int] = None
    special_ad_categories: Optional[list[str]] = None


@app.get("/meta/status")
async def meta_status_endpoint():
    """Report whether Meta API env vars are configured. No secrets returned."""
    from services.meta_ads import status_summary
    return status_summary()


@app.get("/meta/account/{account_id}/state")
async def meta_account_state_endpoint(
    account_id: str,
    authorization: Optional[str] = Header(None),
):
    """Read diagnostic snapshot of a Meta ad account: status, currency, balance, business, pixels."""
    validate_key(authorization)
    from services.meta_ads import MetaAdsClient, MetaAdsConfigError, MetaAdsApiError
    try:
        client = MetaAdsClient()
        state = client.read_account_state(account_id)
    except MetaAdsConfigError as e:
        raise HTTPException(status_code=503, detail=f"Meta API not configured: {e}")
    except MetaAdsApiError as e:
        raise HTTPException(status_code=502, detail=str(e))

    return {
        "account_id": state.account_id,
        "name": state.name,
        "currency": state.currency,
        "timezone_name": state.timezone_name,
        "account_status": state.account_status,
        "disable_reason": state.disable_reason,
        "spend_cap": state.spend_cap,
        "amount_spent": state.amount_spent,
        "business_id": state.business_id,
        "business_name": state.business_name,
        "funding_source": state.funding_source,
        "pixels": state.pixels,
    }


@app.post("/meta/account/{account_id}/campaign")
async def meta_create_campaign_endpoint(
    account_id: str,
    request: CreateCampaignRequest,
    authorization: Optional[str] = Header(None),
):
    """Create a PAUSED campaign on the given ad account. Operator un-pauses manually in Ads Manager."""
    validate_key(authorization)
    from services.meta_ads import MetaAdsClient, MetaAdsConfigError, MetaAdsApiError
    try:
        client = MetaAdsClient()
        result = client.create_campaign(
            account_id=account_id,
            name=request.name,
            objective=request.objective,
            daily_budget_cents=request.daily_budget_cents,
            special_ad_categories=request.special_ad_categories,
        )
    except MetaAdsConfigError as e:
        raise HTTPException(status_code=503, detail=f"Meta API not configured: {e}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except MetaAdsApiError as e:
        raise HTTPException(status_code=502, detail=str(e))

    return result


# ── Meta Ads Phase 2: Pages, video upload, ad creative, ad set, ad ──

@app.get("/meta/account/{account_id}/pages")
async def meta_list_pages_endpoint(
    account_id: str,
    authorization: Optional[str] = Header(None),
):
    """List Facebook Pages owned by the account's business. Required for ad creatives."""
    validate_key(authorization)
    from services.meta_ads import MetaAdsClient, MetaAdsConfigError, MetaAdsApiError
    try:
        client = MetaAdsClient()
        return {"pages": client.list_pages_for_account(account_id)}
    except MetaAdsConfigError as e:
        raise HTTPException(status_code=503, detail=f"Meta API not configured: {e}")
    except MetaAdsApiError as e:
        raise HTTPException(status_code=502, detail=str(e))


class UploadVideoRequest(BaseModel):
    video_url: str
    name: str


@app.post("/meta/account/{account_id}/video")
async def meta_upload_video_endpoint(
    account_id: str,
    request: UploadVideoRequest,
    authorization: Optional[str] = Header(None),
):
    """Upload a video to Meta's AdVideo library by URL. Meta fetches the URL.
    Returns the video_id used for AdCreative."""
    validate_key(authorization)
    from services.meta_ads import MetaAdsClient, MetaAdsConfigError, MetaAdsApiError
    try:
        client = MetaAdsClient()
        return client.upload_video_from_url(account_id=account_id,
                                            video_url=request.video_url,
                                            name=request.name)
    except MetaAdsConfigError as e:
        raise HTTPException(status_code=503, detail=f"Meta API not configured: {e}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except MetaAdsApiError as e:
        raise HTTPException(status_code=502, detail=str(e))


class CreateVideoCreativeRequest(BaseModel):
    video_id: str
    page_id: str
    name: str
    link_url: Optional[str] = None
    message: Optional[str] = ""
    headline: Optional[str] = ""
    call_to_action_type: Optional[str] = None
    thumbnail_url: Optional[str] = None


@app.post("/meta/account/{account_id}/creative/video")
async def meta_create_video_creative_endpoint(
    account_id: str,
    request: CreateVideoCreativeRequest,
    authorization: Optional[str] = Header(None),
):
    """Create an AdCreative referencing an uploaded video. Returns creative_id."""
    validate_key(authorization)
    from services.meta_ads import MetaAdsClient, MetaAdsConfigError, MetaAdsApiError
    try:
        client = MetaAdsClient()
        return client.create_video_ad_creative(
            account_id=account_id,
            video_id=request.video_id,
            page_id=request.page_id,
            name=request.name,
            link_url=request.link_url,
            message=request.message or "",
            headline=request.headline or "",
            call_to_action_type=request.call_to_action_type,
            thumbnail_url=request.thumbnail_url,
        )
    except MetaAdsConfigError as e:
        raise HTTPException(status_code=503, detail=f"Meta API not configured: {e}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except MetaAdsApiError as e:
        raise HTTPException(status_code=502, detail=str(e))


class CreateAdSetRequest(BaseModel):
    campaign_id: str
    name: str
    daily_budget_cents: int
    optimization_goal: Optional[str] = "LINK_CLICKS"
    billing_event: Optional[str] = "IMPRESSIONS"
    bid_strategy: Optional[str] = "LOWEST_COST_WITHOUT_CAP"
    targeting: Optional[dict] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None


@app.post("/meta/account/{account_id}/adset")
async def meta_create_ad_set_endpoint(
    account_id: str,
    request: CreateAdSetRequest,
    authorization: Optional[str] = Header(None),
):
    """Create a PAUSED ad set under an existing campaign."""
    validate_key(authorization)
    from services.meta_ads import MetaAdsClient, MetaAdsConfigError, MetaAdsApiError
    try:
        client = MetaAdsClient()
        return client.create_ad_set(
            account_id=account_id,
            campaign_id=request.campaign_id,
            name=request.name,
            daily_budget_cents=request.daily_budget_cents,
            optimization_goal=request.optimization_goal or "LINK_CLICKS",
            billing_event=request.billing_event or "IMPRESSIONS",
            bid_strategy=request.bid_strategy or "LOWEST_COST_WITHOUT_CAP",
            targeting=request.targeting,
            start_time=request.start_time,
            end_time=request.end_time,
        )
    except MetaAdsConfigError as e:
        raise HTTPException(status_code=503, detail=f"Meta API not configured: {e}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except MetaAdsApiError as e:
        raise HTTPException(status_code=502, detail=str(e))


class CreateAdRequest(BaseModel):
    ad_set_id: str
    creative_id: str
    name: str


@app.post("/meta/account/{account_id}/ad")
async def meta_create_ad_endpoint(
    account_id: str,
    request: CreateAdRequest,
    authorization: Optional[str] = Header(None),
):
    """Create a PAUSED Ad referencing an AdCreative inside an AdSet. Operator
    un-pauses manually in Ads Manager once approved."""
    validate_key(authorization)
    from services.meta_ads import MetaAdsClient, MetaAdsConfigError, MetaAdsApiError
    try:
        client = MetaAdsClient()
        return client.create_paused_ad(
            account_id=account_id,
            ad_set_id=request.ad_set_id,
            creative_id=request.creative_id,
            name=request.name,
        )
    except MetaAdsConfigError as e:
        raise HTTPException(status_code=503, detail=f"Meta API not configured: {e}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except MetaAdsApiError as e:
        raise HTTPException(status_code=502, detail=str(e))


# ── Book'd autonomous ad pipeline (orchestrator) ─────────────────────────

class BookdPipelineRunRequest(BaseModel):
    script: str
    hook_label: str
    aspects: Optional[list[str]] = None
    landing_url: Optional[str] = None
    daily_budget_cents: Optional[int] = None
    optimization_goal: Optional[str] = None
    call_to_action_type: Optional[str] = "LEARN_MORE"
    headline: Optional[str] = ""
    primary_message: Optional[str] = ""


@app.get("/admin/bookd/pipeline/status")
async def bookd_pipeline_status_endpoint(authorization: Optional[str] = Header(None)):
    """Observability for the autonomous Book'd ad pipeline — reports which
    env vars are set without leaking values."""
    validate_key(authorization)
    from services.book_d_ad_pipeline import status_summary
    return status_summary()


@app.post("/admin/bookd/pipeline/run")
async def bookd_pipeline_run_endpoint(
    request: BookdPipelineRunRequest,
    authorization: Optional[str] = Header(None),
):
    """Run the full Book'd autonomous ad pipeline for one script.

    Chains: HeyGen render (3 aspects, captioned) → Meta video uploads → Meta
    AdCreatives → Meta AdSet → 3 PAUSED Meta Ads → Approval digest artifact.

    All ads are created PAUSED. Operator un-pauses in Ads Manager after
    approving the digest email.

    Returns the full PipelineResult including ad_ids, creative_ids, etc.
    """
    validate_key(authorization)
    from services.book_d_ad_pipeline import run as run_pipeline
    aspects = tuple(request.aspects) if request.aspects else ("9:16", "1:1", "16:9")
    result = run_pipeline(
        script=request.script,
        hook_label=request.hook_label,
        aspects=aspects,
        landing_url=request.landing_url,
        daily_budget_cents=request.daily_budget_cents,
        optimization_goal=request.optimization_goal,
        call_to_action_type=request.call_to_action_type or "LEARN_MORE",
        headline=request.headline or "",
        primary_message=request.primary_message or "",
    )
    return result.to_dict()


# ── Approval Digest (weekly batch for client-facing approval) ────────────────

class DigestRejectRequest(BaseModel):
    reason: Optional[str] = None


def _digest_html_response(title: str, body_html: str, status_code: int = 200):
    """Render a tiny standalone HTML page for Miriam's button-click landing.
    No frameworks — works on every email client + mobile browser."""
    from fastapi.responses import HTMLResponse
    page = f"""<!DOCTYPE html><html><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html_module.escape(title)}</title>
<style>
  body{{font-family:Inter,system-ui,Arial,sans-serif;background:#f3f4f6;margin:0;padding:24px;color:#111827}}
  .card{{max-width:520px;margin:40px auto;background:#fff;border-radius:12px;padding:32px;box-shadow:0 1px 3px rgba(0,0,0,0.06)}}
  h1{{font-size:22px;margin:0 0 14px 0}}
  p{{font-size:15px;line-height:1.55;color:#374151}}
  .ok{{color:#16a34a}} .err{{color:#b91c1c}} .muted{{color:#6b7280;font-size:13px}}
  textarea{{width:100%;min-height:90px;padding:10px;border:1px solid #d1d5db;border-radius:6px;font-family:inherit;font-size:14px;box-sizing:border-box}}
  button{{background:#111827;color:#fff;border:0;padding:10px 18px;border-radius:6px;font-weight:600;font-size:14px;cursor:pointer;margin-top:10px}}
</style></head><body><div class="card">{body_html}</div></body></html>"""
    return HTMLResponse(content=page, status_code=status_code)


@app.get("/admin/digest/status")
async def digest_status_endpoint(authorization: Optional[str] = Header(None)):
    """Observability: which businesses have a configured digest recipient + the secret status."""
    validate_key(authorization)
    from services.approval_digest import status_summary
    return status_summary()


@app.get("/admin/shopify/status")
async def shopify_status_endpoint(authorization: Optional[str] = Header(None)):
    """Observability: which tenants have shop + admin token configured."""
    validate_key(authorization)
    from tools.shopify import shopify_status
    return shopify_status()


@app.get("/admin/klaviyo/status")
async def klaviyo_status_endpoint(authorization: Optional[str] = Header(None)):
    """Observability: which tenants have a Klaviyo API key configured."""
    validate_key(authorization)
    from tools.klaviyo import klaviyo_status
    return klaviyo_status()


@app.get("/admin/higgsfield/status")
async def higgsfield_status_endpoint(authorization: Optional[str] = Header(None)):
    """Observability: HF credentials + configured application paths + R2 status."""
    validate_key(authorization)
    from tools.higgsfield import higgsfield_status
    return higgsfield_status()


@app.get("/admin/heygen/status")
async def heygen_status_endpoint(authorization: Optional[str] = Header(None)):
    """Observability: HeyGen credentials + budget + R2 share with Higgsfield."""
    validate_key(authorization)
    from tools.heygen import heygen_status
    return heygen_status()


class HeygenRenderVariantsRequest(BaseModel):
    script: str
    avatar_id: str
    voice_id: str
    hook_label: Optional[str] = ""
    aspects: Optional[list[str]] = None
    captioned: bool = True
    background_color: Optional[str] = "#FFFFFF"


@app.post("/admin/heygen/render-variants")
async def heygen_render_variants_endpoint(
    request: HeygenRenderVariantsRequest,
    authorization: Optional[str] = Header(None),
):
    """Synchronous multi-aspect HeyGen render — submits 9:16/1:1/16:9 (or
    custom aspect list) in parallel, polls all to completion, returns
    captioned URLs per aspect.

    Used directly during testing and from the orchestrator (PR 24) for
    the autonomous Book'd ad pipeline. Costs HeyGen credits per aspect
    (typical 5-15 sec hook = ~$0.05-0.20 per aspect, ~$0.15-0.60 total
    across all 3 aspects).
    """
    validate_key(authorization)
    from services.heygen_renderer import render_ad_variants
    aspects = tuple(request.aspects) if request.aspects else ("9:16", "1:1", "16:9")
    return render_ad_variants(
        script=request.script,
        avatar_id=request.avatar_id,
        voice_id=request.voice_id,
        hook_label=request.hook_label or "untitled",
        aspects=aspects,
        captioned=request.captioned,
        background_color=request.background_color or "#FFFFFF",
    )


@app.post("/admin/digest/send")
async def digest_send_endpoint(
    business_key: str,
    dry_run: bool = False,
    authorization: Optional[str] = Header(None),
):
    """Manually trigger a digest send for one business_key. Useful for testing
    before the weekly cron fires."""
    validate_key(authorization)
    from services.approval_digest import build_and_send_digest
    return build_and_send_digest(business_key, dry_run=dry_run)


@app.get("/m/approve/{artifact_id}")
async def public_approve_endpoint(artifact_id: str, t: str):
    """Token-gated 1-click approve. Linked from digest email."""
    from services.approval_digest import verify_action_token
    from services.approval_queue import approve_artifact, get_artifact_record
    from services.dispatch import dispatch_artifact

    ok, reason = verify_action_token(t, artifact_id, "approve")
    if not ok:
        return _digest_html_response(
            "Link not valid",
            f'<h1 class="err">Link not valid</h1><p>{html_module.escape(reason)}.</p>'
            f'<p class="muted">If you think this is a mistake, reply to the digest email.</p>',
            status_code=400,
        )

    record = get_artifact_record(artifact_id)
    if not record:
        return _digest_html_response(
            "Post not found",
            '<h1 class="err">Post not found</h1>'
            '<p>This post may have already been actioned. Reply to the digest if you need help.</p>',
            status_code=404,
        )
    if record["status"] not in ("pending_approval", "escalated"):
        return _digest_html_response(
            "Already actioned",
            f'<h1>Already actioned</h1>'
            f'<p>This post is currently <strong>{html_module.escape(record["status"])}</strong>. '
            f'No further action needed.</p>',
        )

    approved = approve_artifact(artifact_id, reviewer="client_via_digest")
    if not approved:
        return _digest_html_response(
            "Could not approve",
            '<h1 class="err">Could not approve</h1>'
            '<p>Something went wrong. Reply to the digest email and we\'ll help.</p>',
            status_code=500,
        )

    # Reconstruct Artifact for dispatch
    import datetime as _dt
    artifact = Artifact(
        artifact_id=record["artifact_id"], agent_id=record["agent_id"],
        business_key=record["business_key"], artifact_type=record["artifact_type"],
        audience=record["audience"], intent=record["intent"],
        content=record["content"], subject=record.get("subject"),
        channel_candidates=record.get("channel_candidates") or [],
        confidence=float(record.get("confidence", 0.8)),
        risk_level=record["risk_level"],
        requires_human_approval=bool(record.get("requires_human_approval", True)),
        metadata=record.get("metadata") or {},
        created_at=record["created_at"] if isinstance(record["created_at"], _dt.datetime) else _dt.datetime.utcnow(),
        status="approved",
    )
    try:
        dispatch_artifact(artifact)
    except Exception as exc:
        logging.error("[digest] dispatch after public approval failed for %s: %s", artifact_id, exc)
        return _digest_html_response(
            "Approved — dispatch pending",
            '<h1 class="ok">✓ Approved</h1>'
            '<p>The post is approved but the publish step hit a snag. The team has been notified.</p>',
        )

    return _digest_html_response(
        "Approved",
        '<h1 class="ok">✓ Approved</h1>'
        '<p>This post is approved and scheduled to publish. Thank you!</p>'
        '<p class="muted">You can close this tab.</p>',
    )


@app.get("/m/edit/{artifact_id}")
async def public_edit_endpoint(artifact_id: str, t: str):
    """Token-gated edit landing. Phase 1 stub: show post content + ask client
    to reply to the digest email with desired changes. Full edit UI later."""
    from services.approval_digest import verify_action_token
    from services.approval_queue import get_artifact_record

    ok, reason = verify_action_token(t, artifact_id, "edit")
    if not ok:
        return _digest_html_response(
            "Link not valid",
            f'<h1 class="err">Link not valid</h1><p>{html_module.escape(reason)}.</p>',
            status_code=400,
        )
    record = get_artifact_record(artifact_id)
    if not record:
        return _digest_html_response(
            "Post not found",
            '<h1 class="err">Post not found</h1>',
            status_code=404,
        )
    subject = html_module.escape(record.get("subject") or "(untitled)")
    content = html_module.escape(record.get("content") or "")
    return _digest_html_response(
        "Edit this post",
        f'<h1>Edit: {subject}</h1>'
        f'<p class="muted">Reply to the digest email with the changes you want, '
        f'and the team will revise this post and re-send it for approval.</p>'
        f'<pre style="white-space:pre-wrap;background:#f9fafb;padding:12px;border-radius:6px;border:1px solid #f3f4f6;font-size:14px">{content}</pre>',
    )


@app.get("/m/reject/{artifact_id}")
async def public_reject_form_endpoint(artifact_id: str, t: str):
    """Token-gated reject form (GET). Shows a textarea for the client to enter
    a reason; submitting POSTs back with the same token."""
    from services.approval_digest import verify_action_token
    from services.approval_queue import get_artifact_record

    ok, reason = verify_action_token(t, artifact_id, "reject")
    if not ok:
        return _digest_html_response(
            "Link not valid",
            f'<h1 class="err">Link not valid</h1><p>{html_module.escape(reason)}.</p>',
            status_code=400,
        )
    record = get_artifact_record(artifact_id)
    if not record:
        return _digest_html_response(
            "Post not found",
            '<h1 class="err">Post not found</h1>',
            status_code=404,
        )

    subject = html_module.escape(record.get("subject") or "(untitled)")
    return _digest_html_response(
        "Reject this post",
        f'<h1>Reject: {subject}</h1>'
        f'<p>Tell us briefly why this post doesn\'t work — we\'ll send back a revised version next week.</p>'
        f'<form method="POST" action="/m/reject/{artifact_id}?t={html_module.escape(t)}">'
        f'<textarea name="reason" placeholder="What needs to change?"></textarea>'
        f'<button type="submit">Submit rejection</button>'
        f'</form>',
    )


@app.post("/m/reject/{artifact_id}")
async def public_reject_submit_endpoint(artifact_id: str, t: str, reason: str = Form("")):
    """Token-gated reject submission. Same token as the GET form."""
    from services.approval_digest import verify_action_token
    from services.approval_queue import reject_artifact, get_artifact_record

    ok, vreason = verify_action_token(t, artifact_id, "reject")
    if not ok:
        return _digest_html_response(
            "Link not valid",
            f'<h1 class="err">Link not valid</h1><p>{html_module.escape(vreason)}.</p>',
            status_code=400,
        )
    record = get_artifact_record(artifact_id)
    if not record:
        return _digest_html_response(
            "Post not found",
            '<h1 class="err">Post not found</h1>',
            status_code=404,
        )
    rejected = reject_artifact(artifact_id, reviewer="client_via_digest", reason=reason or "")
    if not rejected:
        return _digest_html_response(
            "Could not reject",
            '<h1 class="err">Could not reject</h1>'
            '<p>Something went wrong. Reply to the digest email for help.</p>',
            status_code=500,
        )
    return _digest_html_response(
        "Rejected",
        '<h1>✗ Rejected</h1>'
        '<p>Got it. The team will revise and send a new version in next week\'s digest.</p>'
        '<p class="muted">You can close this tab.</p>',
    )


# ===== Postal Agent OAuth (Phase 1) =====
# Per-account Google OAuth flow for the Postal Agent. See
# ~/cd-ops/plans/paperclip_postal_agent_2026-06-22.md for full design.
#
# Usage:
#   1. Open /oauth/google/start?account=<label>  (labels: avi, wd, salesdroid,
#      aipg, agentempire, bookd)
#   2. Google consent screen → user authorizes the Paperclip OAuth app
#   3. Google redirects to /oauth/google/callback → tokens stored encrypted
#      in postal_tokens table
@app.get("/oauth/google/start")
async def postal_oauth_start_endpoint(account: str = ""):
    return _postal_oauth_start(account)


@app.get("/oauth/google/callback")
async def postal_oauth_callback_endpoint(
    code: str = "",
    state: str = "",
    error: str = "",
):
    return _postal_oauth_callback(code or None, state or None, error or None)


# Postal Agent (Phase 4) status + manual trigger.
#   GET  /postal/status        — connected accounts + sync state (no secrets)
#   POST /postal/run           — run one sweep now (Bearer API key required)
@app.get("/postal/status")
async def postal_status_endpoint():
    from services.postal_oauth import list_connected_accounts
    from services.postal_writers import writes_enabled
    from services.database import fetch_all as _fetch_all

    accounts = list_connected_accounts()
    try:
        state_rows = _fetch_all(
            "SELECT account_label, last_history_id, last_synced_at, sync_count, last_error "
            "FROM postal_state ORDER BY account_label",
            (),
        )
        state = {
            r[0]: {
                "last_history_id": r[1],
                "last_synced_at": str(r[2]) if r[2] else None,
                "sync_count": r[3],
                "last_error": r[4],
            }
            for r in state_rows
        }
    except Exception as e:
        state = {"error": str(e)[:200]}

    return {
        "writes_enabled": writes_enabled(),
        "accounts": accounts,
        "sync_state": state,
    }


@app.post("/postal/run")
async def postal_run_endpoint(
    limit: int = 20,
    authorization: Optional[str] = Header(None),
):
    validate_key(authorization)
    from agents.postal.postal_agent import process_all_accounts
    return process_all_accounts(limit_per_account=limit)


# ===== Postal Agent — on-demand multi-inbox access (Option A) =====
# Lets AVO search / read / triage ANY connected inbox by account_label
# (avi, wd, salesdroid, aipg, agentempire, bookd) via the Paperclip MCP.
# All endpoints require the Bearer API key. Read + modify ops here are driven
# by an explicit human request, so they are NOT gated by POSTAL_WRITES_ENABLED
# (that flag guards only the autonomous sweep's writer fan-out).
def _postal_inbox_http_error(e: Exception) -> HTTPException:
    if isinstance(e, ValueError):
        return HTTPException(status_code=400, detail=str(e))
    if isinstance(e, RuntimeError):
        # gmail_multi raises RuntimeError when there's no active token for the account
        return HTTPException(status_code=404, detail=str(e))
    return HTTPException(status_code=502, detail=f"gmail error: {type(e).__name__}: {e}")


class InboxThreadRequest(BaseModel):
    account: str
    thread_id: str


class InboxLabelRequest(BaseModel):
    account: str
    thread_id: str
    label: str


@app.get("/postal/inbox/search")
async def postal_inbox_search(
    account: str,
    q: str,
    limit: int = 25,
    authorization: Optional[str] = Header(None),
):
    validate_key(authorization)
    from services import postal_inbox
    try:
        return {"account": account, "query": q, "threads": postal_inbox.search(account, q, limit)}
    except Exception as e:
        raise _postal_inbox_http_error(e)


@app.get("/postal/inbox/thread")
async def postal_inbox_thread(
    account: str,
    thread_id: str,
    authorization: Optional[str] = Header(None),
):
    validate_key(authorization)
    from services import postal_inbox
    try:
        return postal_inbox.read_thread(account, thread_id)
    except Exception as e:
        raise _postal_inbox_http_error(e)


@app.get("/postal/inbox/labels")
async def postal_inbox_labels(
    account: str,
    authorization: Optional[str] = Header(None),
):
    validate_key(authorization)
    from services import postal_inbox
    try:
        return {"account": account, "labels": postal_inbox.labels(account)}
    except Exception as e:
        raise _postal_inbox_http_error(e)


@app.post("/postal/inbox/label")
async def postal_inbox_label(
    req: InboxLabelRequest,
    authorization: Optional[str] = Header(None),
):
    validate_key(authorization)
    from services import postal_inbox
    try:
        return postal_inbox.apply_label(req.account, req.thread_id, req.label)
    except Exception as e:
        raise _postal_inbox_http_error(e)


@app.post("/postal/inbox/archive")
async def postal_inbox_archive(
    req: InboxThreadRequest,
    authorization: Optional[str] = Header(None),
):
    validate_key(authorization)
    from services import postal_inbox
    try:
        return postal_inbox.archive(req.account, req.thread_id)
    except Exception as e:
        raise _postal_inbox_http_error(e)


@app.post("/postal/inbox/mark_read")
async def postal_inbox_mark_read(
    req: InboxThreadRequest,
    authorization: Optional[str] = Header(None),
):
    validate_key(authorization)
    from services import postal_inbox
    try:
        return postal_inbox.mark_read(req.account, req.thread_id)
    except Exception as e:
        raise _postal_inbox_http_error(e)


# ===== Social / creative tools — Zernio drafts + image generation =====
# Lets AVO personas (every IM chat) draft social posts and generate images on
# demand, via the Paperclip backend that already holds ZERNIO_API_KEY +
# REPLICATE_API_TOKEN (Sofia uses them today). Bearer API key required.
#
# DRAFT + READ + GENERATE only. Live publish (tools.zernio.publish_to_zernio)
# is intentionally held back for a gated follow-up — same staging as the postal
# write tools — so nothing here posts to a live audience without the 4-gate
# check. Drafts land in Zernio for review; the human/gate promotes to publish.
def _social_http_error(e: Exception) -> HTTPException:
    from tools.zernio_lock import ZernioLockRefused
    if isinstance(e, ZernioLockRefused):
        # The approval gate refused the call; nothing was sent to Zernio.
        return HTTPException(status_code=403, detail=str(e))
    if isinstance(e, ValueError):
        return HTTPException(status_code=400, detail=str(e))
    return HTTPException(status_code=502, detail=f"social tool error: {type(e).__name__}: {e}")


class ZernioDraftRequest(BaseModel):
    content: str
    platforms: List[str]
    media_urls: Optional[List[str]] = None


class ZernioPublishRequest(BaseModel):
    """Live-publish request — REQUIRES gate_passed=True (4-gate check).

    The CMO autonomy loop runs the 4 gates (hero-metrics / voice / claims /
    mechanics) before content is allowed to leave the draft state. The persona
    bridge passes through that explicit pass — anything missing the flag is
    refused at the endpoint, defense-in-depth with the gate function itself.
    """
    content: str
    platforms: List[str]
    account_ids: Optional[List[str]] = None
    media_urls: Optional[List[str]] = None
    publish_now: bool = True
    scheduled_for: Optional[str] = None  # ISO 8601 if scheduling
    timezone: str = "America/Chicago"
    gate_passed: bool = False
    business_key: str = ""  # AvI/WD/AIPG/BAE/Book'd/PP for telemetry


class ImageGenerateRequest(BaseModel):
    """Image generation via the persona bridge.

    Routes through tools/fal_image.py (fal.ai Nano Banana family) — Iris's
    mastered stack, NOT Replicate FLUX. Per the CMO visual-generation
    overhaul (file 93). Two tiers per prompt-economy: Flash for prototype,
    Pro for hero/finals. Reference images are the fidelity/consistency lever.
    """
    prompt: str
    business_key: str = ""
    platform: str = "default"
    aspect_ratio: str = ""
    # Iris's consistency lever — passes references directly into Nano Banana.
    # `source_image_url` = single image-to-image source (fidelity).
    # `reference_image_urls` = brand reference library (Pro blends up to 14).
    source_image_url: Optional[str] = None
    reference_image_urls: Optional[List[str]] = None
    # Pro tier (Gemini 3 Pro Image) for hero/finals. Default = Flash (cheap).
    pro: bool = False


@app.post("/social/zernio/draft")
async def social_zernio_draft(
    req: ZernioDraftRequest,
    authorization: Optional[str] = Header(None),
):
    validate_key(authorization)
    from tools.zernio import create_zernio_draft
    try:
        return create_zernio_draft(
            content=req.content,
            platforms=req.platforms,
            media_urls=req.media_urls,
        )
    except Exception as e:
        raise _social_http_error(e)


@app.get("/social/zernio/profiles")
async def social_zernio_profiles(authorization: Optional[str] = Header(None)):
    validate_key(authorization)
    from tools.zernio import get_zernio_profiles
    try:
        return {"profiles": get_zernio_profiles()}
    except Exception as e:
        raise _social_http_error(e)


@app.post("/social/image/generate")
async def social_image_generate(
    req: ImageGenerateRequest,
    authorization: Optional[str] = Header(None),
):
    """Generate brand-on imagery via fal.ai Nano Banana (Iris's mastered stack).

    Per the CMO visual-generation overhaul (file 93): Nano Banana via fal.ai is
    Iris's primary image path. Flash for prototype, Pro for hero/finals. Reference
    images are the consistency lever — pass `source_image_url` for image-to-image
    fidelity and/or `reference_image_urls` for brand-library blending.

    Replicate FLUX is intentionally NOT used here — kept available via
    tools/image_gen.generate_image for legacy callers but not exposed to the
    persona bridge (Iris hasn't mastered it; output drifts off-brand).
    """
    validate_key(authorization)
    from tools.fal_image import generate_nano_banana_image, fal_image_ready
    if not fal_image_ready():
        raise HTTPException(
            status_code=503,
            detail="FAL_KEY not configured on this service. Set it in Doppler (paperclip/prd).",
        )
    try:
        result = generate_nano_banana_image(
            prompt=req.prompt,
            business_key=req.business_key,
            platform=req.platform,
            aspect_ratio=req.aspect_ratio,
            source_image_url=req.source_image_url,
            reference_image_urls=req.reference_image_urls,
            pro=req.pro,
        )
        # fal_image returns a dict on success or an error string on failure.
        if isinstance(result, str):
            raise HTTPException(status_code=502, detail=f"fal.ai error: {result}")
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise _social_http_error(e)


@app.post("/social/zernio/publish")
async def social_zernio_publish(
    req: ZernioPublishRequest,
    authorization: Optional[str] = Header(None),
):
    """Live-publish a post to Zernio (15-platform poster). Hard-gated.

    Per the CMO operating system + file 81 blueprint: publish requires the
    4-gate check (hero-metrics / voice / claims / mechanics) to have passed
    BEFORE this endpoint fires. The persona signals that pass via
    `gate_passed=true`; we refuse anything without it.

    The persona prompt (see avo-slack/personas/*) instructs every IM seat to
    run the gates before flipping gate_passed. CMO Daily inspects what
    actually shipped, so any abuse is observable post-hoc.
    """
    validate_key(authorization)
    if not req.gate_passed:
        raise HTTPException(
            status_code=403,
            detail=(
                "publish refused: gate_passed=false. Run the 4-gate check "
                "(hero-metrics / voice / claims / mechanics) per the CMO "
                "operating system, then re-call with gate_passed=true. "
                "Drafts can be created freely via /social/zernio/draft."
            ),
        )
    from tools.zernio import publish_to_zernio
    try:
        result = publish_to_zernio(
            content=req.content,
            platforms=req.platforms,
            account_ids=req.account_ids,
            scheduled_for=req.scheduled_for,
            media_urls=req.media_urls,
            publish_now=req.publish_now and not req.scheduled_for,
            timezone=req.timezone,
        )
        logging.info(
            "[Zernio] PUBLISHED via persona bridge: brand=%s platforms=%s id=%s",
            req.business_key or "unspecified",
            req.platforms,
            (result or {}).get("_id", "?"),
        )
        return result
    except Exception as e:
        raise _social_http_error(e)


@app.post("/social/zernio/schedule")
async def social_zernio_schedule(
    req: ZernioPublishRequest,
    authorization: Optional[str] = Header(None),
):
    """Schedule a Zernio post for a specific future time. Hard-gated identically
    to /publish — the 4-gate check applies whether the post fires now or at
    9 AM Friday. `scheduled_for` (ISO 8601) is required; `publish_now` is
    forced false."""
    validate_key(authorization)
    if not req.gate_passed:
        raise HTTPException(
            status_code=403,
            detail="schedule refused: gate_passed=false. Same 4-gate requirement as /publish.",
        )
    if not req.scheduled_for:
        raise HTTPException(
            status_code=400,
            detail="scheduled_for (ISO 8601) is required for /schedule. Use /publish for now-posting.",
        )
    from tools.zernio import publish_to_zernio
    try:
        result = publish_to_zernio(
            content=req.content,
            platforms=req.platforms,
            account_ids=req.account_ids,
            scheduled_for=req.scheduled_for,
            media_urls=req.media_urls,
            publish_now=False,
            timezone=req.timezone,
        )
        logging.info(
            "[Zernio] SCHEDULED via persona bridge: brand=%s platforms=%s when=%s id=%s",
            req.business_key or "unspecified",
            req.platforms,
            req.scheduled_for,
            (result or {}).get("_id", "?"),
        )
        return result
    except Exception as e:
        raise _social_http_error(e)


@app.get("/social/zernio/brand-channels")
async def social_zernio_brand_channels(authorization: Optional[str] = Header(None)):
    """Per-brand channel inventory — surfaces which platforms are connected
    for each Zernio profile so personas (and the CMO morning brief) know
    where they CAN publish before drafting. Closes the "confirm per-brand
    channels" item from the CMO KEYSTONE flag (cmo_state.md 2026-06-29)."""
    validate_key(authorization)
    from tools.zernio import get_zernio_profiles, list_zernio_accounts
    try:
        profiles = get_zernio_profiles()
        inventory: List[Dict[str, Any]] = []
        for p in profiles:
            try:
                accounts = list_zernio_accounts(p.get("_id"))
                inventory.append({
                    "profile_id": p.get("_id"),
                    "profile_name": p.get("name", ""),
                    "platforms": sorted({a.get("platform", "?") for a in accounts}),
                    "account_count": len(accounts),
                })
            except Exception as inner:
                inventory.append({
                    "profile_id": p.get("_id"),
                    "profile_name": p.get("name", ""),
                    "platforms": [],
                    "account_count": 0,
                    "error": str(inner),
                })
        return {"brands": inventory, "total_profiles": len(profiles)}
    except Exception as e:
        raise _social_http_error(e)


# ===== Smartlead WD webhook receiver =====
# Smartlead → POST events to /webhooks/smartlead/wd/{secret} → handler
# suppresses matching contact in Twenty WD (lead_unsubscribed) or logs replies.
# Auth: URL-path secret (Smartlead doesn't support HMAC); secret matches
# SMARTLEAD_WD_WEBHOOK_PATH_SECRET in Doppler. Handler fails closed if missing.
# See services/smartlead_webhook_handler.py.
@app.post("/webhooks/smartlead/wd/{secret}")
async def smartlead_wd_webhook(secret: str, request: Request):
    return await _smartlead_wd_handle_webhook(request, secret)


# ===== RFC 8058 one-click unsubscribe endpoint =====
# COMPLIANCE-CRITICAL. Google/Yahoo bulk-sender rules (Feb 2024) require a
# working one-click unsubscribe. The cold-email footer carries a per-recipient
# link `<PUBLIC_UNSUB_BASE_URL>/u/<token>` where <token> is an HMAC-signed
# (email, brand) pair (services/unsubscribe.py). This endpoint verifies the
# signature and records the opt-out into the suppression source
# (services/suppression.py), so the NEXT load-leads drops that address before
# enrollment. Handles BOTH:
#   POST /u/{token}  -> RFC 8058 one-click (List-Unsubscribe-Post) — returns 200
#   GET  /u/{token}  -> human click in the email — returns a confirmation page
# FAIL-CLOSED: an unverifiable/forged token is refused (never suppresses the
# wrong address, never falsely confirms).
@app.api_route("/u/{token}", methods=["GET", "POST"])
async def one_click_unsubscribe(token: str, request: Request):
    from services.unsubscribe import parse_token
    from services import suppression

    parsed = parse_token(token)
    if not parsed:
        # Bad/forged/expired token — refuse. 400 so no client treats it as done.
        if request.method == "POST":
            return PlainTextResponse("invalid unsubscribe token", status_code=400)
        return HTMLResponse(
            "<h1>Unsubscribe link invalid</h1><p>This link could not be "
            "verified. Please reply to the email with the word STOP and you "
            "will be removed.</p>",
            status_code=400,
        )
    email, brand = parsed
    status = suppression.record_unsubscribe(email, brand, reason="one_click_unsub")
    logger.info("one-click unsubscribe brand=%s email=%s -> %s", brand, email, status)

    if request.method == "POST":
        # RFC 8058 one-click: minimal 200, no body required.
        return PlainTextResponse("unsubscribed", status_code=200)
    return HTMLResponse(
        "<h1>You're unsubscribed</h1><p>You will not receive further emails "
        "from us. It may take a short time for in-flight messages to stop.</p>",
        status_code=200,
    )


# ===== GHL Voice AI receptionist → Twenty bridge =====
# Per file 77 (AI Receptionists — AvI, WD, Book'd). The 3 receptionist
# agents in the AIPG GHL location POST captured-call data here when a call
# qualifies + books; this routes to the right Twenty workspace.
#
# Auth: URL-path secret (GHL workflows can embed it in the destination URL).
#       Optional HMAC body verification via X-Webhook-Signature if
#       GHL_VOICE_AI_WEBHOOK_HMAC_SECRET is set.
#
# Set BEFORE the receptionist UI build:
#   GHL_VOICE_AI_WEBHOOK_PATH_SECRET (required, used in the workflow URL)
#   GHL_VOICE_AI_WEBHOOK_HMAC_SECRET (optional, for HMAC defense-in-depth)
@app.post("/webhooks/ghl/voice-ai/{secret}")
async def ghl_voice_ai_receptionist_webhook(
    secret: str,
    request: Request,
    x_webhook_signature: Optional[str] = Header(None, alias="X-Webhook-Signature"),
):
    expected_path_secret = (os.environ.get("GHL_VOICE_AI_WEBHOOK_PATH_SECRET") or "").strip()
    if not expected_path_secret or not hmac.compare_digest(secret, expected_path_secret):
        raise HTTPException(status_code=401, detail="bad path secret")

    body = await request.body()

    from services.ghl_voice_ai_bridge import verify_signature, handle_webhook
    hmac_secret = (os.environ.get("GHL_VOICE_AI_WEBHOOK_HMAC_SECRET") or "").strip()
    if hmac_secret and not verify_signature(hmac_secret, body, x_webhook_signature or ""):
        raise HTTPException(status_code=401, detail="bad HMAC signature")

    try:
        payload = json.loads(body) if body else {}
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid JSON payload")

    summary = await asyncio.to_thread(handle_webhook, payload)
    logging.info("[ghl-voice-bridge] webhook summary: %s", summary)
    return summary


# ===== avo-telemetry GitHub flag-router webhook =====
# Trigger: salesdroid/avo-telemetry pushes a commit to main → GitHub fires this.
# Auth: URL-path secret (must match TELEMETRY_GITHUB_WEBHOOK_PATH_SECRET) AND
# HMAC-SHA256 over the raw body (X-Hub-Signature-256 using TELEMETRY_GITHUB_WEBHOOK_HMAC_SECRET).
# Both must validate or we return 401 — defense in depth against a leaked URL.
# Handler: services/flag_router.handle_github_push → parses 🏁 FLAG FOR: blocks
# from any modified .md, resolves target via seats.yaml, posts to Slack.
# Idempotent via routed_flags(source_file, posted_ts, target_raw) UNIQUE.
@app.post("/webhooks/github/avo-telemetry/{secret}")
async def avo_telemetry_github_webhook(
    secret: str,
    request: Request,
    x_hub_signature_256: Optional[str] = Header(None, alias="X-Hub-Signature-256"),
    x_github_event: Optional[str] = Header(None, alias="X-Github-Event"),
):
    expected_path_secret = (os.environ.get("TELEMETRY_GITHUB_WEBHOOK_PATH_SECRET") or "").strip()
    if not expected_path_secret or not hmac.compare_digest(secret, expected_path_secret):
        raise HTTPException(status_code=401, detail="bad path secret")

    body = await request.body()
    hmac_secret = (os.environ.get("TELEMETRY_GITHUB_WEBHOOK_HMAC_SECRET") or "").strip()
    if not _flag_router_verify_sig(hmac_secret, body, x_hub_signature_256 or ""):
        raise HTTPException(status_code=401, detail="bad HMAC signature")

    # GitHub sends `ping` once on registration — ACK and exit.
    if x_github_event == "ping":
        return {"status": "pong"}
    if x_github_event != "push":
        return {"status": "ignored", "event": x_github_event}

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid JSON payload")

    # Only route pushes that landed on the default branch (main).
    if payload.get("ref") and payload["ref"] != "refs/heads/main":
        return {"status": "skip", "reason": f"non-main ref {payload['ref']}"}

    summary = await asyncio.to_thread(_flag_router_handle_push, payload)
    logging.info("[flag_router] webhook summary: %s", summary)
    return summary


@app.post("/admin/flag-route-now")
async def admin_flag_route_now(
    files: Optional[str] = None,
    sha: str = "main",
    seed_only: bool = False,
    authorization: Optional[str] = Header(None),
):
    """Manually trigger the flag router without going through GitHub.

    Useful for acceptance testing, backfilling missed pushes, or debugging
    parser/resolver changes. Comma-separated `files` (default: all .md in repo
    root, fetched live). `sha` is the avo-telemetry ref to read from.

    `seed_only=true`: backfill mode — record dedupe rows but skip Slack
    posting. Run this once at first deploy so 27 historical flags don't all
    blast Slack at once; after that, only genuinely new flags get routed.

    Example:
      curl -X POST 'https://.../admin/flag-route-now?seed_only=true' \
           -H 'Authorization: Bearer <key>'
    """
    validate_key(authorization)
    from services.flag_router import route_files
    if files:
        touched = [f.strip() for f in files.split(",") if f.strip()]
    else:
        # Default to the 9 owned files we track today (cheap; ~9 GET requests).
        touched = [
            "revenue_state.md", "client_situations.md", "content_pipeline.md",
            "brand_rules.md", "sales_pipeline.md", "client_campaigns.md",
            "cmo_state.md", "infrastructure_state.md", "strategic_calls.md",
        ]
    summary = await asyncio.to_thread(route_files, touched, sha, seed_only)
    return summary


@app.get("/admin/roi-report")
async def admin_roi_report(
    days: int = 30,
    authorization: Optional[str] = Header(None),
):
    """Per-agent ROI: LLM spend vs revenue attributed to that agent.

    R1 scaffold. Spend side is wired (reads agent_run_costs). Revenue side
    reads from agent_revenue — a new table where conversions land per agent
    per business per dollar (manual entry today, automated wire-up via Twenty
    / GHL webhooks in a future PR). Endpoint returns the join with NULL
    revenue for unwired agents so it's obvious which agents need conversion
    plumbing next.

    Sort key is spend desc. The agents that cost the most are the ones whose
    revenue side needs wiring first; cheap agents that already convert are
    fine even without the join.
    """
    validate_key(authorization)
    from services.database import fetch_all, execute_query
    execute_query(
        """
        CREATE TABLE IF NOT EXISTS agent_revenue (
            id              SERIAL PRIMARY KEY,
            agent_name      TEXT NOT NULL,
            river           TEXT NOT NULL DEFAULT '',
            business_key    TEXT NOT NULL DEFAULT '',
            deal_amount_usd REAL NOT NULL,
            deal_currency   TEXT NOT NULL DEFAULT 'USD',
            note            TEXT,
            attributed_at   DATE NOT NULL,
            recorded_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    rows = fetch_all(
        """
        WITH spend AS (
            SELECT agent_name,
                   river,
                   COUNT(*)                  AS runs,
                   SUM(input_tokens)         AS in_tok,
                   SUM(output_tokens)        AS out_tok,
                   ROUND(SUM(cost_usd)::numeric, 4) AS spend_usd
            FROM agent_run_costs
            WHERE created_at >= NOW() - (%s::int * INTERVAL '1 day')
            GROUP BY agent_name, river
        ),
        revenue AS (
            SELECT agent_name,
                   river,
                   COUNT(*)                       AS deals,
                   ROUND(SUM(deal_amount_usd)::numeric, 2) AS revenue_usd
            FROM agent_revenue
            WHERE attributed_at >= CURRENT_DATE - %s::int
            GROUP BY agent_name, river
        )
        SELECT s.agent_name,
               s.river,
               s.runs,
               s.in_tok,
               s.out_tok,
               s.spend_usd,
               COALESCE(r.deals, 0)         AS deals,
               COALESCE(r.revenue_usd, 0)   AS revenue_usd,
               CASE WHEN s.spend_usd > 0
                    THEN ROUND((COALESCE(r.revenue_usd, 0) / s.spend_usd)::numeric, 1)
                    ELSE NULL END           AS roi_x
        FROM spend s
        LEFT JOIN revenue r
          ON r.agent_name = s.agent_name AND r.river = s.river
        ORDER BY s.spend_usd DESC NULLS LAST
        """,
        (days, days),
    )
    by_agent = [
        {
            "agent_name":  r[0],
            "river":       r[1],
            "runs":        int(r[2] or 0),
            "in_tok":      int(r[3] or 0),
            "out_tok":     int(r[4] or 0),
            "spend_usd":   float(r[5] or 0),
            "deals":       int(r[6] or 0),
            "revenue_usd": float(r[7] or 0),
            "roi_x":       float(r[8]) if r[8] is not None else None,
        }
        for r in rows
    ]
    totals = {
        "agents":      len(by_agent),
        "runs":        sum(x["runs"]        for x in by_agent),
        "spend_usd":   round(sum(x["spend_usd"]   for x in by_agent), 4),
        "deals":       sum(x["deals"]       for x in by_agent),
        "revenue_usd": round(sum(x["revenue_usd"] for x in by_agent), 2),
        "roi_x":       (round(sum(x["revenue_usd"] for x in by_agent)
                              / sum(x["spend_usd"] for x in by_agent), 1)
                        if sum(x["spend_usd"] for x in by_agent) > 0 else None),
    }
    unwired = [x["agent_name"] for x in by_agent if x["revenue_usd"] == 0]
    return {
        "window_days": days,
        "totals":      totals,
        "by_agent":    by_agent,
        "agents_needing_revenue_wiring": unwired,
    }


@app.post("/admin/agent-revenue/record")
async def admin_agent_revenue_record(
    agent_name: str,
    deal_amount_usd: float,
    attributed_at: str,   # YYYY-MM-DD
    river: str = "",
    business_key: str = "",
    note: Optional[str] = None,
    authorization: Optional[str] = Header(None),
):
    """Manually record a deal-closed against an agent for ROI tracking.

    Use this until automated webhook wiring lands. Example:
      curl -X POST '.../admin/agent-revenue/record?agent_name=tyler&deal_amount_usd=482&attributed_at=2026-06-26&river=aiphoneguy'
    """
    validate_key(authorization)
    from services.database import execute_query
    execute_query(
        """
        CREATE TABLE IF NOT EXISTS agent_revenue (
            id              SERIAL PRIMARY KEY,
            agent_name      TEXT NOT NULL,
            river           TEXT NOT NULL DEFAULT '',
            business_key    TEXT NOT NULL DEFAULT '',
            deal_amount_usd REAL NOT NULL,
            deal_currency   TEXT NOT NULL DEFAULT 'USD',
            note            TEXT,
            attributed_at   DATE NOT NULL,
            recorded_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    execute_query(
        """
        INSERT INTO agent_revenue
            (agent_name, river, business_key, deal_amount_usd, note, attributed_at)
        VALUES (%s, %s, %s, %s, %s, %s::date)
        """,
        (agent_name, river, business_key, deal_amount_usd, note, attributed_at),
    )
    return {"status": "recorded", "agent_name": agent_name, "deal_amount_usd": deal_amount_usd}


@app.post("/admin/flag-respond-now")
async def admin_flag_respond_now(
    seat: str,
    file: str,
    posted_ts: str,
    authorization: Optional[str] = Header(None),
):
    """Manually trigger the Flag Responder on one specific historical flag.

    Used for acceptance testing — points the responder at a known flag (e.g.
    the AIPG Missed-Call Playbook flag) and produces a draft Slack thread
    reply on the original notification message. The (seat, file, posted_ts)
    triple must already be in routed_flags (the responder uses slack_ts from
    that row to thread under).

    Example:
      curl -X POST 'https://.../admin/flag-respond-now?seat=Build%20%26%20Tech&file=brand_rules.md&posted_ts=2026-06-26T01:43:00Z'
    """
    validate_key(authorization)
    from services.flag_router import (
        Seat, load_seats, fetch_telemetry_file, parse_flags, resolve_seat,
    )
    from services.flag_responder import respond_to_flag
    from services.database import fetch_all

    # Find the routed_flags row to pull slack_ts (so we can reply threaded).
    rows = fetch_all(
        "SELECT source_sha FROM routed_flags WHERE source_file=%s AND posted_ts=%s LIMIT 1",
        (file, posted_ts),
    )
    if not rows:
        raise HTTPException(404, f"no routed_flags row for {file}@{posted_ts}")
    src_sha = rows[0][0] or "main"

    seats = load_seats()
    seat_obj = next((s for s in seats if s.canonical_name == seat), None)
    if seat_obj is None:
        raise HTTPException(400, f"unknown seat {seat!r}")

    # Re-parse the file at its head sha to reconstruct the FlagBlock.
    content = fetch_telemetry_file(file, src_sha)
    if not content:
        raise HTTPException(404, f"file {file} empty/missing at {src_sha}")
    flags = parse_flags(content, source_file=file, source_sha=src_sha)
    flag = next((f for f in flags if f.posted_ts == posted_ts), None)
    if flag is None:
        raise HTTPException(404, f"no live flag in {file} with posted={posted_ts}")

    # Find the parent Slack ts via Slack search-by-text would be brittle;
    # instead we re-post the parent flag notification and thread under it.
    from services.flag_router import post_to_slack
    ok, ch_id, parent_ts = await asyncio.to_thread(post_to_slack, seat_obj, flag)
    if not ok or not ch_id or not parent_ts:
        raise HTTPException(502, "failed to post parent Slack message")

    resp = await asyncio.to_thread(respond_to_flag, seat_obj, flag, ch_id, parent_ts)
    return {"parent_post": {"channel": ch_id, "ts": parent_ts}, "responder": resp}


@app.post("/concierge/zernio")
async def concierge_zernio(request: Request):
    """Zernio inbox message.received webhook -> Concierge brain (deliverable 152).
    Auth: X-Zernio-Secret (env CONCIERGE_ZERNIO_WEBHOOK_SECRET)."""
    if not _webhook_secret_ok(request, "/concierge/zernio"):
        return _webhook_refused("/concierge/zernio")
    payload = await _webhook_json(request)
    if payload is None:
        return JSONResponse(status_code=400, content={"status": "bad_request"})
    from services.concierge import handle_zernio
    try:
        return handle_zernio(payload or {})
    except Exception as e:
        logging.exception("concierge zernio webhook failed")
        return {"ok": False, "error": str(e)[:200]}


@app.post("/concierge/chatwoot")
async def concierge_chatwoot(request: Request):
    """Agent Bot webhook for the Concierge (deliverable 152). Shadow-mode default.
    Auth: X-Concierge-Secret (env CONCIERGE_CHATWOOT_WEBHOOK_SECRET)."""
    if not _webhook_secret_ok(request, "/concierge/chatwoot"):
        return _webhook_refused("/concierge/chatwoot")
    payload = await _webhook_json(request)
    if payload is None:
        return JSONResponse(status_code=400, content={"status": "bad_request"})
    from services.concierge import handle_webhook
    try:
        return handle_webhook(payload or {})
    except Exception as e:
        logging.exception("concierge webhook failed")
        return {"ok": False, "error": str(e)[:200]}


@app.post("/lead/capture")
async def lead_capture_endpoint(payload: Optional[Dict[str, Any]] = Body(default=None)):
    """Fallback lead capture for brand sites when their CRM write fails (152)."""
    from services.lead_capture import capture
    try:
        return capture(payload or {})
    except Exception as e:
        logging.exception("lead capture failed")
        return {"ok": False, "error": str(e)[:200]}


@app.post("/lead/ingest")
async def lead_ingest_endpoint(payload: Optional[Dict[str, Any]] = Body(default=None)):
    """The lead SYSTEM OF RECORD (funnel standard items 5, 6). A brand site POSTs
    EVERY lead here (not just on CRM failure): the lead is durably stored FIRST,
    idempotently, then pushed to GHL with retry, then a human is ALWAYS alerted.
    Returns ok=False (fail closed) unless the lead was stored AND a human was told,
    so the caller degrades its success message / returns 502 accordingly. Body:
    {brand, name, phone, email, trade, message, source, synthetic?, idempotency_key?}."""
    from services.lead_store import ingest_lead
    try:
        return await asyncio.to_thread(ingest_lead, payload or {})
    except Exception as e:
        logging.exception("lead ingest failed")
        return {"ok": False, "stored": False, "error": str(e)[:200]}
