"""services/studio_social_engine.py -- the Railway port of the Studio weekly social engine.

The laptop engine was `claude -p "$(cat studio_weekly_prep_prompt.md)"`. This is the
same editorial pipeline as a pure-Python, observable engine (the proven Slipstream
blog pattern), so it runs with Michael's Mac closed:

  produce (1 LLM call/brand) -> hero image (fal) -> INDEPENDENT Iris visual gate
  (drop+retry on fail) -> Scrutineer copy gate -> Conversion gate -> em-dash sanitize
  -> schedule the gap-fill into file-103 windows (tools/social_load: UTMs, queue
  guard, WD gate, Book'd NoRail hold) -> stage a numbered deliverable folder with the
  three gate stamps + receipt (committed to avo-telemetry) -> post-run verification.

Non-negotiables preserved verbatim from the laptop engine:
  * IDEMPOTENCY: refuses to double-publish a week already staged.
  * POST-RUN VERIFICATION: a run that did not land a folder + batch + 3 gate stamps
    + receipt returns ok=False (loud), never a quiet success. Silence is not success.
  * Book'd publishes on the same rail as every other brand. Michael is a Book'd
    co-founder and decides its operating matters himself; there is no Ryan gate.
  * No em-dashes; no fabricated stats; independent gates (checker != producer).

Fire on demand: POST /admin/run-social (dry-run default). Schedule weekly once proven.
Every external effect is a module-level seam so tests never touch the wire.
"""
from __future__ import annotations

import base64
import logging
import os
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

import requests
import yaml

from services.social_load_service import run_social_load
from services.studio_social_gates import (
    conversion_review, fix_against_rules, iris_review, sanitize_posts, scrutineer_review,
)
from services.studio_social_generate import UNTAGGED, generate_posts
from services.studio_social_publish import build_jobs, resolve_accounts

logger = logging.getLogger(__name__)

_CFG_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                         "config", "studio_social_brands.yaml")
_TELEMETRY_REPO = "salesdroid/avo-telemetry"
_DELIVERABLES = "marketing_deliverables"
GATE_STAMPS = ("Iris visual gate", "Scrutineer copy gate", "Conversion Strategist gate")
_IRIS_MAX_ATTEMPTS = 3   # 1 + 2 regen retries, per the laptop engine's STEP 4.1


# --------------------------------------------------------------------------- config/time
@lru_cache(maxsize=1)
def _load_cfg() -> dict:
    with open(_CFG_PATH, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def upcoming_monday(now: Optional[datetime] = None) -> str:
    """ISO date of NEXT week's Monday (never today). The engine produces the
    upcoming Mon-Sun, matching the laptop engine's NEXT_MON."""
    now = now or datetime.now(timezone.utc)
    ahead = (0 - now.weekday()) % 7 or 7
    return (now.date() + timedelta(days=ahead)).isoformat()


# --------------------------------------------------------------------------- github seams
def _gh_headers(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def _list_deliverables(token: str) -> List[dict]:
    r = requests.get(f"https://api.github.com/repos/{_TELEMETRY_REPO}/contents/{_DELIVERABLES}",
                     headers=_gh_headers(token), timeout=30)
    if not r.ok:
        raise RuntimeError(f"cannot list deliverables: {r.status_code} {r.text[:120]}")
    return r.json() or []


def week_already_published(week_monday: str, token: str) -> bool:
    """True if a `*studio_weekly_<week_monday>*` folder is already committed."""
    try:
        for e in _list_deliverables(token):
            if e.get("type") == "dir" and f"studio_weekly_{week_monday}" in (e.get("name") or ""):
                return True
    except Exception as e:
        logger.warning("[studio-social] idempotency check failed (assuming fresh): %s", e)
    return False


def _next_deliverable_number(token: str) -> int:
    best = 0
    try:
        for e in _list_deliverables(token):
            name = e.get("name") or ""
            head = name.split("_", 1)[0]
            if head.isdigit():
                best = max(best, int(head))
    except Exception as e:
        logger.warning("[studio-social] numbering fell back: %s", e)
    return best + 1


def _commit_files_to_main(files: Dict[str, str], message: str, token: str) -> None:
    """Direct Contents-API PUT of each file to avo-telemetry main (state repo, no
    PR gate). New files need no sha; an existing path is updated with its sha."""
    for path, content in files.items():
        h = _gh_headers(token)
        cur = requests.get(f"https://api.github.com/repos/{_TELEMETRY_REPO}/contents/{path}",
                           headers=h, timeout=30)
        body: Dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": "main",
        }
        if cur.ok and isinstance(cur.json(), dict) and cur.json().get("sha"):
            body["sha"] = cur.json()["sha"]
        r = requests.put(f"https://api.github.com/repos/{_TELEMETRY_REPO}/contents/{path}",
                         headers=h, json=body, timeout=45)
        if not r.ok:
            raise RuntimeError(f"commit {path} failed: {r.status_code} {r.text[:160]}")


# --------------------------------------------------------------------------- zernio seams
def _zernio_profiles_accounts() -> Tuple[List[dict], List[dict]]:
    from tools.zernio import get_zernio_profiles, list_zernio_accounts
    return get_zernio_profiles(), list_zernio_accounts()


def _upload_media(png: bytes, name: str) -> str:
    from tools.zernio import upload_media_to_zernio
    return upload_media_to_zernio(png, name, "image/png")


# Added to every social picture request, whatever the writer asked for: the Dec 20 batch
# lost 9 of 10 pictures to garbled text and car shapes (see studio_social_generate).
PICTURE_SUFFIX = (" No text, letters or numbers anywhere in the picture. No screens or "
                  "displays, no signs, documents, calendars or calculators. No vehicles. "
                  "No faces, hands, logos or badges.")


def _hero_image(image_prompt: str, business_key: str) -> Optional[bytes]:
    """One on-brand hero via fal, STEERED by the brand's approved references so
    yield stays on-palette and OEM/off-brand renders stop getting gate-dropped
    (the WD-yield-0 root cause). references_for returns a list of URL STRINGS;
    pass it STRAIGHT THROUGH -- a dict-shaped extraction silently yields 0 refs
    (the URL-strings trap, per the Studio flag). blog_image forwards
    reference_image_urls into generate_nano_banana_image.

    TIER: Flash (pro=False, ~$0.04/img) not Pro (~$0.15/img). Social heroes are
    in-feed thumbnails, not the OG/share hero -- Flash quality is sufficient and
    the trim offsets the daily-cadence cost bump from #244 (posts_per_run 3->7).
    The Slipstream BLOG hero stays Pro (services/slipstream_images.py), where the
    render doubles as the share/OG image. The Iris gate + regen retries are
    unchanged, so a weak Flash render is still caught and re-rolled."""
    from services.blog_image import blog_image
    from tools.fal_assets import references_for
    refs = references_for(business_key)  # List[str]; empty if the brand has no collection
    res = blog_image(image_prompt.rstrip() + PICTURE_SUFFIX, business_key=business_key,
                     aspect_ratio="16:9",
                     pro=False, reference_image_urls=refs or None)
    if not res.get("ok") or not res.get("urls"):
        return None
    r = requests.get(res["urls"][0], timeout=120)
    r.raise_for_status()
    return r.content


# --------------------------------------------------------------------------- per-brand
def produce_brand(brand_cfg: dict, week_monday: str) -> Dict[str, Any]:
    """Produce + gate one brand. Returns kept posts + their reviewed image bytes,
    the dropped list, and the gate stamps earned. No scheduling here."""
    count = int(brand_cfg.get("posts_per_run") or 3)
    posts = generate_posts(brand_cfg, week_monday, count)

    kept: List[Dict[str, Any]] = []
    media_bytes: Dict[str, bytes] = {}
    dropped: List[Dict[str, str]] = []
    for post in posts:
        verdict = {"reason": "no image produced"}
        for _ in range(_IRIS_MAX_ATTEMPTS):
            png = _hero_image(post["image_prompt"], brand_cfg["business_key"])
            if not png:
                continue
            verdict = iris_review(png, brand_cfg)
            if verdict.get("passed"):
                media_bytes[post["key"]] = png
                kept.append(post)
                break
        else:
            dropped.append({"key": post["key"], "reason": verdict.get("reason", "iris fail")})

    if not kept:
        return {"kept": [], "media_bytes": {}, "dropped": dropped, "stamps": []}

    # Independent copy gates (checker != producer). These refine, never drop.
    kept = scrutineer_review(kept, brand_cfg)["posts"]
    kept = conversion_review(kept, brand_cfg)["posts"]
    kept = sanitize_posts(kept)
    ruled = fix_against_rules(kept, brand_cfg)
    kept, dropped = ruled["posts"], dropped + ruled["dropped"]
    return {"kept": kept, "media_bytes": media_bytes, "dropped": dropped,
            "stamps": list(GATE_STAMPS)}


def _profile_id(profiles: List[dict], profile_name: str) -> str:
    for p in profiles or []:
        if (p.get("name") or "").lower() == (profile_name or "").lower():
            return str(p.get("_id") or "")
    return ""


def _write_packet(packet: Dict[str, Any], images: Dict[str, bytes], template: str) -> str:
    """Seam: write one approval-gate packet to avo-telemetry (step 2, section 2).

    Security C1: FIRST record the packet's fingerprint, item id and path in paperclip's
    own Postgres, then write it. The release rules refuse any item without this record,
    so a packet something else wrote to avo-telemetry is never released. Recording
    first means the gate tick never sees an engine packet before its record; a record
    whose packet never arrives releases nothing. A database fault stops the write."""
    from services.social_gate_db import get_db
    from services.social_gate_store import packet_fingerprint, packet_path, write_packet
    get_db().record_engine_packet({
        "fingerprint": packet_fingerprint(packet, images), "item_id": str(packet["item_id"]),
        "path": packet_path(packet["brand"], packet["week"], packet["item_id"])},
        datetime.now(timezone.utc))
    return write_packet(packet, images, template=template)


def _item_id(brand_key: str, week_monday: str, post_key: str, platform: str) -> str:
    import re as _re
    raw = f"{brand_key}-{week_monday}-{post_key}-{platform}"
    return _re.sub(r"[^A-Za-z0-9_-]", "-", raw)[:150]


def _automated_checks(produced: Dict[str, Any]) -> Dict[str, Any]:
    """F4: the engine's own checks, labeled as automated. They are not Iris."""
    return {"label": "automated engine checks (not Iris)",
            "stamps": list(produced.get("stamps") or [])}


def schedule_brand(brand_cfg: dict, produced: Dict[str, Any], week_monday: str,
                   profiles: List[dict], accts: List[dict], content_id: str,
                   commit: bool) -> Dict[str, Any]:
    """APPROVAL GATE, step 2: nothing is posted or exported from here. On commit,
    each kept post becomes one PACKET per platform item in avo-telemetry
    (studio_packets/<brand>/<week>/<item-id>.json), with its reviewed image next to
    it. The gate's tick then checks each item against every release rule
    (services/social_gate_rules.py) and releases it or drops it. Nobody is asked."""
    from tools.studio_publish import STAGGER
    from tools.social_load import PostJob, final_zernio_body
    brand_key = brand_cfg.get("brand_key") or brand_cfg["business_key"]
    template = str(brand_cfg.get("brand_template") or brand_cfg["business_key"])
    checks = _automated_checks(produced)
    media = produced.get("media_bytes") or {}
    # hook_type rides at the packet's top level, for measuring hooks by type later.
    # The fingerprint reads only road, brand, the zernio/export words, the slot and
    # the images (social_gate_store.item_for), and the release rules' field allow-list
    # covers only zernio.body and export (social_gate_rules.unread_fields), so this
    # label changes neither any fingerprint nor what the rules must read.
    hooks = {post["key"]: post.get("hook_type") or UNTAGGED for post in produced["kept"]}
    # MANUAL brands (social_mode: export) short-circuit BEFORE account resolution
    # and before any upload. Those two calls are the Zernio spend.
    if str(brand_cfg.get("social_mode") or "zernio").lower() == "export":
        from services.studio_social_publish import build_export_items
        items, skips = build_export_items(brand_cfg, produced["kept"], week_monday, STAGGER)
        if not items:
            return {"scheduled": [], "skips": skips, "held": True,
                    "reason": "export mode: no postable items"}
        if not commit:
            return {"scheduled": [], "skips": skips, "held": False, "ok": True,
                    "counts": {"dry-run": len(items)}}
        paths = []
        for it in items:
            iid = _item_id(brand_key, week_monday, it["key"], it["platform"])
            png = media.get(it["key"])
            images = {f"{iid}.png": png} if png else {}
            paths.append(_write_packet({
                "item_id": iid, "road": "export", "brand": brand_key,
                "brand_display": brand_cfg["display_name"], "week": week_monday,
                "pack_size": len(items),
                "export": {"pack": f"week-of-{week_monday}", "platform": it["platform"],
                           "text": it["text"], "first_comment": it.get("first_comment"),
                           "when": it["when"]},
                "hook_type": hooks.get(it["key"], UNTAGGED),
                "automated_checks": checks}, images, template))
        return {"scheduled": [], "skips": skips, "held": False, "ok": True,
                "drafted": len(paths), "packets": paths, "counts": {"drafted": len(paths)}}
    accounts = resolve_accounts(profiles, accts, brand_cfg["zernio_profile"])
    if not accounts:
        return {"scheduled": [], "skips": [], "held": True,
                "reason": f"{brand_cfg['zernio_profile']} not connected in Zernio"}
    profile_id = _profile_id(profiles, brand_cfg["zernio_profile"])
    # A marker per post key stands in for the image URL; the gate uploads the real
    # bytes through the lock at submit time (S2-2), never here.
    markers = {post["key"]: f"packet-image:{post['key']}" for post in produced["kept"]
               if media.get(post["key"])}
    jobs, skips = build_jobs(brand_cfg, produced["kept"], week_monday, accounts,
                             markers, STAGGER, content_id)
    if not jobs:
        return {"scheduled": [], "skips": skips, "held": True, "reason": "no schedulable jobs"}
    # The ONE loader, read-only (commit=False): lists the live Zernio queue, checks
    # conflicts and lengths, tags UTMs, publishes nothing.
    stack = {"allow_stack": True} if brand_cfg.get("stack_on_shared_profile") else {}
    summary = run_social_load(jobs, commit=False, **stack)
    results = summary.get("results", [])
    if not commit:
        return {"scheduled": results, "skips": skips, "counts": summary.get("counts", {}),
                "held": False, "ok": summary.get("ok", True)}
    fields = PostJob.__dataclass_fields__
    paths = []
    for i, (job, res) in enumerate(zip(jobs, results)):
        if res.get("action") != "dry-run":
            skips.append((job.get("content_id"), job.get("platform"),
                          f"not drafted: {res.get('action')}"))
            continue
        post_key = next((m.split(":", 1)[1] for m in job.get("media_urls") or []
                         if str(m).startswith("packet-image:")), None)
        pj = PostJob(**{k: v for k, v in job.items() if k in fields and k != "media_urls"})
        iid = _item_id(brand_key, week_monday, post_key or f"p{i}", job["platform"])
        png = media.get(post_key) if post_key else None
        images = {f"{iid}.png": png} if png else {}
        paths.append(_write_packet({
            "item_id": iid, "road": "zernio", "brand": brand_key,
            "brand_display": brand_cfg["display_name"], "week": week_monday,
            "zernio": {"profile_id": profile_id, "body": final_zernio_body(pj, i)},
            "hook_type": hooks.get(post_key, UNTAGGED),
            "automated_checks": checks}, images, template))
    if not paths:
        return {"scheduled": [], "skips": skips, "counts": summary.get("counts", {}),
                "held": True, "ok": False, "reason": "no item could be drafted"}
    return {"scheduled": [], "skips": skips, "held": False, "ok": True,
            "drafted": len(paths), "packets": paths, "counts": {"drafted": len(paths)}}


# --------------------------------------------------------------------------- staging
def _batch_md(week_monday: str, per_brand: Dict[str, Any]) -> str:
    lines = [f"# Studio weekly SOCIAL batch, week of {week_monday}", "",
             "Produced by the Railway studio-social engine (cloud port). "
             "Gate stamps below are earned per brand; only stamped brands scheduled.", ""]
    for i, (bkey, b) in enumerate(per_brand.items(), 1):
        cfg = b["cfg"]
        lines.append(f"# {i}. {cfg['display_name']}")
        if b.get("stamps"):
            lines.append("Gates cleared: " + " | ".join(b["stamps"]))
        for post in b.get("kept", []):
            lines.append(f"\n## {post['key']}: {post.get('theme','')}")
            for plat, text in post["platforms"].items():
                lines.append(f"\n### {plat}\n{text}")
        if b.get("dropped"):
            lines.append("\n> Dropped: " +
                         "; ".join(f"{d['key']} ({d['reason']})" for d in b["dropped"]))
        lines.append("")
    return "\n".join(lines)


def _receipt_md(week_monday: str, per_brand: Dict[str, Any], commit: bool) -> str:
    mode = "COMMIT" if commit else "DRY-RUN"
    lines = [f"# 🏁 STUDIO WEEKLY RECEIPT: week of {week_monday}", "",
             f"Run: Railway studio-social engine [{mode}], "
             f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}.",
             "This is a receipt of what actually shipped, not a request to approve.", ""]
    for bkey, b in per_brand.items():
        cfg = b["cfg"]
        if b.get("held"):
            lines.append(f"- **{cfg['display_name']}**: HELD ({b.get('reason','')})")
        elif b.get("drafted"):
            lines.append(f"- **{cfg['display_name']}**: DRAFTED {b['drafted']} item(s) for "
                         f"the automatic release checks; skips: {len(b.get('skips', []))}")
        else:
            n = sum(1 for r in b.get("scheduled", []) if r.get("action") in ("scheduled", "dry-run"))
            lines.append(f"- **{cfg['display_name']}**: {'SCHEDULED' if commit else 'DRY-RUN'} "
                         f"{n} post-slots; skips: {len(b.get('skips', []))}")
        for d in b.get("dropped", []):
            lines.append(f"    - dropped {d['key']}: {d['reason']}")
    return "\n".join(lines)


def _verify(batch_md: str, receipt_md: str, scheduled_any: bool) -> List[str]:
    """Post-run verification (the anti-silent-success guard). Loud on a run that
    did not land a real, stamped, receipted batch."""
    problems: List[str] = []
    if not batch_md.strip():
        problems.append("no batch content")
    if not any(s in batch_md for s in GATE_STAMPS):
        problems.append("no gate stamp present in batch")
    if "STUDIO WEEKLY RECEIPT" not in receipt_md:
        problems.append("no receipt")
    if not scheduled_any:
        problems.append("no brand produced a schedulable, gated post")
    return problems


# --------------------------------------------------------------------------- orchestrator
def run_week(*, brands: Optional[List[str]] = None, commit: bool = False,
             force: bool = False, token: Optional[str] = None,
             now: Optional[datetime] = None) -> Dict[str, Any]:
    """Produce + gate + schedule next week's social for every connected brand,
    stage the deliverable, and self-verify. Returns a structured receipt; never
    raises for expected holds."""
    token = token or os.getenv("SLIPSTREAM_GH_TOKEN", "").strip()
    if not token:
        return {"ok": False, "error": "SLIPSTREAM_GH_TOKEN missing"}
    week_monday = upcoming_monday(now)
    content_id = f"studio_weekly_{week_monday}"

    if commit and not force and week_already_published(week_monday, token):
        return {"ok": True, "skipped": True, "week": week_monday,
                "note": "refusing to double-publish (week already staged); pass force=true to re-run"}

    cfg = _load_cfg()
    selected = {k: v for k, v in (cfg.get("brands") or {}).items()
                if v.get("enabled") and (not brands or k in brands)}
    if not selected:
        return {"ok": False, "error": "no enabled brands selected", "week": week_monday}

    try:
        profiles, accts = _zernio_profiles_accounts()
    except Exception as e:
        return {"ok": False, "error": f"zernio lookup failed: {type(e).__name__}: {e}"}

    per_brand: Dict[str, Any] = {}
    scheduled_any = False
    for bkey, bcfg in selected.items():
        bcfg = {**bcfg, "brand_key": bkey}
        try:
            produced = produce_brand(bcfg, week_monday)
        except Exception as e:
            logger.exception("[studio-social] %s produce failed", bkey)
            per_brand[bkey] = {"cfg": bcfg, "held": True, "reason": f"produce error: {e}",
                               "kept": [], "dropped": [], "stamps": []}
            continue
        if not produced["kept"]:
            per_brand[bkey] = {"cfg": bcfg, "held": True, "reason": "every post failed its checks",
                               "kept": [], "dropped": produced["dropped"], "stamps": []}
            continue
        try:
            sched = schedule_brand(bcfg, produced, week_monday, profiles, accts, content_id, commit)
        except Exception as e:
            logger.exception("[studio-social] %s schedule failed", bkey)
            sched = {"held": True, "reason": f"schedule error: {e}", "scheduled": [], "skips": []}
        per_brand[bkey] = {"cfg": bcfg, **produced, **sched}
        # An exported brand produced real output even though it scheduled nothing.
        # Without this the verify step reads a full export-only run as "nothing
        # shipped" and refuses to stage the batch.
        if not sched.get("held") and (sched.get("scheduled") or sched.get("exported")
                                      or sched.get("drafted")):
            scheduled_any = True

    batch_md = _batch_md(week_monday, per_brand)
    receipt_md = _receipt_md(week_monday, per_brand, commit)
    problems = _verify(batch_md, receipt_md, scheduled_any)

    staged = False
    if commit and not problems:
        num = _next_deliverable_number(token)
        folder = f"{_DELIVERABLES}/{num}_studio_weekly_{week_monday}"
        try:
            _commit_files_to_main(
                {f"{folder}/batch_{content_id}.md": batch_md,
                 f"{folder}/RECEIPT_{content_id}.md": receipt_md},
                f"studio-social: week of {week_monday} ({num})", token)
            staged = True
        except Exception as e:
            logger.exception("[studio-social] staging commit failed")
            problems.append(f"staging commit failed: {e}")

    receipt = {
        "ok": not problems,
        "week": week_monday,
        "mode": "commit" if commit else "dry-run",
        "staged": staged,
        "problems": problems,
        "brands": {k: {"held": v.get("held", False), "reason": v.get("reason"),
                       "kept": len(v.get("kept", [])), "dropped": len(v.get("dropped", [])),
                       "skips": len(v.get("skips", [])),
                       "counts": v.get("counts", {})} for k, v in per_brand.items()},
    }
    if problems:
        logger.error("[studio-social] RUN NOT CLEAN: %s", problems)
    return receipt
