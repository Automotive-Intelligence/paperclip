#!/usr/bin/env python3
"""tools/gate_pin.py: make the ONE pin commit's change (S2-A, CTO ruling 1).

    python3 tools/gate_pin.py <registration-log.json> <time Michael says, ISO 8601>

The log is the rows of social_gate_registrations (at, credential_id, user_agent,
public_key, sign_count, outcome), exported as a JSON list. The builder runs this
only when the TP holds Michael's word that the registration and the candidate
sign-in were him.

It calls pin_candidate(), which refuses unless exactly one registration was
logged, at that time, and that key's candidate sign-in succeeded right after. On
success it rewrites services/social_gate_passkey.py, changing ONLY the three pin
lines: PINNED_CREDENTIAL (from the log), PIN_CONFIRMED_BY_TP = True and
REGISTRATION_WINDOW_OPEN = False. Commit that one diff alone; Security reads it.
It makes no network call and reads no secret.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import social_gate_passkey as passkey  # noqa: E402

PASSKEY_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "services", "social_gate_passkey.py")


def main(argv) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    with open(argv[1], encoding="utf-8") as fh:
        log = json.load(fh)
    said_at = datetime.fromisoformat(argv[2].replace("Z", "+00:00"))
    if said_at.tzinfo is None:
        print("REFUSED: give the time with its zone (for example -06:00)", file=sys.stderr)
        return 2
    try:
        pin = passkey.pin_candidate(log, said_at, write_to=PASSKEY_FILE)
    except passkey.PasskeyRefused as e:
        print(f"REFUSED, nothing pinned: {e}", file=sys.stderr)
        return 3
    print(f"pinned credential {pin['credential_id']}; window closed; PIN_CONFIRMED_BY_TP set. "
          "Commit services/social_gate_passkey.py alone.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
