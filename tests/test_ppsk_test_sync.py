from contextlib import contextmanager
from copy import deepcopy
import json
import unittest
from unittest.mock import Mock,patch

from omada_api import OmadaApiError,OmadaTransportError
from ppsk_test_sync import prepare,apply
import test_ppsk_bootstrap as fixtures
from test_ppsk_seed import FakeSeed
from test_wireless_management import Clock
from ppsk_seed import normalize


CONFIG={'site_id':'site','profile_id':'profile','profile_name':'Bayswater_Roaming','public_ssid':'BW_Roaming'}


class TestCredentialSyncTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.PpskScanTests()
        self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.c=self.fixture.controller
        self.public=FakeSeed()
        self.public.detail['ppsk']=[{'name':f'4140_APT-{n}','vlan':vlan,'psk':f'initial-public-test-key-{vlan}','mac':''}
                                    for n,vlan in enumerate((1045,1048,1100,1101),1)]
        self.c.ppsk_profiles=self.public.ppsk_profiles
        self.c.ppsk_profile=self.public.ppsk_profile
        self.c._write=self.write
        self.public_after_write=None
        self.private_after_write=None
        self.clock=Clock()
        self.secret=b'isolated-test-sync-key'
        self.saved=[];self.journal=[];self.mark=Mock()
        self.writer=Mock(return_value=self.c)

    def write(self,method,path,payload):
        self.c.writes.append((method,path,deepcopy(payload)))
        if '/ppsk-profile/' in path:
            self.public.detail.update(deepcopy(payload))
            if self.public_after_write:self.public_after_write()
        else:
            ssid=path.split('/ssids/')[1].split('/')[0]
            self.c.bases[ssid].update(deepcopy(payload))
            if self.private_after_write:self.private_after_write()

    @contextmanager
    def window(self,site,ap):
        self.assertEqual(site,'site');yield

    def plan(self):return prepare(self.c,CONFIG,self.secret)

    def apply(self,plan=None,**kwargs):
        return apply(self.c,self.writer,plan or self.plan(),self.secret,window=self.window,
                     on_private_submit=self.mark,save_state=lambda p,s,d:self.saved.append((deepcopy(p),s,d)),
                     journal=lambda p:self.journal.append(deepcopy(p)),sleep=self.clock.sleep,clock=self.clock.now,**kwargs)

    def test_test_policy_preserves_both_protected_and_updates_two_disabled(self):
        plan=self.plan()
        self.assertEqual(plan.public['private_changes'],2)
        self.assertEqual(plan.targets[0].password,'protected-test-key-1045')
        self.assertEqual(plan.targets[1].password,'protected-test-key-1048')
        self.assertEqual(plan.targets[2].password,'password1100')
        self.assertNotIn('password1100',json.dumps(plan.public)+repr(plan))
        before=deepcopy(self.c.raws)
        result=self.apply(plan)
        self.assertEqual(result['ppsk_writes'],1)
        self.assertEqual(self.c.raws,before)
        self.assertEqual(len([w for w in self.c.writes if w[0]=='PATCH']),2)
        self.assertEqual(len([w for w in self.c.writes if w[0]=='POST']),1)
        by_vlan={r['vlan']:r for r in self.public.detail['ppsk']}
        for target in plan.targets:self.assertEqual(by_vlan[target.binding['vlan']]['psk'],target.password)
        self.assertTrue(all(s=='verified' for _,s,_ in self.saved[-4:]))
        self.assertNotIn('password1100',repr(self.saved)+repr(self.journal))

    def test_repeat_is_zero_writes_and_unchanged_credential_values(self):
        self.apply();self.c.writes.clear()
        before=deepcopy(self.public.detail)
        result=self.apply()
        self.assertEqual(result['private_changes'],0)
        self.assertEqual(result['ppsk_writes'],0)
        self.assertEqual(self.c.writes,[])
        self.assertEqual(self.public.detail,before)

    def test_additional_enabled_apartment_keeps_its_current_key(self):
        self.c.raws['11-22-33-44-55-03']['ssidOverrides'][0]['ssidEnable']=True
        plan=self.plan()
        self.assertTrue(plan.targets[2].preserve)
        self.assertEqual(plan.targets[2].password,'shared-offline-test-key')
        self.assertEqual(plan.public['private_changes'],1)

    def test_protected_redundant_override_is_never_cleared(self):
        raw=self.c.raws['11-22-33-44-55-02']['ssidOverrides'][0]
        raw.update(enable=True,ssid=self.c.bases['ssid2']['name'],psk=self.c.bases['ssid2']['pskSetting']['securityKey'])
        before=deepcopy(raw)
        self.apply()
        self.assertEqual(raw,before)

    def test_template_profile_is_retained_and_mirrored_without_private_write(self):
        self.c.groups[2]['resource']=1
        plan=self.plan()
        self.assertEqual(plan.public['retained_constraints'][0]['vlan'],1100)
        self.assertTrue(plan.targets[2].preserve)
        self.apply(plan)
        self.assertEqual(self.c.bases['ssid3']['pskSetting']['securityKey'],'shared-offline-test-key')
        self.assertEqual(next(e['psk'] for e in self.public.detail['ppsk'] if e['vlan']==1100),'shared-offline-test-key')
        self.assertEqual(len([w for w in self.c.writes if w[0]=='PATCH']),1)

    def test_pause_checkpoint_stops_before_next_private_write_and_no_public_post(self):
        requested=Mock(side_effect=[False,False,False,True])
        with self.assertRaisesRegex(OmadaApiError,'paused'):self.apply(pause_requested=requested)
        self.assertEqual(len([w for w in self.c.writes if w[0]=='PATCH']),1)
        self.assertFalse(any(w[0]=='POST' for w in self.c.writes))

    def test_lost_applied_public_response_is_reconciled_once(self):
        self.public_after_write=lambda:(_ for _ in ()).throw(OmadaTransportError('lost'))
        self.assertEqual(self.apply()['state'],'verified')
        self.assertEqual(len([w for w in self.c.writes if w[0]=='POST']),1)

    def test_public_drift_after_private_success_is_not_overwritten(self):
        def changed():self.public.detail['ppsk'][0]['psk']='external-peer-test-key'
        self.private_after_write=changed
        with self.assertRaisesRegex(OmadaApiError,'Roaming profile changed'):self.apply()
        self.assertFalse(any(w[0]=='POST' for w in self.c.writes))
        self.assertNotEqual(self.c.bases['ssid3']['pskSetting']['securityKey'],'shared-offline-test-key')

    def test_modified_bulk_payload_rejected_before_any_private_write(self):
        plan=self.plan();plan.payload['ppsk'][0]['vlan']=1200
        with self.assertRaisesRegex(OmadaApiError,'modified'):self.apply(plan)
        self.assertEqual(self.c.writes,[])

    def test_shared_disabled_profile_blocks_plan_before_writes(self):
        device=dict(self.c.devices[2],mac='11-22-33-44-55-88')
        self.c.devices.append(device)
        self.c.raws[device['mac']]=dict(self.c.raws[self.c.devices[2]['mac']],mac=device['mac'])
        with self.assertRaisesRegex(OmadaApiError,'exclusive'):self.plan()
        self.assertEqual(self.c.writes,[])


if __name__=='__main__':unittest.main()
