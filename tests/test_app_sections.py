from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_app_safety import module


class AppSectionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='app-sections-tests-')
        self.previous=module.DB_PATH
        module.DB_PATH=str(Path(self.temp.name)/'queue.sqlite3')
        module.initialize_db()
        module.app.config.update(TESTING=True,SECRET_KEY='section-test-key',CAPABILITY_CHECKER=None)
        self.client=module.app.test_client()
        self.block=patch('requests.Session.request',side_effect=AssertionError('No controller access in tests'))
        self.block.start()

    def tearDown(self):
        manager=module._PROVISIONERS.pop(module.DB_PATH,None)
        if manager:manager.pool.shutdown(wait=True)
        module.app.config['CAPABILITY_CHECKER']=None
        module.DB_PATH=self.previous
        self.block.stop();self.temp.cleanup()

    def test_provisioning_and_wireless_are_distinct_blueprints(self):
        self.assertIn('provisioning',module.app.blueprints)
        self.assertIn('wireless',module.app.blueprints)
        policies=module.app.extensions['section_policies']
        self.assertEqual(policies['provisioning.start_all_provisioning'],('provisioning','provisioning.run'))
        self.assertEqual(policies['start_all_provisioning'],policies['provisioning.start_all_provisioning'])
        self.assertEqual(policies['wireless.wireless_target_apply'],('wireless','wireless.manage'))

    def test_top_navigation_and_provisioning_tabs_are_separate(self):
        for path in ('/provisioning/','/provisioning/summary','/','/summary'):
            page=self.client.get(path)
            self.assertEqual(page.status_code,200)
            self.assertIn(b'aria-label="Main sections"',page.data)
            self.assertIn(b'aria-label="Provisioning views"',page.data)
            self.assertIn(b'data-view="queue"',page.data)
            self.assertIn(b'data-view="summary"',page.data)
            self.assertIn(b'href="/provisioning/" aria-current="page"',page.data)
        wireless=self.client.get('/wireless')
        self.assertEqual(wireless.status_code,200)
        self.assertNotIn(b'aria-label="Provisioning views"',wireless.data)
        self.assertIn(b'href="/wireless" aria-current="page"',wireless.data)

    def test_wireless_only_policy_hides_provisioning_and_denies_both_url_forms(self):
        module.app.config['CAPABILITY_CHECKER']=lambda cap:cap.startswith('wireless.')
        response=self.client.get('/wireless')
        self.assertEqual(response.status_code,200)
        self.assertNotIn(b'href="/provisioning/"',response.data)
        with patch.object(module,'get_provisioner') as queue,patch.object(module,'OmadaClient') as reader:
            for path in ('/provisioning/','/provisioning/summary','/','/summary'):
                self.assertEqual(self.client.get(path).status_code,403)
            for path in ('/provisioning/queue/provision-all','/queue/provision-all',
                         '/provisioning/queue/1/apply-switch-vlans','/queue/1/apply-switch-vlans'):
                self.assertEqual(self.client.post(path).status_code,403)
            queue.assert_not_called();reader.assert_not_called()

    def test_view_only_wireless_policy_hides_edit_controls_and_blocks_writes(self):
        from test_site_wireless import SiteController
        controller=SiteController()
        module.app.config['CAPABILITY_CHECKER']=lambda cap:cap=='wireless.view'
        self.client.get('/wireless')
        with self.client.session_transaction() as session:token=session['csrf_token']
        with patch.object(module,'OmadaClient',return_value=controller):
            response=self.client.post('/wireless/site-load',data={'csrf_token':token,'site_id':'site'})
        self.assertEqual(response.status_code,200)
        self.assertIn(b'Read-only access',response.data)
        self.assertNotIn(b'Enable Wi-Fi',response.data)
        self.assertNotIn(b'Edit SSID / password',response.data)
        for path in ('/wireless/target/1/apply','/wireless/1/apply'):
            self.assertEqual(self.client.post(path).status_code,403)
        self.assertEqual(controller.writes,[])

    def test_policy_errors_fail_closed(self):
        def broken(_):raise RuntimeError('No user context')
        module.app.config['CAPABILITY_CHECKER']=broken
        self.assertEqual(self.client.get('/wireless').status_code,403)
        self.assertEqual(self.client.post('/queue/provision-all').status_code,403)

    def test_future_sections_get_independent_capability_namespaces(self):
        from app_sections import capability_for
        self.assertEqual(capability_for('replacement','preview',{'GET'}),'replacement.view')
        self.assertEqual(capability_for('replacement','replace',{'POST'}),'replacement.manage')
        self.assertEqual(capability_for('monitoring','status',{'GET'}),'monitoring.view')
        self.assertEqual(capability_for('replacement','replace'),'replacement.manage')
        self.assertEqual(capability_for('wireless','new_write_handler',{'POST'}),'wireless.manage')

    def test_old_101_cache_is_unprotected_and_requires_a_fresh_status_read(self):
        with module.db_connection() as db:
            db.execute("""INSERT INTO site_wireless(site_id,site_name,ap_mac,ap_name,ssid_id,protected,can_toggle,can_edit,revision)
                VALUES ('site','Bayswater','11-22-33-44-55-66','BLDG-2_APT-101_AP','ssid',1,0,0,'old-revision')""")
        module.initialize_db();module.initialize_db()
        with module.db_connection() as db:row=dict(db.execute('SELECT * FROM site_wireless').fetchone())
        self.assertEqual(row['protected'],0)
        self.assertEqual(row['revision'],'')
        self.assertNotIn('Protected',row['message'])


if __name__=='__main__':unittest.main()
