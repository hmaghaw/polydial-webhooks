"""
PolyDial Webhooks — standalone receiver for Meta webhooks (Messenger + WhatsApp).

Responsibilities
  * Answer Meta's GET verification handshake.
  * Verify X-Hub-Signature-256 on every POST.
  * Acknowledge immediately (200), then process in a background thread.
  * Normalise each inbound message into one JSON shape and forward it to the
    AI handler (n8n or the PolyDial API) at FORWARD_URL.
  * Expose authenticated /send endpoints so the AI handler can reply.

It deliberately has no database: business/customer resolution, sessions
(call_sid) and transcripts stay in the PolyDial API / n8n flow.
"""
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from flask import Flask, jsonify, request

# --------------------------------------------------------------------------- config
def _env(name, default=None):
    v = os.environ.get(name, default)
    return v if v not in ("", None) else default

GRAPH_VERSION = _env("GRAPH_API_VERSION", "v23.0")
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"

APP_SECRET = _env("META_APP_SECRET")                 # used for X-Hub-Signature-256
MESSENGER_VERIFY_TOKEN = _env("MESSENGER_VERIFY_TOKEN")
WHATSAPP_VERIFY_TOKEN = _env("WHATSAPP_VERIFY_TOKEN")

# Page ID -> Page access token, e.g. {"1234567890": "EAAG..."}
try:
    PAGE_TOKENS = json.loads(_env("MESSENGER_PAGE_TOKENS", "{}"))
except json.JSONDecodeError:
    PAGE_TOKENS = {}
WHATSAPP_TOKEN = _env("WHATSAPP_TOKEN")              # system-user token for Cloud API

FORWARD_URL = _env("FORWARD_URL")
MESSENGER_FORWARD_URL = _env("MESSENGER_FORWARD_URL", FORWARD_URL)
WHATSAPP_FORWARD_URL = _env("WHATSAPP_FORWARD_URL", FORWARD_URL)
FORWARD_SECRET = _env("FORWARD_SECRET")              # sent as X-PolyDial-Secret
INTERNAL_API_KEY = _env("INTERNAL_API_KEY")          # required on /send endpoints

SKIP_SIGNATURE = _env("SKIP_SIGNATURE_CHECK", "false").lower() == "true"  # local dev only
TYPING_INDICATOR = _env("MESSENGER_TYPING_INDICATOR", "true").lower() == "true"

logging.basicConfig(level=_env("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("polydial-webhooks")

app = Flask(__name__)
pool = ThreadPoolExecutor(max_workers=int(_env("WORKER_THREADS", "8")))
http = requests.Session()

# --------------------------------------------------------------------------- dedupe
class SeenCache:
    """Meta retries deliveries; drop message IDs we've already handled (in-process)."""
    def __init__(self, ttl=600):
        self.ttl, self._d, self._lock = ttl, {}, threading.Lock()

    def first_time(self, key):
        if not key:
            return True
        now = time.time()
        with self._lock:
            for k in [k for k, t in self._d.items() if now - t > self.ttl]:
                del self._d[k]
            if key in self._d:
                return False
            self._d[key] = now
            return True

seen = SeenCache()

# --------------------------------------------------------------------------- helpers
def signature_ok(raw: bytes, header: str) -> bool:
    if SKIP_SIGNATURE:
        return True
    if not APP_SECRET or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[7:])


def verify_handshake(token):
    if (request.args.get("hub.mode") == "subscribe"
            and token and request.args.get("hub.verify_token") == token):
        return request.args.get("hub.challenge", ""), 200
    return "Verification failed", 403


def require_internal_key():
    if not INTERNAL_API_KEY:
        return "INTERNAL_API_KEY not configured", 503
    supplied = request.headers.get("X-API-Key", "")
    if not hmac.compare_digest(supplied, INTERNAL_API_KEY):
        return "Unauthorized", 401
    return None


def forward(url, event):
    if not url:
        log.warning("No forward URL configured; dropping %s event %s",
                    event["channel"], event.get("message_id"))
        return
    headers = {"Content-Type": "application/json"}
    if FORWARD_SECRET:
        headers["X-PolyDial-Secret"] = FORWARD_SECRET
    for attempt in range(3):
        try:
            r = http.post(url, json=event, headers=headers, timeout=30)
            if r.status_code < 500:
                if r.status_code >= 400:
                    log.error("Forward rejected %s: %s", r.status_code, r.text[:300])
                return
            log.warning("Forward got %s (attempt %d)", r.status_code, attempt + 1)
        except requests.RequestException as e:
            log.warning("Forward failed (attempt %d): %s", attempt + 1, e)
        time.sleep(2 ** attempt)
    log.error("Giving up forwarding message %s", event.get("message_id"))

# --------------------------------------------------------------------------- parsers
def parse_messenger(payload):
    """Yield normalised events from a Messenger (object=page) webhook body."""
    if payload.get("object") != "page":
        return
    for entry in payload.get("entry", []):
        for ev in entry.get("messaging", []):
            sender = ev.get("sender", {}).get("id")
            page_id = ev.get("recipient", {}).get("id")
            msg, postback = ev.get("message"), ev.get("postback")
            if msg:
                if msg.get("is_echo"):
                    continue  # our own outgoing message
                text = msg.get("text")
                if msg.get("quick_reply"):
                    text = text or msg["quick_reply"].get("payload")
                kind = "text" if text else "attachment"
                yield {
                    "channel": "messenger",
                    "business_ref": page_id,
                    "customer_ref": sender,
                    "message_id": msg.get("mid"),
                    "type": kind,
                    "text": text,
                    "attachments": msg.get("attachments", []),
                    "quick_reply_payload": (msg.get("quick_reply") or {}).get("payload"),
                    "timestamp": ev.get("timestamp"),
                    "customer_name": None,
                    "raw": ev,
                }
            elif postback:
                yield {
                    "channel": "messenger",
                    "business_ref": page_id,
                    "customer_ref": sender,
                    "message_id": postback.get("mid"),
                    "type": "postback",
                    "text": postback.get("title"),
                    "postback_payload": postback.get("payload"),
                    "attachments": [],
                    "timestamp": ev.get("timestamp"),
                    "customer_name": None,
                    "raw": ev,
                }


def parse_whatsapp(payload):
    """Yield normalised events from a WhatsApp Cloud API webhook body."""
    if payload.get("object") != "whatsapp_business_account":
        return
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            meta = value.get("metadata", {})
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name")
                     for c in value.get("contacts", [])}
            for m in value.get("messages", []):  # 'statuses' (delivery receipts) ignored
                mtype = m.get("type")
                text = None
                if mtype == "text":
                    text = (m.get("text") or {}).get("body")
                elif mtype == "interactive":
                    i = m.get("interactive", {})
                    reply = i.get("button_reply") or i.get("list_reply") or {}
                    text = reply.get("title")
                elif mtype == "button":
                    text = (m.get("button") or {}).get("text")
                yield {
                    "channel": "whatsapp",
                    "business_ref": meta.get("display_phone_number"),
                    "business_phone_number_id": meta.get("phone_number_id"),
                    "customer_ref": m.get("from"),
                    "message_id": m.get("id"),
                    "type": mtype,
                    "text": text,
                    "attachments": [m[mtype]] if mtype in ("image", "audio", "video", "document", "sticker", "location") and m.get(mtype) else [],
                    "timestamp": int(m["timestamp"]) * 1000 if m.get("timestamp") else None,
                    "customer_name": names.get(m.get("from")),
                    "raw": m,
                }

# --------------------------------------------------------------------------- senders
def messenger_send(page_id, psid, body):
    token = PAGE_TOKENS.get(str(page_id))
    if not token:
        raise LookupError(f"No page token configured for page {page_id}")
    r = http.post(f"{GRAPH_BASE}/me/messages", params={"access_token": token},
                  json={"recipient": {"id": psid}, **body}, timeout=15)
    return r.status_code, r.json() if r.content else {}


def messenger_typing(page_id, psid):
    if TYPING_INDICATOR and str(page_id) in PAGE_TOKENS:
        try:
            messenger_send(page_id, psid, {"sender_action": "typing_on"})
        except Exception as e:  # cosmetic only
            log.debug("typing_on failed: %s", e)


def process_messenger(payload):
    for event in parse_messenger(payload):
        if not seen.first_time(event["message_id"]):
            continue
        log.info("messenger page=%s psid=%s type=%s", event["business_ref"],
                 event["customer_ref"], event["type"])
        messenger_typing(event["business_ref"], event["customer_ref"])
        forward(MESSENGER_FORWARD_URL, event)


def process_whatsapp(payload):
    for event in parse_whatsapp(payload):
        if not seen.first_time(event["message_id"]):
            continue
        log.info("whatsapp biz=%s from=%s type=%s", event["business_ref"],
                 event["customer_ref"], event["type"])
        forward(WHATSAPP_FORWARD_URL, event)


def _safe(fn, payload):
    try:
        fn(payload)
    except Exception:
        log.exception("Error processing webhook")

# --------------------------------------------------------------------------- routes
@app.get("/health")
def health():
    return jsonify(status="ok", graph_version=GRAPH_VERSION,
                   messenger_pages=len(PAGE_TOKENS),
                   whatsapp_send=bool(WHATSAPP_TOKEN))


@app.route("/messenger/webhook", methods=["GET", "POST"])
def messenger_webhook():
    if request.method == "GET":
        return verify_handshake(MESSENGER_VERIFY_TOKEN)
    raw = request.get_data()
    if not signature_ok(raw, request.headers.get("X-Hub-Signature-256", "")):
        log.warning("Bad signature on messenger webhook")
        return "Invalid signature", 401
    pool.submit(_safe, process_messenger, json.loads(raw or b"{}"))
    return "EVENT_RECEIVED", 200


@app.route("/whatsapp/webhook", methods=["GET", "POST"])
def whatsapp_webhook():
    if request.method == "GET":
        return verify_handshake(WHATSAPP_VERIFY_TOKEN)
    raw = request.get_data()
    if not signature_ok(raw, request.headers.get("X-Hub-Signature-256", "")):
        log.warning("Bad signature on whatsapp webhook")
        return "Invalid signature", 401
    pool.submit(_safe, process_whatsapp, json.loads(raw or b"{}"))
    return "EVENT_RECEIVED", 200


@app.post("/messenger/send")
def messenger_send_route():
    """Body: {"page_id": "...", "recipient_id": "<PSID>", "text": "...",
              "messaging_type": "RESPONSE"|"MESSAGE_TAG", "tag": "CONFIRMED_EVENT_UPDATE"}"""
    if (err := require_internal_key()):
        return jsonify(error=err[0]), err[1]
    b = request.get_json(silent=True) or {}
    if not all(b.get(k) for k in ("page_id", "recipient_id", "text")):
        return jsonify(error="page_id, recipient_id and text are required"), 400
    body = {"messaging_type": b.get("messaging_type", "RESPONSE"),
            "message": {"text": b["text"]}}
    if b.get("tag"):
        body["messaging_type"], body["tag"] = "MESSAGE_TAG", b["tag"]
    try:
        status, data = messenger_send(b["page_id"], b["recipient_id"], body)
    except LookupError as e:
        return jsonify(error=str(e)), 404
    except requests.RequestException as e:
        return jsonify(error=str(e)), 502
    return jsonify(data), (200 if status < 400 else status)


@app.post("/whatsapp/send")
def whatsapp_send_route():
    """Body: {"phone_number_id": "...", "to": "<wa_id>", "text": "..."}"""
    if (err := require_internal_key()):
        return jsonify(error=err[0]), err[1]
    if not WHATSAPP_TOKEN:
        return jsonify(error="WHATSAPP_TOKEN not configured"), 503
    b = request.get_json(silent=True) or {}
    if not all(b.get(k) for k in ("phone_number_id", "to", "text")):
        return jsonify(error="phone_number_id, to and text are required"), 400
    try:
        r = http.post(f"{GRAPH_BASE}/{b['phone_number_id']}/messages",
                      headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                      json={"messaging_product": "whatsapp", "to": b["to"],
                            "type": "text", "text": {"body": b["text"]}}, timeout=15)
    except requests.RequestException as e:
        return jsonify(error=str(e)), 502
    return jsonify(r.json() if r.content else {}), (200 if r.status_code < 400 else r.status_code)
