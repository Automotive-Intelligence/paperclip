"""services/social_gate_record.py: the gate record every public post needs.

Studio Social approval gate, step 1 (spec R5 and R6, agent-gateway
team/next/cto-spec-studio-social-gate-step-1-2026-12-14.md).

Nothing from paperclip becomes public, or ready for someone to post, unless its
gate record is complete:
  1. an Iris pass that names the SHA-256 fingerprint of that exact image;
  2. a fingerprint of the words, first comment, image and target together
     (the packet fingerprint);
  3. Michael's approval of that same fingerprint.

On the Zernio road, item 3 happens in the Zernio dashboard after the lock has
created the post as pending_approval. On the export road (paste-ready packs in
the outbox), item 3 must be on record here before any pack is written.

THE RECORD FORMAT (defined in step 1; the engine writing records is step 2):

    {
      "iris_verdict": "pass",                 # Iris's verdict, exactly "pass"
      "image_sha256": "<64 hex>",             # SHA-256 of the exact image bytes
      "packet_fingerprint": "<64 hex>",       # packet_fingerprint(...) below
      "post_id": "<our post id>",             # ties packet, record and Zernio post
    }

WHAT STEP 1 DOES: there is no record store yet. find_record_for_post and
find_approval return None for everything, so every create is refused by the
lock and every export pack is held. That fails closed. Step 2 replaces the two
lookups with the real store (and verifies the uploaded image bytes against
image_sha256). There is deliberately no argument, setting or env var here that
makes a lookup succeed.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, Iterable, List, Optional

RECORD_FIELDS = ("iris_verdict", "image_sha256", "packet_fingerprint", "post_id")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def sha256_hex(raw: bytes) -> str:
    """Fingerprint of exact bytes (an image file, for example)."""
    return hashlib.sha256(raw).hexdigest()


def _norm_targets(targets: Iterable[Any]) -> List[List[str]]:
    out: List[List[str]] = []
    for t in targets or []:
        if isinstance(t, dict):
            aid = t.get("accountId")
            if isinstance(aid, dict):
                aid = aid.get("_id")
            out.append([str(t.get("platform") or ""), str(aid or "")])
        else:
            out.append([str(t), ""])
    return sorted(out)


def packet_fingerprint(*, words: str, first_comments: Iterable[str],
                       image_sha256s: Iterable[str], targets: Iterable[Any]) -> str:
    """SHA-256 over the words, first comment(s), image fingerprint(s) and target(s)
    together, in a canonical form. Any change to any of them changes it."""
    canonical = json.dumps({
        "words": (words or "").strip(),
        "first_comments": sorted((c or "").strip() for c in first_comments or []),
        "image_sha256s": sorted((s or "").strip().lower() for s in image_sha256s or []),
        "targets": _norm_targets(targets),
    }, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def record_problems(record: Any, *, expected_packet_fingerprint: str) -> List[str]:
    """Why a record is not complete. An empty list means complete. Unknown or
    malformed input is never complete."""
    if not isinstance(record, dict):
        return ["no gate record"]
    problems: List[str] = []
    for f in RECORD_FIELDS:
        if not record.get(f):
            problems.append(f"record missing {f}")
    verdict = record.get("iris_verdict")
    if verdict is not None and verdict != "pass":
        problems.append(f"iris verdict is {verdict!r}, not 'pass'")
    img = str(record.get("image_sha256") or "")
    if img and not _HEX64.match(img):
        problems.append("image_sha256 is not a SHA-256 hex digest")
    fp = str(record.get("packet_fingerprint") or "")
    if fp and not _HEX64.match(fp):
        problems.append("packet_fingerprint is not a SHA-256 hex digest")
    if fp and fp != (expected_packet_fingerprint or ""):
        problems.append("packet_fingerprint does not match what is being sent")
    return problems


# --------------------------------------------------------------------------- lookups
# Step 1: no store exists. Step 2 replaces these two functions. Neither takes or
# reads anything that could make it say yes.

def find_record_for_post(body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The Iris record for a Zernio create body, or None. Step 1: always None."""
    return None


def find_approval(packet_fp: str) -> Optional[Dict[str, Any]]:
    """Michael's approval of a packet fingerprint, or None. Step 1: always None.
    How Michael approves an export item is a step 2 design question."""
    return None


def find_record_for_export_item(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The Iris record for one export-pack item, or None. Step 1: always None."""
    return None


# --------------------------------------------------------------------------- export release
def export_item_fingerprint(item: Dict[str, Any], image_sha256: str) -> str:
    return packet_fingerprint(
        words=item.get("text") or "",
        first_comments=[item["first_comment"]] if item.get("first_comment") else [],
        image_sha256s=[image_sha256] if image_sha256 else [],
        targets=[{"platform": item.get("platform") or "", "accountId": ""}],
    )


def export_release_problems(items: List[Dict[str, Any]]) -> List[str]:
    """Release check for an export pack (spec R6). The pack is released only if
    EVERY item has a complete Iris record and Michael's approval of that same
    fingerprint. Any problem means the pack is not written at all."""
    if not items:
        return ["pack has no items"]
    problems: List[str] = []
    for n, item in enumerate(items, 1):
        label = f"item {n} ({item.get('platform') or '?'})"
        record = find_record_for_export_item(item)
        if record is None:
            problems.append(f"{label}: no Iris record")
            continue
        fp = export_item_fingerprint(item, str(record.get("image_sha256") or ""))
        for p in record_problems(record, expected_packet_fingerprint=fp):
            problems.append(f"{label}: {p}")
        approval = find_approval(fp)
        if not isinstance(approval, dict) or approval.get("packet_fingerprint") != fp:
            problems.append(f"{label}: no approval from Michael of this fingerprint")
    return problems
