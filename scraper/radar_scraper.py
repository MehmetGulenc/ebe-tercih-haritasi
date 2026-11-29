import hashlib
import json
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
os.makedirs(DATA_DIR, exist_ok=True)

ARCHIVE_PATH = os.path.join(DATA_DIR, "official_archive.json")
FEED_PATH = os.path.join(DATA_DIR, "radar_feed.json")
STATUS_PATH = os.path.join(DATA_DIR, "source_status.json")

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
}

# =====================================================================
# STRICT OFFICIAL-ONLY (.gov.tr) SOURCES — ZERO CLICKBAIT / ZERO SEO
# =====================================================================
OFFICIAL_SOURCES = [
    {"id": "osym", "name": "ÖSYM (Resmî)", "org": "ÖSYM", "url": "https://www.osym.gov.tr/", "focus": "atama"},
    {"id": "yhgm", "name": "YHGM — Yönetim Hizmetleri GM", "org": "Sağlık Bakanlığı YHGM", "url": "https://yhgm.saglik.gov.tr/", "focus": "atama"},
    {"id": "saglik", "name": "T.C. Sağlık Bakanlığı", "org": "T.C. Sağlık Bakanlığı", "url": "https://www.saglik.gov.tr/", "focus": "genel"},
    {"id": "sygm", "name": "SYGM — Sağlık Yatırımları GM", "org": "Sağlık Bakanlığı SYGM", "url": "https://sygm.saglik.gov.tr/", "focus": "yatirim"},
    {"id": "khgm", "name": "KHGM — Kamu Hastaneleri GM", "org": "Sağlık Bakanlığı KHGM", "url": "https://khgm.saglik.gov.tr/", "focus": "hastane"},
    {"id": "hsgm", "name": "HSGM — Halk Sağlığı GM", "org": "Sağlık Bakanlığı HSGM", "url": "https://hsgm.saglik.gov.tr/", "focus": "mevzuat"},
    {"id": "shgm", "name": "SHGM — Sağlık Hizmetleri GM", "org": "Sağlık Bakanlığı SHGM", "url": "https://shgm.saglik.gov.tr/", "focus": "mevzuat"},
    {"id": "resmigazete", "name": "T.C. Resmî Gazete", "org": "T.C. Resmî Gazete", "url": "https://www.resmigazete.gov.tr/", "focus": "mevzuat"},
    {"id": "sbb", "name": "Strateji ve Bütçe Başkanlığı", "org": "T.C. Cumhurbaşkanlığı SBB", "url": "https://www.sbb.gov.tr/", "focus": "yatirim"},
]

# =====================================================================
# STRICT REJECTION RULES (Noise, Clickbait, Irrelevant Professions)
# =====================================================================
CLICKBAIT_KW = [
    "ne zaman", "müjde", "son dakika", "flaş", "heyecanlandıran", "belli oldu mu",
    "iddia", "söylenti", "kulis", "merakla beklenen", "ne kadar olacak"
]

NOISE_KW = [
    "işkur", "sürekli işçi", "temizlik", "güvenlik görevlisi", "şoför", "bakım onarım",
    "devlet hizmeti yükümlülüğü", "dhy", "hekim atama", "uzman tabip", "tabip kura",
    "eş durumu", "il içi", "iller arası", "yer değiştirme", "tayin", "mazeret",
    "görevde yükselme", "unvan değişikliği", "kurum içi", "naklen", "kuraya",
    "diş tabibi", "eczacı kura", "tıpta uzmanlık", "tus ", "dus ", "ydus",
    "açıköğretim", "ales", "yds", "yks", "msü", "dgs",
    "tanıtım filmi", "video", "fotoğraf", "galeri", "disiplin kurulları",
    "rehberi", "kitapçığı", "broşür", "afiş", "eğitim modülü", "sempozyum", "kongre",
    "hastanelerimiz", "listesi", "iletişim", "hakkımızda", "2014/", "2015/", "2016/", "2017/", "2018/",
    "anaokulu", "başvuru formu", "amacı ve hedefi", "sağlık kabinlerinin"
]

DIRECT_ASSIGNMENT_KW = [
    "tercih kılavuzu", "yerleştirme sonuç", "pozisyonlarına yerleştirme",
    "kpss-2026", "kpss-2027", "kpss 2026", "kpss 2027",
    "personel alımı ilanı", "sözleşmeli sağlık personeli alım", "ebe alım"
]
STATEMENT_KW = [
    "38 bin", "hekim dışı", "personel alımı", "kadro ihdas", "istihdam plan", "atama takvim"
]
HOSP_INVEST_KW = [
    "yatırım programı", "hizmete açıl", "temel atma", "açılış", "tamamland",
    "2026 yılı yatırım", "2027 yılı yatırım", "2028"
]
POLICY_KW = [
    "normal doğum", "aile hekimliği yönetmeliği", "ebelik yönetmeliği",
    "sözleşmeli sağlık personeli atama ve nakil yönetmeliği", "gebe okulu"
]

def tr_low(s):
    return (s or "").lower().replace("İ", "i").replace("I", "ı")

def norm_event_key(cat, title):
    """Event-based deduplication fingerprint (ignores minor title wording differences)."""
    t = tr_low(title)
    t = re.sub(r"[^a-zçğıöşü0-9\s]", " ", t)
    stop = {"ve", "ile", "için", "hakkında", "duyuru", "ilan", "sağlık", "bakanlığı", "t", "c", "yılı", "yılında"}
    words = sorted({w for w in t.split() if len(w) > 2 and w not in stop})
    sig = f"{cat}|{' '.join(words[:7])}"
    return hashlib.md5(sig.encode("utf-8")).hexdigest()[:12]

def evaluate_official_item(title, url, src):
    """Returns (record_dict, None) if accepted, or (None, rejection_reason) if rejected."""
    t = tr_low(title)
    if len(title.strip()) < 22:
        return None, "Kısa / Menü Linki"
    if any(k in t for k in CLICKBAIT_KW):
        return None, "Soru / Clickbait Başlık"

    has_ebe = ("ebe" in t and "sebeb" not in t and "bebek" not in t) or "ebelik" in t
    if any(k in t for k in NOISE_KW) and not (has_ebe or "sözleşmeli sağlık personeli" in t):
        return None, "İşçi / Hekim / Tayin / DHY"

    # Must be a .gov.tr URL
    host = urllib.parse.urlparse(url).netloc.lower()
    if not host.endswith(".gov.tr"):
        return None, "Resmî Olmayan Alan Adı"

    is_pdf = url.lower().endswith(".pdf")

    if any(k in t for k in DIRECT_ASSIGNMENT_KW) and (
        "sağlık" in t or "ebe" in t or src["id"] in ("yhgm", "saglik", "hsgm")
    ):
        cat = "Kesinleşmiş Atamalar"
        certainty = "Resmî ve Kesinleşmiş"
        why = "Sağlık Bakanlığı sözleşmeli sağlık personeli (4603 Lisans Ebe) atama veya kılavuz sürecine dair doğrudan resmî duyurudur."
        action = "Resmî metni/kılavuzu inceleyin; tercih tarihleri açıldıysa 30 tercih listenizi hazırlayın."
        notify = True
    elif any(k in t for k in STATEMENT_KW):
        cat = "Resmî İstihdam Açıklamaları"
        certainty = "Resmî Açıklama — Detay Bekleniyor"
        why = "Yeni personel alımı planı veya istihdam takvimine dair resmî kurum açıklamasıdır."
        action = "Şu an başvuru yok; kılavuz ve ebe kontenjanı açıklandığında yeniden bildirim gönderilir."
        notify = True
    elif any(k in t for k in HOSP_INVEST_KW) and src["id"] in ("sygm", "khgm", "saglik", "sbb", "hsgm"):
        cat = "Sağlık Yatırımları"
        certainty = "Resmî Plan / Hedef"
        why = "Yeni hastane, doğum ünitesi veya ASM yatırımı gelecekteki ebe ihtiyacını dolaylı olarak etkileyebilir (kesin kontenjan garantisi değildir)."
        action = "Bilgilendirme amaçlıdır."
        notify = ("şehir hastanesi" in t or "yatırım programı" in t)
    elif any(k in t for k in POLICY_KW):
        cat = "Mevzuat ve Politikalar"
        certainty = "Resmî ve Kesinleşmiş"
        why = "Ebelik mesleği, normal doğum eylem planı veya 1. basamak çalışma koşullarını ilgilendiren resmî düzenlemedir."
        action = "Bilgilendirme amaçlıdır."
        notify = ("yönetmeliği" in t or "resmigazete" == src["id"])
    else:
        return None, "Ebe İstihdamıyla İlgisiz"

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ev_id = norm_event_key(cat, title)
    return {
        "id": ev_id,
        "cat": cat,
        "title": title.strip(),
        "who": src["org"],
        "event_date": now_iso,
        "certainty": certainty,
        "summary": title.strip(),
        "change": "Resmî kurum sayfasında yeni tespit edildi.",
        "why": why,
        "action": action,
        "source_url": url,
        "pdf_url": url if is_pdf else None,
        "verified_at": now_iso,
        "notify_eligible": notify,
    }, None

def fetch_html(url, timeout=16):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, context=CTX, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")

def extract_links(html_text, base_url):
    links = []
    seen = set()
    for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html_text, flags=re.I | re.S):
        href = m.group(1).strip()
        txt = re.sub(r"<[^>]+>", " ", m.group(2))
        txt = re.sub(r"\s+", " ", txt).strip()
        if not txt or len(txt) > 240:
            continue
        full_url = urllib.parse.urljoin(base_url, href)
        if full_url in seen or not full_url.startswith("http"):
            continue
        seen.add(full_url)
        links.append((txt, full_url))
    return links

def send_notifications(items):
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not ((tg_token and tg_chat) or ntfy_topic):
        return

    for it in items[:3]:
        msg = (
            f"🩺 EbeRadar Resmî Bilgi ({it['cat']})\n"
            f"📌 {it['title']}\n"
            f"🏛️ Kaynak: {it['who']} ({it['certainty']})\n"
            f"💡 {it['why']}\n"
            f"⚡ {it['action']}\n"
            f"🔗 {it['source_url']}"
        )
        if tg_token and tg_chat:
            try:
                data = urllib.parse.urlencode({"chat_id": tg_chat, "text": msg}).encode()
                urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{tg_token}/sendMessage", data=data), context=CTX, timeout=12)
            except Exception as e:
                print("Telegram err:", e)
        if ntfy_topic:
            try:
                req = urllib.request.Request(
                    f"https://ntfy.sh/{ntfy_topic}",
                    data=msg.encode("utf-8"),
                    headers={"Title": f"EbeRadar: {it['cat']}", "Priority": "high"}
                )
                urllib.request.urlopen(req, context=CTX, timeout=12)
            except Exception as e:
                print("ntfy err:", e)

def main():
    if "--test-notify" in sys.argv:
        send_notifications([{
            "cat": "Test Bildirimi",
            "title": "EbeRadar Resmî Bilgi Merkezi bildirim hattı aktif! Sadece doğrulanmış resmî (.gov.tr) gelişmelerde bildirim alacaksınız.",
            "who": "EbeRadar Sistem",
            "certainty": "Resmî Kaynak Zorunlu",
            "why": "Tıklanma/SEO haberleri kapatıldı; yalnızca doğrulanmış resmî kurum duyuruları gönderilir.",
            "action": "Herhangi bir işlem gerekmez.",
            "source_url": "https://mehmetgulenc.github.io/ebe-tercih-haritasi/"
        }])
        print("Test notification dispatched.")
        return

    # Load curated official archive (never triggers notifications)
    archive_items = []
    if os.path.exists(ARCHIVE_PATH):
        with open(ARCHIVE_PATH, encoding="utf-8") as f:
            archive_items = json.load(f).get("records", [])

    # Load existing live verified items + cumulative rejection stats
    prev_live = []
    prev_rejected = 0
    if os.path.exists(FEED_PATH):
        try:
            with open(FEED_PATH, encoding="utf-8") as f:
                old = json.load(f)
                prev_live = old.get("live_items", [])
                prev_rejected = old.get("rejected_total", 0)
        except Exception:
            pass

    seen_ids = {x["id"] for x in archive_items} | {x["id"] for x in prev_live}
    new_live = []
    rejected_run = 0
    rejection_breakdown = {}
    status_list = []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for src in OFFICIAL_SOURCES:
        st = {"id": src["id"], "name": src["name"], "url": src["url"], "ok": False, "scanned": 0, "accepted": 0, "rejected": 0, "checked_at": now_iso, "error": None}
        try:
            html = fetch_html(src["url"])
            links = extract_links(html, src["url"])
            st["ok"] = True
            st["scanned"] = len(links)
            for txt, u in links:
                rec, reason = evaluate_official_item(txt, u, src)
                if reason:
                    st["rejected"] += 1
                    rejected_run += 1
                    rejection_breakdown[reason] = rejection_breakdown.get(reason, 0) + 1
                    continue
                if rec["id"] in seen_ids:
                    st["rejected"] += 1
                    rejected_run += 1
                    rejection_breakdown["Mükerrer Olay"] = rejection_breakdown.get("Mükerrer Olay", 0) + 1
                    continue
                seen_ids.add(rec["id"])
                st["accepted"] += 1
                new_live.append(rec)
        except Exception as e:
            st["error"] = str(e)[:120]
        status_list.append(st)
        print(f"[{src['id']:12s}] ok={st['ok']} scanned={st['scanned']:3d} accepted={st['accepted']:2d} rejected={st['rejected']:3d} err={st['error']}")

    all_live = (new_live + prev_live)[:100]
    merged_records = all_live + archive_items
    total_rejected = prev_rejected + rejected_run

    with open(FEED_PATH, "w", encoding="utf-8") as f:
        json.dump({
            "updated_at": now_iso,
            "verified_count": len(merged_records),
            "rejected_total": total_rejected,
            "rejected_last_run": rejected_run,
            "rejection_breakdown": rejection_breakdown,
            "live_items": all_live,
            "items": merged_records,
        }, f, ensure_ascii=False, indent=2)

    with open(STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump({"updated_at": now_iso, "sources": status_list}, f, ensure_ascii=False, indent=2)

    print(f"Verified total: {len(merged_records)} | New live: {len(new_live)} | Rejected this run: {rejected_run}")

    # Send notifications ONLY for genuinely new, notify-eligible official items (skip on very first live seed if prev_live was empty? Only notify when prev_live already existed OR direct assignment!)
    notify_batch = [x for x in new_live if x.get("notify_eligible")]
    if notify_batch and len(prev_live) > 0:
        send_notifications(notify_batch)

if __name__ == "__main__":
    main()
