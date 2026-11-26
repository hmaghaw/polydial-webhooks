# PolyDial Webhooks

A standalone Docker service that receives Meta webhooks for **Messenger** and **WhatsApp**.
It runs on port **5100**, bound to localhost, and nginx publishes it as **https://webhooks.polydial.com**.

```
Meta ──HTTPS──> nginx (webhooks.polydial.com) ──> container :5100
                                                   │  verify signature, ack 200 instantly
                                                   │  normalise + dedupe
                                                   └──> FORWARD_URL (n8n / PolyDial API)
n8n / API ──http://127.0.0.1:5100/messenger/send──> container ──> Graph API ──> customer
```

## Endpoints

| Method | Path | Who calls it |
|---|---|---|
| GET/POST | `/messenger/webhook` | Meta (public) |
| GET/POST | `/whatsapp/webhook` | Meta (public) |
| POST | `/messenger/send` | n8n / API, header `X-API-Key` (localhost only) |
| POST | `/whatsapp/send` | n8n / API, header `X-API-Key` (localhost only) |
| GET | `/health` | monitoring |

### What gets forwarded to `FORWARD_URL`

```json
{
  "channel": "messenger",            // or "whatsapp"
  "business_ref": "<Page ID>",       // WhatsApp: display phone number
  "customer_ref": "<PSID>",          // WhatsApp: customer wa_id (phone)
  "message_id": "m.xxx",
  "type": "text",                    // text | attachment | postback | image | interactive ...
  "text": "I want to book Friday",
  "attachments": [],
  "timestamp": 1764140000000,
  "customer_name": null,             // WhatsApp gives a profile name
  "business_phone_number_id": "...", // WhatsApp only, needed for /whatsapp/send
  "raw": { ... }                     // original event
}
```

The request carries the header `X-PolyDial-Secret: <FORWARD_SECRET>`. Have the receiver reject any request without it.

### Replying

```bash
curl -X POST http://127.0.0.1:5100/messenger/send \
  -H "X-API-Key: $INTERNAL_API_KEY" -H "Content-Type: application/json" \
  -d '{"page_id":"<Page ID>","recipient_id":"<PSID>","text":"You are booked for Friday 3pm."}'
```

When you send outside the 24-hour window, add `"tag": "CONFIRMED_EVENT_UPDATE"`.

From n8n running on the host, use `http://127.0.0.1:5100/...`. If n8n runs in Docker, use `http://host.docker.internal:5100/...`.

## Deploy on the EC2 host

```bash
# 1. Copy this folder to the server, then:
cd polydial-webhooks
cp .env.example .env && nano .env          # fill in secrets
docker compose up -d --build
curl -s http://127.0.0.1:5100/health

# 2. DNS: add an A record  webhooks.polydial.com -> <server IP>

# 3. TLS: if your cert is not a wildcard, add the name to it
#    (include every existing name too, or certbot drops them):
#    certbot certonly --expand -d polydial.com -d api.polydial.com ... -d webhooks.polydial.com

# 4. nginx: add webhooks.polydial.com to the :80 redirect block's server_name,
#    paste nginx/webhooks.polydial.com.conf into polydial.com.conf, then:
sudo nginx -t && sudo systemctl reload nginx

# 5. Check from outside:
curl "https://webhooks.polydial.com/messenger/webhook?hub.mode=subscribe&hub.verify_token=<MESSENGER_VERIFY_TOKEN>&hub.challenge=ok"
# -> ok
```

## Point Meta at it

- **Messenger:** Meta app → Messenger → Webhooks
  - Callback URL: `https://webhooks.polydial.com/messenger/webhook`
  - Verify token: `MESSENGER_VERIFY_TOKEN`
  - Subscribe each Page to `messages` and `messaging_postbacks`
- **WhatsApp:** Meta app → WhatsApp → Configuration
  - Callback URL: `https://webhooks.polydial.com/whatsapp/webhook`
  - Verify token: `WHATSAPP_VERIFY_TOKEN`
  - Subscribe to `messages`

  This replaces `api.polydial.com/api/whatsapp/webhook`. Keep the old route running until the switch is confirmed.

## Notes

- **Signature checks:** every POST is checked against `META_APP_SECRET`. Requests without a valid signature get a 401.
- **Retries:** Meta re-sends a message when the ack is slow. The service answers immediately and drops duplicate message IDs for 10 minutes. That cache lives in memory, which is why the container runs a single gunicorn worker with 8 threads. Before you scale to several containers, move the cache to Redis.
- **What stays out of the container:** sessions (`call_sid`), customer lookup and transcripts are still handled by the PolyDial API / n8n. The container holds no database credentials.
- **Updates:** `docker compose up -d --build` · **Logs:** `docker logs -f polydial-webhooks`
- **Tests:** `pip install -r requirements.txt pytest && pytest -q`
