"""Agent Driveway call cadence: date math, dispositions, park, idempotency, grace."""
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import unquote

import pytest

from services import agent_driveway_cadence as cad

NOW = datetime(2026, 12, 11, 16, 30, tzinfo=timezone.utc)  # Fri Dec 11, 10:30 AM CT


class FakeTwenty:
    """Tiny in-memory Twenty REST: enough filters for the cadence module."""

    def __init__(self):
        self.t = {k: {} for k in ("tasks", "taskTargets", "companies", "people", "agentDrivewayPilots")}
        self.calls = []

    def add(self, obj, **rec):
        rec.setdefault("id", str(uuid.uuid4()))
        self.t[obj][rec["id"]] = rec
        return rec

    def _match(self, rec, expr):
        if expr.startswith("and(") and expr.endswith(")"):
            parts = re.split(r",(?![^\[]*\])", expr[4:-1])
            return all(self._match(rec, p) for p in parts)
        m = re.match(r"(\w+)\[(\w+)\]:(.*)", expr)
        field, op, val = m.groups()
        cur = rec.get(field)
        if op == "eq":
            return str(cur) == val.strip('"') if cur is not None else False
        if op == "neq":
            return str(cur) != val
        if op == "is":
            return cur is None if val == "NULL" else cur is not None
        if op == "gte":
            return cur is not None and float(cur) >= float(val)
        if op == "in":
            return cur in [x.strip('"') for x in val.strip("[]").split(",")]
        raise AssertionError(expr)

    def __call__(self, method, path, body=None):
        self.calls.append((method, path))
        m = re.match(r"/rest/(\w+)(?:/([\w-]+))?(?:\?(.*))?", path)
        obj, rid, qs = m.groups()
        single = {"tasks": "task", "companies": "company", "people": "person",
                  "taskTargets": "taskTarget", "agentDrivewayPilots": "agentDrivewayPilot"}[obj]
        cap = single[0].upper() + single[1:]
        if method == "GET" and rid:
            return {"data": {single: dict(self.t[obj][rid])}}
        if method == "GET":
            filt = re.search(r"filter=([^&]*)", qs or "")
            rows = list(self.t[obj].values())
            if filt:
                rows = [r for r in rows if self._match(r, unquote(filt.group(1)))]
            return {"data": {obj: [dict(r) for r in rows]}}
        if method == "POST":
            rec = self.add(obj, **body)
            return {"data": {"create" + cap: dict(rec)}}
        if method == "PATCH":
            self.t[obj][rid].update(body)
            return {"data": {"update" + cap: dict(self.t[obj][rid])}}
        raise AssertionError(method)

    def company_tasks(self, cid):
        ids = {x["taskId"] for x in self.t["taskTargets"].values() if x.get("targetCompanyId") == cid}
        return [self.t["tasks"][i] for i in ids]


@pytest.fixture
def tw():
    f = FakeTwenty()
    f.co = f.add("companies", name="Honda of Denton", caredgeScore=99, queuePriority=1,
                 outreachStatus="NOT_STARTED", callAttempts=0, connects=0)
    return f


def call_task(tw, attempt=1, cycle=1, **kw):
    t = tw.add("tasks", status="DONE", attemptNumber=attempt, cadenceCycle=cycle, processedAt=None,
               assigneeId="me", queuePriority=1, updatedAt="2026-12-11T16:00:00Z", **kw)
    tw.add("taskTargets", taskId=t["id"], targetCompanyId=tw.co["id"])
    return t


def open_next(tw):
    return [t for t in tw.company_tasks(tw.co["id"]) if t["status"] == "TODO"]


# ── date math ────────────────────────────────────────────────────────────────

def test_due_is_9am_ct_and_rolls_weekend_to_monday():
    d = cad.due_in_days(2, NOW)  # Fri + 2 = Sun -> Mon Dec 14
    assert cad.iso(d) == "2026-12-14T15:00:00.000Z"
    assert cad.iso(cad.due_in_days(4, NOW)) == "2026-12-15T15:00:00.000Z"


def test_due_respects_daylight_time():
    summer = datetime(2027, 6, 1, 15, tzinfo=timezone.utc)  # Tue
    assert cad.iso(cad.due_in_days(2, summer)) == "2027-06-03T14:00:00.000Z"


def test_cadence_gaps_follow_day_0_2_4_7_10_15():
    gaps = [cad.OFFSETS[n] - cad.OFFSETS[n - 1] for n in range(1, 6)]
    assert gaps == [2, 2, 3, 3, 5]


# ── dispositions ─────────────────────────────────────────────────────────────

def test_no_answer_creates_attempt_2_and_puts_store_in_cadence(tw):
    t = call_task(tw, disposition="NO_ANSWER")
    out = cad.run(api=tw, now=NOW)
    assert out["processed"][0]["disposition"] == "NO_ANSWER"
    nxt = open_next(tw)
    assert len(nxt) == 1 and nxt[0]["attemptNumber"] == 2
    assert nxt[0]["dueAt"] == "2026-12-14T15:00:00.000Z"
    assert nxt[0]["assigneeId"] == "me"
    co = tw.t["companies"][tw.co["id"]]
    assert co["outreachStatus"] == "IN_CADENCE" and co["callAttempts"] == 1 and co["connects"] == 0
    assert tw.t["tasks"][t["id"]]["processedAt"]
    pilot = list(tw.t["agentDrivewayPilots"].values())
    assert pilot and pilot[0]["stage"] == "CONTACTED"


def test_gatekeeper_captures_name_creates_person_and_targets_them(tw):
    call_task(tw, attempt=2, disposition="GATEKEEPER", dmName="Dana Reyes", dmTitle="Internet Director",
              gatekeeperName="Front desk", dmDirectLine="(214) 555-0100")
    cad.run(api=tw, now=NOW)
    people = list(tw.t["people"].values())
    assert len(people) == 1 and people[0]["name"] == {"firstName": "Dana", "lastName": "Reyes"}
    assert people[0]["companyId"] == tw.co["id"]
    nxt = open_next(tw)[0]
    assert nxt["attemptNumber"] == 3 and "ask for Dana Reyes (Internet Director)" in nxt["title"]
    assert nxt["dmName"] == "Dana Reyes"
    co = tw.t["companies"][tw.co["id"]]
    assert co["outreachStatus"] == "NAME_CAPTURED" and co["connects"] == 1
    person_targets = [x for x in tw.t["taskTargets"].values() if x.get("taskId") == nxt["id"] and x.get("targetPersonId")]
    assert person_targets


def test_same_person_is_not_created_twice(tw):
    tw.add("people", name={"firstName": "Dana", "lastName": "Reyes"}, companyId=tw.co["id"])
    call_task(tw, disposition="WRONG_PERSON", dmName="dana reyes")
    cad.run(api=tw, now=NOW)
    assert len(tw.t["people"]) == 1


def test_sixth_attempt_parks_45_days_and_requeues_next_cycle(tw):
    call_task(tw, attempt=6, disposition="VOICEMAIL")
    cad.run(api=tw, now=NOW)
    co = tw.t["companies"][tw.co["id"]]
    assert co["outreachStatus"] == "PARKED" and co["parkReason"] == "NO_CONNECT_6_ATTEMPTS"
    assert co["requeueDate"] == "2027-01-25"  # Dec 11 + 45 days = Mon Jan 25
    nxt = open_next(tw)[0]
    assert nxt["attemptNumber"] == 1 and nxt["cadenceCycle"] == 2
    assert nxt["dueAt"].startswith("2027-01-25")


def test_check_requested_is_terminal_and_moves_pilot(tw):
    call_task(tw, attempt=3, disposition="DM_CHECK_REQUESTED", dmName="Dana Reyes")
    cad.run(api=tw, now=NOW)
    assert open_next(tw) == []
    assert tw.t["companies"][tw.co["id"]]["outreachStatus"] == "CONVERSATION"
    assert list(tw.t["agentDrivewayPilots"].values())[0]["stage"] == "READINESS_CHECK"


def test_meeting_set_is_terminal(tw):
    call_task(tw, attempt=2, disposition="MEETING_SET")
    cad.run(api=tw, now=NOW)
    assert open_next(tw) == []
    assert list(tw.t["agentDrivewayPilots"].values())[0]["stage"] == "CONVERSATION"


def test_callback_set_creates_task_on_agreed_date(tw):
    call_task(tw, attempt=2, disposition="DM_CALLBACK_SET", dmName="Dana Reyes",
              callbackAt="2026-12-16T20:00:00Z")
    cad.run(api=tw, now=NOW)
    nxt = open_next(tw)[0]
    assert nxt["attemptNumber"] == 0 and nxt["dueAt"] == "2026-12-16T20:00:00.000Z"
    assert nxt["title"].startswith("Callback: Dana Reyes")


def test_not_interested_parks_with_reason_and_no_task(tw):
    call_task(tw, attempt=2, disposition="NOT_INTERESTED", parkReason="HAPPY_WITH_VENDOR")
    cad.run(api=tw, now=NOW)
    co = tw.t["companies"][tw.co["id"]]
    assert co["outreachStatus"] == "PARKED" and co["parkReason"] == "HAPPY_WITH_VENDOR"
    assert co["requeueDate"]
    assert open_next(tw) == []
    assert list(tw.t["agentDrivewayPilots"].values())[0]["stage"] == "PASSED"


def test_pilot_never_moves_backwards(tw):
    tw.add("agentDrivewayPilots", name="x", companyId=tw.co["id"], stage="READINESS_CHECK")
    call_task(tw, attempt=2, disposition="NO_ANSWER")
    cad.run(api=tw, now=NOW)
    assert list(tw.t["agentDrivewayPilots"].values())[0]["stage"] == "READINESS_CHECK"


# ── guards ───────────────────────────────────────────────────────────────────

def test_done_without_disposition_waits_then_defaults_after_grace(tw):
    t = call_task(tw)
    t["updatedAt"] = "2026-12-11T16:00:00Z"  # 30 min before NOW
    out = cad.run(api=tw, now=NOW)
    assert out["processed"] == [] and open_next(tw) == []
    t["updatedAt"] = "2026-12-11T14:00:00Z"  # 2.5 h before NOW
    cad.run(api=tw, now=NOW)
    assert tw.t["tasks"][t["id"]]["disposition"] == "NO_ANSWER"
    assert open_next(tw)[0]["attemptNumber"] == 2


def test_processed_task_is_never_processed_twice(tw):
    call_task(tw, disposition="NO_ANSWER")
    cad.run(api=tw, now=NOW)
    cad.run(api=tw, now=NOW)
    assert len(open_next(tw)) == 1
    assert tw.t["companies"][tw.co["id"]]["callAttempts"] == 1


def test_existing_open_attempt_is_not_duplicated(tw):
    dup = tw.add("tasks", status="TODO", attemptNumber=2, cadenceCycle=1)
    tw.add("taskTargets", taskId=dup["id"], targetCompanyId=tw.co["id"])
    call_task(tw, disposition="NO_ANSWER")
    out = cad.run(api=tw, now=NOW)
    assert out["processed"][0]["next"] == "exists:" + dup["id"]
    assert len(open_next(tw)) == 1


def test_non_cadence_tasks_are_ignored(tw):
    t = tw.add("tasks", status="DONE", attemptNumber=None, processedAt=None, disposition="NO_ANSWER",
               updatedAt="2026-12-11T10:00:00Z")
    out = cad.run(api=tw, now=NOW)
    assert out["processed"] == [] and tw.t["tasks"][t["id"]]["processedAt"] is None


def test_kill_switch_and_missing_config(monkeypatch, tw):
    monkeypatch.setenv("AGENT_DRIVEWAY_CADENCE", "off")
    assert cad.run(api=tw, now=NOW) == {"status": "disabled"}
    monkeypatch.delenv("AGENT_DRIVEWAY_CADENCE")
    monkeypatch.delenv("TWENTY_MIKEY_CONNECTOR_API_KEY", raising=False)
    assert cad.run(now=NOW) == {"status": "not configured"}


def test_never_sends_anything(tw):
    call_task(tw, attempt=2, disposition="GATEKEEPER", dmName="Dana Reyes")
    cad.run(api=tw, now=NOW)
    paths = {p.split("?")[0].split("/")[2] for _, p in tw.calls}
    assert paths <= {"tasks", "taskTargets", "companies", "people", "agentDrivewayPilots"}
