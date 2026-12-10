import unittest
from unittest.mock import Mock

from ap_discovery import ApLink, select_ap_evidence, topology_ap_links
from omada_api import OmadaApiError, OmadaClient, _TOPOLOGY_CACHE


SW='AA-BB-CC-DD-EE-01'
AP='11-22-33-44-55-01'
OTHER='11-22-33-44-55-02'


def tree(port='8'):
    return {'topologyArray':[{'mac':SW,'type':'switch','disconnected':False,'successors':[
        {'mac':AP,'type':'ap','disconnected':False,'wiredUpInfo':{'upLinkPort':{'port':port}}}]}]}


class TopologyTests(unittest.TestCase):
    def test_forward_link_uses_switch_port_not_ap_port(self):
        topology=tree()
        topology['topologyArray'][0]['successors'][0]['wiredUpInfo']['port']={'port':'1'}
        self.assertEqual(topology_ap_links(topology),{ApLink(SW,AP,8)})

    def test_screenshot_reverse_pending_switch_is_mac_candidate_without_port(self):
        topology={'topologyArray':[{'mac':AP,'type':'ap','successors':[
            {'mac':SW,'type':'other','omadaDeviceType':'switch','status':20,'wiredUpInfo':{}}]}]}
        links=topology_ap_links(topology)
        self.assertEqual(links,{ApLink(SW,AP,None)})
        records,proven,error=select_ap_evidence(SW,{},links)
        self.assertEqual(set(records),{AP});self.assertFalse(proven);self.assertFalse(error)

    def test_reverse_reported_port_belongs_to_switch_child(self):
        topology={'topologyArray':[{'mac':AP,'type':'ap','successors':[
            {'mac':SW,'type':'switch','wiredUpInfo':{'port':{'port':'8'},'upLinkPort':{'port':'1'}}}]}]}
        self.assertEqual(topology_ap_links(topology),{ApLink(SW,AP,8)})

    def test_indirect_descendant_is_not_associated_with_ancestor(self):
        topology=tree()
        ap=topology['topologyArray'][0]['successors'][0]
        topology['topologyArray'][0]['successors']=[{'type':'other','mac':OTHER,'successors':[ap]}]
        self.assertEqual(topology_ap_links(topology),set())

    def test_wireless_disconnected_blocked_and_group_links_are_excluded(self):
        for change in ({'wirelessUpInfo':{'signal':10}},{'disconnected':True},{'stackGroup':True},{'macList':[AP]}):
            topology=tree();topology['topologyArray'][0]['successors'][0].update(change)
            with self.subTest(change=change):self.assertEqual(topology_ap_links(topology),set())
        topology=tree();topology['topologyArray'][0]['successors'][0]['wiredUpInfo']['blocked']=True
        self.assertEqual(topology_ap_links(topology),set())

    def test_bad_reported_port_is_not_downgraded_to_unreported_candidate(self):
        for endpoint in ({'port':'999'},{'port':'8','standardPort':'1/0/1'},{'port':'8','lagId':'lag1'}):
            topology=tree();topology['topologyArray'][0]['successors'][0]['wiredUpInfo']['upLinkPort']=endpoint
            with self.subTest(endpoint=endpoint):self.assertEqual(topology_ap_links(topology),set())

    def test_only_one_of_four_aps_on_port8_is_selected(self):
        links={ApLink(SW,AP,8),*[ApLink(SW,f'11-22-33-44-55-0{n}',1) for n in range(2,5)]}
        records,proven,error=select_ap_evidence(SW,{},links)
        self.assertEqual(set(records),{AP});self.assertTrue(proven);self.assertFalse(error)

    def test_two_unreported_links_remain_ambiguous(self):
        records,proven,error=select_ap_evidence(SW,{}, {ApLink(SW,AP,None),ApLink(SW,OTHER,None)})
        self.assertEqual(len(records),2);self.assertFalse(proven)

    def test_wrong_port_never_becomes_candidate(self):
        self.assertEqual(select_ap_evidence(SW,{}, {ApLink(SW,AP,1)}),({},False,''))

    def test_contradictory_evidence_and_multiple_switches_block_matching(self):
        for links in ({ApLink(SW,AP,1)},{ApLink(OTHER,AP,8)}):
            records,proven,error=select_ap_evidence(SW,{AP:{'mac':AP}},links)
            self.assertFalse(records);self.assertTrue(error)
        self.assertTrue(select_ap_evidence(SW,{}, {ApLink(SW,AP,None),ApLink(OTHER,AP,None)})[2])
        self.assertTrue(select_ap_evidence(SW,{}, {ApLink(SW,AP,None),ApLink(SW,AP,1)})[2])

    def test_same_ap_from_multiple_sources_deduplicates(self):
        records,proven,error=select_ap_evidence(SW,{AP:{'mac':AP}}, {ApLink(SW,AP,8)})
        self.assertEqual(len(records),1);self.assertTrue(proven);self.assertFalse(error)

    def test_malformed_topology_is_not_silently_empty(self):
        for value in (None,{}, {'topologyArray':[None]}, {'topologyArray':[{'successors':'bad'}]}):
            with self.subTest(value=value),self.assertRaises(OmadaApiError):topology_ap_links(value)

    def test_topology_read_uses_required_connected_filter_and_shared_cache(self):
        _TOPOLOGY_CACHE.clear()
        client=object.__new__(OmadaClient)
        client.base_url='https://fixture';client.omadac_id='controller';client.client_id='viewer'
        client._access_token=Mock(return_value='fake-token')
        client._request=Mock(return_value={'result':tree()})
        self.assertEqual(client.get_site_topology('site'),tree())
        self.assertEqual(client.get_site_topology('site'),tree())
        client._request.assert_called_once_with('GET','https://fixture/openapi/v3/controller/sites/site/topology',params={'filters.deviceStatus':'0'},token='fake-token')
        client.get_site_topology('site',fresh=True)
        self.assertEqual(client._request.call_count,2)
        _TOPOLOGY_CACHE.clear()


if __name__=='__main__':unittest.main()
