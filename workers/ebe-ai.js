import Anthropic from "@anthropic-ai/sdk";
import { SYSTEM_PROMPT } from "./coach-prompt.js";

const GITHUB_RAW = "https://raw.githubusercontent.com/MehmetGulenc/ebe-tercih-haritasi/main";
const MODEL = "claude-opus-5-5";
const MAX_CONTINUATIONS = 4;
const MAX_HISTORY_MESSAGES = 30;
const MAX_MESSAGE_CHARS = 16000;
const MAX_QUESTION_CHARS = 4000;
const MAX_CONTEXT_CHARS = 40000;
const REQUEST_TIMEOUT_MS = 5 * 60 * 1000;

function corsHeaders(env, origin) {
  const allowed = (env.ALLOWED_ORIGINS || "").split(",").map(s => s.trim()).filter(Boolean);
  return {
    "Access-Control-Allow-Origin": allowed.includes(origin) ? origin : (allowed[0] || "null"),
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-Access-Code",
    "Vary": "Origin",
  };
}

function json(status, body, headers) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...headers, "Content-Type": "application/json; charset=utf-8" },
  });
}

async function accessCodeMatches(given, expected) {
  if (!given || !expected) return false;
  const enc = new TextEncoder();
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(given)),
    crypto.subtle.digest("SHA-256", enc.encode(expected)),
  ]);
  return crypto.subtle.timingSafeEqual(a, b);
}

async function fetchJson(path) {
  try {
    const res = await fetch(`${GITHUB_RAW}/${path}`, { cf: { cacheEverything: true, cacheTtl: 600 } });
    return res.ok ? await res.json() : null;
  } catch {
    return null;
  }
}

function bedsOf(h) {
  if (typeof h.beds === "number") return h.beds;
  if (h.beds && typeof h.beds === "object" && "value" in h.beds) return h.beds.value;
  return h.claims?.beds?.value ?? null;
}

function buildSiteContext(feed, hospitals) {
  const out = [`# EbeRadar site verisi (resmî kaynaklardan otomatik derlenir; güncelleme: ${feed?.updated_at ?? "bilinmiyor"})`];

  const items = (feed?.items ?? []).filter(it => it.priority === "P0" || it.priority === "P1");
  out.push("\n## Canlı gelişmeler (P0/P1)");
  if (!items.length) out.push("Şu an canlı akışta P0/P1 kayıt yok.");
  for (const it of items) {
    out.push(`- [${it.priority}] ${it.title} — ${it.publisher ?? ""} (${it.event_date ?? it.published_at ?? "tarih yok"})`);
    for (const k of ["summary", "candidate_effect", "why", "action"]) if (it[k]) out.push(`  ${k}: ${it[k]}`);
    if (it.midwife_positions != null) out.push(`  ebe kontenjanı: ${it.midwife_positions}`);
    if (it.source_url) out.push(`  kaynak: ${it.source_url}`);
  }

  out.push("\n## Yeni / yapımı süren hastaneler (resmî belge kanıtlı)");
  if (hospitals?.summary) out.push(String(hospitals.summary));
  for (const h of hospitals?.hospitals ?? []) {
    const parts = [
      `${h.name} — ${h.city}${h.district ? "/" + h.district : ""}`,
      h.type, h.status_label ?? h.status,
      bedsOf(h) != null ? `${bedsOf(h)} yatak` : null,
      h.maternity ? "kadın-doğum var" : null,
      h.latest_target_date ? `hedef: ${h.latest_target_date}` : null,
      h.actual_open_date ? `açıldı: ${h.actual_open_date}` : null,
      h.announced_staff_need ? `açıklanan personel ihtiyacı: ${h.announced_staff_need}` : null,
      h.announced_midwife_quota ? `açıklanan ebe kontenjanı: ${h.announced_midwife_quota}` : null,
    ].filter(Boolean);
    out.push(`- ${parts.join(" | ")}`);
    if (h.source_url) out.push(`  kaynak: ${h.source_url}`);
  }

  out.push(`\n## Daha fazlası\nResmî arşiv (148+ mevzuat/kılavuz/duyuru kaydı) gerektiğinde web_fetch ile okunabilir: ${GITHUB_RAW}/data/official_archive.json`);

  const text = out.join("\n");
  return text.length > MAX_CONTEXT_CHARS ? text.slice(0, MAX_CONTEXT_CHARS) + "\n…(kısaltıldı)" : text;
}

function sanitizeHistory(raw) {
  if (!Array.isArray(raw)) return [];
  const msgs = raw
    .filter(m => m && (m.role === "user" || m.role === "assistant") && typeof m.content === "string" && m.content.trim())
    .slice(-MAX_HISTORY_MESSAGES)
    .map(m => ({ role: m.role, content: m.content.slice(0, MAX_MESSAGE_CHARS) }));
  while (msgs.length && msgs[0].role !== "user") msgs.shift();
  const merged = [];
  for (const m of msgs) {
    const last = merged[merged.length - 1];
    if (last && last.role === m.role) last.content += "\n\n" + m.content;
    else merged.push({ ...m });
  }
  if (merged.length && merged[merged.length - 1].role === "user") merged.pop();
  return merged;
}

function toolStatus(name, input) {
  if (name === "web_search" && input?.query) return `🔍 Araştırıyor: ${input.query}`;
  if (name === "web_fetch" && input?.url) {
    try { return `📄 Okuyor: ${new URL(input.url).hostname}`; } catch { return "📄 Sayfa okuyor"; }
  }
  return "⏳ Çalışıyor";
}

async function runCoach({ env, question, history, profile, send }) {
  const [feed, hospitals] = await Promise.all([
    fetchJson("data/radar_feed.json"),
    fetchJson("data/future_hospitals.json"),
  ]);
  const today = new Date().toLocaleDateString("tr-TR", { timeZone: "Europe/Istanbul", year: "numeric", month: "long", day: "numeric" });
  const profileText = profile ? `\n\n# Danışanın kaydettiği profil notları\n${profile}` : "";

  const client = new Anthropic({ apiKey: env.ANTHROPIC_API_KEY, maxRetries: 2, timeout: REQUEST_TIMEOUT_MS });
  let messages = [...history, { role: "user", content: question }];
  const sources = new Map();

  for (let round = 0; round <= MAX_CONTINUATIONS; round++) {
    const stream = client.messages.stream({
      model: MODEL,
      max_tokens: 32000,
      output_config: { effort: "high" },
      cache_control: { type: "ephemeral" },
      system: [
        { type: "text", text: SYSTEM_PROMPT },
        { type: "text", text: `Bugünün tarihi: ${today}\n\n${buildSiteContext(feed, hospitals)}${profileText}` },
      ],
      tools: [
        { type: "web_search_20260209", name: "web_search", max_uses: 12, user_location: { type: "approximate", country: "TR", timezone: "Europe/Istanbul" } },
        { type: "web_fetch_20260209", name: "web_fetch", max_uses: 10, max_content_tokens: 40000 },
      ],
      messages,
    });

    const pendingTools = new Map();
    for await (const ev of stream) {
      if (ev.type === "content_block_start" && ev.content_block.type === "server_tool_use") {
        const input = ev.content_block.input;
        if (input && Object.keys(input).length) send("status", { text: toolStatus(ev.content_block.name, input) });
        else pendingTools.set(ev.index, { name: ev.content_block.name, json: "" });
      } else if (ev.type === "content_block_delta" && ev.delta.type === "input_json_delta" && pendingTools.has(ev.index)) {
        pendingTools.get(ev.index).json += ev.delta.partial_json;
      } else if (ev.type === "content_block_stop" && pendingTools.has(ev.index)) {
        const { name, json: raw } = pendingTools.get(ev.index);
        pendingTools.delete(ev.index);
        let input = null;
        try { input = JSON.parse(raw); } catch { /* status only */ }
        send("status", { text: toolStatus(name, input) });
      } else if (ev.type === "content_block_start" && ev.content_block.type === "thinking") {
        send("status", { text: "🧠 Düşünüyor" });
      } else if (ev.type === "content_block_delta" && ev.delta.type === "text_delta") {
        send("text", { t: ev.delta.text });
      }
    }

    const msg = await stream.finalMessage();
    for (const block of msg.content) {
      if (block.type !== "text" || !Array.isArray(block.citations)) continue;
      for (const c of block.citations) if (c.url && !sources.has(c.url)) sources.set(c.url, c.title || c.url);
    }

    if (msg.stop_reason === "pause_turn") {
      messages = [...messages, { role: "assistant", content: msg.content }];
      continue;
    }
    if (msg.stop_reason === "max_tokens") send("text", { t: "\n\n_(Yanıt uzunluk sınırına takıldı; \"devam et\" yazabilirsin.)_" });
    if (msg.stop_reason === "refusal") send("text", { t: "\n\n_(Bu isteğe yanıt veremiyorum.)_" });
    break;
  }

  send("sources", { items: [...sources].slice(0, 12).map(([url, title]) => ({ url, title })) });
}

export default {
  async fetch(request, env, ctx) {
    const cors = corsHeaders(env, request.headers.get("Origin") || "");
    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: cors });
    if (request.method !== "POST") return json(404, { error: "Bulunamadı" }, cors);

    if (!(await accessCodeMatches(request.headers.get("X-Access-Code"), env.ACCESS_CODE))) {
      return json(401, { error: "Erişim kodu geçersiz" }, cors);
    }

    let body;
    try { body = await request.json(); } catch { return json(400, { error: "Geçersiz istek" }, cors); }

    const question = String(body?.question ?? "").trim().slice(0, MAX_QUESTION_CHARS);
    if (!question) return json(400, { error: "Mesaj boş" }, cors);
    const history = sanitizeHistory(body.history);
    const profile = typeof body.profile === "string" ? body.profile.slice(0, 4000).trim() : "";

    const { readable, writable } = new TransformStream();
    const writer = writable.getWriter();
    const enc = new TextEncoder();
    const send = (event, data) => writer.write(enc.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`)).catch(() => {});

    ctx.waitUntil((async () => {
      try {
        await runCoach({ env, question, history, profile, send });
        await send("done", {});
      } catch (err) {
        const status = err instanceof Anthropic.APIError ? err.status : null;
        const text = status === 429 || status === 529
          ? "Şu an yoğunluk var, birkaç dakika sonra tekrar dene."
          : "Bir hata oluştu, tekrar dener misin?";
        console.error("coach error", status, err?.message);
        await send("error", { text });
      } finally {
        await writer.close().catch(() => {});
      }
    })());

    return new Response(readable, {
      headers: { ...cors, "Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache" },
    });
  },
};
