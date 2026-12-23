"""services/social_gate_stop.py: the stop-only switch for the release rules (Security L2).

Set SOCIAL_GATE_STOP on the paperclip service to any non-empty value and, from the
next tick on, nothing is released by the rules: rules_pass_for() returns None for
every item, release_by_rules() refuses, and the gate tick does nothing. Because no
pass counts while it is set, the R8 checker pulls every scheduled post back to draft.
Clear it (unset or empty) and the rules resume.

It can only stop. Nothing in this module, or that reads it, can release an item or
skip a rule. Setting it is Michael's own action. It lives in its own module so the
rules module reads no setting at all.
"""
from __future__ import annotations

import os

STOP_VAR = "SOCIAL_GATE_STOP"

# The one CEO Brief line a day while the switch is set. The gate tick and the R8
# checker both file it under the same fingerprint, so the Brief shows it once a day.
BRIEF_TITLE = "Social posting is stopped (SOCIAL_GATE_STOP is set)"
BRIEF_DETAIL = "Nothing is released and scheduled posts are pulled back until it is cleared."


def brief_fingerprint(day) -> str:
    return f"gate:stopped:{day}"


def stopped() -> bool:
    """True when the stop switch is set to any non-empty value ("0" and "false" too)."""
    return bool((os.environ.get(STOP_VAR) or "").strip())
