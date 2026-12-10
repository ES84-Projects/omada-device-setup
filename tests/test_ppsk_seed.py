from copy import deepcopy
import json
import unittest
from unittest.mock import Mock, patch

from omada_api import OmadaApiError, OmadaTransportError
from ppsk_bootstrap import PROFILE, apartment_label
from ppsk_seed import prepare, apply, sources, normalize
import test_ppsk_bootstrap as bootstrap_tests
from test_wireless_management import Clock
from wireless_management import WirelessRejected


SITE = {'siteId':'site','name':'Bayswater'}


class FakeSeed:
    omadac_id = 'controller'

    def __init__(self):
        self.detail = {'id':'profile','profileName':PROFILE,'type':0,'resource':0,'ssid':['BW_Roaming'],
                       'rateLimit':{'rateLimitId':'no-limit','downLimitEnable':False,'upLimitEnable':False},'expiration':{'type':0},
                       'ppsk':[{'name':'4140_APT-101','vlan':1042,'psk':'owner-created-test-key','mac':''}]}
        self.writes = []
        self.after_write = None

    def ppsk_profiles(self,site):
        return [{'id':'profile','profileName':PROFILE,'ssid':['BW_Roaming']}]

    def ppsk_profile(self,site,profile):
        return deepcopy(self.detail)

    def _write(self,method,path,payload):
        self.writes.append((method,path,deepcopy(payload)))
        self.detail.update(deepcopy(payload))
        if self.after_write:
            self.after_write(self)


class PpskSeedTests(unittest.TestCase):
    def setUp(self):
        p = patch('requests.Session.request',side_effect=AssertionError('No live controller access'))
        p.start(); self.addCleanup(p.stop)
        self.controller = FakeSeed()
        self.clock = Clock()
        self.targets = [{'name':'4140_APT-101','vlan':1042},
                        {'name':'4140_APT-102','vlan':1043},
                        {'name':'4140_APT-104','vlan':1045,'private_key':'protected-private-test-key-a'},
                        {'name':'4140_APT-114','vlan':1048,'private_key':'protected-private-test-key-b'}]
        self.source = Mock(side_effect=lambda *a:(deepcopy(self.targets),'revision',[]))
        self.mark = Mock()

    def prepare(self):
        return prepare(self.controller,SITE,b'test-key',source_reader=self.source,
                       keygen=lambda:'new-independent-test-key')

    def apply(self,plan=None):
        return apply(self.controller,lambda:self.controller,SITE,b'test-key',plan or self.prepare(),
                     source_reader=self.source,on_submit=self.mark,
                     sleep=self.clock.sleep,clock=self.clock.now)

    def test_fill_preserves_owner_key_and_binding_and_uses_protected_keys(self):
        before = deepcopy(self.controller.detail)
        result = self.apply()
        self.assertTrue(result['verified'])
        self.assertEqual(result['private_password_writes'],0)
        self.assertEqual(self.controller.detail['ppsk'][0],{k:v for k,v in before['ppsk'][0].items() if k!='mac'})
        self.assertEqual(self.controller.detail['ssid'],['BW_Roaming'])
        self.assertEqual(normalize(self.controller.detail)['rateLimit'],normalize(before)['rateLimit'])
        self.assertEqual(self.controller.detail['expiration'],before['expiration'])
        self.assertEqual(self.controller.detail['ppsk'][2]['psk'],'protected-private-test-key-a')
        self.assertEqual(self.controller.detail['ppsk'][3]['psk'],'protected-private-test-key-b')
        self.assertEqual(len(self.controller.writes),1)
        method,path,_ = self.controller.writes[0]
        self.assertEqual(method,'POST'); self.assertTrue(path.endswith('/ppsk-profile/profile'))
        self.assertNotIn('protected-private-test-key',json.dumps(result)+repr(self.mark.call_args_list))
        self.assertNotIn('owner-created-test-key',json.dumps(result))

    def test_update_payload_uses_documented_rate_id_and_omits_empty_optional_mac(self):
        p = self.prepare()
        self.assertNotIn('mac',p.payload['ppsk'][0])
        self.assertEqual(p.payload['rateLimit']['rateLimitId'],'no-limit')
        self.assertEqual(p.payload['rateLimit']['rateLimitProfileId'],'no-limit')

    def test_complete_list_is_a_noop_and_does_not_rotate_existing_keys(self):
        self.apply()
        self.controller.writes.clear()
        result = self.apply()
        self.assertEqual(result['writes'],0)
        self.assertEqual(self.controller.writes,[])

    def test_lost_applied_response_is_reconciled_without_replay(self):
        self.controller.after_write = lambda _:(_ for _ in ()).throw(OmadaTransportError('timeout'))
        self.assertTrue(self.apply()['verified'])
        self.assertEqual(len(self.controller.writes),1)

    def test_lost_unapplied_response_stops_without_replay(self):
        def lost(*args):
            self.controller.writes.append(('lost',))
            raise OmadaTransportError('timeout')
        self.controller._write = lost
        with self.assertRaises(OmadaApiError): self.apply()
        self.assertEqual(len(self.controller.writes),1)

    def test_concurrent_profile_or_private_source_change_stops_before_write(self):
        p = self.prepare()
        self.controller.detail['ppsk'][0]['psk'] = 'new-owner-test-key'
        with self.assertRaisesRegex(OmadaApiError,'preflight'): self.apply(p)
        self.controller = FakeSeed(); p = self.prepare()
        self.source.side_effect = lambda *a:(deepcopy(self.targets),'changed',[])
        with self.assertRaisesRegex(OmadaApiError,'source'): self.apply(p)
        self.assertEqual(self.controller.writes,[])

    def test_existing_settings_and_entries_cannot_be_modified_by_plan(self):
        for mutate in (lambda p:p.payload.update(type=1),
                       lambda p:p.payload['ppsk'][0].update(psk='modified-test-key')):
            p = self.prepare(); mutate(p)
            with self.subTest(mutate=mutate),self.assertRaises(OmadaApiError): self.apply(p)
        self.assertEqual(self.controller.writes,[])

    def test_new_key_vlan_old_key_or_binding_drift_stops_without_rollback(self):
        for mutate in (lambda c:c.detail['ppsk'][1].update(vlan=1100),
                       lambda c:c.detail['ppsk'][0].update(psk='wrong-test-key'),
                       lambda c:c.detail.update(ssid=['Other'])):
            self.controller = FakeSeed(); self.controller.after_write = mutate
            with self.subTest(mutate=mutate),self.assertRaises(OmadaApiError): self.apply()
            self.assertEqual(len(self.controller.writes),1)

    def test_rejection_returns_only_numeric_diagnostics(self):
        self.controller.last_response_meta = {'status_code':200}
        self.controller.last_api_error_meta = {'error_code':-1001,'message':'secret-test-key'}
        self.controller._write = Mock(side_effect=OmadaApiError('secret-test-key'))
        with self.assertRaises(WirelessRejected) as result: self.apply()
        self.assertNotIn('secret-test-key',str(result.exception))

    def test_generator_collisions_retry_but_never_replace_an_existing_key(self):
        keys = iter(['owner-created-test-key','fresh-independent-test-key'])
        p = prepare(self.controller,SITE,b'test-key',source_reader=self.source,keygen=lambda:next(keys))
        self.assertEqual(p.payload['ppsk'][1]['psk'],'fresh-independent-test-key')

    def test_invalid_masked_existing_key_and_unknown_settings_block(self):
        self.controller.detail['ppsk'][0]['psk'] = '********'
        with self.assertRaises(OmadaApiError): self.prepare()
        self.controller = FakeSeed(); self.controller.detail['unknownSetting'] = True
        with self.assertRaises(OmadaApiError): self.prepare()


class PpskSourceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = bootstrap_tests.PpskScanTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_sources_use_vlan_and_current_apartment_names_without_saved_job_dependency(self):
        self.fixture.db.execute('DELETE FROM unit_jobs')
        targets,revision,skipped = sources(self.fixture.controller,SITE,b'source-test-key')
        self.assertEqual(len(targets),4)
        self.assertEqual(targets[0]['name'],'4140_APT-1')
        self.assertEqual(targets[0]['private_key'],'protected-test-key-1045')
        self.assertNotIn('private_key',targets[2])
        self.assertTrue(revision)
        self.assertEqual(self.fixture.controller.writes,[])

    def test_legacy_names_normalize_and_conflicts_block_instead_of_guessing(self):
        self.assertEqual(apartment_label('BLDG-3_APT-110','B3_4142_APT-110_AP'),'4142_APT-110')
        with self.assertRaises(OmadaApiError): apartment_label('4140_APT-104','B2_4140_APT-105_AP')


if __name__=='__main__':
    unittest.main()
