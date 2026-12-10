"""Device pagination and rename regression checks; fake controller only."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from omada_api import OmadaApiError, OmadaClient, OmadaTransportError
from omada_provisioner import OmadaProvisioningServices
from test_switch_vlans import ports


def device(number, **fields):
    digits = f'{number:012X}'
    return {'mac': '-'.join(digits[i:i+2] for i in range(0, 12, 2)),
            'type': 'switch', 'status': 1, 'name': f'Switch {number}', **fields}


def page(rows, total):
    return {'result': {'data': rows, 'totalRows': total}}


class DeviceInventoryTests(unittest.TestCase):
    def setUp(self):
        blocker = patch('requests.Session.request', side_effect=AssertionError('Offline test'))
        blocker.start(); self.addCleanup(blocker.stop)
        sleeper = patch('omada_api.time.sleep')
        sleeper.start(); self.addCleanup(sleeper.stop)
        self.client = object.__new__(OmadaClient)
        self.client.base_url = 'https://controller.invalid'
        self.client.omadac_id = 'controller'
        self.client._access_token = Mock(return_value='test-only')

    def read(self, responses):
        self.client._request = Mock(side_effect=responses)
        return self.client.list_site_devices('site')

    def test_site_under_1000_devices_uses_one_documented_page(self):
        rows = [device(i) for i in range(237)]
        self.assertEqual(self.read([page(rows, 237)]), rows)
        self.assertEqual(self.client._request.call_count, 1)
        self.assertEqual(self.client._request.call_args.kwargs['params'], {'page': 1, 'pageSize': 1000})

    def test_cross_page_overlap_discards_entire_scan_and_starts_at_page_one(self):
        rows = [device(i) for i in range(1001)]
        result = self.read([page(rows[:1000], 1001), page([rows[0]], 1001),
                            page(rows[:1000], 1001), page(rows[1000:], 1001)])
        self.assertEqual(result, rows)
        self.assertEqual([call.kwargs['params']['page'] for call in self.client._request.call_args_list], [1, 2, 1, 2])

    def test_persistent_overlap_blocks_after_three_read_only_scans(self):
        rows = [device(i) for i in range(1000)]
        with self.assertRaisesRegex(OmadaApiError, 'complete unique inventory'):
            self.read([page(rows, 1001), page([rows[0]], 1001)] * 3)
        self.assertEqual(self.client._request.call_count, 6)
        self.assertTrue(all(call.args[0] == 'GET' for call in self.client._request.call_args_list))

    def test_duplicate_on_one_page_stays_ambiguous_even_with_identical_rows(self):
        for duplicate in (device(1), device(1, name='Conflicting name'), {**device(1), 'mac': '00:00:00:00:00:01'}):
            with self.subTest(duplicate=duplicate), self.assertRaisesRegex(OmadaApiError, 'MAC is ambiguous'):
                self.read([page([device(1), duplicate], 2)])
            self.assertEqual(self.client._request.call_count, 1)

    def test_changed_total_restarts_the_scan(self):
        rows = [device(i) for i in range(1000)]
        self.assertEqual(self.read([page(rows, 1001), page([device(1000)], 1002), page(rows, 1000)]), rows)

    def test_truncated_read_is_never_treated_as_complete(self):
        with self.assertRaisesRegex(OmadaApiError, 'complete unique inventory'):
            self.read([page([device(1)], 2), page([], 2)] * 3)

    def test_malformed_inventory_blocks_without_retry(self):
        for result in ({'data': [None], 'totalRows': 1}, {'data': [], 'totalRows': '0'},
                       {'data': [], 'totalRows': True}, {'data': [{'mac': 'invalid'}], 'totalRows': 1}):
            with self.subTest(result=result), self.assertRaises(OmadaApiError):
                self.read([{'result': result}])
            self.assertEqual(self.client._request.call_count, 1)

    def test_transport_errors_are_not_converted_to_ambiguity(self):
        with self.assertRaises(OmadaTransportError):
            self.read([OmadaTransportError('Read uncertain')])

    def test_rename_survives_overlapping_readback_without_repeating_write(self):
        target = device(1, name='Old', model='ES208GP')
        updated = {**target, 'name': 'New'}
        peers = [device(i) for i in range(2, 1002)]
        self.client._request = Mock(side_effect=[page([target], 1),
            page([updated] + peers[:999], 1001), page([updated], 1001),
            page([updated] + peers[:999], 1001), page(peers[999:], 1001)])
        self.client.get_switch_port_configuration = Mock(side_effect=[ports(), ports()])
        writer = Mock()
        model = SimpleNamespace(normalize_mac=lambda value: value.upper().replace(':', '-'),
                                device_state=lambda row: ('connected', 'Connected'))
        service = OmadaProvisioningServices(model, Mock(), reader=self.client, writer=writer, sleep=Mock())
        self.assertIn('Renamed and verified', service.rename_switch({'site_id': 'site', 'switch_mac': target['mac'], 'unit': 'New'}))
        writer.rename_device.assert_called_once_with('site', target['mac'], 'New', kind='switch', agile=True)
        self.assertEqual(self.client.get_switch_port_configuration.call_count, 2)

    def test_ambiguous_preflight_never_submits_a_rename(self):
        target = device(1)
        self.client._request = Mock(return_value=page([target, target], 2))
        writer = Mock()
        service = OmadaProvisioningServices(Mock(), Mock(), reader=self.client, writer=writer)
        with self.assertRaisesRegex(OmadaApiError, 'MAC is ambiguous'):
            service.rename_switch({'site_id': 'site', 'switch_mac': target['mac'], 'unit': 'New'})
        writer.rename_device.assert_not_called()


if __name__ == '__main__':
    unittest.main()
