"""services/social_gate_record.py: the gate record every public post needs.

Studio Social approval gate, steps 1 and 2 (agent-gateway
team/next/cto-spec-studio-social-gate-step-1-2026-12-14.md and
team/next/cto-spec-studio-social-gate-step-2-2026-12-14.md).

Nothing from paperclip becomes public, or ready for someone to post, unless its
gate record is complete:
  1. an Iris pass that names the SHA-256 fingerprint of that exact image;
  2. the item's fingerprint (services/social_gate_fingerprint.py);
  3. a release proof for that same fingerprint: the release rules passed it
     (services/social_gate_rules.py, Dec 20, 2026), or Michael signed it with his
     passkey on the approval page (step 2, Variant A). Never in the Zernio dashboard: a dashboard
     approval is pulled back by the checker.

THE RECORD FORMAT the lock checks for a Zernio create (R5):

    {
      "iris_verdict": "pass",                 # Iris's verdict, exactly "pass"
                                              # ("not_required" only for a post
                                              # with no media at all, ruling 3)
      "image_sha256": "<64 hex>",             # SHA-256 of the exact image bytes
                                              # ("" only for a post with no media)
      "packet_fingerprint": "<64 hex>",       # the item's fingerprint
      "post_id": "<our item id>",             # ties packet, record and Zernio post
      "profile_id": "<Zernio profile>",       # the brand, part of the fingerprint
    }

STEP 2: the lookups below are real. They find a record only among packets
paperclip itself read from avo-telemetry (services/social_gate_store.py), and only
by the fingerprint worked out from what is about to be sent (S2-3). The
fingerprint is the one function in services/social_gate_fingerprint.py. An
approval counts only if its stored signature verifies again against the pinned
key (services/social_gate_release.verified_approval_for). There is deliberately
no argument, setting or env var here that makes a lookup succeed.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional

RECORD_FIELDS = ("iris_verdict", "image_sha256", "packet_fingerprint", "post_id")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def sha256_hex(raw: bytes) -> str:
    """Fingerprint of exact bytes (an image file, for example)."""
    return hashlib.sha256(raw).hexdigest()


def record_problems(record: Any, *, expected_packet_fingerprint: str,
                    image_sha256s: Optional[List[str]] = None) -> List[str]:
    """Why a record is not complete. An empty list means complete. Unknown or
    malformed input is never complete.

    image_sha256s is the media the caller is about to send, hashed from bytes it
    holds. Left out, an image is required (step 1 behaviour). An empty list means
    a post with NO media (ruling 3): then the record must name no image and Iris
    is not required; any media at all and the Iris pass must name its bytes."""
    if not isinstance(record, dict):
        return ["no gate record"]
    problems: List[str] = []
    text_only = image_sha256s is not None and len(image_sha256s) == 0
    fields = [f for f in RECORD_FIELDS if not (text_only and f == "image_sha256")]
    for f in fields:
        if not record.get(f):
            problems.append(f"record missing {f}")
    verdict = record.get("iris_verdict")
    allowed = ("not_required",) if text_only else ("pass",)
    if verdict is not None and verdict not in allowed:
        problems.append(f"iris verdict is {verdict!r}, not {allowed[0]!r}")
    img = str(record.get("image_sha256") or "")
    if text_only and img:
        problems.append("record names an image but the post carries no media")
    if img and not _HEX64.match(img):
        problems.append("image_sha256 is not a SHA-256 hex digest")
    if image_sha256s and img and img != image_sha256s[0]:
        problems.append("image_sha256 is not the image being sent")
    fp = str(record.get("packet_fingerprint") or "")
    if fp and not _HEX64.match(fp):
        problems.append("packet_fingerprint is not a SHA-256 hex digest")
    if fp and fp != (expected_packet_fingerprint or ""):
        problems.append("packet_fingerprint does not match what is being sent")
    return problems


# --------------------------------------------------------------------------- lookups
def find_record_for_post(body: Dict[str, Any], media: List[Dict[str, str]]) -> Optional[Dict[str, Any]]:
    """The Iris record for a Zernio create body, or None. media is [{type, sha256}]
    worked out by the lock from bytes it uploaded itself in this run (S2-2)."""
    from services import social_gate_store as store
    return store.record_for_zernio_body(body, media)


# --------------------------------------------------------------------------- export release
def export_release_problems(brand: str, items: List[Dict[str, Any]],
                            images: Dict[str, bytes]) -> List[str]:
    """Release check for an export pack (spec R6, step 2 section 4). The pack is
    released only if EVERY item has an Iris pass naming the exact bytes about to be
    written and a verified approval of that same fingerprint. Any problem means the
    pack is not written at all (SP2)."""
    from services import social_gate_fingerprint as F
    from services import social_gate_release as release
    from services import social_gate_store as store
    if not items:
        return ["pack has no items"]
    problems: List[str] = []
    for n, item in enumerate(items, 1):
        label = f"item {n} ({item.get('platform') or '?'})"
        name = item.get("image_file")
        if name and name not in images:
            problems.append(f"{label}: image {name} is not in the pack")
            continue
        shas = [F.sha256_hex(images[name])] if name else []
        try:
            fp = F.fingerprint(F.export_item(
                brand=brand, platform=item.get("platform"), text=item.get("text"),
                first_comment=item.get("first_comment"), image_sha256s=shas,
                when=item.get("when")))
        except F.FingerprintError as e:
            problems.append(f"{label}: {e}")
            continue
        loaded = store.find_loaded(fp)
        if loaded is None or loaded.road != "export":
            problems.append(f"{label}: no packet for this exact item")
            continue
        if not store.picture_ok(loaded):
            problems.append(f"{label}: {loaded.iris_problem}")
        if release.release_proof_for(fp) is None:
            problems.append(f"{label}: the release rules haven't passed it")
    return problems
