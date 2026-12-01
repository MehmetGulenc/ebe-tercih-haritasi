"""Independent synthetic observations through the production merge function."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scraper'))
from hospital_evidence import load_registry, merge_observation, validate_registry

TODAY = '2026-11-29'

def evidence(path, when, quote):
    return {'url': 'https://sygm.saglik.gov.tr/' + path, 'publisher': 'Sağlık Bakanlığı',
            'doc_title': 'Sentetik resmî kanıt', 'doc_date': when,
            'locator': 'paragraf 1', 'quote': quote, 'doc_type': 'html'}

def observation(name, claim, value, kind, ev, **extra):
    return {'hospital_text': name, 'claim': claim, 'value': value, 'kind': kind,
            'evidence': ev, 'synthetic': True, **extra}

def project(name='Kavak Devlet Hastanesi', target='2026'):
    obs = observation(name, 'target_date', target, 'plan',
                      evidence('TR-100/plan.html', '2026-11-01', f'{name} {target} hedefi'),
                      hospital={'name': name, 'city': 'Kavak'})
    registry, changes = merge_observation({'hospitals': []}, [obs], today=TODAY)
    return registry, changes[0]

class HospitalProductionRegression(unittest.TestCase):
    def test_new_2027_plan_is_not_a_midwife_quota(self):
        registry, change = project(target='2027')
        self.assertEqual(change['type'], 'new_project')
        self.assertTrue(change['notify_eligible'])
        self.assertEqual(registry['hospitals'][0]['claims']['target_date']['value'], '2027')
        self.assertIsNone(registry['hospitals'][0]['claims']['midwife_quota']['value'])

    def test_new_project_merged_into_production_registry_validates(self):
        registry = load_registry(Path(__file__).resolve().parents[1] / 'data' / 'future_hospitals.json')
        name = 'Kavak Devlet Hastanesi'
        obs = observation(name, 'target_date', '2027', 'plan',
                          evidence('TR-800/yeni-proje.html', '2026-11-15', 'Kavak Devlet Hastanesi 2027 hedefi.'),
                          hospital={'name': name, 'city': 'Kavak'})
        updated, changes = merge_observation(registry, [obs], today=TODAY)
        self.assertEqual(changes[0]['type'], 'new_project')
        self.assertEqual(validate_registry(updated), [])

    def test_first_seen_routine_progress_does_not_notify(self):
        name = 'Çamlık Devlet Hastanesi'
        obs = observation(name, 'progress', 75, 'progress',
                          evidence('TR-700/insaat.html', '2026-11-01', 'Çamlık Devlet Hastanesi inşaatı yüzde 75 tamamlandı.'),
                          hospital={'name': name, 'city': 'Çamlık'})
        _, changes = merge_observation({'hospitals': []}, [obs], today=TODAY)
        self.assertFalse(changes[0]['notify_eligible'], 'Rutin inşaat ilerlemesi ilk keşifte bildirim üretmemeli')

    def test_old_plan_discovered_today_does_not_notify(self):
        name = 'Çamlık Devlet Hastanesi'
        obs = observation(name, 'target_date', '2020', 'plan',
                          evidence('TR-710/eski-plan.html', '2019-01-01', 'Çamlık Devlet Hastanesi 2020 hedefi.'),
                          hospital={'name': name, 'city': 'Çamlık'})
        _, changes = merge_observation({'hospitals': []}, [obs], today=TODAY)
        self.assertFalse(changes[0]['notify_eligible'])

    def test_old_withdrawal_discovered_today_does_not_notify(self):
        name = 'Çamlık Devlet Hastanesi'
        first = observation(name, 'target_date', '2020', 'plan',
                            evidence('TR-720/eski-plan.html', '2019-01-01', 'Çamlık Devlet Hastanesi 2020 hedefi.'),
                            hospital={'name': name, 'city': 'Çamlık'})
        registry, _ = merge_observation({'hospitals': []}, [first], today=TODAY)
        withdrawal = observation(name, 'target_date', None, 'target_revision',
                                 evidence('TR-721/eski-iptal.html', '2019-12-01', 'Çamlık Devlet Hastanesi hedefi iptal edildi.'))
        _, changes = merge_observation(registry, [withdrawal], today=TODAY)
        self.assertFalse(changes[0]['notify_eligible'], 'Yıllar önceki iptal yeni bildirim olmamalı')

    def test_current_explicit_withdrawal_notifies(self):
        registry, _ = project(target='2027')
        obs = observation('Kavak Devlet Hastanesi', 'target_date', None, 'target_revision',
                          evidence('TR-722/guncel-iptal.html', '2026-11-28', 'Kavak Devlet Hastanesi hedefi iptal edildi.'))
        _, changes = merge_observation(registry, [obs], today=TODAY)
        self.assertEqual(changes[0]['type'], 'target_revision')
        self.assertTrue(changes[0]['notify_eligible'])

    def test_target_revision_has_old_and_new_evidence(self):
        registry, _ = project()
        obs = observation('Kavak Devlet Hastanesi', 'target_date', '2027', 'target_revision',
                          evidence('TR-200/revizyon.html', '2026-11-20', 'Kavak Devlet Hastanesi hedefi 2027 olarak değişti.'))
        _, changes = merge_observation(registry, [obs], today=TODAY)
        change = changes[0]
        self.assertEqual(change['type'], 'target_revision')
        self.assertTrue(change['notify_eligible'])
        self.assertEqual(change['previous']['value'], '2026')
        self.assertEqual(change['new']['value'], '2027')
        self.assertNotEqual(change['previous']['evidence']['url'], change['new']['evidence']['url'])

    def test_old_construction_news_cannot_reverse_service(self):
        registry, _ = project()
        live = observation('Kavak Devlet Hastanesi', None, None, 'service_start',
                           evidence('TR-300/acildi.html', '2026-08-01', 'Hasta kabulü başladı.'), event_date='2026-08-01')
        registry, _ = merge_observation(registry, [live], today=TODAY)
        old = observation('Kavak Devlet Hastanesi', None, None, 'progress',
                          evidence('TR-400/insaat.html', '2025-01-01', 'İnşaat sürüyor.'), event_date='2025-01-01')
        registry, changes = merge_observation(registry, [old], today=TODAY)
        self.assertEqual(registry['hospitals'][0]['status'], 'in_service')
        self.assertEqual(changes[0]['type'], 'routine_progress')
        self.assertFalse(changes[0]['notify_eligible'])

    def test_denizli_state_hospital_is_not_city_hospital(self):
        registry, _ = project(name='Denizli Şehir Hastanesi')
        obs = observation('Denizli Devlet Hastanesi', None, None, 'service_start',
                          evidence('TR-126959/denizli-devlet-hastanesi-hizmete-acildi.html', '2026-11-06', 'Denizli Devlet Hastanesi hizmete açıldı.'))
        updated, changes = merge_observation(registry, [obs], today=TODAY)
        self.assertEqual(changes[0]['reason'], 'unmatched_project')
        self.assertEqual(updated['hospitals'][0]['status'], 'planned')
        self.assertFalse(changes[0]['notify_eligible'])

    def test_homepage_is_not_document_evidence(self):
        registry, _ = project()
        obs = observation('Kavak Devlet Hastanesi', 'beds', 250, None,
                          evidence('', '2026-11-01', '250 yatak'))
        _, changes = merge_observation(registry, [obs], today=TODAY)
        self.assertEqual((changes[0]['type'], changes[0]['reason']), ('rejected', 'homepage'))
        self.assertFalse(changes[0]['notify_eligible'])

    def test_hospital_plan_cannot_supply_quota(self):
        registry, _ = project()
        obs = observation('Kavak Devlet Hastanesi', 'midwife_quota', 12, None,
                          evidence('TR-500/yatirim.html', '2026-11-01', '12 ebe'), source_kind='plan_document')
        updated, changes = merge_observation(registry, [obs], today=TODAY)
        self.assertEqual(changes[0]['reason'], 'quota_not_from_placement_guide')
        self.assertIsNone(updated['hospitals'][0]['claims']['midwife_quota']['value'])

    def test_same_target_on_second_url_does_not_notify(self):
        registry, _ = project()
        obs = observation('Kavak Devlet Hastanesi', 'target_date', '2026', None,
                          evidence('TR-600/teyit.html', '2026-11-01', 'Kavak Devlet Hastanesi 2026 hedefi'))
        updated, changes = merge_observation(registry, [obs], today=TODAY)
        self.assertEqual(changes[0]['type'], 'duplicate')
        self.assertFalse(changes[0]['notify_eligible'])
        self.assertEqual(len(updated['hospitals'][0]['claims']['target_date']['evidence']), 2)

if __name__ == '__main__':
    unittest.main()
