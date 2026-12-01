import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scraper.atanalim_ebe import TABLE_HEADER, archive_url, parse_period, refresh


class AtanalimArchiveTest(unittest.TestCase):
    period = "2025/5"
    url = archive_url(period)

    def payload(self, count=2):
        return {
            "channel": "web",
            "items": [{
                "title": "KPSS-2025/5 · Lisans · EBE — Sağlık Bakanlığı atama puanları",
                "text": "\n".join([
                    f"İl {count}",
                    TABLE_HEADER,
                    "| --- | --- | --- | --- | --- |",
                    f"| [ADANA]({self.url}&city=ADANA) | 5 | 5 | 78.03278 | 2024 KPSS: 757–1.002 |",
                    f"| [DÜZCE]({self.url}&city=D%C3%9CZCE) | 1 | 1 | 71.07865 | — |",
                ]),
            }],
        }

    def test_preserves_exam_year_range_and_missing_estimate(self):
        result = parse_period(self.period, self.payload())
        self.assertEqual(result["cities"], {"ADANA": [2024, 757, 1002], "DÜZCE": None})

    def test_rejects_truncated_archive(self):
        with self.assertRaisesRegex(ValueError, "tablosu eksik"):
            parse_period(self.period, self.payload(count=3))

    def test_rejects_login_page_without_replacing_previous_data(self):
        sign_in_page = {"channel": "web", "items": [{"title": "Giriş Yap - Atanalım"}]}
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "archive.json"
            output.write_text('{"previous":true}', encoding="utf-8")
            with patch("scraper.atanalim_ebe.read_period", return_value=sign_in_page):
                with self.assertRaisesRegex(ValueError, "dönemi doğrulanamadı"):
                    refresh(output)
            self.assertEqual(output.read_text(encoding="utf-8"), '{"previous":true}')
