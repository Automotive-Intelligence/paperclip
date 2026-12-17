#!/usr/bin/env python3
"""tools/iris_verdict.py: the Iris seat writes her verdict on one packet's image.

Studio Social approval gate, step 2, section 3 and section 11 (CTO ruling 2).

    python3 tools/iris_verdict.py <packet path> pass|send_back <template> [--note TEXT]
                                  [--repo ~/avo-telemetry]

  * The packet path is studio_packets/<brand>/<week>/<item-id>.json in avo-telemetry.
  * The tool reads the packet and the image bytes next to it from the avo-telemetry
    checkout's origin/main, and hashes those bytes ITSELF. Iris never types a hash.
  * It writes <item-id>.iris.json next to the packet: the verdict, the image
    SHA-256 from those bytes, the template, the time and reviewer "iris", plus the
    note if given. It commits ONLY that file, on top of origin/main, and pushes it
    to avo-telemetry main. The checkout's working tree and any commits other seats
    left in it are never touched or carried.

LIMITS (ruling 2):
  * It never changes the packet's state and never calls Zernio.
  * Its only network use is the git push.
  * No paperclip service imports it (tests/test_social_gate_static.py).
  * It is the only writer of *.iris.json (same static test).
  * Items with no media need no Iris record (ruling 3), so it refuses them.

The gate is not lighter for this: at submit and at every move the gate hashes the
bytes it is about to send and compares them with this verdict (section 3), and
Michael sees the real image before he approves. What it can't prove is that the
Iris seat, rather than another session, ran this tool.

If origin/main in the checkout is behind, the push is refused as non-fast-forward;
run `git fetch origin` in the checkout and run the tool again.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from typing import Dict, List, Optional

PACKET_RE = re.compile(r"^studio_packets/[A-Za-z0-9_-]{1,160}/[A-Za-z0-9_-]{1,160}/"
                       r"[A-Za-z0-9_-]{1,160}\.json$")
FILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,200}$")
VERDICTS = ("pass", "send_back")
BASE_REF = "refs/remotes/origin/main"


class VerdictError(Exception):
    pass


def _git(repo: str, *args: str, data: Optional[bytes] = None,
         env: Optional[Dict[str, str]] = None) -> bytes:
    """Local git only. The push goes through _push(), nowhere else."""
    r = subprocess.run(["git", "-C", repo, *args], input=data, capture_output=True,
                       env={**os.environ, **(env or {})}, timeout=60)
    if r.returncode != 0:
        raise VerdictError(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout


def _push(repo: str, commit: str) -> None:
    """The tool's only network use: push the one new commit to avo-telemetry main."""
    _git(repo, "push", "origin", f"{commit}:refs/heads/main")


def _show(repo: str, path: str) -> bytes:
    return _git(repo, "show", f"{BASE_REF}:{path}")


def build_verdict(packet: Dict, images: Dict[str, bytes], verdict: str, template: str,
                  note: str, now: datetime) -> Dict:
    shas: List[str] = [hashlib.sha256(images[i["file"]]).hexdigest()
                       for i in packet.get("images") or []]
    out = {"item_id": packet.get("item_id"), "verdict": verdict,
           "image_sha256s": shas, "template": template,
           "at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
           "reviewer": "iris"}
    if len(shas) == 1:
        out["image_sha256"] = shas[0]
    if note:
        out["note"] = note[:1000]
    return out


def write_verdict(repo: str, packet_path: str, verdict: str, template: str,
                  note: str = "", now: Optional[datetime] = None) -> Dict:
    """Hash the images from origin/main, write <item-id>.iris.json as one commit on
    top of origin/main, and push it. Returns what was written and the commit."""
    if not PACKET_RE.match(packet_path or "") or packet_path.endswith((".iris.json",
                                                                      ".iris-request.json")):
        raise VerdictError("not a packet path (studio_packets/<brand>/<week>/<item-id>.json)")
    if verdict not in VERDICTS:
        raise VerdictError(f"verdict must be one of {VERDICTS}")
    if not template or not FILE_RE.match(template):
        raise VerdictError("a brand template name is required")
    try:
        packet = json.loads(_show(repo, packet_path).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise VerdictError("the packet isn't JSON") from e
    if not isinstance(packet, dict) or not packet.get("images"):
        raise VerdictError("this item has no media: it needs no Iris record (ruling 3)")
    folder = packet_path.rsplit("/", 1)[0]
    images: Dict[str, bytes] = {}
    for img in packet["images"]:
        name = (img or {}).get("file")
        if not isinstance(name, str) or not FILE_RE.match(name) or name.startswith("."):
            raise VerdictError("the packet names an image file that isn't a plain name")
        images[name] = _show(repo, f"{folder}/{name}")
    record = build_verdict(packet, images, verdict, template, note,
                           now or datetime.now(timezone.utc))
    target = packet_path[:-len(".json")] + ".iris.json"
    raw = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")

    # One commit, on top of origin/main, holding only this file. A private index
    # keeps the checkout's own index and working tree out of it.
    base = _git(repo, "rev-parse", BASE_REF).decode().strip()
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        _git(repo, "read-tree", base, env=env)
        blob = _git(repo, "hash-object", "-w", "--stdin", data=raw).decode().strip()
        _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{target}", env=env)
        tree = _git(repo, "write-tree", env=env).decode().strip()
    msg = f"iris: {record['item_id']} {verdict} ({template})\n".encode("utf-8")
    commit = _git(repo, "commit-tree", tree, "-p", base, data=msg).decode().strip()
    _push(repo, commit)
    return {"path": target, "commit": commit, "record": record}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    ap.add_argument("packet_path")
    ap.add_argument("verdict", choices=VERDICTS)
    ap.add_argument("template")
    ap.add_argument("--note", default="")
    ap.add_argument("--repo", default=os.path.expanduser("~/avo-telemetry"))
    a = ap.parse_args(argv)
    try:
        out = write_verdict(a.repo, a.packet_path, a.verdict, a.template, a.note)
    except VerdictError as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    shas = ", ".join(out["record"]["image_sha256s"])
    print(f"wrote {out['path']} ({out['record']['verdict']}, image {shas}) "
          f"in {out['commit'][:10]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
