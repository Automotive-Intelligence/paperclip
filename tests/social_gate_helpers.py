"""Test helpers for the Studio Social approval gate, step 2. No network.

SoftKey is a software passkey: a real P-256 key that makes real WebAuthn
assertions and registrations, so the gate's verification runs for real against
py_webauthn. FakeZernio stands in for the lock's one HTTP call (_send).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from services import social_gate_fingerprint as F
from services import social_gate_passkey as passkey
from services import social_gate_store as st

RP_ID = passkey.RP_ID
ORIGIN = passkey.ORIGIN


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class SoftKey:
    def __init__(self, *, always_zero: bool = True):
        self.priv = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(16)
        self.always_zero = always_zero
        self.count = 0

    def cose(self) -> bytes:
        nums = self.priv.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"),
                            -3: nums.y.to_bytes(32, "big")})

    def pin(self, monkeypatch, *, confirmed: bool = True) -> None:
        monkeypatch.setattr(passkey, "PINNED_CREDENTIAL",
                            {"credential_id": b64url(self.cred_id), "public_key": b64url(self.cose())})
        monkeypatch.setattr(passkey, "PIN_CONFIRMED_BY_TP", confirmed)

    def _count(self, sign_count: Optional[int]) -> int:
        if sign_count is not None:
            return sign_count
        if self.always_zero:
            return 0
        self.count += 1
        return self.count

    def assertion(self, challenge: bytes, *, origin: str = ORIGIN, rp_id: str = RP_ID,
                  uv: bool = True, sign_count: Optional[int] = None,
                  cred_id: Optional[bytes] = None, type_: str = "webauthn.get") -> Dict[str, Any]:
        cid = cred_id or self.cred_id
        cd = json.dumps({"type": type_, "challenge": b64url(challenge), "origin": origin,
                         "crossOrigin": False}).encode()
        flags = 0x01 | (0x04 if uv else 0)
        ad = hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + \
            self._count(sign_count).to_bytes(4, "big")
        sig = self.priv.sign(ad + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64url(cid), "rawId": b64url(cid), "type": "public-key",
                "response": {"clientDataJSON": b64url(cd), "authenticatorData": b64url(ad),
                             "signature": b64url(sig), "userHandle": None},
                "clientExtensionResults": {}}

    def registration(self, challenge: bytes, *, origin: str = ORIGIN,
                     rp_id: str = RP_ID) -> Dict[str, Any]:
        cd = json.dumps({"type": "webauthn.create", "challenge": b64url(challenge),
                         "origin": origin, "crossOrigin": False}).encode()
        auth = (hashlib.sha256(rp_id.encode()).digest() + bytes([0x45]) + (0).to_bytes(4, "big")
                + bytes(16) + len(self.cred_id).to_bytes(2, "big") + self.cred_id + self.cose())
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {"id": b64url(self.cred_id), "rawId": b64url(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64url(cd), "attestationObject": b64url(att),
                             "transports": ["internal"]},
                "clientExtensionResults": {}}


# --------------------------------------------------------------------------- packets
NOW = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)          # Mon 9:00 AM CT
WEEK = "2027-01-04"
SLOT_LOCAL = "2027-01-06T09:00:00"                                # Wed 9:00 AM CT
PNG = b"\x89PNG\r\n\x1a\n-test-image-bytes"


def zernio_body(**over) -> Dict[str, Any]:
    b = {"content": "Words for the post. https://example.test/x?utm_source=linkedin",
         "platforms": [{"platform": "linkedin", "accountId": "acct1",
                        "platformSpecificData": {"firstComment": "The CTA."}}],
         "scheduledFor": SLOT_LOCAL, "timezone": "America/Chicago"}
    b.update(over)
    return b


def write_zernio(item_id: str = "z1", *, body=None, png: bytes = PNG, profile: str = "prof1",
                 brand: str = "avi") -> str:
    return st.write_packet({"item_id": item_id, "road": "zernio", "brand": brand,
                            "brand_display": "Automotive Intelligence", "week": WEEK,
                            "zernio": {"profile_id": profile, "body": body or zernio_body()}},
                           {f"{item_id}.png": png} if png is not None else {}, template="avi")


def write_export(item_id: str, *, text: str = "Pack words.", platform: str = "facebook",
                 pack: str = "week-of-2027-01-04", png: bytes = PNG, brand: str = "wd") -> str:
    return st.write_packet({"item_id": item_id, "road": "export", "brand": brand,
                            "brand_display": "Worship Digital", "week": WEEK,
                            "export": {"pack": pack, "platform": platform, "text": text,
                                       "first_comment": None, "when": "2027-01-06 09:00 CT"}},
                           {f"{item_id}.png": png}, template="wd")


def write_reply(item_id: str = "dm1", *, kind: str = "dm", in_reply_to: str = "m1",
                created: datetime = NOW, message: str = "Here is the link.") -> str:
    return st.write_packet({"item_id": item_id, "road": "reply", "brand": "avi",
                            "brand_display": "avi", "week": WEEK,
                            "reply": {"kind": kind, "platform": "instagram", "account_id": "acct9",
                                      "thread_id": "conv1", "comment_id": "c1" if kind == "comment"
                                      else None, "in_reply_to": in_reply_to,
                                      "inbound_text": "Send the DIAGNOSTIC",
                                      "message": message,
                                      "created_at": created.isoformat(timespec="seconds")}})


def iris_pass(fake, path: str, sha: Optional[str] = None, verdict: str = "pass") -> None:
    li = st.load_item(path)
    fake.files[st.iris_path(path)] = json.dumps({
        "verdict": verdict, "image_sha256": sha or li.image_shas[0], "template": "brand",
        "at": NOW.isoformat()}).encode()


def set_label(fake, path: str, **fields) -> None:
    p = json.loads(fake.files[path])
    p.update(fields)
    fake.files[path] = json.dumps(p).encode()


# --------------------------------------------------------------------------- Zernio
class Resp:
    def __init__(self, payload, status=200):
        self._p = payload
        self.status_code = status
        self.text = "x"

    def json(self):
        return self._p

    def raise_for_status(self):
        return None


class FakeZernio:
    """Stands in for zernio_lock._send. Holds posts and answers the reads the gate
    makes. Records every call."""

    def __init__(self):
        self.calls: List[tuple] = []
        self.posts: Dict[str, Dict[str, Any]] = {}
        self.accounts = {"acct1": "prof1", "acct9": "prof1"}
        self.messages = [{"id": "m1", "direction": "incoming", "createdAt": "2027-01-04T14:00:00Z"}]
        self.thread_comments: List[Dict[str, Any]] = []
        self.profiles = [{"_id": "prof1", "name": "Automotive Intelligence"}]
        self.n = 0

    def writes(self):
        return [(m, u) for m, u, _ in self.calls if m != "GET"]

    def __call__(self, method, url, **kw):
        self.calls.append((method, url, kw))
        path = url.split("/api/v1", 1)[-1]
        body = kw.get("json")
        if path == "/media/presign":
            self.n += 1
            return Resp({"uploadUrl": "https://upload.example.test/put/%d" % self.n,
                         "publicUrl": "https://media.zernio.com/u%d.png" % self.n})
        if url.startswith("https://upload.example.test/"):
            return Resp({})
        if method == "POST" and path == "/posts":
            self.n += 1
            pid = "post%d" % self.n
            when = F.slot_utc(body["scheduledFor"], body.get("timezone"))
            self.posts[pid] = {"_id": pid, "status": "pending_approval", "content": body["content"],
                               "platforms": [{**p, "accountId": {"_id": p["accountId"]}}
                                             for p in body["platforms"]],
                               "mediaItems": body.get("mediaItems") or [], "scheduledFor": when}
            return Resp({"post": dict(self.posts[pid])})
        if method == "GET" and path.startswith("/posts/"):
            return Resp({"post": dict(self.posts[path.split("/")[2]])})
        if method == "POST" and path.endswith("/review"):
            pid = path.split("/")[2]
            self.posts[pid]["status"] = "scheduled" if body["decision"] == "approve" else "draft"
            return Resp({"post": dict(self.posts[pid])})
        if method == "PUT" and path.startswith("/posts/"):
            pid = path.split("/")[2]
            if body == {"isDraft": True}:
                self.posts[pid]["status"] = "draft"
            return Resp({"post": dict(self.posts[pid])})
        if method == "GET" and path.startswith("/accounts/"):
            aid = path.split("/")[2]
            return Resp({"account": {"_id": aid, "profileId": {"_id": self.accounts.get(aid, "")}}})
        if method == "GET" and path == "/profiles":
            return Resp({"profiles": self.profiles})
        if method == "GET" and path == "/posts":
            prof, status = kw["params"]["profileId"], kw["params"]["status"]
            out = [p for p in self.posts.values() if p["status"] == status and
                   self.accounts.get(p["platforms"][0]["accountId"]["_id"]) == prof]
            return Resp({"posts": out, "pagination": {}})
        if method == "GET" and path.endswith("/messages"):
            return Resp({"messages": self.messages})
        if method == "GET" and path.startswith("/inbox/comments/"):
            return Resp({"comments": self.thread_comments})
        if method == "POST" and path.startswith("/inbox/"):
            return Resp({"ok": True})
        raise AssertionError(f"unexpected call {method} {url}")


def install_zernio(monkeypatch) -> FakeZernio:
    from tools import zernio_lock as L
    fz = FakeZernio()
    monkeypatch.setattr(L, "_send", fz)
    monkeypatch.setenv("ZERNIO_API_KEY", "test-key-not-real")
    L.use_api_key(None)
    return fz


def approve(key: SoftKey, ref: str, now: datetime = NOW, **assert_kw) -> Dict[str, Any]:
    """Run the real approve ceremony: options from the server, a signature from
    the soft key over the challenge it was given, then verify_and_release."""
    from services import social_gate_release as R
    start = R.begin_approval(ref, now)
    challenge = base64.urlsafe_b64decode(start["options"]["challenge"] + "==")
    return R.verify_and_release(nonce=start["nonce"],
                                credential=key.assertion(challenge, **assert_kw), now=now)


def ref_of(path: str) -> str:
    return F.sha256_hex(path.encode("utf-8"))[:32]


def clock(monkeypatch, now: datetime = NOW) -> None:
    """Fix every gate clock at `now`."""
    from services import social_gate_checker as C
    from services import social_gate_page as P
    from services import social_gate_release as R
    from tools import zernio_lock as L
    for mod in (R, C, P, L):
        monkeypatch.setattr(mod, "_now", lambda: now)


def later(minutes: int = 0, hours: int = 0) -> datetime:
    return NOW + timedelta(minutes=minutes, hours=hours)
