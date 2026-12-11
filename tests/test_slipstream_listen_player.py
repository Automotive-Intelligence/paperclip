"""Slipstream standard: every brand's blog has the "Listen to this article" player.
The engine holds a brand whose site lacks it, before any LLM or image spend."""
from unittest import mock

from services import slipstream_engine as se
from services.slipstream_engine import _listen_player_violation as real_check
from services.slipstream_github import PublishError

_PATH = "src/components/blog/ListenToArticle.tsx"
_CFG = {"brand_key": "autointelligence", "repo": "salesdroid/automotive-intelligence",
        "listen_player": _PATH}


def _http_found(method, url, token, json_body=None):
    assert method == "GET"
    assert url.endswith(f"/repos/salesdroid/automotive-intelligence/contents/{_PATH}?ref=main")
    return {"sha": "abc123"}


def _http_404(method, url, token, json_body=None):
    raise PublishError(f"GET {url} -> 404: Not Found")


def test_player_present_passes():
    assert real_check(_CFG, "tok", http=_http_found) is None


def test_player_missing_on_repo_is_a_violation():
    v = real_check(_CFG, "tok", http=_http_404)
    assert v and "not found" in v and _PATH in v


def test_repo_brand_without_listen_player_config_is_a_violation():
    cfg = {k: v for k, v in _CFG.items() if k != "listen_player"}
    v = real_check(cfg, "tok", http=_http_found)
    assert v and "no listen_player configured" in v


def test_base_branch_is_respected():
    seen = {}

    def http(method, url, token, json_body=None):
        seen["url"] = url
        return {"sha": "x"}
    real_check({**_CFG, "base": "production"}, "tok", http=http)
    assert seen["url"].endswith("?ref=production")


def test_storefront_brand_is_not_checked():
    def http(*a, **k):
        raise AssertionError("storefront brands must not call GitHub")
    assert real_check({"brand_key": "paperandpurpose", "format": "shopify_article"}, "tok", http=http) is None


def test_run_brand_holds_before_any_generation():
    with mock.patch.object(se, "_brand_cfg", return_value=_CFG), \
         mock.patch.object(se, "_listen_player_violation", return_value="Slipstream standard: missing"), \
         mock.patch.object(se, "generate_post") as gen, \
         mock.patch.object(se, "generate_images") as img, \
         mock.patch.object(se, "publish_post") as pub:
        out = se.run_brand("autointelligence", topic="t", token="tok", date_str="2026-12-11", auto_merge=False)
    assert out["ok"] is False and out["held"] is True
    assert out["reason"] == "listen_player_missing"
    assert out["violations"] == ["Slipstream standard: missing"]
    gen.assert_not_called()
    img.assert_not_called()
    pub.assert_not_called()


def test_every_enabled_repo_brand_names_a_player():
    """Config guard: no repo brand can be switched on without a listen_player path."""
    full = se._load_cfg()
    for key, cfg in (full.get("brands") or {}).items():
        if cfg.get("enabled") and cfg.get("repo") and cfg.get("format") != "shopify_article":
            assert cfg.get("listen_player"), f"{key} is enabled without listen_player"
