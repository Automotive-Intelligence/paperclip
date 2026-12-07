"""Render one take end-to-end: transcribe -> cut -> [finish] -> contact sheet. No scheduling.

A finish (edit.json "finish") is a named treatment applied after the cut by its ONE
canonical script in paperclip/scripts (tools/media_worker/edit_spec.FINISHES).
Eyeglass (Michael, 2026-12-06): the cut runs with --no-captions, the cut master is
re-transcribed so captions sit in master time, the whisper check compares the audio
to edit["script"] when given (a FAIL raises: nothing is staged), then the Eyeglass
burn. edit["skip_cut"] = true finishes an already-assembled base (a Sadie clip)."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess

from tools.media_worker.transcribe import transcribe
from tools.media_worker.edit_spec import build_cut_argv, build_finish_argv, finish_of

FINISH_SCRIPT = "/app/scripts/finish_eyeglass.py"


class WhisperCheckFailed(RuntimeError):
    pass


def render_one(edit: dict, take: str, model: str, out_dir: str,
               cut_script: str, sheet_script: str,
               finish_script: str = FINISH_SCRIPT) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    stem = pathlib.Path(take).stem
    master = os.path.join(out_dir, f"{stem}.mp4")
    finish = finish_of(edit)
    words = None
    if edit.get("skip_cut"):
        if not finish:
            raise ValueError("skip_cut needs a finish (nothing else to do to the take)")
        base = take
    else:
        words = transcribe(take, model, out_dir)
        base = os.path.join(out_dir, f"{stem}.cut.mp4") if finish else master
        subprocess.run(build_cut_argv(edit, take, words, base, script=cut_script), check=True)

    verify = None
    if finish == "eyeglass":
        fdir = os.path.join(out_dir, "finish")
        os.makedirs(fdir, exist_ok=True)
        fwords = transcribe(base, model, fdir)         # word timings in MASTER time
        words = words or fwords
        if edit.get("script"):
            script_txt = os.path.join(fdir, f"{stem}.script.txt")
            pathlib.Path(script_txt).write_text(edit["script"])
            report = os.path.join(fdir, f"{stem}.verify.json")
            r = subprocess.run(["python3", finish_script, "verify", base, script_txt,
                                "--model", model, "--json", report],
                               capture_output=True, text=True)
            print(r.stdout.strip(), flush=True)
            if r.returncode != 0:
                raise WhisperCheckFailed(f"whisper check FAIL for {stem}: {r.stdout.strip()[:600]}")
            verify = "PASS"
        else:
            verify = "UNVERIFIED (no script in edit.json)"
        beats = None
        if edit.get("beats"):
            beats = os.path.join(fdir, f"{stem}.beats.json")
            pathlib.Path(beats).write_text(json.dumps(edit["beats"]))
        r = subprocess.run(build_finish_argv(edit, base, fwords, master,
                                             script=finish_script, beats=beats),
                           capture_output=True, text=True, check=True)
        print(r.stdout.strip(), flush=True)

    sheet = os.path.join(out_dir, f"{stem}.review.png")
    subprocess.run(["python3", sheet_script, master, sheet], check=True)
    return {"master": master, "sheet": sheet, "words": words, "finish": finish, "verify": verify}
