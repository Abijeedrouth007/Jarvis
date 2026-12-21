/**
 * Jarvis Call Receptionist, Zero-Token Voicemail Switchback & Mobile PWA (Cloudflare Worker)
 *
 * Required Secrets (set via `wrangler secret put`):
 *   - JARVIS_WEBHOOK_SECRET   (matches N8N_WEBHOOK_SECRET in Jarvis .env)
 *   - CALL_WEBHOOK_SECRET     (dedicated secret for ElevenLabs pre-call / post-call webhooks)
 *   - APP_AUTH_TOKEN          (Bearer token protecting all /api/* mobile app endpoints)
 *   - TELEGRAM_BOT_TOKEN      (your Telegram BotFather token for 24/7 backup alerts)
 *   - TELEGRAM_CHAT_ID        (your numeric Telegram user ID)
 *
 * KV Binding:
 *   - CALL_STATE              (stores busy_state, recent_calls, tasks_list)
 */

import { APP_HTML, APP_ICON_SVG, MANIFEST_JSON, SERVICE_WORKER_JS } from "./app_ui.js";
import {
  analyzeAudioVoicemailWithGemini,
  analyzeIncomingCallWithGemini,
  base64ToUint8Array,
  pcm16ToWav,
  runGeminiMobileAssistant,
  synthesizeGeminiVoiceWav,
} from "./gemini_mobile.js";

const DEFAULT_STATE = {
  busy: false,
  call_control_mode: "off", // "off" | "decline_only" | "busy_all"
  reason: "",
  ring_seconds: 15,
  answer_immediately: false,
  call_mode: "elevenlabs", // "elevenlabs" | "voicemail"
  forwarding_number: "", // intentionally blank until user adds their +91 number
  greeting:
    "Hi, I'm Jarvis, Abhijith's assistant. He's unavailable right now — please share your message or say if it's urgent.",
  voicemail_prompt:
    "Hi, I'm Jarvis, Abhijith's assistant. He's unavailable right now — leave your message after the beep, or say if it's urgent.",
  updated_at: "",
};

const STATE_KEY = "busy_state";
const CALLS_KEY = "recent_calls";
const TASKS_KEY = "tasks_list";
const PC_HEARTBEAT_KEY = "pc_heartbeat";
const PC_QUEUE_KEY = "pc_command_queue";
const MAX_RECENT_CALLS = 30;
const MAX_TASKS = 50;
const MAX_PC_QUEUE = 25;
const PC_ONLINE_TTL_MS = 90 * 1000;

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

function xmlResponse(xml, status = 200) {
  return new Response(xml, {
    status,
    headers: { "Content-Type": "text/xml; charset=utf-8" },
  });
}

function escapeXml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

function redactSecrets(raw) {
  return String(raw || "")
    // Only redact 4-8 digit numbers when in OTP/PIN/code/password context (preserves years like 2026 & invoice amounts like 5000)
    .replace(
      /\b(otp|code|pin|mpin|cvv|passcode|password|verification(?:\s+code)?|secret)\b([\s:is=-]{0,10})\d{4,8}\b/gi,
      "$1$2[REDACTED-CODE]"
    )
    .replace(/\b(?:\d[ -]*?){13,19}\b/g, "[REDACTED-CARD]")
    .replace(/(?:sk_|AIza|ghp_|AQ\.)[A-Za-z0-9_\-.]+/g, "[REDACTED-KEY]")
    .slice(0, 1200);
}

function verifyWebhookQueryToken(request, env) {
  const expected = String(env.TWILIO_WEBHOOK_TOKEN || "").trim();
  if (!expected) return false; // fail closed
  const url = new URL(request.url);
  const provided = (url.searchParams.get("token") || request.headers.get("X-Twilio-Webhook-Token") || "").trim();
  return timingSafeEqual(provided, expected);
}

function verifyExotelToken(request, env) {
  const expected = String(env.EXOTEL_WEBHOOK_TOKEN || env.TWILIO_WEBHOOK_TOKEN || "").trim();
  if (!expected) return false; // fail closed
  const url = new URL(request.url);
  const provided = (
    url.searchParams.get("token") ||
    request.headers.get("X-Exotel-Webhook-Token") ||
    ""
  ).trim();
  return timingSafeEqual(provided, expected);
}

function isAllowedRecordingUrl(rawUrl) {
  try {
    const parsed = new URL(String(rawUrl || "").trim());
    if (parsed.protocol !== "https:") return false;
    const host = parsed.hostname.toLowerCase();
    return (
      host === "exotel.com" ||
      host.endsWith(".exotel.com") ||
      host === "exotel.in" ||
      host.endsWith(".exotel.in") ||
      host.endsWith(".amazonaws.com")
    );
  } catch {
    return false;
  }
}

async function verifyHmacSha256(rawBody, signatureHeader, secret) {
  const cleanSecret = String(secret || "").trim();
  const rawSig = String(signatureHeader || "").trim();
  if (!cleanSecret || !rawSig) return false;
  const providedHex = rawSig.toLowerCase().startsWith("sha256=")
    ? rawSig.slice(7).trim().toLowerCase()
    : rawSig.toLowerCase();
  if (!/^[0-9a-f]{64}$/.test(providedHex)) return false;
  try {
    const enc = new TextEncoder();
    const key = await crypto.subtle.importKey(
      "raw",
      enc.encode(cleanSecret),
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign"]
    );
    const sigBuf = await crypto.subtle.sign("HMAC", key, enc.encode(String(rawBody || "")));
    const expectedHex = Array.from(new Uint8Array(sigBuf))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
    return timingSafeEqual(providedHex, expectedHex);
  } catch {
    return false;
  }
}

const VOICEMAIL_KEY_PREFIX = "voicemail:";
const VOICEMAIL_DEDUPE_TTL_SECS = 7 * 24 * 3600;
const MAX_INBOUND_TEXT_CHARS = 1200;

function timingSafeEqual(a, b) {
  const s1 = String(a || "");
  const s2 = String(b || "");
  if (!s1 || !s2 || s1.length !== s2.length) return false;
  let diff = 0;
  for (let i = 0; i < s1.length; i++) {
    diff |= s1.charCodeAt(i) ^ s2.charCodeAt(i);
  }
  return diff === 0;
}

function verifyHeaderSecret(request, headerName, expectedSecret) {
  if (!expectedSecret) return false;
  const provided = request.headers.get(headerName) || "";
  return timingSafeEqual(provided.trim(), String(expectedSecret).trim());
}

function verifyBearerToken(request, expectedToken) {
  if (!expectedToken) return false;
  const auth = (request.headers.get("Authorization") || "").trim();
  if (!auth.toLowerCase().startsWith("bearer ")) return false;
  const provided = auth.slice(7).trim();
  return timingSafeEqual(provided, String(expectedToken).trim());
}

function makeId(prefix) {
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
}

async function readKVJson(env, key, fallback) {
  if (!env.CALL_STATE) return fallback;
  try {
    const raw = await env.CALL_STATE.get(key, "json");
    if (raw !== null && raw !== undefined) return raw;
  } catch {
    // fallback safely
  }
  return fallback;
}

async function writeKVJson(env, key, value) {
  if (env.CALL_STATE) {
    await env.CALL_STATE.put(key, JSON.stringify(value));
  }
}

async function readState(env) {
  const raw = await readKVJson(env, STATE_KEY, null);
  if (raw && typeof raw === "object") {
    return { ...DEFAULT_STATE, ...raw };
  }
  return { ...DEFAULT_STATE };
}

async function readCalls(env) {
  const raw = await readKVJson(env, CALLS_KEY, []);
  return Array.isArray(raw) ? raw : [];
}

async function appendCallRecord(env, record) {
  const existing = await readCalls(env);
  // Upsert/deduplicate by call_sid so Twilio action + transcribeCallback never create duplicate Inbox cards
  const filtered = record.call_sid
    ? existing.filter((c) => c.call_sid !== record.call_sid)
    : existing;
  const next = [record, ...filtered].slice(0, MAX_RECENT_CALLS);
  await writeKVJson(env, CALLS_KEY, next);
  return next;
}

async function readTasks(env) {
  const raw = await readKVJson(env, TASKS_KEY, []);
  return Array.isArray(raw) ? raw : [];
}

async function readPcQueue(env) {
  const raw = await readKVJson(env, PC_QUEUE_KEY, []);
  return Array.isArray(raw) ? raw : [];
}

async function readPcStatus(env) {
  const hb = await readKVJson(env, PC_HEARTBEAT_KEY, null);
  const lastSeenMs = hb && hb.ts ? Number(hb.ts) : 0;
  const online = lastSeenMs > 0 && Date.now() - lastSeenMs <= PC_ONLINE_TTL_MS;
  return {
    online,
    last_seen: lastSeenMs ? new Date(lastSeenMs).toISOString() : "",
    host: hb && hb.host ? String(hb.host) : "",
  };
}

function isPcControlCommand(text) {
  const lower = String(text || "").trim().toLowerCase();
  return (
    /\b(on\s+(?:my\s+)?(?:pc|computer|laptop|desktop))\b/.test(lower) ||
    /\b(open|launch|close|minimize|lock|mute|unmute|screenshot|volume|coding\s+mode|deep\s+work|clipboard|cursor|click|chrome|vscode|notepad|youtube|spotify|explorer)\b/.test(
      lower
    )
  );
}

async function buildDashboardPayload(env) {
  const [call_control, recent_calls, tasks, pc_status, pc_queue] = await Promise.all([
    readState(env),
    readCalls(env),
    readTasks(env),
    readPcStatus(env),
    readPcQueue(env),
  ]);
  return {
    status: "ok",
    call_control,
    recent_calls,
    tasks,
    pc_status,
    pc_queue,
    unread_count: recent_calls.filter((c) => !c.done).length,
    open_tasks_count: tasks.filter((t) => !t.done).length,
  };
}

function mergeCallState(existing, patch) {
  let callControlMode = String(
    patch.call_control_mode !== undefined
      ? patch.call_control_mode
      : existing.call_control_mode || (existing.busy ? "busy_all" : "off")
  )
    .trim()
    .toLowerCase();
  if (!["off", "decline_only", "busy_all"].includes(callControlMode)) {
    callControlMode = patch.busy ? "busy_all" : "off";
  }

  let isBusy;
  if (patch.call_control_mode !== undefined) {
    isBusy = callControlMode === "busy_all";
  } else if (patch.busy !== undefined) {
    isBusy = Boolean(patch.busy);
    callControlMode = isBusy ? "busy_all" : existing.call_control_mode === "decline_only" ? "decline_only" : "off";
  } else {
    isBusy = Boolean(existing.busy);
  }

  const reason =
    patch.reason !== undefined
      ? String(patch.reason || "").trim().slice(0, 100)
      : String(existing.reason || "");

  const parsedRing = Number(patch.ring_seconds);
  const ringSeconds = Number.isFinite(parsedRing)
    ? Math.max(0, Math.min(60, Math.round(parsedRing)))
    : isBusy
      ? 0
      : 15;

  const rawMode = String(patch.call_mode || patch.mode || existing.call_mode || "elevenlabs")
    .trim()
    .toLowerCase();
  const callMode = ["voicemail", "record", "fallback", "twilio"].includes(rawMode)
    ? "voicemail"
    : "elevenlabs";

  const forwardingNumber =
    patch.forwarding_number !== undefined
      ? String(patch.forwarding_number || "").trim().slice(0, 24)
      : String(existing.forwarding_number || "");

  const greeting =
    String(patch.greeting || "").trim() ||
    (isBusy && reason
      ? `Hi, I'm Jarvis, Abhijith's assistant. He's busy (${reason}) — please share your message or say if it's urgent.`
      : DEFAULT_STATE.greeting);

  const voicemailPrompt =
    String(patch.voicemail_prompt || "").trim() ||
    (isBusy && reason
      ? `Hi, I'm Jarvis, Abhijith's assistant. He's busy (${reason}) — leave your message after the beep, or say if it's urgent.`
      : DEFAULT_STATE.voicemail_prompt);

  return {
    busy: isBusy,
    call_control_mode: callControlMode,
    reason,
    ring_seconds: ringSeconds,
    answer_immediately: isBusy || ringSeconds === 0,
    call_mode: callMode,
    forwarding_number: forwardingNumber,
    greeting,
    voicemail_prompt: voicemailPrompt,
    updated_at: String(patch.updated_at || new Date().toISOString()),
  };
}

async function parseRequestBody(request) {
  const contentType = (request.headers.get("content-type") || "").toLowerCase();
  if (contentType.includes("application/json")) {
    try {
      return (await request.json()) || {};
    } catch {
      return {};
    }
  }
  if (
    contentType.includes("application/x-www-form-urlencoded") ||
    contentType.includes("multipart/form-data")
  ) {
    try {
      const form = await request.formData();
      const out = {};
      for (const [k, v] of form.entries()) {
        out[k] = typeof v === "string" ? v : v.name;
      }
      return out;
    } catch {
      return {};
    }
  }
  return {};
}

async function sendTelegramMessage(env, text) {
  const token = String(env.TELEGRAM_BOT_TOKEN || "").trim();
  const chatId = String(env.TELEGRAM_CHAT_ID || "").trim();
  if (!token || !chatId) {
    return { ok: false, error: "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured" };
  }
  const resp = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      chat_id: chatId,
      text: String(text || "").slice(0, 3900),
      disable_web_page_preview: true,
    }),
  });
  if (!resp.ok) {
    return { ok: false, status: resp.status, error: await resp.text().catch(() => "telegram_error") };
  }
  return { ok: true };
}

const MAX_EXOTEL_PCM_BYTES = 480000; // ~30s of 8kHz 16-bit mono PCM

export async function processExotelVoicemailAudio({
  env,
  callSid,
  callerNumber = "Unknown",
  pcmChunks = [],
  sampleRate = 8000,
}) {
  const cleanCallSid = String(callSid || makeId("exo")).trim().slice(0, 96);
  const cleanCaller = String(callerNumber || "Unknown").trim().slice(0, 40);
  const dedupeKey = `${VOICEMAIL_KEY_PREFIX}${cleanCallSid}`;
  const existingVm = await readKVJson(env, dedupeKey, null);
  if (existingVm) {
    return {
      status: "ok",
      deduplicated: true,
      call_sid: cleanCallSid,
      call_id: existingVm.id || "",
    };
  }

  let totalBytes = 0;
  for (const ch of pcmChunks) totalBytes += ch.length;
  const durationSec = Math.round(totalBytes / Math.max(1, sampleRate * 2));

  let analysis = null;
  // Require at least ~0.5s of audio (~8000 bytes at 8kHz 16-bit) before invoking Gemini; otherwise 0-token fallback
  if (totalBytes >= Math.max(4000, sampleRate)) {
    const merged = new Uint8Array(totalBytes);
    let offset = 0;
    for (const ch of pcmChunks) {
      merged.set(ch, offset);
      offset += ch.length;
    }
    const wavBytes = pcm16ToWav(merged, sampleRate, 1);
    analysis = await analyzeAudioVoicemailWithGemini({
      env,
      audioBytes: wavBytes,
      mimeType: "audio/wav",
      callerNumber: cleanCaller,
    });
  }

  if (!analysis) {
    analysis = {
      caller_name: cleanCaller || "Unknown caller",
      summary:
        durationSec > 0
          ? `Voice message received via Exotel (${durationSec}s, unclear audio).`
          : "Missed call via Exotel (no voice message left).",
      priority: "P3",
      category: "personal",
      task_title: "",
    };
  }

  const finalSummary = redactSecrets(String(analysis.summary || "").slice(0, 320));
  let autoTask = null;
  if (analysis.task_title && ["task", "date", "business"].includes(analysis.category)) {
    const existingTasks = await readTasks(env);
    const taskTitle = `[${analysis.priority}] ${redactSecrets(analysis.task_title).slice(0, 140)}`;
    if (!existingTasks.some((t) => !t.done && t.title === taskTitle)) {
      autoTask = {
        id: makeId("task"),
        title: taskTitle,
        done: false,
        created_at: new Date().toISOString(),
      };
      await writeKVJson(env, TASKS_KEY, [autoTask, ...existingTasks].slice(0, MAX_TASKS));
    }
  }

  const record = {
    id: makeId("vm"),
    call_sid: cleanCallSid,
    source: "voicemail",
    caller_name: redactSecrets(analysis.caller_name || cleanCaller).slice(0, 60),
    caller_number: cleanCaller,
    urgency: analysis.priority === "P1" || analysis.priority === "P2" ? "urgent" : "normal",
    priority: analysis.priority,
    category: analysis.category,
    auto_task_added: Boolean(autoTask),
    callback_time: "Not specified",
    line_label: "Exotel Voicebot",
    summary: finalSummary,
    recording_url: "",
    done: false,
    timestamp: new Date().toISOString(),
  };

  if (env.CALL_STATE) {
    await env.CALL_STATE.put(dedupeKey, JSON.stringify(record), { expirationTtl: VOICEMAIL_DEDUPE_TTL_SECS });
  }
  await appendCallRecord(env, record);

  let telegramNotified = false;
  if (analysis.priority !== "P4" && analysis.category !== "spam") {
    const badge =
      analysis.priority === "P1"
        ? "🚨 [P1 VERY URGENT CALL — INFORM SIR NOW]"
        : analysis.priority === "P2"
          ? "⚠️ [P2 URGENT CALL]"
          : `📞 [${analysis.priority} Exotel Voicemail]`;
    const lines = [
      badge,
      `Caller: ${record.caller_name} (${cleanCaller})`,
      `Priority: ${analysis.priority} · Category: ${analysis.category.toUpperCase()}`,
      `Summary: ${finalSummary}`,
    ];
    if (autoTask) lines.push(`✅ Auto-added to Tasks: ${autoTask.title}`);
    const tg = await sendTelegramMessage(env, redactSecrets(lines.join("\n")));
    telegramNotified = Boolean(tg.ok);
  }

  return {
    status: "ok",
    deduplicated: false,
    call_sid: cleanCallSid,
    call_id: record.id,
    priority: record.priority,
    category: record.category,
    auto_task_added: Boolean(autoTask),
    telegram_notified: telegramNotified,
  };
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";

    // --- Public PWA Shell & Health Routes ---
    if (request.method === "GET") {
      if (path === "/" || path === "/health") {
        // Privacy-hardened: never leak user's personal busy/call_control status publicly
        return jsonResponse({
          status: "ok",
          service: "jarvis-call-worker",
          kv_bound: Boolean(env.CALL_STATE),
        });
      }
      if (path === "/app") {
        return new Response(APP_HTML, {
          status: 200,
          headers: {
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "no-store",
          },
        });
      }
      if (path === "/manifest.json") {
        return new Response(MANIFEST_JSON, {
          status: 200,
          headers: { "Content-Type": "application/manifest+json; charset=utf-8" },
        });
      }
      if (path === "/sw.js") {
        return new Response(SERVICE_WORKER_JS, {
          status: 200,
          headers: {
            "Content-Type": "application/javascript; charset=utf-8",
            "Cache-Control": "no-store",
          },
        });
      }
      if (path === "/icon.svg") {
        return new Response(APP_ICON_SVG, {
          status: 200,
          headers: { "Content-Type": "image/svg+xml; charset=utf-8" },
        });
      }
    }

    // --- Authenticated Mobile App API (/api/*) ---
    if (path.startsWith("/api/")) {
      if (!verifyBearerToken(request, env.APP_AUTH_TOKEN)) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }

      if (request.method === "GET" && path === "/api/dashboard") {
        return jsonResponse(await buildDashboardPayload(env));
      }

      if (request.method === "POST" && path === "/api/assistant/speak") {
        const body = await parseRequestBody(request);
        const text = String(body.text || "").trim().slice(0, 360);
        const voice = String(body.voice || "Charon").trim() || "Charon";
        if (!text) {
          return jsonResponse({ status: "error", error: "validation_error", message: "Text is required." }, 400);
        }
        const audio = await synthesizeGeminiVoiceWav({ env, text, voiceName: voice });
        if (!audio) {
          return jsonResponse({ status: "error", error: "tts_unavailable", message: "Gemini TTS unavailable." }, 503);
        }
        return new Response(audio.bytes, {
          status: 200,
          headers: {
            "Content-Type": audio.contentType,
            "X-Jarvis-TTS-Model": audio.model,
            "Cache-Control": "no-store",
          },
        });
      }

      if (request.method === "POST" && path === "/api/assistant/command") {
        const body = await parseRequestBody(request);
        const rawCmd = String(body.command || "").trim().slice(0, 240);
        if (!rawCmd) {
          return jsonResponse({ status: "error", error: "validation_error", message: "Command is empty." }, 400);
        }

        const executeMobileTool = async (name, args = {}) => {
          const curState = await readState(env);
          if (name === "get_summary") {
            const d = await buildDashboardPayload(env);
            const openTasks = (d.tasks || []).filter((t) => !t.done);
            const unreadCalls = (d.recent_calls || []).filter((c) => !c.done);
            return {
              unread_calls: unreadCalls.length,
              latest_call: unreadCalls[0] || null,
              open_tasks: openTasks.slice(0, 5).map((t) => t.title),
              pc_online: d.pc_status.online,
              pc_queue_count: d.pc_queue.length,
              call_control_mode: d.call_control.call_control_mode,
              call_mode: d.call_control.call_mode,
              reply: `${unreadCalls.length} unread call(s), ${openTasks.length} open task(s), PC is ${d.pc_status.online ? "online" : "offline"}.`,
            };
          }
          if (name === "get_weather") {
            const city = String(args.city || "Hyderabad").trim() || "Hyderabad";
            try {
              const geo = await fetch(
                `https://geocoding-api.open-meteo.com/v1/search?name=${encodeURIComponent(city)}&count=1&language=en&format=json`,
                { signal: AbortSignal.timeout(5000) }
              ).then((r) => r.json());
              const loc = geo?.results?.[0];
              if (!loc) return { ok: false, reply: `Could not find weather location for ${city}.` };
              const wx = await fetch(
                `https://api.open-meteo.com/v1/forecast?latitude=${loc.latitude}&longitude=${loc.longitude}&current=temperature_2m,apparent_temperature,wind_speed_10m,weather_code`,
                { signal: AbortSignal.timeout(5000) }
              ).then((r) => r.json());
              const cur = wx?.current || {};
              const reply = `In ${loc.name}, it is currently ${cur.temperature_2m} degrees Celsius, feels like ${cur.apparent_temperature} degrees, with wind at ${cur.wind_speed_10m} km/h.`;
              return { ok: true, city: loc.name, current: cur, reply };
            } catch {
              return { ok: false, reply: `Weather service timed out for ${city}.` };
            }
          }
          if (name === "add_task") {
            const title = String(args.title || "").trim().slice(0, 160);
            if (!title) return { ok: false, reply: "Task title was empty." };
            const tasks = await readTasks(env);
            const newTask = { id: makeId("task"), title, done: false, created_at: new Date().toISOString() };
            await writeKVJson(env, TASKS_KEY, [newTask, ...tasks].slice(0, MAX_TASKS));
            await sendTelegramMessage(env, `✅ Task Added via Jarvis Mobile:\n${title}`);
            return { ok: true, task: newTask, reply: `Added task "${title}" and notified your Telegram.` };
          }
          if (name === "complete_task") {
            const q = String(args.query || "").trim().toLowerCase();
            const tasks = await readTasks(env);
            let matched = null;
            const updated = tasks.map((t) => {
              if (!matched && !t.done && t.title.toLowerCase().includes(q)) {
                matched = t.title;
                return { ...t, done: true };
              }
              return t;
            });
            if (!matched) return { ok: false, reply: `No open task matched "${args.query || ""}".` };
            await writeKVJson(env, TASKS_KEY, updated);
            return { ok: true, completed: matched, reply: `Marked "${matched}" as done.` };
          }
          if (name === "set_call_control") {
            const next = mergeCallState(curState, {
              call_control_mode: args.mode || "off",
              reason: args.reason !== undefined ? args.reason : curState.reason,
            });
            await writeKVJson(env, STATE_KEY, next);
            return { ok: true, call_control_mode: next.call_control_mode, busy: next.busy, reply: `Call Control set to ${next.call_control_mode}.` };
          }
          if (name === "set_voice_engine") {
            const next = mergeCallState(curState, { call_mode: args.engine || "elevenlabs" });
            await writeKVJson(env, STATE_KEY, next);
            return { ok: true, call_mode: next.call_mode, reply: `Switched call voice engine to ${next.call_mode}.` };
          }
          if (name === "queue_pc_command") {
            const cmdStr = String(args.command || rawCmd).trim().slice(0, 240);
            const pcStatus = await readPcStatus(env);
            const queue = await readPcQueue(env);
            const item = {
              id: makeId("pc"),
              command: cmdStr,
              status: pcStatus.online ? "queued_online" : "queued_offline",
              created_at: new Date().toISOString(),
            };
            await writeKVJson(env, PC_QUEUE_KEY, [item, ...queue].slice(0, MAX_PC_QUEUE));
            if (!pcStatus.online) {
              await sendTelegramMessage(env, `🖥️ PC Jarvis is OFFLINE — queued command:\n"${cmdStr}"\nIt will run when your PC comes online.`);
            }
            return {
              ok: true,
              pc_online: pcStatus.online,
              queued_for_pc: true,
              queue_item: item,
              reply: pcStatus.online
                ? `PC Jarvis is online. Sent "${cmdStr}" to your PC.`
                : `Your PC Jarvis is offline, so I queued "${cmdStr}". It will run when your PC comes online.`,
            };
          }
          return { ok: false, reply: `Unknown tool: ${name}` };
        };

        // Try Gemini Tool-Calling Brain first (graceful fallback to deterministic router on 429/503)
        if (env.GEMINI_MOBILE_API_KEY) {
          const snap = await buildDashboardPayload(env);
          const ctxSummary = `PC=${snap.pc_status.online ? "online" : "offline"}, CallControl=${snap.call_control.call_control_mode}, CallVoice=${snap.call_control.call_mode}, UnreadCalls=${snap.unread_count}, OpenTasks=${snap.open_tasks_count}`;
          const gemRes = await runGeminiMobileAssistant({
            env,
            command: rawCmd,
            contextSummary: ctxSummary,
            history: Array.isArray(body.history) ? body.history : [],
            executeTool: executeMobileTool,
          });
          if (gemRes) {
            return jsonResponse({
              status: "ok",
              engine: "gemini",
              model: gemRes.model,
              tool_used: gemRes.tool_used,
              queued_for_pc: gemRes.queued_for_pc,
              pc_online: gemRes.pc_online,
              reply: gemRes.reply,
              dashboard: await buildDashboardPayload(env),
            });
          }
        }

        const lower = rawCmd.toLowerCase();
        const existing = await readState(env);

        // 1. Voice Engine Switchback
        if (/\b(voicemail|zero\s+token|0\s+token|record\s+mode)\b/.test(lower)) {
          const next = mergeCallState(existing, { call_mode: "voicemail" });
          await writeKVJson(env, STATE_KEY, next);
          return jsonResponse({
            status: "ok",
            intent: "call_mode",
            reply: "Switched call mode to Voicemail switchback (0 ElevenLabs tokens). Callers will leave a recorded message and Jarvis will hang up.",
            dashboard: await buildDashboardPayload(env),
          });
        }
        if (/\b(eleven\s*labs|ai\s+receptionist)\b/.test(lower)) {
          const next = mergeCallState(existing, { call_mode: "elevenlabs" });
          await writeKVJson(env, STATE_KEY, next);
          return jsonResponse({
            status: "ok",
            intent: "call_mode",
            reply: "Switched call mode to ElevenLabs AI Receptionist for interactive caller conversations.",
            dashboard: await buildDashboardPayload(env),
          });
        }

        // 2. Call Control toggles
        if (/\b(decline\s+mode|decline\s+to\s+jarvis|ring\s+first)\b/.test(lower)) {
          const next = mergeCallState(existing, { call_control_mode: "decline_only" });
          await writeKVJson(env, STATE_KEY, next);
          return jsonResponse({
            status: "ok",
            intent: "call_control",
            reply: "Call Control set to Decline-to-Jarvis. Your phone rings first, and Jarvis only picks up if you press Decline.",
            dashboard: await buildDashboardPayload(env),
          });
        }
        if (/\b(busy\s+mode\s+on|turn\s+on\s+busy|i(?:'m|\s+am)\s+busy|answer\s+all\s+calls)\b/.test(lower)) {
          const next = mergeCallState(existing, { call_control_mode: "busy_all", busy: true });
          await writeKVJson(env, STATE_KEY, next);
          return jsonResponse({
            status: "ok",
            intent: "call_control",
            reply: "Busy Mode is ON. Jarvis will handle incoming calls immediately.",
            dashboard: await buildDashboardPayload(env),
          });
        }
        if (/\b(busy\s+mode\s+off|turn\s+off\s+busy|call\s+control\s+off|i(?:'m|\s+am)\s+free)\b/.test(lower)) {
          const next = mergeCallState(existing, { call_control_mode: "off", busy: false, reason: "" });
          await writeKVJson(env, STATE_KEY, next);
          return jsonResponse({
            status: "ok",
            intent: "call_control",
            reply: "Call Control is OFF. You handle 100% of calls now.",
            dashboard: await buildDashboardPayload(env),
          });
        }

        // 3. Add task / reminder
        const taskMatch = rawCmd.match(/^(?:add\s+(?:a\s+)?task|remind\s+me(?:\s+to)?|new\s+task|todo)[:\s]+(.+)$/i);
        if (taskMatch && taskMatch[1].trim()) {
          const title = taskMatch[1].trim().slice(0, 160);
          const tasks = await readTasks(env);
          const newTask = { id: makeId("task"), title, done: false, created_at: new Date().toISOString() };
          await writeKVJson(env, TASKS_KEY, [newTask, ...tasks].slice(0, MAX_TASKS));
          await sendTelegramMessage(env, `✅ Task Added via Jarvis Mobile:\n${title}`);
          return jsonResponse({
            status: "ok",
            intent: "add_task",
            reply: `Added task "${title}" and sent a confirmation alert to your Telegram.`,
            dashboard: await buildDashboardPayload(env),
          });
        }

        // 4. PC Control command -> check PC Jarvis heartbeat -> queue if offline (or dispatch if online)
        if (isPcControlCommand(rawCmd)) {
          const pcStatus = await readPcStatus(env);
          const queue = await readPcQueue(env);
          const item = {
            id: makeId("pc"),
            command: rawCmd,
            status: pcStatus.online ? "queued_online" : "queued_offline",
            created_at: new Date().toISOString(),
          };
          await writeKVJson(env, PC_QUEUE_KEY, [item, ...queue].slice(0, MAX_PC_QUEUE));
          if (!pcStatus.online) {
            await sendTelegramMessage(env, `🖥️ PC Jarvis is OFFLINE — queued command:\n"${rawCmd}"\nIt will run when your PC comes online.`);
          }
          const reply = pcStatus.online
            ? `PC Jarvis is online. Sent "${rawCmd}" to your PC right now.`
            : `Your PC Jarvis is offline right now, so I added "${rawCmd}" to the PC Command Queue. It will run as soon as your PC comes online, or you can cancel it below.`;
          return jsonResponse({
            status: "ok",
            intent: "pc_control",
            pc_online: pcStatus.online,
            queued_for_pc: true,
            queue_item: item,
            reply,
            dashboard: await buildDashboardPayload(env),
          });
        }

        // 5. Explicit Summary request vs concise fallback (prevents repeating the same summary dialogue)
        const dash = await buildDashboardPayload(env);
        if (/\b(summary|summarize|status|missed|calls?|tasks?|pending|today|what(?:'s|\s+is)\s+on)\b/.test(lower)) {
          const openTasks = (dash.tasks || []).filter((t) => !t.done);
          const unreadCalls = (dash.recent_calls || []).filter((c) => !c.done);
          const parts = [
            `${unreadCalls.length} unread call${unreadCalls.length === 1 ? "" : "s"}, ${openTasks.length} open task${openTasks.length === 1 ? "" : "s"}, PC is ${dash.pc_status.online ? "online" : "offline"}.`,
          ];
          if (unreadCalls.length > 0) {
            parts.push(`Latest call from ${unreadCalls[0].caller_name}: ${String(unreadCalls[0].summary || "").slice(0, 100)}`);
          }
          if (openTasks.length > 0) {
            parts.push(`Top tasks: ${openTasks.slice(0, 3).map((t) => t.title).join("; ")}.`);
          }
          return jsonResponse({
            status: "ok",
            intent: "summary",
            reply: parts.join(" "),
            dashboard: dash,
          });
        }
        return jsonResponse({
          status: "ok",
          intent: "fallback",
          reply: "I heard you. Try asking for a summary, adding a task, toggling Decline/Busy mode, or giving a PC command.",
          dashboard: dash,
        });
      }

      const pcDelMatch = path.match(/^\/api\/pc-queue\/([A-Za-z0-9_-]+)$/);
      if (request.method === "DELETE" && pcDelMatch) {
        const qId = pcDelMatch[1];
        const updated = (await readPcQueue(env)).filter((q) => q.id !== qId);
        await writeKVJson(env, PC_QUEUE_KEY, updated);
        return jsonResponse({ status: "ok", pc_queue: updated });
      }

      if (request.method === "POST" && path === "/api/call-control") {
        const body = await parseRequestBody(request);
        const existing = await readState(env);
        const nextState = mergeCallState(existing, body);
        await writeKVJson(env, STATE_KEY, nextState);
        return jsonResponse({ status: "ok", call_control: nextState });
      }

      const callDoneMatch = path.match(/^\/api\/calls\/([A-Za-z0-9_-]+)\/done$/);
      if (request.method === "POST" && callDoneMatch) {
        const callId = callDoneMatch[1];
        const body = await parseRequestBody(request);
        const targetDone = body.done !== undefined ? Boolean(body.done) : true;
        const calls = await readCalls(env);
        const updated = calls.map((c) => (c.id === callId ? { ...c, done: targetDone } : c));
        await writeKVJson(env, CALLS_KEY, updated);
        return jsonResponse({ status: "ok", recent_calls: updated });
      }

      if (request.method === "GET" && path === "/api/tasks") {
        const tasks = await readTasks(env);
        return jsonResponse({ status: "ok", tasks });
      }

      if (request.method === "POST" && path === "/api/tasks") {
        const body = await parseRequestBody(request);
        const title = String(body.title || "").trim().slice(0, 160);
        if (!title) {
          return jsonResponse({ status: "error", error: "validation_error", message: "Task title is required." }, 400);
        }
        const existing = await readTasks(env);
        const newTask = {
          id: makeId("task"),
          title,
          done: false,
          created_at: new Date().toISOString(),
        };
        const next = [newTask, ...existing].slice(0, MAX_TASKS);
        await writeKVJson(env, TASKS_KEY, next);
        let telegram_notified = false;
        if (body.notify !== false) {
          const tg = await sendTelegramMessage(env, `✅ New Task in Jarvis Mobile:\n${title}`);
          telegram_notified = Boolean(tg.ok);
        }
        return jsonResponse({ status: "ok", task: newTask, tasks: next, telegram_notified }, 201);
      }

      const taskToggleMatch = path.match(/^\/api\/tasks\/([A-Za-z0-9_-]+)\/toggle$/);
      if (request.method === "POST" && taskToggleMatch) {
        const taskId = taskToggleMatch[1];
        const tasks = await readTasks(env);
        const updated = tasks.map((t) => (t.id === taskId ? { ...t, done: !t.done } : t));
        await writeKVJson(env, TASKS_KEY, updated);
        return jsonResponse({ status: "ok", tasks: updated });
      }

      const taskDelMatch = path.match(/^\/api\/tasks\/([A-Za-z0-9_-]+)$/);
      if (request.method === "DELETE" && taskDelMatch) {
        const taskId = taskDelMatch[1];
        const tasks = await readTasks(env);
        const updated = tasks.filter((t) => t.id !== taskId);
        await writeKVJson(env, TASKS_KEY, updated);
        return jsonResponse({ status: "ok", tasks: updated });
      }

      return jsonResponse({ status: "error", error: "not_found", path }, 404);
    }

    // --- Webhook 7b: Exotel Voicebot WebSocket Voicemail Capture (GET /ws/exotel-voicemail) ---
    // Exotel Voicebot strips `?token=...` from the HTTP Upgrade URL and delivers it inside
    // `start.custom_parameters` (either as `{ token }` or query string `"token=..."`).
    // We verify query/header token immediately if present, or fail-closed inside `start` before buffering any audio or touching KV/Gemini/Telegram.
    if (path === "/ws/exotel-voicemail") {
      const expectedToken = String(env.EXOTEL_WEBHOOK_TOKEN || env.TWILIO_WEBHOOK_TOKEN || "").trim();
      if (!expectedToken) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }
      const queryOrHeaderToken = (
        url.searchParams.get("token") ||
        request.headers.get("X-Exotel-Webhook-Token") ||
        ""
      ).trim();
      if (queryOrHeaderToken && !timingSafeEqual(queryOrHeaderToken, expectedToken)) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }
      const upgradeHeader = (request.headers.get("Upgrade") || "").toLowerCase();
      if (upgradeHeader !== "websocket") {
        return jsonResponse({ status: "error", error: "upgrade_required", message: "WebSocket upgrade required." }, 426);
      }

      const pair = new WebSocketPair();
      const [client, server] = Object.values(pair);
      server.accept();

      let authenticated = Boolean(queryOrHeaderToken && timingSafeEqual(queryOrHeaderToken, expectedToken));
      let callSid = url.searchParams.get("CallSid") || "";
      let callerNumber = url.searchParams.get("From") || url.searchParams.get("CallFrom") || "Unknown";
      let sampleRate = 8000;
      const pcmChunks = [];
      let totalBytes = 0;
      let finalized = false;

      const extractCustomParamToken = (startObj) => {
        const cp = startObj?.custom_parameters ?? startObj?.customParameters ?? null;
        if (!cp) return "";
        if (typeof cp === "string") {
          try {
            return String(new URLSearchParams(cp).get("token") || "").trim();
          } catch {
            return "";
          }
        }
        if (typeof cp === "object") {
          return String(cp.token || "").trim();
        }
        return "";
      };

      const finalize = () => {
        if (finalized || !authenticated) return;
        finalized = true;
        const job = processExotelVoicemailAudio({
          env,
          callSid: callSid || makeId("exo"),
          callerNumber,
          pcmChunks,
          sampleRate,
        }).catch(() => {});
        if (ctx && typeof ctx.waitUntil === "function") {
          ctx.waitUntil(job);
        }
      };

      server.addEventListener("message", (event) => {
        try {
          if (typeof event.data !== "string") return;
          const msg = JSON.parse(event.data);
          const ev = String(msg.event || "").toLowerCase();
          if (ev === "start") {
            const st = msg.start || msg;
            if (!authenticated) {
              const cpToken = extractCustomParamToken(st);
              if (!cpToken || !timingSafeEqual(cpToken, expectedToken)) {
                try {
                  server.close(1008, "unauthorized");
                } catch {
                  // ignore
                }
                return;
              }
              authenticated = true;
            }
            if (st.call_sid) callSid = String(st.call_sid);
            if (st.from) callerNumber = String(st.from);
            const sr = Number(st?.media_format?.sample_rate || 8000);
            if (Number.isFinite(sr) && sr >= 8000 && sr <= 48000) sampleRate = sr;
          } else if (ev === "media" && authenticated && msg.media && msg.media.payload && totalBytes < MAX_EXOTEL_PCM_BYTES) {
            const bytes = base64ToUint8Array(msg.media.payload);
            const remaining = MAX_EXOTEL_PCM_BYTES - totalBytes;
            const slice = bytes.length > remaining ? bytes.subarray(0, remaining) : bytes;
            if (slice.length > 0) {
              pcmChunks.push(slice);
              totalBytes += slice.length;
            }
            if (totalBytes >= MAX_EXOTEL_PCM_BYTES) {
              finalize();
              try {
                server.close(1000, "Max voicemail duration reached");
              } catch {
                // ignore
              }
            }
          } else if (ev === "stop") {
            finalize();
            try {
              server.close(1000, "Voicemail captured");
            } catch {
              // ignore
            }
          }
        } catch {
          // ignore malformed frame
        }
      });

      server.addEventListener("close", () => finalize());
      server.addEventListener("error", () => finalize());

      return new Response(null, { status: 101, webSocket: client });
    }

    // --- Webhook 7: Exotel Passthru Call Control Gate (GET/POST /webhook/exotel-call-check) ---
    // Exotel Passthru Applet convention: HTTP 200 -> Success branch (answer/voicemail), HTTP 302 -> Failure branch (hangup).
    if (path === "/webhook/exotel-call-check" && (request.method === "GET" || request.method === "POST")) {
      if (!verifyExotelToken(request, env)) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }
      const state = await readState(env);
      if (state.call_control_mode === "off" && !state.busy) {
        return jsonResponse(
          {
            status: "skip",
            action: "hangup",
            call_control_mode: "off",
            busy: false,
          },
          302
        );
      }
      return jsonResponse(
        {
          status: "ok",
          action: "answer",
          call_control_mode: state.call_control_mode,
          busy: state.busy,
          call_mode: state.call_mode,
          greeting: state.voicemail_prompt || state.greeting || DEFAULT_STATE.voicemail_prompt,
        },
        200
      );
    }

    // --- Webhook 8: Exotel Voicemail Receiver (GET/POST /webhook/exotel-voicemail) ---
    // Accepts Exotel Voicemail/Passthru params, deduplicates via KV voicemail:<CallSid>,
    // downloads trusted Exotel recording audio for Gemini Indian-English transcription + P1-P4 summary,
    // redacts secrets before saving & Telegram, and updates /app Inbox + Tasks.
    if (path === "/webhook/exotel-voicemail" && (request.method === "GET" || request.method === "POST")) {
      if (!verifyExotelToken(request, env)) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }
      const bodyParams = request.method === "POST" ? await parseRequestBody(request) : {};
      const params = { ...bodyParams };
      for (const [k, v] of url.searchParams.entries()) {
        if (k !== "token" && params[k] === undefined) params[k] = v;
      }

      const callSid = String(params.CallSid || params.call_sid || params.RecordingSid || "").trim().slice(0, 96);
      if (!callSid) {
        return jsonResponse({ status: "error", error: "validation_error", message: "CallSid is required." }, 400);
      }

      const dedupeKey = `${VOICEMAIL_KEY_PREFIX}${callSid}`;
      const existingVm = await readKVJson(env, dedupeKey, null);
      if (existingVm) {
        return jsonResponse({
          status: "ok",
          deduplicated: true,
          call_sid: callSid,
          call_id: existingVm.id || "",
        });
      }

      const callerNumber = String(params.From || params.CallFrom || params.from || "Unknown").trim().slice(0, 40);
      const durationSec = Math.max(
        0,
        Math.min(600, Number(params.RecordingDuration || params.DialCallDuration || params.duration || 0) || 0)
      );
      const recordingUrl = String(params.RecordingUrl || params.recording_url || "").trim().slice(0, 400);

      let analysis = null;
      if (recordingUrl && isAllowedRecordingUrl(recordingUrl)) {
        try {
          const audioResp = await fetch(recordingUrl, { signal: AbortSignal.timeout(10000) });
          if (audioResp.ok) {
            const buf = await audioResp.arrayBuffer();
            if (buf.byteLength > 256 && buf.byteLength <= 4 * 1024 * 1024) {
              const rawMime = (audioResp.headers.get("content-type") || "audio/mpeg").split(";")[0].trim().toLowerCase();
              const mimeType = rawMime.startsWith("audio/") ? rawMime : "audio/mpeg";
              analysis = await analyzeAudioVoicemailWithGemini({
                env,
                audioBytes: new Uint8Array(buf),
                mimeType,
                callerNumber,
              });
            }
          }
        } catch {
          // Fall back safely to 0-token missed-call notice
        }
      }

      if (!analysis) {
        analysis = {
          caller_name: callerNumber || "Unknown caller",
          summary:
            durationSec > 0
              ? `Voice message received (${durationSec}s) — tap audio to listen.`
              : "Missed call via Exotel (no voice message left).",
          priority: "P3",
          category: "personal",
          task_title: "",
        };
      }

      const finalSummary = redactSecrets(String(analysis.summary || "").slice(0, 320));
      let autoTask = null;
      if (analysis.task_title && ["task", "date", "business"].includes(analysis.category)) {
        const existingTasks = await readTasks(env);
        const taskTitle = `[${analysis.priority}] ${redactSecrets(analysis.task_title).slice(0, 140)}`;
        if (!existingTasks.some((t) => !t.done && t.title === taskTitle)) {
          autoTask = {
            id: makeId("task"),
            title: taskTitle,
            done: false,
            created_at: new Date().toISOString(),
          };
          await writeKVJson(env, TASKS_KEY, [autoTask, ...existingTasks].slice(0, MAX_TASKS));
        }
      }

      const record = {
        id: makeId("vm"),
        call_sid: callSid,
        source: "voicemail",
        caller_name: redactSecrets(analysis.caller_name || callerNumber).slice(0, 60),
        caller_number: callerNumber,
        urgency: analysis.priority === "P1" || analysis.priority === "P2" ? "urgent" : "normal",
        priority: analysis.priority,
        category: analysis.category,
        auto_task_added: Boolean(autoTask),
        callback_time: "Not specified",
        line_label: "Exotel Voicemail",
        summary: finalSummary,
        recording_url: isAllowedRecordingUrl(recordingUrl) ? recordingUrl : "",
        done: false,
        timestamp: new Date().toISOString(),
      };

      if (env.CALL_STATE) {
        await env.CALL_STATE.put(dedupeKey, JSON.stringify(record), { expirationTtl: VOICEMAIL_DEDUPE_TTL_SECS });
      }
      await appendCallRecord(env, record);

      let telegramNotified = false;
      if (analysis.priority !== "P4" && analysis.category !== "spam") {
        const badge =
          analysis.priority === "P1"
            ? "🚨 [P1 VERY URGENT CALL — INFORM SIR NOW]"
            : analysis.priority === "P2"
              ? "⚠️ [P2 URGENT CALL]"
              : `📞 [${analysis.priority} Exotel Voicemail]`;
        const lines = [
          badge,
          `Caller: ${record.caller_name} (${callerNumber})`,
          `Priority: ${analysis.priority} · Category: ${analysis.category.toUpperCase()}`,
          `Summary: ${finalSummary}`,
        ];
        if (autoTask) lines.push(`✅ Auto-added to Tasks: ${autoTask.title}`);
        const tg = await sendTelegramMessage(env, redactSecrets(lines.join("\n")));
        telegramNotified = Boolean(tg.ok);
      }

      return jsonResponse({
        status: "ok",
        deduplicated: false,
        call_sid: callSid,
        call_id: record.id,
        priority: record.priority,
        category: record.category,
        auto_task_added: Boolean(autoTask),
        telegram_notified: telegramNotified,
      });
    }

    if (request.method !== "POST") {
      return jsonResponse({ status: "error", error: "method_not_allowed" }, 405);
    }

    // --- Webhook 0: PC Jarvis Heartbeat & Command Queue Poll (X-Jarvis-Secret) ---
    if (path === "/webhook/jarvis-pc-heartbeat") {
      if (!verifyHeaderSecret(request, "X-Jarvis-Secret", env.JARVIS_WEBHOOK_SECRET)) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }
      const body = await parseRequestBody(request);
      const hb = { ts: Date.now(), host: String(body.host || "windows-pc").slice(0, 60) };
      await writeKVJson(env, PC_HEARTBEAT_KEY, hb);
      const queue = await readPcQueue(env);
      if (body.drain && queue.length > 0) {
        await writeKVJson(env, PC_QUEUE_KEY, []);
      }
      return jsonResponse({ status: "ok", online: true, queued_commands: queue });
    }

    // --- Webhook 1: Busy Mode & Call Control sync (from Jarvis PC / Telegram) ---
    if (path === "/webhook/jarvis-call-busy") {
      if (!verifyHeaderSecret(request, "X-Jarvis-Secret", env.JARVIS_WEBHOOK_SECRET)) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }
      const body = await parseRequestBody(request);
      const existing = await readState(env);
      const action = String(body.action || "set_busy_mode").trim().toLowerCase();

      if (action === "get_busy_mode" || action === "get_call_mode") {
        const calls = await readCalls(env);
        const unreadVoicemails = calls
          .filter((c) => !c.done && (c.source === "voicemail" || c.source === "voicemail_webhook"))
          .slice(0, 10)
          .map((c) => ({
            id: c.id,
            call_sid: c.call_sid || "",
            caller_name: c.caller_name || c.caller_number || "Unknown",
            caller_number: c.caller_number || "",
            priority: c.priority || "P3",
            category: c.category || "personal",
            summary: c.summary || "",
            timestamp: c.timestamp || "",
          }));
        return jsonResponse({
          status: "ok",
          action,
          ...existing,
          unread_voicemails: unreadVoicemails,
          unread_voicemail_count: unreadVoicemails.length,
        });
      }

      const nextState = mergeCallState(existing, body);
      await writeKVJson(env, STATE_KEY, nextState);
      return jsonResponse({ status: "ok", action, ...nextState });
    }

    // --- Webhook 2: ElevenLabs Pre-Call (Conversation Initiation Client Data) ---
    if (path === "/webhook/jarvis-call-precheck") {
      if (!verifyHeaderSecret(request, "X-Call-Webhook-Secret", env.CALL_WEBHOOK_SECRET)) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }
      const state = await readState(env);
      const body = await parseRequestBody(request);
      const callerId = String(body.caller_id || body.from || body.From || "Unknown").trim();

      return jsonResponse({
        type: "conversation_initiation_client_data",
        dynamic_variables: {
          busy_mode: state.busy ? "true" : "false",
          call_control_mode: state.call_control_mode || "off",
          busy_reason: state.reason || "currently unavailable",
          ring_seconds: state.ring_seconds,
          answer_immediately: state.answer_immediately ? "true" : "false",
          call_mode: state.call_mode || "elevenlabs",
          greeting: state.greeting,
          caller_number: callerId,
        },
        conversation_config_override: {
          agent: {
            first_message: state.greeting,
          },
        },
      });
    }

    // --- Webhook 3: ElevenLabs Post-Call Summary -> KV Inbox + Telegram Backup ---
    if (path === "/webhook/jarvis-call-summary") {
      if (!verifyHeaderSecret(request, "X-Call-Webhook-Secret", env.CALL_WEBHOOK_SECRET)) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }
      const body = await parseRequestBody(request);
      const data = body.data || body;
      const extracted = data.analysis?.data_collection_results || {};

      const callerName = String(
        extracted.caller_name?.value || body.caller_name || "Unknown caller"
      ).trim();
      const callerNumber = String(
        extracted.callback_number?.value ||
          data.metadata?.phone_call?.external_number ||
          body.caller_number ||
          body.from ||
          "Hidden"
      ).trim();
      const rawUrgency = String(extracted.urgency?.value || body.urgency || "normal")
        .trim()
        .toLowerCase();
      const urgency = ["urgent", "normal", "spam"].includes(rawUrgency) ? rawUrgency : "normal";
      const summary = redactSecrets(
        extracted.message?.value ||
          data.analysis?.transcript_summary ||
          body.summary ||
          body.message ||
          "No message left."
      );
      const callbackTime = String(
        extracted.callback_time?.value || body.callback_time || "Not specified"
      ).trim();
      const lineLabel = String(body.line_label || "Business").trim();

      if (urgency === "spam") {
        return jsonResponse({
          status: "ok",
          notified: false,
          reason: "spam_suppressed",
          caller_number: callerNumber,
        });
      }

      const analysis = await analyzeIncomingCallWithGemini({
        env,
        transcript: summary,
        callerNumber,
        callerName: callerName !== "Unknown caller" ? callerName : "",
      });
      const priority = urgency === "urgent" && analysis.priority !== "P1" ? "P2" : analysis.priority;
      const finalSummary = redactSecrets(analysis.summary || summary);
      let autoTask = null;
      if (analysis.task_title && ["task", "date", "business"].includes(analysis.category)) {
        const existingTasks = await readTasks(env);
        autoTask = {
          id: makeId("task"),
          title: `[${priority}] ${analysis.task_title}`,
          done: false,
          created_at: new Date().toISOString(),
        };
        await writeKVJson(env, TASKS_KEY, [autoTask, ...existingTasks].slice(0, MAX_TASKS));
      }

      const callRecord = {
        id: makeId("call"),
        source: "elevenlabs",
        caller_name: analysis.caller_name || callerName,
        caller_number: callerNumber,
        urgency,
        priority,
        category: analysis.category,
        auto_task_added: Boolean(autoTask),
        callback_time: callbackTime,
        line_label: lineLabel,
        summary: finalSummary,
        recording_url: "",
        done: false,
        timestamp: new Date().toISOString(),
      };
      await appendCallRecord(env, callRecord);

      if (priority === "P4" || analysis.category === "spam") {
        return jsonResponse({ status: "ok", notified: false, saved_to_inbox: true, priority: "P4", reason: "low_priority_silent" });
      }

      const badge = priority === "P1" ? "🚨 [P1 VERY URGENT CALL]" : priority === "P2" ? "⚠️ [P2 URGENT CALL]" : `📞 [${priority} Missed Call]`;
      const msgLines = [
        `${badge} — Handled by Jarvis (${lineLabel})`,
        `Caller: ${callRecord.caller_name} (${callerNumber})`,
        `Priority: ${priority} · Category: ${analysis.category.toUpperCase()}`,
        `Summary: ${finalSummary}`,
      ];
      if (autoTask) msgLines.push(`✅ Auto-added to Tasks: ${autoTask.title}`);
      const msg = msgLines.join("\n");

      const tg = await sendTelegramMessage(env, msg);
      if (!tg.ok) {
        return jsonResponse(
          { status: "error", error: "upstream_error", saved_to_inbox: true, message: tg.error },
          502
        );
      }
      return jsonResponse({
        status: "ok",
        notified: true,
        saved_to_inbox: true,
        call_id: callRecord.id,
        priority,
        category: analysis.category,
        auto_task_added: Boolean(autoTask),
        caller_name: callRecord.caller_name,
      });
    }

    // --- Webhook 6: Primary Low-Cost HMAC-Verified Voicemail Endpoint (POST /webhooks/voicemail) ---
    // Legacy alias: /webhook/jarvis-call-voicemail remains active for Twilio <Record> form callbacks.
    if (path === "/webhooks/voicemail") {
      const rawBodyText = await request.text();
      const sigHeader =
        request.headers.get("X-Jarvis-Signature") ||
        request.headers.get("X-Webhook-Signature") ||
        "";
      const validSig = await verifyHmacSha256(rawBodyText, sigHeader, env.VOICEMAIL_HMAC_SECRET);
      if (!validSig) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }

      let body = {};
      const ct = (request.headers.get("content-type") || "").toLowerCase();
      if (ct.includes("application/x-www-form-urlencoded")) {
        const params = new URLSearchParams(rawBodyText);
        for (const [k, v] of params.entries()) body[k] = v;
      } else {
        try {
          body = JSON.parse(rawBodyText || "{}") || {};
        } catch {
          return jsonResponse({ status: "error", error: "invalid_json" }, 400);
        }
      }

      const callSid = String(body.call_sid || body.CallSid || body.RecordingSid || "").trim().slice(0, 96);
      if (!callSid) {
        return jsonResponse({ status: "error", error: "validation_error", message: "call_sid is required." }, 400);
      }

      // KV idempotency gate: voicemail:<call_sid>
      const dedupeKey = `${VOICEMAIL_KEY_PREFIX}${callSid}`;
      const existingVm = await readKVJson(env, dedupeKey, null);
      if (existingVm) {
        return jsonResponse({
          status: "ok",
          deduplicated: true,
          call_sid: callSid,
          call_id: existingVm.id || "",
        });
      }

      const callerNumber = String(body.from || body.From || body.caller_number || "Unknown").trim().slice(0, 40);
      const rawCallerName = String(body.caller_name || "").trim().slice(0, 60);
      const durationSec = Math.max(0, Math.min(600, Number(body.duration || body.RecordingDuration || 0) || 0));
      const recordingUrl = String(body.recording_url || body.RecordingUrl || "").trim().slice(0, 300);

      // Guardrail 3: Bound input length & redact secrets/PII BEFORE both Gemini and Telegram
      const boundedTranscript = String(body.transcript || body.TranscriptionText || "").trim().slice(0, MAX_INBOUND_TEXT_CHARS);
      const boundedSummary = String(body.summary || "").trim().slice(0, MAX_INBOUND_TEXT_CHARS);
      const redactedInput = redactSecrets(boundedTranscript || boundedSummary);

      // Guardrail 1: Skip analyzeIncomingCallWithGemini() when both transcript & summary are empty (0-token fallback)
      let analysis;
      if (!redactedInput) {
        analysis = {
          caller_name: rawCallerName || callerNumber || "Unknown caller",
          summary: durationSec > 0 ? `Missed call / voice note (${durationSec}s, no transcript).` : "Missed call (no message left).",
          priority: "P3",
          category: "personal",
          task_title: "",
        };
      } else {
        analysis = await analyzeIncomingCallWithGemini({
          env,
          transcript: redactedInput,
          callerNumber,
          callerName: rawCallerName,
        });
      }

      const finalSummary = redactSecrets(String(analysis.summary || "").slice(0, 320));
      let autoTask = null;
      if (redactedInput && analysis.task_title && ["task", "date", "business"].includes(analysis.category)) {
        const existingTasks = await readTasks(env);
        const taskTitle = `[${analysis.priority}] ${redactSecrets(analysis.task_title).slice(0, 140)}`;
        if (!existingTasks.some((t) => !t.done && t.title === taskTitle)) {
          autoTask = {
            id: makeId("task"),
            title: taskTitle,
            done: false,
            created_at: new Date().toISOString(),
          };
          await writeKVJson(env, TASKS_KEY, [autoTask, ...existingTasks].slice(0, MAX_TASKS));
        }
      }

      const record = {
        id: makeId("vm"),
        call_sid: callSid,
        source: "voicemail",
        caller_name: redactSecrets(analysis.caller_name || rawCallerName || callerNumber).slice(0, 60),
        caller_number: callerNumber,
        urgency: analysis.priority === "P1" || analysis.priority === "P2" ? "urgent" : "normal",
        priority: analysis.priority,
        category: analysis.category,
        auto_task_added: Boolean(autoTask),
        callback_time: "Not specified",
        line_label: "Voicemail",
        summary: finalSummary,
        recording_url: recordingUrl,
        done: false,
        timestamp: new Date().toISOString(),
      };

      if (env.CALL_STATE) {
        await env.CALL_STATE.put(dedupeKey, JSON.stringify(record), { expirationTtl: VOICEMAIL_DEDUPE_TTL_SECS });
      }
      await appendCallRecord(env, record);

      let telegramNotified = false;
      if (analysis.priority !== "P4" && analysis.category !== "spam") {
        const badge =
          analysis.priority === "P1"
            ? "🚨 [P1 VERY URGENT VOICEMAIL]"
            : analysis.priority === "P2"
              ? "⚠️ [P2 URGENT VOICEMAIL]"
              : `📞 [${analysis.priority} Voicemail]`;
        const lines = [
          badge,
          `Caller: ${record.caller_name} (${callerNumber})`,
          `Priority: ${analysis.priority} · Category: ${analysis.category.toUpperCase()}`,
          `Summary: ${finalSummary}`,
        ];
        if (autoTask) lines.push(`✅ Auto-added to Tasks: ${autoTask.title}`);
        const tg = await sendTelegramMessage(env, redactSecrets(lines.join("\n")));
        telegramNotified = Boolean(tg.ok);
      }

      return jsonResponse({
        status: "ok",
        deduplicated: false,
        call_sid: callSid,
        call_id: record.id,
        priority: record.priority,
        category: record.category,
        auto_task_added: Boolean(autoTask),
        telegram_notified: telegramNotified,
      });
    }

    // --- Webhook 4: Twilio Incoming Call -> Strictly obeys Call Control ON/OFF + Zero-Token Voicemail Switchback ---
    if (path === "/webhook/jarvis-twilio-voice") {
      if (!verifyWebhookQueryToken(request, env)) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }
      const state = await readState(env);
      const forceDemo = url.searchParams.get("demo") === "1";
      // Enforce golden rule: if Call Control is OFF, Jarvis does NOT lift the call (rejects cleanly without answering)
      if (!forceDemo && state.call_control_mode === "off" && !state.busy) {
        return xmlResponse(`<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n  <Reject reason="busy" />\n</Response>`, 200);
      }

      const promptText = escapeXml(state.voicemail_prompt || DEFAULT_STATE.voicemail_prompt);
      const tokenParam = encodeURIComponent(String(env.TWILIO_WEBHOOK_TOKEN || "").trim());
      const voicemailUrl = escapeXml(`${url.origin}/webhook/jarvis-call-voicemail?token=${tokenParam}`);

      const twiml = `<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Say voice="Polly.Matthew">${promptText}</Say>
  <Record maxLength="60" playBeep="true" transcribe="true" action="${voicemailUrl}" method="POST" transcribeCallback="${voicemailUrl}" />
  <Say voice="Polly.Matthew">I did not catch a message. Goodbye.</Say>
  <Hangup />
</Response>`;
      return xmlResponse(twiml, 200);
    }

    // --- Webhook 5: Twilio Voicemail Receiver -> Deduplicated KV Inbox + Gemini P1-P4 + Auto-Task + Telegram ---
    if (path === "/webhook/jarvis-call-voicemail") {
      if (!verifyWebhookQueryToken(request, env)) {
        return jsonResponse({ status: "error", error: "unauthorized" }, 401);
      }
      const body = await parseRequestBody(request);
      const callSid = String(body.CallSid || body.RecordingSid || "").trim();
      const callerNumber = String(body.From || body.caller_number || "Unknown").trim();
      const durationSec = Number(body.RecordingDuration || 0);
      const recordingUrl = String(body.RecordingUrl || "").trim();
      const rawTranscript = String(body.TranscriptionText || "").trim();
      const transcriptionStatus = String(body.TranscriptionStatus || "").trim().toLowerCase();
      const isTranscribeCallback = Boolean(rawTranscript || transcriptionStatus);

      // Ignore accidental/silent <2s hangups on initial action callback
      if (!isTranscribeCallback && durationSec < 2 && !rawTranscript) {
        return xmlResponse(`<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n  <Hangup />\n</Response>`, 200);
      }

      const audioMp3 = recordingUrl ? `${recordingUrl}.mp3` : "";

      // Phase A: Initial <Record action> callback (before transcription arrives) -> save pending record, say Goodbye, do NOT duplicate Telegram alert yet
      if (!isTranscribeCallback) {
        await appendCallRecord(env, {
          id: makeId("vm"),
          call_sid: callSid,
          source: "voicemail",
          caller_name: callerNumber,
          caller_number: callerNumber,
          urgency: "normal",
          priority: "P3",
          category: "personal",
          auto_task_added: false,
          callback_time: "Not specified",
          line_label: "Jarvis Call Summary",
          summary: `Voice message received (${durationSec}s) — summarizing transcript...`,
          recording_url: audioMp3,
          done: false,
          timestamp: new Date().toISOString(),
        });
        return xmlResponse(
          `<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n  <Say voice="Polly.Matthew">Thank you, I have saved your message and will pass it to Abhijith. Goodbye.</Say>\n  <Hangup />\n</Response>`,
          200
        );
      }

      // Phase B: transcribeCallback arrived (or direct transcript test) -> Gemini P1-P4 analysis, upsert same call_sid, auto-task, single Telegram alert
      const redactedInput = rawTranscript ? redactSecrets(rawTranscript) : "";
      const analysis = await analyzeIncomingCallWithGemini({
        env,
        transcript: redactedInput,
        callerNumber,
      });
      const finalSummary = redactedInput
        ? redactSecrets(analysis.summary)
        : `Voice message received (${durationSec || "?"}s). Transcription unavailable — tap audio to listen.`;

      let autoTask = null;
      if (redactedInput && analysis.task_title && ["task", "date", "business"].includes(analysis.category)) {
        const existingTasks = await readTasks(env);
        const taskTitle = `[${analysis.priority}] ${analysis.task_title}`;
        const alreadyExists = existingTasks.some((t) => !t.done && t.title === taskTitle);
        if (!alreadyExists) {
          autoTask = {
            id: makeId("task"),
            title: taskTitle,
            done: false,
            created_at: new Date().toISOString(),
          };
          await writeKVJson(env, TASKS_KEY, [autoTask, ...existingTasks].slice(0, MAX_TASKS));
        }
      }

      await appendCallRecord(env, {
        id: makeId("vm"),
        call_sid: callSid,
        source: "voicemail",
        caller_name: analysis.caller_name || callerNumber,
        caller_number: callerNumber,
        urgency: analysis.priority === "P1" || analysis.priority === "P2" ? "urgent" : "normal",
        priority: analysis.priority,
        category: analysis.category,
        auto_task_added: Boolean(autoTask),
        callback_time: "Not specified",
        line_label: "Jarvis Call Summary",
        summary: finalSummary,
        recording_url: audioMp3,
        done: false,
        timestamp: new Date().toISOString(),
      });

      if (analysis.priority !== "P4" && analysis.category !== "spam") {
        const badge =
          analysis.priority === "P1"
            ? "🚨 [P1 VERY URGENT CALL — INFORM SIR NOW]"
            : analysis.priority === "P2"
              ? "⚠️ [P2 URGENT CALL]"
              : `📞 [${analysis.priority} Call Summary]`;
        const lines = [
          badge,
          `Caller: ${analysis.caller_name || callerNumber} (${callerNumber})`,
          `Priority: ${analysis.priority} · Category: ${analysis.category.toUpperCase()}`,
          `Summary: ${finalSummary}`,
        ];
        if (autoTask) lines.push(`✅ Auto-added to Tasks: ${autoTask.title}`);
        if (audioMp3 && !redactedInput) lines.push(`Audio: ${audioMp3}`);
        await sendTelegramMessage(env, lines.join("\n"));
      }

      return xmlResponse(`<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n  <Hangup />\n</Response>`, 200);
    }

    return jsonResponse({ status: "error", error: "not_found", path }, 404);
  },
};
