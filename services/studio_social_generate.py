"""services/studio_social_generate.py -- produce one brand's week of social posts.

ONE LLM call per brand returns a structured batch (N posts, each with per-platform
copy + one image prompt). This is the cloud port of the laptop engine's "dispatch
per-brand IM-voice writers" step: same editorial output, a single observable call
instead of a subagent fan-out. Every hard guardrail from the Studio prompt lives
in the system prompt; the gates downstream (Iris / Scrutineer / Conversion) still
review the result independently.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Dict, List

from services.studio_social_llm import LLMError, llm_json

logger = logging.getLogger(__name__)

# Platform copy-length ceilings the writer must respect. X is the hard one (the
# publish path also enforces it t.co-aware, but keeping the writer inside the
# limit avoids wasted regen).
_PLATFORM_LIMITS = {"x": 280, "linkedin": 3000, "facebook": 2000, "instagram": 2200}


class GenerationError(Exception):
    pass


# Dec 20 batch: the picture check dropped 6 of 7 AvI and 3 of 3 WD pictures, almost all
# for garbled text on screens, calculators and calendars, or car shapes. The image model
# can't draw readable text, so a picture must have nothing that could carry text.
PICTURE_RULES = (
    "PICTURE RULES for image_prompt (a picture that breaks one is thrown away):\n"
    "- Nothing that could show text or numbers: no screens, monitors, laptops, phones or "
    "tablets with anything visible on them, no dashboards, charts, documents, notes, "
    "calendars, calculators, clocks, signs, storefronts, labels or packaging.\n"
    "- No vehicles of any kind, no car parts, no showrooms or car lots.\n"
    "- No faces, no hands or handshakes. No logos, badges or brand names.\n"
    "- Follow the BRAND LOOK exactly. Describe one simple photographic scene in it, with "
    "nothing in it that carries writing. Say the colors, the camera angle and the light.\n"
)

# Dec 31 (Michael: "we need to understand pattern interrupts in our marketing, can you
# research this and make it happen"; "kallaway marketing is the master in this").
# Research: avo-telemetry marketing_deliverables/437_pattern_interrupts_research_2026-12-31.md.
# Iris (Creative Director) wrote the rule text below from it and from her Dec 30 verdicts.
# Pasted exactly; do not reword.
PICTURE_INTERRUPT = (
    "- Put one unexpected but on-topic object or pairing in the scene, inside the BRAND "
    "LOOK: the thing the first line is about, placed where it does not usually belong (an "
    "hourglass on an empty desk under a lamp at night, a phone resting on the top step of a "
    "ladder). It is the subject, in focus, not a prop in a corner.\n"
    "- The surprise comes from placement only, never from shock, damage, danger, mess, fear "
    "or effects, and the object obeys every PICTURE RULE above: nothing that carries text or "
    "numbers (no clocks, dials, key tags, sticky notes, price tags, signs).\n"
    "- One odd element per picture. Everything else in the frame is calm and exactly on the "
    "BRAND LOOK.\n"
)
PICTURE_RULES = PICTURE_RULES + PICTURE_INTERRUPT

HOOK_RULES = (
    "HOOK RULES (the first line decides whether anyone reads the rest):\n"
    "- The first line does the interrupt. Name the topic in the first six words, allow only "
    "one reading, make it about the reader's own business, and build it on a contrast "
    "between what they assume and what is true.\n"
    "- Where the platform allows, open with three short lines: line 1 names the reader's "
    "situation, line 2 is a short turn of two to four words, line 3 is a true point they "
    "did not expect. On X those three lines can be the whole post.\n"
    "- Lines 2 to 4 pay off the hook at once with the point or the concrete step it "
    "promised. The first line must still be true if the rest were deleted, and must never "
    "promise what the product does not do.\n"
    "- Use exactly one interrupt per post, chosen from HOOK_TYPES, and put its name in "
    "\"hook_type\". The picture and the first line carry that same interrupt; they are not "
    "two.\n"
    "- Vary the interrupt: no hook_type more than twice in one batch and never the same "
    "type on two days in a row.\n"
    "- Ask only questions the reader can answer about their own business. No rhetorical, "
    "yes-bait or trick questions.\n"
    "- Get surprise from specificity and contrast, never from volume: no ALL CAPS, no alarm "
    "words (urgent, breaking, warning, stop scrolling, attention), no emoji sirens, no "
    "shock, danger or fear.\n"
    "- Never write: engagement bait (comment, tag, like, share, type a word, drop an emoji), "
    "fake \"Re:\" or \"Fwd:\", fake notifications, curiosity gaps the post does not pay off "
    "(\"you won't believe\", \"nobody talks about this\", \"this changes everything\"), "
    "invented, rounded or \"up to\" numbers, \"studies show\", fake urgency or scarcity "
    "(today only, last chance, spots left, before it's too late), sentimental or guilt "
    "openers, and personal-message openers from a brand (\"Hey, quick favor\").\n"
    "- A number in a hook must come from approved_facts, from a product fact written in the "
    "brand notes, or be a plain advice number the reader acts on (\"pull the last 90 "
    "days\"). Never a number about what customers, shops or stores do.\n"
    "- Date sense: each post is given its own post date. Every time or season word "
    "(tonight, this week, year-end, new year, January, holiday, freeze, cold snap, summer) "
    "must be true on that date where the reader lives. Never name weather or an event that "
    "is not certain on that date. On or after January 1, nothing about the year closing. "
    "If unsure, write it timeless.\n"
    "- Triple alignment: choose the picture's subject first, then write the first line so "
    "the picture and the first line tell one story. Someone who sees only the picture and "
    "the first line must get the same message.\n"
    "- The hook never asks for anything. The single calm CTA stays at the end, exactly as "
    "allowed.\n"
    "- Before returning, reread every first line: topic in six words, one reading, about "
    "the reader, a contrast, true on its date, paid off by line 4. Rewrite any that fail.\n"
)

# The fixed interrupt list (Iris). Every post is tagged with one so hook performance can
# be read by type later; an unknown or missing tag is recorded as UNTAGGED, never dropped.
HOOK_TYPES = {
    "exact_situation": "one everyday moment from the reader's own workday, present tense, "
                       "naming no one.",
    "contrarian_reason": "a short line against common practice, with the reason in the next "
                         "line. Advice, never a fact about what most businesses do.",
    "specific_number": "a number from approved_facts, a product fact in the brand notes, or "
                       "a plain advice number the reader acts on.",
    "micro_story": "a cold-open scene with one concrete detail (a time, a place, an object), "
                   "written as a scenario, never as a real event or a client quote.",
    "self_test": "a check the reader can run on their own business in under ten minutes, "
                 "stated in the first line.",
    "before_after": "two short sides, the old way and the better way, where the better side "
                    "promises no result.",
    "odd_object": "the picture's one out-of-place, on-topic object is the hook, and the "
                  "first line names it.",
    "broken_format": "one short line plus the CTA among the brand's longer posts. Never "
                     "mimics a reply, a notification or a personal note.",
}
UNTAGGED = "untagged"
HOOK_TYPES_BLOCK = (
    "HOOK_TYPES (tag every post with exactly one):\n"
    + "".join(f"- {name}: {desc}\n" for name, desc in HOOK_TYPES.items())
)


def hook_type_of(value: Any) -> str:
    """The post's hook_type if it is one of HOOK_TYPES, else UNTAGGED. Never drops."""
    name = str(value or "").strip().lower()
    return name if name in HOOK_TYPES else UNTAGGED


def post_dates(week_monday: str, count: int) -> Dict[str, date]:
    """{"p1": date, ...}: the day each post key is scheduled on. Uses the same
    week_day_offsets grid as build_jobs / build_export_items, which schedule a post
    on its post_date (set from this map), so the date the writer is told is the date
    the post goes out."""
    from services.studio_social_publish import week_day_offsets
    monday = date.fromisoformat(week_monday)
    offsets = week_day_offsets(count)
    return {f"p{i + 1}": monday + timedelta(days=offsets[i % len(offsets)])
            for i in range(count)}


def _day_label(d: date) -> str:
    return f"{d:%a} {d:%b} {d.day}, {d.year}"


def _system_prompt(brand_cfg: Dict[str, Any], platforms: List[str]) -> str:
    plats = ", ".join(platforms)
    compliance = ""
    if brand_cfg.get("business_key") == "aiphoneguy":
        compliance = ("AIPG: show the buyer's world (vans, ladders, job sites, a ringing "
                      "phone), never a desk; no OEM/brand badges on vehicles. ")
    if brand_cfg.get("first_comment_cta"):
        parent = brand_cfg.get("parent_brand") or "its parent brand"
        compliance += (
            f"{brand_cfg['display_name']} is a product of {parent}; it posts on the "
            f"{parent} page. POST BODY RULES: short staccato lines, one idea per line, a "
            "blank line between lines, no paragraph blocks. NO links, NO URLs, NO web "
            "addresses anywhere in the body. Do NOT write a call to action in the body: "
            "the CTA and website are posted separately as the FIRST COMMENT. You may end "
            "with the single line 'Link in the first comment.' ")
    return (
        "You are THE STUDIO writing ONE brand's batch of social posts for next week. "
        f"Brand: {brand_cfg['display_name']}. Voice: {brand_cfg.get('voice','')}. "
        f"Editorial focus: {brand_cfg.get('themes_note','')}. "
        + (f"Hook note: {brand_cfg['hook_note']} " if brand_cfg.get("hook_note") else "")
        + f"{compliance}"
        "Return ONLY a JSON object, no prose, no fence.\n\n"
        "HARD GUARDRAILS (violating any is a failure):\n"
        "- NO em-dashes anywhere. Use periods, commas, or colons.\n"
        "- NO fabricated stats. Every number must be real and first-party, else use none.\n"
        "- NO claim stated as fact about what most stores or businesses do, what something "
        "costs, or what result it brings. Put it as a question the reader can check "
        "themselves, or as one everyday scenario that names no one.\n"
        "- One clear CTA per post, matched to the funnel stage; lead with the stake, not a self-intro.\n"
        "- No Agent-Empire jargon (no '22 agents', '5 rivers', '3 live CRMs'); translate to the buyer's value.\n"
        "- Platform-native length: X <= 280 chars INCLUDING any link; LinkedIn 1-3 short paragraphs; "
        "Facebook conversational; Instagram caption with a hook first line.\n\n"
        + HOOK_RULES + "\n" + HOOK_TYPES_BLOCK + "\n"
        + PICTURE_RULES
        + (f"BRAND LOOK: {brand_cfg['picture_look']}\n" if brand_cfg.get("picture_look") else "")
        + "\n"
        "The JSON object must have EXACTLY this shape:\n"
        '{ "posts": [ {\n'
        '   "key": "p1",                      // stable id, p1..pN\n'
        '   "theme": "one-line topic",\n'
        '   "hook_type": "one of HOOK_TYPES",\n'
        '   "platforms": { %s },              // ONLY these platforms, each a ready-to-post string\n'
        '   "image_prompt": "one simple on-brand scene that follows the PICTURE RULES"\n'
        " } ] }\n"
        "Every post MUST include every listed platform key with non-empty copy, and exactly one image_prompt."
        % ", ".join(f'"{p}": "..."' for p in platforms)
    )


def generate_posts(brand_cfg: Dict[str, Any], week_label: str, count: int) -> List[Dict[str, Any]]:
    """Return a list of post dicts for the brand. Raises GenerationError on a
    malformed result (missing platform copy, no image prompt, etc.)."""
    platforms = list(brand_cfg.get("platforms") or [])
    if not platforms:
        raise GenerationError(f"{brand_cfg.get('display_name')}: no platforms configured")
    # Dec 30: AvI p5 said "As the year closes out" on a post that went out Jan 1. The
    # writer only had the week, so each post now gets its own calendar date, and the
    # scheduler puts that post on that date (post_date below, read by build_jobs).
    try:
        dates = post_dates(week_label, count)
    except ValueError:
        raise GenerationError(f"week_label {week_label!r} is not an ISO Monday date")
    schedule = "; ".join(f"{k} posts {_day_label(d)}" for k, d in dates.items())
    user = (f"Write {count} distinct social posts for the week of {week_label}. "
            f"Each post targets these platforms: {', '.join(platforms)}. "
            f"Use exactly these keys, one post each, and write each post for its own "
            f"post date: {schedule}. "
            "Vary the angle across the posts. Return only the JSON object.")
    try:
        obj = llm_json(_system_prompt(brand_cfg, platforms), user)
    except LLMError as e:
        raise GenerationError(f"LLM failed: {e}")

    posts = obj.get("posts")
    if not isinstance(posts, list) or not posts:
        raise GenerationError("no posts in generated batch")
    # Resilient parse: SKIP a malformed post (the LLM intermittently drops a field
    # like image_prompt or a platform string), keep the good ones. One bad post must
    # not sink the whole brand (it did: "post p2: no image_prompt" held all of WD).
    # Only fail the brand if NOTHING valid survives.
    clean: List[Dict[str, Any]] = []
    skipped: List[str] = []
    used: set = set()
    for i, post in enumerate(posts):
        key = str(post.get("key") or f"p{i + 1}")
        # The key decides the post's date. A key we did not hand out (or a repeat)
        # has no date its words were written for, so it cannot be scheduled honestly.
        if key not in dates or key in used:
            skipped.append(f"{key}: key not one of p1..p{count} (no post date)"); continue
        plats = post.get("platforms")
        if not isinstance(plats, dict):
            skipped.append(f"{key}: platforms missing"); continue
        if any(not isinstance(plats.get(p), str) or not str(plats.get(p, "")).strip()
               for p in platforms):
            skipped.append(f"{key}: empty platform copy"); continue
        if not str(post.get("image_prompt") or "").strip():
            skipped.append(f"{key}: no image_prompt"); continue
        used.add(key)
        hook_type = hook_type_of(post.get("hook_type"))
        if hook_type == UNTAGGED:
            logger.info("[studio-social] %s %s: hook_type %r not in HOOK_TYPES, kept as %s",
                        brand_cfg.get("display_name"), key, post.get("hook_type"), UNTAGGED)
        clean.append({
            "key": key,
            "theme": str(post.get("theme") or "").strip(),
            "platforms": {p: plats[p].strip() for p in platforms},
            "image_prompt": post["image_prompt"].strip(),
            "hook_type": hook_type,
            "post_date": dates[key].isoformat(),
        })
    if skipped:
        logger.warning("[studio-social] %s: skipped %d malformed post(s): %s",
                       brand_cfg.get("display_name"), len(skipped), "; ".join(skipped))
    if not clean:
        raise GenerationError(f"no valid posts in generated batch (skipped: {'; '.join(skipped)})")
    return clean
