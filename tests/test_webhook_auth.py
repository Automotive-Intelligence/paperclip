"""Webhook auth on /webhooks/zernio, /concierge/zernio, /concierge/chatwoot, /webhook/marketing-content and
/admin/marketing/publish.

A request is accepted only when the route's secret is configured and the request carries it. Otherwise it gets 401,
before the body is read and before any handler runs: no model call, no packet, no push, no ledger write, no
Chatwoot call, no approval-queue write and no Zernio call. Everything outside the app is mocked; nothing here touches the network.
"""
import ast
import json
import pathlib
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import app as paperclip
from services import concierge

ROUTES = {
    "/webhooks/zernio": ("ZERNIO_WEBHOOK_SECRET", "X-Zernio-Secret"),
    "/concierge/zernio": ("CONCIERGE_ZERNIO_WEBHOOK_SECRET", "X-Zernio-Secret"),
    "/concierge/chatwoot": ("CONCIERGE_CHATWOOT_WEBHOOK_SECRET", "X-Concierge-Secret"),
    "/webhook/marketing-content": ("MARKETING_WEBHOOK_SECRET", "X-Marketing-Secret"),
    "/admin/marketing/publish": ("MARKETING_WEBHOOK_SECRET", "X-Marketing-Secret"),
}
SECRET = "test-webhook-secret-0123456789"
ZERNIO_EVENT = {"event": "post.published", "data": {"id": "post_1"}}
ZERNIO_DM = {"event": "message.received", "data": {"conversationId": "c1", "accountId": "a1", "text": "hi"}}
CHATWOOT = {"event": "message_created", "message_type": "incoming", "content": "hi", "conversation": {"id": 1}, "account": {"id": 1}}
INTAKE = {"business_key": "aipg", "subject": "s", "content": "hello", "platforms": ["instagram"]}
PUBLISH = {"artifact_id": "art_1"}
BODIES = {"/webhooks/zernio": ZERNIO_EVENT, "/concierge/zernio": ZERNIO_DM, "/concierge/chatwoot": CHATWOOT,
          "/webhook/marketing-content": INTAKE, "/admin/marketing/publish": PUBLISH}


@pytest.fixture
def client(monkeypatch):
    for env_name, _header in ROUTES.values():
        monkeypatch.delenv(env_name, raising=False)
    return TestClient(paperclip.app)


@pytest.fixture
def side_effects():
    """Every way a request could reach outside the app, mocked so a call is seen and nothing is sent."""
    with mock.patch.object(concierge, "_claude") as claude, \
         mock.patch.object(concierge, "_send") as send, \
         mock.patch.object(concierge, "_handoff") as handoff, \
         mock.patch.object(concierge, "_zernio_send") as zernio_send, \
         mock.patch.object(concierge, "_draft_reply_packet") as packet, \
         mock.patch.object(concierge, "handle_zernio") as handle_zernio, \
         mock.patch.object(concierge, "handle_webhook") as handle_webhook, \
         mock.patch("services.social_gate_store.write_packet") as write_packet, \
         mock.patch("services.social_gate_push.maybe_push") as push, \
         mock.patch("services.database.execute_query") as execute_query, \
         mock.patch("services.artifact.create_artifact") as create_artifact, \
         mock.patch("services.approval_queue.queue_artifact") as queue_artifact, \
         mock.patch("services.approval_queue.get_artifact_record") as get_record, \
         mock.patch("services.distribution.get_zernio_client") as zernio_client, \
         mock.patch("requests.post") as http_post:
        yield {
            "model call (_claude)": claude, "Chatwoot send": send, "Chatwoot handoff": handoff, "Zernio send": zernio_send,
            "reply packet": packet, "handle_zernio": handle_zernio, "handle_webhook": handle_webhook,
            "write_packet": write_packet, "push to Michael": push, "dedupe ledger (execute_query)": execute_query,
            "any HTTP POST (Anthropic, Chatwoot)": http_post,
            "create_artifact": create_artifact, "approval queue write": queue_artifact,
            "artifact lookup": get_record, "Zernio client": zernio_client,
        }


def _nothing_called(effects):
    called = [name for name, m in effects.items() if m.called]
    assert called == [], f"refused request still reached: {called}"


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_no_secret_configured_refuses_everything(client, side_effects, route):
    env_name, header = ROUTES[route]
    for headers in ({}, {header: "anything"}, {header: ""}):
        r = client.post(route, json=BODIES[route], headers=headers)
        assert r.status_code == 401, (route, headers)
        assert r.json() == {"status": "unauthorized"}
    _nothing_called(side_effects)


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_wrong_or_missing_secret_refuses(client, side_effects, monkeypatch, route):
    env_name, header = ROUTES[route]
    monkeypatch.setenv(env_name, SECRET)
    for headers in ({}, {header: SECRET + "x"}, {header: SECRET[:-1]}, {"X-Other": SECRET}):
        r = client.post(route, json=BODIES[route], headers=headers)
        assert r.status_code == 401, (route, headers)
    _nothing_called(side_effects)


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_refused_before_the_body_is_parsed(client, side_effects, route):
    """A body that is not JSON still gets 401, not 400 or 422: the check comes first."""
    r = client.post(route, content=b"{not json", headers={"content-type": "application/json"})
    assert r.status_code == 401
    _nothing_called(side_effects)


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_another_routes_secret_does_not_open_this_one(client, side_effects, monkeypatch, route):
    env_name, header = ROUTES[route]
    others = {e for e, _h in ROUTES.values() if e != env_name}
    for other_env in others:
        monkeypatch.setenv(other_env, SECRET)
    r = client.post(route, json=BODIES[route], headers={header: SECRET})
    assert r.status_code == 401
    _nothing_called(side_effects)


def test_correct_secret_reaches_the_zernio_status_handler(client, side_effects, monkeypatch):
    monkeypatch.setenv("ZERNIO_WEBHOOK_SECRET", SECRET)
    r = client.post("/webhooks/zernio", json=ZERNIO_EVENT, headers={"X-Zernio-Secret": SECRET})
    assert r.status_code == 200
    assert r.json() == {"status": "received", "event": "post.published", "post_id": "post_1"}
    side_effects["dedupe ledger (execute_query)"].assert_called_once()


def test_correct_secret_reaches_the_concierge_handlers(client, side_effects, monkeypatch):
    monkeypatch.setenv("CONCIERGE_ZERNIO_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("CONCIERGE_CHATWOOT_WEBHOOK_SECRET", SECRET)
    side_effects["handle_zernio"].return_value = {"ok": True}
    side_effects["handle_webhook"].return_value = {"ok": True}
    assert client.post("/concierge/zernio", json=ZERNIO_DM, headers={"X-Zernio-Secret": SECRET}).json() == {"ok": True}
    side_effects["handle_zernio"].assert_called_once_with(ZERNIO_DM)
    assert client.post("/concierge/chatwoot", json=CHATWOOT, headers={"X-Concierge-Secret": SECRET}).json() == {"ok": True}
    side_effects["handle_webhook"].assert_called_once_with(CHATWOOT)


def test_correct_secret_reaches_marketing_intake(client, side_effects, monkeypatch):
    monkeypatch.setenv("MARKETING_WEBHOOK_SECRET", SECRET)
    side_effects["approval queue write"].return_value = "art_9"
    r = client.post("/webhook/marketing-content", json=INTAKE, headers={"X-Marketing-Secret": SECRET})
    assert r.status_code == 200, r.text
    side_effects["approval queue write"].assert_called_once()
    side_effects["Zernio client"].assert_not_called()


def test_correct_secret_reaches_publish_and_the_approval_flag_still_applies(client, side_effects, monkeypatch):
    monkeypatch.setenv("MARKETING_WEBHOOK_SECRET", SECRET)
    side_effects["artifact lookup"].return_value = {"status": "pending", "content": "x", "metadata": {}}
    r = client.post("/admin/marketing/publish", json=PUBLISH, headers={"X-Marketing-Secret": SECRET})
    assert r.status_code == 403 and r.json()["status"] == "not_approved"
    side_effects["artifact lookup"].assert_called_once_with("art_1")
    side_effects["Zernio client"].assert_not_called()


def test_correct_secret_with_a_body_that_is_not_a_json_object_is_a_400(client, side_effects, monkeypatch):
    monkeypatch.setenv("ZERNIO_WEBHOOK_SECRET", SECRET)
    for body in (b"{not json", b"[1, 2]", b'"text"'):
        r = client.post("/webhooks/zernio", content=body, headers={"X-Zernio-Secret": SECRET, "content-type": "application/json"})
        assert r.status_code == 400, body
    _nothing_called(side_effects)


def test_every_guarded_route_checks_first_and_takes_no_parsed_body():
    """Static check on app.py: each route's handler takes only the request (so the framework never parses the body
    first), and its first statement is the secret check."""
    tree = ast.parse(pathlib.Path(paperclip.__file__).read_text())
    found = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        for dec in node.decorator_list:
            if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == "post"
                    and dec.args and isinstance(dec.args[0], ast.Constant) and dec.args[0].value in ROUTES):
                found[dec.args[0].value] = node
    assert sorted(found) == sorted(ROUTES), "every guarded route is in app.py"
    for route, fn in found.items():
        assert [a.arg for a in fn.args.args] == ["request"], f"{route} must take only the request"
        body = [n for n in fn.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
        first = body[0]
        assert isinstance(first, ast.If), f"{route}: the first statement is the secret check"
        src = ast.unparse(first.test)
        assert src == f"not _webhook_secret_ok(request, '{route}')", f"{route}: {src}"
        assert isinstance(first.body[0], ast.Return) and "_webhook_refused" in ast.unparse(first.body[0])
    # None of these routes keeps a check that lets a request through when no secret is set.
    for route, fn in found.items():
        assert "if secret and" not in ast.unparse(fn), route
    assert set(paperclip._WEBHOOK_SECRETS) == set(ROUTES)
    assert {k: tuple(v) for k, v in paperclip._WEBHOOK_SECRETS.items()} == ROUTES


def test_secret_compare_is_constant_time():
    src = pathlib.Path(paperclip.__file__).read_text()
    fn = src[src.index("def _webhook_secret_ok"):src.index("def _webhook_refused")]
    assert "hmac.compare_digest" in fn
    assert "==" not in fn and "!=" not in fn
