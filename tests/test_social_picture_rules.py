"""Picture rules, Dec 22, 2026 (rules version 2026-12-22.1).

A picture of six monitors showing car wireframes and tiny garbled text (AvI p4)
passed both the engine's Iris check and the release reviewer. Both now fail a
vehicle in any form and any lit screen with content on it. Blank screens and quiet
on-brand pictures stay a yes. These tests pin the wording both models are given.
"""
from __future__ import annotations

import io
import types

from PIL import Image

import services.blog_image as BI
from services import social_gate_rules as G
from services import studio_social_engine as E
from services import studio_social_gates as SG
from tools import fal_assets as FA


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "navy").save(buf, "PNG")
    return buf.getvalue()


def test_the_rules_version_moved_on():
    assert G.RULES_VERSION == "2026-12-22.1"


def test_the_reviewer_refuses_vehicles_in_any_form_and_lit_screens():
    q = G.QUESTIONS["picture_is_clean"]
    for words in ("vehicle in any form", "drawing, wireframe, outline", "hologram",
                  "on a screen or not", "lit screen or display with content",
                  "charts, drawings, text, icons, a user interface",
                  "switched-off screen is fine"):
        assert words in q, words


def test_the_reviewer_still_says_yes_to_a_quiet_on_brand_picture():
    assert "a quiet scene in the brand's style is a yes" in G.QUESTIONS["picture_fits_brand"]


def test_the_reviewer_is_actually_asked_the_new_question(monkeypatch):
    seen = {}

    def fake_ask(system, user, images):
        seen["system"] = system
        return {k: True for k in G.QUESTIONS}
    monkeypatch.setattr(G, "_reference_pictures", lambda lib: [_png()])
    monkeypatch.setattr(G, "_ask", fake_ask)
    li = types.SimpleNamespace(packet={"brand": "automotive_intelligence"}, images={"a.png": _png()})
    G.reviewer_problems(li, {"display_name": "Automotive Intelligence"},
                        {"platform": "linkedin", "text": "x", "first_comment": None})
    assert "vehicle in any form" in seen["system"]
    assert "lit screen or display with content" in seen["system"]


def test_iris_fails_vehicles_in_any_form_and_lit_screens(monkeypatch):
    seen = {}

    def fake_llm_json(system, user, **kw):
        seen["system"] = system
        return {"passed": True, "reason": ""}
    monkeypatch.setattr(SG, "llm_json", fake_llm_json)
    assert SG.iris_review(b"PNG", {"display_name": "AvI", "themes_note": ""})["passed"] is True
    s = seen["system"]
    for words in ("a vehicle in ANY form", "wireframe", "hologram", "on a screen or not",
                  "a lit screen or display showing content", "switched-off screen is fine"):
        assert words in s, words
    # The Dec 21 loosening stays: a quiet mood picture is a pass on topic.
    assert "quiet-interior pictures" in s


def test_the_reference_line_goes_with_reference_pictures_only(monkeypatch):
    seen = {}

    def fake_blog_image(prompt, **kw):
        seen["prompt"] = prompt
        return {"ok": False, "urls": []}
    monkeypatch.setattr(BI, "blog_image", fake_blog_image)
    monkeypatch.setattr(FA, "references_for", lambda key: ["https://ref/1.png"])
    E._hero_image("A quiet office.", "autointelligence")
    assert seen["prompt"] == "A quiet office." + E.PICTURE_SUFFIX + E.REFERENCE_SUFFIX
    assert "never its layout or objects" in E.REFERENCE_SUFFIX
    monkeypatch.setattr(FA, "references_for", lambda key: [])
    E._hero_image("A quiet office.", "aiphoneguy")
    assert seen["prompt"] == "A quiet office." + E.PICTURE_SUFFIX
