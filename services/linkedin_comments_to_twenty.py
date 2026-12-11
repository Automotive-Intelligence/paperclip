"""
services/linkedin_comments_to_twenty.py - LinkedIn post comments into the AvI Twenty.

Approved by Michael 2026-12-11 ("yes build the linkedin comments piece"). Zernio,
which we already pay for, reads comments on the Automotive Intelligence LinkedIn
page. This job copies each new comment from someone else into Twenty so a warm
signal sits next to the cold call queue.

RECORD ONLY. This job never replies, likes, posts or sends anything. It only
reads Zernio (GET) and writes Twenty records. Michael replies on LinkedIn himself.

Every run (every 30 minutes):
  1. Lists the LinkedIn page's recent posts from Zernio (one page, 100 posts)
     and reads the comments (and replies) on each post that has any.
  2. Skips comments by the page itself and by Michael's own profile.
  3. Skips any comment already in Twenty (task External Ref = comment URN).
  4. Per new comment: finds the Person by LinkedIn URL or creates one (name,
     LinkedIn URL, headline as job title), creates a task "Reply to <name>'s
     LinkedIn comment" for Michael (Signal Source = LinkedIn comment, shows in
     the Tasks view "LinkedIn Comments"), and a Note with the comment text and
     the post link, both linked to the Person. A comment older than
     RECENT_DAYS is backfilled as history: its task is created already Done.

Personal LinkedIn profiles: LinkedIn only lets Zernio read comments on
organization pages, so Michael's personal posts cannot be read this way.

Env: ZERNIO_API_KEY, TWENTY_MIKEY_CONNECTOR_API_KEY, TWENTY_AVI_API_URL.
LINKEDIN_COMMENTS_TO_TWENTY=off disables. LINKEDIN_COMMENTS_ACCOUNT_IDS
(comma list of Zernio account ids) overrides the AvI page default.
"""

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Set
from urllib.parse import quote

import requests

from services.agent_driveway_cadence import TwentyClient, _data, _f, iso, parse_ts

logger = logging.getLogger(__name__)

ZERNIO_BASE = "https://zernio.com/api/v1"
AVI_LINKEDIN_PAGE = "6b00cfbe45c79bf4509b8ec7"  # Zernio account: Automotive Intelligence page
MICHAEL_MEMBER_ID = "e4a89242-16d9-4350-b235-90098b1bb0bf"  # AvI Twenty workspace member
SKIP_PROFILE_SLUGS = {"michaelrodriguez1"}  # Michael's own comments are not signals
RECENT_DAYS = 7
MAX_NEW_PER_RUN = 20  # ~6 Twenty calls each; stays inside the 100/min budget
SOURCE = "LINKEDIN_COMMENT"

Api = Callable[..., Any]
Zget = Callable[[str, Dict], Dict]


# ── Zernio (read only) ───────────────────────────────────────────────────────

def zernio_get(path: str, params: Dict) -> Dict:
    key = (os.getenv("ZERNIO_API_KEY") or "").strip()
    r = requests.get(ZERNIO_BASE + path, params=params, timeout=30,
                     headers={"Authorization": "Bearer " + key})
    if r.status_code >= 300:
        raise RuntimeError(f"Zernio GET {path} {r.status_code} {r.text[:200]}")
    return r.json() or {}


def _walk(comments: Iterable[Dict]) -> Iterable[Dict]:
    for c in comments or []:
        yield c
        yield from _walk(c.get("replies") or [])


def fetch_comments(zget: Zget, account_id: str) -> List[Dict]:
    """Every comment (and reply) on the account's recent posts, with its post attached."""
    posts = zget("/inbox/comments", {"limit": 100, "platform": "linkedin",
                                     "accountId": account_id}).get("data") or []
    out: List[Dict] = []
    for p in posts:
        if not p.get("commentCount"):
            continue
        try:
            thread = zget("/inbox/comments/" + quote(p["id"], safe=""), {"accountId": account_id})
        except Exception as e:  # one post must not stop the rest
            logger.warning("[li-comments] post %s unreadable: %s", p.get("id"), e)
            continue
        for c in _walk(thread.get("comments")):
            out.append({**c, "_post": p})
    return out


def profile_slug(url: Optional[str]) -> Optional[str]:
    m = re.search(r"linkedin\.com/in/([^/?#]+)", url or "", re.I)
    return m.group(1).lower() if m else None


def is_signal(c: Dict) -> bool:
    f = c.get("from") or {}
    if f.get("isOwner"):
        return False
    if (f.get("id") or "").startswith("urn:li:organization:"):
        return False
    return profile_slug(f.get("profileUrl")) not in SKIP_PROFILE_SLUGS


# ── Twenty ───────────────────────────────────────────────────────────────────

def known_refs(api: Api) -> Set[str]:
    """External Refs of every LinkedIn-comment task, Done or not (the dedup ledger)."""
    refs: Set[str] = set()
    cursor = None
    expr = f"signalSource[eq]:{SOURCE}"
    for _ in range(50):
        path = f"/rest/tasks?limit=200&filter={_f(expr)}"
        if cursor:
            path += "&starting_after=" + quote(cursor, safe="")
        resp = api("GET", path) or {}
        for t in _data(resp, "tasks") or []:
            if t.get("externalRef"):
                refs.add(t["externalRef"])
        page = resp.get("pageInfo") or {}
        cursor = page.get("endCursor")
        if not page.get("hasNextPage") or not cursor:
            break
    return refs


def ensure_person(api: Api, author: Dict) -> Dict:
    url = (author.get("profileUrl") or "").strip()
    slug = profile_slug(url)
    if slug:
        expr = f'linkedinLink.primaryLinkUrl[ilike]:"%linkedin.com/in/{slug}%"'
        found = _data(api("GET", f"/rest/people?limit=1&filter={_f(expr)}"), "people") or []
        if found:
            return found[0]
    parts = (author.get("name") or "LinkedIn member").split()
    body = {"name": {"firstName": parts[0], "lastName": " ".join(parts[1:])},
            "jobTitle": (author.get("headline") or "")[:250],
            "listSource": "LinkedIn comment (Zernio)"}
    if url:
        body["linkedinLink"] = {"primaryLinkUrl": url, "primaryLinkLabel": "LinkedIn"}
    return _data(api("POST", "/rest/people", body), "createPerson")


def _post_line(post: Dict) -> str:
    first = ((post.get("content") or "").strip().splitlines() or [""])[0][:120]
    return f'On the post "{first}" ({post.get("permalink") or post.get("id")})'


def record_comment(api: Api, c: Dict, now: datetime) -> Dict:
    author = c.get("from") or {}
    name = author.get("name") or "LinkedIn member"
    post = c.get("_post") or {}
    when = parse_ts(c.get("createdTime")) or now
    recent = (now - when) <= timedelta(days=RECENT_DAYS)
    text = (c.get("message") or "").strip()

    person = ensure_person(api, author)
    body = "\n\n".join(filter(None, [
        f"{name} commented on the Automotive Intelligence LinkedIn page, "
        f"{when.strftime('%b %d, %Y')}.",
        author.get("headline") and f"Headline: {author['headline']}",
        _post_line(post),
        f"Comment:\n\n> " + text.replace("\n", "\n> ") if text else None,
        "Reply on LinkedIn yourself, then mark this Done. Nothing replies automatically.",
    ]))
    task = _data(api("POST", "/rest/tasks", {
        "title": f"Reply to {name}'s LinkedIn comment",
        "bodyV2": {"markdown": body},
        "status": "TODO" if recent else "DONE",
        "dueAt": iso(now if recent else when),
        "assigneeId": MICHAEL_MEMBER_ID,
        "signalSource": SOURCE,
        "externalRef": c["id"],
    }), "createTask")
    api("POST", "/rest/taskTargets", {"taskId": task["id"], "targetPersonId": person["id"]})
    note = _data(api("POST", "/rest/notes", {
        "title": f"LinkedIn comment: {name}", "bodyV2": {"markdown": body}}), "createNote")
    api("POST", "/rest/noteTargets", {"noteId": note["id"], "targetPersonId": person["id"]})
    return {"comment": c["id"], "person": person["id"], "task": task["id"], "queued": recent}


def run(api: Optional[Api] = None, zget: Optional[Zget] = None,
        now: Optional[datetime] = None) -> Dict:
    if (os.getenv("LINKEDIN_COMMENTS_TO_TWENTY") or "").strip().lower() in ("off", "0", "false"):
        return {"status": "disabled"}
    if api is None:
        key, base = os.getenv("TWENTY_MIKEY_CONNECTOR_API_KEY"), os.getenv("TWENTY_AVI_API_URL")
        if not key or not base or not (os.getenv("ZERNIO_API_KEY") or "").strip():
            return {"status": "not configured"}
        api = TwentyClient(base, key)
    zget = zget or zernio_get
    now = now or datetime.now(timezone.utc)
    accounts = [a.strip() for a in (os.getenv("LINKEDIN_COMMENTS_ACCOUNT_IDS")
                                    or AVI_LINKEDIN_PAGE).split(",") if a.strip()]

    comments: List[Dict] = []
    for acc in accounts:
        comments += [c for c in fetch_comments(zget, acc) if is_signal(c) and c.get("id")]
    seen = known_refs(api) if comments else set()
    new = [c for c in comments if c["id"] not in seen]
    new.sort(key=lambda c: c.get("createdTime") or "")

    results: List[Dict] = []
    for c in new[:MAX_NEW_PER_RUN]:
        try:
            results.append(record_comment(api, c, now))
        except Exception as e:  # one bad comment must not stop the rest
            logger.error("[li-comments] comment %s failed: %s", c.get("id"), e)
            results.append({"comment": c.get("id"), "error": str(e)[:200]})
    try:
        from services.watchdog import record_heartbeat
        record_heartbeat("linkedin_comments_to_twenty")
    except Exception as e:
        logger.warning("[li-comments] heartbeat write failed: %s", e)
    return {"status": "ok", "comments": len(comments), "new": len(new), "recorded": results}
