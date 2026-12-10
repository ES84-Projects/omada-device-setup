from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

from omada_api import OmadaApiError, OmadaWriteClient, OmadaTransportError
from resident_network import ensure_resident_network, plan_resident_network, resident_network_lock
from test_switch_vlans import ports


def network(vlan, name=None, identity=None, **extra):
    return {'id':identity or f'network-{vlan}', 'name':name or f'Resident_{vlan}', 'vlan':vlan, 'vlanType':0, 'purpose':0, 'deviceType':3, 'igmpSnoopEnable':False, **extra}


def vlan_values(row):
    if row.get('vlanType') == 1:
        a,b = row['vlans'].split('-')
        return set(range(int(a),int(b)+1))
    return {row['vlan']} if isinstance(row.get('vlan'),int) else set()


class NetworkController:
    def __init__(self, rows=None):
        self.rows = deepcopy(rows if rows is not None else [network(102,'Modem'),network(112,'AP_Modem'),network(1042,'BLDG-2_APT-101_VLAN')])
        self.checked = []
        self.confirmed = []
        self.on_check = None
        self.on_confirm = None
        self.port_rows = ports()

    def get_switch_port_configuration(self, site, mac):
        return deepcopy(self.port_rows)

    def list_lan_networks(self, site):
        return deepcopy(self.rows)

    def get_lan_network_detail(self, site, identity):
        return deepcopy(next(row for row in self.rows if row['id']==identity))

    def check_create_lan_network(self, site, payload):
        self.checked.append(deepcopy(payload))
        result = {**deepcopy(payload),'affectedDeviceList':[],'affectedStackList':[],'totalAffectedDeviceNum':0}
        if self.on_check:
            self.on_check(result)
        return {'result':result}

    def confirm_create_lan_network(self, site, payload):
        self.confirmed.append(deepcopy(payload))
        self.rows.append(network(payload['lanNetwork']['vlan'],payload['lanNetwork']['name']))
        if self.on_confirm:
            self.on_confirm(self.rows)
        return {'result':{}}


class ResidentNetworkTests(unittest.TestCase):
    def setUp(self):
        guard = patch('requests.Session.request',side_effect=AssertionError('Offline tests only'))
        guard.start(); self.addCleanup(guard.stop)
        self.controller = NetworkController()
        self.factory = Mock(return_value=self.controller)

    def ensure(self, vlan=1045, name='BLDG-2_APT-104_VLAN', **options):
        return ensure_resident_network(self.controller,self.factory,'site',vlan,name,vlan_values=vlan_values,sleep=options.get('sleep',lambda _:None))

    def test_control_101_is_reused_without_creating_writer_or_changing_records(self):
        original = deepcopy(self.controller.rows)
        summary = self.ensure(1042,'BLDG-2_APT-101_VLAN')
        self.assertIn('Reused resident VLAN 1042',summary)
        self.factory.assert_not_called()
        self.assertEqual(self.controller.rows,original)

    def test_existing_placeholder_keeps_name_and_identity(self):
        self.controller.rows.append(network(1043))
        self.assertIn('Resident_1043',self.ensure(1043,'BLDG-2_APT-102_VLAN'))
        self.assertEqual(self.controller.rows[-1]['id'],'network-1043')
        self.assertEqual(self.controller.rows[-1]['name'],'Resident_1043')
        self.factory.assert_not_called()

    def test_create_missing_network_with_final_name_without_binding_ports(self):
        before = deepcopy(self.controller.rows)
        self.assertIn('Created and verified resident VLAN 1045',self.ensure())
        self.assertEqual(self.controller.rows[:-1],before)
        self.assertEqual(self.controller.rows[-1]['name'],'BLDG-2_APT-104_VLAN')
        self.assertEqual(self.controller.checked[0],self.controller.confirmed[0])
        self.assertEqual(self.controller.confirmed[0]['deviceConfig'],{'deviceList':[],'tagIds':[],'internetPorts':[]})
        self.assertEqual(self.controller.confirmed[0]['lanNetwork']['deviceType'],3)
        self.assertNotIn('gatewaySubnet',self.controller.confirmed[0]['lanNetwork'])
        self.assertIn('Reused',self.ensure())
        self.assertEqual(len(self.controller.confirmed),1)

    def test_management_vlans_are_rejected_before_auth_or_writes(self):
        for vlan in (102,112):
            with self.subTest(vlan=vlan),self.assertRaises(OmadaApiError): self.ensure(vlan)
        self.factory.assert_not_called()

    def test_matching_vlan_reuses_old_apartment_name_without_writes(self):
        self.controller.rows.append(network(1045, 'FLOOR-3_APT-301_VLAN'))
        before=deepcopy(self.controller.rows)
        for name in ('FLOOR-3_301_VLAN','FLOOR-3_APT-302_VLAN','BLDG-2_APT-104_VLAN'):
            with self.subTest(name=name):
                summary=self.ensure(1045,name)
                self.assertIn('Reused resident VLAN 1045: FLOOR-3_APT-301_VLAN (network network-1045)',summary)
        self.assertEqual(self.controller.rows,before)
        self.factory.assert_not_called()

    def test_matching_vlan_reuses_custom_apartment_name_without_writes(self):
        self.controller.rows.append(network(1045, 'FLOOR-3_Suite-A_VLAN'))
        before=deepcopy(self.controller.rows)
        for name in ('FLOOR-3_Suite-B_VLAN', 'BLDG-2_APT-104_VLAN'):
            with self.subTest(name=name):
                self.assertIn('FLOOR-3_Suite-A_VLAN',self.ensure(1045,name))
        self.assertEqual(self.controller.rows,before)
        self.factory.assert_not_called()

    def test_existing_vlan_id_takes_precedence_over_requested_display_name(self):
        self.controller.rows.extend([network(1045,'Old_APT-104_VLAN'),network(1046,'BLDG-2_APT-104_VLAN')])
        before=deepcopy(self.controller.rows)
        plan=plan_resident_network(self.controller.rows,1045,'BLDG-2_APT-104_VLAN',vlan_values=vlan_values)
        self.assertEqual((plan.action,plan.vlan,plan.network_id,plan.current_name),('reuse',1045,'network-1045','Old_APT-104_VLAN'))
        self.assertIn('Old_APT-104_VLAN',self.ensure())
        self.assertEqual(self.controller.rows,before)
        self.factory.assert_not_called()

    def test_name_ownership_duplicate_range_and_interface_conflicts_stop_writes(self):
        conflicts = [
            [network(1046,'BLDG-2_APT-104_VLAN')],
            [network(1045),network(1045,identity='duplicate')],
            [network(1045,vlanType=1,vlans='1040-1050')],
            [network(1045,purpose=1)],
            [network(1045,identity='') | {'id':''}],
            [network(1046) | {'vlan':None}],
        ]
        for rows in conflicts:
            self.controller.rows = rows
            with self.subTest(rows=rows),self.assertRaises(OmadaApiError): self.ensure()
        self.factory.assert_not_called()

    def test_network_check_must_preserve_requested_values_and_report_no_impact(self):
        mutations = [
            lambda r:r['lanNetwork'].update(vlan=102),
            lambda r:r['lanNetwork'].update(name='Wrong'),
            lambda r:r['lanNetwork'].update(deviceType=1),
            lambda r:r['deviceConfig'].update(deviceList=[{'mac':'switch'}]),
            lambda r:r['deviceConfig'].update(tagIds=['tag']),
            lambda r:r['deviceConfig'].update(internetPorts=['port']),
            lambda r:r.update(affectedDeviceList=[{'mac':'switch'}]),
            lambda r:r.update(affectedStackList=[{}]),
            lambda r:r.update(totalAffectedDeviceNum=1),
            lambda r:r.update(networkSegmentChanged=True),
        ]
        for mutate in mutations:
            self.controller.on_check = mutate
            with self.subTest(mutation=mutate),self.assertRaises(OmadaApiError): self.ensure()
        self.assertEqual(self.controller.confirmed,[])

    def test_network_created_by_another_operator_during_check_is_reused(self):
        self.controller.on_check=lambda result:self.controller.rows.append(network(1045,'BLDG-2_APT-104_VLAN'))
        self.assertIn('appeared during preflight',self.ensure())
        self.assertEqual(self.controller.confirmed,[])

    def test_unselected_candidate_ports_are_audited_without_binding_them(self):
        candidate={'mac':'AA-BB-CC-DD-EE-FF','type':'switch','ports':[{'id':1,'enable':False,'needConfirm':True},{'id':2,'enable':True,'selectByUser':False}],'lags':[]}
        self.controller.on_check=lambda r:r.update(affectedDeviceList=[deepcopy(candidate)],totalAffectedDeviceNum=None)
        original=deepcopy(self.controller.port_rows)
        self.assertIn('Created and verified',self.ensure())
        self.assertEqual(self.controller.port_rows,original)
        self.assertEqual(self.controller.confirmed[0]['deviceConfig']['deviceList'],[])

    def test_selected_or_uncertain_candidate_ports_block_confirmation(self):
        for port in ({'id':1,'enable':True,'selectByUser':True},{'id':1,'enable':True},{'id':1,'enable':False,'selectByUser':True}):
            self.controller.on_check=lambda r:r.update(affectedDeviceList=[{'mac':'AA-BB-CC-DD-EE-FF','type':'switch','ports':[port]}],totalAffectedDeviceNum=None)
            with self.subTest(port=port),self.assertRaises(OmadaApiError):self.ensure()
        self.assertEqual(self.controller.confirmed,[])

    def test_candidate_management_vlan_change_after_creation_stops_verification(self):
        self.controller.on_check=lambda r:r.update(affectedDeviceList=[{'mac':'AA-BB-CC-DD-EE-FF','type':'switch','ports':[{'id':1,'enable':False}]}],totalAffectedDeviceNum=None)
        self.controller.on_confirm=lambda rows:self.controller.port_rows[0].update(nativeNetworkId='wrong')
        with self.assertRaisesRegex(OmadaApiError,'candidate switch port changed'):self.ensure()
        self.assertEqual(len(self.controller.confirmed),1)

    def test_different_network_change_during_creation_is_reported_without_rollback(self):
        self.controller.on_confirm=lambda rows:rows[0].update(name='Concurrent edit')
        with self.assertRaisesRegex(OmadaApiError,'another LAN network changed'): self.ensure()
        self.assertEqual(len(self.controller.confirmed),1)
        self.assertEqual(len(self.controller.rows),4)

    def test_created_network_settings_must_verify(self):
        self.controller.on_confirm=lambda rows:rows[-1].update(deviceType=1)
        with self.assertRaisesRegex(OmadaApiError,'final settings did not verify'): self.ensure()
        self.assertEqual(len(self.controller.confirmed),1)

    def test_missing_readback_does_not_resubmit_creation(self):
        self.controller.on_confirm=lambda rows:rows.pop()
        sleeper=Mock()
        with self.assertRaisesRegex(OmadaApiError,'did not verify'): self.ensure(sleep=sleeper)
        self.assertEqual(len(self.controller.confirmed),1)
        self.assertEqual(sleeper.call_count,4)

    def test_lost_confirmation_response_is_verified_without_recreating(self):
        def lose_response(rows):raise OmadaTransportError('Response lost after confirm')
        self.controller.on_confirm=lose_response
        self.assertIn('without resubmitting',self.ensure())
        self.assertEqual(len(self.controller.confirmed),1)
        self.assertEqual(len([row for row in self.controller.rows if row['vlan']==1045]),1)

    def test_missing_network_after_confirmation_timeout_is_not_resubmitted(self):
        def lose_response(rows):rows.pop();raise OmadaTransportError('Response lost')
        self.controller.on_confirm=lose_response
        with self.assertRaisesRegex(OmadaApiError,'response was lost'):self.ensure()
        self.assertEqual(len(self.controller.confirmed),1)

    def test_drift_error_identifies_candidate_switch_and_physical_port(self):
        self.controller.on_check=lambda r:r.update(affectedDeviceList=[{'mac':'AA-BB-CC-DD-EE-FF','type':'switch','ports':[{'id':1,'enable':False}]}])
        original=self.controller.list_lan_networks;calls=[0]
        def read(site):
            calls[0]+=1
            if calls[0]==2:self.controller.port_rows[2]['nativeNetworkId']='external-change'
            return original(site)
        self.controller.list_lan_networks=read
        with self.assertRaisesRegex(OmadaApiError,'AA-BB-CC-DD-EE-FF port 3'):self.ensure()
        self.assertEqual(self.controller.confirmed,[])

    def test_concurrent_same_vlan_or_name_is_rejected_and_locks_release(self):
        with resident_network_lock('site',1045,'Unit'):
            for vlan,name in ((1045,'Different'),(1046,'UNIT')):
                with self.subTest(vlan=vlan,name=name),self.assertRaises(OmadaApiError):
                    with resident_network_lock('site',vlan,name): self.fail('Conflicting lock acquired')
            with resident_network_lock('site',1046,'Different'): pass
        with resident_network_lock('site',1045,'Unit'): pass

    def test_staged_creation_uses_documented_post_resources(self):
        writer=object.__new__(OmadaWriteClient);writer.omadac_id='controller';writer._write=Mock()
        payload=plan_resident_network([],1045,'BLDG-2_APT-104_VLAN',vlan_values=vlan_values).create_payload()
        writer.check_create_lan_network('site',payload)
        writer.confirm_create_lan_network('site',payload)
        self.assertEqual([c.args[:2] for c in writer._write.call_args_list],[('POST','/openapi/v1/controller/sites/site/networks/check'),('POST','/openapi/v1/controller/sites/site/networks/confirm')])


if __name__=='__main__': unittest.main()
