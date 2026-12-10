from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import requests

from controller_coordination import site_configuration_lock
from omada_api import OmadaApiError, OmadaClient, OmadaTransportError, OmadaWriteClient, read_transport
from resident_network import ensure_resident_network
from test_resident_network import NetworkController, vlan_values
from test_switch_vlans import Controller, plan
from switch_vlans import execute_switch_plan


class CoordinationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='coordination-tests-')
        self.addCleanup(self.temp.cleanup)
        self.locks=Path(self.temp.name)/'locks'
        patched=patch('controller_coordination.LOCK_DIRECTORY',self.locks)
        patched.start();self.addCleanup(patched.stop)

    def test_site_gate_coordinates_real_processes_and_keeps_other_sites_free(self):
        script='''
import sys
from pathlib import Path
import controller_coordination as coordination
coordination.LOCK_DIRECTORY=Path(sys.argv[1])
with coordination.site_configuration_lock(sys.argv[2],on_wait=lambda:print('waiting',flush=True)):
    print('entered',flush=True)
    sys.stdin.readline()
'''
        children=[]
        def start(site):
            process=subprocess.Popen([sys.executable,'-c',script,str(self.locks),site],
                cwd=Path(__file__).resolve().parents[1],stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            children.append(process)
            messages=queue.Queue()
            def read():
                for line in process.stdout:messages.put(line.strip())
            threading.Thread(target=read,daemon=True).start()
            return process,messages
        def release(process):
            process.stdin.write('\n');process.stdin.flush()
            self.assertEqual(process.wait(timeout=5),0)
        try:
            with site_configuration_lock('shared-process-site'):
                same,events=start('shared-process-site')
                self.assertEqual(events.get(timeout=5),'waiting')
                other,other_events=start('independent-process-site')
                self.assertEqual(other_events.get(timeout=5),'entered')
                release(other)
            self.assertEqual(events.get(timeout=5),'entered')
            release(same)
        finally:
            for process in children:
                if process.poll() is None:
                    process.terminate();process.wait(timeout=5)
                for pipe in (process.stdin,process.stdout,process.stderr):pipe.close()

    def test_os_releases_site_gate_when_owning_process_exits(self):
        script='''
import os,sys
from pathlib import Path
import controller_coordination as coordination
coordination.LOCK_DIRECTORY=Path(sys.argv[1])
with coordination.site_configuration_lock('crash-site'):
    os._exit(0)
'''
        result=subprocess.run([sys.executable,'-c',script,str(self.locks)],
            cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True,timeout=5)
        self.assertEqual(result.returncode,0)
        with site_configuration_lock('crash-site'):pass

    def test_unavailable_lock_storage_stops_before_configuration(self):
        self.locks.write_text('not a directory')
        entered=Mock()
        with self.assertRaisesRegex(OmadaApiError,'shared local configuration lock'):
            with site_configuration_lock('site'):entered()
        entered.assert_not_called()

    def test_network_candidate_audit_and_other_unit_port_writes_cannot_overlap(self):
        network=NetworkController();switch=Controller()
        network.get_switch_port_configuration=switch.get_switch_port_configuration
        in_check=threading.Event();release=threading.Event();port_started=threading.Event();errors=[]
        def staged(result):
            result['affectedDeviceList']=[{'mac':'AA-BB-CC-DD-EE-FF','type':'switch','ports':[{'id':1,'enable':False}]}]
            in_check.set();release.wait(3)
        network.on_check=staged
        def create():
            try:ensure_resident_network(network,lambda:network,'race-site',1045,'Unit',vlan_values=vlan_values,sleep=lambda _:None)
            except Exception as exc:errors.append(exc)
        def ports():
            port_started.set()
            try:execute_switch_plan(switch,switch,'race-site','mac',plan(),sleep=lambda _:None)
            except Exception as exc:errors.append(exc)
        first=threading.Thread(target=create);second=threading.Thread(target=ports)
        try:
            first.start();self.assertTrue(in_check.wait(2))
            second.start();self.assertTrue(port_started.wait(2))
            # The second unit is ready, but cannot mutate audited candidate ports.
            self.assertFalse(release.wait(.1));self.assertEqual(switch.calls,[])
        finally:
            release.set();first.join(4);second.join(4)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors,[])
        self.assertEqual(len(network.confirmed),1);self.assertEqual(len(switch.calls),8)

    def test_gate_is_reentrant_releases_on_failure_and_does_not_block_other_sites(self):
        entered=threading.Event()
        def other():
            with site_configuration_lock('other-site'):entered.set()
        with self.assertRaises(RuntimeError):
            with site_configuration_lock('one-site'):
                with site_configuration_lock('one-site'):
                    thread=threading.Thread(target=other);thread.start()
                    self.assertTrue(entered.wait(1));thread.join(1)
                    raise RuntimeError('test failure')
        with site_configuration_lock('one-site'):pass

    def test_read_timeout_retries_once_with_spacing(self):
        request=Mock(side_effect=[requests.exceptions.Timeout(), 'read-result'])
        with patch('omada_api.time.sleep') as sleep:
            self.assertEqual(read_transport(request,'url'),'read-result')
        self.assertEqual(request.call_count,2);sleep.assert_called_once_with(2)

    def test_tls_failure_is_not_retried(self):
        request=Mock(side_effect=requests.exceptions.SSLError())
        with self.assertRaises(requests.exceptions.SSLError):read_transport(request,'url')
        request.assert_called_once()

    def test_write_transport_timeout_is_not_replayed(self):
        client=object.__new__(OmadaWriteClient)
        client.base_url='https://fixture';client.timeout=60;client.verify_tls=True
        client._access_token=Mock(return_value='fake');client.session=Mock()
        client.session.request.side_effect=requests.exceptions.Timeout()
        with self.assertRaisesRegex(OmadaTransportError,'60 second timeout'):
            client._send('PATCH','/fixture',json={'name':'Unit'})
        client.session.request.assert_called_once()

    def test_auth_post_timeout_is_not_replayed_as_if_it_were_a_read(self):
        client=object.__new__(OmadaClient)
        client.timeout=30;client.verify_tls=True;client.session=Mock()
        client.session.request.side_effect=requests.exceptions.Timeout()
        with self.assertRaises(OmadaTransportError):client._request('POST','https://fixture/token')
        client.session.request.assert_called_once()


if __name__=='__main__':unittest.main()
