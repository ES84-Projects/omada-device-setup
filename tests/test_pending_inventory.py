"""Pending visibility must use provisioning auth without configuration operations."""

import unittest
from unittest.mock import Mock, patch

from omada_api import OmadaApiError, OmadaClient, OmadaPendingReader


class PendingInventoryTests(unittest.TestCase):
    def setUp(self):
        guard = patch('requests.Session.request', side_effect=AssertionError('No live controller access in tests'))
        guard.start()
        self.addCleanup(guard.stop)
        self.auth = Mock()
        self.auth.omadac_id = 'controller'
        self.auth.last_api_error_meta = {}
        self.auth.last_response_meta = {'status_code':200}
        self.record = {'mac':'02-00-00-00-00-01','name':'02-00-00-00-00-01','type':'switch','status':2}
        self.auth._send.return_value = {'result':{'data':[self.record],'totalRows':1}}

    def reader(self):
        reader = object.__new__(OmadaPendingReader)
        reader.auth = self.auth
        return reader

    def test_pending_and_global_reads_use_provisioning_get_only_and_cache_auth(self):
        client = object.__new__(OmadaClient)
        client.omadac_id = 'controller'
        client._pending_reader = None
        client._get_pages = Mock(side_effect=AssertionError('Viewer inventory must not be used for pending devices'))
        with patch('omada_api.OmadaWriteClient', return_value=self.auth) as auth_factory:
            self.assertEqual(client.list_pending_devices('site'), [self.record])
            self.assertEqual(client.list_unassigned_devices(), [self.record])
        auth_factory.assert_called_once_with()
        self.assertEqual([call.args[0] for call in self.auth._send.call_args_list], ['GET','GET'])
        self.assertEqual(self.auth._send.call_args_list[0].args[1], '/openapi/v1/controller/sites/site/grid/devices/pending')
        self.assertEqual(self.auth._send.call_args_list[1].args[1], '/openapi/v1/controller/devices/unknown-devices')
        self.auth._write.assert_not_called()
        self.assertEqual(client.last_response_meta, {'status_code':200})

    def test_nonpending_paths_are_rejected_without_sending_any_request(self):
        for path in (
            '/openapi/v1/controller/sites/site/devices/mac/start-adopt',
            '/openapi/v1/controller/sites/site/devices',
            '/openapi/v1/controller/sites/a/b/grid/devices/pending',
            '/openapi/v1/controller/sites/site?x=1/grid/devices/pending',
            '/openapi/v1/other/devices/unknown-devices',
        ):
            with self.subTest(path=path), self.assertRaises(OmadaApiError):
                self.reader().read_inventory(path)
        self.auth._send.assert_not_called()

    def test_server_clamped_page_size_does_not_hide_later_pending_switch(self):
        first = {'mac':'AA-BB-CC-DD-EE-01','type':'switch','status':2}
        self.auth._send.side_effect = [
            {'result':{'data':[first],'totalRows':2}},
            {'result':{'data':[self.record],'totalRows':2}},
        ]
        rows = self.reader().read_inventory('/openapi/v1/controller/devices/unknown-devices')
        self.assertEqual(rows, [first,self.record])
        self.assertEqual([call.kwargs['params']['page'] for call in self.auth._send.call_args_list], [1,2])

    def test_repeated_page_is_an_error_instead_of_a_false_duplicate_match(self):
        self.auth._send.return_value = {'result':{'data':[self.record],'totalRows':2}}
        with self.assertRaisesRegex(OmadaApiError, 'pagination did not advance'):
            self.reader().read_inventory('/openapi/v1/controller/devices/unknown-devices')

    def test_incomplete_or_malformed_inventory_never_looks_like_complete_absence(self):
        for response in ({}, {'result':[]}, {'result':{'data':[],'totalRows':1}}, {'result':{'data':[None]}}, {'result':{'data':[],'totalRows':'bad'}}):
            self.auth._send.return_value = response
            with self.subTest(response=response), self.assertRaises(OmadaApiError):
                self.reader().read_inventory('/openapi/v1/controller/devices/unknown-devices')

    def test_empty_complete_pending_inventory_is_allowed(self):
        self.auth._send.return_value = {'result':{'data':[],'totalRows':0}}
        self.assertEqual(self.reader().read_inventory('/openapi/v1/controller/devices/unknown-devices'), [])

    def test_auth_failure_does_not_fall_back_to_silently_empty_viewer_data(self):
        client = object.__new__(OmadaClient)
        client.omadac_id = 'controller'
        client._pending_reader = None
        client._get_pages = Mock()
        with patch('omada_api.OmadaWriteClient', side_effect=OmadaApiError('Configure provisioning API credentials')):
            with self.assertRaisesRegex(OmadaApiError, 'provisioning API credentials'):
                client.list_pending_devices('site')
        client._get_pages.assert_not_called()

    def test_pending_error_metadata_reaches_normal_discovery_error_handler(self):
        client = object.__new__(OmadaClient)
        client.omadac_id = 'controller'
        client._pending_reader = self.reader()
        self.auth.last_api_error_meta = {'error_code':-1001}
        self.auth._send.side_effect = OmadaApiError('Request rejected')
        with self.assertRaises(OmadaApiError):
            client.list_unassigned_devices()
        self.assertEqual(client.last_api_error_meta, {'error_code':-1001})


if __name__ == '__main__':
    unittest.main()
