"""Bank deployment controls at the API, storage, routing, and driver boundaries."""
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings, tag
from django.utils import timezone

from monitor.auth import Perm, RoleCode, get_user_database_ids
from monitor.models import ApprovalRecord, AuditLog, ReportRecord, UserProfile
from monitor.tests_bugfix import login, make_db, make_user


@tag('unit')
class BankAccessTests(TestCase):
    def setUp(self):
        self.mine = make_db('owned-report')
        self.other = make_db('unassigned-report')
        self.reader = make_user('report-reader', RoleCode.READONLY, [Perm.REPORTS_VIEW],
                                allowed_dbs=[self.mine.pk])
        self.client = Client()
        login(self.client, self.reader)

    def test_missing_empty_revoked_and_global_scopes(self):
        unassigned = User.objects.create_user(username='unassigned')
        self.assertEqual(get_user_database_ids(unassigned), [])
        profile = UserProfile.objects.create(user=unassigned)
        self.assertEqual(get_user_database_ids(unassigned), [])
        profile.all_databases = True
        profile.save()
        self.assertIsNone(get_user_database_ids(unassigned))
        self.mine.delete()
        self.assertEqual(get_user_database_ids(self.reader), [])
        unassigned.is_active = False
        self.assertEqual(get_user_database_ids(unassigned), [])

    def test_scoped_manager_only_sees_delegable_instances(self):
        manager = make_user('scoped-manager', RoleCode.CONFIG_OPERATOR,
                            [Perm.USERS_VIEW, Perm.USERS_MANAGE], allowed_dbs=[self.mine.pk])
        login(self.client, manager)
        listing = self.client.get('/api/v1/users/').json()
        self.assertEqual([item['id'] for item in listing['assignable_instances']], [self.mine.pk])
        self.assertFalse(listing['can_grant_all'])
        self.reader.profile.allowed_databases = [self.other.pk]
        response = self.client.put(f'/api/v1/users/{self.reader.pk}/', {'is_active': False},
                                   content_type='application/json')
        self.assertEqual(response.status_code, 403)
        self.reader.refresh_from_db()
        self.assertTrue(self.reader.is_active)

    def test_report_generation_read_export_and_revocation(self):
        from monitor.management.commands.generate_report import Command
        from monitor.models import DatabaseConfig
        generated = Command().generate('daily', DatabaseConfig.objects.order_by('id'))
        mine, other = generated
        today = timezone.localdate()
        legacy = ReportRecord.objects.create(title='legacy', report_type='daily', content_html='old',
                                             period_start=today, period_end=today)
        listing = self.client.get('/api/v1/reports/').json()['reports']
        self.assertEqual([item['id'] for item in listing], [mine.pk])
        self.assertNotIn('content_html', listing[0])
        self.assertNotIn('recipients', listing[0])
        for record in (other, legacy):
            self.assertEqual(self.client.get(f'/api/v1/reports/{record.pk}/preview/').status_code, 404)
        self.assertEqual(self.client.post('/api/v1/reports/generate/').status_code, 403)
        content = self.client.get(f'/api/v1/reports/{mine.pk}/preview/')
        self.assertContains(content, f'阅读账号 {self.reader.pk}')
        self.assertNotContains(content, self.other.name)
        self.assertNotContains(content, self.mine.host)
        export = f'/api/v1/reports/{mine.pk}/download/'
        self.assertEqual(self.client.get(export).status_code, 403)
        self.reader.profile.role.permissions.create(permission_code=Perm.REPORTS_EXPORT)
        self.assertContains(self.client.get(export), self.mine.name)
        self.reader.profile.allowed_databases = []
        self.assertEqual(self.client.get(export).status_code, 404)

    def test_real_actor_outcome_and_retirement(self):
        self.client.get('/api/v1/reports/', HTTP_X_REQUEST_ID='bank-ok')
        self.client.post('/api/v1/reports/generate/', {'private_field': 'synthetic-content'},
                         content_type='application/json', HTTP_X_REQUEST_ID='bank-denied')
        success = AuditLog.objects.get(execution_context__request_id='bank-ok')
        denial = AuditLog.objects.get(execution_context__request_id='bank-denied')
        self.assertEqual((success.status, success.execution_context['user_id']), ('success', self.reader.pk))
        self.assertEqual((denial.status, denial.execution_context['http_status']), ('rejected', 403))
        self.assertNotIn('synthetic-content', str(denial.execution_context) + denial.sql_command)
        ticket = AuditLog.objects.create(config=self.mine, action_type='EXECUTE_SQL')
        ApprovalRecord.objects.create(audit_log=ticket, step_order=1, approver='reviewer',
                                      approver_role='dba', action='approve')
        instance_id = self.mine.pk
        self.mine.delete()
        ticket.refresh_from_db()
        self.assertIsNone(ticket.config_id)
        self.assertEqual(ticket.original_config_id, instance_id)
        self.assertEqual(ticket.approval_records.count(), 1)

    def test_copilot_low_privilege_and_minimal_egress(self):
        import json
        from monitor.copilot import run_copilot_chat
        with patch('monitor.copilot.get_realtime_ash', return_value={
                'available': True, 'sql_text': 'private-statement', 'blocked_session_count': 2,
                'top_sessions': [{'user': 'private-owner'}]}), patch(
                'monitor.llm.router.LLMRouterEngine.chat', return_value={
                    'content': 'aggregate', 'model': 'stub', 'latency_ms': 1}) as router:
            response = run_copilot_chat('等待 synthetic-question', self.mine.pk,
                                        [{'role': 'user', 'content': 'private-history'}], user=self.reader)
        self.assertNotIn('sql_text', response['tool_results']['ash'])
        self.assertEqual(response['tool_results']['ash']['blocked_session_count'], 2)
        messages = json.dumps(router.call_args.args[0])
        for text in ('synthetic-question', 'private-statement', 'private-owner', 'private-history', self.mine.name):
            self.assertNotIn(text, messages)

    def test_legacy_apis_apply_instance_scope(self):
        role = self.reader.profile.role
        role.permissions.create(permission_code=Perm.METRICS_VIEW)
        role.permissions.create(permission_code=Perm.AUDIT_LOGS_VIEW)
        self.assertEqual(self.client.get(f'/api/metrics/{self.other.pk}/').status_code, 404)
        ticket = AuditLog.objects.create(config=self.other, action_type='EXECUTE_SQL')
        self.assertEqual(self.client.get(f'/api/v1/remediation/{ticket.pk}/detail/').status_code, 404)

    def test_fail_closed_if_audit_cannot_start(self):
        with patch('monitor.models.AuditLog.objects.create', side_effect=RuntimeError()):
            result = self.client.get('/api/v1/reports/')
        self.assertEqual(result.status_code, 503)


@tag('unit')
class BankBoundaryTests(TestCase):
    def test_collector_and_plan_minimize(self):
        from monitor.collection_privacy import minimize_observation, plan_structure
        raw = {'locks': [{'blocker_query': 'private', 'blocker_id': 7, 'client_host': 'private'}],
               'port': 1, 'rows_delta': 9, 'sql_text_sample': 'private', 'sql_example': 'private'}
        masked = minimize_observation(raw)
        self.assertNotIn('private', str(masked))
        self.assertEqual(masked['locks'][0]['blocker_id'], 7)
        self.assertEqual(masked['rows_delta'], 9)
        self.assertNotIn('private', str(plan_structure({'Plan': {'Node Type': 'Scan', 'Filter': 'private'}})))

    @override_settings(LLM_ENABLED=True, LLM_ALLOWED_ENDPOINT_HOSTS=('model.invalid',),
                       LLM_APPROVED_ROUTES=('diagnosis@model.invalid',))
    def test_model_kill_switch_and_scene_binding(self):
        from monitor.llm.router import LLMAllProvidersExhausted, LLMRouterEngine
        from monitor.llm.security import LLMEndpointValidationError, require_approved_route
        with self.assertRaises(LLMEndpointValidationError):
            require_approved_route('diagnosis', 'https://model.invalid/v1')
        with override_settings(LLM_INTERNAL_ENDPOINT_HOSTS=('model.invalid',)):
            require_approved_route('diagnosis', 'https://model.invalid/v1')
        with self.assertRaises(LLMEndpointValidationError):
            require_approved_route('agent', 'https://model.invalid/v1')
        with self.assertRaises(LLMEndpointValidationError):
            require_approved_route('diagnosis', 'https://unapproved.invalid/v1')
        with override_settings(LLM_ENABLED=False), patch('requests.post') as send:
            with self.assertRaises(LLMAllProvidersExhausted):
                LLMRouterEngine.chat([])
            send.assert_not_called()

    def test_notification_only_has_fixed_content_and_event_reference(self):
        from monitor.notifications import send_email_alert
        with override_settings(ADMIN_EMAILS=['ops@example.invalid']), patch('monitor.notifications.send_mail') as send:
            with override_settings(NOTIFICATION_APPROVED_CHANNELS=()):
                self.assertFalse(send_email_alert('private', 'private', event_id=8))
                send.assert_not_called()
            with override_settings(NOTIFICATION_APPROVED_CHANNELS=('email',)):
                self.assertTrue(send_email_alert('private', 'private', event_id=8))
            self.assertNotIn('private', str(send.call_args))
            self.assertIn('8', send.call_args.kwargs['message'])

    @override_settings(TARGET_DB_TLS_REQUIRED=True, TARGET_DB_CA_FILE='/test/ca.pem')
    def test_tls_and_readonly_failure_discards_pg_connection(self):
        from monitor.db_connector import DbConnector, DbConnectionError
        cfg = make_db('collector', 'pgsql')
        conn = Mock()
        conn.set_session.side_effect = RuntimeError('private driver diagnostic')
        with patch('psycopg2.connect', return_value=conn) as connect:
            with self.assertRaises(DbConnectionError) as caught:
                DbConnector.get_connection(cfg)
            self.assertNotIn('private', str(caught.exception))
        conn.close.assert_called_once()
        self.assertEqual(connect.call_args.kwargs['sslmode'], 'verify-full')
        self.assertEqual(connect.call_args.kwargs['sslrootcert'], '/test/ca.pem')

    @override_settings(IS_PRODUCTION=True, TARGET_DB_OPERATOR_PROFILES=())
    def test_separate_execution_identity_is_required(self):
        from monitor.db_connector import DbConnector, DbConnectionError
        cfg = make_db('collector', 'pgsql')
        with patch('psycopg2.connect') as connect:
            with self.assertRaises(DbConnectionError):
                DbConnector.get_connection(cfg, readonly=False)
            connect.assert_not_called()
