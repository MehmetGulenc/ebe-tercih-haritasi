import unittest

from scraper.ebe_source_check import HEADERS, match_codes, parse_sagliksen


class EbeSourceCheckTest(unittest.TestCase):
    archive = [
        [42, "2025/5", "ANKARA", "T.C. SAĞLIK BAKANLIĞI ÖRNEK HASTANESİ / ANKARA / TAŞRA",
         3, 78.12345, 81.0, None],
    ]
    row = [
        "1", "2025", "EBE", "ÖRNEK HASTANESİ", "ANKARA", "3", "1",
        "78.123450", "81.000000", "Lisans", "305010108",
    ]

    def test_matches_complete_markdown_and_tsv_rows(self):
        for delimiter in ("|", "\t"):
            with self.subTest(delimiter=delimiter):
                lines = [delimiter.join(cols) for cols in (HEADERS, self.row)]
                if delimiter == "|":
                    lines = [f"|{line}|" for line in lines]
                parsed = parse_sagliksen("\n".join(lines), 2025)
                self.assertEqual(match_codes(self.archive, parsed), {"42": ["305010108", 1]})

    def test_skips_ambiguous_match_and_different_score(self):
        text = "\n".join("\t".join(cols) for cols in (HEADERS, self.row))
        parsed = parse_sagliksen(text, 2025)
        other_period = [43, "2025/4", *self.archive[0][2:]]
        other_score = self.archive[0].copy()
        other_score[5] = 78.123
        self.assertEqual(match_codes([*self.archive, other_period], parsed), {})
        self.assertEqual(match_codes([other_score], parsed), {})

    def test_rejects_invalid_vacancy_count(self):
        row = self.row.copy()
        row[6] = "4"
        text = "\n".join("\t".join(cols) for cols in (HEADERS, row))
        with self.assertRaisesRegex(ValueError, "kontenjanı doğrulanamadı"):
            parse_sagliksen(text, 2025)
