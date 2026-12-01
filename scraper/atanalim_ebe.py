"""Refresh the public Atanalım EBE closing-rank ranges with Agent Reach."""

import argparse
import json
import re
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urlencode, urlsplit

ARCHIVE = "https://atanalim.com/saglik-bakanligi-atama-puanlari"
PERIODS = ("2025/5", "2025/4", "2024/5", "2023/5", "2022/11", "2022/5", "2021/10", "2020/14")
TABLE_HEADER = "| İl | Kurum | Kontenjan | İl taban puanı | Tahmini kapanış sırası |"
CITY_LINK = re.compile(r"\[([A-ZÇĞİÖŞÜÂÎÛ .-]+)\]\((https://[^ )]+)\)")
RANK = r"(?:[1-9]\d{0,2}(?:\.\d{3})+|[1-9]\d*)"
RANK_RANGE = re.compile(rf"(\d{{4}}) KPSS:\s*({RANK})(?:\s*[–-]\s*({RANK}))?")


def archive_url(period):
    return f"{ARCHIVE}?{urlencode({'period': f'KPSS-{period}', 'education_level': 'lisans', 'title': 'EBE'})}"


def read_period(period):
    result = subprocess.run(
        ["agent-reach", "read", archive_url(period), "--timeout", "30"],
        capture_output=True, text=True, timeout=45,
    )
    payload = json.loads(result.stdout)
    if result.returncode or payload.get("ok") is not True:
        error = payload.get("error") or {}
        raise ValueError(f"{period}: Agent Reach {error.get('code', 'okuma hatası')}")
    return payload


def parse_period(period, payload):
    items = payload.get("items", [])
    if payload.get("channel") != "web" or len(items) != 1:
        raise ValueError(f"{period}: EBE arşiv sayfası bekleniyordu")
    item = items[0]
    title = f"KPSS-{period} · Lisans · EBE —"
    if not (item.get("title") or "").startswith(title):
        raise ValueError(f"{period}: EBE dönemi doğrulanamadı")

    before, header, after = item["text"].partition(TABLE_HEADER)
    count = re.search(r"^İl\s+(\d+)[ \t]*$", before, re.MULTILINE)
    if not header or not count:
        raise ValueError(f"{period}: İl özeti bulunamadı")

    cities = {}
    query = parse_qs(urlsplit(archive_url(period)).query)
    for line in after.strip().splitlines()[1:]:
        if not line.startswith("|"):
            break
        columns = [column.strip() for column in line.strip().strip("|").split("|")]
        if len(columns) != 5:
            raise ValueError(f"{period}: Beklenmeyen il satırı")
        city_link = CITY_LINK.fullmatch(columns[0])
        if not city_link:
            raise ValueError(f"{period}: İl bağlantısı bulunamadı")
        city, link = city_link.groups()
        url = urlsplit(link)
        if city in cities or url.netloc not in ("atanalim.com", "www.atanalim.com") or (
            url.path != urlsplit(ARCHIVE).path or parse_qs(url.query) != {**query, "city": [city]}
        ):
            raise ValueError(f"{period}: Geçersiz il bağlantısı ({city})")
        value = columns[-1]
        if value in ("—", "–", "-"):
            cities[city] = None
            continue
        match = RANK_RANGE.fullmatch(value)
        if not match:
            raise ValueError(f"{period}: Beklenmeyen kapanış sırası ({city})")
        exam_year, first, last = match.groups()
        low, high = (int(rank.replace(".", "")) for rank in (first, last or first))
        if low > high or not 2000 <= int(exam_year) <= int(period[:4]):
            raise ValueError(f"{period}: Geçersiz kapanış aralığı ({city})")
        cities[city] = [int(exam_year), low, high]

    if not 0 < len(cities) == int(count[1]) <= 81:
        raise ValueError(f"{period}: İl tablosu eksik veya sayıyla uyuşmuyor")
    return {"source_url": archive_url(period), "cities": dict(sorted(cities.items()))}


def refresh(output):
    periods = {}
    for period in PERIODS:
        periods[period] = parse_period(period, read_period(period))
        print(f"{period}: {len(periods[period]['cities'])} il")
    data = {"schema_version": 1, "branch": "EBE", "periods": periods}
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    with NamedTemporaryFile(dir=output.parent, mode="w", encoding="utf-8", delete=False) as temp:
        temporary_path = Path(temp.name)
        try:
            temp.write(encoded)
            temp.close()
            temporary_path.replace(output)
        finally:
            temporary_path.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/atanalim_ebe_history.json"))
    refresh(parser.parse_args().output)
