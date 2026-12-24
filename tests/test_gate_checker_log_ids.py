"""The checker's log names WHICH posts are live without proof or pulled back.

The `[gate-checker] {...}` summary line counts lists only. A count can stay the
same while the posts behind it change (one ages out of the lookback as another
comes in), so a second line carries the Zernio post ids. Ids only, at most 20
per list. The summary line itself is unchanged; other checks parse it.
"""
from __future__ import annotations

import ast
import logging

import pytest

from services import social_gate_checker as C
from tests import social_gate_helpers as H

LOGGER = "services.social_gate_checker"


@pytest.fixture
def key(monkeypatch):
    k = H.SoftKey()
    k.pin(monkeypatch)
    H.clock(monkeypatch)
    return k


@pytest.fixture
def zernio(monkeypatch):
    return H.install_zernio(monkeypatch)


@pytest.fixture
def brief(monkeypatch):
    lines = []
    monkeypatch.setattr("services.brief_items.add",
                        lambda kind, title, **kw: lines.append((kind, title)) or True)
    return lines


def _live(zernio, pid, content="Went out."):
    zernio.posts[pid] = {"_id": pid, "status": "published", "content": content,
                         "platforms": [{"platform": "linkedin", "accountId": {"_id": "acct1"}}],
                         "scheduledFor": "2027-01-04T14:00:00Z", "mediaItems": []}


def _scheduled(zernio, pid):
    zernio.posts[pid] = {"_id": pid, "status": "scheduled", "content": "Not approved.",
                         "platforms": [{"platform": "x", "accountId": {"_id": "acct1"}}],
                         "scheduledFor": "2027-01-05T15:00:00Z", "mediaItems": []}


def _checker_lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == LOGGER and r.levelno == logging.INFO
            and r.getMessage().startswith("[gate-checker] ")]


def _summary(caplog):
    got = [m for m in _checker_lines(caplog) if m.startswith("[gate-checker] {")]
    assert len(got) == 1
    return ast.literal_eval(got[0][len("[gate-checker] "):])


def _ids_lines(caplog):
    return [m for m in _checker_lines(caplog) if m.startswith("[gate-checker] ids ")]


def test_live_unproven_and_pulled_back_ids_are_logged(gate_fakes, zernio, key, brief, caplog):
    _live(zernio, "live1")
    _live(zernio, "live2", content="Also went out.")
    _scheduled(zernio, "sched1")
    caplog.set_level(logging.INFO, logger=LOGGER)
    r = C.run_checker(H.NOW)
    assert sorted(r["live_unproven"]) == ["live1", "live2"]
    assert [p["post_id"] for p in r["pulled_back"]] == ["sched1"]
    lines = _ids_lines(caplog)
    assert len(lines) == 1
    fields = dict(part.split("=", 1) for part in lines[0][len("[gate-checker] ids "):].split(" "))
    assert sorted(fields["live_unproven"].split(",")) == ["live1", "live2"]
    assert fields["pulled_back"] == "sched1"
    # Ids only: nothing from the post body, no account or profile.
    assert "Went out" not in lines[0] and "acct1" not in lines[0] and "prof1" not in lines[0]


def test_no_ids_line_when_nothing_is_unproven(gate_fakes, zernio, key, brief, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    r = C.run_checker(H.NOW)
    assert r["live_unproven"] == [] and r["pulled_back"] == []
    assert _ids_lines(caplog) == []
    assert len(_checker_lines(caplog)) == 1          # the summary line only


def test_the_summary_line_is_unchanged(gate_fakes, zernio, key, brief, caplog):
    _live(zernio, "live1")
    _scheduled(zernio, "sched1")
    caplog.set_level(logging.INFO, logger=LOGGER)
    r = C.run_checker(H.NOW)
    s = _summary(caplog)
    assert list(s) == ["ok", "profiles_read", "posts_checked", "pulled_back",
                       "live_unproven", "failures", "incomplete"]
    assert s == {k: (len(v) if isinstance(v, list) else v) for k, v in r.items()}
    assert s["live_unproven"] == 1 and s["pulled_back"] == 1
    lines = _checker_lines(caplog)
    assert lines[0].startswith("[gate-checker] {")    # summary first, ids line after it
    assert lines[1].startswith("[gate-checker] ids ")


def test_each_id_list_is_capped_at_20(gate_fakes, zernio, key, brief, caplog):
    for i in range(23):
        _live(zernio, f"live{i:02d}")
    caplog.set_level(logging.INFO, logger=LOGGER)
    r = C.run_checker(H.NOW)
    assert len(r["live_unproven"]) == 23              # the return value is not capped
    lines = _ids_lines(caplog)
    assert len(lines) == 1
    body = lines[0][len("[gate-checker] ids "):]
    live_part, pulled_part = body.split(" pulled_back=")
    assert pulled_part == ""
    assert live_part.startswith("live_unproven=") and live_part.endswith(" +3 more")
    shown = live_part[len("live_unproven="):-len(" +3 more")].split(",")
    assert shown == r["live_unproven"][:20]
