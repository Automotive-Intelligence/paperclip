"""Manual-posting outbox: paste-ready social packs instead of Zernio sends.

Michael took Worship Digital, Book'd and Agent Empire OFF automated posting on
2026-09-03 because Zernio costs real money. Those brands still get produced and
gated exactly as before; the only thing that changes is the last mile. Instead
of calling the loader, the engines write a pack here and he posts by hand.

Export mode makes ZERO Zernio calls for the brand: no account resolution, no
media upload, no schedule. That is the point. A pack that quietly still uploaded
its images would keep billing while looking like a saving.

Delivery is the repo (avo-telemetry/social_outbox/), which the laptop mirrors
into ~/Documents/Social Outbox via tools/social_outbox_pull.sh. The repo is the
durable copy; the folder is the one Michael actually opens.

APPROVAL GATE (step 1, R6): a pack is a post someone can paste, so it goes
through the same gate. export() writes NOTHING unless every item has a complete
Iris record and Michael's approval of that same fingerprint
(services/social_gate_record.export_release_problems). A pack marked "not
released" would still be readable and postable by hand, so a held pack is not
written at all. There is no argument, setting or env var that releases early.

Step 2: export() is called by the gate's release (services/social_gate_release
.release_pack) once every item in the pack has a verified approval, and it checks
again itself from the bytes it is about to write. A written pack carries
MANIFEST.json with each item's fingerprint, so the laptop pull
(tools/social_outbox_verify.py) can work each one out again and refuse a pack
someone edited after release (D3). That is detection, not the gate.
"""
from __future__ import annotations

import base64
import json
import logging
from typing import Any, Dict, List, Optional

import requests

from services import social_gate_record as _gate

logger = logging.getLogger(__name__)

TELEMETRY_REPO = "salesdroid/avo-telemetry"
OUTBOX_ROOT = "social_outbox"


def _headers(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def _put(path: str, raw: bytes, message: str, token: str) -> None:
    """Contents-API PUT of BYTES. The engine's own _commit_files_to_main encodes
    str only, which cannot carry a PNG; a pack without its image is not postable."""
    h = _headers(token)
    cur = requests.get(f"https://api.github.com/repos/{TELEMETRY_REPO}/contents/{path}",
                       headers=h, timeout=30)
    body: Dict[str, Any] = {"message": message, "branch": "main",
                            "content": base64.b64encode(raw).decode("ascii")}
    if cur.ok and isinstance(cur.json(), dict) and cur.json().get("sha"):
        body["sha"] = cur.json()["sha"]
    r = requests.put(f"https://api.github.com/repos/{TELEMETRY_REPO}/contents/{path}",
                     headers=h, json=body, timeout=45)
    if not r.ok:
        raise RuntimeError(f"outbox commit {path} failed: {r.status_code} {r.text[:160]}")


def render_pack(brand_display: str, label: str, items: List[Dict[str, Any]]) -> str:
    """Paste-ready markdown. One block per post per platform, in posting order,
    each carrying its suggested time, its image, and nothing else to decode."""
    out = [f"# {brand_display}: social pack, {label}", "",
           "Posted BY HAND. Nothing here was sent to Zernio.",
           "Copy the block, attach the named image, post in the window shown.", ""]
    for n, it in enumerate(sorted(items, key=lambda x: (x.get("when") or "", x.get("platform", ""))), 1):
        out.append(f"## {n}. {it.get('platform', '?').upper()}  |  {it.get('when') or 'any time'}")
        img = it.get("image_file") or it.get("image_url")
        out.append(f"Image: {img}" if img else "Image: none (text only)")
        out.append("")
        out.append("```")
        out.append(it.get("text") or "")          # exactly as approved, never trimmed
        out.append("```")
        if it.get("first_comment"):
            out.append("First comment:")
            out.append("```")
            out.append(it["first_comment"])
            out.append("```")
        out.append("")
    return "\n".join(out)


def build_manifest(brand_key: str, brand_display: str, label: str,
                   items: List[Dict[str, Any]], images: Dict[str, bytes]) -> Dict[str, Any]:
    """Each item's fields and fingerprint, as written (D3)."""
    from services import social_gate_fingerprint as F
    rows = []
    for it in items:
        name = it.get("image_file")
        shas = [F.sha256_hex(images[name])] if name else []
        fp = F.fingerprint(F.export_item(brand=brand_key, platform=it.get("platform"),
                                         text=it.get("text"),
                                         first_comment=it.get("first_comment"),
                                         image_sha256s=shas, when=it.get("when")))
        rows.append({"platform": it.get("platform"), "text": it.get("text"),
                     "first_comment": it.get("first_comment"), "when": it.get("when"),
                     "image_file": name, "fingerprint": fp})
    return {"v": 1, "brand": brand_key, "brand_display": brand_display, "label": label,
            "items": rows}


def export(brand_key: str, brand_display: str, label: str,
           items: List[Dict[str, Any]], token: str,
           images: Optional[Dict[str, bytes]] = None) -> Dict[str, Any]:
    """Commit the pack under social_outbox/<brand>/<label>/: the images its items
    name, POSTS.md and MANIFEST.json. Only if the release check passes for every
    item, from these exact bytes (R6, S2-2). Otherwise nothing is written and the
    result says held."""
    folder = f"{OUTBOX_ROOT}/{brand_key}/{label}"
    images = dict(images or {})
    problems = _gate.export_release_problems(brand_key, items, images)
    if problems:
        logger.warning("[outbox] %s %s: NOT RELEASED, nothing written (%d item(s)): %s",
                       brand_key, label, len(items), "; ".join(problems[:5]))
        return {"ok": False, "released": False, "held": True, "folder": folder,
                "files": [], "posts": 0, "problems": problems,
                "reason": "approval gate: pack not released (" + problems[0] + ")"}
    named = {it.get("image_file") for it in items if it.get("image_file")}
    manifest = build_manifest(brand_key, brand_display, label, items, images)
    msg = f"social outbox: {brand_display} {label} (manual posting)"
    written = []
    for name in sorted(named):
        _put(f"{folder}/{name}", images[name], msg, token)
        written.append(name)
    md = render_pack(brand_display, label, items)
    _put(f"{folder}/POSTS.md", md.encode("utf-8"), msg, token)
    written.append("POSTS.md")
    _put(f"{folder}/MANIFEST.json",
         (json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"),
         msg, token)
    written.append("MANIFEST.json")
    logger.info("[outbox] %s %s: wrote %d file(s), %d post(s), ZERO zernio calls",
                brand_key, label, len(written), len(items))
    return {"ok": True, "released": True, "folder": folder, "files": written,
            "posts": len(items), "fingerprints": [r["fingerprint"] for r in manifest["items"]]}
