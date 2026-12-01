"""Refresh the public EBE institution archive and its published rank ranges."""

import json
import re
import ssl
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import Request, urlopen

import certifi
from bs4 import BeautifulSoup

from scraper.atanalim_ebe import ARCHIVE, PERIODS, RANK_RANGE

SOURCE = f"{ARCHIVE}/brans/ebe"
OUTPUT = Path("data/atanalim_ebe_institutions.json")
PAGING = re.compile(r"([\d.]+) kayıt\s*·\s*Sayfa (\d+) / (\d+)")
RECORD_LINK = re.compile(r"/saglik-bakanligi-atama-puanlari/kayit/([1-9]\d*)")


def archive_page(content, page_number):
    page = BeautifulSoup(content, "html.parser")
    heading = page.select_one("#results-title")
    paging = PAGING.fullmatch(heading.get_text(" ", strip=True)) if heading else None
    if not paging or int(paging[2]) != page_number:
        raise ValueError(f"Atanalım sayfası doğrulanamadı: {page_number}")
    rows = []
    for row in page.select("table.data-table tbody tr"):
        cells = {td.get("data-label"): td.get_text(" ", strip=True) for td in row.select("td")}
        period = cells.get("Dönem", "").removeprefix("KPSS-")
        link = row.select_one("a.record-title")
        record = RECORD_LINK.fullmatch(link.get("href", "")) if link else None
        if not record or cells.get("Branş / unvan") != "EBE" or cells.get("Öğrenim") != "Lisans":
            raise ValueError(f"EBE satırı doğrulanamadı: {page_number}")
        city = cells["İl"]
        if not city or not cells["Kurum"] or not re.fullmatch(r"[A-ZÇĞİÖŞÜÂÎÛ]+", city):
            raise ValueError(f"EBE kurum bilgisi doğrulanamadı: {page_number}")
        count = int(cells["Kontenjan"].replace(".", ""))
        base = cells["Taban puan"]
        upper = cells["Tavan puan"]
        if count < 0 or any(number != "—" and not re.fullmatch(r"\d{1,3}\.\d{5}", number) for number in (base, upper)):
            raise ValueError(f"EBE kurum puanı doğrulanamadı: {page_number}")
        estimate = cells["Tahmini kapanış sırası"]
        match = RANK_RANGE.fullmatch(estimate)
        if not match and estimate != "—":
            raise ValueError(f"EBE kapanış sırası doğrulanamadı: {page_number}")
        ranks = None
        if match:
            year, first, last = match.groups()
            ranks = [int(year), int(first.replace(".", "")), int((last or first).replace(".", ""))]
            if ranks[0] > int(period[:4]) or ranks[1] > ranks[2]:
                raise ValueError(f"EBE kapanış aralığı geçersiz: {page_number}")
        rows.append([int(record[1]), period, city, cells["Kurum"], count,
                     None if base == "—" else float(base), None if upper == "—" else float(upper), ranks])
    if not rows:
        raise ValueError(f"Atanalım sayfasında EBE satırı yok: {page_number}")
    return int(paging[1].replace(".", "")), int(paging[3]), rows


def fetch_page(page):
    url = SOURCE if page == 1 else f"{SOURCE}?page={page}"
    ctx = ssl.create_default_context(cafile=certifi.where())
    request = Request(url, headers={"User-Agent": "EbeRadar/1.0 public archive"})
    with urlopen(request, timeout=25, context=ctx) as response:
        if response.geturl().split("/")[2] not in ("atanalim.com", "www.atanalim.com"):
            raise ValueError("Atanalım arşivi başka bir alan adına yönlendirdi.")
        return archive_page(response.read(1_000_000), page)


def refresh():
    total, pages, rows = fetch_page(1)
    if not 1 <= pages <= 300:
        raise ValueError("Beklenmeyen EBE arşiv sayfa sayısı.")
    for page in range(2, pages + 1):
        time.sleep(0.45)
        page_total, page_count, batch = fetch_page(page)
        if (page_total, page_count) != (total, pages):
            raise ValueError("Atanalım arşivi tarama sırasında değişti.")
        rows.extend(batch)
        if page % 25 == 0:
            print(f"{page}/{pages} sayfa", flush=True)
    if len(rows) != total or len({row[0] for row in rows}) != total:
        raise ValueError("EBE arşivinde eksik veya tekrarlanan satır var.")
    if any(not re.fullmatch(r"20\d{2}/\d{1,2}", row[1]) for row in rows):
        raise ValueError("Beklenmeyen EBE atama dönemi.")
    if set(PERIODS) - {row[1] for row in rows}:
        raise ValueError("EBE arşivinde takip edilen dönem eksik.")
    data = {"schema_version": 1, "source_url": SOURCE, "branch": "EBE", "rows": rows}
    with NamedTemporaryFile(dir=OUTPUT.parent, mode="w", encoding="utf-8", delete=False) as temp:
        temporary_path = Path(temp.name)
        try:
            json.dump(data, temp, ensure_ascii=False, separators=(",", ":"))
            temp.write("\n")
            temp.close()
            temporary_path.replace(OUTPUT)
        finally:
            temporary_path.unlink(missing_ok=True)
    print(f"{total} EBE kurum kaydı", flush=True)


if __name__ == "__main__":
    refresh()
