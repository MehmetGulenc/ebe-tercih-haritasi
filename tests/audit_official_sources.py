"""Read-only live source audit. Run explicitly; excluded from offline unittest discovery."""
import io
import json
import re
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin

import certifi
from pypdf import PdfReader

ENDPOINTS = {
    "osym_home": "https://www.osym.gov.tr/",
    "osym_kpss": "https://www.osym.gov.tr/SinavGrubu/Index/3",
    "osym_announcements": "https://www.osym.gov.tr/Duyurular/Index",
    "yhgm_home": "https://yhgm.saglik.gov.tr/",
    "yhgm_announcements": "https://yhgm.saglik.gov.tr/TR%2C10084/duyurular.html",
    "osym_positive": "https://www.osym.gov.tr/kpss20255-saglik-bakanliginin-sozlesmeli-saglik-personeli-pozisyonlarina-yerlestirme-yapmak-icin-adaylardan-tercih-alinmasi",
    "osym_guide": "https://osym.gov.tr/kpss20255-saglik-bakanliginin-sozlesmeli-pozisyonlarina-yerlestirme-yapmak-icin-tercih-kilavuzu-ve-tablolar",
    "osym_table3": "https://dokuman.osym.gov.tr/pdfdokuman/2025/KPSS/TERCIH5/tablo3_sbpd29092025.pdf",
    "yhgm_positive": "https://yhgm.saglik.gov.tr/TR-114017/kpss-20255-saglik-bakanligi-sozlesmeli-personel-alimi-hakkinda-duyuru.html",
    "yhgm_pdf": "https://dosyamerkez.saglik.gov.tr/Eklenti/52406/0/ekkpss2025-5ilkduyurupdf.pdf",
    "yhgm_negative_2026": "https://dosyamerkez.saglik.gov.tr/Eklenti/56731/0/2026-yili-3-donem---ilk-defa-ve-yeniden-atanma-kurasi-ilan-metnipdf.pdf",
}
DATE = re.compile(r"\b\d{1,2}[./]\d{1,2}[./]20\d{2}\b|\b\d{1,2}\s+(?:Ocak|Şubat|Mart|Nisan|Mayıs|Haziran|Temmuz|Ağustos|Eylül|Ekim|Kasım|Aralık)\s+20\d{2}\b", re.I)

class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs, self.parts = [], []
    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href)
    def handle_data(self, data):
        self.parts.append(data)

def audit(url):
    result = {"url": url, "http_error": None, "parse_error": None}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30, context=ssl.create_default_context(cafile=certifi.where())) as response:
            body = response.read()
            result.update(status=response.status, final_url=response.url, content_type=response.headers.get_content_type(), bytes=len(body))
    except Exception as exc:
        result["http_error"] = f"{type(exc).__name__}: {exc}"
        return result
    try:
        if body.startswith(b"%PDF"):
            pdf = PdfReader(io.BytesIO(body))
            first = pdf.pages[0].extract_text() or ""
            result.update(pages=len(pdf.pages), first_page_ebe_4603=bool(re.search(r"\bEBE\b", first, re.I) and "4603" in first), first_page_2025_5=bool(re.search(r"2025\s*[/\-]\s*5\b", first)))
        else:
            if url.lower().endswith(".pdf"):
                result["parse_error"] = "expected PDF; server returned non-PDF content"
            parser = Links()
            parser.feed(body.decode("utf-8", errors="replace"))
            urls = {urljoin(url, h) for h in parser.hrefs}
            dates = DATE.findall(" ".join(parser.parts))
            result.update(links=len(urls), dates_visible=len(dates), first_dates=dates[:4], last_dates=dates[-4:], positive_link_count=sum("20255" in u.lower() or "2025-5" in u.lower() for u in urls))
    except Exception as exc:
        result["parse_error"] = f"{type(exc).__name__}: {exc}"
    return result

if __name__ == "__main__":
    print(json.dumps({"checked_at": datetime.now(timezone.utc).isoformat(), "scope": "Listed URLs only; no pagination, year filters, or exhaustive archive traversal.", "results": {name: audit(url) for name, url in ENDPOINTS.items()}}, ensure_ascii=False, indent=2))
