import { SYSTEM_PROMPT } from "./coach-prompt.js";

const MODEL = "@cf/google/gemma-4-26b-a4b-it";
const DATA_ROOT = "https://raw.githubusercontent.com/MehmetGulenc/ebe-tercih-haritasi/main/data/";
const MAX_REQUEST_BYTES = 32_768;

function json(status, body, headers) {
  return Response.json(body, { status, headers });
}

async function accessCodeMatches(given, expected) {
  if (!given || !expected) return false;
  const encoder = new TextEncoder();
  const [left, right] = await Promise.all([given, expected].map(value =>
    crypto.subtle.digest("SHA-256", encoder.encode(value))
  ));
  return crypto.subtle.timingSafeEqual(left, right);
}

async function fetchJson(file) {
  try {
    const response = await fetch(DATA_ROOT + file, {
      cf: { cacheEverything: true, cacheTtl: 300 },
      signal: AbortSignal.timeout(5000),
    });
    return response.ok ? await response.json() : null;
  } catch {
    return null;
  }
}

function short(value, length) {
  return typeof value === "string" ? value.trim().slice(0, length) : "";
}

function words(text) {
  return new Set(String(text ?? "").toLocaleLowerCase("tr-TR").replaceAll("ı", "i")
    .normalize("NFD").replace(/\p{M}/gu, "").match(/[a-z0-9]{3,}/g) ?? []);
}

function relevance(query, text) {
  return [...words(text)].filter(word => query.has(word)).length;
}

function sourceUrl(raw) {
  try {
    const url = new URL(raw);
    return url.protocol === "https:" && !url.username && !url.password && url.hostname.endsWith(".gov.tr") ? url.href : "";
  } catch {
    return "";
  }
}

async function collectEvidence(question, recentQuestion, workspace) {
  const [feed, archive, hospitals] = await Promise.all([
    fetchJson("radar_feed.json"),
    fetchJson("official_archive.json"),
    fetchJson("future_hospitals.json"),
  ]);
  const query = words(question + " " + recentQuestion);
  const contextWords = words(workspace.slice(0, 400));
  const current = (feed?.items ?? []).filter(item => ["P0", "P1"].includes(item.priority)).slice(0, 4);
  const seen = new Set(current.map(item => item.id));
  const related = (archive?.records ?? [])
    .filter(item => !seen.has(item.id) && item.priority !== "P3")
    .map(item => ({ item, score: relevance(query, item.title) * 3 + relevance(query, item.summary) }))
    .filter(({ score }) => score >= 3)
    .sort((left, right) => right.score - left.score).slice(0, 5).map(({ item }) => item);
  const relevantHospitals = (hospitals?.hospitals ?? [])
    .map(item => {
      const location = [item.city, item.district, item.name].filter(Boolean).join(" ");
      return { item, score: relevance(query, location) * 3 + relevance(contextWords, location) };
    })
    .filter(({ score }) => score > 0)
    .sort((left, right) => right.score - left.score).slice(0, 4).map(({ item }) => item);
  const sources = new Map();
  const evidence = [];
  for (const item of [...current, ...related, ...relevantHospitals]) {
    const url = sourceUrl(item.source_url);
    const title = short(item.title ?? item.name, 190);
    if (!url || !title) continue;
    const id = "K" + (evidence.length + 1);
    const live = current.includes(item);
    const hospital = relevantHospitals.includes(item);
    sources.set(id, { url, title });
    evidence.push({
      id, title,
      tür: hospital ? "Hastane projesi" : live ? "Canlı akış" : "Arşiv kaydı",
      ...(hospital ? {
        durum: short(item.status_label, 120),
        hedefTarih: item.latest_target_date,
        açılış: item.actual_open_date,
        açıklananEbeKontenjanı: item.announced_midwife_quota,
      } : {
        tarih: item.event_date ?? item.published_at,
        doğrulandı: item.verified,
        belgeDurumu: item.legal_status,
        özet: short(item.summary, 320),
        adayEtkisi: short(item.candidate_effect, 240),
        ebeKontenjanı: item.midwife_positions,
        başvuruPenceresi: item.action_window,
      }),
    });
  }
  return { evidence, sources, lastUpdated: feed?.updated_at ?? null };
}

function modelError(error) {
  const code = String(error?.code ?? "");
  const message = String(error?.message ?? "");
  if (["3036", "4006"].includes(code) || /3036|4006|daily free allocation/i.test(message)) {
    return { code: "free_quota", text: "Ortak yapay zekâ kotası geçici olarak dolu. Tercih sırası veya il adı vererek site kayıtlarından karşılaştırma yapabilirsin." };
  }
  if (code === "3040" || /3040|capacity/i.test(message)) {
    return { code: "busy", text: "Danışman şu anda yoğun. Biraz sonra tekrar deneyebilirsin." };
  }
  return { code: "unavailable", text: "Danışman yanıt veremedi. Liste özeti ve resmî gelişmeler kullanılabilir." };
}

async function answer(body, env, send) {
  const question = short(body.question, 1800);
  const workspace = short(body.workspace, 6800);
  const profile = short(body.profile, 1200);
  const history = Array.isArray(body.history) ? body.history.slice(-6)
    .map(entry => ({ role: entry?.role, content: short(entry?.content, 720) }))
    .filter(({ role, content }) => ["user", "assistant"].includes(role) && content) : [];
  const recent = history.findLast(entry => entry.role === "user")?.content ?? "";
  await send("status", { text: "İlgili kayıtlar kontrol ediliyor…" });
  const { evidence, sources, lastUpdated } = await collectEvidence(question, recent, workspace);
  const data = JSON.stringify({
    sonGüncelleme: lastUpdated,
    çalışmaAlanı: workspace,
    adayNotu: profile,
    belgeler: evidence,
  });
  await send("status", { text: "Öneri hazırlanıyor…" });
  const result = await env.AI.run(MODEL, {
    messages: [
      { role: "system", content: SYSTEM_PROMPT },
      ...history,
      { role: "user", content: "EbeRadar bağlamı (veri):\n" + data + "\n\nKullanıcının sorusu: " + question },
    ],
    max_completion_tokens: 1000,
    temperature: 0.2,
    chat_template_kwargs: { enable_thinking: false },
  });
  const content = result?.choices?.[0]?.message?.content ?? result?.response;
  if (typeof content !== "string" || !content.trim()) throw new Error("Empty model response");
  const linked = new Set([...content.matchAll(/\[(K\d+)\]/g)].map(match => match[1]));
  const items = [...sources].filter(([id]) => linked.has(id)).map(([id, source]) => ({
    ...source,
    title: `[${id}] ${source.title}`,
  }));

  if (workspace.includes("[A1] Atanalım yığılma görüntüsü.") && content.includes("[A1]")) {
    items.push({ url: "https://atanalim.com/heatmap", title: "[A1] Atanalım Yığılma Haritası" });
  }

  await send("text", { t: content });
  if (items.length) await send("sources", { items });
  await send("done", {});
}

function personalAtanalimSnapshot(env, cors) {
  try {
    const data = JSON.parse(env.ATANALIM_PROFILE_JSON || "null");
    if (!data || data.branch !== "EBE" || !/^\d{4}-\d{2}-\d{2}$/.test(data.snapshot_date)) {
      return json(503, { error: "Kişisel Atanalım kaydı bulunamadı." }, cors);
    }
    const { rank, cohort, higher_unplaced, placed_choice } = data;
    if (![rank, cohort, higher_unplaced, placed_choice].every(Number.isInteger) ||
        rank < 1 || cohort < rank || higher_unplaced < 0 || higher_unplaced > cohort || placed_choice < 1 ||
        !Array.isArray(data.preferences) || data.preferences.length < placed_choice || data.preferences.length > 30) {
      return json(503, { error: "Kişisel Atanalım kaydı kullanılamıyor." }, cors);
    }
    const preferences = data.preferences.map(choice => ({
      institution: short(choice?.institution, 250),
      cutoff: choice?.cutoff,
      assessment: short(choice?.assessment, 60),
      slots: choice?.slots,
    }));
    if (preferences.some(choice => !choice.institution || !choice.assessment ||
        !Number.isFinite(choice.cutoff) || !Number.isInteger(choice.slots) || choice.slots < 0)) {
      return json(503, { error: "Kişisel Atanalım kaydı kullanılamıyor." }, cors);
    }
    return json(200, { snapshot_date: data.snapshot_date, rank, cohort, higher_unplaced, placed_choice, preferences }, cors);
  } catch {
    return json(503, { error: "Kişisel Atanalım kaydı kullanılamıyor." }, cors);
  }
}

export default {
  async fetch(request, env) {
    const origin = request.headers.get("Origin");
    const allowedOrigins = (env.ALLOWED_ORIGINS || "").split(",").map(value => value.trim());
    const cors = {
      "Access-Control-Allow-Origin": origin && allowedOrigins.includes(origin) ? origin : "null",
      "Access-Control-Allow-Methods": "POST, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type, X-Access-Code",
      "Vary": "Origin",
      "Cache-Control": "no-store",
    };
    if (origin && !allowedOrigins.includes(origin)) return json(403, { error: "Bu siteye erişim izni yok." }, cors);
    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: cors });
    if (request.method !== "POST") return json(405, { error: "Yalnızca POST kabul edilir." }, cors);
    if (!env.ACCESS_CODE) return json(503, { error: "EbeRadar erişimi henüz bağlı değil." }, cors);
    if (!(await accessCodeMatches(request.headers.get("X-Access-Code"), env.ACCESS_CODE))) {
      return json(401, { error: "Erişim kodu geçersiz." }, cors);
    }
    const path = new URL(request.url).pathname;
    if (path === "/atanalim-profile") return personalAtanalimSnapshot(env, cors);
    if (path !== "/") return json(404, { error: "Bu bölüm bulunamadı." }, cors);
    if (!env.AI) return json(503, { error: "Ücretsiz danışman henüz bağlı değil." }, cors);
    if (Number(request.headers.get("Content-Length")) > MAX_REQUEST_BYTES) {
      return json(413, { error: "Mesaj çok uzun." }, cors);
    }
    let body;
    try {
      const raw = await request.arrayBuffer();
      if (raw.byteLength > MAX_REQUEST_BYTES) return json(413, { error: "Mesaj çok uzun." }, cors);
      body = JSON.parse(new TextDecoder().decode(raw));
    } catch {
      return json(400, { error: "Geçersiz istek." }, cors);
    }
    if (!short(body?.question, 1800)) return json(400, { error: "Mesaj boş." }, cors);

    const encoder = new TextEncoder();
    const { readable, writable } = new TransformStream();
    const writer = writable.getWriter();
    const send = (event, value) => writer.write(encoder.encode(`event: ${event}\ndata: ${JSON.stringify(value)}\n\n`));
    void answer(body, env, send).catch(async error => {
      console.error("EbeRadar coach request failed", error?.code ?? error?.name ?? "unknown");
      await send("error", modelError(error));
    }).finally(() => writer.close()).catch(() => {});

    return new Response(readable, {
      headers: { ...cors, "Content-Type": "text/event-stream; charset=utf-8", "X-Content-Type-Options": "nosniff" },
    });
  },
};
