"""tools/zernio_lock.py: THE lock. The only door from paperclip to Zernio.

Studio Social approval gate, step 1 (spec R1 to R5, agent-gateway
team/next/cto-spec-studio-social-gate-step-1-2026-12-14.md).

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

R2: no function here takes an argument that changes the outcome (no force, no
skip, no gate_passed, no approval flag), and the lock reads no brand YAML, env
var or database row to decide. The only env var it reads is ZERNIO_API_KEY, to
authenticate an allowed call.
"""
from __future__ import annotations

import copy
import logging
import os
import re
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


def _first_comments(platforms: List[Dict[str, Any]]) -> List[str]:
    out = []
    for p in platforms:
        psd = p.get("platformSpecificData") or {}
        if isinstance(psd, dict) and psd.get("firstComment"):
            out.append(str(psd["firstComment"]))
    return out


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

    # R5: a complete gate record for this exact post, or no post.
    from services import social_gate_record as gr
    record = gr.find_record_for_post(copy.deepcopy(body))
    if record is None:
        raise ZernioLockRefused(op, "no Iris gate record for this post (R5). "
                                    "Records are written by the engine from step 2 on")
    expected = gr.packet_fingerprint(
        words=content, first_comments=_first_comments(platforms),
        image_sha256s=[str(record.get("image_sha256") or "")] if isinstance(record, dict) else [],
        targets=platforms)
    problems = gr.record_problems(record, expected_packet_fingerprint=expected)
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
def upload_media(file_bytes: bytes, filename: str, mime_type: str = "image/png") -> str:
    """Presign, then PUT the bytes to the uploadUrl that presign returned. The PUT
    goes only to that URL, and only from here. Returns the public CDN URL."""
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
    return public_url
