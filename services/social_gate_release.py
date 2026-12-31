"""services/social_gate_release.py: verify_and_release() and the gate's moves.

Studio Social approval gate, step 2, sections 2, 4, 5 and 6 (A1, A5, D1, S2-3, S2-E).

THE ONE DOOR. verify_and_release() is:
  * the only code that writes an approval record (5.4; social_gate_db refuses any
    other caller at run time, and a static test greps for writers);
  * the only caller of the Zernio approve call (A5; tools/zernio_lock refuses any
    other caller at run time, and a static test lists every reference);
  * the only caller of the reply sends, after approval (R11).

It runs only after a valid passkey signature for the item's CURRENT fingerprint,
worked out from the packet and the exact bytes paperclip just read (D1). The
challenge is worked out again here, never taken from the browser (A1).

release_by_rules() is the second door, and the everyday one since Dec 20, 2026: a post
or pack item goes out when every rule in services/social_gate_rules.py passes, and
nobody is asked. An item that fails is dropped with its reasons. Replies to people
never use it.

AT EVERY MOVE (submit, release, send, Zernio approve) the gate works out again,
from scratch: the fingerprint from the packet and the bytes it is about to send,
the Iris match against those bytes, and the approval record for that fingerprint,
whose stored signature must verify again against the pinned key
(verified_approval_for). A row that doesn't verify counts for nothing. If any of
the three fails, nothing moves, whatever the packet's state label says.
"""
from __future__ import annotations

import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from services import social_gate_fingerprint as F
from services import social_gate_passkey as passkey
from services import social_gate_rules as rules
from services import social_gate_store as store
from services.errors import ServiceCallError
from services.social_gate_db import NONCE_TTL, get_db

logger = logging.getLogger(__name__)

SLOT_MIN_LEAD = timedelta(minutes=20)       # S2-E: an R8 run falls between approval and going public
DM_EXPIRY = timedelta(hours=24)             # TP ruling 6: an unapproved DM draft expires unsent
IRIS_WAIT_REPORT = timedelta(hours=24)      # CTO ruling 2: a Brief line counts items stuck on Iris
WAITING_STATES = {"zernio": ("submitted",), "export": ("drafted", "iris_passed"),
                  "reply": ("drafted",)}
CLOSED_STATES = ("returned", "sent", "released", "posted")


class GateRefused(Exception):
    """The gate refused a move. Nothing public happened."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(ts: Any) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- 5.4 evidence
def verified_approval_for(fp: str) -> Optional[Dict[str, Any]]:
    """The approval record for this fingerprint, but only if its stored signature
    verifies again against the pinned key, over a challenge worked out here from
    the fingerprint the CALLER computed (not the stored column). The lookup is by
    that fingerprint only (S2-3). None means: not approved."""
    if not F.is_hex64(fp) or not passkey.approvals_enabled():
        return None
    try:
        rows = get_db().approvals_for(fp)
    except Exception as e:  # noqa: BLE001 - an unreadable table approves nothing
        logger.warning("[social-gate] approvals unreadable: %s", type(e).__name__)
        return None
    for row in rows:
        try:
            if list(row.get("fingerprints") or []) != [fp] or len(row.get("item_ids") or []) != 1:
                continue
            challenge = F.approval_challenge(item_ids=list(row["item_ids"]), fingerprints=[fp],
                                             nonce=str(row["nonce"]), expiry=str(row["expiry"]))
        except (F.FingerprintError, KeyError, TypeError):
            continue
        if passkey.reverify_stored(row, challenge=challenge):
            return row
    return None


def release_proof_for(fp: str) -> Optional[Dict[str, Any]]:
    """Why this exact item may go out: the release rules passed it, or Michael signed
    it. None means it may not."""
    return rules.rules_pass_for(fp) or verified_approval_for(fp)


# --------------------------------------------------------------------------- the queue
_CLOSED: Dict[str, str] = {}      # closed packets by GitHub's hash: saves thousands of reads an hour


def load_open_items(today=None) -> Tuple[List[store.LoadedItem], List[str]]:
    """Every packet not yet closed, loaded fresh. Errors are returned, never hidden."""
    items, errors = [], []
    for path, sha in store.list_packets(today=today):
        if sha and _CLOSED.get(path) == sha:
            continue                       # closed and unchanged: no need to read it again
        try:
            li = store.load_item(path)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{path.rsplit('/', 1)[-1]}: {type(e).__name__}: {e}")
            continue
        if li.state not in CLOSED_STATES:
            items.append(li)
        elif sha and sha == li.blob_sha:
            _CLOSED[path] = sha
    return items, errors


def _dm_expired(li: store.LoadedItem, now: datetime) -> bool:
    created = _parse((li.packet.get("reply") or {}).get("created_at"))
    return created is None or now - created > DM_EXPIRY


def is_waiting(li: store.LoadedItem, now: datetime) -> bool:
    """Waiting for Michael: the right state for its road, Iris passed (if it has an
    image), not expired, not already approved. While the release rules are on, posts
    and packs never wait for him."""
    if rules.RULES_RELEASE_ON and li.road in rules.ROADS:   # stopped: still never waits for him
        return False
    if li.state not in WAITING_STATES.get(li.road, ()):
        return False
    if not li.iris_ok:
        return False
    if li.road == "zernio" and not li.packet.get("zernio_post_id"):
        return False
    if li.road == "reply" and _dm_expired(li, now):
        return False
    return verified_approval_for(li.fingerprint) is None


def waiting_items(now: Optional[datetime] = None) -> Tuple[List[store.LoadedItem], List[str]]:
    now = now or _now()
    items, errors = load_open_items(today=now.date())
    return [li for li in items if is_waiting(li, now)], errors


def find_by_ref(ref: str, now: datetime) -> store.LoadedItem:
    """The packet behind an opaque page reference, read fresh. Only paths paperclip
    listed itself can match; the ref is never used as a path."""
    for path in store.list_packet_paths(today=now.date()):
        if F.sha256_hex(path.encode("utf-8"))[:32] == str(ref or ""):
            return store.load_item(path)
    raise GateRefused("that item is not waiting for approval")


def _find_waiting(ref: str, now: datetime) -> store.LoadedItem:
    li = find_by_ref(ref, now)
    if li.state in CLOSED_STATES or not is_waiting(li, now):
        raise GateRefused("that item is not waiting for approval")
    return li


# --------------------------------------------------------------------------- approve
def begin_approval(ref: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    """A1: a single-use nonce and a challenge over this item's current fingerprint.
    The browser gets the challenge to sign; the server keeps what it covers."""
    now = now or _now()
    if not passkey.approvals_enabled():
        raise GateRefused("approvals are off until Michael's passkey is pinned and confirmed")
    li = _find_waiting(ref, now)
    nonce = secrets.token_urlsafe(32)
    expiry = (now + NONCE_TTL).strftime("%Y-%m-%dT%H:%M:%SZ")
    get_db().put_nonce(nonce, "approve", {"path": li.path, "item_ids": [li.item_id],
                                          "fingerprints": [li.fingerprint],
                                          "expiry": expiry}, now + NONCE_TTL)
    challenge = F.approval_challenge(item_ids=[li.item_id], fingerprints=[li.fingerprint],
                                     nonce=nonce, expiry=expiry)
    return {"nonce": nonce, "options": passkey.authentication_options(challenge)}


def _zernio_copy_fingerprint(post: Dict[str, Any]) -> str:
    """The fingerprint of Zernio's own copy of a post: media through the lock's
    upload record, the brand from the account's live profile."""
    from tools import zernio_lock
    body = F.zernio_body_from_post(post)
    platforms = body.get("platforms") or []
    if len(platforms) != 1:
        raise F.FingerprintError("not one platform and one account")
    profile = zernio_lock.account_profile_id(str(platforms[0].get("accountId") or ""))
    db = get_db()
    media = F.media_from_urls(body.get("mediaItems"), db.upload_sha)
    body_wo_media = {k: v for k, v in body.items() if k != "mediaItems"}
    return F.fingerprint(F.zernio_item(body_wo_media, profile_id=profile, media=media))


def _latest_inbound_id(reply: Dict[str, Any]) -> str:
    """The newest inbound message on the thread, read live. Raises if unreadable."""
    from tools import zernio_lock
    if reply.get("kind") == "dm":
        msgs = zernio_lock.conversation_messages(str(reply.get("thread_id") or ""))
        incoming = [m for m in msgs if isinstance(m, dict) and m.get("direction") == "incoming"]
    else:
        msgs = zernio_lock.comment_thread(str(reply.get("thread_id") or ""),
                                          str(reply.get("account_id") or ""),
                                          str(reply.get("comment_id") or ""))
        incoming = [m for m in msgs if isinstance(m, dict)]   # any reply since is new
    if not incoming:
        return str(reply.get("comment_id") or "") if reply.get("kind") == "comment" else ""
    incoming.sort(key=lambda m: str(m.get("createdAt") or m.get("createdTime") or ""))
    last = incoming[-1]
    return str(last.get("id") or last.get("_id") or last.get("messageId") or "")


def verify_and_release(*, nonce: str, credential: Any,
                       now: Optional[datetime] = None) -> Dict[str, Any]:
    """Verify Michael's signature for the item's current fingerprint, write the
    approval record, then make the one move that item's road allows. Raises
    GateRefused when nothing may move."""
    from tools import zernio_lock
    now = now or _now()
    db = get_db()
    if not passkey.approvals_enabled():
        raise GateRefused("approvals are off until Michael's passkey is pinned and confirmed (R9)")
    payload = db.take_nonce(str(nonce or ""), "approve", now)
    if not payload:
        raise GateRefused("that challenge is unknown, used or expired")
    expiry = str(payload.get("expiry") or "")
    exp = _parse(expiry)
    if exp is None or exp <= now:
        raise GateRefused("that challenge expired")

    # D1: read the packet and its bytes again and work everything out from scratch.
    try:
        li = store.load_item(str(payload.get("path") or ""))
    except Exception as e:  # noqa: BLE001
        raise GateRefused(f"the item can't be read: {type(e).__name__}")
    if [li.item_id] != payload.get("item_ids") or [li.fingerprint] != payload.get("fingerprints"):
        raise GateRefused("the item changed since the challenge; nothing approved")
    if not li.iris_ok:
        raise GateRefused(li.iris_problem or "no Iris pass")
    if li.road == "reply" and _dm_expired(li, now):
        raise GateRefused("this reply draft expired unsent")

    # A1: the challenge is worked out here, from the current packet.
    challenge = F.approval_challenge(item_ids=[li.item_id], fingerprints=[li.fingerprint],
                                     nonce=str(nonce), expiry=expiry)
    try:
        sig = passkey.verify_assertion(credential, challenge=challenge,
                                       stored_sign_count=db.max_sign_count())
    except passkey.PasskeyRefused as e:
        raise GateRefused(str(e))

    db.insert_approval({"road": li.road, "item_ids": [li.item_id],
                        "fingerprints": [li.fingerprint],
                        "post_id": li.packet.get("zernio_post_id") if li.road == "zernio" else None,
                        "nonce": str(nonce), "expiry": expiry, **sig}, now)
    db.add_sign_count(sig["sign_count"], now)
    store.append_audit({"at": now.isoformat(timespec="seconds"), "road": li.road,
                        "fingerprint": li.fingerprint, "event": "approved"})

    # 5.4: the record is evidence. Verify it again, from the fingerprint just worked out.
    record = verified_approval_for(li.fingerprint)
    if record is None:
        raise GateRefused("the approval record did not verify; nothing moved")
    store.set_state(li, "approved")
    result: Dict[str, Any] = {"approved": True, "road": li.road, "released": False}

    if li.road == "zernio":
        slot = _parse(li.item.get("slot_utc"))
        if slot is None or slot - now < SLOT_MIN_LEAD:
            # S2-E: the approval stays recorded; the item goes back for a new time.
            store.set_state(li, "returned", note="slot too close, pick a new time")
            result["message"] = "Slot too close, pick a new time. Sent back."
            return result
        post_id = str(record.get("post_id") or "")
        try:
            post = zernio_lock.get_post(post_id)
            post = post.get("post") if isinstance(post.get("post"), dict) else post
            matches = _zernio_copy_fingerprint(post) == li.fingerprint
        except Exception as e:  # noqa: BLE001
            raise GateRefused(f"Zernio's copy can't be checked: {type(e).__name__}")
        if not matches:
            raise GateRefused("Zernio's copy of the post doesn't match what you signed")
        if str(post.get("status") or "") != "pending_approval":
            raise GateRefused("the Zernio post is not waiting for approval")
        zernio_lock.approve_post(post_id)             # A5: the one approve call
        store.append_audit({"at": now.isoformat(timespec="seconds"), "road": "zernio",
                            "fingerprint": li.fingerprint, "event": "zernio_approved"})
        result.update(released=True, message="Approved. Zernio has it scheduled.")
        return result

    if li.road == "export":
        e = li.packet.get("export") or {}
        try:
            result["pack"] = release_pack(str(li.packet.get("brand")), str(li.packet.get("week")),
                                          str(e.get("pack") or ""), now=now)
        except Exception as ex:  # noqa: BLE001 - the approval stands; the tick retries
            result["pack"] = {"released": False, "reason": f"{type(ex).__name__}"}
        result["released"] = bool(result["pack"].get("released"))
        result["message"] = ("Approved. Pack released." if result["released"]
                             else "Approved. The pack goes out when every item is approved.")
        return result

    # reply: only if the thread has had no new inbound message since the draft.
    r = li.packet.get("reply") or {}
    try:
        latest = _latest_inbound_id(r)
    except Exception as e:  # noqa: BLE001
        raise GateRefused(f"the thread can't be read, nothing sent: {type(e).__name__}")
    if latest != str(r.get("in_reply_to") or ""):
        store.set_state(li, "returned", note="new inbound message on the thread; a new draft follows")
        raise GateRefused("a new message came in on that thread; the approval is void")
    if r.get("kind") == "dm":
        zernio_lock.send_dm_reply(str(r.get("thread_id")), str(r.get("account_id")),
                                  str(r.get("message")))
    else:
        zernio_lock.send_comment_reply(str(r.get("thread_id")), str(r.get("account_id")),
                                       str(r.get("comment_id")), str(r.get("message")))
    store.set_state(li, "sent")
    store.append_audit({"at": now.isoformat(timespec="seconds"), "road": "reply",
                        "fingerprint": li.fingerprint, "event": "sent"})
    result.update(released=True, message="Approved and sent.")
    return result


def send_back(ref: str, note: str = "", now: Optional[datetime] = None) -> Dict[str, Any]:
    """Send back needs no signature: it moves nothing public (5.1). The page checks
    session, Origin and POST before calling this (S2-C)."""
    now = now or _now()
    li = _find_waiting(ref, now)
    store.set_state(li, "returned", note=("sent back by Michael: " + (note or "").strip())[:500])
    return {"returned": True}


# --------------------------------------------------------------------------- export release
def release_pack(brand: str, week: str, pack: str, *, now: Optional[datetime] = None
                 ) -> Dict[str, Any]:
    """Write an export pack to the outbox only when EVERY item in it has a verified
    approval of its current fingerprint, from the bytes about to be written."""
    from services.social_outbox import export
    folder = store.packet_dir(brand, week)
    paths = [p for p in store.list_packet_paths(today=(now or _now()).date())
             if p.startswith(folder + "/")]
    members: List[store.LoadedItem] = []
    by_rules = rules.RULES_RELEASE_ON is True
    db, key = get_db(), f"pack:{brand}:{week}:{pack}"
    filed = 0
    for p in paths:
        li = store.load_item(p)
        if li.road == "export" and str((li.packet.get("export") or {}).get("pack")) == pack:
            filed += 1
            if li.state != "returned":
                members.append(li)
    if not members:
        return {"released": False, "reason": "no items in the pack"}
    gone = db.post_claim(key)
    if gone is not None or any(li.state == "released" for li in members):
        inside = str((gone or {}).get("item_id") or "").split()
        rest = [li for li in members if li.state != "released"]
        late = [li for li in rest if li.fingerprint not in inside]
        for li in rest:
            if li.fingerprint in inside:            # it went out; only the label was missing
                store.set_state(li, "released")
        if by_rules and late:
            for li in late:
                store.set_state(li, "returned", note="its pack had already gone out")
            _brief(f"{len(late)} {brand} item(s) missed their pack, which had already gone out",
                   f"gate:pack-late:{pack}:{brand}:{len(late)}")
        return {"released": False, "reason": "already released"}
    # The engine writes a pack one item at a time: wait for all of them.
    size = max(int(li.packet.get("pack_size") or 0) for li in members)
    first = min((_parse(((li.packet.get("history") or [{}])[0] or {}).get("at"))
                 or _now()) for li in members)
    if filed < size and (now or _now()) - first < PACK_WAIT:
        return {"released": False, "reason": f"{filed} of {size} items written so far"}
    missing = [li for li in members if release_proof_for(li.fingerprint) is None]
    if missing:
        return {"released": False, "reason": f"{len(missing)} item(s) not cleared yet"}
    if by_rules:
        # Time has passed since each item was cleared: run the rules again.
        for li in members:
            p = next(iter(db.rule_passes_for(li.fingerprint)), None)     # a fault raises
            if p is None:
                continue                            # signed by Michael on the approval page
            v = rules.check_item(li, reviewed=p.get("rules_version") == rules.RULES_VERSION)
            if v.ok is not True:
                store.set_state(li, "returned", note="rules: " + "; ".join(v.reasons))
                li.packet["state"] = "returned"
                _brief(f"A {brand} item failed the release rules and was left out of its pack",
                       f"gate:pack-dropped:{li.fingerprint}",
                       f"{li.item_id}: {'; '.join(v.reasons)}")
        members = [li for li in members if li.state != "returned"]
        if not members:
            return {"released": False, "reason": "no item in the pack still passes"}
    items, images = [], {}
    for li in members:
        e = li.packet.get("export") or {}
        name = (li.packet.get("images") or [{}])[0].get("file") if li.packet.get("images") else None
        items.append({"platform": e.get("platform"), "text": e.get("text"),
                      "first_comment": e.get("first_comment"), "when": e.get("when"),
                      "image_file": name})
        if name:
            images[name] = li.images[name]
    r = export(brand, str(members[0].packet.get("brand_display") or brand), pack, items,
               store._token(), images=images)
    if r.get("released") is True:
        db.claim_post(key, " ".join(li.fingerprint for li in members), _now())
        for li in members:
            store.set_state(li, "released")
    return r


# --------------------------------------------------------------------------- submit (Zernio)
def submit_zernio(li: store.LoadedItem) -> Dict[str, Any]:
    """Create the Zernio post as pending_approval, only if its picture was checked.
    The item is claimed in the database first, so it can't be created twice: not by a
    second run, a copied packet, an edited label or a crash part way. The images are uploaded through the lock in this run, from the bytes
    just read and hashed, so the lock can fingerprint them itself (S2-2)."""
    from tools import zernio_lock
    if li.road != "zernio" or not store.picture_ok(li):
        raise GateRefused("only a Zernio item with a checked picture is submitted")
    z = li.packet.get("zernio") or {}
    body = dict(z.get("body") or {})
    db = get_db()
    sent = db.post_claim(li.fingerprint)
    if sent is not None:
        if not sent.get("post_id") or sent.get("item_id") != li.item_id:
            raise GateRefused("this item was already sent to Zernio")
        store.set_state(li, "submitted", extra={"zernio_post_id": sent["post_id"]})
        return {"submitted": True, "post_id": sent["post_id"]}
    with zernio_lock.gate_run():
        media = []
        for img in li.packet.get("images") or []:
            url = zernio_lock.upload_media(li.images[img["file"]], img["file"],
                                           "video/mp4" if img.get("type") == "video" else "image/png")
            media.append({"url": url, "type": img.get("type") or "image"})
        if media:
            body["mediaItems"] = media
        claimed_at = _now()
        if not db.claim_post(li.fingerprint, li.item_id, claimed_at):
            raise GateRefused("another run is already sending this item")
        try:
            res = zernio_lock.create_post(body)
        except ServiceCallError as e:
            code = e.error.status_code
            if isinstance(e, zernio_lock.ZernioLockRefused) or (
                    code and 400 <= code < 500 and code not in (408, 409)):
                db.drop_claim(li.fingerprint, claimed_at)     # certainly not created
            if code in (400, 422):
                raise CreateRejected(f"Zernio refused it ({code})")
            raise
    post = res.get("post") if isinstance(res, dict) and isinstance(res.get("post"), dict) else res
    pid = str((post or {}).get("_id") or "")
    if not pid:
        raise GateRefused("Zernio returned no post id")
    db.set_claim_post(li.fingerprint, pid)
    store.set_state(li, "submitted", extra={"zernio_post_id": pid})
    return {"submitted": True, "post_id": pid}


# --------------------------------------------------------------------------- release by rules
CHECK_GIVE_UP = timedelta(hours=48)
CHECK_SECONDS = 150            # start no new check after this: a tick runs every 5 minutes
REVIEWER_STRIKES = 3           # this many failed calls in a row: the reviewer is down
CLAIM_WAIT = timedelta(minutes=4)     # longer than any one create call can take
PACK_WAIT = timedelta(hours=2)


def _too_late(li: store.LoadedItem, now: datetime) -> bool:
    if li.road == "zernio":
        slot = _parse(li.item.get("slot_utc"))
        return slot is None or slot - now < SLOT_MIN_LEAD
    created = _parse(((li.packet.get("history") or [{}])[0] or {}).get("at"))
    return created is None or now - created > CHECK_GIVE_UP


_TRIED: Dict[str, int] = {}           # packet path -> when it last got its turn


class CreateRejected(GateRefused):
    """Zernio read the post and said no. Sending the same thing again can't help."""


def _find_at_zernio(li: store.LoadedItem) -> str:
    """The id of this exact item among Zernio's waiting and scheduled posts, or "" when it certainly
    isn't there. Used when a create call broke off without an answer."""
    from services.social_gate_checker import _posts
    from tools import zernio_lock
    profile = str((li.packet.get("zernio") or {}).get("profile_id") or "")
    # In this order: a copy approved between the two reads is still seen in the second.
    for status in ("pending_approval", "scheduled"):
        posts, complete = _posts(zernio_lock.list_profile_posts(profile, status))
        for p in posts:
            try:
                if _zernio_copy_fingerprint(p) == li.fingerprint:
                    return str(p.get("_id") or "")
            except Exception:  # noqa: BLE001 - some other post the gate can't read
                continue
        if not complete:
            raise GateRefused(f"Zernio has more {status} posts than one page")
    return ""


def _drop(li: store.LoadedItem, reasons: List[str]) -> Dict[str, Any]:
    store.set_state(li, "returned", note="rules: " + "; ".join(reasons))
    return {"released": False, "dropped": list(reasons)}


def release_by_rules(li: store.LoadedItem, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Check one post or pack item against every release rule, record the pass, then
    make the one move its road allows. A failed item is dropped, never forwarded to a
    person. Raises rules.CheckUnavailable when a rule couldn't run (nothing moves and
    the next tick tries again) and GateRefused when a move is refused."""
    from tools import zernio_lock
    now = now or _now()
    db = get_db()
    if not rules.rules_on() or li.road not in rules.ROADS:
        raise GateRefused("this item isn't released by rules")
    if li.state in CLOSED_STATES:
        raise GateRefused("this item is already closed")
    # Security C1: only a packet paperclip's own engine wrote can go out. Read directly:
    # a database fault stops here and is retried, never read as "not written".
    if not any(r.get("item_id") == li.item_id and r.get("path") == li.path
               for r in db.engine_packets_for(li.fingerprint)):
        return _drop(li, ["paperclip's engine didn't write this item"])

    # Read directly: a database fault stops here and is retried, never read as "no pass".
    passed = next(iter(db.rule_passes_for(li.fingerprint)), None)
    if passed is not None and passed.get("item_id") != li.item_id:
        return _drop(li, ["it's a copy of an item already cleared"])
    if passed is not None and not rules.pass_counts(passed):
        # L3: a pass is one row per item, so an item passed under retired rules can't
        # pass again. It goes; the engine writes new posts next run.
        return _drop(li, ["it passed under rules that have since been tightened"])
    post, post_id = None, ""
    claim = db.post_claim(li.fingerprint) if li.road == "zernio" else None
    if claim is not None:
        post_id = str(claim.get("post_id") or "")
        if not post_id:
            if now - claim["claimed_at"] < CLAIM_WAIT:
                raise GateRefused("still being sent to Zernio")
            # The create call broke off. Pick the post up if it arrived, else send again.
            if _too_late(li, now):
                return _drop(li, ["sending it to Zernio broke off and its time passed"])
            post_id = _find_at_zernio(li)
            if post_id:
                db.set_claim_post(li.fingerprint, post_id)
            else:
                db.drop_claim(li.fingerprint, claim["claimed_at"])
                claim = None
    if claim is not None:
        try:
            post = _zernio_copy(li, post_id)
        except GateRefused:
            if _too_late(li, now):
                return _drop(li, ["Zernio's copy couldn't be confirmed before its time passed"])
            raise
        if passed is not None and str(post.get("status")) in ("scheduled", "published"):
            store.set_state(li, "released", note="cleared by the release rules")
            return {"released": True}                 # only the label was missing

    if li.image_shas and not li.iris_ok:
        # Michael, Dec 30: a post with pictures stays held until Iris passes it. It waits
        # here (not dropped) and goes on a later tick once her pass names these bytes.
        if _too_late(li, now):
            return _drop(li, ["its time passed before Iris passed it"])
        return {"released": False, "waiting_for_iris": True}
    if _too_late(li, now):
        return _drop(li, ["its time passed before the checks cleared it"])
    verdict = rules.check_item(li, reviewed=bool(passed) and
                               passed.get("rules_version") == rules.RULES_VERSION)
    if verdict.ok is not True:
        return _drop(li, verdict.reasons)
    if passed is None:
        day = rules.day_of(li)
        db.insert_rule_pass({
            "fingerprint": li.fingerprint, "road": li.road, "item_id": li.item_id,
            "brand": str(li.packet.get("brand")), "week": store.week_of(day),
            "platform": rules.platform_of(li), "day": day.isoformat(),
            "image_sha256": li.image_shas[0], "rules_version": rules.RULES_VERSION}, now)
        mine = rules.rules_pass_for(li.fingerprint)
        if mine is None or mine.get("item_id") != li.item_id:
            raise GateRefused("the rules pass wasn't recorded; nothing moved")
        store.append_audit({"at": now.isoformat(timespec="seconds"), "road": li.road,
                            "fingerprint": li.fingerprint, "event": "rules_passed",
                            "rules": rules.RULES_VERSION})
    if li.road == "export":
        if li.state != "approved":
            store.set_state(li, "approved", note="cleared by the release rules")
        return {"released": False, "cleared": True}      # the pack goes out when complete

    if post is None:
        try:
            post_id = submit_zernio(li)["post_id"]
        except CreateRejected as e:
            return _drop(li, [e.reason])
        post = _zernio_copy(li, post_id)
    status = str(post.get("status") or "")
    if status == "pending_approval":
        zernio_lock.approve_post_by_rules(post_id)
    elif status != "scheduled":
        raise GateRefused(f"the Zernio post is {status or 'in an unknown state'}")
    store.set_state(li, "released", note="cleared by the release rules")
    store.append_audit({"at": now.isoformat(timespec="seconds"), "road": "zernio",
                        "fingerprint": li.fingerprint, "event": "released_by_rules"})
    return {"released": True}


def _zernio_copy(li: store.LoadedItem, post_id: str) -> Dict[str, Any]:
    """Zernio's own copy of the post, read now. Refused unless it is exactly this item."""
    from tools import zernio_lock
    try:
        post = zernio_lock.get_post(post_id)
        post = post.get("post") if isinstance(post.get("post"), dict) else post
        matches = _zernio_copy_fingerprint(post) == li.fingerprint
    except Exception as e:  # noqa: BLE001
        raise GateRefused(f"Zernio's copy can't be checked: {type(e).__name__}")
    if not matches:
        raise GateRefused("Zernio's copy of the post isn't what the rules passed")
    return post


# --------------------------------------------------------------------------- the tick
def _brief(title: str, fingerprint: str, detail: str = "") -> None:
    try:
        from services import brief_items
        brief_items.add("gate", title, fingerprint=fingerprint, detail=detail or None)
    except Exception as e:  # noqa: BLE001
        logger.warning("[social-gate] brief line not filed: %s", type(e).__name__)


def run_gate_tick(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Every few minutes: run the release rules on every open post and pack item and
    release or drop it (nobody is asked). With the rules off: label Iris passes, submit Zernio items, release packs whose
    items are all approved, expire DM drafts after 24 hours, and push Michael when a
    DM draft waits. Every count is reported; a listing failure is a failure."""
    now = now or _now()
    if rules.RULES_RELEASE_ON is True and not rules.rules_on():
        # L2: the stop switch is set. Nothing moves; the checker pulls scheduled posts back.
        logger.warning("[social-gate] stopped: SOCIAL_GATE_STOP is set; nothing released")
        _brief("Social posting is stopped (SOCIAL_GATE_STOP is set)", f"gate:stopped:{now.date()}",
               "Nothing is released and scheduled posts are pulled back until it is cleared.")
        return {"ok": True, "stopped": True}
    out: Dict[str, Any] = {"ok": True, "iris_passed": 0, "submitted": 0, "released": 0,
                           "expired": 0, "dropped": 0, "waiting_for_iris": 0,
                           "left_for_next_tick": 0, "errors": []}
    try:
        items, errors = load_open_items(today=now.date())
    except Exception as e:  # noqa: BLE001
        _brief("Approval gate: packets unreadable", f"gate:tick:{now.date()}:unreadable",
               type(e).__name__)
        return {"ok": False, "error": f"packets unreadable: {type(e).__name__}"}
    out["errors"].extend(errors)
    packs = set()
    iris_waiting = 0
    by_rules = rules.RULES_RELEASE_ON is True
    started, strikes = time.monotonic(), 0
    no_pictures = set()
    # Whoever has waited longest since its last turn goes first, so an item that can't
    # be checked can never hold up the ones behind it.
    items.sort(key=lambda li: _TRIED.get(li.path, 0))
    turn = max(_TRIED.values(), default=0)
    dropped: Dict[str, List[str]] = {}
    for li in items:
        try:
            if by_rules and li.road in rules.ROADS:
                # An approved pack item whose words changed since has no pass: check it again.
                if li.state in ("drafted", "iris_passed", "submitted") or (
                        li.state == "approved" and rules.rules_pass_for(li.fingerprint) is None):
                    if "send_back" in li.iris_problem:
                        store.set_state(li, "returned", note="Iris sent it back")
                        continue
                    if not _too_late(li, now) and (
                            strikes >= REVIEWER_STRIKES or li.packet.get("brand") in no_pictures
                            or time.monotonic() - started > CHECK_SECONDS):
                        out["left_for_next_tick"] += 1
                        continue
                    turn += 1
                    _TRIED[li.path] = turn
                    try:
                        res = release_by_rules(li, now)
                        strikes = 0
                    except rules.CheckUnavailable as e:
                        # One item or brand that can't be checked never holds up the rest.
                        strikes += 1 if isinstance(e, rules.ReviewerDown) else 0
                        if isinstance(e, rules.PicturesDown):
                            no_pictures.add(li.packet.get("brand"))
                        out["errors"].append(f"{li.item_id}: couldn't be checked: {e}")
                        continue
                    if res.get("dropped"):
                        out["dropped"] += 1
                        dropped.setdefault(str(li.packet.get("brand")), []).append(
                            f"{li.item_id}: {'; '.join(res['dropped'])}")
                    out["released"] += 1 if res.get("released") else 0
                    out["waiting_for_iris"] += 1 if res.get("waiting_for_iris") else 0
                if li.road == "export" and li.state == "approved":
                    packs.add((str(li.packet.get("brand")), str(li.packet.get("week")),
                               str((li.packet.get("export") or {}).get("pack") or "")))
                continue
            if li.state == "drafted" and li.image_shas and li.iris_problem == "no Iris verdict":
                created = _parse(((li.packet.get("history") or [{}])[0] or {}).get("at"))
                if created is not None and now - created > IRIS_WAIT_REPORT:
                    iris_waiting += 1
            if li.state == "drafted" and li.image_shas:
                verdict_problem = li.iris_problem
                if not verdict_problem:
                    store.set_state(li, "iris_passed")
                    out["iris_passed"] += 1
                elif "send_back" in verdict_problem:
                    store.set_state(li, "returned", note="Iris sent it back")
                    continue
            if li.road == "zernio" and li.iris_ok and not li.packet.get("zernio_post_id") \
                    and li.state in ("drafted", "iris_passed"):
                submit_zernio(li)
                out["submitted"] += 1
            if li.road == "export" and li.state in ("drafted", "iris_passed", "approved"):
                packs.add((str(li.packet.get("brand")), str(li.packet.get("week")),
                           str((li.packet.get("export") or {}).get("pack") or "")))
            if li.road == "reply" and li.state == "drafted" and _dm_expired(li, now):
                store.set_state(li, "returned", note="expired unsent after 24 hours")
                out["expired"] += 1
                _brief("A DM reply draft expired unsent after 24 hours",
                       f"gate:dm-expired:{li.fingerprint}", f"brand {li.packet.get('brand')}")
        except Exception as e:  # noqa: BLE001
            out["errors"].append(f"{li.item_id}: {type(e).__name__}: {getattr(e, 'reason', e)}")
    for brand, week, pack in sorted(packs):
        try:
            if release_pack(brand, week, pack, now=now).get("released") is True:
                out["released"] += 1
        except Exception as e:  # noqa: BLE001
            out["errors"].append(f"pack {brand}/{pack}: {type(e).__name__}")
    for brand, why in sorted(dropped.items()):
        _brief(f"{len(why)} {brand} item(s) failed the release rules and were dropped",
               f"gate:rules-dropped:{brand}:{now:%Y-%m-%dT%H:%M}", " | ".join(why)[:1500])
    out["iris_waiting_over_24h"] = iris_waiting
    if iris_waiting:
        # Ruling 2: the .iris-request.json files are Iris's queue; a stuck queue shows.
        _brief(f"{iris_waiting} item(s) waiting on Iris for more than 24 hours",
               f"gate:iris-waiting:{now.date()}")
    waiting = [li for li in items if is_waiting(li, now)]
    counts = {road: sum(1 for li in waiting if li.road == road) for road in F.ROADS}
    out["waiting"] = counts
    from services import social_gate_push as push
    dm_waiting = sum(1 for li in waiting if li.road == "reply"
                     and (li.packet.get("reply") or {}).get("kind") == "dm")
    out["push"] = push.maybe_push(now, dm_waiting)
    # Only when approvals can be given at all: never ask for one that can't be.
    if sum(counts.values()) and passkey.approvals_enabled():
        _brief(f"{sum(counts.values())} item(s) waiting for your approval: {counts['zernio']} "
               f"post(s), {counts['export']} pack item(s), {counts['reply']} repl(ies)",
               f"gate:waiting:{now.date()}")
    if out["errors"]:
        out["ok"] = False
        _brief("Approval gate tick had errors", f"gate:tick-errors:{now.date()}",
               "; ".join(out["errors"][:5]))
    return out
