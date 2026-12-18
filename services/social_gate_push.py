"""services/social_gate_push.py: the text that tells Michael a DM reply waits.

Studio Social approval gate, step 2, section 7 (D4, A6; TP ruling 15).

  * The body is fixed: "A reply is waiting for your approval." plus the bare page
    URL. No brand, no name, no words from the item and no item ID (A6). There is
    no approve action in it: approving needs the page and Face ID.
  * Sent only for DM drafts. Posts and pack items are counted in the CEO Brief.
  * At most once per 15 minutes while any DM draft waits.
  * Quiet hours 9 PM to 8 AM CT, with one text at 8 AM if anything still waits.
    Michael can change the hours with SOCIAL_GATE_QUIET_HOURS ("21-8"); that
    setting only times the text and can't open anything.
  * Through the existing Twilio rail (core/notifier._twilio_config): no new
    secret, number or subscription.

TWILIO STOP POINT (section 10). The builder's metadata check (Dec 16, 2026) found
no change to TWILIO_AUTH_TOKEN in Doppler paperclip/prd's change history since at
least Sep 22, so it can't be shown to have been rotated after the Oct 21 Railway
breach. TWILIO_RAIL_CLEARED stays False: nothing texts Michael. Every rule above
runs and is tested; only the final send is held. Clearing it is a code change
after the TP has the rotation confirmed, never a new credential.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Any, Dict, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

APPROVAL_URL = "https://approve.automotiveintelligence.io/"
PUSH_BODY = "A reply is waiting for your approval. " + APPROVAL_URL
MIN_GAP = timedelta(minutes=15)
DEFAULT_QUIET: Tuple[int, int] = (21, 8)
TWILIO_RAIL_CLEARED = False
_CENTRAL = ZoneInfo("America/Chicago")


def quiet_hours() -> Tuple[int, int]:
    raw = (os.environ.get("SOCIAL_GATE_QUIET_HOURS") or "").strip()
    try:
        start, end = (int(x) for x in raw.split("-", 1))
        if 0 <= start <= 23 and 0 <= end <= 23:
            return start, end
    except ValueError:
        pass
    return DEFAULT_QUIET


def in_quiet_hours(now: datetime, hours: Tuple[int, int]) -> bool:
    start, end = hours
    h = now.astimezone(_CENTRAL).hour
    if start == end:
        return False
    return (h >= start or h < end) if start > end else (start <= h < end)


def _send_text(body: str) -> bool:
    """POST the fixed body through the existing Twilio rail. True only if Twilio
    accepted it. Never logs a credential."""
    from core.notifier import _twilio_config
    cfg = _twilio_config()
    if not cfg:
        logger.warning("[gate-push] Twilio rail not configured; no text")
        return False
    url, auth, from_number, to = cfg
    import requests
    try:
        r = requests.post(url, auth=auth, data={"From": from_number, "To": to, "Body": body},
                          timeout=15)
        return r.status_code < 400
    except requests.RequestException:
        return False


def maybe_push(now: datetime, dm_waiting: int) -> Dict[str, Any]:
    """One text if a DM draft waits, outside quiet hours, at most every 15 minutes."""
    if not dm_waiting or dm_waiting <= 0:
        return {"sent": False, "reason": "no DM draft waiting"}
    if in_quiet_hours(now, quiet_hours()):
        return {"sent": False, "reason": "quiet hours"}
    from services.social_gate_db import get_db
    db = get_db()
    last = db.last_text()
    if last is not None and now - last < MIN_GAP:
        return {"sent": False, "reason": "a text went in the last 15 minutes"}
    if TWILIO_RAIL_CLEARED is not True:
        logger.warning("[gate-push] text held: the Twilio rail is not cleared (TP stop point)")
        return {"sent": False, "reason": "Twilio rail not cleared (TP stop point)"}
    if not _send_text(PUSH_BODY):
        return {"sent": False, "reason": "Twilio did not accept the text"}
    db.record_text(now)
    return {"sent": True}
