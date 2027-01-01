"""Pattern-interrupt hooks (Dec 31, Iris): hook rules in the writer's prompt, the
per-brand hook_note, each post's own date, hook_type on the packet, and the
fingerprint left exactly as it was."""
from contextlib import ExitStack
from unittest import mock

import yaml

from services import social_gate_rules as GR
from services import social_gate_store as st
from services import studio_social_engine as E
from services import studio_social_gates as SG
from services import studio_social_generate as G
from services import studio_social_publish as P
from tools.studio_publish import STAGGER

AVI = {"display_name": "Automotive Intelligence", "business_key": "autointelligence",
       "voice": "diagnostic", "themes_note": "dealer value",
       "platforms": ["linkedin", "x", "facebook", "instagram"]}
WEEK = "2027-01-04"   # the week the Sun Jan 3 batch is written for


def _batch(n, hook="self_test"):
    return {"posts": [
        {"key": f"p{i}", "theme": f"t{i}", "hook_type": hook, "image_prompt": "scene",
         "platforms": {"linkedin": f"LI {i}", "x": f"X {i}", "facebook": f"FB {i}",
                       "instagram": f"IG {i}"}} for i in range(1, n + 1)]}


def _generate(batch, count, cfg=AVI):
    spy = mock.MagicMock(return_value=batch)
    with mock.patch.object(G, "llm_json", spy):
        posts = G.generate_posts(cfg, WEEK, count)
    return posts, spy.call_args.args[0], spy.call_args.args[1]


# --------------------------------------------------------------------------- prompt
def test_prompt_has_hook_rules_types_and_picture_interrupt_in_order():
    prompt = G._system_prompt(AVI, AVI["platforms"])
    assert G.HOOK_RULES in prompt and G.HOOK_TYPES_BLOCK in prompt
    assert G.PICTURE_INTERRUPT in prompt and G.PICTURE_INTERRUPT in G.PICTURE_RULES
    for name, desc in G.HOOK_TYPES.items():
        assert f"- {name}: {desc}" in prompt
    assert len(G.HOOK_TYPES) == 8
    # After the HARD GUARDRAILS block, before the PICTURE RULES.
    assert (prompt.index("HARD GUARDRAILS") < prompt.index("HOOK RULES (")
            < prompt.index("HOOK_TYPES (tag") < prompt.index("PICTURE RULES for"))
    assert '"hook_type": "one of HOOK_TYPES"' in prompt
    assert "Date sense: each post is given its own post date." in prompt


def test_no_em_dash_in_any_new_prompt_text():
    for text in (G.HOOK_RULES, G.HOOK_TYPES_BLOCK, G.PICTURE_INTERRUPT):
        assert "\u2014" not in text and "\u2013" not in text


def test_hook_note_injected_only_when_set_right_after_editorial_focus():
    plain = G._system_prompt(AVI, AVI["platforms"])
    assert "Hook note:" not in plain
    noted = G._system_prompt({**AVI, "hook_note": "Use self_test."}, AVI["platforms"])
    assert "Editorial focus: dealer value. Hook note: Use self_test. " in noted
    # Nothing else moves: the noted prompt is the plain one plus that one sentence.
    assert noted.replace("Hook note: Use self_test. ", "") == plain


def test_shipped_hook_notes_are_on_the_three_brands_only():
    brands = yaml.safe_load(open(E._CFG_PATH, encoding="utf-8"))["brands"]
    have = sorted(k for k, v in brands.items() if v.get("hook_note"))
    assert have == ["ai_phone_guy", "automotive_intelligence", "worship_digital"]
    for key in have:
        prompt = G._system_prompt(brands[key], brands[key]["platforms"])
        assert "Hook note: " + brands[key]["hook_note"] in prompt


# --------------------------------------------------------------------------- dates
def test_user_message_lists_each_posts_own_date_daily_week():
    _, _, user = _generate(_batch(7), 7)
    assert ("p1 posts Mon Jan 4, 2027; p2 posts Tue Jan 5, 2027; p3 posts Wed Jan 6, 2027; "
            "p4 posts Thu Jan 7, 2027; p5 posts Fri Jan 8, 2027; p6 posts Sat Jan 9, 2027; "
            "p7 posts Sun Jan 10, 2027") in user


def test_user_message_dates_for_a_three_post_brand_follow_the_grid():
    _, _, user = _generate(_batch(3), 3)
    assert "p1 posts Tue Jan 5, 2027; p2 posts Thu Jan 7, 2027; p3 posts Sat Jan 9, 2027" in user


def test_each_post_is_scheduled_on_the_date_the_writer_was_told():
    accounts = {"twitter": "a_x", "linkedin": "a_li", "facebook": "a_fb", "instagram": "a_ig"}
    for count in (7, 3):
        posts, _, user = _generate(_batch(count), count)
        told = G.post_dates(WEEK, count)
        jobs, skips = P.build_jobs(AVI, posts, WEEK, accounts, {}, STAGGER, "cid")
        assert not skips
        for job in jobs:
            key = job["content"].split()[-1]
            assert job["scheduled_for"].split("T")[0] == told[f"p{key}"].isoformat()
            assert G._day_label(told[f"p{key}"]) in user


def test_a_dropped_post_does_not_shift_the_others_off_their_dates():
    """Before: dropping p3 re-spread the rest, so p4 (written for Thursday) went out
    Wednesday. Now every post keeps its own date; the dropped day stays empty."""
    posts, _, _ = _generate(_batch(7), 7)
    kept = [p for p in posts if p["key"] != "p3"]
    accounts = {"linkedin": "a_li"}
    jobs, _ = P.build_jobs({**AVI, "platforms": ["linkedin"]}, kept, WEEK, accounts, {},
                           STAGGER, "cid")
    days = {j["content"]: j["scheduled_for"].split("T")[0] for j in jobs}
    assert days["LI 4"] == "2027-01-07" and days["LI 7"] == "2027-01-10"
    assert "2027-01-06" not in days.values()
    items, _ = P.build_export_items(AVI, kept, WEEK, STAGGER)
    assert {i["when"].split()[0] for i in items if i["key"] == "p4"} == {"2027-01-07"}


def test_posts_without_a_post_date_keep_the_old_positional_spread():
    posts = [{"key": f"p{i}", "platforms": {"linkedin": f"LI {i}"}} for i in range(1, 4)]
    jobs, _ = P.build_jobs({**AVI, "platforms": ["linkedin"]}, posts, WEEK,
                           {"linkedin": "a"}, {}, STAGGER, "cid")
    assert [j["scheduled_for"][:10] for j in jobs] == ["2027-01-05", "2027-01-07", "2027-01-09"]


def test_a_key_that_was_not_handed_out_is_skipped_not_guessed():
    batch = _batch(2)
    batch["posts"].append({**batch["posts"][0], "key": "p9"})
    batch["posts"].append({**batch["posts"][1]})          # a repeat of p2
    posts, _, _ = _generate(batch, 2)
    assert [p["key"] for p in posts] == ["p1", "p2"]


# --------------------------------------------------------------------------- hook_type
def test_hook_type_kept_when_valid_untagged_when_unknown_or_missing():
    batch = _batch(3)
    batch["posts"][0]["hook_type"] = " Odd_Object "
    batch["posts"][1]["hook_type"] = "proof_first"       # rejected by Iris: not a type
    del batch["posts"][2]["hook_type"]
    posts, _, _ = _generate(batch, 3)
    assert [p["hook_type"] for p in posts] == ["odd_object", "untagged", "untagged"]
    assert len(posts) == 3                                 # never dropped for it


def _produced(hook):
    posts = [{"key": "p1", "theme": "t", "image_prompt": "s", "hook_type": hook,
              "post_date": "2027-01-04",
              "platforms": {"linkedin": "LI", "x": "X", "facebook": "FB", "instagram": "IG"}}]
    return {"kept": posts, "media_bytes": {"p1": b"PNG"}, "dropped": [], "stamps": []}


def test_hook_type_is_carried_onto_every_zernio_packet(gate_fakes):
    profiles = [{"name": "Automotive Intelligence", "_id": "prof_avi"}]
    accts = [{"platform": p, "_id": f"a_{p}", "profileId": "prof_avi"}
             for p in ("twitter", "linkedin", "facebook", "instagram")]
    load = lambda jobs, commit=False: {"ok": True, "results": [
        {"action": "dry-run"} for _ in jobs]}
    with ExitStack() as s:
        s.enter_context(mock.patch.object(E, "run_social_load", load))
        r = E.schedule_brand({**AVI, "brand_key": "automotive_intelligence",
                              "zernio_profile": "Automotive Intelligence"},
                             _produced("micro_story"), WEEK, profiles, accts, "cid", True)
    assert r["drafted"] == 4
    for path in r["packets"]:
        li = st.load_item(path)
        assert li.packet["hook_type"] == "micro_story"
        assert li.packet["zernio"]["body"]["scheduledFor"].startswith("2027-01-04T")
        assert "hook_type" not in li.packet["zernio"]["body"]
        assert GR.unread_fields(li) == []


def test_hook_type_is_carried_onto_export_packets(gate_fakes):
    cfg = {**AVI, "brand_key": "automotive_intelligence", "social_mode": "export"}
    r = E.schedule_brand(cfg, _produced(None), WEEK, [], [], "cid", True)
    assert r["drafted"] == 4
    for path in r["packets"]:
        li = st.load_item(path)
        assert li.packet["hook_type"] == "untagged"
        assert "hook_type" not in li.packet["export"]
        assert GR.unread_fields(li) == []


# --------------------------------------------------------------------------- fingerprint
_BODY = {"content": "A lead form lands at 9:12 on a Friday night.",
         "platforms": [{"platform": "linkedin", "accountId": "a_linkedin"}],
         "scheduledFor": "2027-01-04T07:45:00", "timezone": "America/Chicago"}
_ZPACKET = {"item_id": "avi-2027-01-04-p1-linkedin", "road": "zernio",
            "brand": "automotive_intelligence", "week": "2027-01-04",
            "brand_display": "Automotive Intelligence",
            "zernio": {"profile_id": "prof_avi", "body": _BODY}}
_EPACKET = {"item_id": "wd-2027-01-04-p2-facebook", "road": "export",
            "brand": "worship_digital", "week": "2027-01-04",
            "export": {"pack": "week-of-2027-01-04", "platform": "facebook",
                       "text": "Boosting the post with the most likes is a guess, not a plan.",
                       "first_comment": None, "when": "2027-01-07 09:00 CT"}}
_IMG = {"i.png": b"png-bytes"}


def test_fingerprint_of_an_existing_packet_is_unchanged_by_hook_type():
    # Values worked out on the base branch (before hook_type existed).
    zfp = "fb2ead697f870244c4f08b4b567e5dfcf05e7d4f629f8ae35b9504080d1ab8db"
    efp = "b1e535783ff03f790cb5a00f1b4d72ef234c1ca066243b702b57427a88c7bddf"
    assert st.packet_fingerprint(_ZPACKET, _IMG) == zfp
    assert st.packet_fingerprint(_EPACKET, _IMG) == efp
    for hook in ("self_test", "untagged"):
        assert st.packet_fingerprint({**_ZPACKET, "hook_type": hook}, _IMG) == zfp
        assert st.packet_fingerprint({**_EPACKET, "hook_type": hook}, _IMG) == efp


def test_written_packet_fingerprint_matches_with_hook_type(gate_fakes):
    path = st.write_packet({**_ZPACKET, "hook_type": "micro_story"}, _IMG)
    assert st.load_item(path).fingerprint == st.packet_fingerprint(_ZPACKET, _IMG)


# --------------------------------------------------------------------------- later passes
# The scrutineer, conversion and rule-fix passes run after the writer. They now see each
# post's date and hook, and are told to keep both.
def _dated_posts(text="A lead form lands at 9:12 on a Friday night."):
    return [{"key": "p1", "theme": "t", "hook_type": "odd_object", "post_date": "2027-01-04",
             "platforms": {"linkedin": text, "x": "Fine words."}}]


def _spy(reply):
    calls = []

    def fake(system, user, **kw):
        calls.append((system, user))
        return reply
    return calls, fake


def _sent(user):
    import json
    return json.loads(user[user.index("\n\n") + 2:])


def test_keep_hook_and_date_rule_text():
    rule = SG.KEEP_HOOK_AND_DATE
    assert SG.POST_DATE_RULE in rule
    for words in ("post_date", "day, date, holiday or season", "first line", "hook_type",
                  "same hook_type", "alarm words, ALL CAPS, shock, danger or fear"):
        assert words in rule
    assert "\u2014" not in rule and "\u2013" not in rule


def test_scrutineer_and_conversion_send_date_and_hook_and_the_rule():
    for review in (SG.scrutineer_review, SG.conversion_review):
        calls, fake = _spy({"posts": {}, "notes": []})
        with mock.patch.object(SG, "llm_json", fake):
            out = review(_dated_posts(), AVI)
        assert len(calls) == 1
        system, user = calls[0]
        assert SG.KEEP_HOOK_AND_DATE in system
        sent = _sent(user)
        assert sent == [{"key": "p1", "platforms": _dated_posts()[0]["platforms"],
                         "post_date": "2027-01-04", "hook_type": "odd_object"}]
        assert out["posts"][0]["hook_type"] == "odd_object"
        assert out["posts"][0]["post_date"] == "2027-01-04"


def test_conversion_asks_for_the_stake_without_fear():
    calls, fake = _spy({"posts": {}, "notes": []})
    with mock.patch.object(SG, "llm_json", fake):
        SG.conversion_review(_dated_posts(), AVI)
    system = calls[0][0]
    assert "loss-framed" not in system and "the stake for the reader stated plainly" in system


def test_old_posts_without_date_or_hook_send_what_they_sent_before():
    posts = [{"key": "p1", "platforms": {"x": "weak"}}]
    calls, fake = _spy({"posts": {"p1": {"x": "strong"}}, "notes": []})
    with mock.patch.object(SG, "llm_json", fake):
        out = SG.scrutineer_review(posts, AVI)
    assert _sent(calls[0][1]) == [{"key": "p1", "platforms": {"x": "weak"}}]
    assert out["posts"][0]["platforms"]["x"] == "strong"


def _avi_rules():
    brands = yaml.safe_load(open(E._CFG_PATH, encoding="utf-8"))["brands"]
    return {**brands["automotive_intelligence"], "brand_key": "automotive_intelligence"}


def test_rule_fix_sends_date_and_hook_and_the_rule():
    calls, fake = _spy({"posts": {"p1": {"linkedin": "Close more."}}})
    with mock.patch.object(SG, "llm_json", fake):
        out = SG.fix_against_rules(_dated_posts("Close 37% more."), _avi_rules())
    assert len(calls) == 1 and out["dropped"] == []
    system, user = calls[0]
    assert SG.KEEP_HOOK_AND_DATE in system and SG.POST_DATE_RULE in system
    sent = _sent(user)
    assert sent[0]["post_date"] == "2027-01-04" and sent[0]["hook_type"] == "odd_object"
    assert "37%" in sent[0]["platforms"]["linkedin"]["text"]


def test_rule_fix_without_date_or_hook_sends_the_old_shape():
    calls, fake = _spy({"posts": {"p1": {"linkedin": "Close more."}}})
    posts = [{"key": "p1", "platforms": {"linkedin": "Close 37% more."}}]
    with mock.patch.object(SG, "llm_json", fake):
        SG.fix_against_rules(posts, _avi_rules())
    assert set(_sent(calls[0][1])[0]) == {"key", "platforms"}
