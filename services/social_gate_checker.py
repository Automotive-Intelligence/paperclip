"""services/social_gate_checker.py: R8, the checker, every 15 minutes (Variant A).

Studio Social approval gate, step 2, section 6 (A4, G5, S3, S2-D).

  * Profiles are listed LIVE from Zernio every run, never from config (G5).
  * Any scheduled Zernio post WITHOUT a release proof (the release rules passed it,
    or a verified approval) for its current fingerprint is pulled back to draft. That includes a post approved in the
    Zernio dashboard, by anyone, Michael included: he approves on the page only.
  * The fingerprint is worked out from Zernio's own copy of the post. Its media
    must be URLs the lock uploaded and recorded with their hashes (S2-2).
  * Fail closed: a post that can't be read or fingerprinted is unproven. A
    scheduled one is pulled back; a live one is reported, never deleted. A profile
    that can't be read is a failure. Each finding is one CEO Brief line; no new
    email is sent.
  * A run that checks nothing is a failure, never "0 problems".
  * While the stop switch is set (services/social_gate_stop.py), every rules pass
    stops counting, so posts the rules released look unproven. Scheduled ones are
    still pulled back. A live one the rules passed gets no line of its own: the one
    "stopped" line a day covers it. A live post with no rules pass and no approval
    is still reported on its own (Security N3).
  * Pulling back to draft is the checker's ONLY write: its own allow-list entry in
    tools/zernio_lock.py (PUT /posts/{id} with exactly {"isDraft": true}), status
    only, reachable only from pull_back_to_draft() below (S2-D). Never a delete.

R9 under Variant A: the only approver setting is the pinned credential
(services/social_gate_passkey). Empty or missing means nothing is proven, so
every scheduled post is pulled back. It is never treated as "no check".
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from services import social_gate_fingerprint as F

logger = logging.getLogger(__name__)

LIVE_LOOKBACK = timedelta(days=2)
UNREADABLE_GRACE = timedelta(minutes=35)      # two checker runs
PULL_BACK_STATUSES = ("scheduled",)
LIVE_STATUSES = ("publishing", "published", "partial")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(ts: Any) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _posts(resp: Any) -> Tuple[List[Dict[str, Any]], bool]:
    """(posts, complete). A page that says there is more is reported as incomplete."""
    if not isinstance(resp, dict) or not isinstance(resp.get("posts"), list):
        raise ValueError("no post list")
    pag = resp.get("pagination") or {}
    more = bool(pag.get("hasMore") or pag.get("nextCursor")
                or (isinstance(pag.get("pages"), int) and int(pag.get("page") or 1) < pag["pages"]))
    return [p for p in resp["posts"] if isinstance(p, dict)], not more


def post_fingerprint(post: Dict[str, Any], profile_id: str) -> str:
    """The fingerprint of Zernio's copy, with the profile it was listed under."""
    from services.social_gate_db import get_db
    body = F.zernio_body_from_post(post)
    media = F.media_from_urls(body.get("mediaItems"), get_db().upload_sha)
    body_wo_media = {k: v for k, v in body.items() if k != "mediaItems"}
    return F.fingerprint(F.zernio_item(body_wo_media, profile_id=profile_id, media=media))


def is_proven(post: Dict[str, Any], profile_id: str) -> bool:
    from services.social_gate_release import release_proof_for
    try:
        fp = post_fingerprint(post, profile_id)
    except Exception:  # noqa: BLE001 - unreadable or unfingerprintable is unproven
        return False
    return release_proof_for(fp) is not None


def _proofs_readable() -> bool:
    """Can the gate's own records be read? If not, no post can be proven, good or bad."""
    from services.social_gate_db import get_db
    try:
        get_db().rule_passes_for("0" * 64)
        get_db().approvals_for("0" * 64)
        get_db().upload_sha("https://none.invalid/")
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("[gate-checker] the gate's records are unreadable: %s", type(e).__name__)
        return False


def _passed_before_stop(post: Dict[str, Any], profile_id: str) -> bool:
    """While the stop is set: did the rules pass this exact post (a pass that is not
    retired)? Used only to keep its Brief line quiet, never as a proof."""
    from services import social_gate_rules as rules
    from services.social_gate_db import get_db
    try:
        fp = post_fingerprint(post, profile_id)
        rows = get_db().rule_passes_for(fp)
    except Exception:  # noqa: BLE001 - unreadable means no: the post is reported
        return False
    return any(r.get("fingerprint") == fp and rules.pass_counts(r) for r in rows)


def pull_back_to_draft(post: Dict[str, Any]) -> Dict[str, Any]:
    """S2-D: the checker's only write. Status only; confirmed by reading it back."""
    from tools import zernio_lock
    pid = str(post.get("_id") or "")
    zernio_lock.pull_back_post(pid)
    after = zernio_lock.get_post(pid)
    after = after.get("post") if isinstance(after.get("post"), dict) else after
    return {"post_id": pid, "now": str(after.get("status") or "?"),
            "confirmed": str(after.get("status") or "") == "draft"}


def _brief(title: str, fingerprint: str, detail: str = "") -> None:
    try:
        from services import brief_items
        brief_items.add("gate", title, fingerprint=fingerprint, detail=detail or None)
    except Exception as e:  # noqa: BLE001
        logger.warning("[gate-checker] brief line not filed: %s", type(e).__name__)


def run_checker(now: Optional[datetime] = None) -> Dict[str, Any]:
    from services import social_gate_stop as stop
    from tools import zernio_lock
    now = now or _now()
    out: Dict[str, Any] = {"ok": True, "profiles_read": 0, "posts_checked": 0,
                           "pulled_back": [], "live_unproven": [], "failures": [],
                           "incomplete": []}
    is_stopped = stop.stopped()
    if is_stopped:
        out["stopped"] = True
        # The same line and fingerprint as the gate tick's: one line a day in all.
        _brief(stop.BRIEF_TITLE, stop.brief_fingerprint(now.date()), stop.BRIEF_DETAIL)
    try:
        profiles = zernio_lock.list_profiles()
    except Exception as e:  # noqa: BLE001
        out.update(ok=False)
        out["failures"].append(f"profiles unreadable: {type(e).__name__}")
        _brief("Approval checker: Zernio profiles unreadable, nothing checked",
               f"gate:r8:profiles:{now:%Y-%m-%dT%H}")
        return out
    readable = _proofs_readable()
    if not readable:
        out["failures"].append("the gate's records are unreadable")
        _brief("Approval checker: the gate's own records are unreadable",
               f"gate:r8:records:{now:%Y-%m-%dT%H}")
    for prof in profiles:
        pid = str((prof or {}).get("_id") or "")
        if not pid:
            out["failures"].append("a profile with no id")
            continue
        try:
            scheduled, s_ok = _posts(zernio_lock.list_profile_posts(pid, "scheduled"))
            live: List[Dict[str, Any]] = []
            l_ok = True
            for st in LIVE_STATUSES:
                got, ok = _posts(zernio_lock.list_profile_posts(pid, st))
                live.extend(got)
                l_ok = l_ok and ok
        except Exception as e:  # noqa: BLE001
            out["failures"].append(f"profile {pid} unreadable: {type(e).__name__}")
            _brief("Approval checker: a Zernio profile was unreadable (its posts are unproven)",
                   f"gate:r8:profile:{pid}:{now:%Y-%m-%dT%H}")
            continue
        out["profiles_read"] += 1
        if not (s_ok and l_ok):
            out["incomplete"].append(pid)
            _brief("Approval checker: a profile has more posts than one page; not all checked",
                   f"gate:r8:incomplete:{pid}:{now.date()}")
        for post in scheduled:
            out["posts_checked"] += 1
            if is_proven(post, pid):
                continue
            readable = _proofs_readable()             # a fault can start mid-run
            if readable and is_proven(post, pid):
                continue
            if not readable:
                # A short database fault must not cancel the week. Wait for the next run,
                # unless the post would go out before then: that one is pulled back.
                slot = _parse(post.get("scheduledFor"))
                if slot is not None and slot - now > UNREADABLE_GRACE:
                    continue
            try:
                res = pull_back_to_draft(post)
            except Exception as e:  # noqa: BLE001
                res = {"post_id": str(post.get("_id") or ""), "confirmed": False,
                       "error": type(e).__name__}
            out["pulled_back"].append(res)
            if not res.get("confirmed"):
                out["failures"].append(f"pull-back not confirmed for {res.get('post_id')}")
            _brief("Approval checker pulled a scheduled post back to draft: no verified "
                   "approval for what Zernio holds"
                   + ("" if res.get("confirmed") else " (PULL-BACK NOT CONFIRMED)"),
                   f"gate:r8:pulled:{res.get('post_id')}:{res.get('confirmed')}",
                   f"profile {pid}")
        for post in live:
            went_live = _parse(post.get("publishedAt") or post.get("scheduledFor"))
            if went_live is not None and went_live < now - LIVE_LOOKBACK:
                continue
            out["posts_checked"] += 1
            if not readable or is_proven(post, pid):
                continue
            out["live_unproven"].append(str(post.get("_id") or ""))
            if is_stopped and _passed_before_stop(post, pid):
                continue                          # the "stopped" line covers it
            _brief("Approval checker: a LIVE post has no verified approval (reported, not "
                   "deleted)", f"gate:r8:live:{post.get('_id')}", f"profile {pid}")
    if out["profiles_read"] == 0:
        out["ok"] = False
        out["failures"].append("checked nothing: no profile was read")
        _brief("Approval checker checked nothing this run", f"gate:r8:nothing:{now:%Y-%m-%dT%H}")
    if out["failures"]:
        out["ok"] = False
    logger.info("[gate-checker] %s", {k: (len(v) if isinstance(v, list) else v)
                                      for k, v in out.items()})
    return out
