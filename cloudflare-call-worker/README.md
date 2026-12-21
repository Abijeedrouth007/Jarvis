# Jarvis Call Worker (Cloudflare Workers — Free 24/7 Replacement for n8n)

Replaces n8n Cloud for all 5 Jarvis Call Automation & Zero-Token Voicemail Switchback webhooks.

- **Worker Name:** `jarvis-call-worker`
- **Live URL:** `https://jarvis-call-worker.abijithrauth5.workers.dev`
- **Config File:** `wrangler.jsonc` (KV binding: `CALL_STATE`, ID `ffda7978012b44e7b8649f124222c953`)

## 1. Deploy the Worker Code

Run from `c:\Users\rauth\Jarvis\cloudflare-call-worker`:

```powershell
npx.cmd --yes wrangler login
npx.cmd --yes wrangler deploy
```

## 2. Set the Encrypted Secrets

```powershell
npx.cmd --yes wrangler secret put JARVIS_WEBHOOK_SECRET
npx.cmd --yes wrangler secret put CALL_WEBHOOK_SECRET
npx.cmd --yes wrangler secret put VOICEMAIL_HMAC_SECRET
npx.cmd --yes wrangler secret put APP_AUTH_TOKEN
npx.cmd --yes wrangler secret put GEMINI_MOBILE_API_KEY
npx.cmd --yes wrangler secret put TWILIO_WEBHOOK_TOKEN
npx.cmd --yes wrangler secret put TELEGRAM_BOT_TOKEN
npx.cmd --yes wrangler secret put TELEGRAM_CHAT_ID
```

- `JARVIS_WEBHOOK_SECRET`: same value as `N8N_WEBHOOK_SECRET` in `c:\Users\rauth\Jarvis\.env`
- `CALL_WEBHOOK_SECRET`: any strong random string (used in ElevenLabs Pre-Call & Post-Call webhook headers `X-Call-Webhook-Secret`)
- `VOICEMAIL_HMAC_SECRET`: shared HMAC-SHA256 secret for `POST /webhooks/voicemail` (`X-Jarvis-Signature: sha256=<hex>`)
- `APP_AUTH_TOKEN`: Bearer token protecting `/api/*` and unlocking the Mobile PWA at `/app` (saved in `.env`)
- `TELEGRAM_BOT_TOKEN`: same value as `TELEGRAM_BOT_TOKEN` in `.env`
- `TELEGRAM_CHAT_ID`: your numeric `TELEGRAM_ALLOWED_USER_IDS` value from `.env`

## 3. Live Endpoints

| Endpoint | Used By | Purpose |
|---|---|---|
| `GET /app` | Mobile Browser (Add to Home Screen) | Installable Jarvis Mobile Companion PWA |
| `GET /health` | Browser / curl | Verify Worker + KV binding |
| `GET /api/dashboard` | Mobile PWA (`Bearer APP_AUTH_TOKEN`) | Call Control state, recent calls inbox, and quick tasks |
| `POST /api/call-control` | Mobile PWA (`Bearer APP_AUTH_TOKEN`) | Toggle `off` / `decline_only` / `busy_all` & `elevenlabs` / `voicemail` |
| `POST /api/assistant/command` | Mobile PWA (`Bearer APP_AUTH_TOKEN`) | Gemini tool-calling brain (summaries, tasks, Call Control, PC queue) |
| `POST /api/assistant/speak` | Mobile PWA (`Bearer APP_AUTH_TOKEN`) | Gemini `Charon` voice TTS (`audio/wav`) |
| `POST /api/tasks` | Mobile PWA (`Bearer APP_AUTH_TOKEN`) | 24/7 cloud-synced quick tasks in KV |
| `POST /webhooks/voicemail` | Primary Low-Cost Voicemail / Provider Webhook | HMAC-SHA256 verified (`X-Jarvis-Signature`), KV idempotency (`voicemail:<call_sid>`), 0-token empty fallback, PII redaction, Telegram alert |
| `POST /webhook/jarvis-call-busy` | Jarvis PC / Telegram (`/busy`, `/callmode`) | Sync Busy Mode, Call Control, and unread voicemails (`X-Jarvis-Secret`) |
| `POST /webhook/jarvis-call-precheck` | ElevenLabs Pre-Call Webhook | Dynamic variables + live greeting (`X-Call-Webhook-Secret`) |
| `POST /webhook/jarvis-call-summary` | ElevenLabs Post-Call Webhook | Redacts OTPs, filters spam, sends Telegram summary |
| `POST /webhook/jarvis-twilio-voice` | Twilio Voice Webhook / Fallback | 0-token Voicemail Switchback (`<Say> + <Record> + <Hangup>`) |
| `POST /webhook/jarvis-call-voicemail` | Legacy Alias — Twilio `<Record>` / `transcribeCallback` | Kept active for Twilio form callbacks; use `POST /webhooks/voicemail` for new integrations |
| `GET/POST /webhook/exotel-call-check` | Exotel Passthru Applet (`?token=`) | Returns `200` when Call Control is ON (`decline_only`/`busy_all`), `302` when OFF (hangup) |
| `GET/POST /webhook/exotel-voicemail` | Exotel Voicemail/Passthru Applet (`?token=`) | Downloads Exotel recording, transcribes + summarizes with Gemini (`P1–P4`), deduplicates by `CallSid`, saves to Inbox + Telegram |
