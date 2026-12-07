"""Map a per-take edit.json onto scripts/cut_talking_head.py argv. Pure; no I/O.

edit.json faithfully captures the decisions an operator used to type as CLI flags.
No new editorial intelligence lives here (charter: port what exists)."""
from __future__ import annotations
from typing import List, Optional


def build_cut_argv(edit: dict, take: str, words: str, out: str,
                   script: str = "scripts/cut_talking_head.py") -> List[str]:
    brand = edit.get("brand")
    if not brand:
        raise ValueError("edit.json missing required 'brand'")
    argv: List[str] = ["python3", script, brand, take, words, out]
    hook: Optional[str] = edit.get("hook")
    if hook:
        argv += ["--hook", hook]
    for span in edit.get("cuts", []) or []:
        argv += ["--cut", span]
    corrections = edit.get("corrections")
    if corrections:
        argv += ["--corrections", corrections]
    for spec in edit.get("broll_at", []) or []:
        argv += ["--broll-at", spec]
    if edit.get("finish"):
        # a finish (e.g. eyeglass) burns its own captions over the cut
        argv += ["--no-captions"]
    return argv


# Named finishes the Cutting Room applies after the cut. Each maps to ONE canonical
# script in paperclip/scripts (single source). Eyeglass: Michael 2026-12-06.
FINISHES = {"eyeglass": "scripts/finish_eyeglass.py"}


def finish_of(edit: dict) -> Optional[str]:
    f = (edit.get("finish") or "").strip().lower() or None
    if f and f not in FINISHES:
        raise ValueError(f"unknown finish {f!r}; known: {sorted(FINISHES)}")
    return f


def build_finish_argv(edit: dict, base: str, words: str, out: str,
                      script: str = "scripts/finish_eyeglass.py",
                      beats: Optional[str] = None) -> List[str]:
    """edit.json -> finish_eyeglass.py burn argv. Options mirror eyeglass.mjs:
    scrim (Framing B), accent, logo_dir (animated logo top-center), cap_top."""
    argv = ["python3", script, "burn", base, words, out]
    if beats:
        argv += ["--beats", beats]
    if edit.get("scrim", True):
        argv += ["--scrim"]
    if edit.get("accent"):
        argv += ["--accent", edit["accent"]]
    if edit.get("logo_dir"):
        argv += ["--logo-dir", edit["logo_dir"]]
    if edit.get("cap_top"):
        argv += ["--cap-top", str(int(edit["cap_top"]))]
    return argv
