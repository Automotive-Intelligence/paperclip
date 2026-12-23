"""Pinned reference pictures (Dec 22, 2026).

The Studio engine (fal style references) and the release reviewer (the brand's
approved look) both read the pinned list in config/studio_social_brands.yaml
through tools/fal_assets.references_for. Nothing reads "the newest pictures in
the fal collection" any more, and a brand with no pins gets no references.
"""
from __future__ import annotations

import requests
import yaml

import services.blog_image as BI
from services import social_gate_rules as G
from services import studio_social_engine as E
from tools import fal_assets as FA

AVI_PIN = "https://v3b.fal.media/files/b/0aa1e76c/_vPhWky-zf60SEPmGR5hX_avi_p1.png"
WD_PIN = "https://v3b.fal.media/files/b/0aa1e766/OeMqY_bpfIJH_rkF-t-UD_wd_p2.png"

# Pictures that were in the old "newest 4" and must never be a reference again.
KNOWN_BAD = {
    # AvI: an iMac with the Apple logo on the desk.
    "https://v3b.fal.media/files/b/0aa2edba/SeUIm2xTD3c1cqKNP_zd3_gWDBuC72.png",
    # WD: a laptop whose screen reads "Digital Mashboard".
    "https://v3b.fal.media/files/b/0aa2edc4/5-EwqJgES4RABUcs50fTy_F7AsbUN2.png",
    # WD: a vintage green pickup truck on a shop street.
    "https://v3b.fal.media/files/b/0aa1e767/t_rEBZK2raW6SN6c2ndGq_wd_p3.png",
    # AvI: a sedan in a dark showroom.
    "https://v3b.fal.media/files/b/0aa066ca/z8dRlswy97CA_dnP0Yu1d_avi.png",
    # AvI and WD: hands holding a tablet.
    "https://v3b.fal.media/files/b/0aa2edf5/F2Fsv3tQM33e2CueNXdsm_fUO4FUER.png",
    "https://v3b.fal.media/files/b/0aa2edca/aOibjhgcOtBPXVlfxOR6M_48gRSJZx.png",
}


def _no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no network call allowed")
    for name in ("get", "post", "put", "request"):
        monkeypatch.setattr(requests, name, boom)
    monkeypatch.setattr(requests.Session, "request", boom)


def _yaml_with(tmp_path, monkeypatch, pins):
    p = tmp_path / "brands.yaml"
    body = {"brands": {}}
    if pins is not None:
        body["reference_pictures"] = pins
    p.write_text(yaml.safe_dump(body))
    monkeypatch.setattr(FA, "_BRANDS_YAML", str(p))


def test_the_pins_are_read_from_the_brand_config(monkeypatch):
    _no_network(monkeypatch)
    assert FA.references_for("autointelligence") == [AVI_PIN]
    assert FA.references_for("worshipdigital") == [WD_PIN]
    assert FA.references_for("AutoIntelligence") == [AVI_PIN]


def test_no_known_bad_picture_is_pinned_for_any_brand():
    for key, urls in FA.pinned_references().items():
        assert not (set(urls) & KNOWN_BAD), key


def test_no_pins_means_no_references_and_no_fal_call(monkeypatch, tmp_path):
    _no_network(monkeypatch)
    assert FA.references_for("aiphoneguy") == []
    assert FA.references_for("agentempire") == []
    assert FA.references_for("") == []
    _yaml_with(tmp_path, monkeypatch, {"autointelligence": []})
    assert FA.references_for("autointelligence") == []
    _yaml_with(tmp_path, monkeypatch, None)
    assert FA.references_for("autointelligence") == []


def test_the_limit_still_caps_the_list(monkeypatch, tmp_path):
    _no_network(monkeypatch)
    _yaml_with(tmp_path, monkeypatch, {"autointelligence": ["a", "b", "c", "d", "e"]})
    assert FA.references_for("autointelligence") == ["a", "b", "c", "d"]
    assert FA.references_for("autointelligence", limit=2) == ["a", "b"]


def test_the_engine_sends_the_pinned_pictures_to_fal(monkeypatch):
    seen = {}

    def fake_blog_image(prompt, **kw):
        seen["refs"] = kw.get("reference_image_urls")
        return {"ok": False, "urls": []}
    _no_network(monkeypatch)
    monkeypatch.setattr(BI, "blog_image", fake_blog_image)
    assert E._hero_image("A quiet office.", "autointelligence") is None
    assert seen["refs"] == [AVI_PIN]
    assert E._hero_image("A bright desk.", "worshipdigital") is None
    assert seen["refs"] == [WD_PIN]


def test_the_engine_sends_no_references_for_a_brand_with_no_pins(monkeypatch):
    seen = {}

    def fake_blog_image(prompt, **kw):
        seen["refs"] = kw.get("reference_image_urls")
        return {"ok": False, "urls": []}
    _no_network(monkeypatch)
    monkeypatch.setattr(BI, "blog_image", fake_blog_image)
    assert E._hero_image("A van at dawn.", "aiphoneguy") is None
    assert seen["refs"] is None


def test_the_reviewer_is_shown_the_pinned_pictures(monkeypatch):
    fetched = []

    class _R:
        content = b"PNGBYTES"

        def raise_for_status(self):
            return None

    def fake_get(url, timeout=0):
        fetched.append(url)
        return _R()
    monkeypatch.setattr(requests, "get", fake_get)
    assert G._reference_pictures(G.BRAND_PICTURES["automotive_intelligence"]) == [b"PNGBYTES"]
    assert G._reference_pictures(G.BRAND_PICTURES["worship_digital"]) == [b"PNGBYTES"]
    assert fetched == [AVI_PIN, WD_PIN]


def test_the_reviewer_gets_nothing_for_a_brand_with_no_pins(monkeypatch):
    _no_network(monkeypatch)
    assert G._reference_pictures(G.BRAND_PICTURES["ai_phone_guy"]) == []
    assert G._reference_pictures(G.BRAND_PICTURES["agent_empire"]) == []
