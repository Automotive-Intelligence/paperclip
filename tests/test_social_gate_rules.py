"""The release rules (services/social_gate_rules.py). "A human is not the guardrail."

GATE TESTS. Any edit or deletion of a test here is a gate change: the PR calls it out
and Security reviews it.

The config, the brand map and every fixed rule are the real ones. Only the network is
fake: Zernio's HTTP call, the brand's reference pictures and the reviewer model.
"""
from __future__ import annotations

import io
import re

import pytest
from PIL import Image

from services import social_gate_checker as C
from services import social_gate_db as gdb
from services import social_gate_release as R
from services import social_gate_rules as G
from services import social_gate_store as st
from services import studio_social_gates as SG
from tests import social_gate_helpers as H
from tools import zernio_lock as L

GOOD = ("A lead came in at 9 PM. Nobody answered until lunch.\n\n"
        "Find the gap: https://automotiveintelligence.io/diagnostic-call?utm_source=linkedin")
WD_GOOD = "Stop boosting random posts. Ask for a free marketing review: https://worshipdigital.co/contact"


def png(color="navy", size=(64, 36)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


class Reviewer:
    def __init__(self):
        self.answer = {k: True for k in G.QUESTIONS}
        self.asked = []

    def __call__(self, system, user, images):
        self.asked.append((system, user, images))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def world(gate_fakes, monkeypatch):
    """The rules on, with every network call faked."""
    monkeypatch.setattr(G, "RULES_RELEASE_ON", True)
    H.clock(monkeypatch)
    gate_fakes.z = H.install_zernio(monkeypatch)
    gate_fakes.reviewer = Reviewer()
    gate_fakes.briefs = []
    monkeypatch.setattr(G, "_ask", gate_fakes.reviewer)
    monkeypatch.setattr(G, "_reference_pictures", lambda lib: [png("white"), png("black")])
    monkeypatch.setattr(R, "_brief", lambda title, key, detail="": gate_fakes.briefs.append(
        f"{title} {detail}"))
    return gate_fakes


def post(item_id="automotive-p1-linkedin", text=GOOD, *, brand="automotive_intelligence",
         display="Automotive Intelligence", platform="linkedin", account="acct1",
         profile="prof1", image=None, comment=None, **body):
    plat = {"platform": platform, "accountId": account}
    if comment:
        plat["platformSpecificData"] = {"firstComment": comment}
    return st.write_packet(
        {"item_id": item_id, "road": "zernio", "brand": brand, "brand_display": display,
         "week": H.WEEK, "zernio": {"profile_id": profile, "body": H.zernio_body(
             content=text, platforms=[plat], **body)}},
        {f"{item_id}.png": image or png()}, template="brand")


def pack_item(item_id="worship-p1-facebook", text=WD_GOOD, platform="facebook", image=None):
    path = st.write_packet(
        {"item_id": item_id, "road": "export", "brand": "worship_digital",
         "brand_display": "Worship Digital", "week": H.WEEK,
         "export": {"pack": "week-of-2027-01-04", "platform": platform, "text": text,
                    "first_comment": None, "when": "2027-01-06 09:00 CT"}},
        {f"{item_id}.png": image or png()}, template="brand")
    li = st.load_item(path)                                  # drafted at the test's clock
    li.packet["history"][0]["at"] = H.NOW.isoformat()
    st._gh_write(path, st._dump(li.packet), "test")
    return path


def reasons(path):
    return " | ".join(G.check_item(st.load_item(path)).reasons)


def state(path):
    return st.load_item(path).state


def approvals(z):
    return [u for m, u in z.writes() if u.endswith("/review")]


# --------------------------------------------------------------------------- what started this
def test_the_dec_10_post_is_refused_without_a_model(world):
    """Agent Driveway words, a picture drawn from Automotive Intelligence's library, on
    the Automotive Intelligence page."""
    path = post("ad-p1-linkedin", "Agents are visiting your store. You approve each one.",
                brand="agent_driveway", display="Agent Driveway",
                comment="See the demo: https://agentdriveway.com/demo\n\n"
                        "Agent Driveway is a product of Automotive Intelligence.")
    why = reasons(path)
    assert "agent_driveway is switched off" in why
    assert "no picture library of its own" in why
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned"
    assert world.z.writes() == [] and world.reviewer.asked == []


def test_the_same_words_under_the_parent_brands_name_are_refused_too(world):
    path = post(text="Agent Driveway counts every agent visit.")
    assert "it names another brand: Agent Driveway" in reasons(path)


def test_agent_driveway_stays_refused_even_if_switched_on(world, monkeypatch):
    monkeypatch.setitem(G._config()["agent_driveway"], "enabled", True)
    path = post("ad-p1-linkedin", "Plain words.", brand="agent_driveway", display="Agent Driveway")
    assert "no picture library of its own" in reasons(path)


# --------------------------------------------------------------------------- the good path
def test_a_good_post_goes_out_with_nobody_asked(world):
    path = post()
    out = R.run_gate_tick(H.NOW)
    assert out["ok"] is True and out["released"] == 1, out
    assert state(path) == "released"
    assert [p["status"] for p in world.z.posts.values()] == ["scheduled"]
    assert len(approvals(world.z)) == 1
    assert world.briefs == [] and sum(out["waiting"].values()) == 0
    li = st.load_item(path)
    assert G.rules_pass_for(li.fingerprint)["item_id"] == li.item_id
    assert C.is_proven(next(iter(world.z.posts.values())), "prof1") is True
    R.run_gate_tick(H.NOW)                                   # and only once
    assert len(world.z.posts) == 1 and len(world.reviewer.asked) == 1


def test_the_reviewer_sees_the_final_words_picture_and_references(world):
    post()
    R.run_gate_tick(H.NOW)
    system, user, images = world.reviewer.asked[0]
    assert GOOD in user and len(images) == 3
    for q in G.QUESTIONS:
        assert q in system


def test_a_pack_goes_out_whole_and_a_bad_item_is_left_out(world, monkeypatch):
    wrote = []
    monkeypatch.setattr("services.social_outbox.export",
                        lambda brand, disp, pack, items, tok, images=None:
                        wrote.append(items) or {"released": True})
    good = pack_item()
    bad = pack_item("worship-p2-facebook", "We guarantee 40% more leads.", image=png("red"))
    R.run_gate_tick(H.NOW)
    assert state(good) == "released" and state(bad) == "returned"
    assert [i["text"] for i in wrote[0]] == [WD_GOOD] and len(wrote) == 1
    assert world.z.writes() == []                            # packs never touch Zernio
    assert len(world.briefs) == 1 and "worship_digital" in world.briefs[0]


# --------------------------------------------------------------------------- rules 1 to 3
def test_a_brand_not_in_the_config_is_refused(world):
    assert "not a brand the engine posts for" in reasons(post(brand="nobody"))


def test_a_brand_set_to_borrow_pictures_is_refused(world, monkeypatch):
    monkeypatch.setitem(G._config()["automotive_intelligence"], "business_key", "worshipdigital")
    assert "another brand's pictures" in reasons(post())


def test_the_wrong_page_is_refused_whatever_the_packet_says(world):
    world.z.accounts["acct2"] = "prof2"
    world.z.profiles.append({"_id": "prof2", "name": "Calling Digital"})
    for kw in ({"account": "acct2"}, {"account": "acct2", "profile": "prof2"},
               {"profile": "prof2"}):
        assert "doesn't belong to this brand" in reasons(post(**kw))


def test_a_platform_route_or_name_that_isnt_the_brands_is_refused(world):
    assert "doesn't post on tiktok" in reasons(post(platform="tiktok"))
    assert "brand name doesn't match" in reasons(post(display="Worship Digital"))
    assert "posting route" in reasons(post(brand="worship_digital", display="Worship Digital",
                                           text=WD_GOOD))


# --------------------------------------------------------------------------- rule 4
@pytest.mark.parametrize("text,why", [
    ("Speed wins \u2014 always.", "em dash"), ("Open 9\u20135.", "em dash"),
    ("See https://automotiveintelligence.io/made-up", "isn't an approved link"),
    ("See https://automotiveintelligence.io.evil.com/diagnostic-call", "isn't an approved link"),
    ("See bit.ly/abc", "isn't an approved link"), ("See www.example.com", "isn't an approved link"),
    ("Like Worship Digital does.", "another brand"), ("Call THE AI PHONE GUY.", "another brand"),
    ("Close 37% more.", "figure"), ("Save $4,000 a month.", "figure"), ("Get 3x the leads.", "figure"),
    ("Trusted by 40 dealers.", "figure"), ("Half of all dealers miss this.", "figure"),
    ("We guarantee it.", "claim"), ("Guaranteed results.", "claim"), ("We are the first.", "claim"),
    ("DM us for it.", "nothing answers"), ("Comment AUDIT below.", "nothing answers"),
])
def test_bad_words_are_refused(world, text, why):
    assert why in reasons(post(text=text))
    assert why in reasons(post(comment=text))                # the first comment counts too


@pytest.mark.parametrize("text", [
    GOOD, "Read what your vendor guarantees before you sign.", "Open 24/7. Answer in 5 minutes.",
    "Three questions to ask your vendor.", "Speed to lead is the first job of the day.",
    "Run the check: automotiveintelligence.io/ai-reality-check."])
def test_ordinary_words_pass_the_fixed_rules(world, text):
    assert reasons(post(text=text)) == ""


def test_a_figure_passes_only_when_it_is_on_the_approved_list(world, monkeypatch):
    monkeypatch.setitem(G._config()["automotive_intelligence"], "approved_facts",
                        ["The diagnostic call is $0 and takes 15% of an hour."])
    assert reasons(post(text="It takes 15% of an hour.")) == ""
    assert "figure" in reasons(post(text="It takes 5% of an hour."))


def test_an_empty_post_is_refused(world):
    with pytest.raises(Exception, match="content is required"):
        post(text="")
    assert "no words" in reasons(pack_item(text="  "))


def test_x_length_and_per_platform_words_are_refused(world):
    assert "280" in reasons(post(text="word " * 60, platform="twitter"))
    path = post()
    p = st.load_item(path).packet
    p["zernio"]["body"]["platforms"][0]["customContent"] = "other words"
    H.set_label(world, path, zernio=p["zernio"])
    R.run_gate_tick(H.NOW)
    assert world.z.writes() == []


# --------------------------------------------------------------------------- rules 5 and 6
def test_a_picture_is_never_used_by_another_post_or_brand(world):
    post()
    same_post = post("automotive-p1-facebook", platform="facebook", text=GOOD + " ")
    other_post = post("automotive-p2-linkedin", text="Other words.")
    other_brand = pack_item()
    R.run_gate_tick(H.NOW)
    assert state(same_post) == "released"
    assert state(other_post) == "returned" and state(other_brand) == "returned"


def test_a_post_with_no_picture_is_refused(world):
    path = st.write_packet({"item_id": "automotive-p1-linkedin", "road": "zernio",
                            "brand": "automotive_intelligence",
                            "brand_display": "Automotive Intelligence", "week": H.WEEK,
                            "zernio": {"profile_id": "prof1", "body": H.zernio_body(
                                content=GOOD, platforms=[{"platform": "linkedin",
                                                          "accountId": "acct1"}])}}, {},
                           template="brand")
    assert "exactly one picture" in reasons(path)


def test_the_weekly_cap_holds(world, monkeypatch):
    monkeypatch.setitem(G._config()["automotive_intelligence"], "posts_per_run", 1)
    monkeypatch.setitem(G._config()["automotive_intelligence"], "platforms", ["linkedin"])
    paths = [post(f"automotive-p{i}-linkedin", f"Words number {w}.", image=png((i, 0, 0)))
             for i, w in enumerate(("one", "two", "three"))]
    R.run_gate_tick(H.NOW)
    assert sorted(state(p) for p in paths) == ["released", "returned", "returned"]


def test_a_copy_of_a_cleared_item_never_posts_twice(world):
    post()
    R.run_gate_tick(H.NOW)
    copy = post("automotive-p9-linkedin")
    R.run_gate_tick(H.NOW)
    assert state(copy) == "returned" and len(world.z.posts) == 1


# --------------------------------------------------------------------------- rule 7
@pytest.mark.parametrize("q", sorted(G.QUESTIONS))
@pytest.mark.parametrize("bad", [False, None, "true", 1, "missing"])
def test_every_question_needs_a_plain_true(world, q, bad):
    world.reviewer.answer[q] = bad
    if bad == "missing":
        del world.reviewer.answer[q]
    path = post()
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned" and world.z.writes() == []


@pytest.mark.parametrize("break_it", ["model", "garbage", "refs", "no_refs", "zernio"])
def test_a_check_that_cant_run_waits_and_is_never_a_pass(world, monkeypatch, break_it):
    if break_it == "model":
        world.reviewer.answer = RuntimeError("down")
    elif break_it == "garbage":
        world.reviewer.answer = ["yes"]
    elif break_it == "refs":
        monkeypatch.setattr(G, "_reference_pictures", lambda lib: 1 / 0)
    elif break_it == "no_refs":
        monkeypatch.setattr(G, "_reference_pictures", lambda lib: [])
    else:
        monkeypatch.setattr(L, "list_profiles", lambda: 1 / 0)
    path = post()
    out = R.run_gate_tick(H.NOW)
    assert out["ok"] is False and state(path) == "drafted" and world.z.writes() == []
    assert world.db.rule_passes == []
    out = R.run_gate_tick(H.later(hours=47))                 # 30 min before its slot or later
    assert world.z.writes() == []


def test_it_recovers_by_itself_when_the_reviewer_is_back(world):
    world.reviewer.answer = RuntimeError("down")
    path = post()
    R.run_gate_tick(H.NOW)
    world.reviewer.answer = {k: True for k in G.QUESTIONS}
    R.run_gate_tick(H.later(minutes=5))
    assert state(path) == "released"


def test_an_item_whose_time_passed_is_dropped_and_reported_once(world):
    path = post()
    R.run_gate_tick(H.later(hours=48))
    assert state(path) == "returned" and world.z.writes() == []
    assert len(world.briefs) == 1 and "time passed" in world.briefs[0]


# --------------------------------------------------------------------------- no way around it
def test_words_changed_after_the_pass_stop_the_post(world):
    """Zernio's own copy is re-read and must be exactly what passed."""
    real = L.get_post

    def tampered(pid):
        p = real(pid)
        (p.get("post") or p)["content"] = "Other words."
        return p
    path = post()
    L.get_post, keep = tampered, real
    try:
        out = R.run_gate_tick(H.NOW)
    finally:
        L.get_post = keep
    assert out["ok"] is False and approvals(world.z) == [] and state(path) != "released"


def test_a_pack_item_changed_after_its_pass_is_checked_again(world, monkeypatch):
    wrote = []
    monkeypatch.setattr("services.social_outbox.export",
                        lambda *a, **k: wrote.append(a) or {"released": False})
    path = pack_item()
    R.run_gate_tick(H.NOW)
    assert state(path) == "approved" and len(wrote) == 1
    e = st.load_item(path).packet["export"]
    H.set_label(world, path, export={**e, "text": "We guarantee it."})
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned" and len(wrote) == 1


def test_iris_can_still_stop_an_item(world):
    path = post()
    H.iris_pass(world, path, verdict="send_back")
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned" and world.z.writes() == []


def test_replies_to_people_are_never_released_by_rules(world):
    path = H.write_reply()
    R.run_gate_tick(H.NOW)
    assert state(path) == "drafted" and world.z.writes() == []
    li = st.load_item(path)
    assert G.check_item(li).ok is False
    with pytest.raises(R.GateRefused):
        R.release_by_rules(li, H.NOW)
    assert not any("waiting for your approval" in b for b in world.briefs)


def test_a_rule_pass_and_the_approve_call_have_one_caller(world):
    with pytest.raises(gdb.GateDBError):
        gdb.get_db().insert_rule_pass({}, H.NOW)
    with pytest.raises(L.ZernioLockRefused, match="reachable only"):
        L.approve_post_by_rules("post1")

    def release_by_rules():                                  # right name, wrong module
        return L.approve_post_by_rules("post1")
    with pytest.raises(L.ZernioLockRefused, match="reachable only"):
        release_by_rules()


def test_the_switch_off_stops_everything_and_voids_old_passes(world, monkeypatch):
    path = post()
    R.run_gate_tick(H.NOW)
    zpost = next(iter(world.z.posts.values()))
    monkeypatch.setattr(G, "RULES_RELEASE_ON", False)
    assert C.is_proven(zpost, "prof1") is False
    other = post("automotive-p2-linkedin", "Other words.", image=png("red"))
    R.run_gate_tick(H.NOW)
    assert state(other) == "drafted" and len(world.z.posts) == 1
    with pytest.raises(R.GateRefused):
        R.release_by_rules(st.load_item(other), H.NOW)


def test_the_shipped_settings():
    src = open(G.__file__, encoding="utf-8").read()
    assert re.search(r"^RULES_RELEASE_ON = True$", src, re.M)
    assert "getenv" not in src and "environ" not in src      # no setting opens it
    cfg = G._config()
    assert "agent_driveway" not in G.BRAND_PICTURES
    assert [k for k, v in cfg.items() if v.get("enabled")] == ["automotive_intelligence",
                                                              "worship_digital"]
    for k in ("automotive_intelligence", "worship_digital"):
        assert cfg[k]["business_key"] == G.BRAND_PICTURES[k] and G.allowed_links(cfg[k])


# --------------------------------------------------------------------------- the writer's own pass
def _posts(text):
    return [{"key": "p1", "platforms": {"linkedin": text, "x": "Fine words."}}]


def _avi():
    return {**G._config()["automotive_intelligence"], "brand_key": "automotive_intelligence"}


def test_failing_words_are_rewritten_with_the_reasons(monkeypatch):
    seen = []
    monkeypatch.setattr(SG, "llm_json", lambda s, u, **k: seen.append(u) or {
        "posts": {"p1": {"linkedin": "Close more."}}})
    out = SG.fix_against_rules(_posts("Close 37% more."), _avi())
    assert out["dropped"] == [] and out["posts"][0]["platforms"]["linkedin"] == "Close more."
    assert len(seen) == 1 and "37%" in seen[0] and "Fine words." not in seen[0]


def test_words_that_still_fail_are_dropped_after_two_tries(monkeypatch):
    n = []
    monkeypatch.setattr(SG, "llm_json", lambda s, u, **k: n.append(1) or {"posts": {}})
    out = SG.fix_against_rules(_posts("Close 37% more."), _avi())
    assert len(n) == SG.MAX_RULE_REWRITES
    assert list(out["posts"][0]["platforms"]) == ["x"] and "37%" in out["dropped"][0]["reason"]


def test_clean_words_cost_no_model_call(monkeypatch):
    monkeypatch.setattr(SG, "llm_json", lambda *a, **k: 1 / 0)
    assert SG.fix_against_rules(_posts(GOOD), _avi())["dropped"] == []
