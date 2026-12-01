"""Read public union archives with Agent Reach and reconcile them to existing EBE records."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile
import unicodedata
from urllib.parse import urlencode

SAGLIKSEN = "https://tercihrobotu.sagliksen.org.tr/"
ULUSAL = "https://www.ulusalsendika.org/tercih-robotu/puanlar/ebe"
PERIODS = ("2025/5", "2025/4")
BASE = Path("data/atanalim_ebe_institutions.json")
OUTPUT = Path("data/ebe_source_check.json")
HEADERS = ["#", "Yıl", "Unvan", "Kurum", "Şehir", "Kontenjan", "Boş", "En Küçük", "En Büyük", "Mezuniyet", "Kod"]
EMPTY = {"", "—", "–", "-", "— Veri yok", "Veri yok"}


def sagliksen_url(year):
    return SAGLIKSEN + "?" + urlencode(
        {"yil": year, "unvan": "EBE", "mezuniyet": "Lisans", "min": "", "max": "", "listele": "1"}
    )


def read_page(url, title):
    result = subprocess.run(
        ["agent-reach", "read", url, "--timeout", "30"], text=True, capture_output=True, timeout=45
    )
    payload = json.loads(result.stdout)
    if result.returncode or payload.get("ok") is not True:
        raise ValueError(f"Agent Reach okuma hatası: {(payload.get('error') or {}).get('code', 'bilinmiyor')}")
    items = payload.get("items", [])
    if len(items) != 1 or items[0].get("title") != title:
        raise ValueError(f"Sayfa başlığı doğrulanamadı: {title}")
    return items[0]["text"]


def name_key(value):
    value = unicodedata.normalize("NFD", value).lower().replace("ı", "i")
    value = "".join(char for char in value if unicodedata.category(char) != "Mn")
    value = re.sub(r"\s*/\s*[a-z .-]+\s*/\s*(?:sb[- ]*)?(?:tasra|merkez)\s*$", "", value)
    value = re.sub(r"^(?:t\s*\.\s*c\s*\.\s*)?saglik bakanligi\s+", "", value)
    return re.sub(r"[^a-z0-9]", "", value)


def score(value):
    if value is None or str(value).strip() in EMPTY:
        return None
    try:
        result = Decimal(str(value).strip().replace(",", "."))
    except InvalidOperation as error:
        raise ValueError(f"Geçersiz puan alanı: {value}") from error
    if not result.is_finite() or not 0 <= result <= 100:
        raise ValueError("Puan aralık dışında")
    return result


def record_key(year, city, name, slots, low, high):
    return (str(year), name_key(city), name_key(name), int(slots), score(low), score(high))


def cells(line):
    line = line.strip()
    if line.startswith("|") and line.endswith("|"):
        return [column.strip() for column in line[1:-1].split("|")]
    return [column.strip() for column in line.split("\t")]


def parse_sagliksen(text, year):
    body = iter(text.splitlines())
    if not any(cells(line) == HEADERS for line in body):
        raise ValueError(f"Sağlık-Sen EBE tablosu bulunamadı: {year}")
    rows = []
    seen = set()
    for line in body:
        row = cells(line)
        if not row[0].isdigit():
            continue
        if len(row) != len(HEADERS) or int(row[0]) != len(rows) + 1:
            raise ValueError(f"Sağlık-Sen satır sırası veya biçimi değişti: {year}")
        _, row_year, branch, name, city, slots, empty, low, high, education, code = row
        if row_year != str(year) or branch != "EBE" or education != "Lisans" or not re.fullmatch(r"\d{9}", code) or code in seen:
            raise ValueError(f"Sağlık-Sen kurum kaydı doğrulanamadı: {year}")
        if not 0 <= int(empty) <= int(slots) or not name or not city:
            raise ValueError(f"Sağlık-Sen kontenjanı doğrulanamadı: {year}")
        seen.add(code)
        key = record_key(year, city, name, slots, low, high)
        rows.append((key, [code, int(empty)]))
    if not rows:
        raise ValueError(f"Sağlık-Sen sonuç satırı yok: {year}")
    return rows


def verify_ulusalsen(text, archive_rows):
    header = ["İl", *(f"KPSS-{period}" for period in PERIODS)]
    body = iter(text.splitlines())
    if not any(cells(line) == header for line in body):
        raise ValueError("Ulusal Sağlık-Sen tablosunun dönemleri doğrulanamadı")
    scores = defaultdict(list)
    cities = {}
    for _, period, city, _, _, low, high, _ in archive_rows:
        cities[name_key(city)] = city
        if period in PERIODS and score(low) is not None and score(high) is not None:
            scores[name_key(city), period].append((score(low), score(high)))
    verified = defaultdict(list)
    seen = set()
    for line in body:
        row = cells(line)
        match = re.fullmatch(r"\[([^]]+)\]\(https://www\.ulusalsendika\.org/[^)]+\)", row[0])
        if not match:
            continue
        city = name_key(match[1])
        if len(row) != 5 or city in seen or city not in cities:
            raise ValueError("Ulusal Sağlık-Sen il satırı doğrulanamadı")
        seen.add(city)
        for i, period in enumerate(PERIODS):
            actual = tuple(score(value) for value in row[1 + 2 * i:3 + 2 * i])
            source_rows = scores[city, period]
            if source_rows and actual == (min(pair[0] for pair in source_rows), max(pair[1] for pair in source_rows)):
                verified[cities[city]].append(period)
    if len(seen) != 81:
        raise ValueError("Ulusal Sağlık-Sen il tablosu eksik")
    return dict(sorted(verified.items()))


def match_codes(archive_rows, fetched_rows):
    archive = defaultdict(list)
    external = defaultdict(list)
    for record_id, period, city, name, slots, low, high, _ in archive_rows:
        archive[record_key(period.split("/")[0], city, name, slots, low, high)].append(record_id)
    for key, details in fetched_rows:
        external[key].append(details)
    return {
        str(ids[0]): external[key][0]
        for key, ids in archive.items()
        if len(ids) == 1 and len(external.get(key, [])) == 1
    }


def refresh():
    archive = json.loads(BASE.read_text(encoding="utf-8"))
    if archive.get("branch") != "EBE":
        raise ValueError("Atanalım EBE arşivi gerekli")
    archive_rows = archive["rows"]
    year = 2025
    comparable = [row for row in archive_rows if row[1] in PERIODS]
    fetched = parse_sagliksen(read_page(sagliksen_url(year), "Sağlık-Sen Tercih Robotu"), year)
    verified = verify_ulusalsen(read_page(ULUSAL, "EBE puanları | Ulusal Sağlık-Sen"), archive_rows)
    matched = match_codes(comparable, fetched)
    if len(matched) < len(comparable) * 0.95 or not verified:
        raise ValueError("Beklenmeyen sayıda kaynak eşleşmesi")
    data = {"schema_version": 1, "branch": "EBE", "sagliksen": SAGLIKSEN, "ulusal": ULUSAL,
            "records": matched, "verified_provinces": verified}
    with NamedTemporaryFile(dir=OUTPUT.parent, mode="w", encoding="utf-8", delete=False) as temp:
        temporary = Path(temp.name)
        try:
            json.dump(data, temp, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            temp.write("\n")
            temp.close()
            temporary.replace(OUTPUT)
        finally:
            temporary.unlink(missing_ok=True)
    print(f"Eşleşen kurum: {len(matched)} / {len(comparable)}; doğrulanan il-dönem: {sum(map(len, verified.values()))}")


if __name__ == "__main__":
    refresh()
