"""services/sonar_inbox.py -- autonomous Sonar engagement-inbox monitor.

Hourly Railway cron, NO human prompt. COST-SCALED BY DESIGN: a lightweight poll (no
LLM) pulls NEW comments + mentions + ad-post comments across our owned accounts via the
Zernio REST inbox API, dedups against a durable Postgres ledger, and EXITS if nothing is
new (near-zero cost). ONLY on a new item does it invoke Sonar's classifier (the LLM
step) to triage, draft a gate-checked reply, route leads to CRO, and escalate
complaints/ambiguous to Michael. So spend scales with real engagement, not the clock.

DMs are OUT OF SCOPE: Zernio's DM API returns PLATFORM_NOT_SUPPORTED for IG/FB/LinkedIn
(where our DM traffic is). Those route through Meta / the Concierge -- a separate track.

Sonar owns services/sonar_classifier.classify(item). Until it exists, every new item
FAILS CLOSED to a human escalation (surfaced to Michael, never auto-replied). Owned
accounts only; Book'd/Ryan + Paper & Purpose are excluded. Every external effect is a
module seam so tests never touch Postgres, Zernio, or email.
"""
from __future__ import annotations

import hashlib
import logging
import os
from typing import Any, Dict, List, Set

from services.database import execute_query, fetch_all

logger = logging.getLogger(__name__)

_EXCLUDE = ("bookd", "book'd", "ryan", "velazquez", "paper", "purpose")  # Book'd/Ryan + P&P are not Sonar's
_SOURCES = (
    ("comment",    "/inbox/comments", {"limit": 100}),
    ("ad_comment", "/inbox/comments", {"limit": 100, "filter": "metaads"}),
    ("mention",    "/inbox/mentions", {"limit": 100}),
)

_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS sonar_handled (
    item_id    TEXT PRIMARY KEY,
    kind       TEXT,
    account    TEXT,
    platform   TEXT,
    handled_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


def _pull(endpoint: str, params: dict) -> List[dict]:
    """Read only, through the approval gate's lock (tools/zernio_lock.py)."""
    if not (os.getenv("ZERNIO_API_KEY") or "").strip():
        logger.error("[sonar] ZERNIO_API_KEY missing")
        return []
    from tools import zernio_lock
    try:
        data = zernio_lock.get(endpoint, params=params, timeout=25)
    except Exception as e:
        logger.warning("[sonar] %s pull failed: %s", endpoint, e)
        return []
    return (data or {}).get("data", []) or []


def _excluded(account: str) -> bool:
    a = (account or "").lower()
    return any(x in a for x in _EXCLUDE)


class _AllHandled(frozenset):
    """Sentinel: every id reads as already-handled, so a sweep processes nothing."""
    def __contains__(self, _):
        return True


def handled_ids() -> Set[str]:
    """Durable dedup ledger (Postgres, NOT a JSONL: Railway's FS is ephemeral, so a
    file ledger would be wiped on redeploy and the monitor would re-process/re-reply).
    Fail CLOSED: if the ledger cannot be read we cannot prove an item is new, so return
    the all-handled sentinel (do nothing this sweep) rather than risk a re-reply."""
    try:
        execute_query(_LEDGER_DDL)
        return {row[0] for row in fetch_all("SELECT item_id FROM sonar_handled")}
    except Exception as e:
        logger.error("[sonar] ledger read failed -- skipping this sweep: %s", e)
        return _AllHandled()


def _mark_handled(item: dict) -> None:
    execute_query(
        "INSERT INTO sonar_handled (item_id, kind, account, platform) VALUES (%s,%s,%s,%s) "
        "ON CONFLICT (item_id) DO NOTHING",
        (item["id"], item["kind"], item.get("account"), item.get("platform")))


def pull_new(handled: Set[str]) -> List[Dict[str, Any]]:
    """NEW items across owned accounts (excludes Book'd/P&P + already-handled). No LLM."""
    out, seen = [], set()
    for kind, ep, params in _SOURCES:
        for it in _pull(ep, params):
            iid = it.get("id")
            if not iid or iid in handled or iid in seen:
                continue
            if _excluded(it.get("accountUsername")):
                continue
            seen.add(iid)
            out.append({"id": iid, "kind": kind, "account": it.get("accountUsername"),
                        # account_id is the ONLY reply id the Zernio inbox payload
                        # actually carries (verified live 2026-08-05: records expose
                        # accountId + a composite `id`, no separate post_id/media_id).
                        # It's the missing piece the classifier's auto-send path needs.
                        "account_id": it.get("accountId"),
                        # A comment reply needs the post and comment ids. When the
                        # record lacks them no reply draft is written (step 2).
                        "post_id": it.get("postId"), "comment_id": it.get("commentId"),
                        "platform": it.get("platform"),
                        "text": (it.get("content") or it.get("text") or "")[:1000],
                        "url": it.get("permalink") or it.get("url") or "",
                        "ts": it.get("createdTime") or it.get("updatedTime") or ""})
    return out


def _classify(item: dict) -> dict:
    """Sonar-owned classifier. Absent or raising -> FAIL CLOSED to human escalation."""
    try:
        from services.sonar_classifier import classify  # Sonar writes this
    except ImportError:
        return {"tier": "escalate", "reason": "classifier not yet installed (fail-closed)"}
    try:
        return classify(item) or {"tier": "escalate", "reason": "empty classification"}
    except Exception as e:
        logger.exception("[sonar] classifier raised; escalating")
        return {"tier": "escalate", "reason": f"classifier error: {e}"}


def _file_escalations(items: List[dict]) -> bool:
    """File escalations for the CEO Brief (services.brief_items) instead of emailing
    Michael per sweep. The Brief lists them under "Needs you today" with the link and
    the classifier's gate-passed suggested reply when there is one. Returns True when
    at least one NEW item was filed (dedup is by Zernio item id)."""
    if not items:
        return False
    from services import brief_items
    filed = 0
    for i in items:
        draft = (i.get("draft") or "").strip()
        title = (f"{i.get('kind')} @{i.get('account')} ({i.get('platform')}): "
                 f"{(i.get('text') or '')[:160]}")
        detail = f"suggested reply: {draft[:280]}" if draft else (i.get("reason") or "")
        iid = i.get("id") or i.get("url") or hashlib.sha1(
            f"{i.get('account')}|{i.get('text')}".encode()).hexdigest()[:16]
        if brief_items.add("sonar", title, fingerprint=f"sonar:{iid}",
                           brand=i.get("account"), detail=detail or None, url=i.get("url")):
            filed += 1
    return filed > 0


def _draft_comment_reply(item: dict, draft: Any) -> bool:
    """Write one comment reply draft as an approval-gate packet. True if written."""
    draft = (draft or "").strip() if isinstance(draft, str) else ""
    if item.get("kind") != "comment" or not draft or not item.get("post_id") \
            or not item.get("comment_id") or not item.get("account_id"):
        return False
    import re
    from datetime import datetime, timezone
    from services.social_gate_store import week_of, write_packet
    safe = lambda v: re.sub(r"[^A-Za-z0-9_-]", "-", str(v or ""))[:60]  # noqa: E731
    now = datetime.now(timezone.utc)
    try:
        write_packet({
            "item_id": f"comment-{safe(item['post_id'])}-{safe(item['comment_id'])}",
            "road": "reply", "brand": safe(item.get("account")) or "unknown",
            "brand_display": str(item.get("account") or ""), "week": week_of(now.date()),
            "reply": {"kind": "comment", "platform": str(item.get("platform") or ""),
                      "account_id": str(item["account_id"]), "thread_id": str(item["post_id"]),
                      "comment_id": str(item["comment_id"]),
                      "in_reply_to": str(item["comment_id"]),
                      "inbound_text": item.get("text") or "", "message": draft,
                      "created_at": now.isoformat(timespec="seconds")}})
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("[sonar] comment reply draft not written: %s", type(e).__name__)
        return False


def run_sweep(*, commit: bool = True) -> Dict[str, Any]:
    """One cost-scaled sweep. Pull -> (exit if none) -> classify each -> act -> mark
    handled -> escalate leftovers to Michael. Returns a receipt for sonar_state logging.

    Every successful sweep (including the cheap no-new-items exit, which writes
    nothing else) records a heartbeat the AVO Watchdog ages -- the only signal that
    distinguishes "quiet inbox" from "this cron died / raises every run"."""
    receipt = _run_sweep(commit=commit)
    if receipt.get("ok"):
        try:
            from services.watchdog import record_heartbeat
            record_heartbeat("sonar_inbox")
        except Exception:
            logger.warning("[sonar] heartbeat write failed (sweep itself succeeded)")
    return receipt


def _run_sweep(*, commit: bool = True) -> Dict[str, Any]:
    handled = handled_ids()
    new_items = pull_new(handled)
    if not new_items:
        return {"ok": True, "new": 0, "note": "nothing new (cheap exit, no LLM)"}

    # SEED on first run: an empty ledger means the whole historical backlog reads as
    # "new". Do NOT classify/escalate a backlog blast -- mark it handled silently, so
    # only genuinely-new items (arriving after this) ever reach a human.
    if commit and not handled:
        for it in new_items:
            _mark_handled(it)
        logger.info("[sonar] seeded %d backlog items (no escalation)", len(new_items))
        return {"ok": True, "seeded": len(new_items),
                "note": "seeded existing backlog; escalations begin next sweep"}

    escalations, leads, autos = [], 0, 0
    for it in new_items:
        res = _classify(it)
        tier = (res or {}).get("tier", "escalate")
        it["tier"] = tier
        if tier == "lead":
            leads += 1                      # Sonar's classifier owns the CRO route + reply draft
        elif tier == "auto":
            # APPROVAL GATE, step 2: an "auto" reply is a draft for Michael on the
            # approval page, never a send. No draft can be written -> escalate.
            if commit and _draft_comment_reply(it, (res or {}).get("draft")):
                autos += 1
            else:
                escalations.append(it)
        else:
            escalations.append(it)          # escalate / complaint / ambiguous -> a human
        if commit:
            _mark_handled(it)               # NEVER re-process, whatever the outcome

    filed = _file_escalations(escalations) if (escalations and commit) else False
    receipt = {"ok": True, "new": len(new_items), "leads": leads, "auto": autos,
               "escalations": len(escalations), "escalation_filed": filed,
               "accounts": sorted({i.get("account") for i in new_items if i.get("account")})}
    logger.info("[sonar] sweep receipt: %s", receipt)
    return receipt
