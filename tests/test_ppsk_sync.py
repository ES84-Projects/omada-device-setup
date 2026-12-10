from copy import deepcopy
from contextlib import closing
import json
import sqlite3
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock,patch

from omada_api import OmadaApiError,OmadaTransportError
from ppsk_sync import PpskMirror,coordinated_change,RoamingPending,initialize_schema,record,state_secret
from ppsk_seed import normalize
from test_ppsk_seed import FakeSeed
from test_wireless_management import Clock


CONFIG = {'site_id':'site','profile_id':'profile','profile_name':'Bayswater_Roaming','public_ssid':'BW_Roaming'}
KEY = 'new-offline-mirror-key'


class PpskSyncTests(unittest.TestCase):
    def setUp(self):
        p=patch('requests.Session.request',side_effect=AssertionError('No live controller access'))
        p.start();self.addCleanup(p.stop)
        self.c=FakeSeed()
        self.c.detail['ppsk'].extend([
            {'name':'4140_APT-102','vlan':1043,'psk':'old-target-test-key','mac':''},
            {'name':'4140_APT-104','vlan':1045,'psk':'unchanged-peer-test-key','mac':''}])
        self.clock=Clock()
        self.writer=Mock(return_value=self.c)
        self.mirror=PpskMirror(self.c,self.writer,CONFIG,sleep=self.clock.sleep,clock=self.clock.now)
        self.verify=Mock()
        self.saved=[]
        self.binding={'site_id':'site','ap_mac':'11-22-33-44-55-66','ssid_id':'ssid'}

    def plan(self):return self.mirror.prepare('site',1043,KEY)

    def apply(self,plan=None):return self.mirror.apply(plan or self.plan(),verify_private=self.verify)

    def coordinate(self,private=None):
        return coordinated_change(self.mirror,self.binding,1043,KEY,b'test-state-key',
            private_change=private or Mock(return_value='private verified'),verify_private=self.verify,
            save_state=lambda public,state,digest:self.saved.append((deepcopy(public),state,digest)))

    def test_one_owned_entry_changes_and_all_peer_settings_binding_stay(self):
        before=deepcopy(self.c.detail)
        self.apply()
        expected=deepcopy(before);expected['ppsk'][1]['psk']=KEY
        self.assertEqual(normalize(self.c.detail),normalize(expected))
        self.assertEqual(len(self.c.writes),1)
        self.assertEqual(self.c.writes[0][0],'POST')
        self.assertGreaterEqual(self.verify.call_count,4)

    def test_duplicate_key_blocks_before_private_callback(self):
        self.c.detail['ppsk'][0]['psk']=KEY
        private=Mock()
        with self.assertRaisesRegex(OmadaApiError,'already assigned'):self.coordinate(private)
        private.assert_not_called();self.writer.assert_not_called()

    def test_no_private_success_does_not_write_public_and_marks_unverified(self):
        private=Mock(side_effect=OmadaTransportError('uncertain-private-test-text'))
        with self.assertRaises(OmadaTransportError):self.coordinate(private)
        self.writer.assert_not_called()
        self.assertEqual([s[1] for s in self.saved],['prepared','private_unverified'])

    def test_private_success_public_failure_is_partial_no_rollback_or_replay(self):
        self.c._write=Mock(side_effect=OmadaApiError('secret-controller-echo'))
        private=Mock(return_value='private verified')
        with self.assertRaises(RoamingPending) as e:self.coordinate(private)
        private.assert_called_once();self.c._write.assert_called_once()
        self.assertIn('Private password verified',str(e.exception))
        self.assertNotIn('secret-controller-echo',str(e.exception))
        self.assertEqual([s[1] for s in self.saved],['prepared','private_verified','roaming_pending'])

    def test_coordinator_success_requires_both_and_status_is_secret_free(self):
        result,message=self.coordinate()
        self.assertEqual(result,'private verified')
        self.assertIn('verified',message)
        self.assertEqual([s[1] for s in self.saved],['prepared','private_verified','verified'])
        self.assertNotIn(KEY,json.dumps(self.saved))
        self.assertNotIn(KEY,repr(self.plan()))

    def test_lost_applied_write_reconciles_once(self):
        self.c.after_write=lambda c:(_ for _ in ()).throw(OmadaTransportError('lost'))
        self.apply();self.assertEqual(len(self.c.writes),1)

    def test_lost_unapplied_write_stops_without_replay(self):
        def lost(*args):
            self.c.writes.append(('lost',))
            raise OmadaTransportError('lost')
        self.c._write=lost
        with self.assertRaises(OmadaApiError):self.apply()
        self.assertEqual(len(self.c.writes),1)

    def test_fresh_private_key_or_profile_drift_blocks_before_roaming_write(self):
        plan=self.plan();self.verify.side_effect=OmadaApiError('Private key changed')
        with self.assertRaises(OmadaApiError):self.apply(plan)
        self.writer.assert_not_called()
        self.verify.side_effect=None
        self.c.detail['ppsk'][0]['psk']='other-peer-test-key'
        with self.assertRaises(OmadaApiError):self.apply(plan)
        self.writer.assert_not_called()

    def test_existing_match_is_fresh_noop(self):
        self.c.detail['ppsk'][1]['psk']=KEY
        self.coordinate()
        self.writer.assert_not_called()
        self.assertEqual(self.saved[-1][1],'verified')

    def test_wrong_site_management_vlan_masked_and_ambiguous_targets_block(self):
        for site,vlan in (('other',1043),('site',102),('site',112),('site',1)):
            with self.subTest(site=site,vlan=vlan),self.assertRaises(OmadaApiError):self.mirror.prepare(site,vlan,KEY)
        self.c.detail['ppsk'].append({'name':'duplicate-vlan','vlan':1043,'psk':'duplicate-vlan-test-key'})
        with self.assertRaises(OmadaApiError):self.plan()
        self.c.detail['ppsk'].pop();self.c.detail['ppsk'][0]['psk']='********'
        with self.assertRaises(OmadaApiError):self.plan()

    def test_bound_mac_and_changed_public_binding_block(self):
        self.c.detail['ppsk'][1]['mac']='11-22-33-44-55-66'
        with self.assertRaises(OmadaApiError):self.plan()
        self.c.detail['ppsk'][1]['mac']='';self.c.detail['ssid']=['Other']
        with self.assertRaises(OmadaApiError):self.plan()

    def test_modified_payload_and_peer_drift_are_never_repaired(self):
        plan=self.plan();plan.payload['ppsk'][0]['psk']='modified-peer-test-key'
        with self.assertRaises(OmadaApiError):self.apply(plan)
        self.writer.assert_not_called()
        self.c.after_write=lambda c:c.detail['ppsk'][0].update(psk='changed-peer-test-key')
        with self.assertRaises(OmadaApiError):self.apply()
        self.assertEqual(len(self.c.writes),1)

    def test_metadata_schema_and_stable_secret_use_only_isolated_db(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'queue.sqlite3'
            with patch('ppsk_sync.secrets.token_bytes',return_value=b'\n'*32):
                secret=state_secret(path)
                self.assertEqual(secret,b'\n'*32)
                self.assertEqual(secret,state_secret(path))
            with closing(sqlite3.connect(path)) as db:
                initialize_schema(db);initialize_schema(db)
                self.coordinate()
                for public,state,digest in self.saved:record(db,public,state,digest)
                rows=list(db.execute('SELECT * FROM wireless_ppsk_sync'))
                self.assertEqual(len(rows),1)
                self.assertNotIn(KEY,repr(rows))
                self.assertEqual(rows[0][6],'verified')


if __name__=='__main__':unittest.main()
