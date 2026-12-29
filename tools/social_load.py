"""tools/social_load.py — THE one social loader (file 121, Phase 1: The Pipe).

Every scheduled social post rides through load_jobs() to Zernio, through the
approval gate's lock (tools/zernio_lock.py). The Buffer rail (P&P drafts) was
removed in Dec 2026 (approval gate step 1, R7): Paper & Purpose is dead, and a
rail outside the lock is a way around the gate. Guarantees:
  * DRY-RUN by default; commit is explicit.
  * Queue guard: refuses a post when the rail already has one for the same
    brand+platform+day (override: allow_stack=True).
  * UTM discipline: every http(s) link in every post is tagged. No UTM, no schedule.
  * Registry: one JSONL row per scheduled post (the Phase-3 attribution join key).
  * WD hard block until config/social_load.json wd_rename_done flips true.

Spec: ~/avo-telemetry/marketing_deliverables/121_social_publishing_os.md
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone as _tz
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# A link never ends on sentence punctuation: "via https://a.io/c, it's free" keeps
# its comma in the sentence (and out of the tagged or stripped URL).
_URL_RE = re.compile(r"https?://[^\s\)\]\}>\"']+(?<![.,;:!?])")
_CENTRAL = ZoneInfo("America/Chicago")
_TCO_LEN = 23  # Twitter wraps every URL to a fixed-width t.co link


def tweet_length(text: str) -> int:
    """Twitter weighted length for English brand copy: each URL counts as 23
    (t.co), so UTM params do not lengthen the tweet. Code-point length is exact
    for Latin copy; CJK weighting is not needed for our brands."""
    return len(_URL_RE.sub("x" * _TCO_LEN, text))


# ---------------------------------------------------------------- UTM
def add_utm(url: str, platform: str, brand: str, content_id: str,
            entry_point: str, slot: str) -> str:
    parts = urlsplit(url)
    q = parse_qsl(parts.query, keep_blank_values=True)
    q += [("utm_source", platform), ("utm_medium", "social"),
          ("utm_campaign", f"{brand}_{content_id}"),
          ("utm_content", f"{entry_point}-{slot}")]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))


def tag_links(text: str, platform: str, brand: str, content_id: str,
              entry_point: str, slot: str) -> str:
    return _URL_RE.sub(
        lambda m: add_utm(m.group(0), platform, brand, content_id, entry_point, slot),
        text)


# Platforms whose captions render URLs as DEAD TEXT (no hyperlinking). Printing
# a UTM-tagged URL there is worse than no link: four lines of query-string
# gibberish nobody can tap (caught live on AvI Instagram, 2026-08-11). The only
# tappable surface on these platforms is the bio link, so captions say so.
NO_TAP_PLATFORMS = {"instagram", "tiktok"}
_TRAILING_JUNK_RE = re.compile(r"[ \t]*(?::|->|\u2192|at)?[ \t]*$")
# A URL plus the lead-in right before it ("at", "here", "via", ":", "->", "→"),
# so a link in the middle of a sentence leaves no stump. Dec 28, 2026: three WD
# Instagram captions shipped as "Request a free marketing review at  and we'll
# go through yours" and the release reviewer refused them as broken sentences.
_URL_WITH_LEAD_IN_RE = re.compile(
    r"(?:[ \t]+(?:at|here|via)(?=[ \t:]|->|\u2192))?[ \t]*(?::|->|\u2192)?[ \t]*"
    + _URL_RE.pattern)
_BIO_RE = re.compile(r"link in (?:my )?bio", re.I)


def strip_links_for_no_tap(text: str) -> str:
    """Remove every URL from a caption bound for a no-tap platform, tidy the
    stumps ("Run the check: <url>" -> "Run the check."; "a free review at <url>
    and we'll" -> "a free review and we'll"), and close with "Link in bio."
    unless the copy already says it. The URL still exists in the JOB (it drives
    the registry row + every tappable platform); only the rendered caption
    changes."""
    if not _URL_RE.search(text):
        return text
    lines_out = []
    for line in text.split("\n"):
        cleaned = line
        if _URL_RE.search(line):
            # Security N1 (Dec 29, 2026): the lead-in pattern stacks space runs and
            # backtracked for seconds on a line with thousands of spaces. Every run
            # of spaces/tabs is cut to one space BEFORE the strip, so no run is ever
            # long. The leading indent stands in as one space and is put back after,
            # unless the link (or its lead-in) at the start of the line took it.
            indent = line[:len(line) - len(line.lstrip(" \t"))]
            probe = (" " if indent else "") + re.sub(r"[ \t]{2,}", " ", line[len(indent):])
            first = _URL_WITH_LEAD_IN_RE.search(probe)
            took_indent = bool(first) and first.start() == 0
            cleaned = _URL_WITH_LEAD_IN_RE.sub("", probe)
            cleaned = re.sub(r"(?<=\S)[ \t]{2,}", " ", cleaned)
            cleaned = _TRAILING_JUNK_RE.sub("", cleaned.rstrip())
            if cleaned and cleaned[-1] not in ".!?":
                cleaned += "."
            if indent and not took_indent and cleaned.startswith(" "):
                cleaned = indent + cleaned[1:]
        if cleaned.strip() or not line.strip():
            lines_out.append(cleaned)
    # Collapse the blank line the removed URL leaves behind, so IG copy does
    # not ship with a stray gap where the link used to be.
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines_out)).strip()
    if not _BIO_RE.search(out):
        out += "\n\nLink in bio."
    return out


# ---------------------------------------------------------------- registry
def registry_path() -> str:
    return os.environ.get("SOCIAL_REGISTRY_PATH") or os.path.expanduser(
        "~/avo-telemetry/social_registry.jsonl")


def append_registry(row: dict) -> None:
    path = registry_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    out = {"ts": datetime.now(_tz.utc).isoformat(timespec="seconds"), **row}
    line = json.dumps(out, ensure_ascii=False)
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    _commit_registry_row(out, line)


def _commit_registry_row(row: dict, line: str) -> None:
    """Durability: also append the row to salesdroid/avo-telemetry's COMMITTED
    social_registry.jsonl — the file the CMO brief and every audit actually read
    (via flag_router._fetch_telemetry_path). On Railway the local registry_path()
    file is ephemeral (wiped every deploy) and was never committed, so the cloud
    engine's schedules never reached the file the read side reads. That blindness
    is exactly why the cross-brand social fan-out went unnoticed for weeks.

    Gated on SOCIAL_REGISTRY_COMMIT=1 so local runs and the test suite never hit
    the wire. Idempotent by post_id (a 409-retry re-apply cannot double-append the
    same post). Best-effort: a durability failure NEVER breaks a publish that has
    already happened — the row is always safe in the local file first."""
    if os.environ.get("SOCIAL_REGISTRY_COMMIT", "").strip().lower() not in ("1", "true", "yes"):
        return
    token = (os.environ.get("GITHUB_TOKEN_TELEMETRY")
             or os.environ.get("SLIPSTREAM_GH_TOKEN") or "").strip()
    if not token:
        logger.warning("[social_load] SOCIAL_REGISTRY_COMMIT set but no telemetry "
                       "token present; row not durable: %s", row.get("post_id"))
        return
    pid = str(row.get("post_id") or "").strip()

    def transform(content: str) -> Optional[str]:
        # Idempotent: if this post_id is already recorded, a retry is a no-op.
        if pid and pid not in ("None", "?"):
            for existing in content.splitlines():
                existing = existing.strip()
                if not existing:
                    continue
                try:
                    if str(json.loads(existing).get("post_id")) == pid:
                        return None
                except (ValueError, TypeError):
                    continue
        sep = "" if (not content or content.endswith("\n")) else "\n"
        return content + sep + line + "\n"

    try:
        from services.avo_state_commit import update_state
        msg = ("social registry: %s %s %s"
               % (row.get("brand", "?"), row.get("platform", "?"), pid or "-")).strip()
        update_state("social_registry.jsonl", transform, msg, token)
    except Exception as e:  # noqa: BLE001 - durability is best-effort, never fatal
        logger.warning("[social_load] durable registry commit failed "
                       "(row kept in local file only): %s", e)


# ---------------------------------------------------------------- routing
class WdBlockedError(RuntimeError):
    """WD content refused: handles are still @callingdigital (file 120)."""


class NoRailError(RuntimeError):
    """Brand has no distribution rail yet. Reserved for a future brand that is
    produced but has no connected scheduler. (Book'd used to raise this; it is now
    directly connected under our Zernio key and rides the zernio rail — see
    route_for_brand.) load_jobs still catches it so any such brand is held, never
    posted, until a rail exists."""


class MediaUnreachableError(RuntimeError):
    """Internal signal: a post's source media URL could not be downloaded at
    SCHEDULE time.

    Zernio fetches media only at PUBLISH time (days after we schedule), so an
    external URL that 404s by then fails the post silently. We re-host every
    URL not already on Zernio's media host onto Zernio's CDN up front. If a
    source can't be fetched, rehost_media_urls raises THIS (carrying the offending .url and
    .content_id). load_jobs catches it and SKIPS-AND-FLAGS only that one job —
    it no longer aborts the whole batch — so every reachable job still schedules.
    (3 WD posts failed this way: agency-pricing-hero.png.)"""

    def __init__(self, message: str, *, url: str = "", content_id: str = ""):
        super().__init__(message)
        self.url = url
        self.content_id = content_id


BRAND_ALIASES = {
    "automotive intelligence": "avi",
    "the ai phone guy": "aipg", "ai phone guy": "aipg",
    "worship digital": "wd",
    "agent empire": "agent_empire",
    "book'd": "bookd",
    "paper & purpose": "paperandpurpose", "paper and purpose": "paperandpurpose",
    "agent driveway": "agentdriveway",
}
_CFG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "config", "social_load.json")


def canonical_brand(brand: str) -> str:
    b = brand.strip().lower()
    return BRAND_ALIASES.get(b, b)


def load_config() -> dict:
    try:
        return json.load(open(_CFG_PATH, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def route_for_brand(brand: str, cfg: Optional[dict] = None) -> str:
    b = canonical_brand(brand)
    if b == "paperandpurpose":
        # The Buffer rail was removed (approval gate step 1, R7). P&P has no rail,
        # so its posts are held, never posted.
        raise NoRailError("Paper & Purpose has no rail: the Buffer rail was removed "
                          "(approval gate step 1, R7).")
    # Book'd ("book'd" and "bookd" both canonicalize to "bookd") now rides the
    # zernio rail like every other brand: it is directly connected under our
    # (salesdroid) Zernio key as the profile "Bookd" (id 6a668d6c6551027c8175f883).
    # This only OPENS the rail — actual posting still needs a gated batch + --commit
    # (studio_publish.py); nothing here auto-publishes.
    if b == "wd":
        conf = cfg if cfg is not None else load_config()
        if not conf.get("wd_rename_done"):
            raise WdBlockedError(
                "WD is hard-blocked: handles are still @callingdigital. "
                "Complete marketing_deliverables/120_wd_handle_rename_runbook.md, "
                "then flip wd_rename_done in config/social_load.json.")
    return "zernio"


# ---------------------------------------------------------------- queue guard
def _rail_local_day(iso_utc: str) -> Optional[str]:
    if not iso_utc:
        return None
    try:
        dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(_CENTRAL).date().isoformat()


def find_conflicts(existing: List[dict], platform: str, day: str,
                   account_id: Optional[str] = None) -> List[dict]:
    """Rows in the rail's live queue already occupying brand+platform+local-day.

    Zernio rows carry scheduledFor (UTC) + platforms[{platform, accountId}] where
    accountId may be an object (extract ._id). Buffer rows carry dueAt/scheduledAt
    + channelId. The rail's calendar is the single source of truth; this guard is
    why nobody cross-checks documents (file 121)."""
    hits = []
    for p in existing:
        if (p.get("status") or "").lower() not in ("scheduled", "pending", "queued", "draft"):
            continue
        when = p.get("scheduledFor") or p.get("dueAt") or p.get("scheduledAt") or ""
        if _rail_local_day(str(when)) != day:
            continue
        plats = p.get("platforms") or []
        if plats:                                    # zernio shape
            for c in plats:
                if c.get("platform") != platform:
                    continue
                aid = c.get("accountId")
                aid = aid.get("_id") if isinstance(aid, dict) else aid
                if account_id is None or str(aid) == str(account_id):
                    hits.append(p)
                    break
        else:                                        # buffer shape
            if account_id is None or str(p.get("channelId")) == str(account_id):
                hits.append(p)
    return hits


# ---------------------------------------------------------------- media re-host
_ZERNIO_CDN_HOST = "media.zernio.com"


def _default_media_fetch(url: str):
    """Download media bytes at schedule time. Returns (bytes, mime_type).

    Raises on any non-200/unreachable so the caller can fail loud (see
    MediaUnreachableError). Lazy `requests` import keeps module import light."""
    import mimetypes
    import requests

    resp = requests.get(url, timeout=30)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")
    mime = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
    if not mime:
        mime = mimetypes.guess_type(urlsplit(url).path)[0] or "application/octet-stream"
    return resp.content, mime


def _default_media_upload(file_bytes: bytes, filename: str, mime_type: str) -> str:
    """Push bytes to Zernio's CDN, returning a persistent media.zernio.com URL.

    Same helper studio_publish.py / services.social_pipeline already use. Lazy
    import keeps module import light."""
    from tools.zernio import upload_media_to_zernio
    return upload_media_to_zernio(file_bytes=file_bytes, filename=filename,
                                  mime_type=mime_type)


def rehost_media_urls(media_urls: List[str], *, content_id: str, brand: str,
                      fetch, upload) -> List[str]:
    """Return media_urls with every non-CDN URL re-hosted onto media.zernio.com.

    For each URL whose host is not media.zernio.com we download the bytes NOW and
    re-upload them to Zernio's CDN, replacing the URL with the returned persistent
    one. URLs already on media.zernio.com pass through untouched (never re-uploaded).
    A download failure raises MediaUnreachableError (carrying the offending url +
    content_id); load_jobs catches it to SKIP-AND-FLAG that one job rather than
    schedule a Zernio post whose media would 404 at publish time."""
    out: List[str] = []
    for url in media_urls:
        host = (urlsplit(url).hostname or "").lower()
        if host == _ZERNIO_CDN_HOST:
            out.append(url)
            continue
        try:
            file_bytes, mime_type = fetch(url)
        except Exception as e:
            raise MediaUnreachableError(
                f"media unreachable at schedule time for content_id={content_id} "
                f"(brand={brand}): {url} — {type(e).__name__}: {e}. "
                "Skipping this post — its media would 404 at publish time.",
                url=url, content_id=content_id) from e
        filename = os.path.basename(urlsplit(url).path) or f"{content_id}.bin"
        out.append(upload(file_bytes=file_bytes, filename=filename, mime_type=mime_type))
    return out


# ---------------------------------------------------------------- orchestrator
@dataclass
class PostJob:
    brand: str
    platform: str            # zernio id ("twitter")
    content: str
    scheduled_for: str       # local ISO "YYYY-MM-DDTHH:MM:SS"
    content_id: str
    entry_point: str         # "studio" | "blog_engine" | "adhoc"
    tz: str = "America/Chicago"
    media_urls: List[str] = field(default_factory=list)
    account_id: Optional[str] = None      # zernio account; resolved by the caller
    business_key: str = ""                # kept for job-file compatibility; unused
    platform_specific_data: Optional[dict] = None  # e.g. googlebusiness callToAction


def final_content(job: "PostJob", brand: str, i: int) -> str:
    """The words exactly as they will be sent: links tagged, or stripped on no-tap
    platforms. The approval gate fingerprints THESE words (F7: no tracking tag is
    added after the packet is written)."""
    if job.platform in NO_TAP_PLATFORMS:
        # IG/TikTok captions cannot carry a tappable link; strip instead of
        # tag. The registry row still records utm_campaign, so the
        # scoreboard join keeps working at bio-link granularity.
        return strip_links_for_no_tap(job.content)
    return tag_links(job.content, job.platform, brand, job.content_id,
                     job.entry_point, str(i))


def final_platform_data(job: "PostJob", brand: str, i: int) -> Optional[dict]:
    """platformSpecificData exactly as it will be sent. GBP (and friends): the
    callToAction button is the post's only tappable surface, so its URL is
    UTM-tagged like a content link; so are links in the first comment."""
    psd = job.platform_specific_data
    if psd and isinstance(psd.get("callToAction"), dict) and psd["callToAction"].get("url"):
        psd = json.loads(json.dumps(psd))
        psd["callToAction"]["url"] = add_utm(
            psd["callToAction"]["url"], job.platform, brand,
            job.content_id, job.entry_point, str(i))
    if psd and isinstance(psd.get("firstComment"), str) and psd["firstComment"]:
        psd = json.loads(json.dumps(psd))
        psd["firstComment"] = tag_links(psd["firstComment"], job.platform, brand,
                                        job.content_id, job.entry_point, str(i))
    return psd or None


def final_zernio_body(job: "PostJob", i: int) -> Dict[str, Any]:
    """The Zernio create body for one job (index i in its batch), exactly as the
    lock will send it, minus mediaItems (the gate adds those from the bytes it
    uploads). This is what the engine writes into the item's packet."""
    brand = canonical_brand(job.brand)
    platform: Dict[str, Any] = {"platform": job.platform, "accountId": job.account_id}
    psd = final_platform_data(job, brand, i)
    if psd:
        platform["platformSpecificData"] = psd
    return {"content": final_content(job, brand, i).strip(), "platforms": [platform],
            "scheduledFor": job.scheduled_for, "timezone": job.tz}


def _real_rails() -> Dict[str, Any]:
    """Late imports so tests never touch the network or need API keys. Every
    Zernio call goes through the approval gate's lock (tools/zernio_lock.py)."""
    from tools.zernio import list_zernio_posts, publish_to_zernio

    return {
        "zernio_list": list_zernio_posts,
        "zernio_publish": lambda **kw: publish_to_zernio(**kw),
        "media_fetch": _default_media_fetch,
        "media_upload": _default_media_upload,
    }


def load_jobs(jobs: List["PostJob"], commit: bool = False, allow_stack: bool = False,
              rails: Optional[Dict[str, Any]] = None,
              cfg: Optional[dict] = None,
              allow_all_accounts: bool = False) -> List[dict]:
    """cfg overrides config/social_load.json — tests MUST pass it so they never
    depend on the live WD-rename flag (that dependency broke a test once).

    allow_all_accounts: when False (the default, and what every automated caller
    must use) a zernio job with account_id=None is REFUSED instead of scheduled.
    Passing None down to publish_to_zernio makes it fan the post out to EVERY
    connected account on that platform, which cross-posts one brand's content to
    every other brand. That happened on 2026-07-19 (12 cross-brand posts, caught
    by hand before any published) and the loader was supposed to fail closed
    right after. It never did, and the Slipstream engine then started calling
    this path automatically with account_id=None on every auto-published blog.
    Fail closed here, because this is the one loader every rail goes through
    (file 121)."""
    r = rails or _real_rails()
    results: List[dict] = []
    zernio_queue: Optional[List[dict]] = None      # fetched once per call
    for i, job in enumerate(jobs):
        brand = canonical_brand(job.brand)
        try:
            rail = route_for_brand(brand, cfg=cfg)
        except (WdBlockedError, NoRailError) as e:
            results.append({"job": job, "action": "blocked", "detail": str(e)})
            continue

        content = final_content(job, brand, i)
        tlen = tweet_length(content)
        if job.platform == "twitter" and tlen > 280:
            results.append({"job": job, "action": "too_long",
                            "detail": f"twitter post is {tlen} chars (>280) after UTM tagging"})
            continue
        day = job.scheduled_for.split("T")[0]

        if rail == "zernio":
            # FAIL CLOSED on an unresolved account. publish_to_zernio treats
            # account_ids=None as "every connected account on this platform", so
            # one missing id silently cross-posts this brand onto all the others.
            # Refusing is always recoverable (fix the id, re-run); a cross-brand
            # post that already published is not.
            if not job.account_id and not allow_all_accounts:
                logger.error(
                    "[social_load] REFUSED %s/%s content_id=%s: no account_id. "
                    "Scheduling this would fan out to EVERY connected %s account. "
                    "Resolve the brand's account_id (or pass --all-accounts "
                    "deliberately).", brand, job.platform, job.content_id, job.platform)
                results.append({"job": job, "action": "error",
                                "detail": {"reason": "missing_account_id",
                                           "content_id": job.content_id,
                                           "platform": job.platform, "brand": brand}})
                continue
            if zernio_queue is None:
                zernio_queue = r["zernio_list"]()
            hits = find_conflicts(zernio_queue, job.platform, day, job.account_id)
            if hits and not allow_stack:
                results.append({"job": job, "action": "conflict",
                                "detail": [h.get("_id") for h in hits]})
                continue
            if not commit:
                results.append({"job": job, "action": "dry-run", "detail": f"-> {job.scheduled_for}"})
                continue
            # Re-host external media onto Zernio's CDN NOW so the persistent url is
            # baked into the scheduled post — Zernio otherwise fetches the original
            # only at publish time. If a source URL is dead we SKIP-AND-FLAG only
            # THIS job (loud warning + skip row + result entry) and keep going, so
            # the rest of the batch still schedules instead of the whole run aborting.
            try:
                media_urls = rehost_media_urls(
                    job.media_urls or [], content_id=job.content_id, brand=brand,
                    fetch=r.get("media_fetch") or _default_media_fetch,
                    upload=r.get("media_upload") or _default_media_upload)
            except MediaUnreachableError as e:
                logger.warning(
                    "[social_load] SKIPPING post content_id=%s (brand=%s): media "
                    "unreachable at schedule time: %s", e.content_id, brand, e)
                append_registry({"brand": brand, "rail": "zernio", "platform": job.platform,
                                 "account_id": job.account_id, "post_id": None,
                                 "scheduled_for": job.scheduled_for, "tz": job.tz,
                                 "content_id": job.content_id,
                                 "utm_campaign": f"{brand}_{job.content_id}",
                                 "entry_point": job.entry_point,
                                 "media_url": e.url,
                                 "action": "skipped", "skip_reason": "media_unreachable"})
                results.append({"job": job, "action": "skipped",
                                "detail": {"reason": "media_unreachable", "url": e.url,
                                           "content_id": e.content_id, "message": str(e)}})
                continue
            # GBP (and friends): the callToAction button is the post's only
            # tappable surface, so UTM-tag its URL exactly like a content link
            # would be — the registry row's utm_campaign join depends on it.
            psd = final_platform_data(job, brand, i)
            extra = {"platform_specific_data": psd} if psd else {}
            from tools.zernio_lock import ZernioLockRefused
            try:
                res = r["zernio_publish"](content=content, platforms=[job.platform],
                                          account_ids=[job.account_id] if job.account_id else None,
                                          scheduled_for=job.scheduled_for,
                                          media_urls=media_urls or None, timezone=job.tz,
                                          **extra)
            except ZernioLockRefused as e:
                # The approval gate refused this post (no gate record, publish now,
                # a past slot...). Nothing was sent. Hold THIS job, loudly, and
                # keep going; a held job is never counted as scheduled.
                logger.warning("[social_load] HELD BY GATE %s/%s content_id=%s: %s",
                               brand, job.platform, job.content_id, e.reason)
                results.append({"job": job, "action": "held_by_gate",
                                "detail": {"reason": e.reason, "content_id": job.content_id,
                                           "platform": job.platform, "brand": brand}})
                continue
            append_registry({"brand": brand, "rail": "zernio", "platform": job.platform,
                             "account_id": job.account_id, "post_id": res.get("_id"),
                             "scheduled_for": job.scheduled_for, "tz": job.tz,
                             "content_id": job.content_id,
                             "utm_campaign": f"{brand}_{job.content_id}",
                             "entry_point": job.entry_point,
                             "media_url": (media_urls or [None])[0]})
            results.append({"job": job, "action": "scheduled", "detail": res})
        else:  # no other rail exists; refuse rather than guess (fail closed)
            results.append({"job": job, "action": "blocked",
                            "detail": f"no rail {rail!r} (only zernio, through the lock)"})
    return results


# ---------------------------------------------------------------- CLI
def _fake_rails_for_cli() -> Dict[str, Any]:
    """SOCIAL_LOAD_FAKE_RAILS=1: offline rails so dry-runs need no keys."""
    return {"zernio_list": lambda: [],
            "zernio_publish": lambda **kw: {"_id": "fake", "status": "scheduled"},
            "media_fetch": lambda url: (b"", "image/png"),
            "media_upload": lambda file_bytes, filename, mime_type:
                f"https://{_ZERNIO_CDN_HOST}/{filename}"}


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="file-121 Pipe: the one social loader")
    ap.add_argument("jobs", help="JSON file: list of PostJob dicts")
    ap.add_argument("--commit", action="store_true")
    ap.add_argument("--allow-stack", action="store_true")
    ap.add_argument("--all-accounts", action="store_true",
                    help="deliberately allow jobs with no account_id, which post to "
                         "EVERY connected account on the platform. Cross-posts brands. "
                         "Never use this from an automated caller.")
    args = ap.parse_args()
    raw = json.load(open(args.jobs, encoding="utf-8"))
    jobs = [PostJob(**{k: v for k, v in j.items() if k in PostJob.__dataclass_fields__})
            for j in raw]
    rails = _fake_rails_for_cli() if os.getenv("SOCIAL_LOAD_FAKE_RAILS") == "1" else None
    results = load_jobs(jobs, commit=args.commit, allow_stack=args.allow_stack, rails=rails,
                        allow_all_accounts=args.all_accounts)
    bad = 0
    for res in results:
        j = res["job"]
        print(f"{j.brand:16} {j.platform:10} {res['action']:9} {res.get('detail')}")
        if res["action"] in ("error", "conflict", "too_long"):
            bad += 1
    if not args.commit:
        print("DRY-RUN complete. Re-run with --commit to schedule.")
    return 4 if bad else 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    raise SystemExit(main())
