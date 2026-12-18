"""services/social_gate_page.py: the approval page at approve.automotiveintelligence.io.

Studio Social approval gate, step 2, sections 5 and 7 (A1, A6, A7, F8, 5.3, S2-A,
S2-C, S2-G).

WHAT MICHAEL SEES. One page lists every item waiting for him on all three roads,
each exactly as it will go public: words, image, first comment, platform and
account, slot time, and for a reply the inbound message it answers. He taps
Approve and confirms with Face ID (a WebAuthn signature over the item's
fingerprint), or Send back with an optional note. No editing on the page.

HOST ISOLATION (S2-G, section 7). ApprovalHostIsolation, the outermost middleware,
reads the host from the Host header only, never X-Forwarded-Host:
  * on the approval host, only the /gate routes answer ("/" is the page itself);
    every other paperclip route is 404 there;
  * on every other host, Railway's *.up.railway.app name included, the /gate
    routes are 404.

SIGNING IN (5.3). The queue needs a passkey sign-in too, with no new secret: a
random 256-bit session ID whose SHA-256 alone is stored, 15 minutes idle and 60
hard, in a __Host- cookie (Secure, HttpOnly, SameSite=Strict, no Domain). A
session only lets him SEE the queue: every approval needs its own signature over
its own fingerprint. At most 5 failed sign-ins per 15 minutes; the sixth is
refused and one CEO Brief line is filed.

EVERY POST must carry an Origin header exactly equal to the approval origin.
Approving is a POST carrying the signature, never a GET link (F8). The page is
built server-side from the packet with every value escaped, no inline script, and
a strict CSP (default-src 'self', no unsafe-inline, no third-party origin).
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from services import social_gate_fingerprint as F
from services import social_gate_passkey as passkey
from services.social_gate_db import NONCE_TTL, SIGNIN_FAIL_LIMIT, SIGNIN_FAIL_WINDOW, get_db

logger = logging.getLogger(__name__)

APPROVAL_HOST = passkey.APPROVAL_HOST
ORIGIN = passkey.ORIGIN
PREFIX = "/gate"
COOKIE = "__Host-avo_gate"
_CENTRAL = ZoneInfo("America/Chicago")
_STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "static", "social_gate")
SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'self'; style-src 'self'; "
                                "img-src 'self'; connect-src 'self'; object-src 'none'; "
                                "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
}
_MAX_BODY = 64 * 1024


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- host isolation
def host_of(scope: Dict[str, Any]) -> str:
    """The Host header only. X-Forwarded-Host is never read (S2-G)."""
    for k, v in scope.get("headers") or []:
        if k == b"host":
            host = v.decode("latin-1").strip().lower()
            if host.startswith("["):
                return host
            return host.rsplit(":", 1)[0] if ":" in host else host
    return ""


async def _not_found(send) -> None:
    await send({"type": "http.response.start", "status": 404,
                "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
    await send({"type": "http.response.body", "body": b"Not Found"})


class ApprovalHostIsolation:
    """Pure ASGI middleware. Added last in app.py, so it runs first."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        host = host_of(scope)
        path = scope.get("path") or ""
        gate_path = path == PREFIX or path.startswith(PREFIX + "/")
        if host == APPROVAL_HOST:
            if path == "/":
                scope = dict(scope, path=PREFIX + "/", raw_path=(PREFIX + "/").encode())
            elif not gate_path:
                if scope["type"] == "http":
                    return await _not_found(send)
                return
        elif gate_path:
            if scope["type"] == "http":
                return await _not_found(send)
            return
        return await self.app(scope, receive, send)


# --------------------------------------------------------------------------- helpers
def _resp(body: Any, *, status: int = 200, media: str = "text/html; charset=utf-8",
          headers: Optional[Dict[str, str]] = None) -> Response:
    if isinstance(body, (dict, list)):
        r: Response = JSONResponse(body, status_code=status)
    else:
        r = Response(body, status_code=status, media_type=media)
    for k, v in SECURITY_HEADERS.items():
        r.headers[k] = v
    for k, v in (headers or {}).items():
        r.headers[k] = v
    return r


def _404() -> Response:
    return _resp("Not Found", status=404, media="text/plain; charset=utf-8")


def _host_ok(request: Request) -> bool:
    return host_of(request.scope) == APPROVAL_HOST


def _origin_ok(request: Request) -> bool:
    return request.headers.get("origin") == ORIGIN


def _sid_hash(sid: str) -> str:
    return hashlib.sha256(sid.encode("utf-8")).hexdigest()


def _session_ok(request: Request, now: datetime) -> bool:
    sid = request.cookies.get(COOKIE) or ""
    if len(sid) < 40:
        return False
    try:
        return get_db().touch_session(_sid_hash(sid), now)
    except Exception as e:  # noqa: BLE001 - no session store, no queue
        logger.warning("[gate-page] session check failed: %s", type(e).__name__)
        return False


async def _json(request: Request) -> Dict[str, Any]:
    raw = await request.body()
    if len(raw) > _MAX_BODY:
        return {}
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _brief(title: str, fingerprint: str) -> None:
    try:
        from services import brief_items
        brief_items.add("gate", title, fingerprint=fingerprint)
    except Exception:  # noqa: BLE001
        pass


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _page(title: str, body: str, script: str = "app.js") -> str:
    return ("<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{_e(title)}</title><link rel=\"stylesheet\" href=\"{PREFIX}/app.css\">"
            f"<script src=\"{PREFIX}/{script}\" defer></script></head><body>"
            f"<main>{body}</main></body></html>")


def _slot_ct(slot: str) -> str:
    if not slot:
        return "when sent"
    try:
        dt = datetime.fromisoformat(slot.replace("Z", "+00:00")).astimezone(_CENTRAL)
    except ValueError:
        return slot
    return dt.strftime("%a %b %d, %I:%M %p CT")


def render_item(li) -> str:
    """One item exactly as it will go public, every value escaped."""
    it = li.item
    t, b = it.get("target") or {}, it.get("body") or {}
    road = {"zernio": "Post", "export": "Pack item (you post it)", "reply": "Reply"}[li.road]
    parts = [f"<article class=\"item\" id=\"i-{_e(li.ref)}\">",
             f"<header>{_e(road)} &middot; {_e(t.get('platform'))} &middot; brand "
             f"{_e(li.packet.get('brand_display') or li.packet.get('brand'))}"
             + (f" &middot; account {_e(t.get('account_id'))}" if t.get("account_id") else "")
             + "</header>",
             f"<p class=\"slot\">Goes out: {_e(_slot_ct(it.get('slot_utc') or ''))}</p>"]
    if li.road == "reply":
        parts.append(f"<p class=\"label\">They wrote:</p><pre class=\"inbound\">"
                     f"{_e(b.get('inbound_text'))}</pre>")
        words = b.get("message")
    elif li.road == "zernio":
        words = b.get("content")
    else:
        words = b.get("text")
    parts.append(f"<p class=\"label\">Words:</p><pre class=\"words\">{_e(words)}</pre>")
    if li.road == "zernio" and b.get("platform_specific_content"):
        parts.append("<p class=\"label\">Words on this platform:</p><pre class=\"words\">"
                     f"{_e(b['platform_specific_content'])}</pre>")
    psd = b.get("platform_specific_data") or {}
    first = psd.get("firstComment") if li.road == "zernio" else b.get("first_comment")
    if first:
        parts.append(f"<p class=\"label\">First comment:</p><pre class=\"words\">{_e(first)}</pre>")
    other = {k: v for k, v in psd.items() if k != "firstComment"}
    if other:
        parts.append(f"<p class=\"label\">Platform fields:</p><pre class=\"words\">"
                     f"{_e(json.dumps(other, indent=1, ensure_ascii=False, sort_keys=True))}</pre>")
    for n, _ in enumerate(li.image_shas):
        parts.append(f"<img class=\"media\" alt=\"image {n + 1}\" src=\"{PREFIX}/img/{_e(li.ref)}/{n}\">")
    parts.append(f"<div class=\"actions\"><button class=\"approve\" data-ref=\"{_e(li.ref)}\">"
                 "Approve with Face ID</button>"
                 f"<textarea class=\"note\" data-ref=\"{_e(li.ref)}\" maxlength=\"400\" "
                 "placeholder=\"Note (optional)\"></textarea>"
                 f"<button class=\"sendback\" data-ref=\"{_e(li.ref)}\">Send back</button>"
                 f"<p class=\"result\" data-ref=\"{_e(li.ref)}\"></p></div></article>")
    return "".join(parts)


# --------------------------------------------------------------------------- routes
router = APIRouter(prefix=PREFIX, include_in_schema=False)


@router.get("/")
async def page(request: Request):
    if not _host_ok(request):
        return _404()
    now = _now()
    if not _session_ok(request, now):
        return _resp(_page("Approvals", "<h1>Approvals</h1><p>Sign in to see what is waiting."
                           "</p><button id=\"signin\">Sign in with Face ID</button>"
                           "<p id=\"msg\"></p>"))
    from services.social_gate_release import waiting_items
    try:
        items, errors = waiting_items(now)
    except Exception as e:  # noqa: BLE001
        items, errors = [], [f"the queue can't be read: {type(e).__name__}"]
    note = "" if passkey.approvals_enabled() else (
        "<p class=\"warn\">Approvals are off until your passkey is pinned and confirmed.</p>")
    errs = "".join(f"<p class=\"warn\">{_e(x)}</p>" for x in errors[:5])
    listing = "".join(render_item(li) for li in items) or "<p>Nothing is waiting.</p>"
    return _resp(_page("Approvals", f"<h1>Approvals</h1>{note}{errs}"
                       f"<p>{len(items)} waiting.</p>{listing}"
                       "<button id=\"signout\">Sign out</button><p id=\"msg\"></p>"))


@router.get("/app.js")
async def app_js(request: Request):
    return _static(request, "app.js", "text/javascript; charset=utf-8")


@router.get("/app.css")
async def app_css(request: Request):
    return _static(request, "app.css", "text/css; charset=utf-8")


@router.get("/register.js")
async def register_js(request: Request):
    if not _window_open():
        return _404()
    return _static(request, "register.js", "text/javascript; charset=utf-8")


def _static(request: Request, name: str, media: str) -> Response:
    if not _host_ok(request):
        return _404()
    with open(os.path.join(_STATIC, name), "rb") as fh:
        return _resp(fh.read(), media=media)


@router.get("/img/{ref}/{n}")
async def image(request: Request, ref: str, n: int):
    if not _host_ok(request) or not _session_ok(request, _now()):
        return _404()
    from services.social_gate_release import GateRefused, find_by_ref
    try:
        li = find_by_ref(ref, _now())
        img = (li.packet.get("images") or [])[int(n)]
        data = li.images[img["file"]]
    except (GateRefused, IndexError, KeyError, ValueError, Exception):  # noqa: BLE001
        return _404()
    import mimetypes
    media = mimetypes.guess_type(str(img.get("file") or ""))[0] or "application/octet-stream"
    if not media.startswith(("image/", "video/")):
        return _404()
    return _resp(data, media=media)


def _signin_limited(db, now: datetime) -> bool:
    """5.3: at most 5 failed sign-ins per 15 minutes. Past that, sign-in is refused
    until the window passes, and one CEO Brief line is filed (the brief dedupes it
    by its fingerprint, one per quarter hour)."""
    if db.signin_failures_since(now - SIGNIN_FAIL_WINDOW) < SIGNIN_FAIL_LIMIT:
        return False
    _brief("Approval page: 5 failed sign-ins in 15 minutes; sign-in refused for now",
           f"gate:signin-limit:{now:%Y-%m-%dT%H}:{now.minute // 15}")
    return True


@router.post("/signin/options")
async def signin_options(request: Request):
    if not _host_ok(request) or not _origin_ok(request):
        return _404()
    now = _now()
    db = get_db()
    if _signin_limited(db, now):
        return _resp({"error": "too many failed sign-ins; try again later"}, status=429)
    nonce = secrets.token_urlsafe(32)
    expiry = (now + NONCE_TTL).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        options = passkey.authentication_options(F.signin_challenge(nonce=nonce, expiry=expiry))
    except passkey.PasskeyRefused as e:
        return _resp({"error": str(e)}, status=403)
    db.put_nonce(nonce, "signin", {"expiry": expiry}, now + NONCE_TTL)
    return _resp({"nonce": nonce, "options": options})


@router.post("/signin/verify")
async def signin_verify(request: Request):
    if not _host_ok(request) or not _origin_ok(request):
        return _404()
    now = _now()
    db = get_db()
    if _signin_limited(db, now):
        return _resp({"error": "too many failed sign-ins; try again later"}, status=429)
    data = await _json(request)
    payload = db.take_nonce(str(data.get("nonce") or ""), "signin", now)
    try:
        if not payload:
            raise passkey.PasskeyRefused("that challenge is unknown, used or expired")
        challenge = F.signin_challenge(nonce=str(data.get("nonce")), expiry=str(payload["expiry"]))
        sig = passkey.verify_assertion(data.get("credential"), challenge=challenge,
                                       stored_sign_count=db.max_sign_count())
    except passkey.PasskeyRefused as e:
        db.add_signin_failure(now)
        return _resp({"error": str(e)}, status=403)
    db.add_sign_count(sig["sign_count"], now)
    sid = secrets.token_urlsafe(32)           # 256 random bits
    db.create_session(_sid_hash(sid), now)
    return _resp({"ok": True}, headers={
        "Set-Cookie": f"{COOKIE}={sid}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=3600"})


@router.post("/signout")
async def signout(request: Request):
    if not _host_ok(request) or not _origin_ok(request):
        return _404()
    sid = request.cookies.get(COOKIE) or ""
    if sid:
        get_db().delete_session(_sid_hash(sid))
    return _resp({"ok": True}, headers={
        "Set-Cookie": f"{COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0"})


@router.post("/approve/options")
async def approve_options(request: Request):
    if not _host_ok(request) or not _origin_ok(request) or not _session_ok(request, _now()):
        return _404()
    from services.social_gate_release import GateRefused, begin_approval
    data = await _json(request)
    try:
        return _resp(begin_approval(str(data.get("ref") or ""), _now()))
    except (GateRefused, passkey.PasskeyRefused) as e:
        return _resp({"error": getattr(e, "reason", str(e))}, status=409)


@router.post("/approve/verify")
async def approve_verify(request: Request):
    if not _host_ok(request) or not _origin_ok(request) or not _session_ok(request, _now()):
        return _404()
    from services.social_gate_release import GateRefused, verify_and_release
    data = await _json(request)
    try:
        return _resp(verify_and_release(nonce=str(data.get("nonce") or ""),
                                        credential=data.get("credential"), now=_now()))
    except GateRefused as e:
        return _resp({"error": e.reason}, status=409)
    except Exception as e:  # noqa: BLE001 - nothing moved past the failure point
        logger.error("[gate-page] approve failed: %s", type(e).__name__)
        return _resp({"error": f"failed: {type(e).__name__}"}, status=500)


@router.post("/sendback")
async def sendback(request: Request):
    """S2-C: a valid session, an exact Origin match and a POST. No signature: it
    moves nothing public."""
    if not _host_ok(request) or not _origin_ok(request) or not _session_ok(request, _now()):
        return _404()
    from services.social_gate_release import GateRefused, send_back
    data = await _json(request)
    try:
        return _resp(send_back(str(data.get("ref") or ""), str(data.get("note") or "")[:400],
                               _now()))
    except GateRefused as e:
        return _resp({"error": e.reason}, status=409)


# --------------------------------------------------------------------------- S2-A registration
@router.get("/register")
async def register_page(request: Request):
    if not _host_ok(request) or not _window_open():
        return _404()
    return _resp(_page("Register your passkey",
                       "<h1>Register your passkey</h1><p>Do this once, on your phone. Register, "
                       "then sign in once. Then tell the TP the time and that it was you.</p>"
                       "<button id=\"register\">Register with Face ID</button>"
                       "<button id=\"candidate\" hidden>Sign in once</button>"
                       "<pre id=\"out\"></pre>", script="register.js"))


CREDENTIAL_ID_SHOWN = 6


def _window_open() -> bool:
    """Open in code (passkey.registration_open) AND not closed at run time by too
    many failed registrations in this window (Q1). Every registration route,
    register.js included, is a 404 otherwise."""
    if not passkey.registration_open():
        return False
    return not passkey.window_spent(get_db().registrations_all())


def _log_reg(db, row: Dict[str, Any], now: datetime) -> None:
    """Every registration-log row carries this window's id (Q1)."""
    db.log_registration({**row, "window_id": passkey.REGISTRATION_WINDOW_ID}, now)


def _already_registered(db) -> bool:
    return any(r.get("outcome") == "registered"
               for r in passkey.this_window(db.registrations_all()))


def _refuse_extra_registration(request: Request, db, now: datetime,
                               credential_id: Optional[str] = None) -> Response:
    """S2-A condition 2: the window takes exactly one registration. A later attempt
    is refused and logged, and that voids the pin (pin_candidate refuses)."""
    _log_reg(db, {"credential_id": credential_id, "outcome": "refused",
                  "user_agent": (request.headers.get("user-agent") or "")[:400]}, now)
    _brief("Approval page: a second passkey registration was attempted; the pin is void "
           "and the process starts over", f"gate:extra-registration:{now:%Y-%m-%dT%H:%M}")
    return _resp({"error": "a passkey is already registered in this window; this attempt "
                           "is logged and the pin is void"}, status=403)


@router.post("/register/options")
async def register_options(request: Request):
    if not _host_ok(request) or not _origin_ok(request) or not _window_open():
        return _404()
    now = _now()
    if _already_registered(get_db()):
        return _refuse_extra_registration(request, get_db(), now)
    nonce = secrets.token_urlsafe(32)
    challenge = hashlib.sha256(F.canonical_json({"purpose": "register", "nonce": nonce})).digest()
    get_db().put_nonce(nonce, "register", {}, now + NONCE_TTL)
    return _resp({"nonce": nonce, "options": passkey.registration_options(challenge)})


@router.post("/register/verify")
async def register_verify(request: Request):
    if not _host_ok(request) or not _origin_ok(request) or not _window_open():
        return _404()
    now = _now()
    db = get_db()
    data = await _json(request)
    nonce = str(data.get("nonce") or "")
    ua = (request.headers.get("user-agent") or "")[:400]
    raw_id = str((data.get("credential") or {}).get("id") or "")[:400] \
        if isinstance(data.get("credential"), dict) else ""
    if _already_registered(db):
        return _refuse_extra_registration(request, db, now, raw_id or None)
    payload = db.take_nonce(nonce, "register", now)
    try:
        if payload is None:
            raise passkey.PasskeyRefused("that challenge is unknown, used or expired")
        challenge = hashlib.sha256(F.canonical_json({"purpose": "register",
                                                     "nonce": nonce})).digest()
        reg = passkey.verify_registration(data.get("credential"), challenge=challenge)
    except passkey.PasskeyRefused as e:
        # Q1: no key is registered yet, so a failed verification is not an attempt.
        # It is logged as verify_failed and filed; the 4th closes the window.
        _log_reg(db, {"credential_id": raw_id, "user_agent": ua,
                      "outcome": passkey.VERIFY_FAILED}, now)
        n = sum(1 for r in passkey.this_window(db.registrations_all())
                if r.get("outcome") == passkey.VERIFY_FAILED)
        closed = n > passkey.MAX_VERIFY_FAILURES
        _brief(f"Approval page: passkey registration failed verification ({n} of "
               f"{passkey.MAX_VERIFY_FAILURES} allowed)"
               + ("; the window is now closed and reopening takes a new window id in code"
                  if closed else ""),
               f"gate:registration-verify-failed:{passkey.REGISTRATION_WINDOW_ID}:{n}")
        return _resp({"error": str(e), "window_closed": closed}, status=403)
    _log_reg(db, {**reg, "user_agent": ua, "outcome": "registered"}, now)
    # The success screen shows the first CREDENTIAL_ID_SHOWN characters of the
    # credential id, for Michael to read aloud at the sitting and Security to check
    # against the pin and the export. Nothing else: no full id, no public key.
    return _resp({"registered": True, "at": now.isoformat(timespec="seconds"),
                  "credential_id_starts": reg["credential_id"][:CREDENTIAL_ID_SHOWN]})


# --------------------------------------------------------------------------- S2-A candidate sign-in
# CTO ruling 1 (section 11), accepted by Security on conditions. Right after the
# one registration, Michael signs in once against it. It GRANTS NOTHING: no
# session cookie, no session row, no queue, no approval, no sign count. The time
# and the result are logged, for pin_candidate() to read.
def _candidate_challenge(nonce: str, expiry: str) -> bytes:
    return hashlib.sha256(F.canonical_json({"v": 1, "purpose": "candidate_signin",
                                            "nonce": nonce, "expiry": expiry})).digest()


def _one_registration_or_none(db) -> Optional[Dict[str, Any]]:
    """The logged registration of this window, read for comparison only."""
    regs = [r for r in passkey.this_window(db.registrations_all())
            if r.get("outcome") == "registered"]
    return regs[0] if len(regs) == 1 else None


@router.post("/register/candidate/options")
async def candidate_options(request: Request):
    if not _host_ok(request) or not _origin_ok(request) or not _window_open():
        return _404()
    now = _now()
    db = get_db()
    try:
        reg = passkey.the_one_registration(db.registrations_all())
    except passkey.PasskeyRefused as e:
        return _resp({"error": str(e)}, status=409)
    nonce = secrets.token_urlsafe(32)
    expiry = (now + NONCE_TTL).strftime("%Y-%m-%dT%H:%M:%SZ")
    db.put_nonce(nonce, "candidate", {"expiry": expiry}, now + NONCE_TTL)
    return _resp({"nonce": nonce,
                  "options": passkey.candidate_options(_candidate_challenge(nonce, expiry), reg)})


@router.post("/register/candidate/verify")
async def candidate_verify(request: Request):
    if not _host_ok(request) or not _origin_ok(request) or not _window_open():
        return _404()
    now = _now()
    db = get_db()
    data = await _json(request)
    nonce = str(data.get("nonce") or "")
    ua = (request.headers.get("user-agent") or "")[:400]
    raw_id = str((data.get("credential") or {}).get("id") or "")[:400] \
        if isinstance(data.get("credential"), dict) else ""
    payload = db.take_nonce(nonce, "candidate", now)
    try:
        if payload is None:
            raise passkey.PasskeyRefused("that challenge is unknown, used or expired")
        reg = passkey.the_one_registration(db.registrations_all())
        passkey.verify_candidate_signin(data.get("credential"),
                                        challenge=_candidate_challenge(nonce, payload["expiry"]),
                                        registration=reg)
    except passkey.PasskeyRefused as e:
        logged = _one_registration_or_none(db)
        if logged is not None and raw_id != logged["credential_id"]:
            # Q1: a candidate sign-in on any credential other than the logged one
            # counts as an attempt in the window, and voids the pin.
            _log_reg(db, {"credential_id": raw_id or None, "user_agent": ua,
                          "outcome": passkey.CANDIDATE_OTHER}, now)
            _brief("Approval page: a candidate sign-in used a credential other than the "
                   "registered one; the pin is void and the process starts over",
                   f"gate:candidate-other:{now:%Y-%m-%dT%H:%M}")
            return _resp({"logged": True, "ok": False, "error": str(e),
                          "pin_void": True}, status=403)
        _log_reg(db, {"credential_id": raw_id, "user_agent": ua,
                      "outcome": passkey.CANDIDATE_REFUSED}, now)
        return _resp({"logged": True, "ok": False, "error": str(e)}, status=403)
    _log_reg(db, {"credential_id": reg["credential_id"], "user_agent": ua,
                  "outcome": passkey.CANDIDATE_OK}, now)
    return _resp({"logged": True, "ok": True, "at": now.isoformat(timespec="seconds"),
                  "note": "Logged only. Tell the TP this time and that it was you."})
