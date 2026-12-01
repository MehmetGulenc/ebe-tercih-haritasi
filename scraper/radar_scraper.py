"""EbeRadar v2 çekirdeği.

Resmî (.gov.tr) ÖSYM / YHGM / Sağlık Bakanlığı kaynaklarını keşfeder, duyuru
detayını ve PDF eklerini okur, her belgeyi lisans ebe adayı açısından
sınıflandırır (P0/P1 canlı akış, P2 arşiv, P3 ret), eski akış/arşivi kalıcı
kimlikle göç ettirir ve bildirim durumunu tekrar göndermeyecek biçimde tutar.

Sözleşme:
    run(data_dir, fetcher=None, now=None, discover=True, notify=False,
        notifier=None, deliver_only=False) -> rapor dict
    fetcher(url) -> {"url": str, "content": bytes, "content_type": str}
        (hata durumunda exception fırlatır)
    notifier(message: dict) -> bool   (True = teslim edildi)

CLI: python3 scraper/radar_scraper.py --help
"""
import argparse
import copy
import hashlib
import io
import json
import os
import re
import shutil
import ssl
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    TR_TZ = ZoneInfo("Europe/Istanbul")
except Exception:  # pragma: no cover - zoneinfo verisi yoksa sabit ofset
    TR_TZ = timezone(timedelta(hours=3))

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import hospital_evidence as hev
except Exception:  # pragma: no cover - hastane modülü yoksa çekirdek yine çalışır
    hev = None

SCHEMA_VERSION = 2
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DATA_DIR = os.path.join(ROOT, "data")

FEED_FILE = "radar_feed.json"
ARCHIVE_FILE = "official_archive.json"
STATUS_FILE = "source_status.json"
STATE_FILE = "notification_state.json"
HOSPITAL_FILE = "future_hospitals.json"
BACKUP_DIR = "legacy_backup"

DATE_FIELDS = (
    "published_at", "event_date", "effective_date", "repealed_at",
    "target_date", "first_seen_at", "last_checked_at", "last_changed_at",
)

USER_AGENT = "Mozilla/5.0 (compatible; EbeRadar/2.0; +https://github.com/)"
MAX_DETAILS_PER_SOURCE = 20
RECHECK_DAYS = 7  # eski (yayımı >45 gün) ve bilinen belgeler en çok haftada bir yeniden okunur
MAX_ATTACHMENTS_PER_DOC = 3
ATTACHMENT_LOOKBACK_DAYS = 120
CURRENT_DAYS = 45
RECENT_POLICY_DAYS = 60
MAX_DELIVERY_ATTEMPTS = 3
PENDING_EXPIRY_DAYS = 14
MAX_REJECTED_KEEP = 400

# --------------------------------------------------------------------------
# Kaynaklar. parser: osym_list | saglik_list | links. critical=True olanların
# hepsi keşifte başarısız olursa koşu çıkış kodu 1 döner.
# --------------------------------------------------------------------------
OFFICIAL_SOURCES = [
    {"id": "osym_kpss", "publisher": "ÖSYM", "url": "https://www.osym.gov.tr/SinavGrubu/Index/3",
     "parser": "osym_list", "critical": True, "scope": "KPSS duyuruları (son dönem)"},
    {"id": "osym_kpss_duyurular", "publisher": "ÖSYM", "url": "https://www.osym.gov.tr/SinavGrubu/Menu/335",
     "parser": "osym_list", "critical": True, "scope": "KPSS duyuru arşivi"},
    {"id": "osym_kilavuzlar", "publisher": "ÖSYM", "url": "https://www.osym.gov.tr/SinavGrubu/Menu/338",
     "parser": "osym_list", "critical": True, "scope": "KPSS tercih kılavuzları arşivi"},
    {"id": "osym_sayisal", "publisher": "ÖSYM", "url": "https://www.osym.gov.tr/SinavGrubu/Menu/341",
     "parser": "osym_list", "critical": False, "scope": "KPSS yerleştirme sayısal bilgileri"},
    {"id": "osym_duyurular", "publisher": "ÖSYM", "url": "https://www.osym.gov.tr/Duyurular/Index",
     "parser": "osym_list", "critical": True, "scope": "ÖSYM genel duyurular"},
    {"id": "yhgm_duyurular", "publisher": "Sağlık Bakanlığı YHGM",
     "url": "https://yhgm.saglik.gov.tr/TR%2C10084/duyurular.html",
     "parser": "saglik_list", "critical": True, "scope": "YHGM duyurular (1-6. sayfa)", "pages": 6, "page_param": "Sayfa"},
    {"id": "saglik_is_ilanlari", "publisher": "T.C. Sağlık Bakanlığı", "url": "https://www.saglik.gov.tr/is-ilanlari/",
     "parser": "saglik_list", "critical": False, "scope": "Bakanlık iş ilanları"},
    {"id": "saglik", "publisher": "T.C. Sağlık Bakanlığı", "url": "https://www.saglik.gov.tr/",
     "parser": "saglik_list", "critical": False, "scope": "Bakanlık ana sayfa bağlantıları (yalnız keşif)"},
    {"id": "sygm", "publisher": "Sağlık Bakanlığı SYGM", "url": "https://sygm.saglik.gov.tr/",
     "parser": "saglik_list", "critical": False, "scope": "Sağlık yatırımları (yalnız keşif)"},
    {"id": "khgm", "publisher": "Sağlık Bakanlığı KHGM", "url": "https://khgm.saglik.gov.tr/",
     "parser": "saglik_list", "critical": False, "scope": "Kamu hastaneleri (yalnız keşif)"},
]

# Resmî Gazete kaldırma/değişiklik kaynakları: her koşuda okunur, sonuç
# official_archive.legal_references içinde kalıcıdır. SEED değerleri
# 29.11.2026'da doğrulanmış TLS ile birincil metinden alınmıştır ve ağ yokken
# kullanılır; ağ varsa birincil metinden yeniden üretilir.
LEGAL_REFERENCE_SOURCES = [
    "https://www.resmigazete.gov.tr/eskiler/2015/02/20150211-11.htm",
    "https://www.resmigazete.gov.tr/eskiler/2019/02/20190209-10.htm",
]
LEGAL_REFERENCE_SEED = [
    {
        "kind": "repeal",
        "repealed_title": "Sözleşmeli Sağlık Personeli Atama ve Nakil Yönetmeliği",
        "repealed_doc_date": "2003-09-02",
        "repealed_rg_no": "25217",
        "repealed_at": "2015-02-11",
        "by_title": "Sağlık Bakanlığı ve Bağlı Kuruluşları 4924 Sayılı Kanuna Tabi Sözleşmeli Sağlık Personeli Atama ve Yer Değiştirme Yönetmeliği",
        "evidence": {
            "url": "https://www.resmigazete.gov.tr/eskiler/2015/02/20150211-11.htm",
            "publisher": "T.C. Resmî Gazete",
            "doc_title": "Sağlık Bakanlığı ve Bağlı Kuruluşları 4924 Sayılı Kanuna Tabi Sözleşmeli Sağlık Personeli Atama ve Yer Değiştirme Yönetmeliği (RG 11.02.2015/29264)",
            "doc_date": "2015-02-11",
            "locator": "MADDE 7 (1)",
            "quote": "(1) 2/9/2003 tarihli ve 25217 sayılı Resmî Gazete’de yayımlanan Sözleşmeli Sağlık Personeli Atama ve Nakil Yönetmeliği yürürlükten kaldırılmıştır.",
            "doc_type": "html",
        },
        "seed": True,
    },
    {
        "kind": "amendment",
        "amended_title": "Sağlık Bakanlığı ve Bağlı Kuruluşları 4924 Sayılı Kanuna Tabi Sözleşmeli Sağlık Personeli Atama ve Yer Değiştirme Yönetmeliği",
        "amended_at": "2019-02-09",
        "evidence": {
            "url": "https://www.resmigazete.gov.tr/eskiler/2019/02/20190209-10.htm",
            "publisher": "T.C. Resmî Gazete",
            "doc_title": "4924 Sayılı Kanuna Tabi Sözleşmeli Sağlık Personeli Atama ve Yer Değiştirme Yönetmeliğinde Değişiklik (RG 09.02.2019/30681)",
            "doc_date": "2019-02-09",
            "locator": "MADDE 1",
            "quote": "11/2/2015 tarihli ve 29264 sayılı Resmî Gazete’de yayımlanan Sağlık Bakanlığı ve Bağlı Kuruluşları 4924 Sayılı Kanuna Tabi Sözleşmeli Sağlık Personeli Atama ve Yer Değiştirme Yönetmeliğinin adı “SAĞLIK BAKANLIĞI 4924 SAYILI KANUNA TABİ SÖZLEŞMELİ SAĞLIK PERSONELİ ATAMA VE YER DEĞİŞTİRME YÖNETMELİĞİ” şeklinde değiştirilmiştir.",
            "doc_type": "html",
        },
        "seed": True,
    },
]

# Eski kayıtların ana sayfa yerine işaret ettiği birincil belgeler (göçte
# yalnızca ağ açıkken okunur; alıntı her zaman okunan metinden üretilir).
LEGACY_PRIMARY_URLS = {
    "arch-2026-38bin": "https://www.saglik.gov.tr/TR-127107/saglik-bakanliginin-2027-yili-butcesi-tbmm-plan-ve-butce-komisyonunda-kabul-edildi.html",
    "arch-2027-46hastane": "https://www.saglik.gov.tr/TR-127107/saglik-bakanliginin-2027-yili-butcesi-tbmm-plan-ve-butce-komisyonunda-kabul-edildi.html",
    "febecfe618a4": "https://bursaism.saglik.gov.tr/TR%2C189392/bursa-sehir-hastanesinde-bir-yilda-bir-bucuk-milyon-poliklinik-hizmeti.html",
}

HOMEPAGE_PATHS = {"", "/", "/index.html", "/index.htm", "/index.php", "/default.aspx",
                  "/anasayfa", "/anasayfa.html", "/tr", "/home"}

MONTHS = {"ocak": 1, "subat": 2, "mart": 3, "nisan": 4, "mayis": 5, "haziran": 6, "temmuz": 7,
          "agustos": 8, "eylul": 9, "ekim": 10, "kasim": 11, "aralik": 12}
MONTH_RE = "(?:ocak|subat|mart|nisan|mayis|haziran|temmuz|agustos|eylul|ekim|kasim|aralik)"
AYLAR = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"]

ILLER = ["adana", "adiyaman", "afyonkarahisar", "agri", "aksaray", "amasya", "ankara", "antalya", "ardahan",
         "artvin", "aydin", "balikesir", "bartin", "batman", "bayburt", "bilecik", "bingol", "bitlis", "bolu",
         "burdur", "bursa", "canakkale", "cankiri", "corum", "denizli", "diyarbakir", "duzce", "edirne", "elazig",
         "erzincan", "erzurum", "eskisehir", "gaziantep", "giresun", "gumushane", "hakkari", "hatay", "igdir",
         "isparta", "istanbul", "izmir", "kahramanmaras", "karabuk", "karaman", "kars", "kastamonu", "kayseri",
         "kilis", "kirikkale", "kirklareli", "kirsehir", "kocaeli", "konya", "kutahya", "malatya", "manisa",
         "mardin", "mersin", "mugla", "mus", "nevsehir", "nigde", "ordu", "osmaniye", "rize", "sakarya",
         "samsun", "sanliurfa", "siirt", "sinop", "sirnak", "sivas", "tekirdag", "tokat", "trabzon", "tunceli",
         "usak", "van", "yalova", "yozgat", "zonguldak"]

# --------------------------------------------------------------------------
# Metin yardımcıları
# --------------------------------------------------------------------------
_FOLD = str.maketrans("çğıöşüâîû", "cgiosuaiu")


def tr_lower(s):
    return (s or "").replace("İ", "i").replace("I", "ı").lower()


def fold(s):
    """Türkçe küçük harf + aksan katlama + boşluk/KPSS dönem onarımı."""
    t = tr_lower(s).translate(_FOLD).replace("̇", "")
    t = re.sub(r"[’'`]", "'", t)
    t = re.sub(r"\s+", " ", t)
    # pypdf: "KPSS -2025 /5", "KPSS -2025/ 5" → "kpss-2025/5"
    t = re.sub(r"kpss\s*-\s*(20\d\d)\s*[/\-]\s*(\d{1,2})\b", r"kpss-\1/\2", t)
    t = re.sub(r"kpss\s+(20\d\d)\s*[/\-]\s*(\d{1,2})\b", r"kpss-\1/\2", t)
    return t.strip()


def clean_ws(s):
    return re.sub(r"\s+", " ", s or "").strip()


def sha(s, n=12):
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:n]


def host_of(url):
    return (urllib.parse.urlparse(url or "").hostname or "").lower()


def is_official(url):
    h = host_of(url)
    return urllib.parse.urlparse(url or "").scheme == "https" and (h == "gov.tr" or h.endswith(".gov.tr"))


def is_homepage(url):
    path = (urllib.parse.urlparse(url or "").path or "/").rstrip("/").lower() or "/"
    return path in HOMEPAGE_PATHS


def canonical_url(url):
    p = urllib.parse.urlparse(url or "")
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = urllib.parse.unquote(p.path or "/").replace(",", "-").rstrip("/") or "/"
    return f"{host}{path.lower()}"


def has_ebe(ft):
    """Folded metinde 'ebe'/'ebelik' sözcüğü (bebek, sebep vb. hariç)."""
    return bool(re.search(r"(?<![a-z])ebe(?:lik|ler|lerin|nin|ye|si)?(?![a-z])", ft))


def sentences(text):
    parts = re.split(r"(?<=[.!?])\s+(?=[A-ZÇĞİÖŞÜ0-9(“\"])|\n+", text or "")
    return [clean_ws(p) for p in parts if clean_ws(p)]


# --------------------------------------------------------------------------
# Tarih yardımcıları
# --------------------------------------------------------------------------
def _mk(y, m, d):
    try:
        return date(int(y), int(m), int(d)).isoformat()
    except (ValueError, TypeError):
        return None


def parse_dates(text):
    """Folded veya ham metindeki tam tarihler (sıralı, ISO)."""
    ft = fold(text)
    out = []
    for m in re.finditer(r"(?<!\d)(\d{1,2})\s+(" + MONTH_RE + r")\s+((?:19|20)\d\d)", ft):
        v = _mk(m.group(3), MONTHS[m.group(2)], m.group(1))
        if v:
            out.append((m.start(), v))
    for m in re.finditer(r"(?<!\d)(\d{1,2})[./](\d{1,2})[./]((?:19|20)\d\d)(?!\d)", ft):
        v = _mk(m.group(3), m.group(2), m.group(1))
        if v:
            out.append((m.start(), v))
    for m in re.finditer(r"(?<!\d)((?:19|20)\d\d)-(\d{2})-(\d{2})(?!\d)", ft):
        v = _mk(m.group(1), m.group(2), m.group(3))
        if v:
            out.append((m.start(), v))
    return [v for _, v in sorted(out)]


def first_date(text):
    d = parse_dates(text)
    return d[0] if d else None


def parse_range(ft):
    """'29 eylul-06 ekim 2025', '30 kasim-7 aralik 2026', '1-5 ekim 2026' → (start, end)."""
    m = re.search(r"(?<!\d)(\d{1,2})\s*(" + MONTH_RE + r")?\s*((?:19|20)\d\d)?\s*[-–]\s*(\d{1,2})\s+("
                  + MONTH_RE + r")\s+((?:19|20)\d\d)", ft)
    if not m:
        return None, None
    y2, m2 = int(m.group(6)), MONTHS[m.group(5)]
    m1 = MONTHS[m.group(2)] if m.group(2) else m2
    y1 = int(m.group(3)) if m.group(3) else (y2 - 1 if m1 > m2 else y2)
    return _mk(y1, m1, m.group(1)), _mk(y2, m2, m.group(4))


def to_date(v):
    if not v:
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def fmt_tr(iso):
    d = to_date(iso)
    if not d:
        return str(iso) if iso else "tarih belirtilmemiş"
    return f"{d.day} {AYLAR[d.month - 1]} {d.year}"


def as_now(now):
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, str):
        now = datetime.fromisoformat(now.replace("Z", "+00:00"))
    if isinstance(now, date) and not isinstance(now, datetime):
        now = datetime(now.year, now.month, now.day, 12, tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now


# --------------------------------------------------------------------------
# Ağ
# --------------------------------------------------------------------------
class FetchError(Exception):
    pass


def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:  # pragma: no cover
        return ssl.create_default_context()


FETCH_TIMEOUT = 15
RUN_BUDGET_SECONDS = 240  # */30 cron'a sığmak için koşu başına ağ bütçesi
VERBOSE = [False]


def default_fetcher(url, timeout=None):
    """Doğrulanmış TLS ile GET. Yalnız https + .gov.tr; hata → FetchError."""
    if not is_official(url):
        raise FetchError("resmî olmayan veya https olmayan adres")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "tr-TR,tr;q=0.9"})
    t0 = datetime.now()
    try:
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=timeout or FETCH_TIMEOUT) as r:
            body = r.read(25_000_000)
            final = r.geturl()
            if not is_official(final):
                raise FetchError("yönlendirme resmî olmayan alana gitti")
            if VERBOSE[0]:
                print(f"  GET {(datetime.now() - t0).total_seconds():5.1f}s {len(body):8d}B {url[:110]}", file=sys.stderr, flush=True)
            return {"url": final, "content": body, "content_type": r.headers.get_content_type(),
                    "status": getattr(r, "status", 200)}
    except urllib.error.HTTPError as e:
        err = FetchError(f"HTTP {e.code}")
    except urllib.error.URLError as e:
        err = FetchError(f"ağ hatası: {type(e.reason).__name__}")
    except (TimeoutError, OSError) as e:
        err = FetchError(f"ağ hatası: {type(e).__name__}")
    if VERBOSE[0]:
        print(f"  ERR {(datetime.now() - t0).total_seconds():5.1f}s {err} {url[:110]}", file=sys.stderr, flush=True)
    raise err


def _err(e):
    s = f"{type(e).__name__}: {e}" if not isinstance(e, FetchError) else str(e)
    return s[:160]


# --------------------------------------------------------------------------
# HTML ayrıştırma
# --------------------------------------------------------------------------
def _soup(content):
    from bs4 import BeautifulSoup
    # bayt verilir: bs4 <meta charset> / BOM ile kodlamayı seçer (RG sayfaları windows-1254)
    return BeautifulSoup(content, "html.parser")


def parse_listing(content, base_url, parser):
    """Liste sayfasından [{title, url, list_date}] çıkarır."""
    s = _soup(content)
    items, seen = [], set()

    def add(title, href, list_date=None):
        title = clean_ws(title)
        if not title or not href or href.startswith(("#", "javascript:", "mailto:")):
            return
        url = urllib.parse.urljoin(base_url, href)
        if url.startswith("//"):
            url = "https:" + url
        key = canonical_url(url)
        if key in seen:
            return
        seen.add(key)
        items.append({"title": title, "url": url, "list_date": list_date})

    if parser == "osym_list":
        for a in s.select("a.duyuru-list-item"):
            title = a.get("title") or (a.select_one(".duyuru-list-title").get_text(" ") if a.select_one(".duyuru-list-title") else a.get_text(" "))
            day = a.select_one(".duyuru-list-day")
            my = a.select_one(".duyuru-list-my")
            ld = first_date(f"{day.get_text()} {my.get_text()}") if day and my else first_date(a.get("data-search-text", ""))
            add(title, a.get("href"), ld)
        if items:
            return items
    if parser == "saglik_list":
        for tr in s.select("tr[data-id]"):
            a = tr.find("a", href=True)
            if a:
                add(a.get("title") or a.get_text(" "), a["href"], first_date(tr.get_text(" ")) if tr.select_one("td.date, .tarih") else None)
        if items:
            return items
    # genel: menü/üst/alt bilgi dışındaki bağlantılar
    for t in s.select("nav, header, footer, script, style, .mega_menu_list_item_block, .dropdown-menu, .breadcrumb"):
        t.decompose()
    for a in s.find_all("a", href=True):
        txt = a.get("title") or a.get_text(" ")
        if len(clean_ws(txt)) < 12:
            continue
        add(txt, a["href"], None)
    return items


CONTENT_SELECTORS = ("#div_print", ".haber_detay_content", ".pages_content", "#main_contents", ".row.content", "article", "main", "#content", ".content")


def parse_detail(content, url):
    """Detay HTML → {title, text, blocks, published_at, attachments, page_kind}."""
    s = _soup(content)
    for t in s(["script", "style", "noscript", "svg", "iframe"]):
        t.decompose()
    page_date = None
    for sel in (".sayfa_tarih_bilgisi", "time[datetime]", ".duyuru-tarih", ".tarih", ".date"):
        el = s.select_one(sel)
        if el:
            page_date = first_date(el.get("datetime") or el.get_text(" "))
            if page_date:
                break
    if not page_date:
        meta = s.find("meta", attrs={"property": "article:published_time"}) or s.find("meta", attrs={"name": "date"})
        if meta and meta.get("content"):
            page_date = first_date(meta["content"])
    main = None
    for sel in CONTENT_SELECTORS:
        main = s.select_one(sel)
        if main and len(clean_ws(main.get_text(" "))) > 40:
            break
        main = None
    if main is None:
        main = s.body or s
    # kenar çubuğu "son haberler", alt sayfa listeleri ve paylaşım blokları belgenin parçası değildir
    for t in main.select("nav, header, footer, aside, .breadcrumb, .dropdown-menu, .mega_menu_list_item_block, "
                         ".left_sidebar, .col-xl-3, .sidebar, #ada_AltSayfalar, .SKItems, .haberi_paylas, .related"):
        t.decompose()
    title_el = main.find(["h1", "h2"]) or s.find(["h1", "h2"])
    og = s.find("meta", attrs={"property": "og:title"})
    title = clean_ws(title_el.get_text(" ")) if title_el else (og.get("content") if og else clean_ws(s.title.get_text() if s.title else ""))
    blocks = []
    for el in main.find_all(["p", "li", "td", "h1", "h2", "h3", "h4", "blockquote"]):
        if el.find(["p", "li", "td"]):
            continue
        t = clean_ws(el.get_text(" "))
        if t and (not blocks or blocks[-1] != t):
            blocks.append(t)
    text = clean_ws(main.get_text(" "))
    # ÖSYM: sağ menü metni içeriğe karışır
    cut = text.find("MENÜ Hakkında")
    if cut > 0:
        text = text[:cut].strip()
        blocks = [b for b in blocks if b in text] or blocks
    if not blocks:
        blocks = sentences(text)
    if not page_date:
        m = re.search(r"DUYURU\s*\(([^)]{6,30})\)", text)
        if m:
            page_date = first_date(m.group(1))
    if not page_date and host_of(url).endswith("resmigazete.gov.tr"):
        page_date = first_date(text[:200])
    attachments = []
    seen = set()
    for a in main.find_all("a", href=True):
        href = urllib.parse.urljoin(url, a["href"])
        if href.startswith("//"):
            href = "https:" + href
        low = href.lower()
        if not (low.endswith(".pdf") or "pdfdokuman" in low or ("/eklenti/" in low and low.endswith("pdf"))):
            continue
        if href in seen:
            continue
        seen.add(href)
        attachments.append({"url": href, "title": clean_ws(a.get("title") or a.get_text(" "))})
    return {"title": title, "text": text, "blocks": blocks, "published_at": page_date, "attachments": attachments}


BLOCK_PAGE_RX = re.compile(r"erisim engellendi|access denied|request rejected|the requested url was rejected|forbidden|captcha|bot korumas")


def is_block_page(content):
    """WAF/erişim engeli sayfası (HTTP 200 dönse de belge değildir)."""
    head = content[:6000].decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content)[:6000]
    ft = fold(re.sub(r"<[^>]+>", " ", head))
    return len(content) < 20000 and bool(BLOCK_PAGE_RX.search(ft))


SHORT_PDF_PAGES = 6     # duyuru/ilan/puan PDF'lerinde ilk sayfalar yeterli
TABLE_PDF_MAX_PAGES = 400  # lisans tablosu (Tablo-3) tümüyle okunur


def parse_pdf(content, max_pages=None):
    """PDF imzası zorunlu. → [page_text,...] (en çok max_pages sayfa); aksi hâlde ValueError."""
    if not content.startswith(b"%PDF"):
        raise ValueError("PDF bekleniyordu; sunucu PDF olmayan içerik döndürdü")
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(content))
    pages = reader.pages[: max_pages or TABLE_PDF_MAX_PAGES]
    return [(p.extract_text() or "") for p in pages]


# --------------------------------------------------------------------------
# Kanıt / alıntı
# --------------------------------------------------------------------------
def make_evidence(url, title, doc_date, locator, quote, publisher, doc_type):
    return {"url": url, "doc_title": clean_ws(title)[:240] or None, "doc_date": doc_date,
            "locator": locator, "quote": clean_ws(quote)[:400], "doc_type": doc_type, "publisher": publisher}


def find_block(blocks, pattern, kind="html"):
    """İlk eşleşen blok → (index, block_text). pattern folded metinde aranır."""
    rx = re.compile(pattern)
    for i, b in enumerate(blocks):
        if rx.search(fold(b)):
            return i, b
    return None, None


def quote_around(block, pattern, width=300):
    for snt in sentences(block):
        if re.search(pattern, fold(snt)):
            return snt[:width]
    return block[:width]


def html_locator(block_index, block):
    m = re.match(r"\s*(MADDE\s+\d+)", block or "")
    if m:
        return m.group(1).upper()
    return f"HTML içerik ¶{block_index + 1}"


# --------------------------------------------------------------------------
# Belge sınıflandırma: doc → facts + evidence
# --------------------------------------------------------------------------
NOISE_RULES = [
    (r"gebe okulu|gebe bilgilendirme|doguma hazirlik", "vatandas_hizmeti_istihdam_degil",
     "Gebe okulu/vatandaş hizmeti içeriği; ebe istihdamı veya ilk atama kararı içermiyor."),
    (r"\bbasvuru formu|\banket\b|\btanitim filmi|\bvideo\b|\bgaleri\b|\bfotograf|\bbrosur|\bafis\b", "form_veya_tanitim",
     "Form/tanıtım içeriği; istihdam kararı değil."),
    (r"devlet hizmeti yukumlulugu|\bdhy\b|uzman tabip|tipta uzmanlik|\btus\b|\bdus\b|\bydus\b|yandal uzmanlik|dis tabib|eczaci|hekim(lik)? (kura|atama|yerlestirme)|aile hekimligi .*yerlestirme",
     "hekim_eczaci_surecleri", "Hekim/diş hekimi/eczacı sürecidir; lisans ebe adaylarını kapsamıyor."),
    (r"\bil ici\b|\biller arasi\b|\byer degistirme|\bnaklen\b|\bes durumu\b|\bmazeret|\bgorevde yukselme|\bunvan degisikligi|\byurt disi .*gorevlendirme",
     "nakil_veya_kurum_ici", "Mevcut personelin nakil/kurum içi süreci; ilk atama değil."),
    (r"\bsurekli isci|\biskur\b|\btemizlik\b|\bguvenlik gorevlisi|\bsofor\b|\bisci alim", "isci_alimi", "İşçi alımı; sözleşmeli ebe pozisyonu değil."),
    (r"\bales\b|\byks\b|\bdgs\b|\byds\b|\bmsu\b|acikogretim|\blgs\b", "diger_sinav", "Ebe atamasıyla ilgisi olmayan sınav."),
    (r"\bne zaman\b|\bmujde\b|\bson dakika\b|\bflas\b|\biddia|\bsoylenti|\bkulis\b|\bmerakla beklenen", "spekulatif_baslik", "Spekülatif/soru başlık; resmî karar değil."),
]

CANDIDATE_RX = re.compile(
    r"kpss|saglik bakanligi|sozlesmeli|(?<![a-z])ebe(lik)?(?![a-z])|personel alim|is ilani|hastane|yatirim|yonetmelik|genelge|"
    r"tercih|yerlestirme|atama|kadin dogum|normal dogum|kura|kadro|istihdam|resmi gazete")


def is_candidate(title, url):
    ft = fold(title + " " + urllib.parse.unquote(url).replace("-", " "))
    return bool(CANDIDATE_RX.search(ft))


def kpss_period(text):
    ft = fold(text)
    m = re.search(r"kpss-(20\d\d)/(\d{1,2})\b", ft)
    if m:
        return f"{m.group(1)}/{int(m.group(2))}"
    return None


def kpss_period_from_url(url):
    m = re.search(r"/kpss(20\d\d)(\d{1,2})-", (url or "").lower())
    return f"{m.group(1)}/{int(m.group(2))}" if m else None


EBE_ROW_RX = re.compile(r"EBE\s+(?:[A-ZÇĞİÖŞÜ.]+\s+){0,3}?(?:TAŞRA|MERKEZ)\s+(\d{1,4})\s+4603")


def ebe_rows(pages):
    """PDF lisans tablosundaki EBE (4603) satırları → (toplam, ilk kanıt, satırlar)."""
    total, first, rows = 0, None, []
    for pi, txt in enumerate(pages):
        for line in (txt or "").splitlines():
            m = EBE_ROW_RX.search(line)
            if not m:
                continue
            n = int(m.group(1))
            total += n
            rows.append({"page": pi + 1, "line": clean_ws(line)[:200], "positions": n})
            if first is None:
                first = (pi + 1, clean_ws(line))
    return total, first, rows


_SHARED_GAP = re.compile(r"\bve\b|\bile\b|,|/|hemsire|tekniker|teknisyen|saglik personeli|diger|dahil|toplam")


def explicit_ebe_count(ft):
    """Yalnız ebeye özgü sayı. 'ebe ve hemşire için 5000 kadro' gibi ortak sayılar ebe payı değildir."""
    for m in re.finditer(r"(?<![a-z])ebe(?![a-z])([^.\n]{0,25}?)(\d{1,3}(?:\.\d{3})*|\d+)\s*(pozisyon|kontenjan|kadro)", ft):
        if not _SHARED_GAP.search(m.group(1)):
            return int(m.group(2).replace(".", ""))
    m = re.search(r"(\d{1,3}(?:\.\d{3})*|\d+)\s+(?:lisans )?ebe (pozisyon|kontenjan|kadro)", ft)
    if m:
        return int(m.group(1).replace(".", ""))
    return None


def hiring_total(ft):
    m = re.search(r"(\d{1,3}(?:\.\d{3})+|\d{3,6}|\d{1,3} bin)\s+(?:yeni\s+)?(?:hekim disi\s+)?(?:sozlesmeli\s+)?(?:saglik\s+)?personel", ft)
    if not m:
        return None
    v = m.group(1)
    if v.endswith(" bin"):
        return int(v.split()[0]) * 1000
    return int(v.replace(".", ""))


def detect_city(ft):
    for il in ILLER:
        if re.search(r"(?<![a-z])" + il + r"(?![a-z])", ft):
            return il
    return None


def hospital_name(title):
    m = re.search(r"([A-ZÇĞİÖŞÜ][\wçğıöşüÇĞİÖŞÜ’']+(?:\s+[A-ZÇĞİÖŞÜ][\wçğıöşüÇĞİÖŞÜ’']+){0,4}?\s+(?:Şehir|Devlet|Eğitim ve Araştırma|Kadın Doğum ve Çocuk|Kadın Doğum)\s+Hastanesi)", title or "")
    return m.group(1) if m else None


def classify(doc, ctx):
    """Saf sınıflandırma. doc: {url,title,text,blocks,published_at,publisher,attachments:[{url,title,pages|error}]}.
    Dönen: facts (öncelik yeniden hesaplanabilir), evidence[], missing_evidence_reason."""
    title = doc.get("title") or ""
    text = doc.get("text") or ""
    blocks = doc.get("blocks") or sentences(text)
    url = doc.get("url") or ""
    pub = doc.get("published_at")
    publisher = doc.get("publisher")
    ft_title = fold(title)
    ft = fold(title + " " + text)
    att_text = " ".join(" ".join(a.get("pages") or []) for a in doc.get("attachments") or [])
    ft_all = fold(title + " " + text + " " + att_text)
    evidence = []
    facts = {
        "kind": "other", "period": None, "health_specific": False, "general_placement": False,
        "midwife_positions": None, "ebe_mentioned": has_ebe(ft_all), "table_parsed": False,
        "attachment_blocked": False, "action_window": None, "hiring_total": None,
        "legal_status": None, "noise_reason": None, "first_appointment_eligible": None,
        "published_at": pub, "event_date": None, "effective_date": None, "repealed_at": None,
        "target_date": None, "hospital": None, "document_type": "duyuru", "previous_target": None,
        "verified_source": bool(doc.get("fetched")) and is_official(url) and not is_homepage(url),
        "legacy": bool(doc.get("legacy")), "rows_sample": [],
    }

    def ev_html(pattern, doc_type="html"):
        i, b = find_block(blocks, pattern)
        if b is None:
            return None
        return make_evidence(url, title, pub, html_locator(i, b), quote_around(b, pattern), publisher, doc_type)

    # 0) alan/ana sayfa kapıları
    if not is_official(url):
        facts.update(noise_reason="resmi_olmayan_alan", kind="noise")
        return facts, evidence, "Kaynak https .gov.tr değil."
    if is_homepage(url) and not doc.get("legacy"):
        facts.update(noise_reason="ana_sayfa_belge_degil", kind="noise")
        return facts, evidence, "Ana sayfa bir belge değildir."

    # 1) yürürlükten kaldırma (belgenin kendi metni veya RG referansı)
    is_legal = bool(re.search(r"yonetmelig|genelge|usul ve esas|yonerge|kanun", ft_title))
    if is_legal or "yururlukten kaldir" in ft:
        facts["kind"] = "legal"
        facts["document_type"] = ("yonetmelik" if "yonetmelig" in ft_title else
                                  "genelge" if "genelge" in ft_title else "usul_esas" if "usul ve esas" in ft_title else "mevzuat")
        rep = None
        m = re.search(r"(\d+)\s*(?:nci|inci|uncu|ncu|nc[iu])?\s*maddesi\s+ile\s+yururlukten kaldiril", ft)
        before = parse_dates(ft[max(0, m.start() - 160):m.start()]) if m else []
        if m and before:
            # maddeye en yakın tarih = kaldıran düzenlemenin tarihi (kaldırılan metnin tarihi değil)
            rep = {"repealed_at": before[-1], "locator": f"m. {m.group(1)}",
                   "evidence": ev_html(r"yururlukten kaldiril")}
        else:
            for ref in ctx.get("legal_references", []):
                if ref.get("kind") != "repeal":
                    continue
                rt = fold(ref["repealed_title"])
                if rt and rt in ft_title:
                    rep = {"repealed_at": ref["repealed_at"], "locator": ref["evidence"]["locator"],
                           "evidence": dict(ref["evidence"]), "by_title": ref.get("by_title")}
                    break
        if rep:
            facts["legal_status"] = "repealed"
            facts["repealed_at"] = rep["repealed_at"]
            facts["repealed_by"] = rep.get("by_title")
            if rep.get("evidence"):
                evidence.append(rep["evidence"])
            amend = [r for r in ctx.get("legal_references", []) if r.get("kind") == "amendment"
                     and rep.get("by_title") and fold(r["amended_title"]) == fold(rep["by_title"])]
            for a in amend:
                evidence.append(dict(a["evidence"]))
            facts["first_appointment_eligible"] = False
            return facts, evidence, None if evidence else "Kaldırma metni okunamadı."
        if re.search(r"yayimi tarihinde yururluge girer", ft):
            facts["effective_date"] = pub
        else:
            m = re.search(r"(\d{1,2}[./]\d{1,2}[./]\d{4}|\d{1,2}\s+" + MONTH_RE + r"\s+\d{4})\s+tarihinde\s+yururluge gir", ft)
            if m:
                facts["effective_date"] = first_date(m.group(1))
        facts["legal_status"] = "in_force_unverified"
        e = ev_html(r"yururluk|madde|ebe|dogum|sozlesmeli")
        if e:
            evidence.append(e)

    # 2) gürültü
    for rx, code, _ in NOISE_RULES:
        if re.search(rx, ft_title) and not (code in ("form_veya_tanitim",) and "kpss" in ft_title):
            if code in ("hekim_eczaci_surecleri", "nakil_veya_kurum_ici") and has_ebe(ft_title):
                continue
            facts.update(noise_reason=code, kind="noise" if facts["kind"] != "legal" else "legal")
            return facts, evidence, None

    period = kpss_period(title) or kpss_period(text) or kpss_period_from_url(url)
    osym_yhgm = host_of(url).endswith(("osym.gov.tr", "yhgm.saglik.gov.tr", "dosyamerkez.saglik.gov.tr"))

    # 3) KPSS yerleştirme süreçleri
    if period or (osym_yhgm and re.search(r"ilk defa|atama kurasi|sozlesmeli personel alimi|yerlestirme", ft_title)):
        facts["period"] = period
        facts["health_specific"] = bool(re.search(r"saglik bakanligi", ft_title + " " + fold(text[:600]))) or host_of(url).endswith("saglik.gov.tr")
        facts["general_placement"] = bool(re.search(r"bazi kamu kurum", ft_title))
        if re.search(r"kilavuz|tablolar|tercih al", ft_title):
            facts["kind"], facts["document_type"] = "kpss_guide", "tercih_kilavuzu"
        elif re.search(r"en kucuk ve en buyuk|en kucuk|puanlar|sayisal bilgi", ft_title):
            facts["kind"], facts["document_type"] = "kpss_numeric", "sayisal_bilgi"
        elif re.search(r"sonuc", ft_title):
            facts["kind"], facts["document_type"] = "kpss_result", "yerlestirme_sonucu"
        elif re.search(r"ilk defa|kura", ft_title):
            facts["kind"], facts["document_type"] = "appointment_lottery", "kura_ilani"
        else:
            facts["kind"], facts["document_type"] = "kpss_appointment", "atama_duyurusu"
        # tercih penceresi
        for b in blocks:
            fb = fold(b)
            if re.search(r"tercih|basvuru|evrak|teslim", fb):
                s_, e_ = parse_range(fb)
                if s_:
                    facts["action_window"] = {"start": s_, "end": e_}
                    facts["event_date"] = s_
                    evidence.append(make_evidence(url, title, pub, html_locator(blocks.index(b), b),
                                                  quote_around(b, r"tercih|basvuru|evrak|teslim"), publisher, "html"))
                    break
        if not facts["action_window"]:
            s_, e_ = parse_range(ft)
            if s_ and re.search(r"tercih|basvuru", ft):
                facts["action_window"] = {"start": s_, "end": e_}
                facts["event_date"] = s_
        # ekler (PDF)
        rows_total, rows_seen = 0, False
        for a in doc.get("attachments") or []:
            if a.get("error"):
                if "PDF bekleniyordu" in a["error"] or a.get("blocked"):
                    facts["attachment_blocked"] = True
                continue
            pages = a.get("pages") or []
            total, first, rows = ebe_rows(pages)
            if pages:
                facts["table_parsed"] = facts["table_parsed"] or bool(re.search(r"tablo|lisans|pozisyon|unvan", fold(" ".join(pages[:2]))))
            if total:
                rows_seen = True
                rows_total += total
                facts["rows_sample"] = rows[:400]
                evidence.append(make_evidence(a["url"], a.get("title") or title, pub,
                                              f"{a.get('title') or 'PDF'} s. {first[0]}", first[1], publisher, "pdf"))
            elif pages:
                pft = fold(" ".join(pages))
                if has_ebe(pft):
                    for pi, ptxt in enumerate(pages):
                        if has_ebe(fold(ptxt)):
                            q = next((ln for ln in ptxt.splitlines() if has_ebe(fold(ln))), ptxt[:200])
                            evidence.append(make_evidence(a["url"], a.get("title") or title, pub, f"PDF s. {pi + 1}",
                                                          q, publisher, "pdf"))
                            break
                else:
                    unvan = re.findall(r"(?<![a-z])(tabip|dis tabibi|eczaci|hemsire|ebe)(?![a-z])", fold(pages[0]))
                    facts["pdf_titles_page1"] = sorted(set(unvan))
                    evidence.append(make_evidence(a["url"], a.get("title") or title, pub, "PDF s. 1",
                                                  clean_ws(pages[0])[:300], publisher, "pdf"))
        if rows_seen:
            facts["midwife_positions"] = rows_total
        else:
            n = explicit_ebe_count(ft_all)
            if n is not None:
                facts["midwife_positions"] = n
                e = ev_html(r"(?<![a-z])ebe(?![a-z])")
                if e:
                    evidence.append(e)
        if facts["midwife_positions"] or (facts["ebe_mentioned"] and re.search(r"4603", ft_all)):
            facts["first_appointment_eligible"] = True
        elif facts["table_parsed"] and not facts["ebe_mentioned"] and not facts["attachment_blocked"]:
            facts["first_appointment_eligible"] = False
        if not evidence:
            e = ev_html(r"kpss|yerlestirme|tercih|atama|kura")
            if e:
                evidence.append(e)
        return facts, evidence, None if evidence else "Detay metninde alıntılanabilir bölüm bulunamadı."

    # 4) hastane yatırımı / hizmet
    hname = hospital_name(title)  # yalnız belge başlığı: gövdedeki başka hastane adları olaya bağlanmaz
    if hname or re.search(r"hastane|saglik tesis|saglik altyapi|yatirim programi|saglik yatirim", ft_title):
        facts["kind"] = "hospital"
        facts["document_type"] = "yatirim_haberi"
        hinfo = {"name": hname, "city": detect_city(fold(hname or title)), "event_kind": None, "value": None,
                 "claim": None, "quote": None}
        ms = re.search(r"hasta kabulune\s+(\d{1,2}\s+" + MONTH_RE + r"\s+\d{4})", ft) or \
            re.search(r"(\d{1,2}\s+" + MONTH_RE + r"\s+\d{4})\s+tarihinde\s+(?:[a-z]+\s+){0,3}?(?:hasta kabulune|hizmete) basla", ft)
        mrev = re.search(r"daha once\s+(20\d\d)[^.]{0,120}?(20\d\d)\s+olarak (guncellen|revize|ertelen)", ft) or \
            re.search(r"hedef\w*\s+(20\d\d)[^.]{0,40}?(20\d\d)\s*(?:yilina|olarak)\s+(ertelen|guncellen)", ft)
        mplan = re.search(r"(20\d\d)\s+yil\w*\s+[^.]{0,60}?(tamamlanmasi|hizmete (?:alinmasi|acilmasi|girmesi)|acilmasi)\s+(planlan|hedeflen|ongorul)", ft)
        if mrev:
            hinfo.update(event_kind="target_revision", claim="target_date", value=mrev.group(2))
            facts["previous_target"] = mrev.group(1)
            facts["target_date"] = mrev.group(2)
            pat = r"daha once|hedef"
        elif ms:
            hinfo.update(event_kind="service_start", claim="actual_service_start", value=first_date(ms.group(1)))
            facts["event_date"] = hinfo["value"]
            pat = r"hasta kabulune|hizmete basla"
        elif mplan:
            hinfo.update(event_kind="plan", claim="target_date", value=mplan.group(1))
            facts["target_date"] = mplan.group(1)
            pat = r"planlan|hedeflen|ongorul"
        elif re.search(r"hizmete acil|hizmete girdi|hizmete basla|hizmet vermeye basla", ft_title):
            hinfo.update(event_kind="service_start", claim=None, value=None)
            facts["event_date"] = pub
            pat = r"hizmete|acil"
        elif re.search(r"acilis toren|acilisi yapildi|acilis", ft_title):
            hinfo.update(event_kind="ceremony")
            facts["event_date"] = pub
            pat = r"acilis|toren"
        elif re.search(r"insaat|temel atma|kaba|ilerleme|tamamland|sona yaklas", ft_title):
            hinfo.update(event_kind="groundbreaking" if "temel at" in ft else "progress")
            pat = r"insaat|temel|kaba|tamamland"
        else:
            hinfo.update(event_kind=None)  # olay türü belgede yok: kayıt bilgi olarak kalır, hastane modülüne gönderilmez
            pat = r"hastane"
        e = ev_html(pat)
        if e:
            hinfo["quote"] = e["quote"]
            hinfo["locator"] = e["locator"]
            evidence.append(e)
        if re.search(r"\d+\s+(yeni\s+)?hastane|yatirim programi", ft_title) and not hname:
            facts["kind"] = "hospital_program"
        facts["hospital"] = hinfo
        if re.search(r"ebe kontenjani (henuz )?aciklanmamis|ebe kontenjani bilinmiyor", ft):
            facts["midwife_share_note"] = "explicit_unknown"
        return facts, evidence, None if evidence else "Hastane belgesinde alıntılanabilir bölüm yok."

    # 5) genel istihdam açıklaması
    if re.search(r"personel alim|sozlesmeli saglik personeli al|istihdam|kadro ihdas|alim yapilacak|alacaktir|alinacak", ft):
        n = hiring_total(ft)
        if n or "personel alim" in ft_title:
            facts["kind"] = "general_hiring"
            facts["document_type"] = "resmi_aciklama"
            facts["hiring_total"] = n
            facts["event_date"] = pub
            ebe_n = explicit_ebe_count(ft)
            facts["midwife_positions"] = ebe_n
            e = ev_html(r"personel|alim|istihdam")
            if e:
                evidence.append(e)
            return facts, evidence, None if evidence else "Açıklama metninde alıntılanabilir bölüm yok."

    # 6) ebe mesleğine dair diğer resmî bilgi
    if facts["kind"] == "legal" or has_ebe(ft) or re.search(r"normal dogum|kadin dogum", ft):
        if facts["kind"] != "legal":
            facts["kind"] = "profession_info"
            facts["document_type"] = "bilgilendirme"
        if not evidence:
            e = ev_html(r"ebe|dogum")
            if e:
                evidence.append(e)
        return facts, evidence, None if evidence else "Belge metni yalnız başlıktan ibaret."

    facts["kind"] = "noise"
    facts["noise_reason"] = "ebe_istihdamiyla_ilgisiz"
    return facts, evidence, None


# --------------------------------------------------------------------------
# Öncelik (yeniden hesaplanabilir, saf)
# --------------------------------------------------------------------------
def _age(iso, today):
    d = to_date(iso)
    return (today - d).days if d else None


def prioritize(facts, today, ctx=None):
    """→ (priority, decision, reason, notify_eligible, midwife_share)."""
    ctx = ctx or {}
    k = facts.get("kind")
    pub = facts.get("published_at")
    age = _age(pub, today)
    win = facts.get("action_window") or {}
    win_end = to_date(win.get("end"))
    mp = facts.get("midwife_positions")
    share = "known" if mp else ("unknown" if facts.get("attachment_blocked") else
                                ("none" if mp == 0 or facts.get("first_appointment_eligible") is False else "unknown"))

    if facts.get("noise_reason"):
        return "P3", "reject", facts["noise_reason"], False, None
    if k == "legal":
        if facts.get("legal_status") == "repealed":
            return "P3", "reject", "yururlukten_kaldirilmis", False, None
        recent = age is not None and 0 <= age <= RECENT_POLICY_DAYS
        relevant = facts.get("ebe_mentioned") or re.search(r"sozlesmeli", facts.get("_title_fold", ""))
        if recent and relevant:
            return "P1", "live", "yeni_mevzuat_ebe_ilgili", True, None
        return "P2", "archive", "mevzuat_bilgi_kutuphanesi", False, None

    if k in ("kpss_guide", "kpss_appointment", "kpss_result", "appointment_lottery", "kpss_numeric"):
        current = (win_end is not None and win_end >= today) or (win_end is None and age is not None and 0 <= age <= CURRENT_DAYS)
        if k == "kpss_numeric":
            return "P2", "archive", "yerlestirme_puan_arsivi", False, share
        if facts.get("first_appointment_eligible") is False and not mp:
            return "P3", "reject", "ebe_unvani_bulunmadi", False, "none"
        if k == "appointment_lottery" and not mp and not facts.get("ebe_mentioned"):
            # 'İlk defa ve yeniden atama kurası' ve açıklamaları hekim/eczacı unvanlıdır; ebe kanıtı yoksa ret
            return "P3", "reject", "ebe_unvani_bulunmadi", False, "none"
        if not facts.get("health_specific") and not facts.get("general_placement") and not mp:
            if facts.get("ebe_mentioned"):
                return ("P1", "live", "ebe_gecen_yerlestirme_dogrulanmali", False, share) if current else ("P2", "archive", "eski_yerlestirme", False, share)
            return "P3", "reject", "saglik_disi_yerlestirme", False, None
        if facts.get("general_placement") and not mp:
            if facts.get("table_parsed") and not facts.get("attachment_blocked"):
                return "P3", "reject", "genel_yerlestirmede_ebe_pozisyonu_yok", False, "none"
            if current:
                return "P1", "live", "genel_yerlestirme_ebe_payi_bilinmiyor", False, "unknown"
            return "P2", "archive", "eski_genel_yerlestirme", False, "unknown"
        prior_ebe = bool(ctx.get("period_has_ebe", {}).get(facts.get("period")))
        if not current:
            return "P2", "archive", "suresi_gecmis_yerlestirme_sureci", False, share
        if mp or (k in ("kpss_result", "kpss_appointment") and prior_ebe):
            return "P0", "live", "guncel_ebe_ilk_atama_sureci", True, share if mp else "known"
        if facts.get("health_specific"):
            if facts.get("attachment_blocked"):
                return "P1", "live", "saglik_alimi_ek_erisim_engeli_ebe_payi_dogrulanamadi", False, "unknown"
            return "P1", "live", "saglik_alimi_ebe_payi_bilinmiyor", True, "unknown"
        return "P1", "live", "ebe_payi_bilinmiyor", False, "unknown"

    if k == "general_hiring":
        recent = age is not None and 0 <= age <= RECENT_POLICY_DAYS
        if facts.get("legacy") and age is None:
            recent = True  # göç: tarih kaynağı doğrulanana kadar canlı ama bildirim yok
        if recent:
            return "P1", "live", "genel_alim_ebe_payi_bilinmiyor" if not mp else "genel_alim_ebe_payi_aciklandi", bool(facts.get("hiring_total")), share
        return "P2", "archive", "eski_istihdam_aciklamasi", False, share

    if k in ("hospital", "hospital_program"):
        h = facts.get("hospital") or {}
        ch = facts.get("hospital_change") or {}
        ek = h.get("event_kind")
        year = today.year
        if k == "hospital_program":
            return "P2", "archive", "toplu_yatirim_hedefi_tekil_kontenjan_kaniti_degil", False, "unknown"
        if ch.get("type") in ("routine_progress", "duplicate", "stale"):
            return "P3", "reject", f"hastane_{ch['type']}", False, None
        if ek == "target_revision":
            try:
                sig = facts.get("previous_target") and int(facts["target_date"][:4]) != int(facts["previous_target"][:4])
                current = int(facts["target_date"][:4]) >= year
            except (TypeError, ValueError):
                sig, current = False, False
            fresh = age is None or age <= 180
            if ch.get("type") == "target_revision":
                return ch.get("priority") or "P1", "live" if (ch.get("priority") or "P1") in ("P0", "P1") else "archive", "hastane_hedef_revizyonu", bool(ch.get("notify_eligible")), "unknown"
            if sig and current and fresh:
                return "P1", "live", "hastane_hedef_revizyonu", True, "unknown"
            return "P2", "archive", "eski_hedef_revizyonu", False, "unknown"
        if ek == "plan":
            try:
                current = int(str(facts.get("target_date"))[:4]) >= year
            except ValueError:
                current = False
            fresh = age is None or age <= 180
            if current and fresh:
                notify = bool(ch.get("notify_eligible")) if ch else False
                return "P1", "live", "yeni_hastane_plani_ebe_kontenjani_bilinmiyor", notify, "unknown"
            return "P2", "archive", "gecmis_hastane_plani", False, "unknown"
        if ek in ("service_start", "ceremony"):
            ea = _age(facts.get("event_date") or pub, today)
            if ea is not None and 0 <= ea <= RECENT_POLICY_DAYS:
                return "P1", "live", "yeni_hizmete_giren_hastane", False, "unknown"
            return "P2", "archive", "gecmis_hastane_acilisi", False, "unknown"
        if ek in ("progress", "groundbreaking"):
            return "P3", "reject", "rutin_insaat_ilerlemesi", False, None
        return "P2", "archive", "hastane_bilgisi", False, "unknown"

    if k == "profession_info":
        return "P2", "archive", "tarihsiz_mesleki_bilgi" if not pub else "mesleki_bilgi", False, None
    return "P3", "reject", "ebe_istihdamiyla_ilgisiz", False, None


# --------------------------------------------------------------------------
# Kimlik ve içerik metinleri
# --------------------------------------------------------------------------
def event_key(facts, title, url):
    k = facts.get("kind")
    if facts.get("period") and k in ("kpss_guide", "kpss_appointment", "kpss_result", "kpss_numeric", "appointment_lottery"):
        sub = {"kpss_guide": "tercih", "kpss_appointment": "atama", "kpss_result": "sonuc",
               "kpss_numeric": "puan", "appointment_lottery": "kura"}[k]
        scope = "sb" if facts.get("health_specific") else ("genel" if facts.get("general_placement") else "diger")
        return f"kpss:{facts['period']}:{scope}:{sub}"
    if k == "legal":
        return "legal:" + sha(fold(re.sub(r"\(.*?\)", "", title)))
    if k in ("hospital", "hospital_program"):
        h = facts.get("hospital") or {}
        hid = facts.get("hospital_id") or sha(fold(h.get("name") or title), 8)
        return f"hospital:{hid}:{h.get('event_kind')}:{h.get('value') or ''}"
    if k == "general_hiring" and facts.get("hiring_total"):
        return f"hiring:{facts['hiring_total']}"
    return "doc:" + sha(fold(title))


def _p(period):
    return f"KPSS-{period}" if period else "KPSS"


def build_texts(rec, ctx):
    """İçeriğe özgü özet, aday etkisi, işlem ve önceki fark."""
    f = rec["facts"]
    k = f.get("kind")
    pr = rec["priority"]
    mp = f.get("midwife_positions")
    win = f.get("action_window") or {}
    title = rec["title"]
    summary, effect, action, change = title, None, None, None

    if k in ("kpss_guide", "kpss_appointment", "kpss_result", "appointment_lottery", "kpss_numeric"):
        who = "Sağlık Bakanlığı sözleşmeli pozisyonları" if f.get("health_specific") else ("bazı kamu kurumları" if f.get("general_placement") else "kurum")
        parts = [f"{_p(f.get('period'))} {who}"]
        if mp:
            parts.append(f"lisans tablosunda {mp} EBE (4603) pozisyonu")
        elif rec.get("midwife_share") == "unknown":
            parts.append("ebe pozisyon sayısı doğrulanamadı")
        if win.get("start"):
            parts.append(f"süre {fmt_tr(win['start'])}–{fmt_tr(win.get('end'))}")
        summary = "; ".join(parts) + "."
        if pr == "P0":
            effect = "Lisans mezunu ebe adayları (nitelik kodu 4603) bu ilk atama sürecine doğrudan katılabilir."
            if k == "kpss_guide":
                action = (f"Tercihlerinizi {fmt_tr(win.get('end'))} tarihine kadar ais.osym.gov.tr üzerinden yapın; Tablo-3'teki EBE satırlarını il/kurum bazında inceleyin."
                          if win.get("end") else "Kılavuzdaki tercih tarihlerini ve Tablo-3 EBE satırlarını inceleyin.")
            elif k == "kpss_result":
                action = "Yerleştirme sonucunuzu ÖSYM AİS'ten kontrol edin; YHGM'nin atama/evrak duyurusunu takip edin."
            else:
                action = (f"Belirtilen evrak/başvuru işlemlerini {fmt_tr(win.get('end'))} tarihine kadar tamamlayın." if win.get("end")
                          else "YHGM duyurusundaki atama ve göreve başlama adımlarını izleyin.")
        elif pr == "P1":
            effect = "Ebe payı resmî tabloda doğrulanamadı; lisans ebe adaylarını kapsayıp kapsamadığı belirsiz."
            action = "Resmî kılavuz tablosundaki EBE/4603 satırlarını kontrol edin; doğrulanınca P0 olarak güncellenir."
        elif pr == "P2":
            effect = "Süreç tamamlandı; geçmiş kontenjan ve puan karşılaştırması için referanstır."
            action = "İşlem gerekmez; arşiv belgesi olarak inceleyebilirsiniz."
        else:
            effect = "Lisans ebe ilk atamasını kapsamıyor."
            if f.get("pdf_titles_page1"):
                effect += f" PDF s.1'de geçen unvanlar: {', '.join(f['pdf_titles_page1'])}."
            action = "İşlem gerekmez."
        prev = ctx.get("previous_period_quota", {}).get(rec.get("event_key"))
        if mp and prev:
            diff = mp - prev["positions"]
            change = f"Önceki Sağlık Bakanlığı alımı {_p(prev['period'])}: {prev['positions']} EBE; bu dönem {mp} ({'+' if diff >= 0 else ''}{diff})."
    elif k == "legal":
        if f.get("legal_status") == "repealed":
            summary = f"{title}: {fmt_tr(f.get('repealed_at'))} itibarıyla yürürlükten kaldırılmıştır."
            effect = "Kaldırılmış düzenleme aday uygunluğu için dayanak olamaz; güncel birleşik metin esas alınmalıdır."
            action = ("Güncel düzenleme: " + f["repealed_by"] + " (09.02.2019 değişikliğiyle)." if f.get("repealed_by")
                      else "Güncel mevzuatı Resmî Gazete/mevzuat.gov.tr üzerinden kontrol edin.")
        else:
            summary = f"{title} ({'yürürlük: ' + fmt_tr(f.get('effective_date')) if f.get('effective_date') else 'yürürlük durumu doğrulanmadı'})."
            effect = "Ebelik uygulamalarını veya sözleşmeli personel koşullarını etkileyebilir; doğrudan ilk atama kararı değildir."
            action = "Yeni ise metindeki yürürlük ve geçiş hükümlerini okuyun." if pr == "P1" else "Bilgi kütüphanesi kaydıdır."
    elif k == "general_hiring":
        n = f.get("hiring_total")
        summary = f"{n:,}".replace(",", ".") + " sözleşmeli sağlık personeli alımı açıklandı." if n else title
        if mp:
            summary += f" Ebe payı: {mp}."
            effect = f"Açıklamada {mp} ebe pozisyonu belirtildi; tercih kılavuzu yayımlanana kadar kesin değildir."
        else:
            summary += " Ebe payı açıklanmadı (bilinmiyor)."
            effect = "Toplam alım duyuruldu; ebe kontenjanı, başvuru tarihi ve il dağılımı henüz bilinmiyor."
        action = "Şimdilik başvuru yok; ÖSYM tercih kılavuzu yayımlandığında Tablo-3 EBE satırlarını kontrol edin."
    elif k in ("hospital", "hospital_program"):
        h = f.get("hospital") or {}
        ek = h.get("event_kind")
        nm = h.get("name") or title
        if ek == "target_revision":
            summary = f"{nm}: hedef {f.get('previous_target')} → {f.get('target_date')} olarak değişti."
            change = f"Önceki hedef {f.get('previous_target')}, yeni hedef {f.get('target_date')}."
        elif ek == "plan":
            summary = f"{nm}: {f.get('target_date')} hedefiyle planlandı."
        elif ek == "service_start" and f.get("event_date"):
            summary = f"{nm}: hasta kabulüne {fmt_tr(f['event_date'])} tarihinde başladı."
        elif ek == "ceremony":
            summary = f"{nm}: açılış töreni haberi (tören tek başına hizmet başlangıcı kanıtı değildir)."
        effect = "Yeni/değişen hastane kapasitesi ebe ihtiyacını dolaylı etkileyebilir; ebe kontenjanı yalnız ÖSYM kılavuzunda kesinleşir (şu an bilinmiyor)."
        action = "İşlem gerekmez; kılavuzda bu hastane için EBE satırı çıkarsa bildirilir." if pr in ("P1", "P2") else "İşlem gerekmez."
    elif k == "profession_info":
        effect = "Mesleki bilgi; atama veya kontenjan etkisi yok."
        action = "Bilgi amaçlıdır."
    else:
        effect = "Lisans ebe adaylarının istihdamını etkilemiyor."
        action = "İşlem gerekmez."
    return summary, effect, action, change


MATERIAL_FIELDS = ("priority", "decision", "midwife_positions", "legal_status", "published_at", "event_date",
                   "effective_date", "repealed_at", "target_date", "action_window")


def material_snapshot(rec):
    out = {}
    for f in MATERIAL_FIELDS:
        out[f] = rec.get(f) if f in rec else rec.get("facts", {}).get(f)
    return out


# --------------------------------------------------------------------------
# Kayıt oluşturma/güncelleme
# --------------------------------------------------------------------------
def finalize_record(rec, today, ctx):
    f = rec["facts"]
    f["_title_fold"] = fold(rec["title"])
    pr, dec, reason, notify, share = prioritize(f, today, ctx)
    f.pop("_title_fold", None)
    rec.update(priority=pr, decision=dec, reason=reason, midwife_share=share,
               midwife_positions=f.get("midwife_positions"), document_type=f.get("document_type"),
               legal_status=f.get("legal_status"), first_appointment_eligible=f.get("first_appointment_eligible"),
               action_window=f.get("action_window"))
    for d in ("published_at", "event_date", "effective_date", "repealed_at", "target_date"):
        rec[d] = f.get(d)
    rec["verified"] = bool(f.get("verified_source")) and any(
        is_official(e.get("url")) and not is_homepage(e.get("url")) for e in rec.get("evidence", []))
    # Bildirim: doğrulanmış birincil kanıt + belge tarihi zorunlu (tarihsiz kayıt bildirilmez)
    rec["notify_eligible"] = bool(notify and rec["verified"] and pr in ("P0", "P1") and to_date(rec.get("published_at")))
    s, e, a, c = build_texts(rec, ctx)
    rec["summary"], rec["candidate_effect"], rec["why"], rec["action"] = s, e, e, a
    if c:
        rec["change"] = c
    if rec["notify_eligible"]:
        nk = rec["event_key"]
        if pr == "P0" and (rec.get("action_window") or {}).get("end"):
            nk += "|" + rec["action_window"]["end"]
        if f.get("hospital_change_id"):
            nk = "hospital:" + f["hospital_change_id"]
        rec["notify_key"] = nk
    else:
        rec["notify_key"] = None
    return rec


def merge_record(store, new, now_iso):
    """Kalıcı kimlikle birleştir; önceki değerleri ve değişikliği kaydet."""
    old = store.get(new["id"])
    if old is None:
        new["first_seen_at"] = new.get("first_seen_at") or now_iso
        new["last_checked_at"] = now_iso
        new["last_changed_at"] = now_iso
        new.setdefault("previous_values", None)
        new.setdefault("change", "İlk kez tespit edildi.")
        store[new["id"]] = new
        return new, "new"
    urls = list(dict.fromkeys((old.get("urls") or []) + (new.get("urls") or [])))
    ev_seen = {(e.get("url"), e.get("locator")) for e in new.get("evidence", [])}
    evidence = list(new.get("evidence", [])) + [e for e in old.get("evidence", []) if (e.get("url"), e.get("locator")) not in ev_seen]
    snap_old, snap_new = material_snapshot(old), material_snapshot(new)
    # aynı olay, farklı URL: zengin kanıtı koru
    if new.get("facts", {}).get("midwife_positions") is None and old.get("facts", {}).get("midwife_positions"):
        for k in ("midwife_positions", "table_parsed", "first_appointment_eligible", "rows_sample"):
            new["facts"][k] = old["facts"].get(k)
    for k in ("action_window", "published_at", "event_date"):
        if not new["facts"].get(k) and old.get("facts", {}).get(k):
            new["facts"][k] = old["facts"][k]
    new["urls"] = urls
    new["evidence"] = evidence[:12]
    new["first_seen_at"] = old.get("first_seen_at") or now_iso
    new["last_checked_at"] = now_iso
    new["legacy_ids"] = sorted(set((old.get("legacy_ids") or []) + (new.get("legacy_ids") or [])))
    for k in ("last_changed_at", "change", "previous_values"):
        if new.get(k) in (None, "") and old.get(k) not in (None, ""):
            new[k] = old[k]
    store[new["id"]] = new
    return new, ("changed" if snap_old != snap_new else "same")


def apply_change(rec, old_snap, now_iso):
    new_snap = material_snapshot(rec)
    if old_snap is None:
        return
    diff = {k: old_snap[k] for k in new_snap if old_snap.get(k) != new_snap.get(k)}
    if diff:
        rec["previous_values"] = diff
        rec["last_changed_at"] = now_iso
        parts = [f"{k}: {old_snap[k]!s} → {new_snap[k]!s}" for k in diff]
        if not rec.get("change") or rec["change"] == "İlk kez tespit edildi." or rec["change"].startswith("Değişti:"):
            rec["change"] = "Değişti: " + "; ".join(parts)


def new_record(doc, facts, evidence, missing, now_iso):
    title = clean_ws(doc.get("title")) or "(başlıksız belge)"
    ek = event_key(facts, title, doc.get("url"))
    return {
        "id": "ev-" + sha(ek),
        "event_key": ek,
        "schema_version": SCHEMA_VERSION,
        "title": title,
        "publisher": doc.get("publisher"),
        "source_id": doc.get("source_id"),
        "source_url": doc.get("url"),
        "urls": [doc.get("url")] if doc.get("url") else [],
        "facts": facts,
        "evidence": evidence,
        "missing_evidence_reason": None if evidence else (missing or "Kanıt çıkarılamadı."),
        "hospital_ids": [facts["hospital_id"]] if facts.get("hospital_id") else [],
        "legacy_ids": [doc["legacy_id"]] if doc.get("legacy_id") else [],
        "content_hash": doc.get("content_hash"),
        "first_seen_at": None, "last_checked_at": now_iso, "last_changed_at": None,
    }


# --------------------------------------------------------------------------
# Kalıcı dosyalar
# --------------------------------------------------------------------------
def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, OSError) as e:
        raise RuntimeError(f"{os.path.basename(path)} okunamadı: {type(e).__name__}") from None


def write_json(path, obj):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_store(data_dir):
    """v2 kayıtları + işlenmemiş eski kayıtlar."""
    feed = read_json(os.path.join(data_dir, FEED_FILE), {}) or {}
    arch = read_json(os.path.join(data_dir, ARCHIVE_FILE), {}) or {}
    store, legacy = {}, []
    if feed.get("schema_version") == SCHEMA_VERSION:
        for r in feed.get("items", []):
            store[r["id"]] = r
    else:
        legacy += [("radar_feed.live_items", r) for r in feed.get("live_items", [])]
    if arch.get("schema_version") == SCHEMA_VERSION:
        for r in arch.get("records", []) + arch.get("rejected_records", []):
            store[r["id"]] = r
    else:
        legacy += [("official_archive.records", r) for r in arch.get("records", [])]
    return store, legacy, arch


def backup_legacy(data_dir):
    bdir = os.path.join(data_dir, BACKUP_DIR)
    for fn in (FEED_FILE, ARCHIVE_FILE, STATUS_FILE):
        src = os.path.join(data_dir, fn)
        dst = os.path.join(bdir, fn)
        if os.path.exists(src) and not os.path.exists(dst):
            obj = read_json(src, {})
            if obj.get("schema_version") != SCHEMA_VERSION:
                os.makedirs(bdir, exist_ok=True)
                shutil.copy2(src, dst)


def legacy_from_backup(data_dir, audited_ids):
    out = []
    bdir = os.path.join(data_dir, BACKUP_DIR)
    feed = read_json(os.path.join(bdir, FEED_FILE), {}) or {}
    arch = read_json(os.path.join(bdir, ARCHIVE_FILE), {}) or {}
    out += [("radar_feed.live_items", r) for r in feed.get("live_items", [])]
    out += [("official_archive.records", r) for r in arch.get("records", [])]
    return [(src, r) for src, r in out if r.get("id") not in audited_ids]


# --------------------------------------------------------------------------
# Bildirim
# --------------------------------------------------------------------------
class NotifierUnavailable(Exception):
    pass


def default_notifier(message):
    """TELEGRAM_BOT_TOKEN+TELEGRAM_CHAT_ID ve/veya NTFY_TOPIC. Sır değerleri loglanmaz."""
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not ((tg_token and tg_chat) or topic):
        raise NotifierUnavailable("bildirim kanalı yapılandırılmamış")
    ctx = _ssl_context()
    ok, errors = False, []
    if tg_token and tg_chat:
        try:
            data = urllib.parse.urlencode({"chat_id": tg_chat, "text": message["text"], "disable_web_page_preview": "true"}).encode()
            with urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{tg_token}/sendMessage", data=data), context=ctx, timeout=15) as r:
                ok = ok or 200 <= getattr(r, "status", 200) < 300
        except urllib.error.HTTPError as e:
            errors.append(f"telegram HTTP {e.code}")
        except Exception as e:
            errors.append(f"telegram {type(e).__name__}")
    if topic:
        try:
            req = urllib.request.Request(f"https://ntfy.sh/{urllib.parse.quote(topic)}", data=message["text"].encode("utf-8"),
                                         headers={"Title": message["title"].encode("utf-8").decode("latin-1", "ignore")[:120] or "EbeRadar",
                                                  "Priority": "high" if message.get("priority") == "P0" else "default"})
            with urllib.request.urlopen(req, context=ctx, timeout=15) as r:
                ok = ok or 200 <= getattr(r, "status", 200) < 300
        except urllib.error.HTTPError as e:
            errors.append(f"ntfy HTTP {e.code}")
        except Exception as e:
            errors.append(f"ntfy {type(e).__name__}")
    if not ok and errors:
        raise RuntimeError("; ".join(errors))
    return ok


def build_message(rec):
    ev = (rec.get("evidence") or [{}])[0]
    text = (f"EbeRadar {rec['priority']} · {rec.get('publisher') or ''}\n{rec['title']}\n\n"
            f"{rec.get('summary') or ''}\nAday etkisi: {rec.get('candidate_effect') or '-'}\n"
            f"İşlem: {rec.get('action') or '-'}\nKanıt: {ev.get('locator') or '-'} — {ev.get('url') or rec.get('source_url')}")
    return {"title": f"EbeRadar {rec['priority']}: {rec['title'][:80]}", "text": text[:3500], "priority": rec["priority"],
            "event_id": rec["id"], "url": ev.get("url") or rec.get("source_url")}


def empty_state():
    return {"schema_version": SCHEMA_VERSION, "initialized": False, "baseline_at": None, "events": {}, "deliveries": []}


def reserve_notifications(state, records, scan_ok, now_iso):
    """Uygun olaylar için pending teslim kaydı oluşturur. İlk başarılı tarama sessiz baseline."""
    eligible = [r for r in records if r.get("notify_eligible") and r.get("notify_key")]
    created = []
    if not state.get("initialized"):
        if not scan_ok:
            return created
        for r in eligible:
            state["events"].setdefault(r["notify_key"], {"event_id": r["id"], "priority": r["priority"],
                                                         "first_seen_at": now_iso, "status": "baseline"})
        state["initialized"] = True
        state["baseline_at"] = now_iso
        return created
    for r in eligible:
        if r["notify_key"] in state["events"]:
            continue
        state["events"][r["notify_key"]] = {"event_id": r["id"], "priority": r["priority"], "first_seen_at": now_iso, "status": "reserved"}
        d = {"delivery_id": "dl-" + sha(r["notify_key"] + now_iso, 14), "notify_key": r["notify_key"], "event_id": r["id"],
             "priority": r["priority"], "status": "pending", "attempts": 0, "created_at": now_iso, "updated_at": now_iso,
             "message": build_message(r), "error": None}
        state["deliveries"].append(d)
        created.append(d)
    return created


def deliver_pending(state, notifier, now, persist):
    """pending/failed → sending (diske yazılır) → sent/failed. Önceki 'sending' → uncertain."""
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    result = {"sent": 0, "failed": 0, "uncertain": 0, "expired": 0, "skipped_no_channel": 0}
    for d in state["deliveries"]:
        if d["status"] == "sending":
            d["status"], d["updated_at"] = "uncertain", now_iso
            d["error"] = "önceki koşu gönderim sırasında sonlandı; tekrar gönderilmedi"
            result["uncertain"] += 1
    todo = [d for d in state["deliveries"] if d["status"] == "pending" or (d["status"] == "failed" and d["attempts"] < MAX_DELIVERY_ATTEMPTS)]
    for d in todo:
        created = as_now(d["created_at"])
        if (now - created).days > PENDING_EXPIRY_DAYS:
            d["status"], d["updated_at"], d["error"] = "expired", now_iso, "teslim süresi geçti; bayat bildirim gönderilmedi"
            result["expired"] += 1
    persist()
    for d in todo:
        if d["status"] == "expired":
            continue
        d["status"], d["updated_at"] = "sending", now_iso
        persist()
        try:
            ok = notifier(d["message"])
            d["attempts"] += 1
            d["status"] = "sent" if ok else "failed"
            d["error"] = None if ok else "kanal teslimi doğrulamadı"
        except NotifierUnavailable as e:
            d["status"], d["error"] = "pending", str(e)
            result["skipped_no_channel"] += 1
            persist()
            for rest in todo:
                if rest["status"] == "pending" and rest is not d:
                    rest["error"] = str(e)
            break
        except Exception as e:  # noqa: BLE001 - hata metni sır içermez
            d["attempts"] += 1
            d["status"], d["error"] = "failed", _err(e)
        d["updated_at"] = now_iso
        ev = state["events"].get(d["notify_key"])
        if ev:
            ev["status"] = d["status"]
        result["sent" if d["status"] == "sent" else "failed"] += 1 if d["status"] in ("sent", "failed") else 0
        persist()
    return result


# --------------------------------------------------------------------------
# Hastane entegrasyonu
# --------------------------------------------------------------------------
def hospital_observation(rec):
    f = rec["facts"]
    h = f.get("hospital") or {}
    ev = rec["evidence"][0] if rec.get("evidence") else None
    if not ev or not ev.get("doc_date") or not h.get("event_kind") or not h.get("name"):
        return None
    obs = {"hospital_text": h.get("name") or rec["title"], "kind": h["event_kind"],
           "event_date": f.get("event_date") or ev["doc_date"], "text": rec["title"],
           "evidence": {"url": ev["url"], "publisher": ev.get("publisher") or rec.get("publisher") or "Resmî kurum",
                        "doc_title": ev.get("doc_title") or rec["title"], "doc_date": ev["doc_date"],
                        "locator": ev["locator"], "quote": ev["quote"], "doc_type": ev.get("doc_type", "html")}}
    if h.get("name") and h.get("city"):
        obs["hospital"] = {"name": h["name"], "city": h["city"].capitalize(), "type": None}
    if h.get("claim") and h.get("value"):
        obs["claim"], obs["value"] = h["claim"], h["value"]
    if obs["kind"] == "ceremony":
        obs.pop("claim", None)
    return obs


def quota_observations(rec, registry):
    """Lisans tablosu EBE satırlarını tekil hastanelere bağlar (yalnız ÖSYM/YHGM kılavuzu)."""
    out = {}
    pdf_ev = next((e for e in rec.get("evidence", []) if e.get("doc_type") == "pdf"), None)
    if not pdf_ev or not rec["facts"].get("rows_sample"):
        return []
    for row in rec["facts"]["rows_sample"]:
        hid = hev.match_project(row["line"], registry)
        if not hid:
            continue
        o = out.setdefault(hid, {"positions": 0, "row": row})
        o["positions"] += row["positions"]
    obs = []
    for hid, o in out.items():
        obs.append({"hospital_text": o["row"]["line"], "claim": "midwife_quota", "value": o["positions"],
                    "source_kind": "placement_guide",
                    "evidence": {"url": pdf_ev["url"], "publisher": rec.get("publisher") or "ÖSYM",
                                 "doc_title": pdf_ev.get("doc_title") or rec["title"], "doc_date": pdf_ev.get("doc_date") or rec.get("published_at"),
                                 "locator": f"{pdf_ev['locator'].split(' s. ')[0]} s. {o['row']['page']}",
                                 "quote": o["row"]["line"] if o["positions"] == o["row"]["positions"] else f"{o['row']['line']} (toplam {o['positions']})",
                                 "doc_type": "pdf"}})
    return obs


# --------------------------------------------------------------------------
# Ana akış
# --------------------------------------------------------------------------
class BudgetExceeded(FetchError):
    pass


def _budgeted(fetcher, seconds):
    deadline = datetime.now().timestamp() + seconds

    def f(url):
        if datetime.now().timestamp() > deadline:
            raise BudgetExceeded("koşu zaman bütçesi aşıldı; sonraki koşuda devam edilecek")
        return fetcher(url)
    return f


def attachment_rank(a):
    """Lisans ebe için okunacak ek önceliği; 9 = okunmaz (ortaöğretim/ön lisans tabloları, nitelikler, form)."""
    t = fold(a.get("title", "") + " " + a.get("url", ""))
    if re.search(r"tablo.?3|lisans mezunlari icin", t) and not re.search(r"on lisans|onlisans", t):
        return 0
    if re.search(r"tablo.?[12]\b|tablo[12]|ortaogretim|on lisans|onlisans|nitelik|form|docx?$", t):
        return 9
    if re.search(r"duyuru|ilan|sonuc|kilavuz|tablo", t):
        return 1
    return 2


_OLD_BUDGET = [0]
OLD_ATTACHMENT_BUDGET = 1  # koşu başına eski Sağlık kılavuzu tablosu (bir kez okunur, sonra önbellek)


def _fetch_doc(fetcher, url, src, list_title, list_date, store, today, status):
    """Detay + ekler → doc. Hata → (None, hata)."""
    try:
        resp = fetcher(url)
    except Exception as e:  # noqa: BLE001
        status["detail"]["failed"] += 1
        status["errors"].append({"stage": "detail", "url": url, "error": _err(e)})
        return None
    status["detail"]["ok"] += 1
    content = resp.get("content") or b""
    final = resp.get("url") or url
    ctype = (resp.get("content_type") or "").lower()
    chash = hashlib.sha1(content).hexdigest()[:16]
    if not content.startswith(b"%PDF") and (is_block_page(content) or final.lower().endswith(".pdf") or url.lower().endswith(".pdf")):
        status["detail"]["ok"] -= 1
        status["detail"]["blocked"] += 1
        status["errors"].append({"stage": "detail", "url": final, "error": f"erişim engeli/PDF olmayan yanıt ({ctype or 'bilinmiyor'}, {len(content)} bayt)"})
        return None
    if content.startswith(b"%PDF") or ctype == "application/pdf":
        try:
            pages = parse_pdf(content, SHORT_PDF_PAGES)
            status["parse"]["ok"] += 1
        except Exception as e:  # noqa: BLE001
            status["parse"]["failed"] += 1
            status["errors"].append({"stage": "parse", "url": final, "error": _err(e)})
            return None
        text = "\n".join(pages)
        return {"url": final, "title": list_title, "text": clean_ws(text[:20000]), "blocks": sentences(pages[0] if pages else ""),
                "published_at": list_date, "publisher": src["publisher"], "source_id": src["id"], "attachments": [
                    {"url": final, "title": list_title, "pages": pages}], "fetched": True, "content_hash": chash}
    try:
        d = parse_detail(content, final)
        status["parse"]["ok"] += 1
    except Exception as e:  # noqa: BLE001
        status["parse"]["failed"] += 1
        status["errors"].append({"stage": "parse", "url": final, "error": _err(e)})
        return None
    pub = list_date or d["published_at"]
    doc = {"url": final, "title": list_title or d["title"], "text": d["text"], "blocks": d["blocks"], "published_at": pub,
           "publisher": src["publisher"], "source_id": src["id"], "attachments": [], "fetched": True, "content_hash": chash}
    if d["title"] and list_title and len(d["title"]) > len(list_title) + 10:
        doc["title"] = list_title
    ft = fold(doc["title"])
    wants_att = bool(kpss_period(doc["title"]) or re.search(r"kpss|sozlesmeli|ilk defa|kura|personel alim|yerlestirme", ft))
    age = _age(pub, today)
    if wants_att and d["attachments"]:
        prev = next((r for r in store.values() if final in (r.get("urls") or []) or url in (r.get("urls") or [])), None)
        old = age is not None and age > ATTACHMENT_LOOKBACK_DAYS
        if old and prev and prev.get("facts", {}).get("table_parsed"):
            status["attachment"]["skipped_unchanged"] += len(d["attachments"])
            doc["reuse_facts_from"] = prev["id"]
        elif old and not (re.search(r"saglik bakanligi", ft) and re.search(r"kilavuz|tablolar", ft) and _OLD_BUDGET[0] > 0):
            status["attachment"]["skipped_old"] += len(d["attachments"])
        elif prev and prev.get("content_hash") == chash and prev.get("facts", {}).get("table_parsed"):
            status["attachment"]["skipped_unchanged"] += len(d["attachments"])
            doc["reuse_facts_from"] = prev["id"]
        else:
            if old:
                _OLD_BUDGET[0] -= 1
            ranked = sorted((a for a in d["attachments"] if attachment_rank(a) < 9), key=attachment_rank)
            for a in ranked[:MAX_ATTACHMENTS_PER_DOC]:
                status["attachment"]["attempted"] += 1
                try:
                    ar = fetcher(a["url"])
                except Exception as e:  # noqa: BLE001
                    status["attachment"]["failed"] += 1
                    status["errors"].append({"stage": "attachment", "url": a["url"], "error": _err(e)})
                    doc["attachments"].append({**a, "error": _err(e)})
                    continue
                body = ar.get("content") or b""
                try:
                    pages = parse_pdf(body, None if attachment_rank(a) == 0 else SHORT_PDF_PAGES)
                    status["attachment"]["ok"] += 1
                    status["parse"]["ok"] += 1
                    doc["attachments"].append({**a, "pages": pages})
                except ValueError as e:
                    status["attachment"]["blocked"] += 1
                    status["errors"].append({"stage": "attachment", "url": a["url"],
                                             "error": f"{e} ({ar.get('content_type')}, {len(body)} bayt)"})
                    doc["attachments"].append({**a, "error": str(e), "blocked": True})
                except Exception as e:  # noqa: BLE001
                    status["parse"]["failed"] += 1
                    status["errors"].append({"stage": "parse", "url": a["url"], "error": _err(e)})
                    doc["attachments"].append({**a, "error": _err(e)})
    return doc


def refresh_legal_references(fetcher, archive, now_iso, status):
    refs = archive.get("legal_references") or [dict(r) for r in LEGAL_REFERENCE_SEED]
    if fetcher is None:
        return refs
    out = []
    for r in refs:
        r = copy.deepcopy(r)
        url = r["evidence"]["url"]
        try:
            resp = fetcher(url)
            d = parse_detail(resp["content"], url)
            ft = fold(d["text"])
            needle = fold(r["evidence"]["quote"])[:80]
            if needle in ft:
                r["verified_at"] = now_iso
                r["seed"] = False
                r["status"] = "verified"
            else:
                r["status"] = "quote_not_found"
                status["errors"].append({"stage": "legal_reference", "url": url, "error": "alıntı birincil metinde bulunamadı"})
        except Exception as e:  # noqa: BLE001
            r["status"] = "fetch_failed"
            status["errors"].append({"stage": "legal_reference", "url": url, "error": _err(e)})
        out.append(r)
    return out


def legacy_doc(src_name, old, fetcher, discover, today, store, status):
    """Eski kaydı yeniden işlenebilir doc'a çevirir."""
    lid = old.get("id")
    url = old.get("pdf_url") or old.get("source_url") or ""
    primary = LEGACY_PRIMARY_URLS.get(lid) or (url if url and not is_homepage(url) else None)
    if discover and fetcher and primary:
        src = {"id": "legacy", "publisher": old.get("who") or "Resmî kurum"}
        st = new_status({"id": "legacy", "url": primary})
        d = _fetch_doc(fetcher, primary, src, old.get("title"), None, store, today, st)
        status["detail"]["ok"] += st["detail"]["ok"]
        status["detail"]["failed"] += st["detail"]["failed"]
        status["errors"] += st["errors"]
        if d:
            d["legacy"] = True
            d["legacy_id"] = lid
            return d, None
        missing = "Birincil belge okunamadı: " + (st["errors"][0]["error"] if st["errors"] else "bilinmeyen hata")
    elif not url or is_homepage(url):
        missing = "Eski kayıt yalnız kurum ana sayfasına işaret ediyor; birincil belge yok."
    else:
        missing = "Birincil belge bu koşuda yeniden okunmadı (ağ kapalı)."
    legacy_date = old.get("event_date")
    pub = None
    if src_name == "official_archive.records":
        pub = legacy_date if to_date(legacy_date) else None
    text = " ".join(str(old.get(k) or "") for k in ("summary", "change"))
    return {"url": url if is_official(url) else (old.get("source_url") or ""), "title": old.get("title") or "",
            "text": text, "blocks": sentences(text), "published_at": pub, "publisher": old.get("who"),
            "source_id": "legacy", "attachments": [], "fetched": False, "legacy": True, "legacy_id": lid}, missing


def legacy_period_quota(rec, old):
    m = re.search(r"\(([\d.]+)\s*Kontenjan\)", old.get("title") or "")
    if m and rec["facts"].get("period"):
        rec["facts"]["midwife_positions"] = int(m.group(1).replace(".", ""))
        rec["facts"]["health_specific"] = True
        rec["facts"]["first_appointment_eligible"] = True


def new_status(src):
    return {"id": src["id"], "url": src["url"], "publisher": src.get("publisher"), "scope": src.get("scope"),
            "critical": bool(src.get("critical")),
            "discovery": {"ok": False, "links": 0, "candidates": 0, "filtered": 0, "error": None},
            "detail": {"attempted": 0, "ok": 0, "failed": 0, "blocked": 0},
            "attachment": {"attempted": 0, "ok": 0, "blocked": 0, "failed": 0, "skipped_old": 0, "skipped_unchanged": 0},
            "parse": {"ok": 0, "failed": 0},
            "results": {"P0": 0, "P1": 0, "P2": 0, "P3": 0, "duplicate": 0, "new": 0, "changed": 0},
            "zero_reason": None, "errors": []}


def source_state(st):
    if not st["discovery"]["ok"]:
        return "error"
    if (st["attachment"]["blocked"] and not st["attachment"]["ok"]) or (st["detail"]["blocked"] and not st["detail"]["ok"]):
        return "blocked"
    if st["detail"]["failed"] or st["detail"]["blocked"] or st["attachment"]["failed"] or st["attachment"]["blocked"]:
        return "partial"
    return "ok"


def zero_reason(st):
    if not st["discovery"]["ok"]:
        return "kesif_hatasi: " + (st["discovery"]["error"] or "bilinmiyor")
    if st["discovery"]["links"] == 0:
        return "liste_bos_veya_sayfa_yapisi_degisti"
    if st["discovery"]["candidates"] == 0:
        return f"aday_baslik_yok ({st['discovery']['filtered']} bağlantı başlık süzgecinde elendi)"
    if st["detail"]["attempted"] and st["detail"]["ok"] == 0:
        return "detay_erisim_engeli" if st["detail"]["blocked"] else "detay_sayfalari_erisilemedi"
    if st["results"]["P0"] + st["results"]["P1"] == 0:
        if st["attachment"]["blocked"]:
            return "ek_erisim_engeli: PDF yerine HTML döndü; ebe payı doğrulanamadı"
        return "gercek_sifir: aday belgeler arşiv (P2) veya ret (P3) olarak sınıflandı"
    return None


def run(data_dir, fetcher=None, now=None, discover=True, notify=False, notifier=None, deliver_only=False):
    data_dir = str(data_dir)
    now = as_now(now)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    today = now.astimezone(TR_TZ).date()
    os.makedirs(data_dir, exist_ok=True)
    state_path = os.path.join(data_dir, STATE_FILE)
    state = read_json(state_path, None) or empty_state()

    def persist_state():
        write_json(state_path, state)

    report = {"data_dir": data_dir, "now": now_iso, "discover": discover, "notify": notify, "critical_failure": False,
              "counts": {}, "deliveries_reserved": 0, "delivery": None, "migration": {"processed": 0}}
    if deliver_only:
        if notify:
            report["delivery"] = deliver_pending(state, notifier or default_notifier, now, persist_state)
        return report

    if discover and fetcher is None:
        fetcher = default_fetcher
    budget_deadline = datetime.now().timestamp() + RUN_BUDGET_SECONDS
    if discover:
        fetcher = _budgeted(fetcher, RUN_BUDGET_SECONDS)
    _OLD_BUDGET[0] = OLD_ATTACHMENT_BUDGET
    backup_legacy(data_dir)
    store, legacy, archive = load_store(data_dir)
    audit = list(archive.get("migration_audit") or []) if archive.get("schema_version") == SCHEMA_VERSION else []
    # göç hedefi dosyalarda yoksa (ör. eski sürümde budandıysa) eski kayıt yeniden işlenir
    audit = [a for a in audit if a.get("new_id") in store]
    audited = {a["legacy_id"] for a in audit}
    if not legacy:
        legacy = legacy_from_backup(data_dir, audited)
    legacy = [(s, r) for s, r in legacy if r.get("id") not in audited]

    registry = None
    hosp_path = os.path.join(data_dir, HOSPITAL_FILE)
    if hev and os.path.exists(hosp_path):
        registry = hev.load_registry(hosp_path)
    hospital_changes = []

    legal_status = new_status({"id": "resmigazete_refs", "url": LEGAL_REFERENCE_SOURCES[0], "publisher": "T.C. Resmî Gazete",
                               "scope": "Kaldırma/değişiklik referansları"})
    ctx = {"legal_references": refresh_legal_references(fetcher if discover else None, archive, now_iso, legal_status),
           "period_has_ebe": {}, "previous_period_quota": {}}

    def rebuild_ctx():
        ctx["period_has_ebe"] = {}
        for r in store.values():
            p = r["facts"].get("period")
            if p and r["facts"].get("health_specific") and (r["facts"].get("midwife_positions") or 0) > 0:
                ctx["period_has_ebe"][p] = True
        periods = sorted({(int(p.split("/")[0]), int(p.split("/")[1]), p, r["facts"]["midwife_positions"])
                          for r in store.values() for p in [r["facts"].get("period")]
                          if p and r["facts"].get("health_specific") and r["facts"].get("midwife_positions")})
        ctx["previous_period_quota"] = {}
        for r in store.values():
            p = r["facts"].get("period")
            if not p or not r["facts"].get("midwife_positions") or not r["facts"].get("health_specific"):
                continue
            key = (int(p.split("/")[0]), int(p.split("/")[1]))
            prev = [x for x in periods if (x[0], x[1]) < key and x[2] != p]
            if prev:
                ctx["previous_period_quota"][r["event_key"]] = {"period": prev[-1][2], "positions": prev[-1][3]}

    def ingest(doc, missing_hint, st, extra=None):
        if doc.get("reuse_facts_from") and doc["reuse_facts_from"] in store:
            old = store[doc["reuse_facts_from"]]
            facts, evidence, missing = copy.deepcopy(old["facts"]), copy.deepcopy(old["evidence"]), old.get("missing_evidence_reason")
            facts["verified_source"] = True
        else:
            facts, evidence, missing = classify(doc, ctx)
        if registry is not None and facts.get("kind") == "hospital" and facts.get("hospital"):
            facts["hospital_id"] = hev.match_project(facts["hospital"].get("name") or doc.get("title") or "", registry)
        rec = new_record(doc, facts, evidence, missing or missing_hint, now_iso)
        if extra:
            extra(rec)
        old = store.get(rec["id"])
        old_snap = material_snapshot(old) if old else None
        rec, kind = merge_record(store, rec, now_iso)
        return rec, kind, old_snap

    touched = []
    scan_ok = False
    statuses = []

    # 1) keşif
    if discover:
        for src in OFFICIAL_SOURCES:
            st = new_status(src)
            statuses.append(st)
            try:
                resp = fetcher(src["url"])
                items = parse_listing(resp.get("content") or b"", resp.get("url") or src["url"], src.get("parser", "links"))
                st["discovery"]["ok"] = True
                st["discovery"]["pages_ok"] = 1
            except Exception as e:  # noqa: BLE001
                st["discovery"]["error"] = _err(e)
                st["zero_reason"] = zero_reason(st)
                continue
            seen_urls = {canonical_url(it["url"]) for it in items}
            for pg in range(2, int(src.get("pages") or 1) + 1):
                purl = f"{src['url']}{'&' if '?' in src['url'] else '?'}{src.get('page_param', 'page')}={pg}"
                try:
                    presp = fetcher(purl)
                    more = parse_listing(presp.get("content") or b"", presp.get("url") or purl, src.get("parser", "links"))
                    st["discovery"]["pages_ok"] += 1
                except Exception as e:  # noqa: BLE001
                    st["errors"].append({"stage": "discovery_page", "url": purl, "error": _err(e)})
                    continue
                for it in more:
                    if canonical_url(it["url"]) not in seen_urls:
                        seen_urls.add(canonical_url(it["url"]))
                        items.append(it)
            st["discovery"]["links"] = len(items)
            scan_ok = True
            cands = [it for it in items if is_candidate(it["title"], it["url"]) and is_official(it["url"]) and not is_homepage(it["url"])]
            st["discovery"]["filtered"] = len(items) - len(cands)
            st["discovery"]["candidates"] = len(cands)
            cands.sort(key=lambda it: it.get("list_date") or "", reverse=True)
            url_index = {canonical_url(u): r["id"] for r in store.values() for u in (r.get("urls") or [])}
            processed = 0
            for it in cands:
                if processed >= MAX_DETAILS_PER_SOURCE:
                    break
                if datetime.now().timestamp() > budget_deadline:
                    st["errors"].append({"stage": "budget", "url": src["url"], "error": "koşu zaman bütçesi aşıldı; kalan adaylar sonraki koşuda"})
                    st["budget_exhausted"] = True
                    break
                known = store.get(url_index.get(canonical_url(it["url"]), ""))
                la = _age(it.get("list_date") or (known or {}).get("published_at"), today)
                if known and known.get("facts", {}).get("verified_source") and (la is None or la > CURRENT_DAYS) \
                        and (_age((known.get("last_checked_at") or "")[:10], today) or 0) < RECHECK_DAYS:
                    st["discovery"]["known_skipped"] = st["discovery"].get("known_skipped", 0) + 1
                    continue
                pre = {"url": it["url"], "title": it["title"], "text": "", "blocks": [], "published_at": it.get("list_date"),
                       "publisher": src["publisher"], "source_id": src["id"], "attachments": [], "fetched": True}
                pf, _, _ = classify(pre, ctx)
                if pf.get("noise_reason"):
                    # başlık kesin gürültü: detay okumadan P3 kaydı (kanıt: liste başlığı)
                    rec, kind, old_snap = ingest(pre, "Liste başlığı gürültü kuralına takıldı; detay okunmadı.", st)
                    touched.append((rec, kind, old_snap, st))
                    continue
                processed += 1  # sınır yalnız ağdan okunan detayları sayar
                st["detail"]["attempted"] += 1
                doc = _fetch_doc(fetcher, it["url"], src, it["title"], it.get("list_date"), store, today, st)
                if doc is None:
                    continue
                rec, kind, old_snap = ingest(doc, None, st)
                touched.append((rec, kind, old_snap, st))
    else:
        # keşif kapalı: son canlı keşif durumu korunur (UI'da sahte "hata" gösterilmez)
        prev_status = read_json(os.path.join(data_dir, STATUS_FILE), {}) or {}
        prev_by_id = {x["id"]: x for x in prev_status.get("sources", []) if isinstance(x, dict) and "discovery" in x}
        for src in OFFICIAL_SOURCES:
            if src["id"] in prev_by_id:
                st = prev_by_id[src["id"]]
                st["carried_from"] = prev_status.get("carried_from") or prev_status.get("updated_at")
            else:
                st = new_status(src)
                st["zero_reason"] = "kesif_kapali (--no-discover)"
            statuses.append(st)
        report["carried_status_from"] = prev_status.get("carried_from") or prev_status.get("updated_at")

    # 2) eski kayıt göçü
    mig_status = new_status({"id": "legacy_migration", "url": "data/legacy_backup", "publisher": None, "scope": "Eski akış/arşiv göçü"})
    for src_name, old in legacy:
        doc, missing = legacy_doc(src_name, old, fetcher if discover else None, discover, today, store, mig_status)
        rec, kind, old_snap = ingest(doc, missing, mig_status, extra=lambda r, o=old: legacy_period_quota(r, o))
        if not doc.get("fetched"):
            rec["facts"]["legacy_title_only"] = True
        touched.append((rec, kind, old_snap, mig_status))
        audit.append({"legacy_id": old.get("id"), "legacy_source": src_name, "legacy_title": old.get("title"),
                      "legacy_url": old.get("source_url"), "legacy_pdf_url": old.get("pdf_url"),
                      "legacy_event_date": old.get("event_date"), "new_id": rec["id"], "migrated_at": now_iso,
                      "merged_into_existing": kind != "new"})
    report["migration"]["processed"] = len(legacy)

    # aynı koşuda aynı event_key: tüm referanslar depodaki güncel kayda
    first_snap = {}
    for rec, _, old_snap, _ in touched:
        first_snap.setdefault(rec["id"], old_snap)
    touched = [(store[rec["id"]], kind, first_snap[rec["id"]], st) for rec, kind, _, st in touched]

    # 3) hastane modülü
    if registry is not None:
        for rec, kind, _, _ in touched:
            if rec["facts"].get("kind") != "hospital" or not rec["facts"].get("verified_source"):
                continue
            obs = hospital_observation(rec)
            if not obs:
                continue
            registry, changes = hev.merge_observation(registry, [obs], today=today.isoformat())
            ch = changes[0] if changes else None
            if ch:
                rec["facts"]["hospital_change"] = {k: ch.get(k) for k in ("type", "priority", "notify_eligible", "reason", "change_id", "hospital_id")}
                if ch.get("hospital_id"):
                    rec["facts"]["hospital_id"] = ch["hospital_id"]
                    rec["hospital_ids"] = sorted(set(rec.get("hospital_ids", []) + [ch["hospital_id"]]))
                if ch.get("notify_eligible"):
                    rec["facts"]["hospital_change_id"] = ch.get("change_id")
                hospital_changes.append(ch)

    # 4) yeniden önceliklendirme (tüm kayıtlar; süre dolan P0 arşive iner)
    rebuild_ctx()
    if registry is not None:
        for rec, kind, _, _ in touched:
            if rec["facts"].get("kind") in ("kpss_guide",) and rec["facts"].get("midwife_positions") and rec.get("verified", True):
                obs = quota_observations(rec, registry)
                if obs:
                    registry, changes = hev.merge_observation(registry, obs, today=today.isoformat())
                    linked = sorted({c.get("hospital_id") for c in changes if c.get("hospital_id") and c.get("type") != "rejected"})
                    rec["hospital_ids"] = sorted(set(rec.get("hospital_ids", []) + linked))
                    hospital_changes += changes
    snaps = first_snap
    for rid, rec in store.items():
        before = snaps.get(rid, material_snapshot(rec) if rid not in snaps else None)
        finalize_record(rec, today, ctx)
        apply_change(rec, before, now_iso)
    seen_ids = set()
    for rec, kind, _, st in touched:
        key = (rec["id"], st["id"])
        st["results"][rec["priority"]] += 1
        if kind == "new":
            st["results"]["new"] += 1
        elif kind == "changed":
            st["results"]["changed"] += 1
        if rec["id"] in seen_ids:
            st["results"]["duplicate"] += 1
        seen_ids.add(rec["id"])
        del key
    for st in statuses + [mig_status, legal_status]:
        if st["zero_reason"] is None and st["id"] not in ("legacy_migration",):
            st["zero_reason"] = zero_reason(st) if st["id"] != "resmigazete_refs" else None
        if st.get("carried_from"):
            continue
        st["state"] = source_state(st) if st["id"] not in ("legacy_migration", "resmigazete_refs") else None
        st["errors"] = st["errors"][:25]
    critical = [s for s in statuses if s["critical"]]
    report["critical_failure"] = bool(discover and critical and not any(s["discovery"]["ok"] for s in critical))

    # 5) bildirim rezervasyonu
    this_run = {rec["id"]: rec for rec, _, _, _ in touched if not rec["facts"].get("legacy_title_only")}
    created = reserve_notifications(state, list(this_run.values()), scan_ok, now_iso)
    report["deliveries_reserved"] = len(created)

    # 6) yaz
    recs = sorted(store.values(), key=lambda r: (r.get("published_at") or r.get("event_date") or "", r["id"]), reverse=True)
    live = [r for r in recs if r["priority"] in ("P0", "P1")]
    live.sort(key=lambda r: (r["priority"], -(to_date(r.get("published_at")) or date.min).toordinal()))
    arch_recs = [r for r in recs if r["priority"] == "P2"]
    p3 = [r for r in recs if r["priority"] == "P3"]
    # göçle bağlı (legacy_ids) ret kayıtları kanıt/karar izi için asla budanmaz
    rejected = [r for r in p3 if r.get("legacy_ids")] + [r for r in p3 if not r.get("legacy_ids")][:MAX_REJECTED_KEEP]
    breakdown = {}
    for r in rejected:
        breakdown[r["reason"]] = breakdown.get(r["reason"], 0) + 1
    counts = {p: sum(1 for r in recs if r["priority"] == p) for p in ("P0", "P1", "P2", "P3")}
    report["counts"] = counts
    write_json(os.path.join(data_dir, FEED_FILE), {
        "schema_version": SCHEMA_VERSION, "updated_at": now_iso, "date_fields": list(DATE_FIELDS),
        "counts": counts, "verified_count": sum(1 for r in live if r.get("verified")),
        "rejected_total": counts["P3"], "rejection_breakdown": breakdown,
        "live_items": live, "items": live,
    })
    write_json(os.path.join(data_dir, ARCHIVE_FILE), {
        "schema_version": SCHEMA_VERSION, "updated_at": now_iso, "records": arch_recs, "rejected_records": rejected,
        "migration_audit": audit, "legal_references": ctx["legal_references"],
    })
    write_json(os.path.join(data_dir, STATUS_FILE), {
        "schema_version": SCHEMA_VERSION, "updated_at": now_iso, "discover": discover, "scan_ok": scan_ok,
        "last_discovery_at": now_iso if discover else report.get("carried_status_from"),
        "critical_failure": report["critical_failure"], "sources": statuses + [legal_status, mig_status],
        "hospital_changes": [{k: c.get(k) for k in ("change_id", "type", "priority", "notify_eligible", "hospital_id", "reason")} for c in hospital_changes],
    })
    persist_state()
    if registry is not None and any(c.get("type") not in ("rejected", "duplicate", "stale", None) for c in hospital_changes):
        hev.save_registry(hosp_path, registry)

    if notify:
        report["delivery"] = deliver_pending(state, notifier or default_notifier, now, persist_state)
    return report


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(prog="radar_scraper.py", description="EbeRadar v2: resmî kaynak taraması, göç ve bildirim durumu.")
    p.add_argument("--data-dir", help="Veri dizini (varsayılan: repo/data; --dry-run'da geçici kopya)")
    p.add_argument("--no-discover", action="store_true", help="Ağ taraması yapma; yalnız mevcut kayıtları/göçü yeniden işle")
    p.add_argument("--dry-run", action="store_true", help="Bildirim kesin kapalı; --data-dir yoksa repo verisinin geçici kopyasına yazar")
    p.add_argument("--notify", action="store_true", help="Bildirim göndermeye açık izin (opt-in)")
    p.add_argument("--deliver-pending", action="store_true", help="Tarama yapmadan bekleyen bildirimleri gönder (--notify gerekir)")
    p.add_argument("--test-notify", action="store_true", help="Durumu değiştirmeden tek test mesajı gönder (--notify gerekir)")
    p.add_argument("--now", help="Referans zaman (ISO 8601), test için")
    p.add_argument("--verbose", action="store_true", help="Her ağ isteğinin süresini stderr'e yaz")
    return p


def main(argv=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0) if e.code in (0, None) else 2
    if (args.test_notify or args.deliver_pending) and not args.notify:
        print("hata: --test-notify ve --deliver-pending için --notify gerekir", file=sys.stderr)
        return 2
    if args.dry_run and args.notify:
        print("hata: --dry-run ile --notify birlikte kullanılamaz", file=sys.stderr)
        return 2
    if args.test_notify:
        msg = {"title": "EbeRadar test bildirimi", "priority": "P1",
               "text": "EbeRadar bildirim hattı test mesajı. Yalnız doğrulanmış yeni P0/önemli P1 resmî gelişmeler bildirilir."}
        try:
            ok = default_notifier(msg)
        except NotifierUnavailable as e:
            print(f"uyarı: {e}", file=sys.stderr)
            return 1
        except Exception as e:  # noqa: BLE001
            print(f"hata: test bildirimi başarısız ({_err(e)})", file=sys.stderr)
            return 1
        print("Test bildirimi gönderildi." if ok else "Test bildirimi teslim edilmedi.")
        return 0 if ok else 1
    VERBOSE[0] = args.verbose
    data_dir = args.data_dir
    if not data_dir:
        if args.dry_run:
            data_dir = tempfile.mkdtemp(prefix="eberadar-dry-")
            if os.path.isdir(DEFAULT_DATA_DIR):
                shutil.copytree(DEFAULT_DATA_DIR, data_dir, dirs_exist_ok=True)
        else:
            data_dir = DEFAULT_DATA_DIR
    try:
        rep = run(data_dir, now=args.now, discover=not args.no_discover, notify=args.notify and not args.dry_run,
                  deliver_only=args.deliver_pending)
    except KeyboardInterrupt:
        print("iptal edildi", file=sys.stderr)
        return 130
    except Exception as e:  # noqa: BLE001
        print(f"hata: {_err(e)}", file=sys.stderr)
        return 1
    if args.deliver_pending:
        d = rep.get("delivery") or {}
        if d.get("skipped_no_channel"):
            print("uyarı: bildirim kanalı yapılandırılmamış; kayıtlar pending kaldı")
        print(json.dumps({"data_dir": data_dir, "delivery": d}, ensure_ascii=False))
        return 0
    status = read_json(os.path.join(data_dir, STATUS_FILE), {}) or {}
    for s in status.get("sources", []):
        print(f"[{s['id']:18s}] kesif={'ok' if s['discovery']['ok'] else 'HATA'} link={s['discovery']['links']:3d} "
              f"aday={s['discovery']['candidates']:3d} detay={s['detail']['ok']}/{s['detail']['attempted']} "
              f"ek={s['attachment']['ok']}/{s['attachment']['attempted']} engel={s['attachment']['blocked']} "
              f"P0={s['results']['P0']} P1={s['results']['P1']} P2={s['results']['P2']} P3={s['results']['P3']} "
              f"sifir_nedeni={s['zero_reason']}")
    print(json.dumps({"data_dir": data_dir, "counts": rep["counts"], "migration": rep["migration"],
                      "deliveries_reserved": rep["deliveries_reserved"], "delivery": rep["delivery"],
                      "critical_failure": rep["critical_failure"]}, ensure_ascii=False))
    return 1 if rep["critical_failure"] else 0


if __name__ == "__main__":
    sys.exit(main())
