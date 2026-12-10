"""Factory-first adoption and narrowly bounded credential fallback, without networking."""

import os
import unittest
from unittest.mock import Mock, call, patch

from omada_api import OmadaApiError, OmadaTransportError, OmadaWriteClient
from omada_provisioner import OmadaProvisioningServices
from provisioning import ProvisioningWait
from test_app_safety import module, job


class SwitchAdoptionTests(unittest.TestCase):
    def setUp(self):
        for guard in (
            patch('requests.Session.request', side_effect=AssertionError('No live controller calls')),
            patch.dict(os.environ, {'DEFAULT_RESIDENT_WIFI_PASSWORD':'old-switch-test-key',
                                    'OMADA_SWITCH_ADOPT_USERNAME':'legacy-admin',
                                    'OMADA_ADOPT_TIMEOUT_SECONDS':'10'}),
        ):
            guard.start()
            self.addCleanup(guard.stop)
        self.pending={'mac':job()['switch_mac'], 'type':'switch', 'status':2}
        self.connected={**self.pending, 'status':1, 'detailStatus':14}
        self.reader=Mock()
        self.reader.list_site_devices.return_value=[]
        self.reader.list_pending_devices.return_value=[self.pending]
        self.writer=Mock()
        self.writer.get_adopt_result.return_value={'adoptErrorCode':-39003}
        self.events=Mock()
        self.service=OmadaProvisioningServices(module,self.events,reader=self.reader,writer=self.writer,sleep=Mock())

    def connect(self, pending=None, kind='switch'):
        return self.service._connect(job(),self.pending if pending is None else pending,kind,kind)

    def test_factory_switch_adoption_does_not_require_saved_password(self):
        for password in ('', 'replace-this-placeholder', 'old-switch-test-key'):
            with self.subTest(password_configured=bool(password)), patch.dict(os.environ,{'DEFAULT_RESIDENT_WIFI_PASSWORD':password}):
                self.writer.reset_mock()
                self.reader.list_site_devices.side_effect=[[],[self.connected]]
                self.writer.get_adopt_result.return_value={'adoptErrorCode':0}
                self.assertEqual(self.connect(),self.connected)
                self.writer.start_adopt_device.assert_called_once_with('site',self.pending['mac'])

    def test_confirmed_credential_rejection_gets_one_saved_credential_attempt(self):
        self.reader.list_site_devices.side_effect=[[],[],[],[self.connected]]
        self.writer.get_adopt_result.side_effect=[{'adoptErrorCode':-39003},{'adoptErrorCode':-39003},{'adoptErrorCode':0}]
        self.assertEqual(self.connect(),self.connected)
        self.assertEqual(self.writer.start_adopt_device.call_args_list,[
            call('site',self.pending['mac']),
            call('site',self.pending['mac'],password='old-switch-test-key',username='legacy-admin')])
        self.assertNotIn('old-switch-test-key',str(self.events.call_args_list))

    def test_saved_credentials_are_never_tried_more_than_once(self):
        with self.assertRaisesRegex(OmadaApiError,'credentials were rejected'):
            self.connect()
        self.assertEqual(self.writer.start_adopt_device.call_count,2)

    def test_other_failures_and_unknown_results_never_try_saved_credentials(self):
        for code in (-39002,-39004,-39005,-39329,0,None,-99999):
            with self.subTest(code=code):
                self.writer.reset_mock()
                self.writer.get_adopt_result.return_value={'adoptErrorCode':code}
                with self.assertRaises(OmadaApiError):
                    self.connect()
                self.writer.start_adopt_device.assert_called_once_with('site',self.pending['mac'])

    def test_rejected_defaults_without_fallback_setting_stop_cleanly(self):
        for password in ('','replace-this-placeholder'):
            with self.subTest(password=password),patch.dict(os.environ,{'DEFAULT_RESIDENT_WIFI_PASSWORD':password}):
                self.writer.reset_mock()
                with self.assertRaisesRegex(OmadaApiError,'credentials were rejected'):
                    self.connect()
                self.assertEqual(self.writer.start_adopt_device.call_count,1)

    def test_existing_in_progress_adoption_is_only_observed(self):
        for detail in (22,23):
            with self.subTest(detail=detail):
                self.writer.reset_mock()
                pending={**self.pending,'detailStatus':detail}
                self.reader.list_pending_devices.return_value=[pending]
                with self.assertRaises(ProvisioningWait):
                    self.connect(pending)
                self.writer.start_adopt_device.assert_not_called()

    def test_new_in_progress_adoption_blocks_fallback(self):
        self.reader.list_site_devices.side_effect=[[],[{**self.pending,'detailStatus':22}],[self.connected]]
        self.assertEqual(self.connect(),self.connected)
        self.assertEqual(self.writer.start_adopt_device.call_count,1)

    def test_connected_during_fallback_preflight_needs_no_second_request(self):
        self.reader.list_site_devices.side_effect=[[],[self.connected]]
        self.assertEqual(self.connect(),self.connected)
        self.assertEqual(self.writer.start_adopt_device.call_count,1)

    def test_fallback_requires_fresh_unique_pending_switch_in_selected_site(self):
        states=([],[{**self.pending,'status':0}],[{**self.pending,'siteId':'other-site'}],
                [{**self.pending,'mac':'AA-BB-CC-DD-EE-01'}],[{**self.pending,'type':'ap'}],
                [self.pending,self.pending])
        for records in states:
            with self.subTest(records=records):
                self.writer.reset_mock()
                self.reader.list_site_devices.side_effect=[[],records]
                self.reader.list_pending_devices.side_effect=[[self.pending],[]]
                with self.assertRaises(OmadaApiError):
                    self.connect()
                self.assertEqual(self.writer.start_adopt_device.call_count,1)

    def test_changed_rejection_result_blocks_fallback(self):
        self.reader.list_site_devices.side_effect=[[],[],[self.connected]]
        self.writer.get_adopt_result.side_effect=[{'adoptErrorCode':-39003},{'adoptErrorCode':0}]
        self.assertEqual(self.connect(),self.connected)
        self.assertEqual(self.writer.start_adopt_device.call_count,1)

    def test_uncertain_start_requests_are_never_replayed(self):
        for during_fallback in (False,True):
            with self.subTest(during_fallback=during_fallback):
                self.writer.reset_mock()
                uncertain=OmadaTransportError('Adoption response lost')
                self.writer.start_adopt_device.side_effect=[None,uncertain] if during_fallback else uncertain
                with self.assertRaises(OmadaTransportError):
                    self.connect()
                self.assertEqual(self.writer.start_adopt_device.call_count,2 if during_fallback else 1)

    def test_failed_readback_never_triggers_fallback(self):
        self.writer.get_adopt_result.side_effect=OmadaTransportError('Read failed')
        with self.assertRaises(OmadaTransportError):
            self.connect()
        self.assertEqual(self.writer.start_adopt_device.call_count,1)

    def test_ap_adoption_keeps_factory_path_without_switch_fallback(self):
        self.pending={**self.pending,'type':'ap'}
        self.reader.list_pending_devices.return_value=[self.pending]
        with self.assertRaisesRegex(OmadaApiError,'credentials were rejected'):
            self.connect(kind='ap')
        self.writer.start_adopt_device.assert_called_once_with('site',self.pending['mac'])

    def test_wire_factory_adoption_payload_is_empty_and_transport_remains_uncertain(self):
        writer=OmadaWriteClient.__new__(OmadaWriteClient)
        writer.omadac_id='controller'
        writer._write=Mock()
        writer.start_adopt_device('site',self.pending['mac'])
        self.assertEqual(writer._write.call_args.args[2],{})
        writer._write.side_effect=OmadaTransportError('Adoption response lost')
        with self.assertRaises(OmadaTransportError):
            writer.start_adopt_device('site',self.pending['mac'])


if __name__=='__main__':
    unittest.main()
