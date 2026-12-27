"""Slipstream standard (fix 5): every new post joins the brand's Keep reading map
in the same PR; the engine holds a post it cannot link, before any image spend."""
import base64
from collections import Counter
from unittest import mock

from services import slipstream_engine as se
from services.slipstream_engine import _related_map_update as real_update
from services.slipstream_related import add_post_to_map, parse_map

_MAP = '''// header comment that must survive

export const RELATED_POSTS: Record<string, string[]> = {
  // -- group comment --
  "service-to-sales-handoff-failures": [ // IDX
    "service-drive-pipeline",
    "equity-position-service-lane",
    "dashboard-vs-intelligence-layer",
  ],
  "service-drive-pipeline": [
    "service-to-sales-handoff-failures",
    "equity-position-service-lane",
    "lead-response-time",
  ],
  "equity-position-service-lane": [
    "service-drive-pipeline",
    "service-to-sales-handoff-failures",
    "lead-response-time",
  ],
  "dashboard-vs-intelligence-layer": [
    "lead-response-time",
    "service-to-sales-handoff-failures",
    "service-drive-pipeline",
  ],
  "lead-response-time": [
    "dashboard-vs-intelligence-layer",
    "equity-position-service-lane",
    "service-drive-pipeline",
  ],
};
'''
_TEXT = ("Fixed-ops signals that should trigger a sales conversation. The service lane "
         "and the service drive hold equity position customers; the handoff to sales fails.")


def _inbound(m):
    return Counter(t for links in m.values() for t in links)


def test_new_post_gets_three_same_topic_links_and_two_inbound():
    out, v = add_post_to_map(_MAP, "fixed-ops-signals-sales-conversation", _TEXT)
    assert v == []
    m = parse_map(out)
    assert len(m) == 6
    new = m["fixed-ops-signals-sales-conversation"]
    assert len(new) == 3 and "dashboard-vs-intelligence-layer" not in new
    inb = _inbound(m)
    assert inb["fixed-ops-signals-sales-conversation"] == 2
    assert min(inb[s] for s in m) >= 2
    assert all(len(v) == 3 and k not in v for k, v in m.items())


def test_comments_and_grouping_survive():
    out, _ = add_post_to_map(_MAP, "fixed-ops-signals-sales-conversation", _TEXT)
    assert "// header comment that must survive" in out
    assert "// -- group comment --" in out
    assert '"service-to-sales-handoff-failures": [ // IDX' in out
    assert out.rstrip().endswith("};")


def test_duplicate_slug_is_refused_unchanged():
    out, v = add_post_to_map(_MAP, "lead-response-time", _TEXT)
    assert out == _MAP and v and "already has" in v[0]


def test_unrelated_post_is_held_for_a_human_entry():
    out, v = add_post_to_map(_MAP, "quantum-widgets", "nothing in common whatsoever")
    assert out == _MAP and v and "no existing post shares" in v[0]


def test_unparseable_map_is_held():
    out, v = add_post_to_map("export const X = {};\n", "new-post", _TEXT)
    assert v and "cannot link" in v[0]


_CFG = {"brand_key": "autointelligence", "repo": "salesdroid/automotive-intelligence",
        "related_map": "src/data/related-posts.ts"}
_POST = {"slug": "fixed-ops-signals-sales-conversation", "title": "Fixed-ops signals",
         "description": "service lane equity", "body_mdx": _TEXT}


def _http_map(method, url, token, json_body=None):
    assert method == "GET"
    assert url.endswith("/repos/salesdroid/automotive-intelligence/contents/src/data/related-posts.ts?ref=main")
    return {"content": base64.b64encode(_MAP.encode()).decode()}


def test_engine_update_returns_the_new_map_file():
    v, files = real_update(_CFG, _POST, "tok", http=_http_map)
    assert v is None
    assert "fixed-ops-signals-sales-conversation" in parse_map(files["src/data/related-posts.ts"])


def test_mdx_brand_without_related_map_config_is_held():
    cfg = {k: val for k, val in _CFG.items() if k != "related_map"}
    v, files = real_update(cfg, _POST, "tok", http=_http_map)
    assert v and "no related_map configured" in v and files == {}


def test_missing_map_file_is_held():
    def http_404(*a, **k):
        raise RuntimeError("GET -> 404: Not Found")
    v, files = real_update(_CFG, _POST, "tok", http=http_404)
    assert v and "unreadable" in v and files == {}


def test_brands_without_a_map_format_are_not_checked():
    def http(*a, **k):
        raise AssertionError("must not call GitHub")
    for fmt in ("tsx_post", "shopify_article"):
        assert real_update({**_CFG, "format": fmt}, _POST, "tok", http=http) == (None, {})


def test_wd_posts_array_brand_joins_the_map_from_its_blocks():
    """WD posts carry `body` as a list of blocks, not MDX; the scorer reads the words."""
    wd_post = {k: v for k, v in _POST.items() if k not in ("body_mdx", "body")}
    wd_post["body"] = [{"type": "p", "text": _TEXT}, {"type": "h2", "text": "Service lane equity"}]
    v, files = real_update({**_CFG, "format": "ts_posts_array"}, wd_post, "tok", http=_http_map)
    assert v is None
    assert wd_post["slug"] in parse_map(files["src/data/related-posts.ts"])


def test_wd_posts_array_brand_without_related_map_is_held():
    cfg = {k: val for k, val in _CFG.items() if k != "related_map"}
    v, files = real_update({**cfg, "format": "ts_posts_array"}, _POST, "tok", http=_http_map)
    assert v and "no related_map configured" in v and files == {}


def test_run_brand_holds_before_images_and_pr():
    with mock.patch.object(se, "_brand_cfg", return_value=_CFG), \
         mock.patch.object(se, "_listen_player_violation", return_value=None), \
         mock.patch.object(se, "generate_post", return_value=dict(_POST, image_prompts={})), \
         mock.patch.object(se, "assemble_mdx", return_value=("payload", [])), \
         mock.patch.object(se, "_factcheck_stage", side_effect=lambda c, t, p, a=None: (p, None, None, [])), \
         mock.patch.object(se, "_related_map_update", return_value=("Slipstream standard: no map", {})), \
         mock.patch.object(se, "generate_images") as img, \
         mock.patch.object(se, "publish_post") as pub:
        out = se.run_brand("autointelligence", topic="t", token="tok", date_str="2026-12-25", auto_merge=False)
    assert out["held"] is True and out["reason"] == "related_map"
    img.assert_not_called()
    pub.assert_not_called()


def test_every_enabled_mdx_brand_names_a_related_map():
    """Config guard: no MDX or posts-array repo brand can be switched on without a related_map."""
    full = se._load_cfg()
    for key, cfg in (full.get("brands") or {}).items():
        if cfg.get("enabled") and cfg.get("repo") and cfg.get("format", "mdx") in ("mdx", "ts_posts_array"):
            assert cfg.get("related_map"), f"{key} is enabled without related_map"
