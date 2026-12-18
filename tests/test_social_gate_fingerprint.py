"""Studio Social approval gate, step 2: the fingerprint (spec section 1) and the
laptop pull's check on export packs (D3; section 9 tests 1 and 15).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unicodedata

import pytest

from services import social_gate_fingerprint as F
from services import social_outbox as so
from tests import social_gate_helpers as H
from tools import social_outbox_verify as V

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHA = "a" * 64


def _z(body=None, profile="prof1", media=None):
    return F.fingerprint(F.zernio_item(body or H.zernio_body(), profile_id=profile,
                                       media=media if media is not None else
                                       [{"type": "image", "sha256": SHA}]))


# --------------------------------------------------------------------------- section 1
def test_canonical_json_is_sorted_compact_utf8_and_not_normalised():
    assert F.canonical_json({"b": 1, "a": "é"}) == '{"a":"é","b":1}'.encode("utf-8")
    nfc = unicodedata.normalize("NFC", "café")
    nfd = unicodedata.normalize("NFD", "café")
    assert F.canonical_json(nfc) != F.canonical_json(nfd)


def test_the_excluded_fields_are_exactly_the_named_list():
    assert F.EXCLUDED_FIELDS == ("requiresApproval", "timezone", "scheduledFor",
                                 "mediaItems[].url")


@pytest.mark.parametrize("change", [
    lambda b: b.update(content=b["content"] + " "),
    lambda b: b.update(content=b["content"].replace("Words", "words")),
    lambda b: b["platforms"][0]["platformSpecificData"].update(firstComment="Other."),
    lambda b: b["platforms"][0].update(accountId="acct2"),
    lambda b: b["platforms"][0].update(platform="facebook"),
    lambda b: b.update(scheduledFor="2027-01-06T09:01:00"),
    lambda b: b["platforms"][0].update(platformSpecificContent="Override words."),
])
def test_any_change_to_a_fingerprinted_field_is_a_new_fingerprint(change):
    body = H.zernio_body()
    base = _z(json.loads(json.dumps(body)))
    change(body)
    assert _z(body) != base


def test_another_image_or_another_brand_is_a_new_fingerprint():
    assert _z(media=[{"type": "image", "sha256": "b" * 64}]) != _z()
    assert _z(media=[]) != _z()
    assert _z(profile="prof2") != _z()


def test_excluded_fields_change_nothing():
    base = _z()
    b = H.zernio_body()
    b["requiresApproval"] = True
    assert _z(b) == base
    # The same instant written in another zone is the same slot.
    b = H.zernio_body(scheduledFor="2027-01-06T15:00:00Z")
    b.pop("timezone")
    assert _z(b) == base


def test_media_urls_never_enter_the_fingerprint_only_recorded_bytes_do():
    rec = {"https://media.zernio.com/a.png": SHA, "https://media.zernio.com/b.png": SHA}
    m1 = F.media_from_urls([{"url": "https://media.zernio.com/a.png", "type": "image"}], rec.get)
    m2 = F.media_from_urls([{"url": "https://media.zernio.com/b.png", "type": "image"}], rec.get)
    assert m1 == m2 == [{"type": "image", "sha256": SHA}]
    with pytest.raises(F.FingerprintError, match="S2-2"):
        F.media_from_urls([{"url": "https://elsewhere.test/a.png", "type": "image"}], rec.get)


def test_an_item_is_one_platform_and_one_account():
    b = H.zernio_body()
    b["platforms"].append({"platform": "facebook", "accountId": "acct2"})
    with pytest.raises(F.FingerprintError):
        _z(b)


def test_fields_outside_the_allow_list_cannot_be_fingerprinted():
    with pytest.raises(F.FingerprintError):
        _z(dict(H.zernio_body(), publishNow=True))


def test_zernios_copy_fingerprints_the_same_as_the_create_body():
    body = H.zernio_body(mediaItems=[{"url": "https://media.zernio.com/u1.png", "type": "image"}])
    rec = {"https://media.zernio.com/u1.png": SHA}.get
    sent = F.zernio_item({k: v for k, v in body.items() if k != "mediaItems"}, profile_id="prof1",
                         media=F.media_from_urls(body["mediaItems"], rec))
    post = {"_id": "p", "status": "scheduled", "content": body["content"],
            "platforms": [{"platform": "linkedin", "accountId": {"_id": "acct1", "name": "x"},
                           "platformSpecificData": {"firstComment": "The CTA."},
                           "status": "pending"}],
            "mediaItems": [{"url": "https://media.zernio.com/u1.png", "type": "image"}],
            "scheduledFor": "2027-01-06T15:00:00.000Z"}
    copy = F.zernio_body_from_post(post)
    held = F.zernio_item({k: v for k, v in copy.items() if k != "mediaItems"}, profile_id="prof1",
                         media=F.media_from_urls(copy["mediaItems"], rec))
    assert F.fingerprint(sent) == F.fingerprint(held)


def test_a_reply_is_bound_to_the_inbound_message_it_answers():
    kw = dict(brand="avi", kind="dm", platform="instagram", account_id="a", thread_id="t",
              in_reply_to="m1", inbound_text="hi", message="Hello.")
    base = F.fingerprint(F.reply_item(**kw))
    for k, v in (("in_reply_to", "m2"), ("thread_id", "t2"), ("message", "Hello!"),
                 ("inbound_text", "hey")):
        assert F.fingerprint(F.reply_item(**{**kw, k: v})) != base


def test_export_slot_is_central_time():
    assert F.export_slot_utc("2027-01-06 09:00 CT") == "2027-01-06T15:00:00Z"
    assert F.export_slot_utc("2027-07-06 09:00 CT") == "2027-07-06T14:00:00Z"


def test_the_challenge_covers_ids_fingerprints_nonce_and_expiry():
    kw = dict(item_ids=["i"], fingerprints=[SHA], nonce="n", expiry="e")
    base = F.approval_challenge(**kw)
    for k, v in (("item_ids", ["j"]), ("fingerprints", ["b" * 64]), ("nonce", "m"),
                 ("expiry", "f")):
        assert F.approval_challenge(**{**kw, k: v}) != base
    assert F.signin_challenge(nonce="n", expiry="e") != base


def test_the_fingerprint_module_is_standard_library_only():
    src = open(os.path.join(_REPO, "services", "social_gate_fingerprint.py"),
               encoding="utf-8").read()
    imports = {ln.split()[1].split(".")[0] for ln in src.splitlines()
               if ln.startswith(("import ", "from "))}
    assert imports <= {"__future__", "hashlib", "json", "re", "datetime", "typing", "zoneinfo"}


# --------------------------------------------------------------------------- test 15 (D3)
def _pack(tmp_path, items=None):
    items = items or [{"platform": "facebook", "text": "Hello.", "first_comment": None,
                       "when": "2027-01-06 09:00 CT", "image_file": "e1.png"}]
    folder = tmp_path / "stage" / "wd" / "week-of-2027-01-04"
    folder.mkdir(parents=True)
    images = {"e1.png": H.PNG}
    (folder / "e1.png").write_bytes(H.PNG)
    (folder / "POSTS.md").write_text(so.render_pack("Worship Digital", "week-of-2027-01-04", items),
                                     encoding="utf-8")
    manifest = so.build_manifest("wd", "Worship Digital", "week-of-2027-01-04", items, images)
    (folder / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    return folder


def test_a_pack_matching_its_manifest_reaches_the_folder(tmp_path):
    _pack(tmp_path)
    passed, refused = V.verify_tree(str(tmp_path / "stage"), str(tmp_path / "dest"))
    assert passed == ["wd/week-of-2027-01-04"] and refused == []
    assert (tmp_path / "dest" / "wd" / "week-of-2027-01-04" / "POSTS.md").exists()


@pytest.mark.parametrize("tamper", ["image", "manifest_text", "posts_md", "no_manifest",
                                    "missing_image"])
def test_the_laptop_pull_refuses_an_item_that_does_not_match_its_manifest(tmp_path, tamper):
    folder = _pack(tmp_path)
    if tamper == "image":
        (folder / "e1.png").write_bytes(H.PNG + b"x")
    elif tamper == "manifest_text":
        m = json.loads((folder / "MANIFEST.json").read_text())
        m["items"][0]["text"] = "Edited in the outbox."
        (folder / "MANIFEST.json").write_text(json.dumps(m))
    elif tamper == "posts_md":
        (folder / "POSTS.md").write_text((folder / "POSTS.md").read_text() + "\nextra line\n")
    elif tamper == "no_manifest":
        (folder / "MANIFEST.json").unlink()
    elif tamper == "missing_image":
        (folder / "e1.png").unlink()
    dest = tmp_path / "dest"
    rc = V.main(["verify", str(tmp_path / "stage"), str(dest)])
    assert rc == 3
    assert not (dest / "wd" / "week-of-2027-01-04").exists()
    assert "wd/week-of-2027-01-04" in (dest / ".refused").read_text()


def test_the_pull_script_runs_the_verifier_before_anything_reaches_the_folder():
    src = open(os.path.join(_REPO, "tools", "social_outbox_pull.sh"), encoding="utf-8").read()
    assert "social_outbox_verify.py" in src and 'tar -x -m -C "$STAGE"' in src
    assert '-C "$DEST"' not in src


def test_the_verifier_runs_standalone_like_the_laptop_does(tmp_path):
    _pack(tmp_path)
    r = subprocess.run([sys.executable, os.path.join(_REPO, "tools", "social_outbox_verify.py"),
                        str(tmp_path / "stage"), str(tmp_path / "dest")],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
