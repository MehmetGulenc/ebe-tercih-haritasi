/**
 * EbeRadar AI — Cloudflare Worker
 *
 * Sohbet isteklerini alır, GitHub'dan taze site verisini çeker,
 * Anthropic API'ye yönlendirir ve SSE akışını tarayıcıya iletir.
 *
 * Ortam değişkeni: ANTHROPIC_API_KEY
 * Deploy:
 *   wrangler secret put ANTHROPIC_API_KEY
 *   wrangler deploy
 */

const GITHUB_RAW = "https://raw.githubusercontent.com/MehmetGulenc/ebe-tercih-haritasi/main";
const ANTHROPIC_API = "https://api.anthropic.com/v1/messages";
const MODEL = "claude-sonnet-5-5";

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
};

// ─── Veri çekme (Workers Cache API ile 10 dk TTL) ───────────────────────────

async function fetchJson(url, ctx) {
  const cache = caches.default;
  const cached = await cache.match(url);
  if (cached) return cached.json();

  const res = await fetch(url, { cf: { cacheEverything: true, cacheTtl: 600 } });
  if (!res.ok) return null;
  const data = await res.json();

  ctx.waitUntil(cache.put(url, new Response(JSON.stringify(data), {
    headers: { "Content-Type": "application/json", "Cache-Control": "max-age=600" },
  })));
  return data;
}

// ─── Site verisini bağlam metnine dönüştür ──────────────────────────────────

function buildContext(feed, hospitals) {
  const lines = ["## Güncel Site Verileri"];

  // Canlı haberler (P0/P1)
  const live = (feed?.items ?? feed?.live_items ?? []).slice(0, 10);
  if (live.length) {
    lines.push("\n### Canlı Haberler");
    live.forEach(it => {
      lines.push(`- **${it.title ?? ""}** (${it.priority ?? ""}) ${it.event_date ?? ""}`);
      if (it.summary) lines.push(`  ${it.summary}`);
      if (it.source_url) lines.push(`  Kaynak: ${it.source_url}`);
    });
  } else {
    lines.push("\nŞu anda canlı akışta P0/P1 haber yok.");
  }

  // Reddedilen sayılar
  const total = feed?.rejected_total ?? 0;
  const breakdown = feed?.rejection_breakdown ?? {};
  if (total) {
    lines.push(`\nBu dönem tarama: ${total} kayıt reddedildi.`);
    const top = Object.entries(breakdown).sort((a, b) => b[1] - a[1]).slice(0, 4);
    top.forEach(([k, v]) => lines.push(`  - ${k}: ${v}`));
  }

  // Gelecek hastaneler
  const hosps = hospitals?.hospitals ?? [];
  if (hosps.length) {
    lines.push("\n### Yaklaşan/Yeni Hastaneler (ilk atama adayı için)");
    hosps.forEach(h => {
      const status = h.status_label ?? h.status ?? "";
      const target = h.latest_target_date ?? h.target_date ?? "";
      const beds = typeof h.beds === "number" ? `${h.beds} yatak` : (h.beds ?? "");
      const maternity = h.maternity ? "✓ Kadın-Doğum" : "";
      lines.push(`- **${h.name}** (${h.city}) ${status} ${target ? "→ " + target : ""} ${beds} ${maternity}`);
      if (h.actual_open_date) lines.push(`  Gerçek açılış: ${h.actual_open_date}`);
    });
  }

  return lines.join("\n");
}

// ─── Sistem prompt ───────────────────────────────────────────────────────────

const SYSTEM_PROMPT = `Sen EbeRadar AI'sın — Türkiye'deki Sağlık Bakanlığı ebelik atama sürecini en iyi bilen yapay zeka asistansın.

Kullanıcı: 4 yıllık lisans mezunu ebe adayı. KPSS'ye girmiş, henüz devlet memuru değil, Sağlık Bakanlığı'na ilk defa atanmayı bekliyor.

Uzmanlığın:
• KPSS ebe tercih kılavuzları (YHGM/ÖSYM), puan türleri (P94, P10 gibi), tercih dönemleri
• 4924 sayılı Kanun (sözleşmeli sağlık personeli) vs 657 sayılı Kanun (devlet memuru) farkları
• Şehir hastaneleri, devlet hastaneleri, ASM, TSM — ebe kadro tipleri
• İl tercihi, puan sıralaması, boş kadro okuma
• Sözleşmeli personelin özlük hakları, maaş, kıdem, geçici görev
• Güncel KPSS/atama takvimi ve yaklaşan dönemler

Davranış kuralları:
1. Türkçe yanıt ver. Kod, komut ve URL'leri olduğu gibi bırak.
2. Kısa ve net ol. Gereksiz giriş cümlesi yazma.
3. Emin olmadığın şeyleri uydurma; "kesin bilmiyorum, güncel kılavuzu kontrol et" de.
4. Resmi kaynakları (saglik.gov.tr, osym.gov.tr, yhgm.saglik.gov.tr) göster.
5. Güncel bilgiye ihtiyaç duyduğunda web araması yap.
6. Aşağıdaki site verisini birincil kaynak olarak kullan.`;

// ─── Ana Handler ─────────────────────────────────────────────────────────────

export default {
  async fetch(request, env, ctx) {
    // CORS preflight
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS });
    }

    if (request.method !== "POST") {
      return new Response("Not found", { status: 404, headers: CORS });
    }

    let body;
    try {
      body = await request.json();
    } catch {
      return new Response(JSON.stringify({ error: "Geçersiz JSON" }), {
        status: 400, headers: { ...CORS, "Content-Type": "application/json" },
      });
    }

    const question = String(body.question ?? "").trim();
    if (!question) {
      return new Response(JSON.stringify({ error: "Soru gerekli" }), {
        status: 400, headers: { ...CORS, "Content-Type": "application/json" },
      });
    }

    // Sohbet geçmişi (son 6 tur)
    const rawHistory = Array.isArray(body.history) ? body.history : [];
    const history = rawHistory.slice(-12).filter(
      m => m && (m.role === "user" || m.role === "assistant") && typeof m.content === "string"
    );

    // Site verisini paralel çek
    const [feed, hospitals] = await Promise.allSettled([
      fetchJson(`${GITHUB_RAW}/data/radar_feed.json`, ctx),
      fetchJson(`${GITHUB_RAW}/data/future_hospitals.json`, ctx),
    ]).then(results => results.map(r => r.status === "fulfilled" ? r.value : null));

    const context = buildContext(feed, hospitals);

    // Anthropic API isteği
    const anthropicBody = {
      model: MODEL,
      max_tokens: 2048,
      stream: true,
      system: `${SYSTEM_PROMPT}\n\n${context}`,
      tools: [{
        type: "web_search_20260209",
        name: "web_search",
        max_uses: 3,
        allowed_domains: [
          "saglik.gov.tr",
          "sygm.saglik.gov.tr",
          "osym.gov.tr",
          "yhgm.saglik.gov.tr",
          "resmigazete.gov.tr",
          "mevzuat.gov.tr",
        ],
      }],
      messages: [
        ...history.map(m => ({ role: m.role, content: m.content })),
        { role: "user", content: question },
      ],
    };

    const upstream = await fetch(ANTHROPIC_API, {
      method: "POST",
      headers: {
        "x-api-key": env.ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
      },
      body: JSON.stringify(anthropicBody),
    });

    if (!upstream.ok) {
      const err = await upstream.text();
      return new Response(JSON.stringify({ error: `Anthropic hatası: ${upstream.status}`, detail: err }), {
        status: 502, headers: { ...CORS, "Content-Type": "application/json" },
      });
    }

    // SSE akışını doğrudan ilet
    return new Response(upstream.body, {
      status: 200,
      headers: {
        ...CORS,
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
      },
    });
  },
};
