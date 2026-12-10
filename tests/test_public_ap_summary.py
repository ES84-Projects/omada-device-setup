"""Public AP completion archives are local history, never controller rechecks."""
from contextlib import contextmanager
from unittest.mock import patch

from omada_api import OmadaApiError
import test_ap_profiles as fixtures

MAC=fixtures.MAC
module=fixtures.module


class PublicSummaryTests(fixtures.Fixture):
    def setUp(self):
        super().setUp()
        self.client=module.app.test_client();self.client.get('/public-aps')
        with self.client.session_transaction() as session:self.token=session['csrf_token']
        self.read=patch.object(module,'OmadaClient',return_value=self.controller);self.read.start()
        self.write=patch.object(module,'OmadaWriteClient',return_value=self.controller);self.write.start()
        self.addCleanup(self.read.stop);self.addCleanup(self.write.stop)
    post=fixtures.ProfileRouteTests.post
    import_ap=fixtures.ProfileRouteTests.import_ap

    def seed(self,status='verified'):
        row=self.import_ap()
        with module.db_connection() as db:
            db.execute("UPDATE public_ap_jobs SET status=?,message='Profile, overrides and name verified.',updated_at='2026-12-10T15:00:00+00:00' WHERE id=?",(status,row))
        return row

    def snapshot(self):
        with module.db_connection() as db:
            return {table:[tuple(row) for row in db.execute('SELECT * FROM '+table)] for table in
                ('public_ap_jobs','ap_action_journal','ap_profile_bindings','ap_profile_previews',
                 'unit_jobs','provision_runs','provision_events','provision_queue_control')}

    def test_existing_verified_rows_are_hidden_from_work_and_visible_in_summary(self):
        row=self.seed();before=self.snapshot()
        with patch.object(module,'OmadaClient') as reader,patch.object(module,'OmadaWriteClient') as writer:
            work=self.client.get('/public-aps');summary=self.client.get('/public-aps/summary')
            reader.assert_not_called();writer.assert_not_called()
        self.assertNotIn(b'class="public-ap-row"',work.data)
        self.assertIn(f'data-public-ap-id="{row}"'.encode(),summary.data)
        for text in (b'Pool_AP_445566',MAC.encode(),b'Public area',b'2026-12-10T15:00:00+00:00',b'not a live controller check'):
            self.assertIn(text,summary.data)
        self.assertEqual(before,self.snapshot())

    def test_only_verified_status_is_archived(self):
        self.seed('saved')
        statuses=('pending','adopting','adopted','reviewed','applying','needs_review','verified')
        with module.db_connection() as db:
            for i,status in enumerate(statuses,1):
                db.execute("INSERT INTO public_ap_jobs(site_id,site_name,ap_mac,ap_name,target_id,target_name,status,created_at,updated_at) VALUES ('site','Test',?,?,'public','Public area',?,'test','test')",
                    (f'02-00-00-00-00-{i:02X}',f'Test_AP_{i}',status))
        work=self.client.get('/public-aps');summary=self.client.get('/public-aps/summary')
        self.assertEqual(work.data.count(b'class="public-ap-row"'),7)
        self.assertEqual(summary.data.count(b'class="public-ap-completion"'),1)
        self.assertIn(b'data-public-ap-count="summary">1',work.data)
        self.assertIn(b'data-public-ap-count="work">7',summary.data)

    def test_stale_review_adopt_apply_and_remove_cannot_change_archived_history(self):
        row=self.seed();before=self.snapshot()
        with patch.object(module,'OmadaClient') as reader,patch.object(module,'OmadaWriteClient') as writer:
            for action in ('review','adopt','apply','remove'):
                response=self.post(f'/public-aps/{row}/{action}',profile_id='other',preview_token='old')
                self.assertEqual(response.status_code,200)
                self.assertIn(b'id="public-ap-action-result"',response.data)
                self.assertIn(b'data-state="verified"',response.data)
                self.assertEqual(before,self.snapshot())
            reader.assert_not_called();writer.assert_not_called()

    def test_verified_state_is_rechecked_after_waiting_for_configuration_lock(self):
        row=self.seed('reviewed')
        @contextmanager
        def complete_while_waiting(*args):
            with module.db_connection() as db:db.execute("UPDATE public_ap_jobs SET status='verified' WHERE id=?",(row,))
            yield
        with patch.object(module,'profile_password_window',side_effect=complete_while_waiting),patch.object(module,'OmadaClient') as reader:
            response=self.post(f'/public-aps/{row}/apply',preview_token='stale')
            reader.assert_not_called()
        self.assertIn(b'data-state="verified"',response.data)
        with module.db_connection() as db:self.assertEqual(db.execute('SELECT status FROM public_ap_jobs').fetchone()[0],'verified')

    def test_failed_apply_stays_in_work_and_never_appears_in_summary(self):
        row=self.import_ap();self.post(f'/public-aps/{row}/review')
        with module.db_connection() as db:token=db.execute('SELECT preview_token FROM public_ap_jobs').fetchone()[0]
        with patch('ap_profiles.apply_profile',side_effect=OmadaApiError('Unconfirmed result')):
            response=self.post(f'/public-aps/{row}/apply',preview_token=token)
        self.assertIn(b'data-state="needs_review"',response.data)
        self.assertNotIn(b'class="public-ap-completion"',self.client.get('/public-aps/summary').data)

    def test_archived_rows_still_block_duplicate_import(self):
        self.seed();before=self.snapshot()
        response=self.post('/public-aps/import',csv_text=f'Test,Pool_AP,{MAC}')
        self.assertIn(b'including Summary',response.data);self.assertEqual(before,self.snapshot())

    def test_summary_is_view_only_and_has_no_controller_or_delete_controls(self):
        self.seed();module.app.config['CAPABILITY_CHECKER']=lambda cap:cap=='public_aps.view'
        response=self.client.get('/public-aps/summary')
        self.assertEqual(response.status_code,200)
        self.assertIn(b'aria-current="page">Summary',response.data)
        self.assertNotIn(b'method="post"',response.data)
        self.assertNotIn(b'Apply profile',response.data)
        self.assertNotIn(b'Remove local row',response.data)
        self.assertEqual(self.post('/public-aps/1/remove').status_code,403)
        module.app.config['CAPABILITY_CHECKER']=lambda cap:False
        self.assertEqual(self.client.get('/public-aps/summary').status_code,403)

    def test_csrf_is_still_required_for_stale_archived_forms(self):
        row=self.seed();before=self.snapshot()
        for action in ('review','adopt','apply','remove'):
            self.assertEqual(self.client.post(f'/public-aps/{row}/{action}').status_code,400)
        self.assertEqual(before,self.snapshot())

    def test_unfinished_local_removal_preserves_action_journal(self):
        row=self.seed('needs_review')
        with module.db_connection() as db:
            db.execute("INSERT INTO ap_action_journal(site_id,ap_mac,kind,request_digest,state,created_at,updated_at) VALUES ('site',?,'profile','test-digest','unconfirmed','test','test')",(MAC,))
        self.post(f'/public-aps/{row}/remove')
        with module.db_connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM public_ap_jobs').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM ap_action_journal').fetchone()[0],1)
