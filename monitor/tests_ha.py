"""Regressions for shard ownership, the bulk inventory and pending delivery."""
from unittest.mock import Mock

from django.test import Client, SimpleTestCase, TestCase, override_settings, tag

from monitor.auth import Perm, RoleCode
from monitor.models import AlertLog, DatabaseConfig, MonitorLog
from monitor.tests_bugfix import login, make_db, make_user
from monitor.work_shards import WorkShard


@tag('unit')
class ScaleInventoryTests(TestCase):
    @override_settings(MONITOR_SHARD_COUNT=4)
    def test_stable_shards_are_disjoint_and_complete(self):
        for i in range(11):
            make_db(f'shard-unit-{i}')
        sizes = []
        for index in range(4):
            selected = list(WorkShard(index).restrict(DatabaseConfig.objects.all()).values_list('pk', flat=True))
            self.assertTrue(all(pk % 4 == index for pk in selected))
            sizes.append(len(selected))
        self.assertEqual(sum(sizes), 11)
        self.assertLessEqual(max(sizes) - min(sizes), 1)

    @override_settings(HA_WEB_READINESS=True)
    def test_inventory_keeps_scope_and_only_numeric_metrics(self):
        visible = make_db('visible')
        hidden = make_db('hidden')
        Monitoring = MonitorLog.objects
        Monitoring.create(config=visible, status='UP', message='{"qps":0,"cpu":"private","password":"private"}')
        Monitoring.create(config=hidden, status='UP', message='{"qps":80}')
        AlertLog.objects.create(config=visible, alert_type='lock', severity='critical')
        client = Client()
        user = make_user('inventory-reader', RoleCode.READONLY, [Perm.DATABASES_VIEW], allowed_dbs=[visible.pk])
        login(client, user)
        response = client.get('/api/v1/databases/?summary=1')
        self.assertEqual(response.status_code, 200)
        rows = response.json()['databases']
        self.assertEqual([x['id'] for x in rows], [visible.pk])
        self.assertEqual(rows[0]['summary']['metrics']['qps'], 0)
        self.assertIsNone(rows[0]['summary']['metrics']['cpu'])
        self.assertNotIn('private', str(rows))
        import gzip
        import json
        zipped = client.get('/api/v1/databases/?summary=1', HTTP_ACCEPT_ENCODING='gzip')
        self.assertEqual(zipped.headers.get('Content-Encoding'), 'gzip')
        self.assertEqual(json.loads(gzip.decompress(zipped.content))['databases'], rows)
        user.profile.allowed_databases = []
        self.assertEqual(client.get('/api/v1/databases/?summary=1').json()['databases'], [])
        user.profile.allowed_databases = [hidden.pk]
        self.assertEqual(client.get('/api/v1/databases/?summary=1').json()['databases'][0]['id'], hidden.pk)


@tag('unit')
class DeliveryRecoveryTests(SimpleTestCase):
    def test_claim_decodes_pending_and_reports_ids_trimmed_by_redis(self):
        from monitor.redis_bus import reclaim
        bus = Mock()
        bus.xautoclaim.return_value = (b'0-0', [(b'14-1', {b'data': b'{"event_uid":"EVT-1"}'})], [b'13-1'])
        cursor, messages, deleted = reclaim('events', 'detect', 'next-owner', '0-0', 8, bus)
        self.assertEqual((cursor, messages, deleted), (b'0-0', [('14-1', {'event_uid':'EVT-1'})], [b'13-1']))
        self.assertEqual(bus.xautoclaim.call_args.kwargs['count'], 8)

    def test_failed_message_is_pending_until_retry_budget_is_exhausted(self):
        from monitor.redis_bus import record_failed
        from unittest.mock import MagicMock
        bus = MagicMock()
        bus.xpending_range.return_value = [{'times_delivered': 4}]
        self.assertFalse(record_failed('events', 'detect', '14-1', {}, bus))
        bus.pipeline.assert_not_called()
        bus.xpending_range.return_value = [{'times_delivered': 5}]
        self.assertTrue(record_failed('events', 'detect', '14-1', {'event_uid':'EVT-1'}, bus))
        tx = bus.pipeline.return_value.__enter__.return_value
        tx.xack.assert_called_once_with('events', 'detect', '14-1')
        tx.execute.assert_called_once()
