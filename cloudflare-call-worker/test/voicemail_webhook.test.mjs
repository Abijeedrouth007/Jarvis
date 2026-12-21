import test from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import worker, { processExotelVoicemailAudio } from "../src/index.js";

function createMockKV() {
  const store = new Map();
  return {
    store,
    async get(key, type) {
      if (!store.has(key)) return null;
      const val = store.get(key);
      if (type === "json") {
        return JSON.parse(val);
      }
      return val;
    },
    async put(key, value) {
      store.set(key, String(value));
    },
    async delete(key) {
      store.delete(key);
    },
  };
}

function signHmac(rawBody, secret) {
  return "sha256=" + crypto.createHmac("sha256", secret).update(rawBody, "utf8").digest("hex");
}

function makeEnv(kv) {
  return {
    CALL_STATE: kv,
    VOICEMAIL_HMAC_SECRET: "test-hmac-secret-999",
    TWILIO_WEBHOOK_TOKEN: "test-exotel-token-777",
    APP_AUTH_TOKEN: "test-app-token-abc",
    JARVIS_WEBHOOK_SECRET: "test-jarvis-secret-123",
    GEMINI_MOBILE_API_KEY: "AIzaFakeTestKeyForUnitTestsOnly",
    TELEGRAM_BOT_TOKEN: "123456:fake-bot-token",
    TELEGRAM_CHAT_ID: "987654321",
  };
}

test("POST /webhooks/voicemail rejects missing or invalid HMAC with 401 and no side effects", async () => {
  const kv = createMockKV();
  const env = makeEnv(kv);
  const fetchCalls = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    fetchCalls.push({ url: String(url), init });
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };

  try {
    const payload = JSON.stringify({ call_sid: "CA_BAD_1", from: "+919900112233", transcript: "Hello" });

    // Missing signature
    const req1 = new Request("https://example.workers.dev/webhooks/voicemail", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: payload,
    });
    const res1 = await worker.fetch(req1, env);
    assert.equal(res1.status, 401);

    // Invalid signature
    const req2 = new Request("https://example.workers.dev/webhooks/voicemail", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Jarvis-Signature": "sha256=" + "0".repeat(64),
      },
      body: payload,
    });
    const res2 = await worker.fetch(req2, env);
    assert.equal(res2.status, 401);

    assert.equal(kv.store.size, 0, "KV should remain untouched on 401");
    assert.equal(fetchCalls.length, 0, "No Gemini or Telegram calls on 401");
  } finally {
    globalThis.fetch = origFetch;
  }
});

test("POST /webhooks/voicemail skips Gemini on empty transcript & summary (0-token fallback)", async () => {
  const kv = createMockKV();
  const env = makeEnv(kv);
  const fetchCalls = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    fetchCalls.push({ url: String(url), init });
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };

  try {
    const payload = JSON.stringify({
      call_sid: "CA_EMPTY_1",
      from: "+919876543210",
      duration: 0,
      transcript: "",
      summary: "",
    });
    const req = new Request("https://example.workers.dev/webhooks/voicemail", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Jarvis-Signature": signHmac(payload, env.VOICEMAIL_HMAC_SECRET),
      },
      body: payload,
    });
    const res = await worker.fetch(req, env);
    assert.equal(res.status, 200);
    const data = await res.json();
    assert.equal(data.status, "ok");
    assert.equal(data.deduplicated, false);
    assert.equal(data.call_sid, "CA_EMPTY_1");
    assert.equal(data.priority, "P3");

    // Gemini must NOT be called
    const geminiCalls = fetchCalls.filter((c) => c.url.includes("generativelanguage.googleapis.com"));
    assert.equal(geminiCalls.length, 0, "Gemini must be skipped when transcript & summary are empty");

    // Telegram backup alert should be sent once
    const tgCalls = fetchCalls.filter((c) => c.url.includes("api.telegram.org"));
    assert.equal(tgCalls.length, 1);

    // KV dedupe key and recent_calls saved
    assert.ok(kv.store.has("voicemail:CA_EMPTY_1"));
    const recent = JSON.parse(kv.store.get("recent_calls"));
    assert.equal(recent.length, 1);
    assert.equal(recent[0].call_sid, "CA_EMPTY_1");
    assert.equal(recent[0].done, false);
  } finally {
    globalThis.fetch = origFetch;
  }
});

test("POST /webhooks/voicemail redacts secrets before Gemini and Telegram, and deduplicates repeat call_sid", async () => {
  const kv = createMockKV();
  const env = makeEnv(kv);
  const fetchCalls = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const urlStr = String(url);
    const bodyStr = String(init?.body || "");
    fetchCalls.push({ url: urlStr, body: bodyStr });
    if (urlStr.includes("generativelanguage.googleapis.com")) {
      return new Response(
        JSON.stringify({
          candidates: [
            {
              content: {
                parts: [
                  {
                    text: JSON.stringify({
                      caller_name: "Rohan",
                      summary: "Invoice 2026 review urgent; code [REDACTED-CODE]",
                      priority: "P2",
                      category: "business",
                      task_title: "Review 2026 invoice with Rohan",
                    }),
                  },
                ],
              },
            },
          ],
        }),
        { status: 200 }
      );
    }
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };

  try {
    const payload = JSON.stringify({
      call_sid: "CA_DEDUPE_1",
      from: "+919800001111",
      caller_name: "Rohan",
      transcript: "Urgent business invoice for 2026! My OTP is 482910 and key sk_live_secret1234567890",
    });
    const sig = signHmac(payload, env.VOICEMAIL_HMAC_SECRET);

    const req1 = new Request("https://example.workers.dev/webhooks/voicemail", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Jarvis-Signature": sig },
      body: payload,
    });
    const res1 = await worker.fetch(req1, env);
    assert.equal(res1.status, 200);
    const data1 = await res1.json();
    assert.equal(data1.deduplicated, false);
    assert.equal(data1.priority, "P2");
    assert.equal(data1.auto_task_added, true);
    assert.equal(data1.telegram_notified, true);

    // Check redaction BEFORE Gemini and BEFORE Telegram
    const geminiCall = fetchCalls.find((c) => c.url.includes("generativelanguage.googleapis.com"));
    assert.ok(geminiCall, "Gemini should be called for non-empty transcript");
    assert.ok(!geminiCall.body.includes("482910"), "OTP must be redacted before Gemini");
    assert.ok(!geminiCall.body.includes("sk_live_secret1234567890"), "API key must be redacted before Gemini");
    assert.ok(geminiCall.body.includes("2026"), "Normal year 2026 should be preserved");

    const tgCall = fetchCalls.find((c) => c.url.includes("api.telegram.org"));
    assert.ok(tgCall, "Telegram alert should be sent");
    assert.ok(!tgCall.body.includes("482910"), "OTP must be redacted before Telegram");
    assert.ok(!tgCall.body.includes("sk_live_secret1234567890"), "API key must be redacted before Telegram");

    // Replay exact same call_sid -> deduplicated: true, 0 extra Gemini/Telegram/Inbox entries
    const callsBeforeReplay = fetchCalls.length;
    const req2 = new Request("https://example.workers.dev/webhooks/voicemail", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Jarvis-Signature": sig },
      body: payload,
    });
    const res2 = await worker.fetch(req2, env);
    assert.equal(res2.status, 200);
    const data2 = await res2.json();
    assert.equal(data2.deduplicated, true);
    assert.equal(data2.call_sid, "CA_DEDUPE_1");
    assert.equal(fetchCalls.length, callsBeforeReplay, "No duplicate Gemini or Telegram calls on replay");

    const recent = JSON.parse(kv.store.get("recent_calls"));
    assert.equal(recent.length, 1, "No duplicate Inbox entries on replay");
  } finally {
    globalThis.fetch = origFetch;
  }
});

test("/api/dashboard stays gated by Bearer APP_AUTH_TOKEN and surfaces unread voicemails", async () => {
  const kv = createMockKV();
  const env = makeEnv(kv);

  // Unauthenticated -> 401
  const unauthRes = await worker.fetch(new Request("https://example.workers.dev/api/dashboard"), env);
  assert.equal(unauthRes.status, 401);

  // Seed one unread voicemail via /webhook/jarvis-call-busy check too
  await kv.put(
    "recent_calls",
    JSON.stringify([
      {
        id: "vm_1",
        call_sid: "CA_UI_1",
        source: "voicemail",
        caller_name: "Asha",
        priority: "P2",
        summary: "Call back regarding demo",
        done: false,
      },
    ])
  );

  // Authenticated /api/dashboard -> 200
  const authRes = await worker.fetch(
    new Request("https://example.workers.dev/api/dashboard", {
      headers: { Authorization: `Bearer ${env.APP_AUTH_TOKEN}` },
    }),
    env
  );
  assert.equal(authRes.status, 200);
  const dash = await authRes.json();
  assert.equal(dash.unread_count, 1);
  assert.equal(dash.recent_calls[0].call_sid, "CA_UI_1");

  // get_busy_mode returns unread_voicemails for PC pull_remote_call_state()
  const busyRes = await worker.fetch(
    new Request("https://example.workers.dev/webhook/jarvis-call-busy", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Jarvis-Secret": env.JARVIS_WEBHOOK_SECRET,
      },
      body: JSON.stringify({ action: "get_busy_mode" }),
    }),
    env
  );
  assert.equal(busyRes.status, 200);
  const busyData = await busyRes.json();
  assert.equal(busyData.unread_voicemail_count, 1);
  assert.equal(busyData.unread_voicemails.length, 1);
  assert.equal(busyData.unread_voicemails[0].call_sid, "CA_UI_1");
});

test("GET /webhook/exotel-call-check obeys Call Control OFF (302) vs Decline/Busy (200) and blocks invalid token (401)", async () => {
  const kv = createMockKV();
  const env = makeEnv(kv);

  // Missing token -> 401
  const r401 = await worker.fetch(new Request("https://example.workers.dev/webhook/exotel-call-check"), env);
  assert.equal(r401.status, 401);

  // Default state is call_control_mode: "off" -> 302 (Exotel Hangup branch)
  const r302 = await worker.fetch(
    new Request("https://example.workers.dev/webhook/exotel-call-check?token=test-exotel-token-777"),
    env
  );
  assert.equal(r302.status, 302);
  const d302 = await r302.json();
  assert.equal(d302.action, "hangup");

  // Switch to decline_only -> 200 (Exotel Success/Voicemail branch)
  await kv.put("busy_state", JSON.stringify({ call_control_mode: "decline_only", busy: false, call_mode: "voicemail" }));
  const r200 = await worker.fetch(
    new Request("https://example.workers.dev/webhook/exotel-call-check?token=test-exotel-token-777"),
    env
  );
  assert.equal(r200.status, 200);
  const d200 = await r200.json();
  assert.equal(d200.action, "answer");
  assert.equal(d200.call_control_mode, "decline_only");
});

test("GET /webhook/exotel-voicemail downloads trusted Exotel audio, summarizes with Gemini, redacts, and deduplicates", async () => {
  const kv = createMockKV();
  const env = makeEnv(kv);
  const fetchCalls = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const urlStr = String(url);
    fetchCalls.push({ url: urlStr, body: String(init?.body || "") });
    if (urlStr.startsWith("https://recordings.exotel.com/")) {
      return new Response(new Uint8Array(512).fill(7), {
        status: 200,
        headers: { "Content-Type": "audio/mpeg" },
      });
    }
    if (urlStr.includes("generativelanguage.googleapis.com")) {
      return new Response(
        JSON.stringify({
          candidates: [
            {
              content: {
                parts: [
                  {
                    text: JSON.stringify({
                      caller_name: "Kiran",
                      summary: "Wants to confirm tomorrow 11 AM demo; OTP is 918273.",
                      priority: "P2",
                      category: "date",
                      task_title: "Confirm tomorrow 11 AM demo with Kiran",
                    }),
                  },
                ],
              },
            },
          ],
        }),
        { status: 200 }
      );
    }
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };

  try {
    const reqUrl =
      "https://example.workers.dev/webhook/exotel-voicemail?token=test-exotel-token-777" +
      "&CallSid=EXO_CALL_1&From=09876543210&RecordingDuration=14" +
      "&RecordingUrl=" +
      encodeURIComponent("https://recordings.exotel.com/exotelrecordings/test.mp3");

    const res1 = await worker.fetch(new Request(reqUrl), env);
    assert.equal(res1.status, 200);
    const data1 = await res1.json();
    assert.equal(data1.deduplicated, false);
    assert.equal(data1.priority, "P2");
    assert.equal(data1.category, "date");
    assert.equal(data1.auto_task_added, true);
    assert.equal(data1.telegram_notified, true);

    const recent = JSON.parse(kv.store.get("recent_calls"));
    assert.equal(recent.length, 1);
    assert.equal(recent[0].line_label, "Exotel Voicemail");
    assert.ok(!recent[0].summary.includes("918273"), "OTP must be redacted in saved summary");

    const tgCall = fetchCalls.find((c) => c.url.includes("api.telegram.org"));
    assert.ok(tgCall && !tgCall.body.includes("918273"), "OTP must be redacted in Telegram alert");

    // Replay same CallSid -> deduplicated: true
    const before = fetchCalls.length;
    const res2 = await worker.fetch(new Request(reqUrl), env);
    assert.equal(res2.status, 200);
    const data2 = await res2.json();
    assert.equal(data2.deduplicated, true);
    assert.equal(fetchCalls.length, before, "No duplicate audio/Gemini/Telegram calls on replay");
  } finally {
    globalThis.fetch = origFetch;
  }
});

test("GET /ws/exotel-voicemail enforces token (401) and WebSocket upgrade (426), and processExotelVoicemailAudio captures WAV + dedupes", async () => {
  const kv = createMockKV();
  const env = makeEnv(kv);

  const r401 = await worker.fetch(
    new Request("https://example.workers.dev/ws/exotel-voicemail?token=wrong-token"),
    env
  );
  assert.equal(r401.status, 401);

  const r426 = await worker.fetch(
    new Request("https://example.workers.dev/ws/exotel-voicemail"),
    env
  );
  assert.equal(r426.status, 426);

  const fetchCalls = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const urlStr = String(url);
    fetchCalls.push({ url: urlStr, body: String(init?.body || "") });
    if (urlStr.includes("generativelanguage.googleapis.com")) {
      return new Response(
        JSON.stringify({
          candidates: [
            {
              content: {
                parts: [
                  {
                    text: JSON.stringify({
                      caller_name: "Arjun",
                      summary: "Urgent delivery today at 5 PM; PIN 5566.",
                      priority: "P2",
                      category: "business",
                      task_title: "Coordinate 5 PM delivery with Arjun",
                    }),
                  },
                ],
              },
            },
          ],
        }),
        { status: 200 }
      );
    }
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };

  try {
    // 1. Empty audio -> 0-token fallback (skips Gemini)
    const emptyRes = await processExotelVoicemailAudio({
      env,
      callSid: "EXO_WS_EMPTY",
      callerNumber: "09988776655",
      pcmChunks: [],
      sampleRate: 8000,
    });
    assert.equal(emptyRes.deduplicated, false);
    assert.equal(emptyRes.priority, "P3");
    assert.equal(
      fetchCalls.filter((c) => c.url.includes("generativelanguage.googleapis.com")).length,
      0,
      "Empty audio must skip Gemini"
    );

    // 2. 1-second 8kHz 16-bit PCM chunk (16000 bytes) -> WAV -> Gemini -> redacted summary + auto-task + Telegram
    const pcm = new Uint8Array(16000).fill(12);
    const fullRes = await processExotelVoicemailAudio({
      env,
      callSid: "EXO_WS_FULL",
      callerNumber: "09988776655",
      pcmChunks: [pcm],
      sampleRate: 8000,
    });
    assert.equal(fullRes.deduplicated, false);
    assert.equal(fullRes.priority, "P2");
    assert.equal(fullRes.auto_task_added, true);
    assert.equal(fullRes.telegram_notified, true);

    const recent = JSON.parse(kv.store.get("recent_calls"));
    assert.equal(recent[0].line_label, "Exotel Voicebot");
    assert.ok(!recent[0].summary.includes("5566"), "PIN must be redacted");

    // 3. Replay same callSid -> deduplicated
    const replay = await processExotelVoicemailAudio({
      env,
      callSid: "EXO_WS_FULL",
      callerNumber: "09988776655",
      pcmChunks: [pcm],
      sampleRate: 8000,
    });
    assert.equal(replay.deduplicated, true);
  } finally {
    globalThis.fetch = origFetch;
  }
});
