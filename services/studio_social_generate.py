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
from datetime import datetime
from typing import Any, Dict, List, Optional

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


# Dec 22 test round: the release reviewer refused AvI posts that ended with two
# different next steps ("ask the vendor X" and then "ask for Y"). The reviewer's
# "one clear next step" judgment stays; the writer is told the rule plainly.
ONE_CTA_RULE = (
    "- EXACTLY ONE call to action per post: one link or one ask, said once, at the end. "
    "Never a second, different next step anywhere in the post (not 'check X' and then "
    "'ask for Y', not 'book a call' and then 'download the guide'). Advice in the body "
    "is said as what the reader will notice or learn, not as another thing to go do. "
    "If the brand posts its call to action as a first comment, that comment is the one "
    "ask: the body adds no other ask.\n")


def _system_prompt(brand_cfg: Dict[str, Any], platforms: List[str],
                   now: Optional[datetime] = None) -> str:
    from services.social_gate_rules import today_line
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
        f"{today_line(now)} "
        f"Brand: {brand_cfg['display_name']}. Voice: {brand_cfg.get('voice','')}. "
        f"Editorial focus: {brand_cfg.get('themes_note','')}. "
        f"{compliance}"
        "Return ONLY a JSON object, no prose, no fence.\n\n"
        "HARD GUARDRAILS (violating any is a failure):\n"
        "- NO em-dashes anywhere. Use periods, commas, or colons.\n"
        "- NO fabricated stats. Every number must be real and first-party, else use none.\n"
        "- NO claim stated as fact about what most stores or businesses do, what something "
        "costs, or what result it brings. Put it as a question the reader can check "
        "themselves, or as one everyday scenario that names no one.\n"
        + ONE_CTA_RULE +
        "- Match the CTA to the funnel stage; lead with the stake, not a self-intro.\n"
        "- No Agent-Empire jargon (no '22 agents', '5 rivers', '3 live CRMs'); translate to the buyer's value.\n"
        "- Platform-native length: X <= 280 chars INCLUDING any link; LinkedIn 1-3 short paragraphs; "
        "Facebook conversational; Instagram caption with a hook first line.\n\n"
        + PICTURE_RULES
        + (f"BRAND LOOK: {brand_cfg['picture_look']}\n" if brand_cfg.get("picture_look") else "")
        + "\n"
        "The JSON object must have EXACTLY this shape:\n"
        '{ "posts": [ {\n'
        '   "key": "p1",                      // stable id, p1..pN\n'
        '   "theme": "one-line topic",\n'
        '   "platforms": { %s },              // ONLY these platforms, each a ready-to-post string\n'
        '   "image_prompt": "one simple on-brand scene that follows the PICTURE RULES"\n'
        " } ] }\n"
        "Every post MUST include every listed platform key with non-empty copy, and exactly one image_prompt."
        % ", ".join(f'"{p}": "..."' for p in platforms)
    )


def generate_posts(brand_cfg: Dict[str, Any], week_label: str, count: int,
                   now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Return a list of post dicts for the brand. Raises GenerationError on a
    malformed result (missing platform copy, no image prompt, etc.)."""
    platforms = list(brand_cfg.get("platforms") or [])
    if not platforms:
        raise GenerationError(f"{brand_cfg.get('display_name')}: no platforms configured")
    user = (f"Write {count} distinct social posts for the week of {week_label}. "
            f"Each post targets these platforms: {', '.join(platforms)}. "
            "Vary the angle across the posts. Return only the JSON object.")
    try:
        obj = llm_json(_system_prompt(brand_cfg, platforms, now), user)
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
    for i, post in enumerate(posts):
        key = str(post.get("key") or f"p{i + 1}")
        plats = post.get("platforms")
        if not isinstance(plats, dict):
            skipped.append(f"{key}: platforms missing"); continue
        if any(not isinstance(plats.get(p), str) or not str(plats.get(p, "")).strip()
               for p in platforms):
            skipped.append(f"{key}: empty platform copy"); continue
        if not str(post.get("image_prompt") or "").strip():
            skipped.append(f"{key}: no image_prompt"); continue
        clean.append({
            "key": key,
            "theme": str(post.get("theme") or "").strip(),
            "platforms": {p: plats[p].strip() for p in platforms},
            "image_prompt": post["image_prompt"].strip(),
        })
    if skipped:
        logger.warning("[studio-social] %s: skipped %d malformed post(s): %s",
                       brand_cfg.get("display_name"), len(skipped), "; ".join(skipped))
    if not clean:
        raise GenerationError(f"no valid posts in generated batch (skipped: {'; '.join(skipped)})")
    return clean
