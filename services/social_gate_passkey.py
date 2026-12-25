"""services/social_gate_passkey.py: Michael's passkey (Face ID), pinned in code.

Studio Social approval gate, step 2, section 5 (A1, A2, A3, R9, S2-A, S2-B).

Library: py_webauthn (Duo Labs, `webauthn` on PyPI), pinned to an exact version
in requirements.txt. Attestation is "none" and user verification is required on
every ceremony. The relying party ID is exactly the approval host, so a passkey
signature can't be made for any other host (a lookalike link can't approve).

A2, ONE KEY PINNED IN CODE. PINNED_CREDENTIAL below is the only key that can sign
anything. The app has no add, replace or reset path, and no recovery codes,
backup keys or reset links exist anywhere (A3). Changing the key is a gate
change: a code change, Michael's merge yes and a CEO Brief line.

R9, THE APPROVER SETTING ONLY TIGHTENS. The pinned credential is the only approver
setting. Empty, missing or malformed means nothing approves and everything fails
closed; it is never read as "no check". A future setting (a second factor, say)
may only be added to APPROVER_CONDITIONS, which can only add a condition.

S2-A, THE ONE-TIME REGISTRATION WINDOW. It opens only by a code change
(REGISTRATION_WINDOW_OPEN below), never by a setting or a URL. It is closed in
code by the same commit that pins the key: while a key is pinned the
registration routes return 404 whatever the flag says. Every attempt is logged
(time, credential ID, user agent). The window takes EXACTLY ONE registration:
once one is logged, any later attempt is refused and logged, and that voids the
pin (pin_candidate refuses), so the process starts over.

S2-A AMENDMENT, THE CANDIDATE SIGN-IN (CTO ruling 1, section 11; accepted by
Security on conditions). Right after registering, Michael signs in once against
the one logged registration. It GRANTS NOTHING: no session, no queue, no
approval, no sign count. It is only logged (time, result, credential ID, user
agent). pin_candidate() pins only if exactly one registration was logged, at the
time Michael says, and that credential's candidate sign-in succeeded. Then, with
the TP holding Michael's word that it was him, pin_candidate(write_to=this file)
writes the pin constants from the log: the ONE pin commit changes only
PINNED_CREDENTIAL, PIN_CONFIRMED_BY_TP and REGISTRATION_WINDOW_OPEN, nothing
else (tools/gate_pin.py runs it). No approval counts before that commit.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

APPROVAL_HOST = "approve.automotiveintelligence.io"
RP_ID = APPROVAL_HOST
ORIGIN = "https://" + APPROVAL_HOST
RP_NAME = "AVO approvals"
CEREMONY_TIMEOUT_MS = 300_000          # 5 minutes, the nonce's own lifetime

# A2: Michael's one passkey. None until a builder pins it from the registration
# log (S2-A). Shape: {"credential_id": "<base64url>", "public_key": "<base64url COSE>"}.
PINNED_CREDENTIAL: Optional[Dict[str, str]] = None

# S2-A: set True only after Michael's first sign-in on the pinned key and the
# TP's word that it was him. Until then no approval counts.
PIN_CONFIRMED_BY_TP = False

# S2-A: the one-time registration window. REOPENED Dec 24, 2026 on Michael's yes:
# his Dec 21 ruling makes his approval of each piece the release step, and #342
# turned release by rules off, so his passkey is needed again. The window takes
# exactly one registration and is closed again by the one pin commit
# (tools/gate_pin.py), which sets this back to False.
REGISTRATION_WINDOW_OPEN = False
# Q1: which window the log rows belong to. Only this window's rows count. After
# the window closes at run time (MAX_VERIFY_FAILURES), reopening takes a code
# change to a NEW id; old rows then count for nothing.
REGISTRATION_WINDOW_ID = "2026-12-24-w2"
MAX_VERIFY_FAILURES = 3          # Q1: the 4th failed verification closes the window

# R9: every condition must hold for an approval to count. Add, never remove.
APPROVER_CONDITIONS: Tuple[Callable[[], bool], ...] = ()


class PasskeyRefused(Exception):
    """The passkey check failed. Nothing moves."""


def _b64url(raw: bytes) -> str:
    from webauthn.helpers import bytes_to_base64url
    return bytes_to_base64url(raw)


def _unb64url(text: str) -> bytes:
    from webauthn.helpers import base64url_to_bytes
    return base64url_to_bytes(text)


# --------------------------------------------------------------------------- pin state
def pinned_key() -> Optional[Tuple[bytes, bytes]]:
    """(credential_id, COSE public key) or None. Anything malformed is None (R9)."""
    cred = PINNED_CREDENTIAL
    if not isinstance(cred, dict):
        return None
    cid, pub = cred.get("credential_id"), cred.get("public_key")
    if not isinstance(cid, str) or not isinstance(pub, str) or not cid or not pub:
        return None
    try:
        return _unb64url(cid), _unb64url(pub)
    except Exception:
        return None


def approvals_enabled() -> bool:
    """R9 and S2-A: a pinned key, confirmed by the TP, and every added condition."""
    if pinned_key() is None or PIN_CONFIRMED_BY_TP is not True:
        return False
    return all(bool(c()) for c in APPROVER_CONDITIONS)


def registration_open() -> bool:
    """S2-A: open only by code, and closed for good once a key is pinned."""
    return REGISTRATION_WINDOW_OPEN is True and PINNED_CREDENTIAL is None


# --------------------------------------------------------------------------- options
def authentication_options(challenge: bytes) -> Dict[str, Any]:
    """navigator.credentials.get() options for the pinned key only."""
    key = pinned_key()
    if key is None:
        raise PasskeyRefused("no passkey is pinned: nothing can sign in or approve (R9)")
    return {"challenge": _b64url(challenge), "rpId": RP_ID, "timeout": CEREMONY_TIMEOUT_MS,
            "userVerification": "required",
            "allowCredentials": [{"type": "public-key", "id": _b64url(key[0])}]}


def registration_options(challenge: bytes) -> Dict[str, Any]:
    if not registration_open():
        raise PasskeyRefused("the registration window is closed")
    import json
    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import (AttestationConveyancePreference,
                                          AuthenticatorSelectionCriteria,
                                          ResidentKeyRequirement,
                                          UserVerificationRequirement)
    opts = generate_registration_options(
        rp_id=RP_ID, rp_name=RP_NAME, user_name="michael", user_display_name="Michael",
        user_id=b"avo-approver-michael", challenge=challenge, timeout=CEREMONY_TIMEOUT_MS,
        attestation=AttestationConveyancePreference.NONE,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED))
    return json.loads(options_to_json(opts))


# --------------------------------------------------------------------------- S2-B
def sign_count_ok(stored: int, new: int) -> bool:
    """S2-B. Apple passkeys report 0. Refuse only if both counts are non-zero and
    the new one isn't greater, or a non-zero stored count drops to 0."""
    stored, new = int(stored or 0), int(new or 0)
    if stored > 0 and new > 0 and new <= stored:
        return False
    if stored > 0 and new == 0:
        return False
    return True


# --------------------------------------------------------------------------- verify
def _parts(credential: Any) -> Dict[str, Any]:
    from webauthn.helpers import parse_authentication_credential_json, parse_authenticator_data
    try:
        cred = parse_authentication_credential_json(credential)
    except Exception as e:
        raise PasskeyRefused(f"the signature isn't readable: {type(e).__name__}") from e
    auth_data = bytes(cred.response.authenticator_data)
    try:
        parsed = parse_authenticator_data(auth_data)
    except Exception as e:
        raise PasskeyRefused("authenticator data isn't readable") from e
    return {"cred": cred, "raw_id": bytes(cred.raw_id), "authenticator_data": auth_data,
            "client_data_json": bytes(cred.response.client_data_json),
            "signature": bytes(cred.response.signature), "sign_count": int(parsed.sign_count),
            "uv": bool(parsed.flags.uv)}


def _library_verify(credential: Any, challenge: bytes, public_key: bytes) -> None:
    from webauthn import verify_authentication_response
    try:
        # The library's own sign-count check is switched off by passing 0: S2-B is
        # applied by sign_count_ok() above, so a stored record can be re-verified
        # later. Origin, rpId, user verification and the signature are the library's.
        verify_authentication_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=RP_ID,
            expected_origin=ORIGIN, credential_public_key=public_key,
            credential_current_sign_count=0, require_user_verification=True)
    except Exception as e:
        raise PasskeyRefused(f"signature refused: {e}") from e


def verify_assertion(credential: Any, *, challenge: bytes,
                     stored_sign_count: int) -> Dict[str, Any]:
    """Verify a fresh assertion against the pinned key. Returns what the approval
    record stores. Raises PasskeyRefused on anything else."""
    key = pinned_key()
    if key is None:
        raise PasskeyRefused("no passkey is pinned (R9)")
    p = _parts(credential)
    if p["raw_id"] != key[0]:
        raise PasskeyRefused("not the pinned credential (A2: one key only)")
    if not p["uv"]:
        raise PasskeyRefused("user verification is required (A1)")
    if not sign_count_ok(stored_sign_count, p["sign_count"]):
        raise PasskeyRefused("sign count went backwards (S2-B)")
    _library_verify(p["cred"], challenge, key[1])
    return {"credential_id": _b64url(p["raw_id"]),
            "authenticator_data": _b64url(p["authenticator_data"]),
            "client_data_json": _b64url(p["client_data_json"]),
            "signature": _b64url(p["signature"]), "sign_count": p["sign_count"]}


def reverify_stored(row: Dict[str, Any], *, challenge: bytes) -> bool:
    """5.4: a stored approval is evidence, not a setting. Verify its signature again
    against the pinned key, for a challenge the caller worked out itself."""
    key = pinned_key()
    if key is None or not approvals_enabled():
        return False
    try:
        cid = _unb64url(str(row.get("credential_id") or ""))
        if cid != key[0]:
            return False
        credential = {
            "id": _b64url(cid), "rawId": _b64url(cid), "type": "public-key",
            "response": {"authenticatorData": row["authenticator_data"],
                         "clientDataJSON": row["client_data_json"],
                         "signature": row["signature"]},
            "clientExtensionResults": {}}
        p = _parts(credential)
        if not p["uv"]:
            return False
        # The stored count must be the one inside the signed authenticator data,
        # so an edited count is an edited row, and an edited row proves nothing.
        if int(row.get("sign_count")) != p["sign_count"]:
            return False
        _library_verify(p["cred"], challenge, key[1])
        return True
    except (PasskeyRefused, KeyError, TypeError, ValueError):
        return False


# --------------------------------------------------------------------------- S2-A
def verify_registration(credential: Any, *, challenge: bytes) -> Dict[str, Any]:
    """Verify a registration in the open window. Returns the credential ID and public
    key, base64url, for the builder to pin. Attestation must be "none"."""
    if not registration_open():
        raise PasskeyRefused("the registration window is closed")
    from webauthn import verify_registration_response
    from webauthn.helpers.structs import AttestationFormat
    try:
        v = verify_registration_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=RP_ID,
            expected_origin=ORIGIN, require_user_presence=True,
            require_user_verification=True)
    except Exception as e:
        raise PasskeyRefused(f"registration refused: {e}") from e
    if v.fmt != AttestationFormat.NONE:
        raise PasskeyRefused("attestation must be none")
    return {"credential_id": _b64url(v.credential_id),
            "public_key": _b64url(v.credential_public_key), "sign_count": int(v.sign_count)}


# Outcomes in the registration log, this window only:
#   registered          the one registration.
#   refused             any attempt once a key is registered: voids the pin.
#   verify_failed       a registration that failed verification while none was
#                       registered: not an attempt, a Brief line, at most 3; the
#                       4th closes the window at run time (Q1).
#   candidate_other     a candidate sign-in on any other credential id: voids.
#   candidate_signin_ok / candidate_signin_refused   the candidate sign-in.
REGISTRATION_OUTCOMES = ("registered", "refused", "candidate_other")
VERIFY_FAILED = "verify_failed"
CANDIDATE_OK, CANDIDATE_REFUSED = "candidate_signin_ok", "candidate_signin_refused"
CANDIDATE_OTHER = "candidate_other"


def this_window(registrations: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The log rows of the current window only (Q1)."""
    return [r for r in registrations if r.get("window_id") == REGISTRATION_WINDOW_ID]


def window_spent(registrations: List[Dict[str, Any]]) -> bool:
    """Q1: more than MAX_VERIFY_FAILURES failed verifications close the window at
    run time, until a code change opens a new window id."""
    return sum(1 for r in this_window(registrations)
               if r.get("outcome") == VERIFY_FAILED) > MAX_VERIFY_FAILURES
_B64URL = re.compile(r"^[A-Za-z0-9_-]{16,2048}$")


def _at(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def the_one_registration(registrations: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The window's single registration. Any other attempt in this window's log (a
    second registration, a refused one, a candidate sign-in on another credential)
    voids it: the process starts over. verify_failed rows are not attempts (Q1),
    rows of an older window id count for nothing, and a window closed by too many
    failures pins nothing."""
    rows = this_window(registrations)
    if window_spent(registrations):
        raise PasskeyRefused("the window closed after too many failed registrations; "
                             "start over with a new window id")
    attempts = [r for r in rows if r.get("outcome") in REGISTRATION_OUTCOMES]
    if len(attempts) != 1:
        raise PasskeyRefused(f"{len(attempts)} registration attempts were logged; "
                             "pin only after exactly one. Close the window and start over")
    r = attempts[0]
    if r.get("outcome") != "registered" or not r.get("credential_id") or not r.get("public_key"):
        raise PasskeyRefused("the one attempt did not register a key")
    return r


def candidate_options(challenge: bytes, registration: Dict[str, Any]) -> Dict[str, Any]:
    """navigator.credentials.get() options for the one logged registration."""
    return {"challenge": _b64url(challenge), "rpId": RP_ID, "timeout": CEREMONY_TIMEOUT_MS,
            "userVerification": "required",
            "allowCredentials": [{"type": "public-key",
                                  "id": str(registration["credential_id"])}]}


def verify_candidate_signin(credential: Any, *, challenge: bytes,
                            registration: Dict[str, Any]) -> None:
    """The candidate sign-in: an assertion by the one logged registration, with user
    verification, origin and rpId checked. It returns nothing because it grants
    nothing; the caller only logs the result."""
    if not registration_open():
        raise PasskeyRefused("the registration window is closed")
    p = _parts(credential)
    if _b64url(p["raw_id"]) != registration.get("credential_id"):
        raise PasskeyRefused("not the registered credential")
    if not p["uv"]:
        raise PasskeyRefused("user verification is required")
    _library_verify(p["cred"], challenge, _unb64url(str(registration["public_key"])))


def pin_source(source: str, pin: Dict[str, str]) -> str:
    """This module's source with the three pin constants set, and nothing else
    changed: the key, PIN_CONFIRMED_BY_TP = True, the window closed."""
    if not all(_B64URL.match(str(pin.get(k) or "")) for k in ("credential_id", "public_key")):
        raise PasskeyRefused("the logged key isn't plain base64url")
    swaps = (
        ("PINNED_CREDENTIAL: Optional[Dict[str, str]] = None",
         "PINNED_CREDENTIAL: Optional[Dict[str, str]] = {"
         f"\"credential_id\": \"{pin['credential_id']}\", "
         f"\"public_key\": \"{pin['public_key']}\"}}"),
        ("PIN_CONFIRMED_BY_TP = False", "PIN_CONFIRMED_BY_TP = True"),
        ("REGISTRATION_WINDOW_OPEN = True", "REGISTRATION_WINDOW_OPEN = False"),
    )
    lines = source.split("\n")
    for old, new in swaps:
        hits = [i for i, ln in enumerate(lines) if ln == old]
        if len(hits) != 1:
            raise PasskeyRefused(f"expected exactly one line {old!r} to pin")
        lines[hits[0]] = new
    out = "\n".join(lines)
    changed = [i for i, (a, b) in enumerate(zip(source.split("\n"), lines)) if a != b]
    if len(changed) != 3 or len(lines) != len(source.split("\n")):
        raise PasskeyRefused("the pin must change exactly the three pin lines")
    return out


def pin_candidate(registrations: List[Dict[str, Any]], said_at: datetime,
                  tolerance: timedelta = timedelta(minutes=10),
                  write_to: Optional[str] = None) -> Dict[str, str]:
    """S2-A pin step. Pins only if exactly one registration attempt was logged in
    the window, it happened at the time Michael says, and that credential then
    signed in once as the candidate, also at that time. Anything else refuses:
    nothing is pinned, the window is closed, and the process starts over.

    With write_to (this module's file), writes the pin constants from the log into
    it: only PINNED_CREDENTIAL, PIN_CONFIRMED_BY_TP and REGISTRATION_WINDOW_OPEN
    change. Run it only when the TP holds Michael's word that it was him."""
    r = the_one_registration(registrations)
    at = _at(r.get("at"))
    if at is None or abs(at - said_at) > tolerance:
        raise PasskeyRefused("the registration isn't at the time Michael says he registered")
    ok = [c for c in this_window(registrations) if c.get("outcome") == CANDIDATE_OK
          and c.get("credential_id") == r["credential_id"]]
    if len(ok) != 1:
        raise PasskeyRefused(f"{len(ok)} successful candidate sign-ins were logged for the "
                             "registered key; pin only after exactly one")
    cat = _at(ok[0].get("at"))
    if cat is None or cat < at or abs(cat - said_at) > tolerance:
        raise PasskeyRefused("the candidate sign-in isn't right after the registration")
    pin = {"credential_id": str(r["credential_id"]), "public_key": str(r["public_key"])}
    if write_to:
        with open(write_to, encoding="utf-8") as fh:
            new = pin_source(fh.read(), pin)
        with open(write_to, "w", encoding="utf-8") as fh:
            fh.write(new)
    return pin
