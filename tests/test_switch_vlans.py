from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

from omada_api import OmadaApiError, OmadaWriteClient, OmadaTransportError
from switch_vlans import (
    execute_switch_plan, plan_switch_vlans, switch_apply_lock, validate_unit_network,
)


def ports():
    result = [
        {"port": n, "id": f"controller-port-{n}", "nativeNetworkId": "default",
         "tagNetworkIds": [], "untagNetworkIds": [], "networkTagsSetting": 2,
         "profileVlanOverrideEnable": True, "poeEnable": True}
        for n in range(1, 9)
    ]
    result[0].update(nativeNetworkId="mgmt102", tagNetworkIds=["mgmt112", "existing-trunk"])
    result[7].update(nativeNetworkId="mgmt112", tagNetworkIds=["existing-ap"])
    return result


def plan(rows=None, uplink=1):
    return plan_switch_vlans(
        ports() if rows is None else rows, resident_id="resident",
        management_ids={102: "mgmt102", 112: "mgmt112"}, uplink=uplink,
    )


class Controller:
    """Stateful fake: verifies behavior without a controller or network requests."""
    def __init__(self, rows=None):
        self.rows = deepcopy(ports() if rows is None else rows)
        self.calls = []
        self.on_write = None

    def get_switch_port_configuration(self, *_):
        return deepcopy(self.rows)

    def patch_switch_port(self, site, mac, port_id, payload):
        self.calls.append((port_id, deepcopy(payload)))
        row = next(row for row in self.rows if str(row["port"]) == port_id)
        row.update(deepcopy(payload))
        if self.on_write:
            self.on_write(self, row)


class SwitchSafetyTests(unittest.TestCase):
    def setUp(self):
        sleeper=patch('switch_vlans.time.sleep',return_value=None)
        sleeper.start();self.addCleanup(sleeper.stop)

    def test_openapi_payload_distinguishes_native_from_additional_untagged(self):
        writer = object.__new__(OmadaWriteClient)
        writer.omadac_id = 'controller'
        writer._write = Mock(return_value={})
        payload = {'nativeNetworkId':'mgmt102','untagNetworkIds':['mgmt102','extra'],'tagNetworkIds':['mgmt112','resident']}
        original = deepcopy(payload)
        writer.patch_switch_port('site','mac','1',payload)
        sent = writer._write.call_args.args[2]
        self.assertEqual(sent['nativeNetworkId'], 'mgmt102')
        self.assertEqual(sent['untagNetworkIds'], ['extra'])
        self.assertEqual(sent['tagNetworkIds'], ['mgmt112','resident'])
        self.assertEqual(sent['portList'], [1])
        self.assertTrue(writer._write.call_args.args[1].endswith('/switches/mac/multi-ports/config'))
        self.assertEqual(payload, original)

    def test_confirmed_factory_access_ports_can_be_provisioned(self):
        rows = ports()
        for row in rows[1:7]:
            row['networkTagsSetting'] = 0
        controller = Controller(rows)
        result = plan_switch_vlans(rows, resident_id='resident', management_ids={102:'mgmt102',112:'mgmt112'}, uplink=1, default_network_id='default')
        execute_switch_plan(controller, controller, 'site', 'mac', result)
        self.assertEqual(controller.rows[0]['nativeNetworkId'], 'mgmt102')
        for row in controller.rows[1:7]:
            self.assertEqual(row['nativeNetworkId'], 'resident')
            self.assertEqual(row['networkTagsSetting'], 2)
            self.assertEqual(row['untagNetworkIds'], ['resident'])

    def test_allow_all_exception_requires_exact_factory_access_baseline(self):
        for label, mutate in {
            'unresolved default': lambda rows: None,
            'uplink': lambda rows: rows[0].update(networkTagsSetting=0),
            'AP': lambda rows: rows[7].update(networkTagsSetting=0),
            'tagged access': lambda rows: rows[1].update(networkTagsSetting=0, tagNetworkIds=['other']),
            'untagged access': lambda rows: rows[1].update(networkTagsSetting=0, untagNetworkIds=['default']),
            'different native': lambda rows: rows[1].update(networkTagsSetting=0, nativeNetworkId='other'),
            'profile controlled': lambda rows: rows[1].update(networkTagsSetting=0, profileVlanOverrideEnable=False),
        }.items():
            rows = ports()
            rows[1]['networkTagsSetting'] = 0
            mutate(rows)
            with self.subTest(label=label), self.assertRaises(OmadaApiError):
                plan_switch_vlans(rows, resident_id='resident', management_ids={102:'mgmt102',112:'mgmt112'}, uplink=1, default_network_id=None if label=='unresolved default' else 'default')

    def test_resident_management_vlans_and_invalid_ports_rejected(self):
        for vlan, uplink in [(102, 1), (112, 1), (0, 1), (4095, 1), (1043, 8), (1043, 0), (1043, "bad")]:
            with self.subTest(vlan=vlan, uplink=uplink), self.assertRaises(OmadaApiError):
                validate_unit_network(vlan, uplink)

    def test_plan_keeps_uplink_native_and_untagged_exactly(self):
        for untagged in ([], ["mgmt102"], ["mgmt102", "other-untagged"]):
            rows = ports()
            rows[0]["untagNetworkIds"] = untagged
            original = deepcopy(rows)
            change = plan(rows).changes[0]
            self.assertEqual(change.number, 1)
            self.assertEqual(change.payload["nativeNetworkId"], "mgmt102")
            self.assertEqual(change.payload["untagNetworkIds"], untagged)
            self.assertEqual(change.payload["tagNetworkIds"], ["mgmt112", "existing-trunk", "resident"])
            self.assertEqual(rows, original)

    def test_execute_uses_physical_port_numbers_and_is_idempotent(self):
        controller = Controller()
        completed = execute_switch_plan(controller, controller, "site", "mac", plan(), sleep=lambda _: None)
        self.assertEqual(completed, [1, 8, 2, 3, 4, 5, 6, 7])
        self.assertEqual(controller.calls[0][0], "1")
        self.assertEqual(controller.rows[0]["nativeNetworkId"], "mgmt102")
        self.assertEqual(controller.rows[0]["untagNetworkIds"], [])
        self.assertEqual(controller.rows[7]["tagNetworkIds"], ["existing-ap", "resident"])
        self.assertTrue(all(row["poeEnable"] for row in controller.rows))
        self.assertEqual(plan(controller.rows).changes, [])

    def test_incorrect_uplink_cannot_convert_management_port(self):
        rows = ports()
        rows[1]["nativeNetworkId"] = "mgmt102"
        # Selecting port 1 would otherwise convert this second management port.
        with self.assertRaisesRegex(OmadaApiError, "carries management VLAN 102"):
            plan(rows)

    def test_alternate_uplink_excluded_from_access_ports(self):
        rows = ports()
        rows[0], rows[2] = rows[2], rows[0]
        rows[0].update(port=1, id="controller-port-1")
        rows[2].update(port=3, id="controller-port-3")
        result = plan(rows, uplink=3)
        self.assertEqual(result.changes[0].number, 3)
        self.assertEqual(result.changes[0].payload["nativeNetworkId"], "mgmt102")
        self.assertNotIn(1, [change.number for change in result.changes])
        self.assertEqual([c.number for c in result.changes].count(3), 1)

    def test_unsafe_or_incomplete_baselines_rejected_before_any_write(self):
        mutations = {
            "missing port": lambda rows: rows.pop(),
            "duplicate port": lambda rows: rows.append(deepcopy(rows[0])),
            "missing id": lambda rows: rows[0].pop("id"),
            "missing tags": lambda rows: rows[0].pop("tagNetworkIds"),
            "missing untagged": lambda rows: rows[0].pop("untagNetworkIds"),
            "wrong uplink native": lambda rows: rows[0].update(nativeNetworkId="default"),
            "implicit allow all": lambda rows: rows[0].update(networkTagsSetting=0),
            "profile controlled": lambda rows: rows[0].update(profileVlanOverrideEnable=False),
            "resident untagged on uplink": lambda rows: rows[0].update(untagNetworkIds=["resident"]),
            "management tagged": lambda rows: rows[0]["tagNetworkIds"].append("mgmt102"),
            "conflicting tag": lambda rows: rows[0].update(untagNetworkIds=["mgmt112"]),
            "wrong AP native": lambda rows: rows[7].update(nativeNetworkId="default"),
            "management on access": lambda rows: rows[2].update(untagNetworkIds=["mgmt102"]),
            "access conflict": lambda rows: rows[2].update(untagNetworkIds=["other"]),
            "invalid network list": lambda rows: rows[2].update(tagNetworkIds=[None]),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                rows = ports()
                mutate(rows)
                with self.assertRaises(OmadaApiError):
                    plan(rows)

    def test_shared_resident_management_network_id_rejected(self):
        with self.assertRaisesRegex(OmadaApiError, "distinct"):
            plan_switch_vlans(ports(), resident_id="mgmt102", management_ids={102: "mgmt102", 112: "mgmt112"}, uplink=1)

    def test_drift_before_first_patch_sends_no_writes(self):
        controller = Controller()
        original_plan = plan()
        controller.rows[2]["tagNetworkIds"].append("new-setting")
        with self.assertRaisesRegex(OmadaApiError, "changed since preflight"):
            execute_switch_plan(controller, controller, "site", "mac", original_plan)
        self.assertEqual(controller.calls, [])

    def test_management_loss_after_patch_stops_immediately(self):
        for field, value in (("nativeNetworkId", "wrong"), ("untagNetworkIds", ["wrong"]), ("tagNetworkIds", ["resident"])):
            with self.subTest(field=field):
                controller = Controller()
                controller.on_write = lambda c, row: c.rows[0].update({field: value})
                with self.assertRaisesRegex(OmadaApiError, "VLAN 102 changed"):
                    execute_switch_plan(controller, controller, "site", "mac", plan())
                self.assertEqual(len(controller.calls), 1)

    def test_drift_after_verified_port_stops_next_patch(self):
        controller = Controller()
        controller.on_write = lambda c, row: c.rows[3].update(nativeNetworkId="operator-change")
        with self.assertRaisesRegex(OmadaApiError, "changed during apply"):
            execute_switch_plan(controller, controller, "site", "mac", plan())
        self.assertEqual(len(controller.calls), 1)

    def test_timeout_reports_attempted_port_without_more_writes(self):
        controller = Controller()
        controller.on_write = lambda c, row: row.update(tagNetworkIds=["mgmt112", "existing-trunk"])
        sleeper = Mock()
        with self.assertRaisesRegex(OmadaApiError, "Port 1 was attempted and may have changed"):
            execute_switch_plan(controller, controller, "site", "mac", plan(), sleep=sleeper)
        self.assertEqual(len(controller.calls), 1)
        self.assertEqual(sleeper.call_count, 9)

    def test_partial_failure_reports_verified_and_uncertain_ports(self):
        controller = Controller()
        def fail_ap(c, row):
            if row["port"] == 8:
                raise OmadaApiError("Write response lost")
        controller.on_write = fail_ap
        with self.assertRaisesRegex(OmadaApiError, "verified port\\(s\\) 1. Port 8 was attempted"):
            execute_switch_plan(controller, controller, "site", "mac", plan())
        self.assertEqual(len(controller.calls), 2)

    def test_lost_write_response_recovers_by_readback_without_duplicate_patch(self):
        controller=Controller()
        def lose_response(c,row):
            if row['port']==1:raise OmadaTransportError('Write response timed out')
        controller.on_write=lose_response
        events=[]
        completed=execute_switch_plan(controller,controller,'site','mac',plan(),emit=lambda *e:events.append(e))
        self.assertEqual(completed,[1,8,2,3,4,5,6,7])
        self.assertEqual([port for port,payload in controller.calls].count('1'),1)
        self.assertTrue(any('without resubmitting' in event[2] for event in events))
        self.assertEqual(controller.rows[0]['nativeNetworkId'],'mgmt102')

    def test_lost_response_that_did_not_apply_stops_without_replaying(self):
        controller=Controller()
        writer=Mock();writer.patch_switch_port.side_effect=OmadaTransportError('Write timed out')
        with self.assertRaisesRegex(OmadaApiError,'Port 1 was attempted and may have changed'):
            execute_switch_plan(controller,writer,'site','mac',plan())
        writer.patch_switch_port.assert_called_once()
        self.assertEqual(controller.rows,ports())

    def test_short_lived_target_state_is_not_accepted_as_verified(self):
        controller=Controller();read=controller.get_switch_port_configuration;calls=[0]
        def transient(*args):
            calls[0]+=1
            if calls[0]==3:controller.rows[0].update(tagNetworkIds=['mgmt112','existing-trunk'])
            return read(*args)
        controller.get_switch_port_configuration=transient
        with self.assertRaisesRegex(OmadaApiError,'did not verify'):
            execute_switch_plan(controller,controller,'site','mac',plan())
        self.assertEqual(len(controller.calls),1)

    def test_final_last_port_drift_is_not_reported_complete(self):
        controller=Controller();read=controller.get_switch_port_configuration;final_reads=[0]
        def drift(*args):
            if controller.calls and controller.calls[-1][0]=='7':
                final_reads[0]+=1
                if final_reads[0]==3:controller.rows[6]['nativeNetworkId']='external-change'
            return read(*args)
        controller.get_switch_port_configuration=drift
        with self.assertRaisesRegex(OmadaApiError,'final verification'):
            execute_switch_plan(controller,controller,'site','mac',plan())

    def test_allow_all_preparation_frees_capacity_before_uplink_add(self):
        class LimitedSwitch(Controller):
            def effective(self,rows):
                used={'default'}
                if any(row['networkTagsSetting']==0 for row in rows):
                    used.update({'default','mgmt102','mgmt112',*[f'old-{n}' for n in range(29)]})
                for row in rows:used.update({row['nativeNetworkId'],*row['tagNetworkIds'],*row['untagNetworkIds']})
                return used
            def patch_switch_port(self,site,mac,port,payload):
                proposed=deepcopy(self.rows)
                next(row for row in proposed if str(row['port'])==port).update(deepcopy(payload))
                if len(self.effective(proposed))>32:raise OmadaApiError('Agile VLAN limit -33564')
                super().patch_switch_port(site,mac,port,payload)
        rows=ports()
        rows[0]['tagNetworkIds']=['mgmt112'];rows[7]['tagNetworkIds']=[]
        for row in rows[1:7]:row['networkTagsSetting']=0
        switch=LimitedSwitch(rows)
        old=plan_switch_vlans(rows,resident_id='resident',management_ids={102:'mgmt102',112:'mgmt112'},uplink=1,default_network_id='default')
        with self.assertRaisesRegex(OmadaApiError,'33564'):
            execute_switch_plan(switch,switch,'capacity-site','mac',old)
        self.assertEqual(switch.rows,rows)
        revised=plan_switch_vlans(rows,resident_id='resident',management_ids={102:'mgmt102',112:'mgmt112'},uplink=1,default_network_id='default',prepare_allow_all=True)
        self.assertEqual([c.number for c in revised.changes[:6]],[2,3,4,5,6,7])
        self.assertTrue(all(c.phase=='restrict_allow_all' for c in revised.changes[:6]))
        completed=execute_switch_plan(switch,switch,'capacity-site','mac',revised)
        self.assertEqual(completed,[2,3,4,5,6,7,1,8,2,3,4,5,6,7])
        self.assertEqual(switch.rows[0]['nativeNetworkId'],'mgmt102')
        self.assertEqual(switch.rows[0]['untagNetworkIds'],rows[0]['untagNetworkIds'])
        self.assertEqual(switch.effective(switch.rows),{'default','mgmt102','mgmt112','resident'})

    def test_capacity_preparation_never_clears_explicit_custom_tags(self):
        result=plan_switch_vlans(ports(),resident_id='resident',management_ids={102:'mgmt102',112:'mgmt112'},uplink=1,default_network_id='default',prepare_allow_all=True)
        self.assertTrue(all(c.phase=='configure' for c in result.changes))
        self.assertIn('existing-trunk',result.changes[0].payload['tagNetworkIds'])
        self.assertIn('existing-ap',result.changes[1].payload['tagNetworkIds'])

    def test_same_switch_lock_rejects_overlap_and_releases_on_error(self):
        with self.assertRaisesRegex(RuntimeError, "test failure"):
            with switch_apply_lock("site", "mac"):
                with self.assertRaisesRegex(OmadaApiError, "already has"):
                    with switch_apply_lock("site", "MAC"):
                        self.fail("Overlapping apply was allowed")
                with switch_apply_lock("site", "another"):
                    pass
                raise RuntimeError("test failure")
        with switch_apply_lock("site", "mac"):
            pass


if __name__ == "__main__":
    unittest.main()
