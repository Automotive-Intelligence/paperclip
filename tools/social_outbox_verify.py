#!/usr/bin/env python3
"""tools/social_outbox_verify.py: the laptop pull's check on export packs (D3).

Studio Social approval gate, step 2, section 4. The outbox in avo-telemetry can be
edited after a pack is released, so before a pack reaches ~/social-outbox the
laptop pull works out each item's fingerprint again, from MANIFEST.json's fields
and the image bytes on disk, with the same function the gate uses
(services/social_gate_fingerprint.py), and refuses any mismatch. It also renders
POSTS.md again from the manifest and refuses a POSTS.md that differs. A pack with
no manifest is refused. This is detection, not the gate: nothing unapproved is
ever written to the outbox in the first place.

Usage: social_outbox_verify.py <staging_dir> <dest_dir>
Copies only the packs that pass into <dest_dir>/<brand>/<label>/. Refused packs
are listed on stderr and in <dest_dir>/.refused. Exit code 3 if any was refused.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from typing import List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import social_gate_fingerprint as F  # noqa: E402


def check_pack(folder: str) -> List[str]:
    """Problems with one pack folder; empty means it matches its manifest."""
    mpath = os.path.join(folder, "MANIFEST.json")
    if not os.path.isfile(mpath):
        return ["no MANIFEST.json"]
    try:
        with open(mpath, encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (OSError, ValueError):
        return ["MANIFEST.json is unreadable"]
    problems: List[str] = []
    for n, it in enumerate(manifest.get("items") or [], 1):
        name = it.get("image_file")
        shas = []
        if name:
            p = os.path.join(folder, os.path.basename(str(name)))
            if not os.path.isfile(p):
                problems.append(f"item {n}: image {name} is missing")
                continue
            with open(p, "rb") as fh:
                shas = [F.sha256_hex(fh.read())]
        try:
            fp = F.fingerprint(F.export_item(
                brand=manifest.get("brand"), platform=it.get("platform"), text=it.get("text"),
                first_comment=it.get("first_comment"), image_sha256s=shas, when=it.get("when")))
        except F.FingerprintError as e:
            problems.append(f"item {n}: {e}")
            continue
        if fp != it.get("fingerprint"):
            problems.append(f"item {n}: fingerprint does not match the manifest")
    if not manifest.get("items"):
        problems.append("manifest lists no items")
    try:
        from services.social_outbox import render_pack
        with open(os.path.join(folder, "POSTS.md"), encoding="utf-8") as fh:
            on_disk = fh.read()
        if on_disk != render_pack(manifest.get("brand_display") or "", manifest.get("label") or "",
                                  manifest.get("items") or []):
            problems.append("POSTS.md differs from the approved items")
    except OSError:
        problems.append("POSTS.md is missing")
    return problems


def verify_tree(staging: str, dest: str) -> Tuple[List[str], List[Tuple[str, List[str]]]]:
    passed, refused = [], []
    for brand in sorted(os.listdir(staging)):
        bdir = os.path.join(staging, brand)
        if not os.path.isdir(bdir) or brand.startswith("."):
            continue
        for label in sorted(os.listdir(bdir)):
            pdir = os.path.join(bdir, label)
            if not os.path.isdir(pdir):
                continue
            problems = check_pack(pdir)
            rel = f"{brand}/{label}"
            if problems:
                refused.append((rel, problems))
                continue
            out = os.path.join(dest, brand, label)
            if os.path.isdir(out):
                shutil.rmtree(out)
            shutil.copytree(pdir, out)
            passed.append(rel)
    return passed, refused


def main(argv: List[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    staging, dest = argv[1], argv[2]
    os.makedirs(dest, exist_ok=True)
    passed, refused = verify_tree(staging, dest)
    with open(os.path.join(dest, ".refused"), "w", encoding="utf-8") as fh:
        for rel, problems in refused:
            fh.write(f"{rel}: {'; '.join(problems)}\n")
    for rel, problems in refused:
        print(f"REFUSED {rel}: {'; '.join(problems)}", file=sys.stderr)
    print(f"verified {len(passed)} pack(s), refused {len(refused)}")
    return 3 if refused else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
