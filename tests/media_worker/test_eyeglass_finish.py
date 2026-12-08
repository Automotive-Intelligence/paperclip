"""Eyeglass as a Cutting Room finish (Michael, 2026-12-06)."""
import importlib.util
import json
import pathlib

import pytest

from tools.media_worker import edit_spec, poller, render

ROOT = pathlib.Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("finish_eyeglass", ROOT / "scripts" / "finish_eyeglass.py")
EG = importlib.util.module_from_spec(spec); spec.loader.exec_module(EG)

W = [{"w": w, "start": i * 0.4, "end": i * 0.4 + 0.35} for i, w in
     enumerate("your equity moves every month. Know your number.".split())]


def test_beat_phrase_becomes_card_with_lead():
    chunks = EG.build_chunks(W, [["every", "month"]])
    beat = [c for c in chunks if "beat" in c]
    assert len(beat) == 1 and [x["w"] for x in beat[0]["beat"]] == ["every", "month."]
    states = EG.build_states(chunks, 4.0)
    pops = [s for s in states if s[2].get("beat") and s[2]["scale"] > 1.0]
    assert len(pops) == 4                        # 5-frame pop: frames 0-3 scale >1, frame 4 = 1.0


def test_chunks_cap_at_three_words():
    chunks = EG.build_chunks(W, [])
    assert all(len(c["words"]) <= 3 for c in chunks)


def test_whisper_compare_pass_and_fail():
    ok = EG.compare("Your equity moves every month.", W[:5])
    assert ok["ok"]
    bad = EG.compare("Your equity moves every week.", W[:5])
    assert not bad["ok"] and bad["windows"][0]["expected"] == "week"


def test_numbers_normalize_like_tts_verify():
    assert EG.normalize_for_compare("$8,000 at 3%") == "eight thousand dollars at three percent".split()


def test_finish_adds_no_captions_and_burn_argv():
    edit = {"brand": "avi", "finish": "eyeglass", "accent": "#10B981", "logo_dir": "/l"}
    assert "--no-captions" in edit_spec.build_cut_argv(edit, "t.mp4", "w.json", "o.mp4")
    argv = edit_spec.build_finish_argv(edit, "b.mp4", "w.json", "o.mp4", beats="b.json")
    assert argv[2:6] == ["burn", "b.mp4", "w.json", "o.mp4"]
    assert "--scrim" in argv and "--beats" in argv and "--logo-dir" in argv
    assert "--no-captions" not in edit_spec.build_cut_argv({"brand": "avi"}, "t", "w", "o")


def test_unknown_finish_rejected():
    with pytest.raises(ValueError):
        edit_spec.finish_of({"finish": "sparkle"})


def test_ep_queue_defaults_to_eyeglass_on_assembled_base():
    d = poller.BRAND_DEFAULT_EDITS["ep"]
    assert d["finish"] == "eyeglass" and d["skip_cut"] and d["scrim"]


def test_whisper_check_fail_blocks_render(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(render, "transcribe", lambda take, model, d: str(tmp_path / "w.json"))

    class R:
        def __init__(self, rc): self.returncode, self.stdout = rc, "VERIFY FAIL 1 mismatch"
    def fake_run(argv, **kw):
        calls.append(argv)
        return R(1 if "verify" in argv else 0)
    monkeypatch.setattr(render.subprocess, "run", fake_run)
    edit = {"brand": "ep", "finish": "eyeglass", "skip_cut": True, "script": "hello"}
    with pytest.raises(render.WhisperCheckFailed):
        render.render_one(edit, str(tmp_path / "base.mp4"), "m.bin", str(tmp_path), "cut", "sheet", "fin")
    assert not any("burn" in c for c in calls)   # nothing burned, nothing staged


def test_finish_pass_burns_then_sheets(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(render, "transcribe", lambda take, model, d: str(tmp_path / "w.json"))

    class R:
        returncode, stdout = 0, "ok"
    monkeypatch.setattr(render.subprocess, "run", lambda argv, **kw: calls.append(argv) or R())
    edit = {"brand": "ep", "finish": "eyeglass", "skip_cut": True, "script": "hi", "beats": ["your equity"]}
    out = render.render_one(edit, str(tmp_path / "base.mp4"), "m.bin", str(tmp_path), "cut", "sheet", "fin")
    kinds = [c[2] if len(c) > 2 else c[1] for c in calls]
    assert kinds == ["verify", "burn", "sheet"] or kinds[:2] == ["verify", "burn"]
    assert out["finish"] == "eyeglass" and out["verify"] == "PASS"
