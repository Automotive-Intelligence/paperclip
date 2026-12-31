"""services/social_gate_fingerprint.py: THE fingerprint of one item of public words.

Studio Social approval gate, step 2, section 1 (agent-gateway
team/next/cto-spec-studio-social-gate-step-2-2026-12-14.md).

Every piece of public words is one ITEM, whatever its road:
  * zernio: one Zernio post object, one platform, one account;
  * export: one entry in a pack's POSTS.md, for one platform;
  * reply:  one comment reply or DM reply, to one thread.

An item's fingerprint is SHA-256 over a canonical JSON of every field the lock
will send (the step 1 R1 body allow-list), minus the short named list in
EXCLUDED_FIELDS below (D2). It covers the words exactly as sent, the first
comment and every platform-specific field, the SHA-256 of each image or video,
the target (brand, platform, account, and for a reply the thread), and the slot
as one UTC instant. Any change to any of these is a new fingerprint and voids
every approval of the old one.

An imageless item (a text-only post, every reply) carries "media": [] in its
canonical JSON, explicitly: an empty list, never missing and never null (CTO
ruling 3, section 11).

Canonical means: sorted keys, UTF-8, no extra whitespace, and NO Unicode
normalisation. This module is the one place that computes it. The engine, the
lock, the release check, the approval page, the checker and the laptop pull all
call it. Changing EXCLUDED_FIELDS, or anything in this file, is a gate change.

Pure standard library on purpose: the laptop pull imports it too.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

FINGERPRINT_VERSION = 1

# The fields left out of the fingerprint because they change nothing public (D2).
# Changing this list is a gate change: Security reviews it, Michael gives the
# merge yes.
EXCLUDED_FIELDS = (
    "requiresApproval",   # always true: the lock sets it after merging caller fields
    "timezone",           # the slot is fingerprinted as one UTC instant (slot_utc)
    "scheduledFor",       # replaced by slot_utc, the same instant in UTC
    "mediaItems[].url",   # replaced by the SHA-256 of the bytes behind it (S2-2)
)

ROADS = ("zernio", "export", "reply")
REPLY_KINDS = ("dm", "comment")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_CENTRAL = ZoneInfo("America/Chicago")
_ZERNIO_TOP = {"content", "platforms", "mediaItems", "scheduledFor", "timezone",
               "requiresApproval"}
_ZERNIO_PLATFORM = {"platform", "accountId", "platformSpecificData",
                    "platformSpecificContent"}


class FingerprintError(ValueError):
    """The item can't be fingerprinted. The caller treats it as unproven."""


def canonical_json(obj: Any) -> bytes:
    """Sorted keys, UTF-8, no extra whitespace, no Unicode normalisation."""
    try:
        return json.dumps(obj, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as e:
        raise FingerprintError(f"not canonical JSON: {e}") from e


def sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def fingerprint(item: Dict[str, Any]) -> str:
    """SHA-256 of the canonical JSON of an item built by one of the builders below."""
    if not isinstance(item, dict) or item.get("v") != FINGERPRINT_VERSION \
            or item.get("road") not in ROADS:
        raise FingerprintError("not an item built by social_gate_fingerprint")
    return sha256_hex(canonical_json(item))


def is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64.match(value))


# --------------------------------------------------------------------------- slot
def slot_utc(when: Any, tz_name: Any = None) -> str:
    """One instant, in UTC ISO 8601 ('2026-12-21T15:00:00Z'). A naive time is read
    in tz_name. Unreadable input raises FingerprintError."""
    if not isinstance(when, str) or not when.strip():
        raise FingerprintError("slot must be an ISO 8601 string")
    try:
        dt = datetime.fromisoformat(when.strip().replace("Z", "+00:00"))
    except ValueError as e:
        raise FingerprintError(f"slot {when!r} is not readable") from e
    if dt.tzinfo is None:
        try:
            dt = dt.replace(tzinfo=ZoneInfo(tz_name if isinstance(tz_name, str) and tz_name
                                            else "UTC"))
        except Exception as e:
            raise FingerprintError(f"timezone {tz_name!r} is not readable") from e
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def export_slot_utc(when: Any) -> str:
    """Export packs write slots as 'YYYY-MM-DD HH:MM CT' (Central time)."""
    if not isinstance(when, str):
        raise FingerprintError("export slot must be text")
    m = re.fullmatch(r"\s*(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}) CT\s*", when)
    if not m:
        raise FingerprintError(f"export slot {when!r} is not 'YYYY-MM-DD HH:MM CT'")
    return slot_utc(f"{m.group(1)}T{m.group(2)}:00", "America/Chicago")


# --------------------------------------------------------------------------- media
def _media(media: Iterable[Dict[str, Any]]) -> List[Dict[str, str]]:
    out = []
    for m in media or []:
        if not isinstance(m, dict):
            raise FingerprintError("media entry must be an object")
        kind, sha = m.get("type"), str(m.get("sha256") or "").lower()
        if kind not in ("image", "video"):
            raise FingerprintError("media type must be image or video")
        if not is_hex64(sha):
            raise FingerprintError("media sha256 is not a SHA-256 hex digest")
        out.append({"type": kind, "sha256": sha})
    return out          # order kept: the order is what the platform shows


_ZERNIO_MOVED_MEDIA = re.compile(r"https://media\.zernio\.com/media/(\d+_[0-9a-f]{16}_[A-Za-z0-9_.-]+)")
_ZERNIO_TEMP_MEDIA = "https://media.zernio.com/temp/"


def media_from_urls(media_items: Any, sha_for_url: Callable[[str], Optional[str]]
                    ) -> List[Dict[str, str]]:
    """mediaItems [{url, type}] -> [{type, sha256}] using the lock's own upload
    record. A URL the lock didn't upload and record is refused (S2-2)."""
    if media_items in (None, []):
        return []
    if not isinstance(media_items, list):
        raise FingerprintError("mediaItems must be a list")
    out = []
    for m in media_items:
        if not isinstance(m, dict) or not isinstance(m.get("url"), str):
            raise FingerprintError("mediaItems entry has no url")
        sha = sha_for_url(m["url"])
        if not is_hex64(sha):
            # Zernio moves an upload from /temp/ to /media/ when a post is created
            # (first seen Dec 27, 2026: every post of the first auto-post batch).
            # The name keeps Zernio's own time and random token, so the /temp/
            # record of that exact name is the same upload. Only that one move, on
            # Zernio's CDN host, is followed; anything else is still refused.
            alias = _ZERNIO_MOVED_MEDIA.fullmatch(m["url"])
            sha = sha_for_url(_ZERNIO_TEMP_MEDIA + alias.group(1)) if alias else None
        if not is_hex64(sha):
            raise FingerprintError("a media URL the lock did not upload and record (S2-2)")
        out.append({"type": m.get("type"), "sha256": sha})
    return _media(out)


# --------------------------------------------------------------------------- builders
def _text(value: Any, what: str, *, required: bool = False) -> Optional[str]:
    if value is None or value == "":
        if required:
            raise FingerprintError(f"{what} is required")
        return None
    if not isinstance(value, str):
        raise FingerprintError(f"{what} must be text")
    return value        # exactly as sent: no strip, no normalisation


def _plain(value: Any) -> Any:
    """platformSpecificData leaves: JSON types only, empties normalised away."""
    if isinstance(value, dict):
        out = {str(k): _plain(v) for k, v in value.items() if v not in (None, "", {}, [])}
        return out
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise FingerprintError("platform-specific data must be plain JSON")


def zernio_item(body: Dict[str, Any], *, profile_id: str,
                media: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The item for a Zernio create body (the lock's allow-listed fields). media is
    [{type, sha256}] in mediaItems order; the URLs never enter the fingerprint."""
    if not isinstance(body, dict):
        raise FingerprintError("body must be an object")
    unknown = sorted(set(body) - _ZERNIO_TOP)
    if unknown:
        raise FingerprintError(f"body has fields outside the allow-list: {unknown}")
    platforms = body.get("platforms")
    if not isinstance(platforms, list) or len(platforms) != 1 or not isinstance(platforms[0], dict):
        raise FingerprintError("an item is exactly one platform and one account")
    p = platforms[0]
    unknown = sorted(set(p) - _ZERNIO_PLATFORM)
    if unknown:
        raise FingerprintError(f"platform entry has fields outside the allow-list: {unknown}")
    account = p.get("accountId")
    if isinstance(account, dict):
        account = account.get("_id")
    if not isinstance(account, str) or not account:
        raise FingerprintError("accountId is required")
    if not isinstance(profile_id, str) or not profile_id:
        raise FingerprintError("the account's Zernio profile (the brand) is required")
    psd = p.get("platformSpecificData") or {}
    if not isinstance(psd, dict):
        raise FingerprintError("platformSpecificData must be an object")
    when = body.get("scheduledFor")
    return {
        "v": FINGERPRINT_VERSION, "road": "zernio",
        "target": {"brand": profile_id, "platform": _text(p.get("platform"), "platform",
                                                          required=True),
                   "account_id": account},
        "body": {"content": _text(body.get("content"), "content", required=True),
                 "platform_specific_content": _text(p.get("platformSpecificContent"),
                                                    "platformSpecificContent"),
                 "platform_specific_data": _plain(psd),
                 "media": _media(media)},
        "slot_utc": slot_utc(when, body.get("timezone")) if when not in (None, "") else "",
    }


# Z1 (Security): Zernio's copy of a post is read field by field. Only the fields
# our create sends are read into the fingerprint; only the server's own fields
# (ids, status, timestamps, platform results, analytics) are ignored. ANY other
# field that is not empty, at the top level, in a platform entry or in a media
# entry, raises: a title, tags, hashtags, mentions, a non-public visibility, alt
# text or anything unknown, added in the dashboard or by API. The post is then
# unproven, so R8 pulls it back and the approve call is refused.
_POST_READ = {"content", "platforms", "mediaItems", "scheduledFor", "timezone"}
_POST_SERVER = {"_id", "id", "__v", "userId", "status", "createdAt", "updatedAt",
                "publishedAt", "analytics", "platformResults", "profileId",
                "contentNotRetained",
                # Security ruling Z1b (2026-12-16), from the TP's read-only dry run on
                # real posts. crosspostingEnabled: Zernio's v2 migration notes say it
                # has no effect on publishing.
                "workspaceId", "publishingClaimedAt", "mediaCleanedAt", "lastEnqueuedAt",
                "origin", "crosspostingEnabled"}
# Z1b: post.metadata is read key by key. Only these two booleans are ignored; any
# other non-empty key raises (metadata.slot and metadata.brand included).
_METADATA_SERVER = {"usageCounted", "usageRefunded"}
# Zernio began setting post.metadata.approvalRequestedBy on requiresApproval posts
# (first seen Dec 27, 2026, on every pending_approval post of the first auto-post
# batch). It is the Zernio user id of the account that asked for approval: a
# 24-hex id, server-set, never published. It is ignored only in that shape;
# anything else under that key still raises (Z1b).
_METADATA_ID = {"approvalRequestedBy"}
_OBJECT_ID = re.compile(r"^[0-9a-f]{24}$")
# Z1b: post.recycling. gapFreq is ignored only while enabled is false or absent.
_RECYCLING_IDLE = {"gapFreq"}
# Z1b: never ignored. Each raises when non-empty (false counts as empty). These
# are listed so no later edit moves them into a SERVER set by accident.
_POST_MUST_BE_EMPTY = {"title", "tags"}
_MEDIA_MUST_BE_EMPTY = {"thumbnail", "instagramThumbnail", "subtitles", "altText"}
_ENTRY_MUST_BE_EMPTY = {"isTrialReel", "trialGraduationStrategy"}
_ENTRY_READ = {"platform", "accountId", "platformSpecificData", "platformSpecificContent",
               "customContent", "customMedia", "scheduledFor"}
_ENTRY_SERVER = {"_id", "id", "status", "platformPostId", "platformPostUrl", "publishedAt",
                 "removedFromPlatformAt",
                 "publishAttempts", "publishRetries", "errorMessage", "errorCategory",
                 "errorSource", "platformError", "analytics", "createdAt", "updatedAt",
                 "profileId", "contentHash"}                              # Z1b
_MEDIA_READ = {"url", "type"}
_MEDIA_SERVER = {"_id", "id", "fileId", "filename", "size", "mimeType", "accountId",
                 "tiktokProcessed"}


def _empty(v: Any) -> bool:
    if v is None or v is False or v == "" or (isinstance(v, (int, float)) and v == 0
                                                 and not isinstance(v, bool)):
        return True
    if isinstance(v, dict):
        return all(_empty(x) for x in v.values())
    if isinstance(v, list):
        return all(_empty(x) for x in v)
    return False


def _refuse_metadata(v: Any) -> None:
    """Z1b: post.metadata may carry only usageCounted and usageRefunded, as
    booleans, and approvalRequestedBy as a 24-hex Zernio user id. Any other
    non-empty key or shape, or a non-object, raises."""
    if _empty(v):
        return
    if not isinstance(v, dict):
        raise FingerprintError("Zernio's copy carries post.metadata that isn't an object (Z1)")
    for k, x in v.items():
        if k in _METADATA_SERVER and isinstance(x, bool):
            continue
        if k in _METADATA_ID and isinstance(x, str) and _OBJECT_ID.match(x):
            continue
        if _empty(x):
            continue
        raise FingerprintError(f"Zernio's copy carries a field the gate never sends: "
                               f"post.metadata.{k} (Z1)")


def _refuse_recycling(v: Any) -> None:
    """Z1b: post.recycling is ignored only while enabled is false or absent, and
    then only gapFreq may be set. enabled true, or any other non-empty key, raises."""
    if _empty(v):
        return
    if not isinstance(v, dict):
        raise FingerprintError("Zernio's copy carries post.recycling that isn't an object (Z1)")
    if v.get("enabled") not in (None, False):
        raise FingerprintError("Zernio's copy has recycling switched on: post.recycling.enabled (Z1)")
    for k, x in v.items():
        if k == "enabled" or k in _RECYCLING_IDLE or _empty(x):
            continue
        raise FingerprintError(f"Zernio's copy carries a field the gate never sends: "
                               f"post.recycling.{k} (Z1)")


def _refuse_extra(obj: Dict[str, Any], read: set, server: set, where: str) -> None:
    must_be_empty = {"post": _POST_MUST_BE_EMPTY, "platform": _ENTRY_MUST_BE_EMPTY,
                     "media": _MEDIA_MUST_BE_EMPTY}[where]
    for k, v in obj.items():
        if k in must_be_empty:
            if not _empty(v):
                raise FingerprintError(f"Zernio's copy carries a field the gate never "
                                       f"sends: {where}.{k} (Z1)")
            continue
        if where == "post" and k == "metadata":
            _refuse_metadata(v)
            continue
        if where == "post" and k == "recycling":
            _refuse_recycling(v)
            continue
        if k in read or k in server or _empty(v):
            continue
        if where == "post" and k == "visibility" and v == "public":
            continue            # the default: an explicit "public" changes nothing public
        if where == "post" and k == "requiresApproval" and v is True:
            continue            # the gate's own create flag (an excluded field, D2)
        raise FingerprintError(f"Zernio's copy carries a field the gate never sends: "
                               f"{where}.{k} (Z1)")


def zernio_body_from_post(post: Dict[str, Any]) -> Dict[str, Any]:
    """Zernio's own copy of a post (GET shape) -> the create-body shape, so the
    checker and the release work the fingerprint out from what Zernio holds.
    Anything content-bearing that our create never sends (custom media, extra
    platforms) is kept, so it can't match and the post stays unproven, and any
    public field outside the read list raises (Z1)."""
    if isinstance(post, dict) and isinstance(post.get("post"), dict):
        post = post["post"]
    if not isinstance(post, dict):
        raise FingerprintError("Zernio post is not an object")
    _refuse_extra(post, _POST_READ, _POST_SERVER, "post")
    platforms = []
    for e in post.get("platforms") or []:
        if not isinstance(e, dict):
            raise FingerprintError("Zernio platform entry is not an object")
        _refuse_extra(e, _ENTRY_READ, _ENTRY_SERVER, "platform")
        aid = e.get("accountId")
        if isinstance(aid, dict):
            aid = aid.get("_id")
        entry: Dict[str, Any] = {"platform": e.get("platform"), "accountId": aid}
        if e.get("platformSpecificData"):
            entry["platformSpecificData"] = e["platformSpecificData"]
        override = e.get("platformSpecificContent") or e.get("customContent")
        if override:
            entry["platformSpecificContent"] = override
        if e.get("customMedia"):
            raise FingerprintError("the post carries per-platform media the gate never sends")
        if e.get("scheduledFor") and post.get("scheduledFor") and \
                slot_utc(e["scheduledFor"], post.get("timezone")) != \
                slot_utc(post["scheduledFor"], post.get("timezone")):
            raise FingerprintError("a platform entry has its own time the gate never sends (Z1)")
        if e.get("scheduledFor") and not post.get("scheduledFor"):
            raise FingerprintError("a platform entry has its own time the gate never sends (Z1)")
        platforms.append(entry)
    body: Dict[str, Any] = {"content": post.get("content"), "platforms": platforms}
    if post.get("mediaItems"):
        items = []
        for m in post["mediaItems"]:
            if not isinstance(m, dict):
                raise FingerprintError("Zernio media entry is not an object")
            _refuse_extra(m, _MEDIA_READ, _MEDIA_SERVER, "media")
            items.append({"url": m.get("url"), "type": m.get("type")})
        body["mediaItems"] = items
    if post.get("scheduledFor"):
        body["scheduledFor"] = post["scheduledFor"]
        if post.get("timezone"):
            body["timezone"] = post["timezone"]
    return body


def export_item(*, brand: str, platform: str, text: str, first_comment: Optional[str],
                image_sha256s: List[str], when: str) -> Dict[str, Any]:
    """The item for one export-pack entry. Images are hashed from the bytes that
    will be written next to POSTS.md."""
    return {
        "v": FINGERPRINT_VERSION, "road": "export",
        "target": {"brand": _text(brand, "brand", required=True),
                   "platform": _text(platform, "platform", required=True)},
        "body": {"text": _text(text, "text", required=True),
                 "first_comment": _text(first_comment, "first_comment"),
                 "media": _media([{"type": "image", "sha256": s} for s in image_sha256s or []])},
        "slot_utc": export_slot_utc(when),
    }


def reply_item(*, brand: str, kind: str, platform: str, account_id: str, thread_id: str,
               in_reply_to: str, inbound_text: str, message: str,
               comment_id: Optional[str] = None) -> Dict[str, Any]:
    """The item for one reply. The inbound message it answers is part of it, so a
    new inbound message is a new item (section 4)."""
    if kind not in REPLY_KINDS:
        raise FingerprintError(f"reply kind must be one of {REPLY_KINDS}")
    return {
        "v": FINGERPRINT_VERSION, "road": "reply",
        "target": {"brand": _text(brand, "brand", required=True), "kind": kind,
                   "platform": _text(platform, "platform", required=True),
                   "account_id": _text(account_id, "account_id", required=True),
                   "thread_id": _text(thread_id, "thread_id", required=True),
                   "comment_id": _text(comment_id, "comment_id"),
                   "in_reply_to": _text(in_reply_to, "in_reply_to", required=True)},
        "body": {"message": _text(message, "message", required=True),
                 "inbound_text": _text(inbound_text, "inbound_text") or "",
                 "media": []},          # ruling 3: imageless is explicit, never missing
        "slot_utc": "",
    }


# --------------------------------------------------------------------------- challenges
def approval_challenge(*, item_ids: List[str], fingerprints: List[str], nonce: str,
                       expiry: str) -> bytes:
    """A1: SHA-256 over the item IDs, their fingerprints, a single-use server nonce
    and an expiry. The server always works this out again itself, from the current
    packet, never from anything the browser sends back."""
    if not item_ids or len(item_ids) != len(fingerprints):
        raise FingerprintError("one fingerprint per item")
    if not all(is_hex64(f) for f in fingerprints):
        raise FingerprintError("fingerprints must be SHA-256 hex digests")
    return hashlib.sha256(canonical_json({
        "v": FINGERPRINT_VERSION, "purpose": "approve", "item_ids": list(item_ids),
        "fingerprints": list(fingerprints), "nonce": nonce, "expiry": expiry})).digest()


def signin_challenge(*, nonce: str, expiry: str) -> bytes:
    """5.3: a sign-in assertion signs this. Its purpose field differs from an
    approval's, so a sign-in can never be replayed as an approval."""
    return hashlib.sha256(canonical_json({
        "v": FINGERPRINT_VERSION, "purpose": "signin", "nonce": nonce,
        "expiry": expiry})).digest()
