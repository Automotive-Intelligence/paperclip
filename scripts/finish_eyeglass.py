#!/usr/bin/env python3
"""scripts/finish_eyeglass.py -- the EYEGLASS finish, canonical (single source).

Eyeglass is a finishing treatment, not an engine (Michael, 2026-12-06). It lives
here, in the Cutting Room's canonical pipeline (paperclip/scripts), and the media
worker applies it when an edit.json says  "finish": "eyeglass". Ported from
equity-pulse brand/eyeglass.mjs (commit 5c427d1, the Dec 2 locked Equity Pulse
standard) to Python + PIL + ffmpeg so it runs headless on the worker with no
browser. Same look: Inter Tight 800, white 2-3 word chunks with the spoken word
in the accent colour, beat phrases as big accent caps cards with a 5-frame pop,
optional navy scrim (Framing B), the animated logo top-center.

  burn:    finish_eyeglass.py burn <base.mp4> <words.json> <out.mp4>
               [--beats beats.json] [--scrim] [--accent #10B981]
               [--logo-dir DIR] [--cap-top 1230] [--cap-size 74] [--beat-size 124]
  verify:  finish_eyeglass.py verify <media> <script.txt> --model ggml-small.en.bin
               [--json report.json]      exit 1 on any mismatch (a FAIL blocks)

words.json: whisper-cli -oj output ({"transcription": [...]}) or [{"w","start","end"}].
The whisper check is the port of brand/tts-verify.mjs: transcribe, normalise both
sides, align word by word (Levenshtein), report every mismatch window.
Stage-and-flag only: nothing here schedules or publishes.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional, Tuple

HOME = pathlib.Path(os.path.expanduser("~"))
FONT = HOME / "avo-telemetry" / "assets" / "fonts" / "InterTight.ttf"
EP_LOGO_DIR = HOME / "Downloads" / "Equity Pulse" / "Brand Kit" / "logo" / "animated"
W, H, FPS = 1080, 1920, 24
WHITE = (244, 247, 252)          # #F4F7FC
NAVY = (6, 13, 27)               # #060D1B
LOGO_X, LOGO_Y = 189, 150


# ------------------------------------------------------------------ words
def load_words(path: str) -> List[Dict]:
    j = json.loads(pathlib.Path(path).read_text())
    if isinstance(j, dict) and "transcription" in j:
        out = [{"w": s["text"].strip(), "start": s["offsets"]["from"] / 1000.0,
                "end": s["offsets"]["to"] / 1000.0} for s in j["transcription"]]
    else:
        out = [{"w": str(x["w"]).strip(), "start": float(x.get("start", x.get("s"))),
                "end": float(x.get("end", x.get("e")))} for x in j]
    return [x for x in out if x["w"]]


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9$']", "", s.lower())


def hex_rgb(h: str) -> Tuple[int, int, int]:
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


# ------------------------------------------------------------------ timeline
def build_chunks(words: List[Dict], beats: List[List[str]]) -> List[Dict]:
    """Same chunking as eyeglass.mjs: up to 3 words, break on punctuation or a
    >0.45s pause; a beat phrase closes its chunk and becomes {lead, beat}."""
    chunks: List[Dict] = []
    cur: List[Dict] = []
    i = 0
    while i < len(words):
        hit = next((b for b in beats if all(i + k < len(words) and norm(words[i + k]["w"]) == w
                                            for k, w in enumerate(b))), None)
        if hit:
            beat = words[i:i + len(hit)]
            if len(cur) > 2:
                chunks.append({"words": cur}); cur = []
            prev = chunks[-1] if chunks else None
            if (len(cur) <= 1 and prev and prev.get("words") and len(prev["words"]) == 3
                    and re.match(r"^(with|of|for|in|on|to)$", prev["words"][2]["w"], re.I)):
                cur.insert(0, prev["words"].pop())
            chunks.append({"lead": cur, "beat": beat}); cur = []
            i += len(hit)
            continue
        x = words[i]; cur.append(x)
        nxt = words[i + 1] if i + 1 < len(words) else None
        if len(cur) == 3 or re.search(r"[.,?!:;]$", x["w"]) or not nxt or nxt["start"] - x["end"] > 0.45:
            chunks.append({"words": cur}); cur = []
        i += 1
    if cur:
        chunks.append({"words": cur})
    return chunks


def build_states(chunks: List[Dict], dur: float) -> List[Tuple[float, float, Dict]]:
    """[(start, end, state)]; state = {} blank | {"chunk": [...], "active": i} |
    {"lead": [...], "beat": "TEXT", "scale": s, "opacity": o}."""
    def start_of(c):
        return (c["words"][0] if "words" in c else (c["lead"][0] if c["lead"] else c["beat"][0]))["start"]

    def last_of(c):
        return (c["words"][-1] if "words" in c else c["beat"][-1])["end"]

    states: List[Tuple[float, float, Dict]] = []
    t = 0.0
    for ci, c in enumerate(chunks):
        c_start = start_of(c)
        c_end = min(start_of(chunks[ci + 1]) if ci + 1 < len(chunks) else dur, last_of(c) + 0.7)
        if c_start > t + 0.01:
            states.append((t, c_start, {}))
        if "words" in c:
            ws = c["words"]
            for wi, x in enumerate(ws):
                s = c_start if wi == 0 else x["start"]
                e = c_end if wi == len(ws) - 1 else ws[wi + 1]["start"]
                states.append((s, e, {"chunk": [y["w"] for y in ws], "active": wi}))
        else:
            lead = [y["w"] for y in c["lead"]]
            b_start = c["beat"][0]["start"]
            big = " ".join(y["w"] for y in c["beat"]).upper()
            if lead and b_start > c_start + 0.02:
                states.append((c_start, b_start, {"lead": lead}))
            for k in range(5):  # pop: scale 1.24 -> 1, opacity .55 -> 1 over 5 frames
                u = k / 4
                states.append((b_start + k / FPS, b_start + (k + 1) / FPS,
                               {"lead": lead, "beat": big, "scale": 1 + 0.24 * (1 - u) ** 2,
                                "opacity": 0.55 + 0.45 * u}))
            states.append((b_start + 5 / FPS, c_end, {"lead": lead, "beat": big, "scale": 1.0, "opacity": 1.0}))
        t = c_end
    if t < dur:
        states.append((t, dur, {}))
    return states


# ------------------------------------------------------------------ drawing
def _font(size: int):
    from PIL import ImageFont
    f = ImageFont.truetype(str(FONT), size)
    try:
        f.set_variation_by_name("ExtraBold")      # weight 800
    except Exception:
        pass
    return f


def _wrap(words: List[str], font, max_w: int, draw) -> List[List[int]]:
    rows, cur = [], []
    for i, w in enumerate(words):
        trial = cur + [i]
        if cur and draw.textlength(" ".join(words[j] for j in trial), font=font) > max_w:
            rows.append(cur); cur = [i]
        else:
            cur = trial
    if cur:
        rows.append(cur)
    return rows


def _shadowed(layer_fn, glow: Optional[Tuple[int, int, int]] = None):
    """Text layer over a soft navy drop shadow (0 4px 18px) and a tight 3px edge,
    matching the CSS text-shadow of eyeglass.mjs."""
    from PIL import Image, ImageFilter
    base = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    soft = layer_fn(NAVY + (217,), dy=4).filter(ImageFilter.GaussianBlur(9))
    edge = layer_fn(NAVY + (230,), dy=0).filter(ImageFilter.GaussianBlur(1.5))
    base = Image.alpha_composite(base, soft)
    if glow:
        base = Image.alpha_composite(base, layer_fn(glow + (90,), dy=0).filter(ImageFilter.GaussianBlur(14)))
    base = Image.alpha_composite(base, edge)
    return Image.alpha_composite(base, layer_fn(None, dy=0))


def render_state(state: Dict, accent: Tuple[int, int, int], scrim: bool,
                 cap_top: int, cap_size: int, beat_size: int):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    if scrim:  # navy gradient over the bottom 760px: 0 -> .55 at 38% -> .86
        g = Image.new("RGBA", (W, 760), (0, 0, 0, 0))
        gd = ImageDraw.Draw(g)
        for y in range(760):
            p = y / 759
            a = 0.55 * (p / 0.38) if p < 0.38 else 0.55 + (0.86 - 0.55) * (p - 0.38) / 0.62
            gd.line([(0, y), (W, y)], fill=NAVY + (int(255 * a),))
        img.paste(g, (0, H - 760), g)
    if not state:
        return img
    max_w = W - 140
    probe = ImageDraw.Draw(img)
    y = cap_top

    def text_rows(words: List[str], font, active: Optional[int], top: int, color_all=None):
        rows = _wrap(words, font, max_w, probe)
        line_h = int(font.size * 1.1)

        def layer(fill, dy):
            L = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            d = ImageDraw.Draw(L)
            yy = top
            for row in rows:
                line = " ".join(words[j] for j in row)
                x = (W - d.textlength(line, font=font)) / 2
                for j in row:
                    col = fill or (color_all or (accent if j == active else WHITE)) + (255,)
                    d.text((x, yy + dy), words[j], font=font, fill=col)
                    x += d.textlength(words[j] + " ", font=font)
                yy += line_h
            return L
        return layer, top + line_h * len(rows)

    if "chunk" in state:
        layer, _ = text_rows(state["chunk"], _font(cap_size), state["active"], y)
        return Image.alpha_composite(img, _shadowed(layer))
    if state.get("lead"):
        layer, y = text_rows(state["lead"], _font(round(cap_size * 0.82)), None, y)
        img = Image.alpha_composite(img, _shadowed(layer))
        y += 6
    if state.get("beat"):
        bf = _font(beat_size)
        layer, bottom = text_rows(state["beat"].split(), bf, None, y, color_all=accent)
        card = _shadowed(layer, glow=accent)
        sc, op = state.get("scale", 1.0), state.get("opacity", 1.0)
        if abs(sc - 1.0) > 1e-3:
            box = (0, y, W, bottom)
            region = card.crop(box)
            nw, nh = int(region.width * sc), int(region.height * sc)
            region = region.resize((nw, nh))
            card = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            cx, cy = W // 2, (y + bottom) // 2
            card.paste(region, (cx - nw // 2, cy - nh // 2), region)
        if op < 1.0:
            a = card.getchannel("A").point(lambda v: int(v * op))
            card.putalpha(a)
        img = Image.alpha_composite(img, card)
    return img


# ------------------------------------------------------------------ burn
def _dur(path: str) -> float:
    return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                 "-of", "csv=p=0", path], capture_output=True, text=True, check=True).stdout)


def burn(video: str, words_path: str, out: str, beats_path: Optional[str] = None,
         scrim: bool = False, accent: str = "#10B981", logo_dir: Optional[str] = None,
         cap_top: int = 1230, cap_size: int = 74, beat_size: int = 124) -> Dict:
    words = load_words(words_path)
    beats = []
    if beats_path and os.path.exists(beats_path):
        beats = [[norm(w) for w in b.split()] for b in json.loads(pathlib.Path(beats_path).read_text())]
    dur = _dur(video)
    chunks = build_chunks(words, beats)
    states = build_states(chunks, dur)
    acc = hex_rgb(accent)
    tmp = tempfile.mkdtemp(prefix="eyeglass-")
    try:
        lines = []
        cache: Dict[str, str] = {}
        for i, (s, e, st) in enumerate(states):
            key = json.dumps(st, sort_keys=True)
            png = cache.get(key)
            if not png:
                png = os.path.join(tmp, f"s{i:05d}.png")
                render_state(st, acc, scrim, cap_top, cap_size, beat_size).save(png)
                cache[key] = png
            lines.append(f"file '{png}'\nduration {max(e - s, 0.001):.4f}")
        lines.append(f"file '{cache[json.dumps(states[-1][2], sort_keys=True)]}'")
        lst = os.path.join(tmp, "list.txt")
        pathlib.Path(lst).write_text("\n".join(lines))
        ld = pathlib.Path(os.path.expanduser(logo_dir)) if logo_dir else None
        intro = ld / "logo-anim-overlay-intro.mov" if ld else None
        loop = ld / "logo-anim-overlay-loop.mov" if ld else None
        has_logo = bool(intro and loop and intro.exists() and loop.exists())
        ins = ["-i", video, "-f", "concat", "-safe", "0", "-i", lst]
        fc = f"[1:v]fps={FPS},format=rgba[c];[0:v][c]overlay=0:0:format=auto:shortest=1"
        if has_logo:
            ins += ["-i", str(intro), "-stream_loop", "-1", "-i", str(loop)]
            fc += (f"[v];[2:v][3:v]concat=n=2:v=1:a=0,format=rgba[l];"
                   f"[v][l]overlay={LOGO_X}:{LOGO_Y}:format=auto:shortest=1")
        fc += ",format=yuv420p"
        subprocess.run(["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", fc,
                        "-c:v", "libx264", "-preset", "medium", "-crf", "17", "-c:a", "copy",
                        "-movflags", "+faststart", out], check=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    beat_times = [f"{' '.join(y['w'] for y in c['beat'])}@{c['beat'][0]['start']:.2f}"
                  for c in chunks if "beat" in c]
    return {"out": out, "duration": round(_dur(out), 2), "source_duration": round(dur, 2),
            "chunks": len(chunks), "states": len(states), "logo": has_logo, "beats": beat_times}


# ------------------------------------------------------------------ whisper check
_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen " \
        "fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def _say(n: int) -> str:
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("" if n % 10 == 0 else " " + _ONES[n % 10])
    if n < 1000:
        return _ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + _say(n % 100))
    if n < 1_000_000:
        return _say(n // 1000) + " thousand" + ("" if n % 1000 == 0 else " " + _say(n % 1000))
    return str(n)


def normalize_for_compare(text: str) -> List[str]:
    """Lowercase word list; digits spelled out ($8,000 -> eight thousand dollars),
    punctuation dropped, so script and transcript compare like for like."""
    t = text.lower().replace("%", " percent")

    def money(m):
        n = int(m.group(1).replace(",", ""))
        return f" {_say(n)} dollars "
    t = re.sub(r"\$(\d[\d,]*)", money, t)
    t = re.sub(r"\d[\d,]*", lambda m: f" {_say(int(m.group(0).replace(',', '')))} ", t)
    t = re.sub(r"[^a-z' ]+", " ", t).replace("'", "")
    return [w for w in t.split() if w]


def compare(script_text: str, hyp: List[Dict]) -> Dict:
    ref = normalize_for_compare(script_text)
    hw = [(w, x["start"], x["end"]) for x in hyp for w in normalize_for_compare(x["w"])]
    n, m = len(ref), len(hw)
    D = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        D[i][0] = i
    for j in range(m + 1):
        D[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            D[i][j] = min(D[i - 1][j] + 1, D[i][j - 1] + 1,
                          D[i - 1][j - 1] + (0 if ref[i - 1] == hw[j - 1][0] else 1))
    ops, i, j = [], n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0 and D[i][j] == D[i - 1][j - 1] + (0 if ref[i - 1] == hw[j - 1][0] else 1):
            ops.append((i - 1, j - 1, ref[i - 1] == hw[j - 1][0])); i -= 1; j -= 1
        elif i > 0 and D[i][j] == D[i - 1][j] + 1:
            ops.append((i - 1, None, False)); i -= 1
        else:
            ops.append((None, j - 1, False)); j -= 1
    ops.reverse()
    windows, cur, last = [], None, (0.0, 0.0)
    for r, h, ok in ops:
        if h is not None:
            last = (hw[h][1], hw[h][2])
        if ok:
            if cur:
                windows.append(cur); cur = None
            continue
        cur = cur or {"expected": [], "heard": [], "s": last[0], "e": last[1]}
        if r is not None:
            cur["expected"].append(ref[r])
        if h is not None:
            cur["heard"].append(hw[h][0]); cur["e"] = hw[h][2]
    if cur:
        windows.append(cur)
    # spacing-only differences ("get equity pulse" vs "getequitypulse") are not mismatches
    real = [w for w in windows if "".join(w["expected"]) != "".join(w["heard"])]
    return {"ok": not real, "words_expected": n, "words_heard": m,
            "windows": [{"expected": " ".join(w["expected"]), "heard": " ".join(w["heard"]),
                         "s": round(w["s"], 2), "e": round(w["e"], 2)} for w in real]}


def whisper_words(media: str, model: str) -> List[Dict]:
    tmp = tempfile.mkdtemp(prefix="eyeglass-verify-")
    try:
        wav = os.path.join(tmp, "a.wav")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", media, "-vn", "-ar", "16000", "-ac", "1", wav],
                       check=True)
        subprocess.run(["whisper-cli", "-m", model, "-f", wav, "-ml", "1", "-sow", "-oj",
                        "-of", os.path.join(tmp, "out"), "-np", "-l", "en"],
                       check=True, stdout=subprocess.DEVNULL)
        return load_words(os.path.join(tmp, "out.json"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="mode", required=True)
    b = sub.add_parser("burn")
    b.add_argument("video"); b.add_argument("words"); b.add_argument("out")
    b.add_argument("--beats"); b.add_argument("--scrim", action="store_true")
    b.add_argument("--accent", default="#10B981"); b.add_argument("--logo-dir")
    b.add_argument("--cap-top", type=int, default=1230)
    b.add_argument("--cap-size", type=int, default=74)
    b.add_argument("--beat-size", type=int, default=124)
    v = sub.add_parser("verify")
    v.add_argument("media"); v.add_argument("script"); v.add_argument("--model", required=True)
    v.add_argument("--json")
    a = ap.parse_args(argv)
    if a.mode == "burn":
        r = burn(a.video, a.words, a.out, a.beats, a.scrim, a.accent, a.logo_dir,
                 a.cap_top, a.cap_size, a.beat_size)
        print(f"EYEGLASS ok {r['out']} {r['duration']}s (source {r['source_duration']}s), "
              f"{r['chunks']} chunks, {r['states']} states, logo={r['logo']}, beats: {', '.join(r['beats'])}")
        return 0
    rep = compare(pathlib.Path(a.script).read_text(), whisper_words(a.media, a.model))
    if a.json:
        pathlib.Path(a.json).write_text(json.dumps(rep, indent=1))
    if rep["ok"]:
        print(f"VERIFY PASS {rep['words_heard']} words heard, script {rep['words_expected']}")
        return 0
    print(f"VERIFY FAIL {len(rep['windows'])} mismatch window(s):")
    for w in rep["windows"]:
        print(f"  {w['s']:.2f}-{w['e']:.2f}s expected '{w['expected']}' heard '{w['heard']}'")
    return 1


if __name__ == "__main__":
    sys.exit(main())
