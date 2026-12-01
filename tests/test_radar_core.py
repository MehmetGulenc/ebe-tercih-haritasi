"""Çekirdeğe özgü testler (QA'nın on zorunlu senaryosu test_core_regression.py içindedir)."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scraper"))
import radar_scraper as rs  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW1 = "2026-11-29T20:00:00Z"
NOW2 = "2026-11-30T08:00:00Z"
NOW3 = "2026-11-30T09:00:00Z"

LIST_URL = "https://www.osym.gov.tr/SinavGrubu/Index/3"
YHGM_LIST = "https://yhgm.saglik.gov.tr/TR%2C10084/duyurular.html"
SOURCES = [
    {"id": "osym_kpss", "publisher": "ÖSYM", "url": LIST_URL, "parser": "osym_list", "critical": True},
    {"id": "yhgm_duyurular", "publisher": "Sağlık Bakanlığı YHGM", "url": YHGM_LIST, "parser": "saglik_list", "critical": True},
]


def osym_list(items):
    rows = "".join(
        f'<a class="duyuru-list-item" href="{u}" title="{t}"><div class="duyuru-list-date">'
        f'<span class="duyuru-list-day">{d}</span><span class="duyuru-list-my">{my}</span></div>'
        f'<span class="duyuru-list-title">{t}</span></a>' for t, u, d, my in items)
    return f"<html><body><div class='duyuru-list'>{rows}</div></body></html>".encode()


def yhgm_list(items):
    rows = "".join(f'<tr data-id="1"><th><a href="{u}" title="{t}">{t}</a></th></tr>' for t, u in items)
    return f"<html><body><table>{rows}</table></body></html>".encode()


def detail(title, body, date_text=None, pdf=None):
    att = f'<a href="{pdf}">TABLO-3 LİSANS</a>' if pdf else ""
    d = f'<div class="sayfa_tarih_bilgisi">{date_text}</div>' if date_text else ""
    return (f"<html><body><section class='pages_content'><h2>{title}</h2>{d}"
            f"<p>{body}</p>{att}</section></body></html>").encode()


class Fetcher:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        if url not in self.pages:
            raise rs.FetchError("HTTP 404")
        body, ctype = self.pages[url]
        return {"url": url, "content": body, "content_type": ctype}


P0_TITLE = "KPSS-2026/9: Sağlık Bakanlığının Sözleşmeli Pozisyonlarına Yerleştirme Yapmak İçin Tercih Kılavuzu ve Tablolar"
P0_URL = "https://www.osym.gov.tr/kpss20269-saglik-bakanliginin-sozlesmeli-pozisyonlarina-tercih-kilavuzu"
P0_URL2 = "https://yhgm.saglik.gov.tr/TR-200001/kpss-20269-tercih-kilavuzu.html"
P0_BODY = ("Adaylar tercihlerini 30 Kasım-7 Aralık 2026 tarihleri arasında yapabilecektir. "
           "Lisans tablosu: EBE 40 pozisyon, nitelik kodu 4603.")


def empty_pages():
    return {LIST_URL: (osym_list([]), "text/html"), YHGM_LIST: (yhgm_list([]), "text/html")}


def p0_pages(second_url=False):
    pages = {LIST_URL: (osym_list([(P0_TITLE, P0_URL, "29", "Kasım 2026")]), "text/html"),
             YHGM_LIST: (yhgm_list([(P0_TITLE, P0_URL2)] if second_url else []), "text/html"),
             P0_URL: (detail(P0_TITLE, P0_BODY), "text/html"),
             P0_URL2: (detail(P0_TITLE, P0_BODY, "29 Kasım 2026"), "text/html")}
    return pages


class CoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="radar-core-")
        self.sent = []
        patcher = patch.object(rs, "OFFICIAL_SOURCES", SOURCES)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.dir, True)

    def notifier(self, msg):
        self.sent.append(msg)
        return True

    def load(self, name):
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return json.load(f)

    def run_core(self, pages, now, notify=True):
        return rs.run(self.dir, fetcher=Fetcher(pages), now=now, discover=True, notify=notify, notifier=self.notifier)

    # --- tarih
    def test_dates_and_range(self):
        self.assertEqual(rs.parse_range(rs.fold("29 Eylül-06 Ekim 2025")), ("2025-09-29", "2025-10-06"))
        self.assertEqual(rs.parse_range(rs.fold("30 Kasım-7 Aralık 2026")), ("2026-11-30", "2026-12-07"))
        self.assertEqual(rs.parse_range(rs.fold("28 Aralık-4 Ocak 2027")), ("2026-12-28", "2027-01-04"))
        self.assertEqual(rs.first_date("2/9/2003 tarihli"), "2003-09-02")
        self.assertEqual(rs.fold("KPSS -2025 /5 SAĞLIK"), "kpss-2025/5 saglik")

    # --- bildirim akışı
    def test_baseline_then_p0_then_second_url_then_rerun(self):
        r1 = self.run_core(empty_pages(), NOW1)
        st = self.load(rs.STATE_FILE)
        self.assertTrue(st["initialized"])
        self.assertEqual(r1["deliveries_reserved"], 0)
        r2 = self.run_core(p0_pages(second_url=True), NOW2)
        self.assertEqual(r2["deliveries_reserved"], 1)
        self.assertEqual(len(self.sent), 1)
        feed = self.load(rs.FEED_FILE)
        p0 = [r for r in feed["live_items"] if r["priority"] == "P0"]
        self.assertEqual(len(p0), 1)
        self.assertEqual(p0[0]["midwife_positions"], 40)
        self.assertEqual(p0[0]["action_window"], {"start": "2026-11-30", "end": "2026-12-07"})
        self.assertEqual(set(p0[0]["urls"]), {P0_URL, P0_URL2})
        for f in rs.DATE_FIELDS:
            self.assertIn(f, p0[0])
        self.assertIsNone(p0[0]["repealed_at"])
        r3 = self.run_core(p0_pages(second_url=True), NOW3)
        self.assertEqual(r3["deliveries_reserved"], 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.load(rs.STATE_FILE)["deliveries"][0]["status"], "sent")

    def test_first_run_with_p0_is_silent_baseline(self):
        self.run_core(p0_pages(), NOW2)
        self.run_core(p0_pages(), NOW3)
        self.assertEqual(self.sent, [])

    def test_failed_scan_does_not_initialize_baseline(self):
        r = rs.run(self.dir, fetcher=Fetcher({}), now=NOW1, discover=True, notify=True, notifier=self.notifier)
        self.assertTrue(r["critical_failure"])
        self.assertFalse(self.load(rs.STATE_FILE)["initialized"])
        status = self.load(rs.STATUS_FILE)
        self.assertTrue(all(s["zero_reason"].startswith("kesif_hatasi") for s in status["sources"][:2]))

    def test_two_isolated_runs_with_legacy_data_send_nothing(self):
        d = tempfile.mkdtemp(prefix="radar-legacy-")
        self.addCleanup(shutil.rmtree, d, True)
        for fn in (rs.FEED_FILE, rs.ARCHIVE_FILE, rs.STATUS_FILE):
            src = os.path.join(ROOT, "data", rs.BACKUP_DIR, fn)
            if not os.path.exists(src):
                src = os.path.join(ROOT, "data", fn)
            shutil.copy(src, d)
        for now in (NOW1, NOW2):
            rs.run(d, fetcher=Fetcher(empty_pages()), now=now, discover=True, notify=True, notifier=self.notifier)
        self.assertEqual(self.sent, [])
        arch = json.load(open(os.path.join(d, rs.ARCHIVE_FILE), encoding="utf-8"))
        self.assertEqual(len(arch["migration_audit"]), len({a["legacy_id"] for a in arch["migration_audit"]}))
        recs = {r["id"]: r for r in arch["records"] + arch["rejected_records"] + json.load(open(os.path.join(d, rs.FEED_FILE), encoding="utf-8"))["items"]}
        for a in arch["migration_audit"]:
            r = recs[a["new_id"]]
            self.assertTrue(r["decision"])
            self.assertTrue(r["evidence"] or r["missing_evidence_reason"], a["legacy_id"])
            if not r.get("published_at"):
                self.assertFalse(r["notify_eligible"])

    def test_deliver_pending_protocol(self):
        self.run_core(empty_pages(), NOW1, notify=False)
        self.run_core(p0_pages(), NOW2, notify=False)
        st = self.load(rs.STATE_FILE)
        self.assertEqual([d["status"] for d in st["deliveries"]], ["pending"])

        def unavailable(_):
            raise rs.NotifierUnavailable("bildirim kanalı yapılandırılmamış")
        rs.run(self.dir, now=NOW3, notify=True, notifier=unavailable, deliver_only=True)
        d = self.load(rs.STATE_FILE)["deliveries"][0]
        self.assertEqual((d["status"], d["attempts"]), ("pending", 0))
        # önceki koşu gönderim sırasında öldüyse tekrar gönderilmez
        st = self.load(rs.STATE_FILE)
        st["deliveries"][0]["status"] = "sending"
        rs.write_json(os.path.join(self.dir, rs.STATE_FILE), st)
        rs.run(self.dir, now=NOW3, notify=True, notifier=self.notifier, deliver_only=True)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.load(rs.STATE_FILE)["deliveries"][0]["status"], "uncertain")

    def test_failed_delivery_retries_then_stops(self):
        self.run_core(empty_pages(), NOW1, notify=False)
        self.run_core(p0_pages(), NOW2, notify=False)
        calls = []

        def boom(_):
            calls.append(1)
            raise RuntimeError("telegram HTTP 500")
        for _ in range(5):
            rs.run(self.dir, now=NOW3, notify=True, notifier=boom, deliver_only=True)
        d = self.load(rs.STATE_FILE)["deliveries"][0]
        self.assertEqual((d["status"], d["attempts"], len(calls)), ("failed", rs.MAX_DELIVERY_ATTEMPTS, rs.MAX_DELIVERY_ATTEMPTS))

    def test_blocked_table_is_p1_unknown_without_notification(self):
        pdf = "https://dokuman.osym.gov.tr/pdfdokuman/2026/KPSS/TERCIH9/tablo3.pdf"
        body = "Adaylar tercihlerini 30 Kasım-7 Aralık 2026 tarihleri arasında yapabilecektir."
        pages = {LIST_URL: (osym_list([(P0_TITLE, P0_URL, "29", "Kasım 2026")]), "text/html"),
                 YHGM_LIST: (yhgm_list([]), "text/html"),
                 P0_URL: (detail(P0_TITLE, body, pdf=pdf), "text/html"),
                 pdf: (b"<html><title>Erisim Engellendi</title></html>", "text/html")}
        self.run_core(empty_pages(), NOW1)
        self.run_core(pages, NOW2)
        rec = self.load(rs.FEED_FILE)["live_items"][0]
        self.assertEqual((rec["priority"], rec["midwife_share"], rec["notify_eligible"]), ("P1", "unknown", False))
        st = self.load(rs.STATUS_FILE)["sources"][0]
        self.assertEqual(st["attachment"]["blocked"], 1)
        self.assertEqual(self.sent, [])

    def test_yhgm_lottery_without_midwife_is_p3(self):
        url = "https://yhgm.saglik.gov.tr/TR-121745/2026-yili-3-donem-ilk-defa-ve-yeniden-atama-kurasi.html"
        pdf = "https://dosyamerkez.saglik.gov.tr/Eklenti/56731/0/ilan-metnipdf.pdf"
        title = "2026 Yılı 3. Dönem İlk Defa ve Yeniden Atama Kurası"
        fake_pdf = b"%PDF-1.4 fake"
        pages = {LIST_URL: (osym_list([]), "text/html"), YHGM_LIST: (yhgm_list([(title, url)]), "text/html"),
                 url: (detail(title, "Kura ilan metni ektedir.", "26 Kasım 2026", pdf=pdf), "text/html"),
                 pdf: (fake_pdf, "application/pdf")}
        with patch.object(rs, "parse_pdf", side_effect=lambda c, *_: (_ for _ in ()).throw(ValueError("PDF bekleniyordu")) if not c.startswith(b"%PDF")
                          else ["2026 YILI 3. DÖNEM İLK DEFA VE YENİDEN ATAMA KURASI İLAN TABLOSU UNVAN: TABİP, DİŞ TABİBİ, ECZACI"]):
            self.run_core(pages, NOW2)
        arch = self.load(rs.ARCHIVE_FILE)
        rec = next(r for r in arch["rejected_records"] if "Kurası" in r["title"])
        self.assertEqual((rec["priority"], rec["reason"]), ("P3", "ebe_unvani_bulunmadi"))
        self.assertFalse(rec["first_appointment_eligible"])

    def test_repealed_regulation_uses_rg_reference(self):
        doc = {"url": "https://www.saglik.gov.tr/TR-10455/sozlesmeli-saglik-personeli-atama-ve-nakil-yonetmeligi.html",
               "title": "Sözleşmeli Sağlık Personeli Atama ve Nakil Yönetmeliği", "text": "", "blocks": [],
               "published_at": None, "publisher": "T.C. Sağlık Bakanlığı", "fetched": True}
        ctx = {"legal_references": rs.LEGAL_REFERENCE_SEED}
        facts, ev, _ = rs.classify(doc, ctx)
        pr = rs.prioritize(facts, date(2026, 11, 29), ctx)
        self.assertEqual(pr[:3], ("P3", "reject", "yururlukten_kaldirilmis"))
        self.assertEqual(facts["repealed_at"], "2015-02-11")
        self.assertEqual(ev[0]["locator"], "MADDE 7 (1)")
        self.assertIn("2/9/2003", ev[0]["quote"])

    def test_sidebar_hospital_news_is_not_bound_to_document(self):
        html = ("<html><body><section class='pages_content'><div class='col-xl-3'><div class='left_sidebar'><ul>"
                "<li><a href='/TR-1/x.html'>Trabzon Şehir Hastanesi Hizmete Açıldı 06 Kasım 2026</a></li></ul></div></div>"
                "<div id='div_print'><h2>Düzce ve Zonguldak’ta Yeni Yatırımlar Hizmete Açıldı</h2>"
                "<p>Düzce'de iki sağlık tesisi hizmete açıldı.</p></div></section></body></html>").encode()
        d = rs.parse_detail(html, "https://sygm.saglik.gov.tr/TR-121818/duzce.html")
        self.assertNotIn("Trabzon", d["text"])
        doc = {**d, "url": "https://sygm.saglik.gov.tr/TR-121818/duzce.html", "published_at": "2026-11-02",
               "publisher": "SYGM", "fetched": True}
        facts, _, _ = rs.classify(doc, {"legal_references": []})
        self.assertIsNone((facts.get("hospital") or {}).get("name"))

    def test_cli_usage_errors(self):
        with patch("sys.stderr"):
            self.assertEqual(rs.main(["--test-notify"]), 2)
            self.assertEqual(rs.main(["--deliver-pending"]), 2)
            self.assertEqual(rs.main(["--dry-run", "--notify"]), 2)
            self.assertEqual(rs.main(["--bogus"]), 2)

    def test_cli_no_discover_dry_run(self):
        with patch("sys.stdout"):
            code = rs.main(["--data-dir", self.dir, "--no-discover", "--dry-run", "--now", NOW1])
        self.assertEqual(code, 0)
        self.assertEqual(self.load(rs.FEED_FILE)["schema_version"], 2)


if __name__ == "__main__":
    unittest.main()
