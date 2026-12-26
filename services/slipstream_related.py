"""Slipstream standard (blog baseline 2026-12-07, fix 5): every new post joins the
brand's curated "Keep reading" map, so no post ships as an orphan.

The 2026-12-07 baseline found most not-indexed posts were orphans: on AvI 31 of
49 posts linked to no other post, on AIPG 40 of 55 had no inbound link. The fix
(automotive-intelligence PR #82, ai-phone-guy-site PR #63) is a curated map in
`src/data/related-posts.ts`: each post shows three same-topic links and gets at
least two links in. This module keeps that true for every post the engine
writes:

* the new post gets an entry with the three existing posts whose slugs best
  match its text, and
* the two best-matching existing posts swap one of their links for the new
  post, never dropping any post below two inbound links.

Matching is deterministic (slug words found in the new post's title,
description and body, rarer words weigh more): no LLM call, no spend.
The map file is edited in place, so its comments and grouping survive.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Dict, List, Tuple

LINKS_PER_POST = 3
NEW_INBOUND = 2
MIN_INBOUND = 2

_ENTRY = re.compile(r'^  "([a-z0-9-]+)": \[[^\n]*\n((?:    "[a-z0-9-]+",\n)+)  \],\n', re.M)
_STOP = {
    "what", "when", "where", "which", "while", "with", "your", "yours", "that", "this",
    "from", "into", "than", "then", "them", "they", "have", "does", "dont", "isnt",
    "about", "should", "would", "could", "their", "there", "these", "those", "after",
    "before", "more", "most", "much", "many", "really", "actually", "without", "every",
    "will", "make", "just", "only", "over", "being", "here", "need",
}


def parse_map(text: str) -> Dict[str, List[str]]:
    """slug -> its linked slugs, read from a related-posts.ts file."""
    return {m.group(1): re.findall(r'"([a-z0-9-]+)"', m.group(2)) for m in _ENTRY.finditer(text)}


def _words(slug: str) -> List[str]:
    return [w for w in slug.split("-") if len(w) > 3 and w not in _STOP]


def _scores(existing: List[str], post_text: str) -> Dict[str, float]:
    text = " ".join(re.findall(r"[a-z0-9]+", post_text.lower()))
    present = set(text.split())
    df = Counter(w for s in existing for w in set(_words(s)))
    n = max(len(existing), 1)
    out = {}
    for s in existing:
        words = _words(s)
        hit = sum(math.log(1 + n / df[w]) for w in words if w in present)
        out[s] = hit / math.sqrt(len(words) or 1)
    return out


def add_post_to_map(text: str, slug: str, post_text: str) -> Tuple[str, List[str]]:
    """Return (new_map_text, violations). On any violation the text is unchanged
    and the engine HOLDS the post."""
    current = parse_map(text)
    if len(current) < LINKS_PER_POST:
        return text, [f"related map has {len(current)} entries; cannot link a new post "
                      f"(needs at least {LINKS_PER_POST})"]
    if slug in current:
        return text, [f"slug '{slug}' already has a related-map entry (refusing duplicate)"]
    if "\n};" not in text:
        return text, ["related map has no closing '};' (cannot splice safely)"]

    score = _scores(list(current), post_text)
    ranked = sorted(current, key=lambda s: (-score[s], s))
    picks = ranked[:LINKS_PER_POST]
    if score[picks[0]] <= 0:
        return text, ["no existing post shares a topic word with the new post; "
                      "add its related-map entry by hand"]

    inbound = Counter(t for links in current.values() for t in links)
    for t in picks:
        inbound[t] += 1
    new_text = text
    feeders = 0
    for src in ranked:
        if feeders == NEW_INBOUND:
            break
        links = current[src]
        # Swap out the weakest link whose target keeps MIN_INBOUND afterwards.
        for old in sorted(links, key=lambda t: score.get(t, 0.0)):
            if inbound[old] - 1 >= MIN_INBOUND:
                block_re = re.compile(rf'^  "{re.escape(src)}": \[[^\n]*\n(?:    "[a-z0-9-]+",\n)+  \],\n', re.M)
                m = block_re.search(new_text)
                block = m.group(0)
                new_block = block.replace(f'    "{old}",\n', f'    "{slug}",\n', 1)
                new_text = new_text[:m.start()] + new_block + new_text[m.end():]
                inbound[old] -= 1
                feeders += 1
                break
    if feeders < NEW_INBOUND:
        return text, [f"could only link the new post from {feeders} existing posts "
                      f"without dropping one below {MIN_INBOUND} inbound links"]

    entry = f'  "{slug}": [\n' + "".join(f'    "{t}",\n' for t in picks) + "  ],\n"
    i = new_text.rindex("\n};")
    new_text = new_text[: i + 1] + entry + new_text[i + 1:]
    return new_text, []
