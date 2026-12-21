/**
 * Jarvis Mobile Companion PWA UI (Holographic HUD v2)
 * Features:
 * - Animated Jarvis Arc-Reactor Orb + Sci-Fi Grid Glassmorphism HUD
 * - Built-in Voice Assistant (Web Speech STT + Spoken Summary TTS + Text fallback)
 * - Smart PC Control detection: checks live PC Jarvis heartbeat; queues commands when PC is offline
 * - Call Control ON/OFF (OFF / Decline-to-Jarvis / Busy All) + ElevenLabs / Voicemail (0 tokens) switchback
 * - Missed Calls & Voicemails Inbox + 24/7 Cloud Quick Tasks + Telegram Notification Test
 */

export const APP_ICON_SVG = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 192 192">
  <defs>
    <radialGradient id="g" cx="50%" cy="40%" r="60%">
      <stop offset="0%" stop-color="#00e5ff"/>
      <stop offset="55%" stop-color="#1d4ed8"/>
      <stop offset="100%" stop-color="#020612"/>
    </radialGradient>
  </defs>
  <rect width="192" height="192" rx="44" fill="#020612"/>
  <circle cx="96" cy="96" r="68" fill="none" stroke="#00e5ff" stroke-opacity="0.35" stroke-width="3" stroke-dasharray="18 10"/>
  <circle cx="96" cy="96" r="54" fill="none" stroke="#38bdf8" stroke-opacity="0.55" stroke-width="2"/>
  <circle cx="96" cy="96" r="42" fill="url(#g)"/>
  <text x="96" y="109" text-anchor="middle" font-family="Segoe UI, Inter, sans-serif" font-weight="700" font-size="42" fill="#e6f4ff">J</text>
</svg>`;

export const MANIFEST_JSON = JSON.stringify(
  {
    name: "J.A.R.V.I.S. Mobile Companion",
    short_name: "Jarvis",
    description: "24/7 Voice Assistant, Call Control, Missed Call Summaries, and Quick Tasks for Jarvis.",
    start_url: "/app",
    scope: "/",
    display: "standalone",
    background_color: "#020612",
    theme_color: "#020612",
    icons: [
      {
        src: "/icon.svg",
        sizes: "any",
        type: "image/svg+xml",
        purpose: "any maskable",
      },
    ],
  },
  null,
  2
);

export const SERVICE_WORKER_JS = `const CACHE_NAME = 'jarvis-pwa-v2';
const SHELL_URLS = ['/app', '/manifest.json', '/icon.svg'];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_URLS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/webhook/')) {
    return;
  }
  event.respondWith(fetch(event.request).catch(() => caches.match(event.request)));
});

self.addEventListener('push', (event) => {
  let payload = { title: 'Jarvis Alert', body: 'New update from Jarvis.' };
  try {
    if (event.data) payload = Object.assign(payload, event.data.json());
  } catch {}
  event.waitUntil(
    self.registration.showNotification(payload.title, {
      body: payload.body,
      icon: '/icon.svg',
      badge: '/icon.svg',
      data: { url: '/app' },
    })
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  event.waitUntil(clients.openWindow('/app'));
});
`;

export const APP_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="theme-color" content="#020612" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <link rel="manifest" href="/manifest.json" />
  <link rel="icon" href="/icon.svg" type="image/svg+xml" />
  <title>J.A.R.V.I.S. — Holographic Mobile HUD</title>
  <style>
    :root {
      --bg-deep: #020612;
      --glass-card: rgba(8, 20, 44, 0.72);
      --glass-border: rgba(56, 189, 248, 0.24);
      --glass-hi: rgba(186, 230, 253, 0.14);
      --text: #e6f4ff;
      --muted: #84a5c7;
      --cyan: #00e5ff;
      --blue: #1d4ed8;
      --green: #22c55e;
      --amber: #f59e0b;
      --red: #f87171;
      --radius: 18px;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; -webkit-tap-highlight-color: transparent; }
    html, body {
      min-height: 100vh;
      background-color: var(--bg-deep);
      color: var(--text);
      font-family: "Segoe UI", "Inter", system-ui, -apple-system, sans-serif;
      -webkit-font-smoothing: antialiased;
    }
    body {
      position: relative;
      background:
        radial-gradient(ellipse 85% 50% at 50% 0%, rgba(0, 212, 255, 0.2), transparent 65%),
        radial-gradient(ellipse 60% 45% at 12% 82%, rgba(29, 78, 216, 0.24), transparent 65%),
        linear-gradient(170deg, #040b1d 0%, #020612 58%, #050f24 100%);
    }
    body::before {
      content: "";
      position: fixed; inset: 0; pointer-events: none; z-index: 0;
      background-image:
        linear-gradient(rgba(56, 189, 248, 0.04) 1px, transparent 1px),
        linear-gradient(90deg, rgba(56, 189, 248, 0.04) 1px, transparent 1px);
      background-size: 34px 34px;
      mask-image: radial-gradient(circle at 50% 20%, rgba(0,0,0,0.9), transparent 80%);
    }
    .app-shell {
      position: relative; z-index: 1;
      max-width: 520px; margin: 0 auto;
      padding: 14px 14px 96px;
      display: flex; flex-direction: column; gap: 14px;
    }
    .topbar {
      display: flex; align-items: center; justify-content: space-between;
      padding: 10px 14px; border-radius: var(--radius);
      background: var(--glass-card);
      border: 1px solid var(--glass-border);
      box-shadow: inset 0 1px 0 var(--glass-hi), 0 10px 30px rgba(0, 0, 0, 0.35);
      backdrop-filter: blur(16px);
    }
    .brand { display: flex; align-items: center; gap: 10px; }
    .brand-title { font-weight: 800; letter-spacing: 0.14em; font-size: 13px; color: #ffffff; }
    .brand-sub { font-size: 11px; color: var(--muted); }
    .pill {
      font-size: 10px; font-weight: 700; padding: 4px 9px;
      border-radius: 999px; border: 1px solid var(--glass-border);
      color: var(--cyan); background: rgba(0, 229, 255, 0.08);
      letter-spacing: 0.06em; text-transform: uppercase;
    }
    .pill.busy { color: var(--red); border-color: rgba(248,113,113,0.45); background: rgba(248,113,113,0.12); }
    .pill.decline { color: var(--amber); border-color: rgba(245,158,11,0.45); background: rgba(245,158,11,0.12); }
    .pill.online { color: var(--green); border-color: rgba(34,197,94,0.45); background: rgba(34,197,94,0.12); }
    .pill.offline { color: var(--muted); border-color: rgba(132,165,199,0.3); background: rgba(132,165,199,0.08); }

    /* 3D Realistic Holographic Arc-Reactor Voice Orb Hero */
    .hero-card {
      background:
        radial-gradient(ellipse 90% 60% at 50% 0%, rgba(0, 229, 255, 0.16), transparent 65%),
        linear-gradient(160deg, rgba(12, 30, 64, 0.84), rgba(3, 10, 24, 0.92));
      border: 1px solid rgba(0, 229, 255, 0.36);
      border-radius: 26px;
      padding: 22px 16px 18px;
      box-shadow:
        inset 0 1px 0 rgba(224, 247, 255, 0.25),
        inset 0 -18px 34px rgba(0, 0, 0, 0.45),
        0 24px 54px rgba(0, 8, 28, 0.72),
        0 0 36px rgba(0, 229, 255, 0.12);
      backdrop-filter: blur(20px);
      display: flex; flex-direction: column; align-items: center; gap: 14px;
      text-align: center;
    }
    .orb-stage-3d {
      position: relative; width: 132px; height: 132px;
      perspective: 680px;
      display: flex; align-items: center; justify-content: center;
    }
    .orb-stage-3d::after {
      content: ""; position: absolute; bottom: -4px; width: 84px; height: 14px;
      border-radius: 50%;
      background: radial-gradient(ellipse at center, rgba(0, 229, 255, 0.45), transparent 72%);
      filter: blur(6px);
      pointer-events: none;
    }
    .orb-btn {
      position: relative; width: 120px; height: 120px; border-radius: 50%;
      border: none; background: transparent; cursor: pointer;
      transform-style: preserve-3d;
      display: flex; align-items: center; justify-content: center;
      transition: transform 0.25s ease;
    }
    .orb-btn:active { transform: scale(0.95); }
    .gyro-ring {
      position: absolute; inset: 0; border-radius: 50%;
      pointer-events: none;
    }
    .gyro-a {
      border: 2px solid rgba(0, 229, 255, 0.52);
      box-shadow: 0 0 16px rgba(0, 229, 255, 0.35), inset 0 0 12px rgba(0, 229, 255, 0.2);
      animation: gyroA 9s linear infinite;
    }
    .gyro-b {
      inset: 8px;
      border: 1.5px dashed rgba(125, 211, 252, 0.7);
      animation: gyroB 13s linear infinite reverse;
    }
    .gyro-c {
      inset: 16px;
      border: 1.5px solid rgba(56, 189, 248, 0.55);
      animation: gyroC 7s linear infinite;
    }
    .orb-core {
      position: relative; width: 70px; height: 70px; border-radius: 50%;
      background:
        radial-gradient(circle at 30% 24%, rgba(255,255,255,0.95) 0%, rgba(165,243,252,0.85) 14%, #00e5ff 36%, #1d4ed8 72%, #02081c 100%);
      box-shadow:
        0 0 34px rgba(0, 229, 255, 0.78),
        0 12px 24px rgba(0, 0, 0, 0.65),
        inset -10px -12px 22px rgba(2, 6, 23, 0.78),
        inset 6px 6px 14px rgba(224, 247, 255, 0.55);
      display: flex; align-items: center; justify-content: center;
      font-size: 24px; color: #020612;
      transition: transform 0.25s ease, box-shadow 0.25s ease;
    }
    .orb-core::before {
      content: ""; position: absolute; top: 8px; left: 14px;
      width: 24px; height: 12px; border-radius: 50%;
      background: linear-gradient(180deg, rgba(255,255,255,0.85), rgba(255,255,255,0));
      transform: rotate(-22deg); pointer-events: none;
    }
    .orb-btn.listening .orb-core {
      transform: scale(1.1);
      box-shadow: 0 0 50px rgba(0, 229, 255, 0.98), inset -8px -10px 18px rgba(2,6,23,0.6);
    }
    .orb-btn.listening .gyro-a { animation-duration: 2.2s; border-color: #a5f3fc; }
    .orb-btn.busy .orb-core {
      background: radial-gradient(circle at 30% 24%, #fff1f2 0%, #fda4af 18%, #ef4444 45%, #7f1d1d 85%, #1c0505 100%);
      box-shadow: 0 0 34px rgba(248,113,113,0.75), 0 12px 24px rgba(0,0,0,0.65);
    }
    @keyframes gyroA {
      0% { transform: rotateX(68deg) rotateY(16deg) rotateZ(0deg); }
      100% { transform: rotateX(68deg) rotateY(16deg) rotateZ(360deg); }
    }
    @keyframes gyroB {
      0% { transform: rotateX(64deg) rotateY(-42deg) rotateZ(0deg); }
      100% { transform: rotateX(64deg) rotateY(-42deg) rotateZ(360deg); }
    }
    @keyframes gyroC {
      0% { transform: rotateX(28deg) rotateY(66deg) rotateZ(0deg); }
      100% { transform: rotateX(28deg) rotateY(66deg) rotateZ(360deg); }
    }
    .eq-bars { display: flex; align-items: flex-end; justify-content: center; gap: 4px; height: 16px; opacity: 0.3; transition: opacity 0.2s; }
    .eq-bars.active { opacity: 1; }
    .eq-bars span { width: 3px; height: 5px; border-radius: 3px; background: var(--cyan); }
    .eq-bars.active span { animation: eqPulse 0.65s ease-in-out infinite alternate; }
    .eq-bars.active span:nth-child(2) { animation-delay: 0.12s; }
    .eq-bars.active span:nth-child(3) { animation-delay: 0.24s; }
    .eq-bars.active span:nth-child(4) { animation-delay: 0.36s; }
    .eq-bars.active span:nth-child(5) { animation-delay: 0.18s; }
    @keyframes eqPulse { from { height: 4px; } to { height: 16px; } }

    .reply-box {
      width: 100%; text-align: left;
      padding: 11px 13px; border-radius: 14px;
      background: rgba(2, 8, 22, 0.72);
      border: 1px solid rgba(0, 229, 255, 0.22);
      font-size: 13px; line-height: 1.5; color: #dff4ff;
      min-height: 44px;
    }

    .card {
      background: var(--glass-card);
      border: 1px solid var(--glass-border);
      border-radius: var(--radius);
      padding: 15px;
      box-shadow: inset 0 1px 0 var(--glass-hi), 0 10px 28px rgba(0, 0, 0, 0.32);
      backdrop-filter: blur(14px);
      display: flex; flex-direction: column; gap: 12px;
    }
    .card-title { font-size: 12px; text-transform: uppercase; letter-spacing: 0.1em; color: var(--cyan); font-weight: 700; }
    .muted { color: var(--muted); font-size: 13px; line-height: 1.45; }
    .row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .switch {
      position: relative; width: 52px; height: 28px; border-radius: 999px;
      background: rgba(132,165,199,0.28); border: 1px solid var(--glass-border);
      cursor: pointer; transition: 0.2s; flex-shrink: 0;
    }
    .switch.on { background: rgba(0, 229, 255, 0.35); border-color: var(--cyan); }
    .switch::after {
      content: ""; position: absolute; top: 3px; left: 3px;
      width: 20px; height: 20px; border-radius: 50%; background: #e6f4ff; transition: 0.2s;
    }
    .switch.on::after { transform: translateX(24px); background: var(--cyan); }
    .seg-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
    .seg-2 { display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; }
    .btn {
      border: 1px solid var(--glass-border);
      background: rgba(12, 28, 58, 0.78);
      color: var(--text);
      padding: 10px 12px; border-radius: 12px;
      font-size: 13px; font-weight: 600; cursor: pointer;
      text-align: center; text-decoration: none;
      display: inline-flex; align-items: center; justify-content: center; gap: 6px;
      transition: border-color 0.15s, background 0.15s;
    }
    .btn.active, .btn.primary {
      border-color: var(--cyan);
      background: rgba(0, 229, 255, 0.16);
      color: #ffffff;
      box-shadow: 0 0 14px rgba(0, 229, 255, 0.18);
    }
    .btn.danger { border-color: rgba(248,113,113,0.45); color: var(--red); }
    .btn.small { padding: 6px 10px; font-size: 12px; border-radius: 10px; }
    .chips { display: flex; flex-wrap: wrap; gap: 6px; justify-content: center; }
    .chip {
      padding: 6px 10px; border-radius: 999px; font-size: 11px; font-weight: 600;
      border: 1px solid var(--glass-border); background: rgba(12,28,58,0.65);
      color: var(--muted); cursor: pointer;
    }
    .chip:hover, .chip.active { border-color: var(--cyan); color: #ffffff; }
    input[type="text"], input[type="password"], input[type="tel"] {
      width: 100%; padding: 11px 12px; border-radius: 12px;
      border: 1px solid var(--glass-border);
      background: rgba(2, 6, 18, 0.78); color: var(--text);
      font-size: 14px; outline: none;
    }
    input:focus { border-color: var(--cyan); }
    .list { display: flex; flex-direction: column; gap: 10px; }
    .item {
      padding: 12px; border-radius: 13px;
      background: rgba(4, 12, 28, 0.72);
      border: 1px solid rgba(56, 189, 248, 0.18);
      display: flex; flex-direction: column; gap: 8px;
    }
    .item.done { opacity: 0.55; }
    .badge {
      font-size: 10px; font-weight: 700; padding: 2px 8px;
      border-radius: 999px; text-transform: uppercase; letter-spacing: 0.06em;
    }
    .badge.urgent { background: rgba(248,113,113,0.2); color: var(--red); border: 1px solid rgba(248,113,113,0.45); }
    .badge.normal { background: rgba(0,229,255,0.14); color: var(--cyan); border: 1px solid rgba(0,229,255,0.35); }
    .badge.voicemail { background: rgba(245,158,11,0.15); color: var(--amber); border: 1px solid rgba(245,158,11,0.4); }
    .task-row { display: flex; align-items: center; gap: 10px; }
    .task-check {
      width: 22px; height: 22px; border-radius: 6px;
      border: 1px solid var(--cyan); background: transparent;
      color: var(--cyan); font-weight: 700; cursor: pointer; flex-shrink: 0;
    }
    .task-check.checked { background: var(--cyan); color: #020612; }
    .task-text { flex: 1; font-size: 14px; }
    .task-text.done { text-decoration: line-through; color: var(--muted); }
    .bottom-nav {
      position: fixed; bottom: 0; left: 0; right: 0;
      background: rgba(3, 9, 24, 0.94);
      border-top: 1px solid var(--glass-border);
      backdrop-filter: blur(18px);
      display: grid; grid-template-columns: repeat(5, 1fr);
      max-width: 520px; margin: 0 auto; padding: 8px 4px calc(8px + env(safe-area-inset-bottom));
      z-index: 20;
    }
    .nav-btn {
      background: none; border: none; color: var(--muted);
      font-size: 10px; font-weight: 600; padding: 5px 2px;
      display: flex; flex-direction: column; align-items: center; gap: 3px;
      cursor: pointer; position: relative;
    }
    .nav-btn.active { color: var(--cyan); }
    .nav-dot {
      position: absolute; top: 1px; right: 16%;
      background: var(--red); color: #fff; font-size: 9px;
      padding: 1px 5px; border-radius: 999px; font-weight: 700;
    }
    .toast {
      position: fixed; top: 14px; left: 50%; transform: translateX(-50%);
      background: rgba(8, 22, 48, 0.96); border: 1px solid var(--cyan);
      color: var(--text); padding: 9px 14px; border-radius: 999px;
      font-size: 12px; font-weight: 600; z-index: 50; display: none;
    }
    .hidden { display: none !important; }
    .lock-wrap { margin-top: 14vh; }
    .sim-box {
      padding: 10px 12px; border-radius: 12px;
      background: rgba(0, 229, 255, 0.06);
      border: 1px dashed rgba(0, 229, 255, 0.35);
      display: flex; flex-direction: column; gap: 8px;
    }
    code { font-family: ui-monospace, Consolas, monospace; color: var(--cyan); font-size: 12px; }
  </style>
</head>
<body>
  <div id="toast" class="toast"></div>

  <!-- Lock Screen -->
  <div id="lockView" class="app-shell lock-wrap hidden">
    <div class="card">
      <div class="brand">
        <div>
          <div class="brand-title">J.A.R.V.I.S. MOBILE HUD</div>
          <div class="brand-sub">24/7 Cloud Voice & Call Companion</div>
        </div>
      </div>
      <p class="muted">Enter your Jarvis Auth Code to unlock. For safety, login is required every time you open the app.</p>
      <input id="tokenInput" type="password" placeholder="Enter Auth Code" autocomplete="off" />
      <button id="unlockBtn" class="btn primary">Unlock with Auth Code</button>
      <p id="lockError" class="muted" style="color: var(--red);"></p>
    </div>
  </div>

  <!-- Main App -->
  <div id="mainView" class="app-shell hidden">
    <div class="topbar">
      <div class="brand">
        <div>
          <div class="brand-title">J.A.R.V.I.S.</div>
          <div id="topSub" class="brand-sub">Holographic Mobile HUD</div>
        </div>
      </div>
      <div style="display:flex;align-items:center;gap:6px;">
        <span id="pcPill" class="pill offline">PC OFF</span>
        <span id="topPill" class="pill">CALLS OFF</span>
        <button id="refreshBtn" class="btn small" title="Sync">↻</button>
      </div>
    </div>

    <!-- TAB 1: VOICE ASSISTANT & SUMMARY HUB -->
    <section id="tab-voice" class="list">
      <div class="hero-card">
        <div class="orb-stage-3d">
          <button id="orbBtn" class="orb-btn" title="Tap to speak to Jarvis">
            <span class="gyro-ring gyro-a"></span>
            <span class="gyro-ring gyro-b"></span>
            <span class="gyro-ring gyro-c"></span>
            <span id="orbCore" class="orb-core">🎙️</span>
          </button>
        </div>
        <div id="eqBars" class="eq-bars"><span></span><span></span><span></span><span></span><span></span></div>
        <div>
          <div id="voiceStateLabel" style="font-weight:700;font-size:14px;">Tap Orb to Speak to Jarvis</div>
          <div class="muted" style="font-size:12px;">Summarizes calls/tasks · Queues PC commands if PC is off</div>
        </div>
        <div id="replyBox" class="reply-box">Hello sir, how can I help you?</div>
        <form id="cmdForm" class="row" style="width:100%;">
          <input id="cmdInput" type="text" placeholder="Type or speak: 'Summarize my day', 'Open Chrome'..." maxlength="240" />
          <button type="submit" class="btn primary small">Send</button>
        </form>
        <div class="chips">
          <span class="chip" data-cmd="Summarize my day">Summarize my day</span>
          <span class="chip" data-cmd="Switch to voicemail mode">Voicemail (0 tokens)</span>
          <span class="chip" data-cmd="Turn on decline mode">Decline-to-Jarvis</span>
          <span class="chip" data-cmd="Open Chrome on my PC">Test PC Queue</span>
        </div>
        <div class="row" style="width:100%;justify-content:center;">
          <button id="ttsToggleBtn" class="btn small">🔊 Gemini Voice (Charon): ON</button>
        </div>
      </div>

      <div id="vmBanner" class="card hidden" style="border-color: rgba(245, 158, 11, 0.55); background: rgba(46, 28, 6, 0.55); cursor: pointer;">
        <div class="row">
          <div id="vmBannerText" style="font-size:13px; font-weight:600; color:#fde68a;"></div>
          <span class="badge voicemail">VIEW</span>
        </div>
      </div>

      <div class="card">
        <div class="row">
          <div class="card-title">PC Command Queue</div>
          <span id="pcQueueCount" class="muted">0 queued</span>
        </div>
        <div id="pcQueueList" class="list"></div>
      </div>
    </section>

    <!-- TAB 2: CALL CONTROL -->
    <section id="tab-calls" class="list hidden">
      <div class="card">
        <div class="row">
          <div>
            <div class="card-title">Call Control to Jarvis</div>
            <div id="ccSummary" class="muted">You handle 100% of calls.</div>
          </div>
          <div id="masterSwitch" class="switch" role="switch" aria-checked="false"></div>
        </div>

        <div class="seg-grid">
          <button class="btn" data-cc="off">OFF<br/><span style="font-size:10px;opacity:.75;">You 100%</span></button>
          <button class="btn" data-cc="decline_only">Decline<br/><span style="font-size:10px;opacity:.75;">Ring first</span></button>
          <button class="btn" data-cc="busy_all">Busy All<br/><span style="font-size:10px;opacity:.75;">0s ring</span></button>
        </div>

        <div>
          <div class="muted" style="margin-bottom:6px;">Optional reason (when Busy):</div>
          <div class="chips" style="justify-content:flex-start;margin-bottom:8px;">
            <span class="chip" data-reason="in a meeting">Meeting</span>
            <span class="chip" data-reason="driving">Driving</span>
            <span class="chip" data-reason="in deep work">Deep Work</span>
            <span class="chip" data-reason="in class">Class</span>
            <span class="chip" data-reason="">Clear</span>
          </div>
          <div class="row">
            <input id="reasonInput" type="text" placeholder="e.g. in a client meeting" maxlength="80" />
            <button id="saveReasonBtn" class="btn primary small">Save</button>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">Voice Engine Switchback</div>
        <p class="muted"><strong>ElevenLabs AI:</strong> Live 2-way conversation (uses credits).<br/><strong>Voicemail (0 tokens):</strong> Jarvis greets caller, records message, hangs up, sends audio + text.</p>
        <div class="seg-2">
          <button class="btn" data-engine="elevenlabs">ElevenLabs AI</button>
          <button class="btn" data-engine="voicemail">Voicemail (0 tokens)</button>
        </div>
      </div>

      <div class="card">
        <div class="card-title">Apply on Your SIM</div>
        <div id="simBox" class="sim-box"></div>
      </div>
    </section>

    <!-- TAB 3: INBOX -->
    <section id="tab-inbox" class="list hidden">
      <div class="card">
        <div class="row">
          <div class="card-title">Missed Calls & Voicemails</div>
          <div style="display:flex;align-items:center;gap:6px;">
            <span id="inboxCount" class="muted">0 unread</span>
            <button id="inboxFilterBtn" class="btn small">Unread Only</button>
          </div>
        </div>
        <div id="callsList" class="list"></div>
      </div>
    </section>

    <!-- TAB 4: TASKS & SUMMARY -->
    <section id="tab-tasks" class="list hidden">
      <div class="card">
        <div class="card-title">Today's Summary</div>
        <div id="dailySummaryText" class="muted">Loading...</div>
      </div>
      <div class="card">
        <div class="card-title">Quick Tasks (24/7 Cloud Sync + Telegram Alert)</div>
        <form id="taskForm" class="row">
          <input id="taskInput" type="text" placeholder="Add a task or reminder..." maxlength="160" required />
          <button type="submit" class="btn primary small">Add</button>
        </form>
        <div id="tasksList" class="list"></div>
      </div>
    </section>

    <!-- TAB 5: SETTINGS -->
    <section id="tab-settings" class="list hidden">
      <div class="card">
        <div class="card-title">Jarvis Forwarding Number (+91)</div>
        <p class="muted">Leave blank until your Indian virtual number (e.g. Exotel) is ready.</p>
        <div class="row">
          <input id="fwdInput" type="tel" placeholder="+91XXXXXXXXXX (optional)" />
          <button id="saveFwdBtn" class="btn primary small">Save</button>
        </div>
      </div>
      <div class="card">
        <div class="card-title">Notifications & Session</div>
        <p class="muted">Missed calls, voicemails, and new tasks notify you in-app + via Telegram backup 24/7.</p>
        <button id="notifBtn" class="btn">Enable Device Notifications</button>
        <button id="logoutBtn" class="btn danger">Lock / Sign Out</button>
      </div>
    </section>
  </div>

  <nav id="bottomNav" class="bottom-nav hidden">
    <button class="nav-btn active" data-tab="voice"><span>🎙️</span><span>Jarvis</span></button>
    <button class="nav-btn" data-tab="calls"><span>📞</span><span>Calls</span></button>
    <button class="nav-btn" data-tab="inbox"><span>📥</span><span>Inbox</span><span id="navUnread" class="nav-dot hidden">0</span></button>
    <button class="nav-btn" data-tab="tasks"><span>✅</span><span>Tasks</span></button>
    <button class="nav-btn" data-tab="settings"><span>⚙️</span><span>Setup</span></button>
  </nav>

  <script>
    // Memory-only auth code & conversation history (never persisted — login required every time)
    let authToken = '';
    let chatHistory = [];
    let orbGreeted = false;
    let inboxUnreadOnly = false;
    let lastAlertCallId = '';
    let lastTranscript = '';
    let lastTranscriptAt = 0;
    try { localStorage.removeItem('jarvis_app_token'); sessionStorage.removeItem('jarvis_app_token'); } catch {}
    let state = null;
    let activeTab = 'voice';
    let ttsEnabled = true;
    let recognition = null;
    let isListening = false;

    const $ = (id) => document.getElementById(id);

    function toast(msg) {
      const el = $('toast');
      el.textContent = msg;
      el.style.display = 'block';
      clearTimeout(window.__t);
      window.__t = setTimeout(() => { el.style.display = 'none'; }, 2600);
    }

    let activeAudio = null;
    function stopSpeaking() {
      if (activeAudio) { try { activeAudio.pause(); } catch {} activeAudio = null; }
      if ('speechSynthesis' in window) { try { window.speechSynthesis.cancel(); } catch {} }
      const eq = $('eqBars'); if (eq) eq.classList.remove('active');
    }

    async function speakText(text, onDone = null) {
      if (!ttsEnabled || !text) { if (onDone) onDone(); return; }
      stopSpeaking();
      const eq = $('eqBars');
      try {
        const resp = await fetch('/api/assistant/speak', {
          method: 'POST',
          headers: { 'Authorization': 'Bearer ' + getToken(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: String(text).slice(0, 320), voice: 'Charon' }),
        });
        if (resp.ok) {
          const blob = await resp.blob();
          const audioUrl = URL.createObjectURL(blob);
          activeAudio = new Audio(audioUrl);
          if (eq) eq.classList.add('active');
          activeAudio.onended = () => {
            URL.revokeObjectURL(audioUrl);
            if (eq) eq.classList.remove('active');
            if (onDone) onDone();
          };
          await activeAudio.play();
          return;
        }
      } catch {}
      if ('speechSynthesis' in window) {
        try {
          const u = new SpeechSynthesisUtterance(String(text).slice(0, 320));
          u.rate = 1.04;
          if (eq) eq.classList.add('active');
          u.onend = () => { if (eq) eq.classList.remove('active'); if (onDone) onDone(); };
          window.speechSynthesis.speak(u);
          return;
        } catch {}
      }
      if (onDone) onDone();
    }

    function notifyLocal(title, body) {
      if ('Notification' in window && Notification.permission === 'granted') {
        try { new Notification(title, { body, icon: '/icon.svg' }); } catch {}
      }
    }

    function getToken() { return authToken; }

    async function api(path, opts = {}) {
      const headers = Object.assign({ 'Authorization': 'Bearer ' + getToken() }, opts.headers || {});
      if (opts.body && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
      const resp = await fetch(path, Object.assign({}, opts, { headers }));
      if (resp.status === 401) {
        authToken = '';
        state = null;
        showLock('Invalid auth code. Please try again.');
        throw new Error('unauthorized');
      }
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.message || data.error || ('HTTP ' + resp.status));
      return data;
    }

    function showLock(err = '') {
      $('lockView').classList.remove('hidden');
      $('mainView').classList.add('hidden');
      $('bottomNav').classList.add('hidden');
      $('lockError').textContent = err;
    }

    function showMain() {
      $('lockView').classList.add('hidden');
      $('mainView').classList.remove('hidden');
      $('bottomNav').classList.remove('hidden');
    }

    function escapeHtml(s) {
      return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
    }
    function escapeAttr(s) { return String(s || '').replace(/[^A-Za-z0-9_\\-]/g, ''); }

    function render() {
      if (!state) return;
      const cc = state.call_control || {};
      const mode = cc.call_control_mode || (cc.busy ? 'busy_all' : 'off');
      const engine = cc.call_mode || 'elevenlabs';
      const fwd = (cc.forwarding_number || '').trim();
      const pcOnline = Boolean(state.pc_status && state.pc_status.online);

      // Top bar pills
      const pcPill = $('pcPill');
      pcPill.className = 'pill ' + (pcOnline ? 'online' : 'offline');
      pcPill.textContent = pcOnline ? 'PC ONLINE' : 'PC OFF';

      const pill = $('topPill');
      pill.className = 'pill' + (mode === 'busy_all' ? ' busy' : mode === 'decline_only' ? ' decline' : '');
      pill.textContent = mode === 'busy_all' ? 'BUSY ALL' : mode === 'decline_only' ? 'DECLINE' : 'CALLS OFF';
      $('topSub').textContent = engine === 'voicemail' ? 'Voicemail (0 tokens)' : 'ElevenLabs AI';

      $('orbBtn').classList.toggle('busy', mode === 'busy_all');

      // Master switch & summary
      const sw = $('masterSwitch');
      sw.classList.toggle('on', mode !== 'off');
      sw.setAttribute('aria-checked', String(mode !== 'off'));
      if (mode === 'off') {
        $('ccSummary').textContent = 'You handle 100% of calls. Jarvis will NOT lift any call.';
      } else if (mode === 'decline_only') {
        $('ccSummary').textContent = 'Your phone rings first. Jarvis picks up ONLY if you press Decline.';
      } else {
        $('ccSummary').textContent = 'Busy Mode ON' + (cc.reason ? ' (' + cc.reason + ')' : '') + ' — Jarvis answers immediately (0s ring).';
      }

      document.querySelectorAll('[data-cc]').forEach((b) => b.classList.toggle('active', b.dataset.cc === mode));
      document.querySelectorAll('[data-engine]').forEach((b) => b.classList.toggle('active', b.dataset.engine === engine));
      $('reasonInput').value = cc.reason || '';
      $('fwdInput').value = fwd;

      // SIM helper box
      const simBox = $('simBox');
      if (!fwd) {
        simBox.innerHTML = '<div class="muted">No forwarding number added yet. Add your Indian <code>+91</code> Jarvis number in <strong>Setup</strong> when ready.</div>';
      } else {
        const cleanNum = fwd.replace(/[^+\\d]/g, '');
        const code = mode === 'busy_all' ? ('*21*' + cleanNum + '#') : mode === 'decline_only' ? ('*67*' + cleanNum + '#') : '##002#';
        const label = mode === 'busy_all' ? 'Dial Busy-All Forward' : mode === 'decline_only' ? 'Dial Decline-to-Jarvis' : 'Dial Clear Forwarding (OFF)';
        simBox.innerHTML = '<div class="muted">Carrier MMI code: <code>' + code + '</code></div>' +
          '<a class="btn primary" href="tel:' + encodeURIComponent(code) + '">' + label + '</a>';
      }

      // PC Command Queue
      const queue = state.pc_queue || [];
      $('pcQueueCount').textContent = queue.length + ' queued';
      const qEl = $('pcQueueList');
      if (!queue.length) {
        qEl.innerHTML = '<div class="muted">No pending PC commands. If you ask for a PC action while your PC is off, it will queue here automatically.</div>';
      } else {
        qEl.innerHTML = queue.map((q) =>
          '<div class="item"><div class="row"><strong>' + escapeHtml(q.command) + '</strong><span class="badge voicemail">' + escapeHtml(q.status || 'queued') + '</span></div>' +
          '<div class="row"><span class="muted">' + escapeHtml((q.created_at || '').slice(0, 16).replace('T', ' ')) + '</span>' +
          '<button class="btn small danger" onclick="cancelPcCmd(\\'' + escapeAttr(q.id) + '\\')">Cancel</button></div></div>'
        ).join('');
      }

      // Calls Inbox & Unread Voicemails banner
      const calls = state.recent_calls || [];
      const unread = calls.filter((c) => !c.done).length;
      const unreadVms = calls.filter((c) => !c.done && c.source === 'voicemail');
      const vmBanner = $('vmBanner');
      if (vmBanner) {
        if (unreadVms.length > 0) {
          $('vmBannerText').textContent = '🎙️ ' + unreadVms.length + ' unread voicemail' + (unreadVms.length === 1 ? '' : 's') + ' — latest: ' + (unreadVms[0].caller_name || unreadVms[0].caller_number);
          vmBanner.classList.remove('hidden');
        } else {
          vmBanner.classList.add('hidden');
        }
      }
      $('inboxCount').textContent = unread + ' unread';
      const navDot = $('navUnread');
      if (unread > 0) { navDot.textContent = String(unread); navDot.classList.remove('hidden'); }
      else { navDot.classList.add('hidden'); }

      const visibleCalls = inboxUnreadOnly ? calls.filter((c) => !c.done) : calls;
      const callsEl = $('callsList');
      if (!visibleCalls.length) {
        callsEl.innerHTML = '<div class="muted">' + (inboxUnreadOnly ? 'All caught up — no unread calls or voicemails.' : 'No missed calls or voicemails yet.') + '</div>';
      } else {
        callsEl.innerHTML = visibleCalls.map((c) => {
          const prio = (c.priority || (c.urgency === 'urgent' ? 'P1' : 'P3')).toUpperCase();
          const badgeCls = prio === 'P1' ? 'urgent' : (prio === 'P2' ? 'voicemail' : 'normal');
          const catTag = c.category ? (' · ' + c.category.toUpperCase()) : '';
          const taskBadge = c.auto_task_added ? ' <span class="badge normal">+ TASK</span>' : '';
          const telBtn = c.caller_number && c.caller_number !== 'Hidden' && c.caller_number !== 'Unknown'
            ? '<a class="btn small primary" href="tel:' + encodeURIComponent(c.caller_number) + '">Call Back</a>' : '';
          return '<div class="item' + (c.done ? ' done' : '') + '">' +
            '<div class="row"><strong>' + escapeHtml(c.caller_name || c.caller_number || 'Caller') + '</strong><div><span class="badge ' + badgeCls + '">' + escapeHtml(prio + catTag) + '</span>' + taskBadge + '</div></div>' +
            '<div class="muted">' + escapeHtml(c.caller_number || '') + (c.timestamp ? ' · ' + escapeHtml(c.timestamp.slice(0, 16).replace('T', ' ')) : '') + '</div>' +
            '<div style="font-size:14px;line-height:1.45;">' + escapeHtml(c.summary || '') + '</div>' +
            '<div class="row" style="justify-content:flex-start;flex-wrap:wrap;">' +
              telBtn +
              '<button class="btn small" onclick="toggleCallDone(\\'' + escapeAttr(c.id) + '\\',' + (!c.done) + ')">' + (c.done ? 'Reopen' : 'Mark Done') + '</button>' +
            '</div></div>';
        }).join('');
      }

      // Tasks & Summary
      const tasks = state.tasks || [];
      const openTasks = tasks.filter((t) => !t.done).length;
      $('dailySummaryText').innerHTML =
        '<strong>' + unread + '</strong> unread call(s) · <strong>' + openTasks + '</strong> open task(s) · <strong>' + queue.length + '</strong> queued PC command(s) · PC: <strong>' + (pcOnline ? 'ONLINE' : 'OFFLINE') + '</strong>.';

      const tasksEl = $('tasksList');
      if (!tasks.length) {
        tasksEl.innerHTML = '<div class="muted">No tasks yet. Add one above — saves to KV and alerts you via Telegram.</div>';
      } else {
        tasksEl.innerHTML = tasks.map((t) =>
          '<div class="item"><div class="task-row">' +
            '<button class="task-check' + (t.done ? ' checked' : '') + '" onclick="toggleTask(\\'' + escapeAttr(t.id) + '\\')">' + (t.done ? '✓' : '') + '</button>' +
            '<span class="task-text' + (t.done ? ' done' : '') + '">' + escapeHtml(t.title) + '</span>' +
            '<button class="btn small danger" onclick="deleteTask(\\'' + escapeAttr(t.id) + '\\')">✕</button>' +
          '</div></div>'
        ).join('');
      }
    }

    async function loadDashboard() {
      state = await api('/api/dashboard');
      showMain();
      render();
    }

    async function runVoiceCommand(text) {
      const cleaned = String(text || '').trim();
      if (!cleaned) return;
      const now = Date.now();
      if (cleaned.toLowerCase() === lastTranscript && (now - lastTranscriptAt) < 2500) return;
      lastTranscript = cleaned.toLowerCase();
      lastTranscriptAt = now;

      stopSpeaking();
      $('replyBox').textContent = 'Processing: "' + cleaned + '"...';
      try {
        const res = await api('/api/assistant/command', {
          method: 'POST',
          body: JSON.stringify({ command: cleaned, history: chatHistory.slice(-6) }),
        });
        const replyText = res.reply || 'Done.';
        chatHistory.push({ role: 'user', text: cleaned });
        chatHistory.push({ role: 'model', text: replyText });
        if (chatHistory.length > 8) chatHistory = chatHistory.slice(-8);

        const meta = res.engine === 'gemini'
          ? (' [Gemini' + (res.tool_used ? ' · ' + res.tool_used : '') + ']')
          : '';
        $('replyBox').textContent = replyText + meta;
        speakText(replyText);
        if (res.queued_for_pc) {
          notifyLocal('Jarvis PC Queue', replyText);
        }
        if (res.dashboard) {
          state = res.dashboard;
          render();
        } else {
          await loadDashboard();
        }
      } catch (e) {
        $('replyBox').textContent = 'Error: ' + e.message;
      }
    }

    async function updateCallControl(patch) {
      try {
        const res = await api('/api/call-control', { method: 'POST', body: JSON.stringify(patch) });
        state.call_control = res.call_control;
        render();
        toast('Call Control updated');
      } catch (e) { toast('Error: ' + e.message); }
    }

    window.toggleCallDone = async (id, done) => {
      try {
        const res = await api('/api/calls/' + encodeURIComponent(id) + '/done', { method: 'POST', body: JSON.stringify({ done }) });
        state.recent_calls = res.recent_calls;
        render();
      } catch (e) { toast('Error: ' + e.message); }
    };

    window.cancelPcCmd = async (id) => {
      try {
        const res = await api('/api/pc-queue/' + encodeURIComponent(id), { method: 'DELETE' });
        state.pc_queue = res.pc_queue;
        render();
        toast('PC command cancelled');
      } catch (e) { toast('Error: ' + e.message); }
    };

    window.toggleTask = async (id) => {
      try {
        const res = await api('/api/tasks/' + encodeURIComponent(id) + '/toggle', { method: 'POST' });
        state.tasks = res.tasks;
        render();
      } catch (e) { toast('Error: ' + e.message); }
    };

    window.deleteTask = async (id) => {
      try {
        const res = await api('/api/tasks/' + encodeURIComponent(id), { method: 'DELETE' });
        state.tasks = res.tasks;
        render();
      } catch (e) { toast('Error: ' + e.message); }
    };

    // Web Speech API Voice Recognition:
    // First Orb tap in a session greets "Hello sir, how can I help you?" and immediately listens.
    function startMicListening() {
      const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (!SR) {
        toast('Voice input not supported in this browser — type below');
        $('cmdInput').focus();
        return;
      }
      stopSpeaking();
      recognition = new SR();
      recognition.lang = 'en-IN';
      recognition.interimResults = false;
      recognition.maxAlternatives = 1;
      isListening = true;
      $('orbBtn').classList.add('listening');
      $('eqBars').classList.add('active');
      $('voiceStateLabel').textContent = 'Listening... Speak your command';
      recognition.onresult = (ev) => {
        const transcript = ev.results[0][0].transcript;
        $('cmdInput').value = transcript;
        runVoiceCommand(transcript);
      };
      recognition.onerror = () => { toast('Could not hear clearly — try again'); };
      recognition.onend = () => {
        isListening = false;
        $('orbBtn').classList.remove('listening');
        $('eqBars').classList.remove('active');
        $('voiceStateLabel').textContent = 'Tap Orb to Speak to Jarvis';
      };
      recognition.start();
    }

    $('orbBtn').onclick = () => {
      if (isListening && recognition) {
        recognition.stop();
        return;
      }
      if (!orbGreeted) {
        orbGreeted = true;
        $('replyBox').textContent = 'Hello sir, how can I help you?';
        $('voiceStateLabel').textContent = 'Jarvis is greeting you...';
        speakText('Hello sir, how can I help you?', () => startMicListening());
        return;
      }
      startMicListening();
    };

    $('cmdForm').onsubmit = (e) => {
      e.preventDefault();
      const val = $('cmdInput').value.trim();
      if (!val) return;
      $('cmdInput').value = '';
      runVoiceCommand(val);
    };

    document.querySelectorAll('[data-cmd]').forEach((c) => {
      c.onclick = () => runVoiceCommand(c.dataset.cmd);
    });

    $('ttsToggleBtn').onclick = () => {
      ttsEnabled = !ttsEnabled;
      $('ttsToggleBtn').textContent = ttsEnabled ? '🔊 Gemini Voice (Charon): ON' : '🔇 Gemini Voice: OFF';
    };

    $('unlockBtn').onclick = async () => {
      const tok = $('tokenInput').value.trim();
      if (!tok) return;
      authToken = tok;
      orbGreeted = false;
      $('tokenInput').value = '';
      try {
        await loadDashboard();
        toast('Unlocked — tap Orb to talk');
      } catch {}
    };

    // Poll every 15s while unlocked to alert immediately on new P1/P2 urgent calls
    setInterval(async () => {
      if (!authToken) return;
      try {
        const fresh = await api('/api/dashboard');
        state = fresh;
        render();
        const newest = (fresh.recent_calls || [])[0];
        if (newest && !newest.done && newest.id !== lastAlertCallId && (newest.priority === 'P1' || newest.priority === 'P2')) {
          lastAlertCallId = newest.id;
          notifyLocal('🚨 ' + newest.priority + ' Urgent Call — ' + (newest.caller_name || newest.caller_number), newest.summary || '');
          toast('🚨 ' + newest.priority + ' Urgent Call from ' + (newest.caller_name || newest.caller_number));
        }
      } catch {}
    }, 15000);
    $('tokenInput').onkeydown = (e) => { if (e.key === 'Enter') $('unlockBtn').click(); };

    $('vmBanner').onclick = () => {
      document.querySelector('[data-tab="inbox"]').click();
    };
    $('inboxFilterBtn').onclick = () => {
      inboxUnreadOnly = !inboxUnreadOnly;
      $('inboxFilterBtn').textContent = inboxUnreadOnly ? 'Show All' : 'Unread Only';
      render();
    };
    $('refreshBtn').onclick = () => loadDashboard().then(() => toast('Synced')).catch(() => {});

    $('masterSwitch').onclick = () => {
      const cur = (state?.call_control?.call_control_mode) || 'off';
      updateCallControl({ call_control_mode: cur === 'off' ? 'decline_only' : 'off' });
    };

    document.querySelectorAll('[data-cc]').forEach((b) => {
      b.onclick = () => updateCallControl({ call_control_mode: b.dataset.cc });
    });

    document.querySelectorAll('[data-engine]').forEach((b) => {
      b.onclick = () => updateCallControl({ call_mode: b.dataset.engine });
    });

    document.querySelectorAll('[data-reason]').forEach((c) => {
      c.onclick = () => {
        $('reasonInput').value = c.dataset.reason || '';
        updateCallControl({ reason: $('reasonInput').value });
      };
    });

    $('saveReasonBtn').onclick = () => updateCallControl({ reason: $('reasonInput').value.trim() });
    $('saveFwdBtn').onclick = () => updateCallControl({ forwarding_number: $('fwdInput').value.trim() });

    $('taskForm').onsubmit = async (e) => {
      e.preventDefault();
      const title = $('taskInput').value.trim();
      if (!title) return;
      try {
        const res = await api('/api/tasks', { method: 'POST', body: JSON.stringify({ title, notify: true }) });
        state.tasks = res.tasks;
        $('taskInput').value = '';
        render();
        notifyLocal('Jarvis Task Saved', title);
        toast(res.telegram_notified ? 'Task saved + Telegram notified' : 'Task saved');
      } catch (err) { toast('Error: ' + err.message); }
    };

    $('notifBtn').onclick = async () => {
      if (!('Notification' in window)) return toast('Notifications not supported');
      const perm = await Notification.requestPermission();
      toast('Notifications: ' + perm);
    };

    $('logoutBtn').onclick = () => {
      stopSpeaking();
      authToken = '';
      chatHistory = [];
      state = null;
      $('tokenInput').value = '';
      $('callsList').innerHTML = '';
      $('tasksList').innerHTML = '';
      $('pcQueueList').innerHTML = '';
      showLock();
    };

    document.querySelectorAll('.nav-btn').forEach((btn) => {
      btn.onclick = () => {
        activeTab = btn.dataset.tab;
        document.querySelectorAll('.nav-btn').forEach((b) => b.classList.toggle('active', b === btn));
        ['voice', 'calls', 'inbox', 'tasks', 'settings'].forEach((t) => {
          $('tab-' + t).classList.toggle('hidden', t !== activeTab);
        });
      };
    });

    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    }

    // Always require Auth Code login on every open/reload
    showLock();
  </script>
</body>
</html>`;
