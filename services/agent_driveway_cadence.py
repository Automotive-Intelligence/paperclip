"""
services/agent_driveway_cadence.py - Agent Driveway call cadence for the AvI Twenty.

Approved by Michael 2026-12-10 (Agent Driveway Go-to-Market chat): run the call
cadence from paperclip with the "Mikey connector" Twenty key. Spec:
agent-gateway team/twenty-outreach-workflow-2026-12-09.md.

Twenty only QUEUES and LOGS. Michael makes every call by phone. This job never
sends anything: no email, no SMS, no LinkedIn, no Klaviyo.

Every run (every 10 minutes):
  1. Finds cadence call tasks (attemptNumber set) that are DONE and not yet
     processed (processedAt empty).
  2. Acts on the ones with a Disposition. A task marked DONE with no disposition
     waits 2 hours for Michael to fill it in, then is logged as No answer, so a
     store never drops out of the cadence silently.
  3. Per task: stamps processedAt first (claim), rolls the call up onto the
     Company (attempts, connects, last disposition, outreach status, park
     fields), creates the Person when a decision-maker name was captured, moves
     the Agent Driveway pilot, and creates the next task:
       - No answer / Voicemail / Gatekeeper / Wrong person: next attempt at the
         Day 0/2/4/7/10/15 gap, counted from the day the call was logged,
         weekends rolled to Monday, 9:00 AM CT.
       - After attempt 6: company Parked (No connect after 6 attempts), re-queue
         +45 days, attempt 1 of the next cycle due on the re-queue date.
       - DM reached, Check requested: Conversation, pilot Readiness Check, no call.
       - DM reached, Callback set: Conversation, callback task at Callback At.
       - Meeting set: Conversation, pilot Conversation, no call.
       - Not interested: Parked with the task's Park Reason, pilot Passed,
         re-queue date +90 days, no auto task.

Env: TWENTY_MIKEY_CONNECTOR_API_KEY (Doppler paperclip/prd, synced to Railway),
TWENTY_AVI_API_URL (no /rest suffix). AGENT_DRIVEWAY_CADENCE=off disables.
Twenty REST allows 100 requests per 60 s, so calls are spaced and a 429 backs off.
"""

import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

CT = ZoneInfo("America/Chicago")
OFFSETS = [0, 2, 4, 7, 10, 15]  # Day 0/2/4/7/10/15
PARK_DAYS_NO_CONNECT = 45
PARK_DAYS_NOT_INTERESTED = 90
NO_DISPOSITION_GRACE = timedelta(hours=2)
MAX_TASKS_PER_RUN = 15  # ~10 calls each; keeps a run inside the 100/min budget

CONNECTED = {"GATEKEEPER", "WRONG_PERSON", "DM_CHECK_REQUESTED", "DM_CALLBACK_SET",
             "MEETING_SET", "NOT_INTERESTED"}
CONTINUE = {"NO_ANSWER", "VOICEMAIL", "GATEKEEPER", "WRONG_PERSON"}
PILOT_ORDER = ["IDENTIFIED", "RESEARCHED", "CONTACTED", "CONVERSATION", "READINESS_CHECK",
               "PILOT_OFFERED", "PILOT_LIVE", "PASSED"]

Api = Callable[..., Any]


# ── dates ────────────────────────────────────────────────────────────────────

def nine_am_ct(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 9, 0, tzinfo=CT)


def due_in_days(days: int, now: datetime) -> datetime:
    """9:00 AM CT, `days` calendar days after `now`'s CT date, Sat/Sun -> Monday."""
    d = now.astimezone(CT).date() + timedelta(days=days)
    if d.weekday() == 5:
        d += timedelta(days=2)
    elif d.weekday() == 6:
        d += timedelta(days=1)
    return nine_am_ct(d)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_ts(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# ── Twenty REST ──────────────────────────────────────────────────────────────

class TwentyClient:
    def __init__(self, base_url: str, api_key: str, spacing: float = 0.7,
                 sleep: Callable[[float], None] = time.sleep):
        self.base = base_url.rstrip("/")
        if self.base.endswith("/rest"):
            self.base = self.base[: -len("/rest")]
        self.key = api_key
        self.spacing = spacing
        self.sleep = sleep

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        for attempt in range(3):
            self.sleep(self.spacing)
            r = requests.request(method, self.base + path, json=body, timeout=60,
                                 headers={"Authorization": "Bearer " + self.key})
            if r.status_code == 429 and attempt < 2:
                logger.warning("[cadence] Twenty 429, backing off 65s")
                self.sleep(65)
                continue
            if r.status_code >= 300:
                raise RuntimeError(f"{method} {path} {r.status_code} {r.text[:300]}")
            return r.json() if r.text else None
        raise RuntimeError(f"{method} {path} rate-limited 3 times")


def _data(resp: Any, key: str) -> Any:
    return ((resp or {}).get("data") or {}).get(key)


def _f(expr: str) -> str:
    return quote(expr, safe="")


# ── record helpers ───────────────────────────────────────────────────────────

def _ensure_person(api: Api, task: Dict, company: Dict) -> Optional[Dict]:
    name = (task.get("dmName") or "").strip()
    if not name:
        return None
    people = _data(api("GET", f"/rest/people?limit=60&filter={_f('companyId[eq]:' + company['id'])}"), "people") or []
    for p in people:
        full = f"{(p.get('name') or {}).get('firstName', '')} {(p.get('name') or {}).get('lastName', '')}".strip()
        if full.lower() == name.lower():
            return p
    parts = name.split()
    body = {"name": {"firstName": parts[0], "lastName": " ".join(parts[1:])},
            "jobTitle": task.get("dmTitle") or "", "companyId": company["id"],
            "listSource": "Agent Driveway name-capture call"}
    digits = "".join(ch for ch in str(task.get("dmDirectLine") or "") if ch.isdigit())
    if len(digits) >= 10:
        body["phones"] = {"primaryPhoneNumber": digits[-10:], "primaryPhoneCountryCode": "US",
                          "primaryPhoneCallingCode": "+1"}
    try:
        return _data(api("POST", "/rest/people", body), "createPerson")
    except RuntimeError:
        body.pop("phones", None)
        return _data(api("POST", "/rest/people", body), "createPerson")


def _upsert_pilot(api: Api, company: Dict, stage: str, person: Optional[Dict]) -> None:
    rows = _data(api("GET", f"/rest/agentDrivewayPilots?limit=1&filter={_f('companyId[eq]:' + company['id'])}"),
                 "agentDrivewayPilots") or []
    patch: Dict[str, Any] = {"stage": stage}
    if person:
        patch["pointOfContactId"] = person["id"]
    if not rows:
        api("POST", "/rest/agentDrivewayPilots", {"name": company["name"], "companyId": company["id"], **patch})
        return
    ex = rows[0]
    cur = ex.get("stage") if ex.get("stage") in PILOT_ORDER else "IDENTIFIED"
    if stage != "PASSED" and PILOT_ORDER.index(cur) >= PILOT_ORDER.index(stage):
        if person and not ex.get("pointOfContactId"):
            api("PATCH", f"/rest/agentDrivewayPilots/{ex['id']}", {"pointOfContactId": person["id"]})
        return
    api("PATCH", f"/rest/agentDrivewayPilots/{ex['id']}", patch)


def _open_duplicate(api: Api, company_id: str, attempt: int, cycle: int) -> Optional[str]:
    tg = _data(api("GET", f"/rest/taskTargets?limit=200&filter={_f('targetCompanyId[eq]:' + company_id)}"),
               "taskTargets") or []
    ids = sorted({x["taskId"] for x in tg if x.get("taskId")})
    if not ids:
        return None
    id_list = ",".join(f'"{i}"' for i in ids)
    expr = f"and(id[in]:[{id_list}],attemptNumber[eq]:{attempt},cadenceCycle[eq]:{cycle},status[neq]:DONE)"
    open_ = _data(api("GET", f"/rest/tasks?limit=5&filter={_f(expr)}"), "tasks") or []
    return open_[0]["id"] if open_ else None


def _create_task(api: Api, fields: Dict, company: Dict, person: Optional[Dict]) -> str:
    dup = _open_duplicate(api, company["id"], fields["attemptNumber"], fields["cadenceCycle"])
    if dup:
        return "exists:" + dup
    created = _data(api("POST", "/rest/tasks", fields), "createTask")
    api("POST", "/rest/taskTargets", {"taskId": created["id"], "targetCompanyId": company["id"]})
    if person:
        api("POST", "/rest/taskTargets", {"taskId": created["id"], "targetPersonId": person["id"]})
    return created["id"]


# ── the decision ─────────────────────────────────────────────────────────────

def plan_next(task: Dict, company: Dict, disp: str, now: datetime, person_found: bool) -> Dict:
    """Pure decision: company patch, pilot stage, next task (or None)."""
    n = task.get("attemptNumber") or 0  # 1..6 cadence, 0 = callback
    cycle = task.get("cadenceCycle") or 1
    co: Dict[str, Any] = {
        "callAttempts": (company.get("callAttempts") or 0) + 1,
        "connects": (company.get("connects") or 0) + (1 if disp in CONNECTED else 0),
        "lastDisposition": disp,
        "lastCallAt": iso(now),
    }
    status = company.get("outreachStatus")
    if status in (None, "NOT_STARTED", "PARKED"):
        status = "IN_CADENCE"
    if person_found and status == "IN_CADENCE":
        status = "NAME_CAPTURED"
    if status in ("IN_CADENCE", "NAME_CAPTURED"):
        co["parkReason"] = None
        co["requeueDate"] = None

    dm = (task.get("dmName") or "").strip()
    who = f"{dm} ({task['dmTitle']})" if dm and task.get("dmTitle") else dm
    ask = f" - ask for {who}" if who else ""
    nxt: Optional[Dict] = None
    pilot = "CONTACTED"

    if disp in CONTINUE:
        if 1 <= n < 6:
            nxt = {"title": f"Call {company['name']}: attempt {n + 1} of 6{ask}",
                   "dueAt": iso(due_in_days(OFFSETS[n] - OFFSETS[n - 1], now)),
                   "attemptNumber": n + 1, "cadenceCycle": cycle}
        elif n == 0:  # a callback that did not connect re-enters at attempt 1, new cycle
            nxt = {"title": f"Call {company['name']}: attempt 1 of 6{ask}",
                   "dueAt": iso(due_in_days(2, now)), "attemptNumber": 1, "cadenceCycle": cycle + 1}
        else:
            due = due_in_days(PARK_DAYS_NO_CONNECT, now)
            status = "PARKED"
            co["parkReason"] = "NO_CONNECT_6_ATTEMPTS"
            co["requeueDate"] = due.astimezone(CT).date().isoformat()
            nxt = {"title": f"Re-queue {company['name']}: attempt 1 of 6 (cycle {cycle + 1}){ask}",
                   "dueAt": iso(due), "attemptNumber": 1, "cadenceCycle": cycle + 1}
    elif disp == "DM_CALLBACK_SET":
        status, pilot = "CONVERSATION", "CONVERSATION"
        cb = parse_ts(task.get("callbackAt")) or due_in_days(2, now)
        nxt = {"title": f"Callback: {who or 'decision maker'} at {company['name']}",
               "dueAt": iso(cb), "attemptNumber": 0, "cadenceCycle": cycle}
    elif disp == "DM_CHECK_REQUESTED":
        status, pilot = "CONVERSATION", "READINESS_CHECK"
    elif disp == "MEETING_SET":
        status, pilot = "CONVERSATION", "CONVERSATION"
    elif disp == "NOT_INTERESTED":
        status, pilot = "PARKED", "PASSED"
        co["parkReason"] = task.get("parkReason") or "OTHER"
        co["requeueDate"] = due_in_days(PARK_DAYS_NOT_INTERESTED, now).astimezone(CT).date().isoformat()
    co["outreachStatus"] = status
    return {"company": co, "pilot": pilot, "next": nxt, "who": who}


def _body(company: Dict, task: Dict, disp: str, who: str) -> Dict:
    n = task.get("attemptNumber")
    lines = [f"{company['name']} - CarEdge {company.get('caredgeScore') or ''}".strip()]
    if who:
        extra = ""
        if task.get("dmDirectLine"):
            extra += f" Direct line: {task['dmDirectLine']}."
        if task.get("bestTimeToCall"):
            extra += f" Best time: {task['bestTimeToCall']}."
        lines.append(f"Ask for {who}.{extra}")
    else:
        lines.append("Name-capture call: ask who is in charge of internet sales / digital retailing.")
    if task.get("gatekeeperName"):
        lines.append(f"Gatekeeper last time: {task['gatekeeperName']}.")
    lines.append(f"Last call: {disp.replace('_', ' ').lower()} (attempt {n or 'callback'}).")
    lines.append("Before marking Done, set Disposition. Gatekeeper / Wrong person: fill Decision Maker "
                 "Name and Title. Callback set: fill Callback At. Not interested: fill Park Reason.")
    return {"markdown": "\n\n".join(lines)}


def process_task(api: Api, task: Dict, now: datetime, default_no_answer: bool = False) -> Dict:
    tid = task["id"]
    if task.get("status") != "DONE" or task.get("attemptNumber") is None or task.get("processedAt"):
        return {"task": tid, "result": "skip"}
    if not task.get("disposition") and not default_no_answer:
        return {"task": tid, "result": "waiting for disposition"}
    disp = task.get("disposition") or "NO_ANSWER"

    targets = _data(api("GET", f"/rest/taskTargets?limit=10&filter={_f('taskId[eq]:' + tid)}"), "taskTargets") or []
    ct = next((x for x in targets if x.get("targetCompanyId")), None)
    if not ct:
        api("PATCH", f"/rest/tasks/{tid}", {"processedAt": iso(now)})
        return {"task": tid, "result": "no company target"}
    company = _data(api("GET", f"/rest/companies/{ct['targetCompanyId']}"), "company")

    claim: Dict[str, Any] = {"processedAt": iso(now)}
    if not task.get("disposition"):
        claim["disposition"] = "NO_ANSWER"
    api("PATCH", f"/rest/tasks/{tid}", claim)

    person = _ensure_person(api, task, company) if disp in CONNECTED else None
    plan = plan_next(task, company, disp, now, person_found=bool(person))
    api("PATCH", f"/rest/companies/{company['id']}", plan["company"])
    _upsert_pilot(api, company, plan["pilot"], person)

    next_id = None
    if plan["next"]:
        carry = {k: task.get(k) for k in ("dmName", "dmTitle", "dmDirectLine", "bestTimeToCall", "gatekeeperName")}
        fields = {**plan["next"], "status": "TODO",
                  **{k: v for k, v in carry.items() if v},
                  "queuePriority": task.get("queuePriority") or company.get("queuePriority"),
                  "bodyV2": _body(company, task, disp, plan["who"])}
        if task.get("assigneeId"):
            fields["assigneeId"] = task["assigneeId"]
        next_id = _create_task(api, fields, company, person)
    return {"task": tid, "company": company["name"], "disposition": disp,
            "status": plan["company"]["outreachStatus"], "next": next_id}


def run(api: Optional[Api] = None, now: Optional[datetime] = None) -> Dict:
    if (os.getenv("AGENT_DRIVEWAY_CADENCE") or "").strip().lower() in ("off", "0", "false"):
        return {"status": "disabled"}
    if api is None:
        key = os.getenv("TWENTY_MIKEY_CONNECTOR_API_KEY")
        base = os.getenv("TWENTY_AVI_API_URL")
        if not key or not base:
            return {"status": "not configured"}
        api = TwentyClient(base, key)
    now = now or datetime.now(timezone.utc)
    expr = "and(status[eq]:DONE,processedAt[is]:NULL,attemptNumber[gte]:0)"
    tasks = _data(api("GET", f"/rest/tasks?limit=60&orderBy=updatedAt[AscNullsFirst]&filter={_f(expr)}"), "tasks") or []
    results: List[Dict] = []
    for t in tasks:
        if len(results) >= MAX_TASKS_PER_RUN:
            break
        updated = parse_ts(t.get("updatedAt")) or now
        late = (now - updated) >= NO_DISPOSITION_GRACE
        if not t.get("disposition") and not late:
            continue
        try:
            results.append(process_task(api, t, now, default_no_answer=late))
        except Exception as e:  # one bad task must not stop the rest
            logger.error("[cadence] task %s failed: %s", t.get("id"), e)
            results.append({"task": t.get("id"), "error": str(e)[:200]})
    try:
        from services.watchdog import record_heartbeat
        record_heartbeat("agent_driveway_cadence")
    except Exception as e:
        logger.warning("[cadence] heartbeat write failed: %s", e)
    return {"status": "ok", "candidates": len(tasks), "processed": results}
