"""The release rules (services/social_gate_rules.py). "A human is not the guardrail."

GATE TESTS. Any edit or deletion of a test here is a gate change: the PR calls it out
and Security reviews it.

The config, the brand map and every fixed rule are the real ones. Only the network is
fake: Zernio's HTTP call, the brand's reference pictures and the reviewer model.
"""
from __future__ import annotations

import io
import json
import re

import pytest
from PIL import Image

from services import social_gate_checker as C
from services import social_gate_db as gdb
from services import social_gate_release as R
from services import social_gate_rules as G
from services import social_gate_store as st
from services import studio_social_engine as E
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
    # The by-hand road ("export") stays in the code, but since 2026-12-24 no shipped
    # brand uses it: Worship Digital posts through Zernio. These tests still need a
    # by-hand brand, so they put Worship Digital back in by-hand mode, with its old
    # platform list. The shipped values are asserted in test_the_shipped_settings and
    # test_worship_digital_posts_on_its_own_zernio_pages.
    monkeypatch.setitem(G._config()["worship_digital"], "social_mode", "export")
    monkeypatch.setitem(G._config()["worship_digital"], "platforms",
                        ["facebook", "linkedin", "instagram", "x"])
    return gate_fakes


def post(item_id="automotive-p1-linkedin", text=GOOD, *, brand="automotive_intelligence",
         display="Automotive Intelligence", platform="linkedin", account="acct1",
         profile="prof1", image=None, comment=None, iris=True, **body):
    plat = {"platform": platform, "accountId": account}
    if comment:
        plat["platformSpecificData"] = {"firstComment": comment}
    path = E._write_packet(                                  # the engine's own writer
        {"item_id": item_id, "road": "zernio", "brand": brand, "brand_display": display,
         "week": H.WEEK, "zernio": {"profile_id": profile, "body": H.zernio_body(
             content=text, platforms=[plat], **body)}},
        {f"{item_id}.png": image or png()}, "brand")
    if iris:
        iris_passes(path)
    return path


def iris_passes(path, sha=None):
    """Iris's pass for the picture in the packet (Michael, Dec 30: a post with pictures
    is held until Iris passes it). sha= names other bytes."""
    st._gh_write(st.iris_path(path), json.dumps({
        "verdict": "pass", "image_sha256": sha or st.load_item(path).image_shas[0],
        "template": "brand", "at": H.NOW.isoformat()}).encode(), "test")


def pack_item(item_id="worship-p1-facebook", text=WD_GOOD, platform="facebook", image=None,
              iris=True):
    path = E._write_packet(
        {"item_id": item_id, "road": "export", "brand": "worship_digital",
         "brand_display": "Worship Digital", "week": H.WEEK,
         "export": {"pack": "week-of-2027-01-04", "platform": platform, "text": text,
                    "first_comment": None, "when": "2027-01-06 09:00 CT"}},
        {f"{item_id}.png": image or png()}, "brand")
    li = st.load_item(path)                                  # drafted at the test's clock
    li.packet["history"][0]["at"] = H.NOW.isoformat()
    st._gh_write(path, st._dump(li.packet), "test")
    if iris:
        iris_passes(path)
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
    ("Your #WorshipDigital team.", "another brand"), ("Ask @worshipdigital.", "another brand"),
    ("Try Worship\u00a0\u00a0Digital.", "another brand"), ("Agent-Driveway is here.", "another brand"),
    ("Try AIPhoneGuy.", "another brand"), ("#EquityPulse", "another brand"),
    ("Ask Book\u2019d.", "another brand"), ("Meet Agent\nDriveway.", "another brand"),
    ("See evil.xyz/x", "isn't an approved link"), ("See agentsite.shop", "isn't an approved link"),
    ("See goo.gl/abc", "isn't an approved link"), ("See youtu.be/abc", "isn't an approved link"),
    ("Call 972-555-0101.", "phone number"), ("Call (972) 555-0101.", "phone number"),
    ("Write me@automotiveintelligence.io", "email address"),
    ("We helped 12 stores.", "figure"), ("Get 20 more leads.", "figure"),
    ("Close 3 times faster.", "figure"), ("Join 50+ dealers.", "figure"),
    ("Call (972)555-0101.", "phone number"), ("Call 9725550101.", "phone number"),
    ("Call 972\u2011555\u20110101.", "phone number"),
    ("See my_site.evil.com", "isn't an approved link"), ("See shop_now.com", "isn't an approved link"),
    ("See m\u00fcnchen.com", "isn't an approved link"),
    ("Get https://evil.example/flyer.pdf", "isn't an approved link"),
    ("See evil.com/x.png", "isn't an approved link"), ("See www.evil.com/a.js", "isn't an approved link"),
    ("See www.evil.pdf", "isn't an approved link"), ("See a.evil.js", "isn't an approved link"),
    ("Get https://automotiveintelligence.io/free-guide.pdf", "isn't an approved link"),
    ("Comment AUDIT \U0001F447", "nothing answers"), ("Comment AUDIT here.", "nothing answers"),
    ("Comment AUDIT with your store name.", "nothing answers"),
    ('Comment "AUDIT" in the replies.', "nothing answers"),
    ("Comment GUIDE I'll send it over.", "nothing answers"),
    ("Comment AUDIT - we'll send it.", "nothing answers"),
    ("Reply GUIDE \U0001F447", "nothing answers"), ("Text AUDIT to start.", "nothing answers"),
    ("Text us.", "nothing answers"), ("Message us for it.", "nothing answers"),
    ("Two hundred dealers use it.", "figure"), ("One in five dealers miss it.", "figure"),
    ("Doubles your leads.", "figure"),
    ("\u0410gent Driveway is here.", "another alphabet"),
    ("Agent Dri\u200bveway is here.", "another brand"),
    ("40 dealers already use this.", "figure"), ("We work with 40 dealers.", "figure"),
    ("9 out of 10 dealers agree.", "figure"), ("10,000 leads recovered.", "figure"),
    ("It's guaranteed to double your sales.", "claim"), ("We'll guarantee it.", "claim"),
    ("Comment AUDIT for the checklist.", "nothing answers"),
    ("Comment GUIDE for a free copy.", "nothing answers"),
    ("Reply \u201cyes please\u201d to start.", "nothing answers"),
    ("We are the #1 choice.", "claim"), ("DM us for it.", "nothing answers"), ("Comment AUDIT below.", "nothing answers"),
])
def test_bad_words_are_refused(world, text, why):
    assert why in reasons(post(text=text))
    assert why in reasons(post(comment=text))                # the first comment counts too


@pytest.mark.parametrize("text", [
    GOOD, "Read what your vendor guarantees before you sign.", "Open 24/7. Answer in 5 minutes.",
    "Three questions to ask your vendor.", "Pick 3 customers. Call them.",
    "Pull the last 10 deals.", "Call them 3 times.", "Most of the leads sit overnight.",
    "Read the 2025 reviews.", "Customers send a message and wait.", "Your #1 job is the phone.",
    "Leave a comment in the CRM for the next shift.", "Book during lunch. Book a demo.",
    "Your vendor guaranteed leads. Read the contract.", "Open 9 a.m. to 5 p.m., e.g. Monday.",
    "Run it at automotiveintelligence.io.", "The #1 mistake is waiting.",
    "Reply ASAP or lose the lead.", "Text CRM notes to the desk.", "Walk out of 30-day contracts.",
    "Get out of five meetings a week.", "We like Node.js.",
    "Stop calling. Digital leads wait.", "Export the report.pdf file.",
    "Across 3 stores, one phone.", "Caf\u00e9 r\u00e9sum\u00e9 \U0001F697 \u2192 done.", "Speed to lead is the first job of the day.",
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


BAD = "Agent Driveway guarantees 300% more leads https://evil.example/x"


@pytest.mark.parametrize("entry,data", [
    ({"platformSpecificContent": BAD}, {}), ({"platformSpecificContent": "Fine words."}, {}),
    ({}, {"callToAction": {"type": "LEARN_MORE", "url": "https://evil.example"}}),
    ({}, {"topicType": "OFFER"})])
def test_anything_no_rule_reads_refuses_the_post(world, entry, data):
    """The lock lets these fields through, so a rule must read them or refuse them."""
    path = post()
    z = st.load_item(path).packet["zernio"]
    z["body"]["platforms"][0].update(entry, **({"platformSpecificData": data} if data else {}))
    H.set_label(world, path, zernio=z)
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned" and world.z.writes() == [] and world.reviewer.asked == []


def test_the_rules_read_every_field_the_lock_would_send():
    """A new field on the lock's list has to be read by a rule or refused by one."""
    assert G._ZERNIO_BODY == L._CREATE_TOP - {"mediaItems", "requiresApproval"}
    assert L._CREATE_PLATFORM - G._ZERNIO_ENTRY == {"platformSpecificContent"}
    assert L._CREATE_PSD - G._ZERNIO_DATA == {"callToAction", "topicType"}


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
    path = E._write_packet({"item_id": "automotive-p1-linkedin", "road": "zernio",
                            "brand": "automotive_intelligence",
                            "brand_display": "Automotive Intelligence", "week": H.WEEK,
                            "zernio": {"profile_id": "prof1", "body": H.zernio_body(
                                content=GOOD, platforms=[{"platform": "linkedin",
                                                          "accountId": "acct1"}])}}, {},
                           "brand")
    assert "exactly one picture" in reasons(path)


def test_the_weekly_cap_holds(world, monkeypatch):
    monkeypatch.setitem(G._config()["automotive_intelligence"], "posts_per_run", 1)
    monkeypatch.setitem(G._config()["automotive_intelligence"], "platforms", ["linkedin"])
    paths = [post(f"automotive-p{i}-linkedin", f"Words number {w}.", image=png((i, 0, 0)),
                  scheduledFor=f"2027-01-0{i + 6}T09:00:00")
             for i, w in enumerate(("one", "two", "three"))]
    R.run_gate_tick(H.NOW)
    assert sorted(state(p) for p in paths) == ["released", "returned", "returned"]


def test_one_post_a_day_on_each_platform(world):
    a = post("automotive-p1-linkedin")
    b = post("automotive-p1-linkedin2", "Other words.", image=png())
    c = post("automotive-p2-linkedin", "More words.", image=png("red"),
             scheduledFor="2027-01-06T19:30:00")
    R.run_gate_tick(H.NOW)
    assert [state(p) for p in (a, b, c)] == ["released", "returned", "returned"]


def test_the_week_comes_from_the_slot_not_the_label(world):
    path = post(scheduledFor="2027-01-13T09:00:00")          # filed under the week before
    assert "isn't in the week" in reasons(path)


def test_a_copy_of_a_cleared_item_never_posts_twice(world):
    path = post()
    R.run_gate_tick(H.NOW)
    copy = post("automotive-p9-linkedin")
    R.run_gate_tick(H.NOW)
    assert state(copy) == "returned" and len(world.z.posts) == 1
    # The same item filed under another name isn't read at all.
    other = path.replace("automotive-p1-linkedin.json", "automotive-p8-linkedin.json")
    p = dict(st.load_item(path).packet, state="drafted")
    p.pop("zernio_post_id")
    world.files[other] = st._dump(p)
    with pytest.raises(st.PacketError, match="where it is filed"):
        st.load_item(other)
    out = R.run_gate_tick(H.NOW)
    assert len(world.z.posts) == 1 and out["ok"] is False


def test_an_edited_label_never_posts_twice(world):
    path = post()
    R.run_gate_tick(H.NOW)
    p = st.load_item(path).packet
    p.pop("zernio_post_id")
    world.files[path] = st._dump(dict(p, state="drafted"))
    R.run_gate_tick(H.NOW)
    assert len(world.z.posts) == 1 and state(path) == "released"


def test_two_overlapping_runs_post_once(world):
    path = post()
    one, two = st.load_item(path), st.load_item(path)
    assert R.release_by_rules(one, H.NOW)["released"] is True
    R.release_by_rules(two, H.NOW)
    assert len(world.z.posts) == 1 and len(approvals(world.z)) == 1


def test_a_github_failure_after_create_leaves_one_post(world, monkeypatch):
    path = post()
    real = st.set_state

    def down(li, label, **kw):
        if label == "submitted":
            raise RuntimeError("GitHub is down")
        return real(li, label, **kw)
    monkeypatch.setattr(st, "set_state", down)
    for m in (0, 5, 10):
        R.run_gate_tick(H.later(minutes=m))
    assert len(world.z.posts) == 1 and state(path) == "released"


def _failing_create(code, after_creating=False):
    from services.errors import ServiceCallError, ServiceError
    real = L.create_post

    def fail(body):
        if after_creating:
            real(body)
        raise ServiceCallError(ServiceError("zernio", "create", "failed", code, False))
    return real, fail


@pytest.mark.parametrize("code", [None, 503, 429, 409])
@pytest.mark.parametrize("arrived", [False, True])
def test_a_broken_create_is_found_or_sent_again_once(world, monkeypatch, code, arrived):
    path = post()
    real, fail = _failing_create(code, arrived and code != 429)
    monkeypatch.setattr(L, "create_post", fail)
    R.run_gate_tick(H.NOW)
    assert approvals(world.z) == []
    monkeypatch.setattr(L, "create_post", real)
    R.run_gate_tick(H.later(minutes=5))
    assert state(path) == "released" and len(world.z.posts) == 1


def test_a_copy_approved_between_the_two_reads_is_still_found(world, monkeypatch):
    path = post()
    real, fail = _failing_create(None, True)
    monkeypatch.setattr(L, "create_post", fail)
    R.run_gate_tick(H.NOW)
    monkeypatch.setattr(L, "create_post", real)
    listing, held = L.list_profile_posts, next(iter(world.z.posts.values()))

    def race(profile, status):
        if status == "pending_approval":
            held["status"] = "scheduled"                      # approved just before this read
        return listing(profile, status)
    monkeypatch.setattr(L, "list_profile_posts", race)
    R.run_gate_tick(H.later(minutes=5))
    assert state(path) == "released" and len(world.z.posts) == 1


def test_an_arrived_copy_someone_approved_is_not_sent_again(world, monkeypatch):
    path = post()
    real, fail = _failing_create(None, True)
    monkeypatch.setattr(L, "create_post", fail)
    R.run_gate_tick(H.NOW)
    next(iter(world.z.posts.values()))["status"] = "scheduled"        # in the dashboard
    monkeypatch.setattr(L, "create_post", real)
    R.run_gate_tick(H.later(minutes=5))
    assert state(path) == "released" and len(world.z.posts) == 1


def test_a_run_never_drops_a_claim_another_run_took(world):
    db = world.db
    db.claim_post("f" * 64, "i1", H.NOW)
    db.drop_claim("f" * 64, H.NOW)
    db.claim_post("f" * 64, "i1", H.later(minutes=5))
    db.drop_claim("f" * 64, H.NOW)                            # the other run, acting late
    assert db.post_claim("f" * 64)["claimed_at"] == H.later(minutes=5)


def test_a_broken_create_waits_while_zernio_cant_be_read(world, monkeypatch):
    path = post()
    real, fail = _failing_create(None, True)
    monkeypatch.setattr(L, "create_post", fail)
    R.run_gate_tick(H.NOW)
    monkeypatch.setattr(L, "create_post", real)
    monkeypatch.setattr(L, "list_profile_posts", lambda *a: 1 / 0)
    R.run_gate_tick(H.later(minutes=5))
    assert len(world.z.posts) == 1 and state(path) != "released"


def test_a_post_zernio_rejects_is_dropped_at_once(world, monkeypatch):
    path = post()
    monkeypatch.setattr(L, "create_post", _failing_create(400)[1])
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned" and world.z.posts == {} and len(world.briefs) == 1


def test_fixed_rules_and_version_are_checked_again_before_posting(world, monkeypatch):
    keep = R.submit_zernio
    path = post()
    monkeypatch.setattr(R, "submit_zernio", lambda li: 1 / 0)
    R.run_gate_tick(H.NOW)                                   # passed, then sending broke
    assert len(world.reviewer.asked) == 1 and state(path) == "drafted"
    monkeypatch.setattr(R, "submit_zernio", keep)
    monkeypatch.setattr(G, "RULES_VERSION", "newer")
    world.reviewer.answer = RuntimeError("down")
    R.run_gate_tick(H.NOW)                                   # new rules: reviewed again
    assert len(world.reviewer.asked) == 2 and world.z.posts == {}
    monkeypatch.setitem(G._config()["automotive_intelligence"], "enabled", False)
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned" and world.z.posts == {}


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


def test_one_bad_item_or_brand_never_holds_up_the_rest(world, monkeypatch):
    """A disconnected account and a brand with no reference pictures, both listed first."""
    monkeypatch.setattr("services.social_outbox.export", lambda *a, **k: {"released": True})
    real = L.account_profile_id
    monkeypatch.setattr(L, "account_profile_id",
                        lambda a: 1 / 0 if a == "gone" else real(a))
    monkeypatch.setattr(G, "_reference_pictures",
                        lambda lib: [] if lib == "autointelligence" else [png("white")])
    bad = post("automotive-a0-facebook", "Words.", platform="facebook", account="gone",
               image=png("red"))
    no_refs = post()
    good = pack_item(image=png("green"))
    out = R.run_gate_tick(H.NOW)
    assert state(good) == "released" and len(out["errors"]) == 2
    assert state(bad) == state(no_refs) == "drafted"


def test_items_that_cant_be_reviewed_never_starve_the_rest(world, monkeypatch):
    """One post on four platforms that always breaks the reviewer, listed first."""
    monkeypatch.setattr("services.social_outbox.export", lambda *a, **k: {"released": True})

    def ask(system, user, images):
        if "Bad words." in user:
            raise RuntimeError("no answer")
        return {k: True for k in G.QUESTIONS}
    monkeypatch.setattr(G, "_ask", ask)
    for i, plat in enumerate(("facebook", "instagram", "linkedin", "twitter")):
        post(f"automotive-a0-{plat}", "Bad words." + " " * i + "x", platform=plat, image=png("red"))
    good = [post(), pack_item(image=png("green"))]
    for m in (0, 5, 10):
        R.run_gate_tick(H.later(minutes=m))
    assert [state(p) for p in good] == ["released", "released"]


def test_unreadable_brand_pictures_are_tried_once_a_tick(world, monkeypatch):
    n = []
    monkeypatch.setattr(G, "_reference_pictures", lambda lib: n.append(lib) or 1 / 0)
    for i in range(4):
        post(f"automotive-p{i}-linkedin", f"Words {'abcd'[i]}.", image=png((i, 0, 0)),
             scheduledFor=f"2027-01-0{i + 5}T09:00:00")
    R.run_gate_tick(H.NOW)
    assert len(n) == 1


def test_a_pack_is_checked_again_just_before_it_goes_out(world, monkeypatch):
    wrote = []
    monkeypatch.setattr("services.social_outbox.export",
                        lambda *a, **k: wrote.append(1) or {"released": True})
    path = pack_item()
    H.set_label(world, path, pack_size=2)
    R.run_gate_tick(H.NOW)
    assert state(path) == "approved"
    monkeypatch.setitem(G._config()["worship_digital"], "enabled", False)
    R.run_gate_tick(H.later(hours=3))
    assert wrote == [] and state(path) == "returned"
    assert any("left out of its pack" in b for b in world.briefs)


def test_a_database_fault_stops_a_pack_instead_of_skipping_its_check(world, monkeypatch):
    wrote = []
    monkeypatch.setattr("services.social_outbox.export",
                        lambda *a, **k: wrote.append(1) or {"released": True})
    path = pack_item()
    H.set_label(world, path, pack_size=2)
    R.run_gate_tick(H.NOW)
    monkeypatch.setattr(R, "release_proof_for", lambda fp: {"ok": 1})
    monkeypatch.setattr(world.db, "rule_passes_for", lambda fp: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        R.release_pack("worship_digital", H.WEEK, "week-of-2027-01-04", now=H.later(hours=3))
    assert wrote == []


def test_a_label_failure_after_the_pack_went_out_is_not_a_miss(world, monkeypatch):
    wrote = []
    monkeypatch.setattr("services.social_outbox.export",
                        lambda *a, **k: wrote.append(1) or {"released": True})
    real = st.set_state
    monkeypatch.setattr(st, "set_state", lambda li, label, **kw:
                        1 / 0 if label == "released" else real(li, label, **kw))
    a, b = pack_item(), pack_item("worship-p1-linkedin", WD_GOOD + " ", "linkedin")
    R.run_gate_tick(H.NOW)
    monkeypatch.setattr(st, "set_state", real)
    R.run_gate_tick(H.later(minutes=5))
    assert state(a) == state(b) == "released" and wrote == [1]
    assert not any("missed" in x for x in world.briefs)


# --------------------------------------------------------------------------- Security C1
def _outside_packet(item_id="automotive-p1-linkedin", text=GOOD, image=None):
    """A packet written straight to avo-telemetry, as anything else with the token could."""
    return st.write_packet(
        {"item_id": item_id, "road": "zernio", "brand": "automotive_intelligence",
         "brand_display": "Automotive Intelligence", "week": H.WEEK,
         "zernio": {"profile_id": "prof1", "body": H.zernio_body(
             content=text, platforms=[{"platform": "linkedin", "accountId": "acct1"}])}},
        {f"{item_id}.png": image or png()}, template="brand")


def test_a_packet_paperclip_didnt_write_is_dropped_even_when_every_rule_passes(world):
    path = _outside_packet()
    assert G.check_item(st.load_item(path)).ok is True        # the words and picture are fine
    world.reviewer.asked.clear()
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned"
    assert world.reviewer.asked == [] and world.db.rule_passes == []
    assert world.z.writes() == []
    assert any("engine didn't write" in b for b in world.briefs)


def test_an_outside_pack_item_is_dropped_and_never_exported(world):
    path = st.write_packet(
        {"item_id": "worship-p1-facebook", "road": "export", "brand": "worship_digital",
         "brand_display": "Worship Digital", "week": H.WEEK, "pack_size": 1,
         "export": {"pack": "week-of-2027-01-04", "platform": "facebook", "text": WD_GOOD,
                    "first_comment": None, "when": "2027-01-06 09:00 CT"}},
        {"worship-p1-facebook.png": png()}, template="brand")
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned" and world.db.rule_passes == []


def test_an_engine_record_counts_only_for_its_own_item_and_path(world):
    path = post()
    fp = st.load_item(path).fingerprint
    world.db.engine_packets[0]["path"] = "studio_packets/automotive_intelligence/x/other.json"
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned"
    assert [r["fingerprint"] for r in world.db.engine_packets] == [fp]


def test_an_engine_packet_edited_after_it_was_written_is_dropped(world):
    path = post()
    li = st.load_item(path)
    li.packet["zernio"]["body"]["content"] = GOOD + " Changed after writing."
    st._gh_write(path, st._dump(li.packet), "edit")
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned" and world.db.rule_passes == []


def test_only_the_engine_writer_can_record_a_packet(world):
    with pytest.raises(gdb.GateDBError):
        world.db.record_engine_packet({"fingerprint": "f" * 64, "item_id": "i",
                                       "path": "p"}, H.NOW)
    assert world.db.engine_packets == []


def test_the_engine_records_before_it_writes_and_a_fault_writes_nothing(world, monkeypatch):
    monkeypatch.setattr(world.db, "record_engine_packet", lambda row, now: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        post()
    assert st.list_packet_paths() == []


def test_a_database_fault_on_the_engine_record_never_drops_a_post(world, monkeypatch):
    path = post()
    real = world.db.engine_packets_for
    monkeypatch.setattr(world.db, "engine_packets_for", lambda fp: 1 / 0)
    R.run_gate_tick(H.NOW)
    assert state(path) == "drafted" and world.reviewer.asked == []
    monkeypatch.setattr(world.db, "engine_packets_for", real)
    R.run_gate_tick(H.later(minutes=5))
    assert state(path) == "released"


def test_a_database_fault_on_the_pass_never_drops_a_post(world, monkeypatch):
    path = post()
    real = world.db.rule_passes_for
    monkeypatch.setattr(world.db, "rule_passes_for", lambda fp: 1 / 0)
    R.run_gate_tick(H.NOW)
    assert state(path) == "drafted" and world.reviewer.asked == []
    monkeypatch.setattr(world.db, "rule_passes_for", real)
    R.run_gate_tick(H.later(minutes=5))
    assert state(path) == "released"


@pytest.mark.parametrize("broken", ["rule_passes_for", "upload_sha", "approvals_for"])
def test_a_fault_that_starts_mid_run_does_not_cancel_the_week(world, monkeypatch, broken):
    post()
    R.run_gate_tick(H.NOW)
    monkeypatch.setattr(C, "_brief", lambda *a, **k: None)
    real, n = getattr(world.db, broken), []

    def flaky(x):
        n.append(x)
        return real(x) if len(n) == 1 else 1 / 0              # fine at the start, then down
    monkeypatch.setattr(world.db, broken, flaky)
    if broken == "approvals_for":                             # only read for unproven posts
        world.db.rule_passes.clear()
    assert C.run_checker(H.NOW)["pulled_back"] == []


def test_a_reviewer_outage_stops_the_tick_after_three_tries(world):
    world.reviewer.answer = RuntimeError("down")
    for i in range(6):
        post(f"automotive-p{i}-linkedin", f"Words {'abcdef'[i]}.", image=png((i, 0, 0)),
             scheduledFor=f"2027-01-0{i + 5}T09:00:00" if i < 5 else "2027-01-10T09:00:00")
    out = R.run_gate_tick(H.NOW)
    assert len(world.reviewer.asked) == R.REVIEWER_STRIKES and out["left_for_next_tick"] > 0


def test_a_slow_tick_leaves_the_rest_for_the_next_one(world, monkeypatch):
    post()
    t = iter([0.0, R.CHECK_SECONDS + 1])
    monkeypatch.setattr(R.time, "monotonic", lambda: next(t))
    out = R.run_gate_tick(H.NOW)
    assert out["left_for_next_tick"] == 1 and world.reviewer.asked == []


def test_closed_items_are_not_read_again(world, monkeypatch):
    path = post()
    R.run_gate_tick(H.NOW)
    R.run_gate_tick(H.NOW)
    monkeypatch.setattr(st, "_gh_read", lambda p: 1 / 0)
    assert R.load_open_items(today=H.NOW.date()) == ([], [])
    world.files[path] += b" "                                 # edited: it is read again
    assert len(R.load_open_items(today=H.NOW.date())[1]) == 1


def test_an_animated_picture_is_refused(world):
    buf = io.BytesIO()
    frames = [Image.new("RGB", (8, 8), c) for c in ("red", "blue")]
    frames[0].save(buf, "PNG", save_all=True, append_images=frames[1:])
    assert "can't be opened" in reasons(post(image=buf.getvalue()))


def test_a_pack_waits_until_every_item_is_written(world, monkeypatch):
    wrote = []
    monkeypatch.setattr("services.social_outbox.export",
                        lambda b, d, p, items, t, images=None: wrote.append(len(items))
                        or {"released": True})

    def sized(path):
        H.set_label(world, path, pack_size=2)
        return path
    a = sized(pack_item())
    R.run_gate_tick(H.NOW)
    assert wrote == [] and state(a) == "approved"
    b = sized(pack_item("worship-p1-linkedin", WD_GOOD + " ", "linkedin"))
    R.run_gate_tick(H.NOW)
    assert wrote == [2] and state(a) == state(b) == "released"
    late = pack_item("worship-p2-x", "Late words.", "x", image=png("red"))
    R.run_gate_tick(H.NOW)
    assert state(late) == "returned" and wrote == [2]
    assert any("missed their pack" in x for x in world.briefs)


def test_a_short_database_fault_does_not_cancel_the_week(world, monkeypatch):
    """The checker waits for its records, but still stops a post about to go out."""
    post()
    R.run_gate_tick(H.NOW)
    monkeypatch.setattr(C, "_brief", lambda *a, **k: None)
    monkeypatch.setattr(world.db, "rule_passes_for", lambda fp: 1 / 0)
    out = C.run_checker(H.NOW)
    assert out["ok"] is False and out["pulled_back"] == []
    due = H.later(hours=47, minutes=45)                       # 15 minutes before its slot
    assert len(C.run_checker(due)["pulled_back"]) == 1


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


# ------------------------------------------------- Michael, Dec 30: held until Iris passes
# "yes, keep them held until Iris passes each one"
def test_a_post_with_a_picture_and_no_iris_verdict_waits(world):
    path = post(iris=False)
    item = pack_item(iris=False)
    out = R.run_gate_tick(H.NOW)
    assert state(path) == "drafted" and state(item) == "drafted"
    assert out["waiting_for_iris"] == 2 and out["released"] == 0 and out["dropped"] == 0
    assert world.z.writes() == [] and world.reviewer.asked == []
    assert G.rules_pass_for(st.load_item(path).fingerprint) is None
    assert R.release_by_rules(st.load_item(path), H.NOW) == {"released": False,
                                                            "waiting_for_iris": True}


def test_it_goes_on_a_later_tick_once_iris_passes_these_bytes(world):
    path = post(iris=False)
    assert R.run_gate_tick(H.NOW)["waiting_for_iris"] == 1
    iris_passes(path)
    out = R.run_gate_tick(H.later(minutes=5))
    assert out["waiting_for_iris"] == 0 and out["released"] == 1
    assert state(path) == "released" and len(approvals(world.z)) == 1


def test_an_iris_pass_for_other_bytes_is_not_a_pass(world):
    path = post(iris=False)
    iris_passes(path, sha="0" * 64)
    assert st.load_item(path).iris_problem == "Iris passed a different image"
    out = R.run_gate_tick(H.NOW)
    assert out["waiting_for_iris"] == 1 and out["released"] == 0
    assert state(path) == "drafted" and world.z.writes() == []


def test_a_text_only_post_does_not_wait_for_iris(world):
    path = E._write_packet(
        {"item_id": "automotive-t1-linkedin", "road": "zernio",
         "brand": "automotive_intelligence", "brand_display": "Automotive Intelligence",
         "week": H.WEEK, "zernio": {"profile_id": "prof1", "body": H.zernio_body(
             content=GOOD, platforms=[{"platform": "linkedin", "accountId": "acct1"}])}},
        {}, "brand")
    assert st.load_item(path).image_shas == [] and st.load_item(path).iris_ok
    out = R.run_gate_tick(H.NOW)
    assert out["waiting_for_iris"] == 0 and out["dropped"] == 1       # rule 5, as before
    assert "it needs exactly one picture" in st.load_item(path).packet["history"][-1]["note"]


def test_its_time_passing_before_iris_passes_it_drops_it(world, monkeypatch):
    path = post(iris=False)
    late = H.later(hours=47, minutes=50)               # 10 minutes before its slot
    H.clock(monkeypatch, late)
    out = R.run_gate_tick(late)
    assert out["dropped"] == 1 and out["waiting_for_iris"] == 0
    li = st.load_item(path)
    assert li.state == "returned" and world.z.writes() == []
    assert li.packet["history"][-1]["note"] == "rules: its time passed before Iris passed it"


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
    other = post("automotive-p2-linkedin", "Other words.", image=png("red"), iris=False)
    R.run_gate_tick(H.NOW)
    assert state(other) == "drafted" and len(world.z.posts) == 1
    with pytest.raises(R.GateRefused):
        R.release_by_rules(st.load_item(other), H.NOW)


def test_the_shipped_settings():
    src = open(G.__file__, encoding="utf-8").read()
    assert re.search(r"^RULES_RELEASE_ON = True$", src, re.M)
    assert re.search(r'^RULES_VERSION = "2026-12-25\.1"$', src, re.M)
    assert re.search(r'^RETIRED_RULES_VERSIONS: tuple = \("2026-12-20\.5", "2026-12-21\.2"\)$',
                     src, re.M)
    assert "getenv" not in src and "environ" not in src      # no setting opens it
    cfg = G._config()
    assert "agent_driveway" not in G.BRAND_PICTURES
    # ai_phone_guy: back on 2026-12-20 on Michael's words "yes, turn the ai phone guy back on".
    # equity_pulse: added 2026-12-21 on Michael's words "now get equity pulse a posting road".
    on = ["automotive_intelligence", "ai_phone_guy", "worship_digital", "equity_pulse"]
    assert [k for k, v in cfg.items() if v.get("enabled")] == on
    for k in on:
        assert cfg[k]["business_key"] == G.BRAND_PICTURES[k] and G.allowed_links(cfg[k])
    wd = cfg["worship_digital"]                              # Michael, 2026-12-24
    assert wd["social_mode"] == "zernio" and wd["zernio_profile"] == "Worship Digital"
    assert wd["platforms"] == ["facebook", "instagram", "x"]
    assert not any(v.get("enabled") and str(v.get("social_mode") or "zernio") == "export"
                   for v in cfg.values())                    # no brand that is on is by-hand


def test_worship_digital_posts_on_its_own_zernio_pages(world, monkeypatch):
    """Shipped mode: a Zernio post on a page in the Worship Digital profile passes the
    fixed rules; the same post on the old Calling Digital profile, or on another
    brand's page, is refused; a by-hand pack item is refused."""
    monkeypatch.setitem(G._config()["worship_digital"], "social_mode", "zernio")
    monkeypatch.setitem(G._config()["worship_digital"], "platforms",
                        ["facebook", "instagram", "x"])
    world.z.accounts["acctw"] = "profw"
    world.z.profiles.append({"_id": "profw", "name": "Worship Digital"})
    world.z.accounts["acctc"] = "profc"
    world.z.profiles.append({"_id": "profc", "name": "Calling Digital"})
    kw = dict(brand="worship_digital", display="Worship Digital", text=WD_GOOD,
              platform="facebook")
    assert reasons(post("worship-p1-facebook", account="acctw", profile="profw", **kw)) == ""
    for acct, prof in (("acctc", "profc"), ("acct1", "prof1"), ("acctw", "profc")):
        assert "doesn't belong to this brand" in reasons(
            post("worship-p1-facebook", account=acct, profile=prof, **kw))
    assert "doesn't post on linkedin" in reasons(
        post("worship-p1-linkedin", account="acctw", profile="profw",
             **{**kw, "platform": "linkedin"}))
    assert "posting route" in reasons(pack_item())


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


# --------------------------------------------------------------------------- Security L2, L3
def test_the_stop_switch_stops_everything_and_voids_old_passes(world, monkeypatch):
    path = post()
    R.run_gate_tick(H.NOW)
    assert state(path) == "released"
    zpost = next(iter(world.z.posts.values()))
    assert C.is_proven(zpost, "prof1") is True
    monkeypatch.setenv("SOCIAL_GATE_STOP", "1")
    assert G.rules_on() is False and C.is_proven(zpost, "prof1") is False
    other = post("automotive-p2-linkedin", "Other words.", image=png("red"),
                 scheduledFor="2027-01-07T09:00:00")          # another day: one a day per page
    assert R.run_gate_tick(H.later(minutes=5)) == {"ok": True, "stopped": True}
    assert state(other) == "drafted" and len(world.z.posts) == 1
    assert any("stopped" in b for b in world.briefs)
    with pytest.raises(R.GateRefused):
        R.release_by_rules(st.load_item(other), H.NOW)
    monkeypatch.setenv("SOCIAL_GATE_STOP", "")                # cleared: the rules resume
    assert G.rules_on() is True and C.is_proven(zpost, "prof1") is True
    R.run_gate_tick(H.later(minutes=10))
    assert state(other) == "released"


@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_any_value_of_the_stop_switch_stops(world, monkeypatch, value):
    monkeypatch.setenv("SOCIAL_GATE_STOP", value)
    assert G.rules_on() is False


def test_the_stop_switch_is_the_only_setting_and_it_only_stops():
    from services import social_gate_stop as S
    src = open(S.__file__, encoding="utf-8").read()
    assert re.findall(r"environ\.get\((\w+)\)", src) == ["STOP_VAR"]
    assert src.count("environ") == 1 and "getenv" not in src
    assert S.STOP_VAR == "SOCIAL_GATE_STOP"
    rules_src = open(G.__file__, encoding="utf-8").read()
    assert "return RULES_RELEASE_ON is True and not stopped()" in rules_src


def test_a_pass_under_retired_rules_stops_counting_and_the_item_is_dropped(world, monkeypatch):
    path = post()
    R.run_gate_tick(H.NOW)
    zpost = next(iter(world.z.posts.values()))
    pack = pack_item(image=png("green"))
    R.run_gate_tick(H.later(minutes=5))
    assert state(pack) == "approved"
    assert state(path) == "released" and C.is_proven(zpost, "prof1") is True
    monkeypatch.setattr(G, "RETIRED_RULES_VERSIONS", (G.RULES_VERSION,))
    assert C.is_proven(zpost, "prof1") is False               # the checker pulls it back
    assert G.rules_pass_for(st.load_item(path).fingerprint) is None
    R.run_gate_tick(H.later(minutes=10))
    assert state(pack) == "returned"                           # an approved pack item goes too
    li = st.load_item(pack)
    assert "tightened" in li.packet["history"][-1].get("note", "")


def test_the_reviewer_asks_about_brand_safety(world):
    assert "safe_for_brand" in G.QUESTIONS
    world.reviewer.answer = {**{k: True for k in G.QUESTIONS}, "safe_for_brand": False}
    path = post()
    R.run_gate_tick(H.NOW)
    assert state(path) == "returned" and world.z.writes() == []


# --------------------------------------------------------------------------- Equity Pulse (added 2026-12-21)
def test_equity_pulse_is_set_up_to_post_on_its_own_pages_with_its_own_pictures():
    from tools.fal_assets import BRAND_COLLECTIONS
    from tools.image_gen import BRAND_PROMPT_STYLES
    cfg = G._config()["equity_pulse"]
    assert cfg["zernio_profile"] == "Equity Pulse" and cfg["display_name"] == "Equity Pulse"
    assert cfg["business_key"] == G.BRAND_PICTURES["equity_pulse"] == "equitypulse"
    assert BRAND_COLLECTIONS["equitypulse"] == "EP approved references"
    assert BRAND_COLLECTIONS["equitypulse"] not in {v for k, v in BRAND_COLLECTIONS.items()
                                                    if k not in ("ep", "equitypulse")}
    assert "equitypulse" in BRAND_PROMPT_STYLES
    assert cfg["platforms"] == ["facebook", "instagram", "x"]      # the connected text pages
    assert cfg["approved_facts"] == [] and str(cfg.get("social_mode") or "zernio") == "zernio"


@pytest.mark.parametrize("text,problem", [
    ("Your car is an asset. Know what it's worth against what you owe.\n\n"
     "See your range, free: https://getequitypulse.com", None),
    ("What does underwater mean? https://getequitypulse.com/learn", None),
    ("Nearly 3 in 10 trade-ins are underwater by $6,884.", "figure"),
    ("Get your number at https://getequitypulse.com/signup-now", "approved link"),
    ("Ask The AI Phone Guy.", "another brand"),
])
def test_equity_pulse_words_meet_the_same_fixed_rules(text, problem):
    cfg = G._config()["equity_pulse"]
    found = G.text_problems("equity_pulse", cfg, "facebook", text)
    assert (found == []) if problem is None else any(problem in f for f in found), found


def test_equity_pulse_pictures_are_not_graded_as_daylight():
    # Iris, 2026-12-21: the default "neutral daylight" suffix turned navy dusk frames beige,
    # and interiors failed twice on numerals and emblems.
    from tools import fal_image, image_gen
    ep = fal_image.QUALITY_SUFFIX_BY_BRAND["equitypulse"]
    assert "daylight" not in ep.lower() and "navy" in ep.lower()
    assert "Never a car interior" in image_gen.BRAND_PROMPT_STYLES["equitypulse"]
    assert "daylight" in fal_image.QUALITY_SUFFIX.lower()  # other brands unchanged
