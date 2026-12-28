"""services/social_gate_store.py: packets and Iris records in avo-telemetry.

Studio Social approval gate, step 2, sections 2 and 3.

The engine (and Sonar and the concierge, for replies) writes one PACKET per item
at studio_packets/<brand>/<week>/<item-id>.json, with its images next to it.
Iris writes her verdict next to the packet as <item-id>.iris.json, with
tools/iris_verdict.py only (CTO ruling 2): it hashes the image bytes itself. This
module only READS that file; nothing in paperclip's services writes it.

D1, THE PACKET'S STATE IS A LABEL, NOT AUTHORITY. avo-telemetry is a repo any
session can push to. So load_item() works everything out again, in memory, from
scratch, every time: the fingerprint from the packet content and the exact image
bytes it just read (hashed here, and those same bytes are what gets uploaded or
written), and the Iris match against those bytes. The state field is only ever
read to decide which items to look at, never whether one may move.

The gate looks a packet up only by the fingerprint it computed (S2-3): find_loaded()
searches the packets paperclip itself read from avo-telemetry in this process,
never a packet or path a caller hands in.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from services import social_gate_fingerprint as F

logger = logging.getLogger(__name__)

TELEMETRY_REPO = "salesdroid/avo-telemetry"
PACKET_ROOT = "studio_packets"
AUDIT_PATH = f"{PACKET_ROOT}/_audit/approvals.jsonl"
STATES = ("drafted", "iris_passed", "approved", "released", "submitted", "sent",
          "posted", "returned")
_SAFE = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
_API = "https://api.github.com/repos"


class PacketError(ValueError):
    pass


# --------------------------------------------------------------------------- github seams
def _token() -> str:
    return (os.environ.get("GITHUB_TOKEN_TELEMETRY") or os.environ.get("SLIPSTREAM_GH_TOKEN")
            or "").strip()


def _headers(raw: bool = False) -> Dict[str, str]:
    return {"Authorization": f"Bearer {_token()}",
            "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def _gh_read(path: str) -> Optional[bytes]:
    """Raw bytes of one file on main, or None if it doesn't exist."""
    r = requests.get(f"{_API}/{TELEMETRY_REPO}/contents/{path}", headers=_headers(raw=True),
                     params={"ref": "main"}, timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.content


def _gh_read_sha(path: str) -> Tuple[Optional[bytes], Optional[str]]:
    """Bytes of one file on main AND the blob sha those bytes are, or (None, None) if
    it doesn't exist. The bytes are read by that sha, so the two always agree: a
    write that sends this sha fails with GitHub's own 409 if anyone changed the file
    since (read-modify-write without a lost update)."""
    r = requests.get(f"{_API}/{TELEMETRY_REPO}/contents/{path}", headers=_headers(),
                     params={"ref": "main"}, timeout=30)
    if r.status_code == 404:
        return None, None
    r.raise_for_status()
    sha = (r.json() or {}).get("sha")
    if not sha:
        raise RuntimeError(f"avo-telemetry read {path}: no sha")
    b = requests.get(f"{_API}/{TELEMETRY_REPO}/git/blobs/{sha}", headers=_headers(raw=True),
                     timeout=30)
    b.raise_for_status()
    return b.content, sha


def _gh_list(path: str) -> List[Dict[str, str]]:
    r = requests.get(f"{_API}/{TELEMETRY_REPO}/contents/{path}", headers=_headers(),
                     params={"ref": "main"}, timeout=30)
    if r.status_code == 404:
        return []
    r.raise_for_status()
    return [{"name": e.get("name"), "type": e.get("type"), "path": e.get("path"),
             "sha": e.get("sha")}
            for e in (r.json() or []) if isinstance(e, dict)]


# One write at a time from this process, and a 409 is tried again ONLY while this file
# is unchanged. GitHub answers 409 when main moved between the read and the write; on
# Dec 27, 2026 the weekly run and the 5-minute tick wrote at the same moment and AvI's
# whole batch was held on it. A 409 because this very file changed is never retried:
# re-sending the same bytes would overwrite the other writer (CTO note, Dec 27).
_WRITE_LOCK = threading.Lock()
_WRITE_TRIES = 4
_WRITE_BACKOFF = (1.0, 2.0, 4.0)


class WriteConflict(RuntimeError):
    """The file changed since the sha the write was built on. Nothing was written."""


_UNSET: Any = object()


def _gh_write(path: str, raw: bytes, message: str, expected_sha: Any = _UNSET) -> None:
    """Write one file on main. expected_sha: the blob sha the caller built raw from
    (None = the caller saw no file). With it, a file changed since the caller's read
    raises WriteConflict and is never overwritten. Without it, the sha is read here."""
    if not _token():
        # Fail closed and loud: a packet that can't be written must never read as drafted.
        raise RuntimeError("no GitHub token for avo-telemetry; packet NOT written")
    h = _headers()
    first_sha: Any = expected_sha
    with _WRITE_LOCK:
        for attempt in range(_WRITE_TRIES):
            if attempt == 0 and expected_sha is not _UNSET:
                sha = expected_sha
            else:
                cur = requests.get(f"{_API}/{TELEMETRY_REPO}/contents/{path}", headers=h,
                                   params={"ref": "main"}, timeout=30)
                sha = (cur.json().get("sha") if cur.ok and isinstance(cur.json(), dict)
                       else None)
            if first_sha is _UNSET:
                first_sha = sha
            elif sha != first_sha:
                # THIS file changed since the read the bytes were built on: another
                # writer's change. Writing these bytes would overwrite it (a lost
                # update, e.g. an audit line). Only a moved branch is tried again.
                raise WriteConflict(f"avo-telemetry write {path} failed: 409 "
                                    "(the file changed under us; not overwritten)")
            body: Dict[str, Any] = {"message": message, "branch": "main",
                                    "content": base64.b64encode(raw).decode("ascii")}
            if sha:
                body["sha"] = sha
            r = requests.put(f"{_API}/{TELEMETRY_REPO}/contents/{path}", headers=h,
                             json=body, timeout=45)
            if r.ok:
                return
            if r.status_code == 422 and "sha" not in body:
                # We saw no file, and GitHub says one exists now: another writer
                # created it first. Same as a changed file: never overwritten.
                raise WriteConflict(f"avo-telemetry write {path} failed: 422 "
                                    "(the file appeared under us; not overwritten)")
            if r.status_code != 409 or attempt == _WRITE_TRIES - 1:
                break
            logger.warning("[social-gate] avo-telemetry write %s got 409, trying again", path)
            time.sleep(_WRITE_BACKOFF[min(attempt, len(_WRITE_BACKOFF) - 1)])
    raise RuntimeError(f"avo-telemetry write {path} failed: {r.status_code}")


# --------------------------------------------------------------------------- paths
def _safe(part: Any, what: str) -> str:
    s = str(part or "")
    if not _SAFE.match(s):
        raise PacketError(f"{what} {s!r} is not a plain name")
    return s


_SAFE_FILE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,159}$")


def _safe_file(name: Any) -> str:
    s = str(name or "")
    if not _SAFE_FILE.match(s) or ".." in s:
        raise PacketError(f"file name {s!r} is not plain")
    return s


def packet_dir(brand: str, week: str) -> str:
    return f"{PACKET_ROOT}/{_safe(brand, 'brand')}/{_safe(week, 'week')}"


def packet_path(brand: str, week: str, item_id: str) -> str:
    return f"{packet_dir(brand, week)}/{_safe(item_id, 'item id')}.json"


def iris_path(packet_file: str) -> str:
    return packet_file[:-len(".json")] + ".iris.json"


def iris_request_path(packet_file: str) -> str:
    return packet_file[:-len(".json")] + ".iris-request.json"


def week_of(d: date) -> str:
    return (d - timedelta(days=d.weekday())).isoformat()


def _is_packet_name(name: str) -> bool:
    return (name.endswith(".json") and not name.endswith(".iris.json")
            and not name.endswith(".iris-request.json"))


# --------------------------------------------------------------------------- the item
@dataclass
class LoadedItem:
    """One packet as paperclip just read it, with everything worked out again."""
    path: str
    packet: Dict[str, Any]
    images: Dict[str, bytes]                       # file name -> exact bytes read
    image_shas: List[str]                          # in packet order, hashed here
    fingerprint: str
    iris_ok: bool
    iris_problem: str = ""
    item: Dict[str, Any] = field(default_factory=dict)   # the fingerprinted item
    blob_sha: str = ""                             # GitHub's hash, from the bytes read

    @property
    def road(self) -> str:
        return self.packet["road"]

    @property
    def item_id(self) -> str:
        return self.packet["item_id"]

    @property
    def state(self) -> str:
        return str(self.packet.get("state") or "")

    @property
    def ref(self) -> str:
        """Opaque reference for the page: a hash of the packet path (A6)."""
        return F.sha256_hex(self.path.encode("utf-8"))[:32]


_LOADED: Dict[str, LoadedItem] = {}
_LOADED_LOCK = threading.Lock()


def _media_entries(packet: Dict[str, Any], images: Dict[str, bytes]) -> List[Dict[str, str]]:
    out = []
    for img in packet.get("images") or []:
        out.append({"type": img.get("type") or "image",
                    "sha256": F.sha256_hex(images[img["file"]])})
    return out


def item_for(packet: Dict[str, Any], images: Dict[str, bytes]) -> Dict[str, Any]:
    """The fingerprinted item for a packet and the exact image bytes in hand."""
    road = packet.get("road")
    media = _media_entries(packet, images)
    if road == "zernio":
        z = packet.get("zernio") or {}
        return F.zernio_item(z.get("body") or {}, profile_id=str(z.get("profile_id") or ""),
                             media=media)
    if road == "export":
        e = packet.get("export") or {}
        return F.export_item(brand=packet.get("brand"), platform=e.get("platform"),
                             text=e.get("text"), first_comment=e.get("first_comment"),
                             image_sha256s=[m["sha256"] for m in media], when=e.get("when"))
    if road == "reply":
        r = packet.get("reply") or {}
        return F.reply_item(brand=packet.get("brand"), kind=r.get("kind"),
                            platform=r.get("platform"), account_id=r.get("account_id"),
                            thread_id=r.get("thread_id"), comment_id=r.get("comment_id"),
                            in_reply_to=r.get("in_reply_to"),
                            inbound_text=r.get("inbound_text") or "", message=r.get("message"))
    raise F.FingerprintError(f"unknown road {road!r}")


def iris_problem(verdict: Any, image_shas: List[str]) -> str:
    """Section 3: Iris passed only if her verdict is 'pass' and names exactly the
    image bytes in hand. Items with no image need no Iris record."""
    if not image_shas:
        return ""
    if not isinstance(verdict, dict):
        return "no Iris verdict"
    if verdict.get("verdict") != "pass":
        return f"Iris verdict is {verdict.get('verdict')!r}, not 'pass'"
    named = verdict.get("image_sha256s")
    if named is None and verdict.get("image_sha256") is not None:
        named = [verdict.get("image_sha256")]
    if not isinstance(named, list) or not all(isinstance(s, str) for s in named):
        return "Iris verdict names no image SHA-256"
    if sorted(s.lower() for s in named) != sorted(image_shas):
        return "Iris passed a different image"
    if not verdict.get("template"):
        return "Iris verdict names no brand template"
    return ""


def picture_ok(li: LoadedItem) -> bool:
    """The picture was checked: by Iris for these exact bytes, or by the release rules
    for this exact item (its fingerprint holds the picture's SHA-256)."""
    from services.social_gate_rules import rules_pass_for
    return li.iris_ok or rules_pass_for(li.fingerprint) is not None


def load_item(path: str) -> LoadedItem:
    """Read one packet, its images and its Iris verdict from avo-telemetry, and work
    out the fingerprint and the Iris match from scratch (D1)."""
    if not path.startswith(PACKET_ROOT + "/") or not _is_packet_name(path) or ".." in path:
        raise PacketError("not a packet path")
    raw = _gh_read(path)
    if raw is None:
        raise PacketError("packet not found")
    try:
        packet = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise PacketError("packet isn't JSON") from e
    if not isinstance(packet, dict) or packet.get("road") not in F.ROADS:
        raise PacketError("packet has no road")
    if path != packet_path(packet.get("brand"), packet.get("week"), packet.get("item_id")):
        raise PacketError("the packet's brand, week and item id don't match where it is filed")
    folder = path.rsplit("/", 1)[0]
    images: Dict[str, bytes] = {}
    for img in packet.get("images") or []:
        name = _safe_file((img or {}).get("file"))
        data = _gh_read(f"{folder}/{name}")
        if data is None:
            raise PacketError(f"image {name} is missing")
        images[name] = data
    item = item_for(packet, images)
    fp = F.fingerprint(item)
    shas = [F.sha256_hex(images[i["file"]]) for i in packet.get("images") or []]
    verdict_raw = _gh_read(iris_path(path)) if shas else None
    try:
        verdict = json.loads(verdict_raw.decode("utf-8")) if verdict_raw else None
    except (UnicodeDecodeError, ValueError):
        verdict = None
    problem = iris_problem(verdict, shas)
    loaded = LoadedItem(path=path, packet=packet, images=images, image_shas=shas,
                        fingerprint=fp, iris_ok=not problem, iris_problem=problem, item=item,
                        blob_sha=hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest())
    with _LOADED_LOCK:
        _LOADED[fp] = loaded
    return loaded


def find_loaded(fp: str) -> Optional[LoadedItem]:
    """S2-3: a packet paperclip read itself, found by the fingerprint the caller
    computed from what it is about to send."""
    with _LOADED_LOCK:
        return _LOADED.get(fp)


def record_for_zernio_body(body: Dict[str, Any], media: List[Dict[str, str]]
                           ) -> Optional[Dict[str, Any]]:
    """R5 for the lock: the record for a Zernio create body. For each Zernio packet
    paperclip read in this process, work the fingerprint out from THIS body and
    media (with that packet's brand), and accept only an exact match."""
    body_wo_media = {k: v for k, v in (body or {}).items() if k != "mediaItems"}
    with _LOADED_LOCK:
        candidates = [li for li in _LOADED.values() if li.road == "zernio"]
    for li in candidates:
        profile = str((li.packet.get("zernio") or {}).get("profile_id") or "")
        try:
            fp = F.fingerprint(F.zernio_item(body_wo_media, profile_id=profile, media=media))
        except F.FingerprintError:
            continue
        if fp != li.fingerprint:
            continue
        if not li.image_shas:     # ruling 3: no media, so no Iris record is needed
            return {"iris_verdict": "not_required", "image_sha256": "",
                    "packet_fingerprint": li.fingerprint, "post_id": li.item_id,
                    "profile_id": profile}
        return {"iris_verdict": "pass" if picture_ok(li) else (li.iris_problem or "missing"),
                "image_sha256": li.image_shas[0] if li.image_shas else "",
                "packet_fingerprint": li.fingerprint, "post_id": li.item_id,
                "profile_id": profile}
    return None


def forget_loaded() -> None:
    with _LOADED_LOCK:
        _LOADED.clear()


# --------------------------------------------------------------------------- listing
def list_packet_paths(**kw) -> List[str]:
    return [p for p, _ in list_packets(**kw)]


def list_packets(*, weeks_back: int = 3, weeks_ahead: int = 3,
                 today: Optional[date] = None) -> List[Tuple[str, str]]:
    """(path, GitHub's hash of the file) for every packet in the week folders near today, newest weeks last. A listing
    error raises: the caller reports it, never reads it as 'nothing waiting'."""
    today = today or datetime.now(timezone.utc).date()
    lo = (today - timedelta(weeks=weeks_back)).isoformat()
    hi = (today + timedelta(weeks=weeks_ahead + 1)).isoformat()
    out: List[Tuple[str, str]] = []
    for b in _gh_list(PACKET_ROOT):
        if b.get("type") != "dir" or not _SAFE.match(b.get("name") or "") \
                or b["name"].startswith("_"):
            continue
        for w in _gh_list(f"{PACKET_ROOT}/{b['name']}"):
            wk = w.get("name") or ""
            if w.get("type") != "dir" or not _SAFE.match(wk) or not (lo <= wk <= hi):
                continue
            for f in _gh_list(f"{PACKET_ROOT}/{b['name']}/{wk}"):
                if f.get("type") == "file" and _is_packet_name(f.get("name") or ""):
                    out.append((f"{PACKET_ROOT}/{b['name']}/{wk}/{f['name']}",
                                str(f.get("sha") or "")))
    return sorted(out)


# --------------------------------------------------------------------------- writing
def _dump(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def _with_images(packet: Dict[str, Any], images: Dict[str, bytes]) -> Dict[str, Any]:
    packet = json.loads(json.dumps(packet))
    packet["images"] = [{"file": n, "type": "image", "sha256": F.sha256_hex(b)}
                        for n, b in images.items()]
    return packet


def packet_fingerprint(packet: Dict[str, Any], images: Optional[Dict[str, bytes]] = None) -> str:
    """The fingerprint write_packet() gives this packet and these exact image bytes:
    the same one load_item() works out when it reads them back."""
    images = images or {}
    return F.fingerprint(item_for(_with_images(packet, images), images))


def write_packet(packet: Dict[str, Any], images: Optional[Dict[str, bytes]] = None,
                 *, template: str = "") -> str:
    """Write a new packet in `drafted`, its images, and (if it has images) a review
    request naming the image SHA-256 and the brand template for Iris. Returns the
    packet path. The fingerprint stored in the packet is a label; the gate always
    works it out again."""
    images = images or {}
    packet = _with_images(packet, images)
    packet.setdefault("v", 1)
    packet["state"] = "drafted"
    path = packet_path(packet["brand"], packet["week"], packet["item_id"])
    packet["fingerprint"] = F.fingerprint(item_for(packet, images))
    packet.setdefault("history", []).append(
        {"state": "drafted", "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    folder = path.rsplit("/", 1)[0]
    msg = f"studio packet: {packet['brand']} {packet['item_id']} drafted"
    for name, data in images.items():
        _safe_file(name)
        _gh_write(f"{folder}/{name}", data, msg)
    _gh_write(path, _dump(packet), msg)
    if images:
        _gh_write(iris_request_path(path), _dump({
            "item_id": packet["item_id"], "brand": packet["brand"],
            "image_sha256s": [i["sha256"] for i in packet["images"]],
            "template": template, "requested_at": packet["history"][-1]["at"],
            "note": "Iris: write <item-id>.iris.json with verdict pass or send_back, the "
                    "image SHA-256 you reviewed, the template, and the time."}), msg)
    return path


def set_state(loaded: LoadedItem, state: str, *, note: str = "",
              extra: Optional[Dict[str, Any]] = None) -> None:
    """Write the state label back. A label only: nothing reads it as authority."""
    if state not in STATES:
        raise PacketError(f"unknown state {state!r}")
    entry = {"state": state, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if note:
        entry["note"] = note[:500]
    for attempt in range(_WRITE_TRIES):
        # Read, change, write against the sha just read: another writer's change to
        # this packet in between makes the write conflict, and the label is applied
        # again on top of it instead of overwriting it.
        raw, sha = _gh_read_sha(loaded.path)
        packet = json.loads(raw.decode("utf-8")) if raw else dict(loaded.packet)
        packet["state"] = state
        if extra:
            packet.update(extra)
        packet.setdefault("history", []).append(dict(entry))
        try:
            _gh_write(loaded.path, _dump(packet),
                      f"studio packet: {packet.get('item_id')} {state}", expected_sha=sha)
        except WriteConflict:
            if attempt == _WRITE_TRIES - 1:
                raise
            continue
        loaded.packet = packet
        return


def append_audit(line: Dict[str, Any]) -> None:
    """One line per approval to avo-telemetry, as an audit copy. Never read as
    authority. Best effort: a failed audit write never blocks the gate."""
    try:
        for attempt in range(_WRITE_TRIES):
            # Append to exactly the bytes read: a line another writer added in
            # between makes the write conflict, and this line is appended again
            # after theirs. Both lines are kept.
            raw, sha = _gh_read_sha(AUDIT_PATH)
            text = (raw or b"").decode("utf-8")
            sep = "" if (not text or text.endswith("\n")) else "\n"
            try:
                _gh_write(AUDIT_PATH, (text + sep + json.dumps(line, sort_keys=True) + "\n")
                          .encode("utf-8"), "studio gate: approval audit line",
                          expected_sha=sha)
                return
            except WriteConflict:
                if attempt == _WRITE_TRIES - 1:
                    raise
    except Exception as e:  # noqa: BLE001
        logger.warning("[social-gate] audit copy not written: %s", type(e).__name__)
