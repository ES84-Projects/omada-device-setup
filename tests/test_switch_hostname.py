from copy import deepcopy
import unittest
from unittest.mock import Mock

from omada_api import OmadaApiError, OmadaClient, OmadaWriteClient
from switch_hostname import inspect_switch_hostname, HOSTNAME_UNAVAILABLE


JOB = {'site_name': 'Test', 'site_id': 'site', 'building': '3', 'apartment': '213',
       'switch_mac': 'AA-BB-CC-DD-EE-FF', 'unit': 'BLDG-3_APT-213', 'uplink_port': '1'}


class Controller:
    def __init__(self):
        self.device = {'mac': JOB['switch_mac'], 'type': 'switch', 'status': 1,
                       'detailStatus': 14, 'model': 'ES208GP v1.0', 'firmwareVersion': '1.0.6 Build current'}
        self.settings = {'mac': JOB['switch_mac'], 'site': 'site', 'mvlanNetworkId': 'mgmt102',
                         'ipSetting': {'mode': 'dhcp', 'fallback': True, 'fallbackIp': '192.168.0.1'}}
        self.calls = []
        # Reproduce the previous false positive: generic read-back echoes the
        # desired hostname, but the actual Agile management settings omit it.
        self.list_switch_interfaces = Mock(return_value=[{'ip': {'option12': JOB['unit']}}])

    def list_site_devices(self, *_):
        self.calls.append('inventory GET')
        return [deepcopy(self.device)]

    def get_switch_management_settings(self, *_):
        self.calls.append('Agile settings GET')
        return deepcopy(self.settings)


class HostnameTests(unittest.TestCase):
    def test_generic_interface_echo_is_not_a_success(self):
        controller = Controller()
        state, message = inspect_switch_hostname(controller, JOB)
        self.assertEqual(state, 'unavailable')
        self.assertEqual(message, HOSTNAME_UNAVAILABLE)
        controller.list_switch_interfaces.assert_not_called()
        self.assertEqual(controller.calls, ['inventory GET', 'Agile settings GET'])

    def test_effective_match_is_only_observed_not_lease_verified(self):
        controller = Controller()
        controller.settings['ipSetting']['option12'] = JOB['unit']
        state, message = inspect_switch_hostname(controller, JOB)
        self.assertEqual(state, 'observed')
        self.assertIn('lease hostname has not been verified', message)
        self.assertIn('No switch settings were changed', message)

    def test_effective_mismatch_does_not_write(self):
        controller = Controller()
        controller.settings['ipSetting']['option12'] = 'ES208GP'
        state, message = inspect_switch_hostname(controller, JOB)
        self.assertEqual(state, 'mismatch')
        self.assertIn('ES208GP', message)
        self.assertEqual(controller.calls, ['inventory GET', 'Agile settings GET'])

    def test_reverted_setting_is_not_cached_as_observed(self):
        controller = Controller()
        controller.settings['ipSetting']['option12'] = JOB['unit']
        self.assertEqual(inspect_switch_hostname(controller, JOB)[0], 'observed')
        del controller.settings['ipSetting']['option12']
        self.assertEqual(inspect_switch_hostname(controller, JOB)[0], 'unavailable')

    def test_upgrading_or_configuring_device_is_not_reported_as_observed(self):
        for detail in (10, 11, 12, None):
            controller = Controller()
            controller.device['detailStatus'] = detail
            with self.assertRaisesRegex(OmadaApiError, 'finish upgrading/configuring'):
                inspect_switch_hostname(controller, JOB)
            self.assertEqual(controller.calls, ['inventory GET'])

    def test_identity_and_static_addressing_errors_are_rejected(self):
        for field, value in (('site', 'other-site'), ('mac', '11-22-33-44-55-66'),
                             ('ipSetting', None), ('ipSetting', {'mode': 'static'})):
            controller = Controller()
            controller.settings[field] = value
            with self.assertRaises(OmadaApiError):
                inspect_switch_hostname(controller, JOB)

    def test_incomplete_saved_identity_is_rejected_before_read(self):
        controller = Controller()
        with self.assertRaises(OmadaApiError):
            inspect_switch_hostname(controller, dict(JOB, site_id=''))
        self.assertEqual(controller.calls, [])

    def test_ineffective_generic_interface_writer_was_removed(self):
        self.assertFalse(hasattr(OmadaWriteClient, 'modify_switch_interface'))

    def api_reader(self, payload):
        reader = object.__new__(OmadaClient)
        reader.base_url = 'https://controller'
        reader.omadac_id = 'controller-id'
        reader.timeout = 30
        reader.verify_tls = True
        reader._web_csrf_token = 'test-only-token'
        reader._login_web_api = Mock()
        reader._parse_web_response = Mock()
        reader._web_session = Mock()
        reader._web_session.get.return_value.json.return_value = payload
        return reader

    def test_api_reads_actual_agile_resource_and_filters_unrelated_fields(self):
        result = dict(Controller().settings, unrelatedSensitiveField='do-not-return')
        reader = self.api_reader({'errorCode': 0, 'result': result})
        settings = reader.get_switch_management_settings('site', JOB['switch_mac'])
        self.assertEqual(settings, Controller().settings)
        self.assertEqual(reader._web_session.get.call_args.args[0],
                         'https://controller/controller-id/api/v2/sites/site/switches/es/AA-BB-CC-DD-EE-FF')
        reader._web_session.put.assert_not_called()
        reader._web_session.post.assert_not_called()
        reader._web_session.patch.assert_not_called()

    def test_api_rejected_or_partial_response_is_not_a_hostname_check(self):
        for payload in ({'errorCode': -1001, 'msg': 'unsafe-body', 'result': {}},
                        {'result': Controller().settings}, {'errorCode': 0, 'result': []}):
            reader = self.api_reader(payload)
            with self.assertRaises(OmadaApiError) as caught:
                reader.get_switch_management_settings('site', JOB['switch_mac'])
            self.assertNotIn('unsafe-body', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
