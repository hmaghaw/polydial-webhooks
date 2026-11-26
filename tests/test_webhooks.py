import hashlib
import hmac
import json
import os
import time

os.environ.update(
    META_APP_SECRET="test-secret",
    MESSENGER_VERIFY_TOKEN="mv",
    WHATSAPP_VERIFY_TOKEN="wv",
    MESSENGER_PAGE_TOKENS='{"PAGE1":"tok"}',
    FORWARD_URL="http://forward.test/hook",
    INTERNAL_API_KEY="k",
    MESSENGER_TYPING_INDICATOR="false",
)

from app import main  # noqa: E402

client = main.app.test_client()


def sign(body: bytes):
    return "sha256=" + hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()


def post(path, payload, good_sig=True):
    body = json.dumps(payload).encode()
    sig = sign(body) if good_sig else "sha256=bad"
    return client.post(path, data=body, content_type="application/json",
                       headers={"X-Hub-Signature-256": sig})


def capture(monkeypatch):
    sent = []
    monkeypatch.setattr(main, "forward", lambda url, ev: sent.append((url, ev)))
    return sent


def wait(sent, n=1):
    for _ in range(50):
        if len(sent) >= n:
            return
        time.sleep(0.02)


MESSENGER = {"object": "page", "entry": [{"id": "PAGE1", "messaging": [
    {"sender": {"id": "PSID9"}, "recipient": {"id": "PAGE1"}, "timestamp": 1,
     "message": {"mid": "m.1", "text": "I want to book Friday"}},
    {"sender": {"id": "PAGE1"}, "recipient": {"id": "PSID9"}, "timestamp": 2,
     "message": {"mid": "m.2", "text": "echo", "is_echo": True}},
]}]}

WHATSAPP = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
    "metadata": {"display_phone_number": "15551234567", "phone_number_id": "PNID"},
    "contacts": [{"wa_id": "201001234567", "profile": {"name": "Hany"}}],
    "messages": [{"from": "201001234567", "id": "wamid.1", "timestamp": "1700000000",
                  "type": "text", "text": {"body": "hello"}}]}}]}]}


def test_verify_handshake():
    ok = client.get("/messenger/webhook?hub.mode=subscribe&hub.verify_token=mv&hub.challenge=42")
    assert ok.status_code == 200 and ok.data == b"42"
    bad = client.get("/whatsapp/webhook?hub.mode=subscribe&hub.verify_token=nope&hub.challenge=42")
    assert bad.status_code == 403


def test_bad_signature_rejected(monkeypatch):
    sent = capture(monkeypatch)
    assert post("/messenger/webhook", MESSENGER, good_sig=False).status_code == 401
    time.sleep(0.1)
    assert sent == []


def test_messenger_normalised_and_echo_skipped(monkeypatch):
    main.seen._d.clear()
    sent = capture(monkeypatch)
    r = post("/messenger/webhook", MESSENGER)
    assert r.status_code == 200
    wait(sent)
    time.sleep(0.1)
    assert len(sent) == 1
    ev = sent[0][1]
    assert ev["channel"] == "messenger" and ev["business_ref"] == "PAGE1"
    assert ev["customer_ref"] == "PSID9" and ev["text"] == "I want to book Friday"


def test_duplicate_delivery_dropped(monkeypatch):
    main.seen._d.clear()
    sent = capture(monkeypatch)
    post("/messenger/webhook", MESSENGER)
    post("/messenger/webhook", MESSENGER)
    wait(sent)
    time.sleep(0.15)
    assert len(sent) == 1


def test_whatsapp_normalised(monkeypatch):
    main.seen._d.clear()
    sent = capture(monkeypatch)
    post("/whatsapp/webhook", WHATSAPP)
    wait(sent)
    ev = sent[0][1]
    assert ev["channel"] == "whatsapp" and ev["business_ref"] == "15551234567"
    assert ev["customer_ref"] == "201001234567" and ev["customer_name"] == "Hany"
    assert ev["text"] == "hello" and ev["business_phone_number_id"] == "PNID"


def test_send_requires_key():
    r = client.post("/messenger/send", json={"page_id": "PAGE1", "recipient_id": "x", "text": "hi"})
    assert r.status_code == 401


def test_messenger_send(monkeypatch):
    calls = {}

    class R:
        status_code, content = 200, b"1"
        def json(self): return {"message_id": "m.out"}

    def fake_post(url, params=None, json=None, timeout=None, **kw):
        calls.update(url=url, params=params, json=json)
        return R()

    monkeypatch.setattr(main.http, "post", fake_post)
    r = client.post("/messenger/send", headers={"X-API-Key": "k"},
                    json={"page_id": "PAGE1", "recipient_id": "PSID9", "text": "Booked!"})
    assert r.status_code == 200
    assert calls["url"].endswith("/me/messages") and calls["params"] == {"access_token": "tok"}
    assert calls["json"]["recipient"] == {"id": "PSID9"}
    assert calls["json"]["message"] == {"text": "Booked!"}
