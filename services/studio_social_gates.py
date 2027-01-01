"""services/studio_social_gates.py -- the three Studio gates, ported to the cloud.

Each gate is an INDEPENDENT review call (the checker is never the producer), just
like the laptop engine's independent-reviewer subagents:

  1. iris_review(png, cfg)   -- multimodal: LOOK at the image, hunt for reasons to
     REJECT (garbled/misspelled text, OEM badges, faces, off-palette, AI artifacts).
     A failed image DROPS its post (studio prompt STEP 4.1).
  2. scrutineer_review(posts) -- adversarial copy editor: hook, no fabricated stats,
     CTA, compliance, craft. Returns fixed copy.
  3. conversion_review(posts) -- direct-response: one CTA per post matched to the
     funnel stage, the stake stated plainly, objection pre-answered.

sanitize_em_dashes() is a DETERMINISTIC final guard so the "no em-dashes" rule can
never ship broken because a model forgot.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List

from services.studio_social_llm import LLMError, llm_json

logger = logging.getLogger(__name__)

_EMDASH_RE = re.compile(r"\s*[—–]\s*")  # em dash / en dash w/ surrounding space


def sanitize_em_dashes(text: str) -> str:
    """Replace any em/en dash with ', ' and collapse the double spaces it can
    create. Deterministic belt-and-suspenders on the hard 'no em-dashes' rule."""
    out = _EMDASH_RE.sub(", ", text)
    return re.sub(r" {2,}", " ", out).strip()


def sanitize_posts(posts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Apply the em-dash guard to every platform string of every post."""
    for post in posts:
        plats = post.get("platforms") or {}
        for p, text in list(plats.items()):
            if isinstance(text, str):
                plats[p] = sanitize_em_dashes(text)
    return posts


def iris_review(image_bytes: bytes, brand_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Independent visual gate for ONE image. Returns {"passed": bool, "reason": str}.
    Given ONLY the rendered PNG + the brand's visual standards (never the caption
    or any intent to pass), and told to hunt for reasons to REJECT."""
    system = (
        "You are IRIS, an independent visual reviewer. You are shown ONE rendered "
        "image for the brand '%s' and NOTHING about the caption or the intent. Your "
        "job is to hunt for reasons to REJECT it, not to approve it. "
        "Brand notes (the topics its posts cover, and what it must not look like): %s. "
        "You can't see the post's words, so never fail a picture for not showing the "
        "post's topic or the brand's services: abstract, mood and quiet-interior pictures "
        "with no text are normal and are a pass on that count. Fail only for a hard fail "
        "below, or when the picture plainly looks like a different kind of business or "
        "breaks a 'no' or 'not' in the brand notes. "
        "HARD FAILS (any one = FAIL): garbled, misspelled, or gibberish rendered text "
        "anywhere in the image; a real OEM logo or vehicle badge; a recognizable luxury "
        "OEM vehicle (Mercedes/Audi/BMW grille); an off-palette or off-brand look; a "
        "fabricated human face presented as a real person; obvious AI artifacts "
        "(warped hands, melted objects, nonsense UI). "
        "Return ONLY JSON: {\"passed\": true|false, \"reason\": \"specific reason\"}."
        % (brand_cfg.get("display_name", ""), brand_cfg.get("themes_note", ""))
    )
    try:
        out = llm_json(system, "Review this image. Return only the JSON verdict.",
                       images=[image_bytes], max_tokens=400)
    except LLMError as e:
        # A gate that cannot run must FAIL CLOSED (never pass an unreviewed image).
        logger.warning("[studio-social] iris review errored, failing closed: %s", e)
        return {"passed": False, "reason": f"iris review error: {e}"}
    return {"passed": bool(out.get("passed")), "reason": str(out.get("reason") or "")}


# Every pass after the writer sees each post's date and hook, so it can't add a day
# or season word that is false on the day the post goes out, and can't throw away the
# interrupt the writer chose (Dec 31, Iris's HOOK_RULES in studio_social_generate).
POST_DATE_RULE = (
    "Each post goes out on its post_date, so any day, date, holiday or season words in "
    "it must be true on that date.")
KEEP_HOOK_AND_DATE = (
    "KEEP THE HOOK AND THE DATE: " + POST_DATE_RULE + " Keep each post's first line and "
    "the interrupt its hook_type names. Change the first line only to fix a rule it "
    "breaks, and then keep the same hook_type. Never add alarm words, ALL CAPS, shock, "
    "danger or fear.")


def _with_date_and_hook(post: Dict[str, Any], body: Dict[str, Any]) -> Dict[str, Any]:
    """Add the post's post_date and hook_type to what a pass sends, when the post has
    them. Posts without them (old callers) send exactly what they sent before."""
    for field in ("post_date", "hook_type"):
        if post.get(field):
            body[field] = post[field]
    return body


def _review_copy(posts: List[Dict[str, Any]], system: str, label: str) -> Dict[str, Any]:
    """Shared shape for the two copy gates: send the posts, get back fixed copy
    keyed by post key + platform, plus notes. On error the copy passes through
    unchanged (copy gates refine, they do not DROP posts)."""
    import json as _json
    system = system + "\n\n" + KEEP_HOOK_AND_DATE
    user = ("Review and, where needed, rewrite this copy. Return ONLY JSON: "
            "{\"posts\": {\"<key>\": {\"<platform>\": \"fixed text\"}}, \"notes\": [\"...\"]}. "
            "Keep every key and platform present; return the original text if it needs no change.\n\n"
            + _json.dumps([_with_date_and_hook(p, {"key": p["key"], "platforms": p["platforms"]})
                           for p in posts]))
    try:
        out = llm_json(system, user, max_tokens=6000)
    except LLMError as e:
        logger.warning("[studio-social] %s errored, passing copy through: %s", label, e)
        return {"posts": posts, "notes": [f"{label} error (passed through): {e}"]}
    fixed = out.get("posts") or {}
    for post in posts:
        pf = fixed.get(post["key"]) or {}
        for plat, text in list(post["platforms"].items()):
            new = pf.get(plat)
            if isinstance(new, str) and new.strip():
                post["platforms"][plat] = new.strip()
    return {"posts": posts, "notes": list(out.get("notes") or [])}


def scrutineer_review(posts: List[Dict[str, Any]], brand_cfg: Dict[str, Any]) -> Dict[str, Any]:
    system = (
        "You are the SCRUTINEER, an independent adversarial copy editor for %s. "
        "For each post check: a real hook, the operator test (would a busy owner care), "
        "NO fabricated or unsourced stats, exactly one clear CTA, platform fit, "
        "compliance (no income/earnings/outcome guarantees), and craft. NO em-dashes. "
        "Rewrite only what fails; keep the brand voice: %s."
        % (brand_cfg.get("display_name", ""), brand_cfg.get("voice", ""))
    )
    return _review_copy(posts, system, "scrutineer")


# A CTA that promises a reply to a DM or a comment-keyword is UNWIRED: no brand has a
# DM-capture rail. Catch those deterministically as a safety net behind the gate prompt.
_UNWIRED_CTA_RE = re.compile(
    r"\bDM\b|\bsend (?:us |me )?a (?:dm|message)\b|"
    r"\bcomment\b[^.\n]{0,40}\b(?:below|and (?:i|we)|to get|for the|for a)\b",
    re.I)


def unwired_cta_hits(posts: List[Dict[str, Any]]) -> List[str]:
    """Post/platform keys whose CTA promises an unwired DM/comment-keyword reply."""
    hits = []
    for post in posts:
        for plat, text in (post.get("platforms") or {}).items():
            if isinstance(text, str) and _UNWIRED_CTA_RE.search(text):
                hits.append(f"{post.get('key')}:{plat}")
    return hits


_BODY_LINK_RE = re.compile(r"(https?://|www\.|\b[a-z0-9-]+\.(com|io|co|ai)\b)", re.I)


def strip_body_links(posts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """First-comment brands: drop any body line carrying a link or web address.
    Deterministic backstop under the prompt rule (checker != producer)."""
    out = []
    for post in posts:
        plats = {}
        for plat, text in (post.get("platforms") or {}).items():
            if isinstance(text, str):
                lines = [ln for ln in text.split("\n") if not _BODY_LINK_RE.search(ln)]
                text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
            plats[plat] = text
        out.append({**post, "platforms": plats})
    return out


MAX_RULE_REWRITES = 2


def fix_against_rules(posts: List[Dict[str, Any]], brand_cfg: Dict[str, Any]
                      ) -> Dict[str, Any]:
    """Check every platform's words against the same fixed rules the release gate uses
    (social_gate_rules.text_problems), and have the writer fix what fails, at most
    MAX_RULE_REWRITES times. Words that still fail are dropped here. This only raises
    the yield: the gate checks everything again before anything goes out."""
    import json as _json
    from services.social_gate_rules import text_problems
    key = str(brand_cfg.get("brand_key") or brand_cfg.get("business_key") or "")

    def failing() -> Dict[str, Dict[str, List[str]]]:
        out: Dict[str, Dict[str, List[str]]] = {}
        for p in posts:
            for plat, text in p["platforms"].items():
                probs = text_problems(key, brand_cfg, plat, text)
                if probs:
                    out.setdefault(p["key"], {})[plat] = probs
        return out

    bad = failing()
    for _ in range(MAX_RULE_REWRITES):
        if not bad:
            break
        system = (
            "You fix social posts for %s so they pass fixed rules. Voice: %s. Change only "
            "what the problems name. Remove a figure or claim you can't support; never "
            "swap in a new one. The only links allowed are in this list:\n%s\nNo em dashes."
            "\n\n%s"
            % (brand_cfg.get("display_name", ""), brand_cfg.get("voice", ""),
               "\n".join(f"- {c}" for c in brand_cfg.get("allowed_ctas") or []) or "(none)",
               KEEP_HOOK_AND_DATE))
        ask = [_with_date_and_hook(p, {"key": p["key"], "platforms": {
            pl: {"text": p["platforms"][pl], "problems": probs}
            for pl, probs in bad[p["key"]].items()}}) for p in posts if p["key"] in bad]
        try:
            out = llm_json(system, "Return ONLY JSON: {\"posts\": {\"<key>\": {\"<platform>\": "
                           "\"fixed text\"}}}.\n\n" + _json.dumps(ask), max_tokens=6000)
        except LLMError as e:
            logger.warning("[studio-social] rule rewrite errored: %s", e)
            break
        fixed = out.get("posts") if isinstance(out.get("posts"), dict) else {}
        for p in posts:
            mine = fixed.get(p["key"])
            for plat in bad.get(p["key"], {}):
                new = mine.get(plat) if isinstance(mine, dict) else None
                if isinstance(new, str) and new.strip():
                    p["platforms"][plat] = sanitize_em_dashes(new)
        bad = failing()

    dropped = []
    for p in posts:
        for plat, probs in bad.get(p["key"], {}).items():
            p["platforms"].pop(plat, None)
            dropped.append({"key": f"{p['key']} ({plat})", "reason": "; ".join(probs)})
    return {"posts": [p for p in posts if p["platforms"]], "dropped": dropped}


def conversion_review(posts: List[Dict[str, Any]], brand_cfg: Dict[str, Any]) -> Dict[str, Any]:
    ctas = brand_cfg.get("allowed_ctas") or []
    cta_block = ("\n".join(f"  - {c}" for c in ctas)
                 if ctas else "  (none configured -- use no CTA beyond visiting the brand site)")
    system = (
        "You are the CONVERSION STRATEGIST (direct response) for %s. For each post: "
        "ensure ONE CTA matched to the funnel stage, the stake for the reader stated plainly, "
        "the top objection pre-answered, and friction removed. Lead with the stake, not "
        "a self-introduction. NO em-dashes. Keep the brand voice; rewrite only to lift "
        "response.\n\n"
        "HARD CTA RULE (a promised follow-up with no rail is worse than no CTA): the CTA "
        "may ONLY direct to one of this brand's WIRED fulfillment paths:\n%s\n"
        "NEVER write a CTA that tells the reader to DM a keyword, send a DM/message, or "
        "'comment X below' -- there is NO DM/comment-capture rail on any brand, so those "
        "go unanswered. Rewrite any such CTA to one of the wired paths above."
        % (brand_cfg.get("display_name", ""), cta_block)
    )
    if brand_cfg.get("first_comment_cta"):
        system += (
            "\n\nFIRST-COMMENT BRAND: this brand's CTA and website are posted as the FIRST "
            "COMMENT, not in the body. Do NOT add any link, URL, web address or CTA line to "
            "the body. Keep short staccato lines, one idea per line. The body may end with "
            "the single line 'Link in the first comment.'")
    out = _review_copy(posts, system, "conversion")
    if brand_cfg.get("first_comment_cta"):
        out["posts"] = strip_body_links(out["posts"])
    residual = unwired_cta_hits(out["posts"])
    if residual:
        logger.warning("[studio-social] UNWIRED CTA survived conversion gate: %s", residual)
        out["notes"] = list(out.get("notes") or []) + [
            f"WARNING unwired CTA (no DM/comment rail): {', '.join(residual)}"]
    out["unwired_cta"] = residual
    return out
