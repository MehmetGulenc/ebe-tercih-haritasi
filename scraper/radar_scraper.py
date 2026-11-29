import hashlib
import json
import os
import re
import ssl
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
os.makedirs(DATA_DIR, exist_ok=True)

FEED_PATH = os.path.join(DATA_DIR, "radar_feed.json")
STATUS_PATH = os.path.join(DATA_DIR, "source_status.json")

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; EbeRadarBot/1.0; +https://mehmetgulenc.github.io/ebe-tercih-haritasi/)"
}

# =====================================================================
# REAL VERIFIED SOURCES (Primary Official + Secondary Trusted RSS/HTML)
# =====================================================================
SOURCES = [
    {"id": "osym", "name": "ÖSYM Resmî Duyurular", "url": "https://www.osym.gov.tr/", "kind": "html", "tier": "official"},
    {"id": "yhgm", "name": "Sağlık Bakanlığı YHGM", "url": "https://yhgm.saglik.gov.tr/", "kind": "html", "tier": "official"},
    {"id": "saglik", "name": "T.C. Sağlık Bakanlığı", "url": "https://www.saglik.gov.tr/", "kind": "html", "tier": "official"},
    {"id": "hsgm", "name": "Halk Sağlığı GM (ASM/TSM)", "url": "https://hsgm.saglik.gov.tr/", "kind": "html", "tier": "official"},
    {"id": "resmigazete", "name": "T.C. Resmî Gazete", "url": "https://www.resmigazete.gov.tr/", "kind": "html", "tier": "official"},
    {"id": "aa_guncel", "name": "Anadolu Ajansı (Güncel)", "url": "https://www.aa.com.tr/tr/rss/default?cat=guncel", "kind": "rss", "tier": "secondary"},
    {"id": "trt_saglik", "name": "TRT Haber (Sağlık)", "url": "https://www.trthaber.com/saglik_articles.rss", "kind": "rss", "tier": "secondary"},
    {"id": "memurlar", "name": "Memurlar.net (Sağlık & KPSS)", "url": "https://news.google.com/rss/search?q=" + urllib.parse.quote('site:memurlar.net "Sağlık Bakanlığı" (ebe OR "personel alımı" OR kpss)') + "&hl=tr&gl=TR&ceid=TR:tr", "kind": "rss", "tier": "secondary"},
    {
        "id": "gnews_ebe",
        "name": "Google Haberler (Ebe & Sağlık Atama)",
        "url": "https://news.google.com/rss/search?q=" + urllib.parse.quote('"Sağlık Bakanlığı" (ebe OR "personel alımı" OR "38 bin" OR "tercih kılavuzu")') + "&hl=tr&gl=TR&ceid=TR:tr",
        "kind": "rss",
        "tier": "secondary",
    },
    {
        "id": "gnews_hosp",
        "name": "Google Haberler (Yeni Hastane Yatırımları)",
        "url": "https://news.google.com/rss/search?q=" + urllib.parse.quote('("şehir hastanesi" OR "devlet hastanesi") ("açılacak" OR "tamamlanıyor" OR "2027" OR "2028") "Sağlık Bakanlığı"') + "&hl=tr&gl=TR&ceid=TR:tr",
        "kind": "rss",
        "tier": "secondary",
    },
]

# =====================================================================
# SMART FILTERING & CLASSIFICATION (EbeRadar Spec Sec 5 & 6)
# =====================================================================
EXCLUDE_KW = [
    "işkur", "iskur", "sürekli işçi", "surekli isci", "temizlik görevlisi", "güvenlik görevlisi",
    "devlet hizmeti yükümlülüğü", "dhy", "hekim atama kurası", "eş durumu tayin",
    "il içi yer değiştirme", "iller arası tayin", "görevde yükselme", "unvan değişikliği",
    "sadece doktor", "uzman tabip kura"
]

DIRECT_KW = ["ebe alımı", "ebe kontenjan", "ebelik", "4603", "sözleşmeli sağlık personeli", "tercih kılavuzu", "kpss-2026", "kpss-2027", "kpss 2026", "kpss 2027", "yerleştirme sonuç"]
HIGH_KW = ["38 bin", "personel alımı", "kemal memişoğlu", "sağlık bakanlığı alım", "kadro talebi", "atama takvimi", "hekim dışı", "4/b", "45/a"]
HOSP_KW = ["şehir hastanesi", "yeni hastane", "devlet hastanesi", "kadın doğum", "doğum ünitesi", "aile sağlığı merkezi", "yatak kapasite", "hastane inşaat", "hizmete açıl", "temel atma"]
PROF_KW = ["normal doğum", "aile hekimliği yönetmeliği", "hyp", "gebe izlem", "ebelik yönetmeliği", "aile sağlığı çalışanı"]

def tr_low(s):
    return (s or "").lower().replace("İ", "i").replace("I", "ı")

def classify_item(title, desc, tier):
    txt = tr_low(f"{title} {desc}")
    has_ebe = ("ebe" in txt and "sebeb" not in txt and "bebek" not in txt) or "ebelik" in txt
    has_direct = any(k in txt for k in DIRECT_KW)
    has_high = any(k in txt for k in HIGH_KW)
    has_hosp = any(k in txt for k in HOSP_KW)
    has_prof = any(k in txt for k in PROF_KW)

    # Filter noise unless directly relevant to midwives / general health recruitment
    if any(k in txt for k in EXCLUDE_KW) and not (has_ebe or "38 bin" in txt or "sözleşmeli sağlık personeli" in txt):
        return None

    if has_direct and (has_ebe or "sağlık personeli" in txt or "kpss" in txt):
        cat = "Doğrudan İlgili"
        imp = 95 if has_ebe else 88
        why = "Doğrudan Lisans Ebe (4603) veya Sağlık Bakanlığı sözleşmeli personel atama/kılavuz sürecini ilgilendiriyor."
        action = "Resmî kılavuz/duyuruyu hemen kontrol edin; tercih tarihleri açıldıysa 30 tercih listenizi hazırlayın."
    elif has_high:
        cat = "Yüksek Önemli Gelişme"
        imp = 82 if ("38 bin" in txt or "memişoğlu" in txt) else 75
        why = "Henüz kılavuzu çıkmamış olsa da yeni Sağlık Bakanlığı personel alımı takvimi ve ebe kontenjanı sinyali taşıyor."
        action = "Şu an başvuru işlemi yok; kılavuz duyurusu için takipte kalın."
    elif has_hosp:
        cat = "Potansiyel İstihdam Fırsatı"
        imp = 68 if ("şehir hastanesi" in txt or "kadın doğum" in txt) else 62
        why = "Yeni hastane veya kapasite yatırımı gelecekteki ebe istihdam ihtiyacını dolaylı olarak artırabilir (kesin kontenjan garantisi değildir)."
        action = "Bilgilendirme amaçlıdır; açılış dönemine yakın atamalarda bu ili radarınızda tutun."
    elif has_prof:
        cat = "Mesleki Gelişme"
        imp = 56
        why = "Ebelik mesleği, ASM çalışma koşulları veya normal doğum politikalarındaki güncellemeleri içeriyor."
        action = "Bilgilendirme amaçlıdır."
    else:
        return None

    if tier == "official":
        imp = min(100, imp + 5)
        verify = "Resmî ve Kesinleşmiş" if cat == "Doğrudan İlgili" else "Resmî Açıklama / Plan"
    else:
        verify = "Güvenilir İkincil Kaynak"

    return {
        "cat": cat,
        "imp": imp,
        "verify": verify,
        "why": why,
        "action": action,
    }

def fetch_url(url, timeout=18):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, context=CTX, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")

def parse_rss(xml_text, src):
    items = []
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return items
    for item in root.findall(".//item")[:40]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = re.sub(r"<[^>]+>", " ", (item.findtext("description") or "")).strip()
        desc = re.sub(r"\s+", " ", desc)[:260]
        pub = (item.findtext("pubDate") or "").strip()
        if title and link:
            items.append({"title": title, "url": link, "desc": desc, "pub": pub, "src": src["name"], "tier": src["tier"]})
    return items

def parse_html_links(html_text, src):
    items = []
    seen = set()
    for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html_text, flags=re.I | re.S):
        href, text = m.group(1).strip(), re.sub(r"<[^>]+>", " ", m.group(2))
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < 18 or len(text) > 220:
            continue
        full_url = urllib.parse.urljoin(src["url"], href)
        if full_url in seen or not full_url.startswith("http"):
            continue
        seen.add(full_url)
        items.append({"title": text, "url": full_url, "desc": "", "pub": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "src": src["name"], "tier": src["tier"]})
    return items[:60]

def send_notifications(new_items):
    high_items = [x for x in new_items if x["imp"] >= 70][:5]
    if not high_items:
        return
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip()

    for it in high_items:
        msg = (
            f"🩺 EbeRadar ({it['cat']} • {it['imp']}/100)\n"
            f"📌 {it['title']}\n"
            f"🏛️ {it['src']} ({it['verify']})\n"
            f"💡 {it['why']}\n"
            f"🔗 {it['url']}"
        )
        if tg_token and tg_chat:
            try:
                data = urllib.parse.urlencode({"chat_id": tg_chat, "text": msg}).encode()
                req = urllib.request.Request(f"https://api.telegram.org/bot{tg_token}/sendMessage", data=data)
                urllib.request.urlopen(req, context=CTX, timeout=12)
            except Exception as e:
                print("Telegram err:", e)
        if ntfy_topic:
            try:
                req = urllib.request.Request(
                    f"https://ntfy.sh/{ntfy_topic}",
                    data=msg.encode("utf-8"),
                    headers={"Title": f"EbeRadar: {it['cat']}", "Priority": "high" if it["imp"] >= 85 else "default"}
                )
                urllib.request.urlopen(req, context=CTX, timeout=12)
            except Exception as e:
                print("ntfy err:", e)

def main():
    import sys
    if "--test-notify" in sys.argv:
        test_item = [{
            "cat": "Test Bildirimi",
            "imp": 99,
            "title": "EbeRadar bildirim sistemi başarıyla bağlandı! Yeni ebe alımı, tercih kılavuzu ve Bakan açıklamaları bu kanaldan anlık gelecek.",
            "src": "EbeRadar Sistem",
            "verify": "Aktif",
            "why": "GitHub Actions 30 dakikalık otomatik tarama ve bildirim hattı doğrulandı.",
            "url": "https://mehmetgulenc.github.io/ebe-tercih-haritasi/"
        }]
        send_notifications(test_item)
        print("Test notification dispatched.")
        return

    existing = []
    if os.path.exists(FEED_PATH):
        try:
            with open(FEED_PATH, encoding="utf-8") as f:
                existing = json.load(f).get("items", [])
        except Exception:
            existing = []

    seen_ids = {x["id"] for x in existing}
    status_list = []
    new_items = []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for src in SOURCES:
        st = {"id": src["id"], "name": src["name"], "url": src["url"], "tier": src["tier"], "ok": False, "found": 0, "matched": 0, "checked_at": now_iso, "error": None}
        try:
            raw = fetch_url(src["url"])
            parsed = parse_rss(raw, src) if src["kind"] == "rss" else parse_html_links(raw, src)
            st["ok"] = True
            st["found"] = len(parsed)
            for p in parsed:
                cls = classify_item(p["title"], p["desc"], src["tier"])
                if not cls:
                    continue
                st["matched"] += 1
                item_id = hashlib.md5(tr_low(p["title"]).encode("utf-8")).hexdigest()[:12]
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                new_items.append({
                    "id": item_id,
                    "title": p["title"],
                    "url": p["url"],
                    "desc": p["desc"],
                    "src": p["src"],
                    "tier": p["tier"],
                    "pub": p["pub"] or now_iso[:10],
                    "fetched_at": now_iso,
                    **cls,
                })
        except Exception as e:
            st["error"] = str(e)[:120]
        status_list.append(st)
        print(f"[{src['id']:12s}] ok={st['ok']} found={st['found']} matched={st['matched']} err={st['error']}")

    merged = new_items + existing
    merged.sort(key=lambda x: (x.get("fetched_at", ""), x.get("imp", 0)), reverse=True)
    merged = merged[:150]

    with open(FEED_PATH, "w", encoding="utf-8") as f:
        json.dump({"updated_at": now_iso, "total": len(merged), "items": merged}, f, ensure_ascii=False, indent=2)

    with open(STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump({"updated_at": now_iso, "sources": status_list}, f, ensure_ascii=False, indent=2)

    print(f"Done! New items: {len(new_items)}, Total archived: {len(merged)}")
    if new_items:
        send_notifications(new_items)

if __name__ == "__main__":
    main()
