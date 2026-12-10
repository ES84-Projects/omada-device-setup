from copy import deepcopy
import threading
import unittest
from unittest.mock import patch

from profile_inventory import collect
from omada_api import OmadaApiError


class InventoryTests(unittest.TestCase):
    def setUp(self):
        p=patch('requests.Session.request',side_effect=AssertionError('No live controller access'))
        p.start();self.addCleanup(p.stop)

    def test_parallel_audit_uses_distinct_clients_and_complete_fresh_results(self):
        clients=[];guard=threading.Lock()
        class Reader:
            def __init__(self):
                self.owner=threading.get_ident()
                with guard:clients.append(self)
            def list_site_devices(self,site):return [{'type':'ap','mac':'11-22-33-44-55-66'}]
            def list_ssids(self,site,group):
                if threading.get_ident()!=self.owner:raise AssertionError('Shared request session')
                return [{'ssidId':group+'-ssid'}]
            def get_ap_detail(self,site,mac):
                if threading.get_ident()!=self.owner:raise AssertionError('Shared request session')
                return {'wlanId':'group'}
        result=collect(Reader(),'site',[{'wlanId':'group'},{'wlanId':'other'}],worker_factory=Reader)
        self.assertEqual(set(result['ssids']),{'group','other'})
        self.assertEqual(set(result['aps']),{'11-22-33-44-55-66'})
        self.assertGreaterEqual(len(clients),3)
        result['ssids']['group'][0]['ssidId']='modified'
        fresh=collect(Reader(),'site',[{'wlanId':'group'}],worker_factory=Reader)
        self.assertEqual(fresh['ssids']['group'][0]['ssidId'],'group-ssid')

    def test_any_failed_read_blocks_complete_audit(self):
        class Reader:
            def list_site_devices(self,site):return []
            def list_ssids(self,site,group):raise OmadaApiError('unreadable')
        with self.assertRaises(OmadaApiError):collect(Reader(),'site',[{'wlanId':'group'}],worker_factory=Reader)

    def test_duplicate_inventory_rejected_before_read_batch(self):
        class Reader:
            def list_site_devices(self,site):return [{'type':'ap','mac':'11-22-33-44-55-66'}]*2
        with self.assertRaises(OmadaApiError):collect(Reader(),'site',[{'wlanId':'group'}],worker_factory=Reader)


if __name__=='__main__':unittest.main()
