"""tools/zernio_lock.py: THE lock. The only door from paperclip to Zernio.

Studio Social approval gate, steps 1 and 2 (spec R1 to R5, agent-gateway
team/next/cto-spec-studio-social-gate-step-1-2026-12-14.md, and step 2's
team/next/cto-spec-studio-social-gate-step-2-2026-12-14.md, A5, S2-2, S2-D, S2-E).

Every call paperclip makes to the Zernio API goes through call() in this file.
No other file may contain Zernio's API host, a posts or review path, or an
import of the zernio SDK (tests/test_social_gate_lock.py fails the suite if one
does). Both clients use this module: tools/zernio.py and
services/distribution/zernio_client.py.

The lock is a CLOSED ALLOW-LIST:
  * GET is allowed (reads only, no body, flat params, no "approv" in the path).
  * No write carries query params.
  * A write is allowed only if it is on WRITE_ALLOW_LIST below, with exactly the
    body fields named there. An unknown method, path or field is refused.
  * Everything else is refused, including DM and comment sends (R11), updates,
    deletes, approvals, profile and connection changes.
Adding a write to the list is a gate change: Security reviews it and Michael
gives the merge yes.

What the lock enforces on the writes it allows:
  * create a post (POST /posts): refused if it carries publishNow, isDraft,
    queuedFromProfile, status, an approval field or requiresApproval other than
    true, in any spelling and at any depth (R3); refused if scheduledFor is in the
    past or unreadable (R3); refused without a complete gate record (R5). When it
    goes, requiresApproval is set to true AFTER the caller's fields are merged
    (R2), so Zernio holds it as pending_approval until Michael approves it.
  * review a post (POST /posts/{id}/review): "reject" only. Any field or value
    that says approve or approved, in any letter case, is refused (R4, K3).
  * media upload: POST /media/presign, then PUT of the bytes to the uploadUrl
    that presign call returned (upload_media below).

Step 2 adds:
  * S2-2, image bytes: upload_media hashes the bytes it sends and records the URL
    and SHA-256. A create's mediaItems may carry only URLs this lock uploaded in
    the current gate_run(); the record (R5) is found by the fingerprint the lock
    works out itself from the body and those hashes, never by an id the caller
    gives.
  * BOUND_WRITE_LIST: five writes outside the general allow-list, each with one
    exact method, path and body, each callable from ONE named function only
    (checked at run time on the caller's frame, and by tests/test_social_gate_static.py):
    the approve review (A5, only verify_and_release, after Michael's signature),
    the checker's status-only pull-back to draft (S2-D), and the two reply sends
    (R11, only verify_and_release). The general allow-list still refuses all of them. The
    fifth is the approve review after the release rules pass (release_by_rules).

R2: no function here takes an argument that changes the outcome (no force, no
skip, no gate_passed, no approval flag), and the lock reads no brand YAML, env
var or database row to decide. The only env var it reads is ZERNIO_API_KEY, to
authenticate an allowed call.
"""
from __future__ import annotations

import copy
import hashlib
import logging
import os
import re
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timezone as _tz
from typing import Any, Dict, List, Optional
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import requests

from services.errors import ServiceCallError, ServiceError

logger = logging.getLogger(__name__)

API_BASE = "https://zernio.com/api/v1"

# The closed write allow-list: (method, exact path pattern, what it is).
WRITE_ALLOW_LIST = (
    ("POST", re.compile(r"^/posts$"), "create_post"),
    ("POST", re.compile(r"^/posts/[A-Za-z0-9_-]+/review$"), "review_reject"),
    ("POST", re.compile(r"^/media/presign$"), "media_presign"),
)

# Create body: the only fields a caller may send. Everything else is refused.
_CREATE_TOP = {"content", "platforms", "mediaItems", "scheduledFor", "timezone",
               "requiresApproval"}
_CREATE_PLATFORM = {"platform", "accountId", "platformSpecificData",
                    "platformSpecificContent"}
_CREATE_PSD = {"firstComment", "callToAction", "topicType"}
_CREATE_CTA = {"type", "url"}
_CREATE_MEDIA = {"url", "type"}
_REVIEW_FIELDS = {"decision", "comment"}
_PRESIGN_FIELDS = {"filename", "contentType"}

# Keys refused anywhere in a write body, in any spelling (compared after
# lowercasing and dropping everything but letters and digits).
_FORBIDDEN_KEYS = {"publishnow", "isdraft", "queuedfromprofile", "status",
                   "approve", "approved", "approval", "approvedby", "reviewer",
                   "review", "publish", "published", "publishat"}

_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
_APPROVE_RE = re.compile(r"approv", re.I)


class ZernioLockRefused(ServiceCallError):
    """The approval gate refused this Zernio call. Nothing was sent."""

    def __init__(self, operation: str, reason: str):
        self.reason = reason
        super().__init__(ServiceError(
            provider="zernio_lock", operation=operation,
            message=f"refused by the approval gate: {reason}",
            status_code=None, retryable=False))


# --------------------------------------------------------------------------- key
_api_key_override: Optional[str] = None


def use_api_key(key: Optional[str]) -> None:
    """Switch the key for a partner account, or None for the default. Which key
    is used never changes what the lock allows."""
    global _api_key_override
    _api_key_override = (key or "").strip() or None


def _api_key() -> str:
    if _api_key_override:
        return _api_key_override
    return (os.getenv("ZERNIO_API_KEY") or "").strip()


# --------------------------------------------------------------------------- checks
def _norm_key(k: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


def _walk(obj: Any, path: str = ""):
    """Yield (path, key, value) for every dict key at any depth."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            here = f"{path}.{k}" if path else str(k)
            yield here, k, v
            yield from _walk(v, here)
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from _walk(v, f"{path}[{i}]")


def _strings(obj: Any):
    """Every key and every string value, at any depth."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)
    elif isinstance(obj, str):
        yield obj


def _now() -> datetime:
    return datetime.now(_tz.utc)


def _check_path(op: str, method: str, path: Any) -> str:
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        raise ZernioLockRefused(op, "path must be a relative API path starting with one '/'")
    decoded = path
    for _ in range(3):
        decoded = unquote(decoded)
    bad = ("://", "\\", "@", "#", "..")
    if any(b in decoded for b in bad) or any(ch.isspace() or ord(ch) < 32 for ch in decoded):
        raise ZernioLockRefused(op, "path is not a plain API path")
    if _APPROVE_RE.search(decoded):
        # Any method, any case, any encoding (R4, K3, Security P4).
        raise ZernioLockRefused(op, "approve is refused in every form (R4)")
    if method != "GET" and ("%" in path or "?" in path):
        raise ZernioLockRefused(op, "a write path may not carry encoding or a query")
    return decoded


def _refuse_forbidden_keys(op: str, body: Any, *, top_level_requires_ok: bool) -> None:
    for where, k, v in _walk(body):
        nk = _norm_key(k)
        if nk == "requiresapproval":
            if top_level_requires_ok and where == str(k) and v is True:
                continue
            raise ZernioLockRefused(op, f"field {where} may not be set by a caller "
                                        "(only requiresApproval: true at the top of a create)")
        if nk in _FORBIDDEN_KEYS:
            raise ZernioLockRefused(op, f"field {where} is refused (R3)")


def _only_fields(op: str, obj: Any, allowed: set, where: str) -> Dict[str, Any]:
    if not isinstance(obj, dict):
        raise ZernioLockRefused(op, f"{where} must be an object")
    extra = sorted(str(k) for k in obj if k not in allowed)
    if extra:
        raise ZernioLockRefused(op, f"{where} has fields not on the allow-list: {extra}")
    return obj


def _check_scheduled_for(op: str, when: Any, tz_name: Any) -> None:
    if not isinstance(when, str) or not when.strip():
        raise ZernioLockRefused(op, "scheduledFor must be an ISO 8601 string")
    try:
        dt = datetime.fromisoformat(when.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ZernioLockRefused(op, f"scheduledFor {when!r} is not readable")
    if dt.tzinfo is None:
        try:
            dt = dt.replace(tzinfo=ZoneInfo(tz_name if isinstance(tz_name, str) and tz_name else "UTC"))
        except Exception:
            raise ZernioLockRefused(op, f"timezone {tz_name!r} is not readable")
    if dt <= _now():
        raise ZernioLockRefused(op, f"scheduledFor {when!r} is in the past")


def _build_create_body(body: Any) -> Dict[str, Any]:
    """THE single function that builds every Zernio post request (R1). Refuses,
    never fixes (R3). Returns the body that will be sent, with
    requiresApproval: true set after the caller's fields are merged (R2)."""
    op = "POST /posts"
    if not isinstance(body, dict):
        raise ZernioLockRefused(op, "create body must be an object")
    _refuse_forbidden_keys(op, body, top_level_requires_ok=True)
    _only_fields(op, body, _CREATE_TOP, "create body")

    content = body.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ZernioLockRefused(op, "content must be non-empty text")
    platforms = body.get("platforms")
    if not isinstance(platforms, list) or not platforms:
        raise ZernioLockRefused(op, "platforms must be a non-empty list")
    for i, p in enumerate(platforms):
        _only_fields(op, p, _CREATE_PLATFORM, f"platforms[{i}]")
        if not isinstance(p.get("platform"), str) or not p["platform"]:
            raise ZernioLockRefused(op, f"platforms[{i}].platform must be text")
        if "accountId" in p and not isinstance(p["accountId"], str):
            raise ZernioLockRefused(op, f"platforms[{i}].accountId must be text")
        if "platformSpecificContent" in p and not isinstance(p["platformSpecificContent"], str):
            raise ZernioLockRefused(op, f"platforms[{i}].platformSpecificContent must be text")
        if "platformSpecificData" in p:
            psd = _only_fields(op, p["platformSpecificData"], _CREATE_PSD,
                               f"platforms[{i}].platformSpecificData")
            if "firstComment" in psd and not isinstance(psd["firstComment"], str):
                raise ZernioLockRefused(op, "firstComment must be text")
            if "topicType" in psd and not isinstance(psd["topicType"], str):
                raise ZernioLockRefused(op, "topicType must be text")
            if "callToAction" in psd:
                cta = _only_fields(op, psd["callToAction"], _CREATE_CTA,
                                   f"platforms[{i}].platformSpecificData.callToAction")
                for leaf in ("type", "url"):
                    if leaf in cta and not isinstance(cta[leaf], str):
                        raise ZernioLockRefused(op, f"callToAction.{leaf} must be text")
    media = body.get("mediaItems", [])
    if not isinstance(media, list):
        raise ZernioLockRefused(op, "mediaItems must be a list")
    for i, m in enumerate(media):
        _only_fields(op, m, _CREATE_MEDIA, f"mediaItems[{i}]")
        if not isinstance(m.get("url"), str) or not m["url"].startswith("https://"):
            raise ZernioLockRefused(op, f"mediaItems[{i}].url must be an https URL")
        if m.get("type") not in ("image", "video"):
            raise ZernioLockRefused(op, f"mediaItems[{i}].type must be image or video")
    if "timezone" in body and not isinstance(body["timezone"], str):
        raise ZernioLockRefused(op, "timezone must be text")
    if "scheduledFor" in body:
        _check_scheduled_for(op, body["scheduledFor"], body.get("timezone"))

    # S2-2: every image is fingerprinted from bytes this lock hashed itself, in this
    # run, when it uploaded them. A mediaItems URL it didn't upload is refused.
    from services import social_gate_fingerprint as F
    if "mediaItems" in body and not body["mediaItems"]:
        # Ruling 3: an imageless post carries no mediaItems at all.
        raise ZernioLockRefused(op, "an imageless post carries no mediaItems (S2-2)")
    try:
        media = F.media_from_urls(body.get("mediaItems"), _run_upload_sha)
    except F.FingerprintError as e:
        raise ZernioLockRefused(op, f"media refused (S2-2): {e}")

    # R5: a complete gate record for this exact post, or no post. The record is found
    # by the fingerprint worked out from this outgoing body (S2-3), among packets
    # paperclip itself read from avo-telemetry, never from anything a caller passes.
    from services import social_gate_record as gr
    record = gr.find_record_for_post(copy.deepcopy(body), copy.deepcopy(media))
    if not isinstance(record, dict):
        raise ZernioLockRefused(op, "no Iris gate record for this post (R5)")
    try:
        body_wo_media = {k: v for k, v in body.items() if k != "mediaItems"}
        expected = F.fingerprint(F.zernio_item(
            body_wo_media, profile_id=str(record.get("profile_id") or ""), media=media))
    except F.FingerprintError as e:
        raise ZernioLockRefused(op, f"gate record incomplete (R5): {e}")
    problems = gr.record_problems(record, expected_packet_fingerprint=expected,
                                  image_sha256s=[m["sha256"] for m in media])
    if problems:
        raise ZernioLockRefused(op, "gate record incomplete (R5): " + "; ".join(problems))

    out = copy.deepcopy(body)
    out["requiresApproval"] = True      # set AFTER merging caller fields (R2)
    if any(_norm_key(k) == "publishnow" for _, k, _ in _walk(out)):
        raise ZernioLockRefused(op, "never send requiresApproval and publishNow together")
    return out


def _build_review_body(op: str, body: Any) -> Dict[str, Any]:
    _only_fields(op, body, _REVIEW_FIELDS, "review body")
    for s in _strings(body):
        if _APPROVE_RE.search(s):
            raise ZernioLockRefused(op, "approve is refused in every form (R4)")
    if body.get("decision") != "reject":
        raise ZernioLockRefused(op, "a review may only send decision 'reject' (R4)")
    if "comment" in body and not isinstance(body["comment"], str):
        raise ZernioLockRefused(op, "comment must be text")
    return copy.deepcopy(body)


def _build_presign_body(op: str, body: Any) -> Dict[str, Any]:
    _only_fields(op, body, _PRESIGN_FIELDS, "presign body")
    if not all(isinstance(body.get(k), str) and body.get(k) for k in _PRESIGN_FIELDS):
        raise ZernioLockRefused(op, "presign needs filename and contentType as text")
    return copy.deepcopy(body)


def _check_params(op: str, method: str, params: Any) -> None:
    """Query params never ride on a write (Security P1): a write is decided on its
    method, path and body alone. A GET's params are flat text or numbers."""
    if params in (None, {}):
        return
    if method != "GET":
        raise ZernioLockRefused(op, "a write may not carry query params")
    if not isinstance(params, dict):
        raise ZernioLockRefused(op, "params must be an object")
    for k, v in params.items():
        if not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, (str, int, float)):
            raise ZernioLockRefused(op, f"param {k!r} must be flat text or a number")


def check(method: Any, path: Any, body: Any = None,
          params: Any = None) -> Optional[Dict[str, Any]]:
    """Decide a call without sending it. Returns the body to send, or raises
    ZernioLockRefused. Public so tests and reviewers can probe the rules."""
    m = method.upper() if isinstance(method, str) else ""
    op = f"{m or method} {path}"
    if m not in _METHODS:
        raise ZernioLockRefused(op, f"method {method!r} is not allowed")
    decoded = _check_path(op, m, path)
    _check_params(op, m, params)
    if m == "GET":
        if body not in (None, {}):
            raise ZernioLockRefused(op, "a GET carries no body")
        return None
    for allowed_method, pattern, kind in WRITE_ALLOW_LIST:
        if m == allowed_method and pattern.match(decoded):
            if kind == "create_post":
                return _build_create_body(body)
            if kind == "review_reject":
                return _build_review_body(op, body)
            if kind == "media_presign":
                return _build_presign_body(op, body)
    raise ZernioLockRefused(op, "this write is not on the allow-list (R1)")


# --------------------------------------------------------------------------- transport
def _send(method: str, url: str, **kwargs: Any) -> requests.Response:
    """The one HTTP call. Tests replace this with a fake; nothing else sends."""
    return requests.request(method, url, **kwargs)


def _service_error(op: str, message: str, *, status_code: Optional[int] = None,
                   retryable: bool = False) -> ServiceCallError:
    return ServiceCallError(ServiceError(provider="zernio", operation=op, message=message,
                                         status_code=status_code, retryable=retryable))


def call(method: str, path: str, body: Optional[Dict[str, Any]] = None, *,
         params: Optional[Dict[str, Any]] = None, timeout: int = 30) -> Dict[str, Any]:
    """The only door to the Zernio API. Checks first, then sends."""
    op = f"{method} {path}"
    try:
        send_body = check(method, path, body, params)
    except ZernioLockRefused as e:
        logger.warning("[zernio-lock] REFUSED %s: %s", op, e.reason)
        raise
    return _transport(op, method, path, send_body, params, timeout)


def _transport(op: str, method: str, path: str, send_body: Optional[Dict[str, Any]],
               params: Optional[Dict[str, Any]], timeout: int) -> Dict[str, Any]:
    """Send a call the lock has already decided. Only call() and _bound_call() use it."""
    key = _api_key()
    if not key:
        raise _service_error(op, "Zernio API key not configured. Set ZERNIO_API_KEY.")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    kwargs: Dict[str, Any] = {"headers": headers, "timeout": timeout}
    if params:
        kwargs["params"] = params
    if send_body is not None:
        kwargs["json"] = send_body
    try:
        resp = _send(method.upper(), API_BASE + path, **kwargs)
        resp.raise_for_status()
        return resp.json() if resp.text else {}
    except requests.exceptions.HTTPError as e:
        code = e.response.status_code
        if code == 401:
            raise _service_error(op, "Zernio authentication failed. Check ZERNIO_API_KEY.",
                                 status_code=code)
        if code == 429:
            raise _service_error(op, "Zernio rate limit exceeded. Try again later.",
                                 status_code=code, retryable=True)
        raise _service_error(op, f"Zernio API error ({code}): {e.response.text}",
                             status_code=code, retryable=code >= 500)
    except requests.exceptions.RequestException as e:
        raise _service_error(op, f"Zernio API request failed: {e}", retryable=True)


def get(path: str, params: Optional[Dict[str, Any]] = None, timeout: int = 30) -> Dict[str, Any]:
    """Read-only convenience for GET callers."""
    return call("GET", path, None, params=params, timeout=timeout)


# --------------------------------------------------------------------------- posts
def _post_path(post_id: str, suffix: str = "") -> str:
    pid = str(post_id or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", pid):
        raise ZernioLockRefused(f"post {pid!r}", "post id is not a plain id")
    return f"/posts/{pid}{suffix}"


def create_post(body: Dict[str, Any]) -> Dict[str, Any]:
    """Create a post. It is created as pending_approval or not at all."""
    return call("POST", "/posts", body)


def list_posts(profile_id: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
    if profile_id:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", str(profile_id)):
            raise ZernioLockRefused("list posts", "profile id is not a plain id")
        return call("GET", f"/profiles/{profile_id}/posts", params={"limit": int(limit)})
    return call("GET", "/posts", params={"limit": int(limit)})


def get_post(post_id: str) -> Dict[str, Any]:
    return call("GET", _post_path(post_id))


def update_post(post_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Not on the allow-list: an update can turn a draft into a scheduled or live
    post with no review, so every update is refused (R3, K3)."""
    return call("PUT", _post_path(post_id), body)


def delete_post(post_id: str) -> Dict[str, Any]:
    """Not on the allow-list (no caller uses it today)."""
    return call("DELETE", _post_path(post_id))


def reject_post(post_id: str, comment: str = "") -> Dict[str, Any]:
    """Send a review with decision "reject" (R4). Field names follow Zernio's
    review docs as read in step 0; the step 2 checker confirms them before use."""
    body: Dict[str, Any] = {"decision": "reject"}
    if comment:
        body["comment"] = comment
    return call("POST", _post_path(post_id, "/review"), body)


# --------------------------------------------------------------------------- media
# S2-2: the uploads this lock made in the current gate run, URL -> SHA-256 of the
# exact bytes it sent. Per thread, so two runs never share one.
_RUN = threading.local()


@contextmanager
def gate_run():
    """One gate run: uploads made inside it are the only media a create in it may
    carry (S2-2). Leaving the run forgets them."""
    prev = getattr(_RUN, "uploads", None)
    _RUN.uploads = {}
    try:
        yield
    finally:
        _RUN.uploads = prev


def _run_upload_sha(url: str) -> Optional[str]:
    uploads = getattr(_RUN, "uploads", None)
    return uploads.get(url) if isinstance(uploads, dict) else None


def upload_media(file_bytes: bytes, filename: str, mime_type: str = "image/png") -> str:
    """Presign, then PUT the bytes to the uploadUrl that presign returned. The PUT
    goes only to that URL, and only from here. Returns the public CDN URL.

    S2-2: the bytes are hashed here, in memory, and the URL and SHA-256 are recorded:
    in the current gate run (what a create may carry) and in the gate's uploads
    table (what the checker and the release read later). If the record can't be
    written, the URL is not usable in this run."""
    presign = call("POST", "/media/presign", {"filename": filename, "contentType": mime_type})
    upload_url = presign.get("uploadUrl") if isinstance(presign, dict) else None
    public_url = presign.get("publicUrl") if isinstance(presign, dict) else None
    if not upload_url or not public_url:
        raise _service_error("media_presign",
                             "Zernio presign response missing uploadUrl or publicUrl",
                             status_code=200)
    if not str(upload_url).startswith("https://"):
        raise ZernioLockRefused("media_upload", "presigned uploadUrl is not https")
    try:
        resp = _send("PUT", upload_url, data=file_bytes,
                     headers={"Content-Type": mime_type}, timeout=60)
        resp.raise_for_status()
    except requests.exceptions.RequestException as e:
        raise _service_error("media_upload", f"Failed to PUT media to presigned URL: {e}",
                             retryable=True)
    logger.info("[zernio-lock] media uploaded: %s (%d bytes)", public_url, len(file_bytes))
    sha = hashlib.sha256(file_bytes).hexdigest()
    try:
        from services.social_gate_db import get_db
        get_db().record_upload(str(public_url), sha, _now())
    except Exception as e:  # noqa: BLE001 - recorded below as unusable, never silent
        logger.error("[zernio-lock] upload record not written; this URL can't be used "
                     "in a post: %s", type(e).__name__)
        return public_url
    uploads = getattr(_RUN, "uploads", None)
    if isinstance(uploads, dict):
        uploads[str(public_url)] = sha
    return public_url


# --------------------------------------------------------------------------- bound writes
# Writes that are on the allow-list ONLY for one named function each. The generic
# door (call) refuses all of them. Each is reachable only through _bound_call,
# which checks at run time that its caller's caller is the named function, and a
# static test lists every reference to these functions. Changing this list is a
# gate change.
#   approve        A5 / S2-E: POST /posts/{id}/review {"decision": "approve"},
#                  only from social_gate_release.verify_and_release(), after a valid
#                  signature for that post's current fingerprint.
#   approve_rules  The same review call, only from
#                  social_gate_release.release_by_rules(), after every release rule
#                  passed for that post's current fingerprint.
#   pull_back      S2-D: PUT /posts/{id} {"isDraft": true}, status only (no text,
#                  media or schedule field), only from the checker's
#                  social_gate_checker.pull_back_to_draft().
#   reply_dm       R11 after approval: POST /inbox/conversations/{id}/messages
#                  {"accountId", "message"}, only from verify_and_release().
#   reply_comment  R11 after approval: POST /inbox/comments/{postId}
#                  {"accountId", "message", "commentId"}, only from verify_and_release().
BOUND_WRITE_LIST = (
    ("approve", "POST", re.compile(r"^/posts/[A-Za-z0-9_-]+/review$"),
     {"decision"}, ("services.social_gate_release", "verify_and_release")),
    ("approve_rules", "POST", re.compile(r"^/posts/[A-Za-z0-9_-]+/review$"),
     {"decision"}, ("services.social_gate_release", "release_by_rules")),
    ("pull_back", "PUT", re.compile(r"^/posts/[A-Za-z0-9_-]+$"),
     {"isDraft"}, ("services.social_gate_checker", "pull_back_to_draft")),
    ("reply_dm", "POST", re.compile(r"^/inbox/conversations/[A-Za-z0-9_-]+/messages$"),
     {"accountId", "message"}, ("services.social_gate_release", "verify_and_release")),
    ("reply_comment", "POST", re.compile(r"^/inbox/comments/[A-Za-z0-9_-]+$"),
     {"accountId", "message", "commentId"},
     ("services.social_gate_release", "verify_and_release")),
)


def check_bound(kind: str, method: str, path: str, body: Any) -> Dict[str, Any]:
    """Decide one bound write's method, path and body. Public so tests can probe it."""
    op = f"{method} {path}"
    entry = next((e for e in BOUND_WRITE_LIST if e[0] == kind), None)
    if entry is None:
        raise ZernioLockRefused(op, f"{kind!r} is not a bound write")
    _, m, pattern, fields, _owner = entry
    if method != m or not isinstance(path, str) or not pattern.match(path):
        raise ZernioLockRefused(op, f"{kind} allows only {m} on its own path")
    if not isinstance(body, dict) or set(body) != fields:
        raise ZernioLockRefused(op, f"{kind} body must be exactly {sorted(fields)}")
    if kind in ("approve", "approve_rules") and body["decision"] != "approve":
        raise ZernioLockRefused(op, "the approve entry sends decision 'approve' only")
    if kind == "pull_back" and body["isDraft"] is not True:
        raise ZernioLockRefused(op, "the pull-back entry sends isDraft: true only (S2-D)")
    if kind in ("reply_dm", "reply_comment"):
        for k in fields:
            if not isinstance(body[k], str) or not body[k]:
                raise ZernioLockRefused(op, f"{k} must be non-empty text")
    return copy.deepcopy(body)


def _bound_call(kind: str, method: str, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
    op = f"{method} {path}"
    entry = next((e for e in BOUND_WRITE_LIST if e[0] == kind), None)
    caller = sys._getframe(2)
    owner = entry[4] if entry else ("", "")
    if not (caller.f_globals.get("__name__") == owner[0] and caller.f_code.co_name == owner[1]):
        logger.warning("[zernio-lock] REFUSED %s: %s called from outside %s", op, kind, owner[1])
        raise ZernioLockRefused(op, f"{kind} is reachable only from {owner[0]}.{owner[1]}")
    send_body = check_bound(kind, method, path, body)
    return _transport(op, method, path, send_body, None, 30)


def approve_post(post_id: str) -> Dict[str, Any]:
    """A5: the one approve call. Only verify_and_release() may call this."""
    return _bound_call("approve", "POST", _post_path(post_id, "/review"),
                       {"decision": "approve"})


def approve_post_by_rules(post_id: str) -> Dict[str, Any]:
    """The approve call after the release rules passed. Only release_by_rules()."""
    return _bound_call("approve_rules", "POST", _post_path(post_id, "/review"),
                       {"decision": "approve"})


def pull_back_post(post_id: str) -> Dict[str, Any]:
    """S2-D: back to draft, status only. Only the checker's pull_back_to_draft()."""
    return _bound_call("pull_back", "PUT", _post_path(post_id), {"isDraft": True})


def send_dm_reply(conversation_id: str, account_id: str, message: str) -> Dict[str, Any]:
    """An approved DM reply. Only verify_and_release() may call this."""
    cid = str(conversation_id or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", cid):
        raise ZernioLockRefused("reply_dm", "conversation id is not a plain id")
    return _bound_call("reply_dm", "POST", f"/inbox/conversations/{cid}/messages",
                       {"accountId": account_id, "message": message})


def send_comment_reply(post_id: str, account_id: str, comment_id: str,
                       message: str) -> Dict[str, Any]:
    """An approved comment reply. Only verify_and_release() may call this."""
    pid = str(post_id or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", pid):
        raise ZernioLockRefused("reply_comment", "post id is not a plain id")
    return _bound_call("reply_comment", "POST", f"/inbox/comments/{pid}",
                       {"accountId": account_id, "message": message, "commentId": comment_id})


# --------------------------------------------------------------------------- reads the gate uses
def list_profiles() -> List[Dict[str, Any]]:
    data = call("GET", "/profiles")
    profiles = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(profiles, list):
        raise _service_error("list_profiles", "Zernio returned no profile list", status_code=200)
    return profiles


def list_profile_posts(profile_id: str, status: str, limit: int = 500) -> Dict[str, Any]:
    """Posts of one profile in one status, read live (G5)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(profile_id or "")):
        raise ZernioLockRefused("list posts", "profile id is not a plain id")
    return call("GET", "/posts", params={"profileId": str(profile_id), "status": str(status),
                                         "limit": int(limit)})


def get_account(account_id: str) -> Dict[str, Any]:
    aid = str(account_id or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", aid):
        raise ZernioLockRefused("get account", "account id is not a plain id")
    data = call("GET", f"/accounts/{aid}")
    return data.get("account") if isinstance(data, dict) and isinstance(data.get("account"), dict) \
        else (data if isinstance(data, dict) else {})


def account_profile_id(account_id: str) -> str:
    """The Zernio profile (the brand) an account belongs to, read live."""
    pid = get_account(account_id).get("profileId")
    if isinstance(pid, dict):
        pid = pid.get("_id")
    return str(pid or "")


def conversation_messages(conversation_id: str) -> List[Dict[str, Any]]:
    cid = str(conversation_id or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", cid):
        raise ZernioLockRefused("conversation", "conversation id is not a plain id")
    data = call("GET", f"/inbox/conversations/{cid}/messages")
    msgs = data.get("messages") if isinstance(data, dict) else None
    if msgs is None and isinstance(data, dict):
        msgs = data.get("data")
    if not isinstance(msgs, list):
        raise _service_error("conversation", "Zernio returned no message list", status_code=200)
    return msgs


def comment_thread(post_id: str, account_id: str, comment_id: str) -> List[Dict[str, Any]]:
    """Replies under one comment, read live, so a reply is sent only if nothing new
    came in since its draft."""
    pid = str(post_id or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", pid):
        raise ZernioLockRefused("comment thread", "post id is not a plain id")
    data = call("GET", f"/inbox/comments/{pid}",
                params={"accountId": str(account_id or ""), "commentId": str(comment_id or "")})
    comments = data.get("comments") if isinstance(data, dict) else None
    if not isinstance(comments, list):
        raise _service_error("comment thread", "Zernio returned no comment list", status_code=200)
    return comments
