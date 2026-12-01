"""Bağımsız uçtan uca regresyon: gerçek run() → dosyalar → bildirim kutusu."""
import contextlib
import io
import unittest
from unittest.mock import patch

from core_harness import BLOCK_PAGE, CASES, ROOT, Sandbox, World, case, core, doc, pdf_bytes

TABLE3 = pdf_bytes(['TABLO-3 LISANS MEZUNLARI\nSözleşmeli pozisyonlar unvan listesi\n'
                    '100000001 ANKARA EBE TAŞRA 25 4603\n100000002 İZMİR HEMŞİRE TAŞRA 90 4607',
                    '100000003 VAN EBE TAŞRA 15 4603'])
TABLE1 = pdf_bytes(['TABLO-1 ORTAÖĞRETİM MEZUNLARI\nSözleşmeli pozisyonlar unvan listesi\n100000009 VAN ŞOFÖR TAŞRA 3 2001'])
GUIDE_TITLE = 'KPSS-2026/9: Sağlık Bakanlığının Sözleşmeli Pozisyonlarına Yerleştirme İçin Tercih Kılavuzu ve Tablolar'
GUIDE_TEXT = 'Sağlık Bakanlığı tercih işlemleri 30 Kasım-7 Aralık 2026 tarihleri arasında alınacaktır.'


def guide(*attachments, slug='kpss20269-kilavuz', title=GUIDE_TITLE, text=GUIDE_TEXT):
    return doc(slug, title, '2026-11-29', text, 'osym_kilavuzlar', attachments)


class Base(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox()
        self.addCleanup(self.box.close)

    def one(self, d, **kw):
        self.box.run(World(d), **kw)
        return self.box.record(d)

    def assertClass(self, rec, priority, sends):
        self.assertEqual((rec['priority'], len(self.box.sent)), (priority, sends),
                         f"reason={rec['reason']} gönderim={[m['title'] for m in self.box.sent]}")


class TenMandatory(Base):
    def test_01_repealed_2003_regulation(self):
        rec = self.one(case('repealed_2003'))
        self.assertClass(rec, 'P3', 0)
        self.assertEqual((rec['legal_status'], rec['repealed_at'], rec['event_date']), ('repealed', '2015-02-11', None))
        self.assertTrue(rec['evidence'])

    def test_02_bursa_2019_service_is_archive(self):
        rec = self.one(case('bursa_2019', source='sygm'))
        self.assertClass(rec, 'P2', 0)

    def test_03_pregnancy_school_form(self):
        d = case('gebeschool')
        self.box.run(World(d))
        hits = [r for r in self.box.records() if d['url'] in r['urls']]
        self.assertTrue(all(r['priority'] == 'P3' for r in hits), hits)
        self.assertEqual(self.box.sent, [])
        self.assertEqual(self.box.read('radar_feed.json')['items'], [])

    def test_04_old_osym_guide(self):
        rec = self.one(case('old_guide', source='osym_kilavuzlar'))
        self.assertClass(rec, 'P2', 0)
        self.assertEqual(rec['published_at'], '2025-09-29')

    def test_05_new_midwife_quota(self):
        d = case('new_quota', source='osym_kilavuzlar')
        rec = self.one(d)
        self.assertClass(rec, 'P0', 1)
        self.assertEqual(rec['midwife_positions'], 40)
        self.assertEqual(rec['action_window'], {'start': '2026-11-30', 'end': '2026-12-07'})
        self.box.run(World(d))
        self.assertEqual(len(self.box.sent), 1, 'tekrar koşu ikinci kez gönderdi')

    def test_06_general_hiring_unknown_midwife_share(self):
        d = case('general_hiring', source='saglik')
        rec = self.one(d)
        self.assertClass(rec, 'P1', 1)
        self.assertIsNone(rec['midwife_positions'])
        self.assertEqual(rec['midwife_share'], 'unknown')
        self.assertIn('bilinmiyor', rec['summary'] + rec['candidate_effect'])
        self.box.run(World(d))
        self.assertEqual(len(self.box.sent), 1)

    def test_07_new_2027_hospital_plan(self):
        d = doc('bayburt-plan', 'Bayburt Devlet Hastanesi 2027 yılı yatırım planı', '2026-11-29',
                'Bayburt Devlet Hastanesinin 2027 yılında tamamlanması planlanmaktadır. Ebe kontenjanı açıklanmamıştır.', 'sygm')
        rec = self.one(d)
        self.assertClass(rec, 'P1', 1)
        self.assertEqual((rec['target_date'], rec['midwife_positions'], rec['midwife_share']), ('2027', None, 'unknown'))
        self.box.run(World(d))
        self.assertEqual(len(self.box.sent), 1)

    def test_07b_plan_without_province_in_name_still_listed(self):
        rec = self.one(case('hospital_plan', source='sygm'))
        self.assertEqual((rec['priority'], rec['midwife_positions']), ('P1', None))

    def test_08_significant_target_revision(self):
        plan = doc('bayburt-2026', 'Bayburt Devlet Hastanesi 2026 yılı yatırım planı', '2026-11-01',
                   'Bayburt Devlet Hastanesinin 2026 yılında tamamlanması planlanmaktadır.', 'sygm')
        self.box.run(World(plan))
        before = len(self.box.sent)
        rev = doc('bayburt-revizyon', 'Bayburt Devlet Hastanesi hedef tarihi güncellendi', '2026-11-29',
                  'Daha önce 2026 olarak açıklanan Bayburt Devlet Hastanesi tamamlanma hedefi 2027 olarak güncellendi.', 'sygm')
        self.box.run(World(plan, rev))
        rec = self.box.record(rev)
        self.assertEqual((rec['priority'], len(self.box.sent) - before), ('P1', 1), rec['reason'])
        self.assertIn('2026', rec['change'])
        self.assertIn('2027', rec['change'])
        self.box.run(World(plan, rev))
        self.assertEqual(len(self.box.sent) - before, 1)

    def test_09_undated_record_is_not_stamped_today(self):
        d = case('undated')
        rec = self.one(d)
        self.assertClass(rec, 'P2', 0)
        for key in ('published_at', 'event_date', 'effective_date', 'repealed_at', 'target_date'):
            self.assertIsNone(rec[key], key)

    def test_10_same_event_on_second_url(self):
        first = case('new_quota', slug='ilk-adres', source='osym_kilavuzlar')
        second = case('duplicate', slug='ikinci-adres', source='yhgm_duyurular')
        self.box.run(World(first))
        self.box.run(World(first, second))
        a, b = self.box.record(first), self.box.record(second)
        self.assertEqual(a['id'], b['id'])
        self.assertEqual(len(self.box.sent), 1, [m['title'] for m in self.box.sent])


class PdfHomepageRegressionGuards(Base):
    def test_pdf_table_gives_page_evidence_and_quota(self):
        d = guide(('tablo3.pdf', 'TABLO-3 Lisans', TABLE3))
        rec = self.one(d)
        self.assertClass(rec, 'P0', 1)
        self.assertEqual(rec['midwife_positions'], 40)
        pdf = [e for e in rec['evidence'] if e['doc_type'] == 'pdf']
        self.assertTrue(pdf and pdf[0]['url'].endswith('tablo3.pdf') and 's. 1' in pdf[0]['locator'], rec['evidence'])
        self.assertIn('4603', pdf[0]['quote'])

    def test_blocked_pdf_is_unknown_not_zero(self):
        d = guide(('tablo3.pdf', 'TABLO-3 Lisans', BLOCK_PAGE))
        rec = self.one(d)
        self.assertClass(rec, 'P1', 0)  # lider kararı: engellenen ek bildirim üretmez
        self.assertIsNone(rec['midwife_positions'])
        status = {s['id']: s for s in self.box.read('source_status.json')['sources']}['osym_kilavuzlar']
        self.assertEqual((status['attachment']['blocked'], status['attachment']['failed'], status['parse']['failed']), (1, 0, 0))

    def test_blocked_lisans_table_plus_readable_other_table_is_not_rejected(self):
        d = guide(('tablo3.pdf', 'TABLO-3 Lisans', BLOCK_PAGE), ('tablo1.pdf', 'TABLO-1 Ortaöğretim', TABLE1))
        rec = self.one(d)
        self.assertClass(rec, 'P1', 0)

    def test_http_error_on_attachment_is_separated_from_block(self):
        d = guide(('tablo3.pdf', 'TABLO-3 Lisans', core.FetchError('HTTP 503')))
        rec = self.one(d)
        self.assertEqual(rec['priority'], 'P1')
        status = {s['id']: s for s in self.box.read('source_status.json')['sources']}['osym_kilavuzlar']
        self.assertEqual((status['attachment']['failed'], status['attachment']['blocked']), (1, 0))

    def test_blocked_then_readable_table_notifies_p0_once(self):
        text = 'Sağlık Bakanlığı sözleşmeli pozisyonları tercih kılavuzu yayımlanmıştır.'
        self.box.run(World(guide(('tablo3.pdf', 'TABLO-3 Lisans', BLOCK_PAGE), text=text)))
        self.box.run(World(guide(('tablo3.pdf', 'TABLO-3 Lisans', TABLE3), text=text)))
        self.assertEqual([m['priority'] for m in self.box.sent], ['P0'], 'doğrulanınca P0 tek kez bildirilmeli')

    def test_title_containing_il_icin_is_not_a_transfer(self):
        d = guide(slug='81-il', title='KPSS-2026/9: 81 İl İçin Sağlık Bakanlığı Sözleşmeli Tercih Kılavuzu')
        rec = self.one(d)
        self.assertNotEqual(rec['priority'], 'P3', rec['reason'])

    def test_shared_ebe_nurse_total_is_not_midwife_quota(self):
        d = doc('ortak-toplam', 'Sağlık Bakanlığı personel alımı açıklaması', '2026-11-29',
                'Sağlık Bakanlığı ebe ve hemşire için 5000 kadro açacak; 12000 sözleşmeli sağlık personeli alınacaktır.', 'saglik')
        rec = self.one(d)
        self.assertIsNone(rec['midwife_positions'], 'ebe+hemşire ortak sayısı ebe kontenjanı yapıldı')

    def test_homepage_is_never_evidence(self):
        d = case('new_quota', source='saglik')
        d['url'] = 'https://www.saglik.gov.tr/'
        pf, evidence, _ = core.classify({**d, 'blocks': [d['text']], 'published_at': d['date'], 'fetched': True}, {})
        self.assertEqual((pf['noise_reason'], evidence), ('ana_sayfa_belge_degil', []))

    def test_old_construction_news_does_not_regress_service(self):
        live = doc('bayburt-hizmet', 'Bayburt Devlet Hastanesi hizmete girdi', '2026-11-20',
                   'Bayburt Devlet Hastanesi hasta kabulüne 20 Kasım 2026 tarihinde başladı.', 'sygm')
        seed = doc('bayburt-ilk', 'Bayburt Devlet Hastanesi 2026 yılı yatırım planı', '2026-10-01',
                   'Bayburt Devlet Hastanesinin 2026 yılında tamamlanması planlanmaktadır.', 'sygm')
        old = doc('bayburt-insaat', 'Bayburt Devlet Hastanesi inşaatı sürüyor', '2025-01-10',
                  'Bayburt Devlet Hastanesi inşaatı devam ediyor, yüzde 40 tamamlandı.', 'sygm')
        self.box.run(World(seed))
        self.box.run(World(seed, live))
        sends = len(self.box.sent)
        status = lambda: next(h for h in self.box.read('future_hospitals.json')['hospitals'] if 'Bayburt' in h['name'])['status']
        self.assertEqual(status(), 'in_service')
        self.box.run(World(seed, live, old))
        self.assertEqual((status(), len(self.box.sent)), ('in_service', sends))
        self.assertEqual(self.box.record(old)['priority'], 'P3')


class BlockedPagesAndArchiveDepth(Base):
    PDF_URL = 'https://dokuman.osym.gov.tr/pdfdokuman/2026/KPSS/TERCIH9/tablo3_sbpd.pdf'

    def test_pdf_url_returning_block_page_is_blocked_not_accepted(self):
        d = doc('x', GUIDE_TITLE, '2026-11-29', GUIDE_TEXT, 'osym_kilavuzlar')
        d['url'] = self.PDF_URL
        world = World(d)
        world.pages[self.PDF_URL] = (BLOCK_PAGE, 'text/html')
        self.box.run(world)
        self.assertEqual(self.box.sent, [])
        self.assertEqual(self.box.read('radar_feed.json')['items'], [], 'engel sayfası canlı akışa kabul edildi')
        self.assertFalse(any(r.get('verified') for r in self.box.records()))
        status = {s['id']: s for s in self.box.read('source_status.json')['sources']}['osym_kilavuzlar']
        blocked = status['attachment']['blocked'] + status['detail'].get('blocked', 0)
        self.assertEqual(blocked, 1, status)

    def test_detail_block_page_is_blocked_not_accepted(self):
        d = guide(slug='kpss20269-engelli')
        world = World(d)
        world.pages[d['url']] = (BLOCK_PAGE, 'text/html')
        self.box.run(world)
        self.assertEqual(self.box.sent, [])
        self.assertEqual(self.box.read('radar_feed.json')['items'], [], 'engel sayfası canlı akışa kabul edildi')
        status = {s['id']: s for s in self.box.read('source_status.json')['sources']}['osym_kilavuzlar']
        blocked = status['attachment']['blocked'] + status['detail'].get('blocked', 0)
        self.assertEqual(blocked, 1, status)

    def test_osym_kpss_announcement_and_guide_menus_are_scanned(self):
        world = World()
        self.box.run(world)
        for menu in ('/SinavGrubu/Menu/335', '/SinavGrubu/Menu/338'):
            self.assertTrue(any(u.endswith(menu) for u in world.calls), f'{menu} taranmıyor')

    def test_yhgm_second_archive_page_is_scanned(self):
        first_url = core.OFFICIAL_SOURCES and next(s['url'] for s in core.OFFICIAL_SOURCES if s['id'] == 'yhgm_duyurular')
        old = doc('TR-114017/kpss-20255-duyuru.html', 'KPSS-2025/5 Sağlık Bakanlığı Sözleşmeli Personel Alımı Hakkında Duyuru',
                  '2025-11-20', 'KPSS-2025/5 sözleşmeli personel alımı hakkında duyuru. Ebe unvanı dahildir.')
        world = World(old)
        listing = world.pages[first_url][0]
        pager = b'<a href="http://yhgm.saglik.gov.tr/TR,10084/duyurular.html?Sayfa=2">2</a>'
        world.pages[first_url] = (b'<html><body>' + pager + b'</body></html>', 'text/html')
        for base in ('https://yhgm.saglik.gov.tr/TR,10084/duyurular.html', first_url):
            world.pages[base + '?Sayfa=2'] = (listing, 'text/html')
        self.box.run(world)
        self.assertTrue(any('Sayfa=2' in u for u in world.calls), 'YHGM yalnız ilk sayfa taranıyor')
        self.assertEqual(self.box.record(old)['priority'], 'P2')
        self.assertEqual(self.box.sent, [])


class RepeatDeliveryAndState(Base):
    def test_first_scan_is_silent_baseline(self):
        box = Sandbox(baseline=False)
        self.addCleanup(box.close)
        box.run(World(guide()))
        self.assertEqual(box.sent, [])
        box.run(World(guide()))
        self.assertEqual(box.sent, [])

    def test_repeat_run_keeps_identity_and_change_history(self):
        d = guide(('tablo3.pdf', 'TABLO-3 Lisans', TABLE3))
        first = self.one(d)
        self.box.run(World(d), now='2026-11-30T12:00:00Z')
        again = self.box.record(d)
        self.assertEqual((again['id'], again['first_seen_at']), (first['id'], first['first_seen_at']))
        self.assertEqual(again['last_changed_at'], first['last_changed_at'], 'değişmeyen kayıtta last_changed_at kayboldu')
        self.assertEqual(len(self.box.sent), 1)

    def test_failed_delivery_retries_at_most_three_times(self):
        attempts = []

        def fail(message):
            attempts.append(message)
            raise RuntimeError('ntfy HTTP 500')

        for _ in range(5):
            self.box.run(World(guide()), notifier=fail)
        self.assertEqual(len(attempts), 3)

    def test_crash_during_send_is_not_resent(self):
        def crash(message):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.box.run(World(guide()), notifier=crash)
        self.box.run(World(guide()))
        self.assertEqual(self.box.sent, [])
        self.assertEqual(self.box.read('notification_state.json')['deliveries'][0]['status'], 'uncertain')

    def test_expired_window_moves_to_archive_without_send(self):
        d = guide(('tablo3.pdf', 'TABLO-3 Lisans', TABLE3))
        self.one(d)
        self.box.run(World(d), now='2027-01-15T12:00:00Z')
        self.assertEqual((self.box.record(d)['priority'], len(self.box.sent)), ('P2', 1))

    def test_all_critical_sources_down_is_failure_not_empty_success(self):
        critical = [s['id'] for s in core.OFFICIAL_SOURCES if s['critical']]
        report = self.box.run(World(broken=critical))
        self.assertTrue(report['critical_failure'])
        status = {s['id']: s for s in self.box.read('source_status.json')['sources']}
        for sid in critical:
            self.assertTrue(status[sid]['zero_reason'].startswith('kesif_hatasi'), status[sid]['zero_reason'])

    def test_remote_documents_never_come_from_non_gov_or_http(self):
        for url in ('http://www.osym.gov.tr/x', 'https://osym.gov.tr.evil.example/x', 'https://evil.example/x.gov.tr'):
            with self.assertRaises(core.FetchError):
                core.default_fetcher(url)


class ExistingDataMigration(unittest.TestCase):
    """Depodaki gerçek akış/arşiv, geçici kopyada ağsız yeniden işlenir."""

    def setUp(self):
        self.box = Sandbox(baseline=False)
        self.addCleanup(self.box.close)
        for name in ('radar_feed.json', 'official_archive.json', 'source_status.json'):
            source = ROOT / 'data/legacy_backup' / name
            if not source.exists():
                source = ROOT / 'data' / name
            (self.box.dir / name).write_bytes(source.read_bytes())

    def test_offline_migration_is_idempotent_and_silent(self):
        self.box.run(None, discover=False)
        first = {r['id']: r['priority'] for r in self.box.records()}
        audit = self.box.read('official_archive.json')['migration_audit']
        self.box.run(None, discover=False)
        self.assertEqual(first, {r['id']: r['priority'] for r in self.box.records()})
        self.assertEqual(len(self.box.read('official_archive.json')['migration_audit']), len(audit))
        self.assertEqual(self.box.sent, [])
        live = self.box.read('radar_feed.json')['items']
        self.assertTrue(all(r['priority'] in ('P0', 'P1') and not r['notify_eligible'] or r['verified'] for r in live))
        for r in self.box.records():
            if '2003' in r['title'] or 'Gebe Okulu' in r['title']:
                self.assertEqual(r['priority'], 'P3', r['title'])
            if 'Bursa Şehir' in r['title']:
                self.assertIn(r['priority'], ('P2', 'P3'), r['title'])


class CliSafety(unittest.TestCase):
    def main(self, *argv):
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            return core.main(list(argv))

    def test_send_modes_require_explicit_notify(self):
        with patch.object(core, 'default_notifier') as sender:
            for argv in (['--test-notify'], ['--deliver-pending'], ['--dry-run', '--notify']):
                self.assertEqual(self.main(*argv), 2, argv)
            sender.assert_not_called()


if __name__ == '__main__':
    unittest.main()
