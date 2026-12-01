import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

from django.test import SimpleTestCase, TestCase, override_settings, tag
from django.utils import timezone

from monitor.models import DatabaseConfig, RegionalSample
from monitor.regional_agent import Outbox
from monitor.regional_collection import central_configs


ALPHA = 'simulated-identity-for-unit-test-' * 2
GATEWAY = 'simulated-gateway-for-unit-test-' * 2
ENDPOINT = '/api/v1/regional-collection/samples/'


@tag('unit')
@override_settings(REGIONAL_COLLECTION_ENABLED=True,
                   REGIONAL_GATEWAY_TOKEN_SHA256=hashlib.sha256(GATEWAY.encode()).hexdigest(),
                   REGIONAL_COLLECTOR_TOKEN_HASHES={'alpha': hashlib.sha256(ALPHA.encode()).hexdigest()})
class RegionalIngestTests(TestCase):
    def setUp(self):
        self.config = DatabaseConfig.objects.create(name='zone fixture', db_type='oracle',
            host='fixture.invalid', port=1521, username='fixture',
            regional_collector='alpha', regional_epoch=uuid.uuid4())
        self.headers = {'X-Regional-Collector': 'alpha', 'X-Regional-Gateway': GATEWAY,
                        'Authorization': 'Bearer ' + ALPHA}
        self.body = {
            'instance': self.config.pk, 'id': str(uuid.uuid4()), 'epoch': str(self.config.regional_epoch),
            'kind': 'metrics', 'observed_at': timezone.now().isoformat(),
            'data': {'status': 'UP', 'metrics': {'qps': 5, 'sql': 'internal fixture text'}},
        }

    def post(self, body, **options):
        settings = {'secure': True, 'headers': self.headers} | options
        return self.client.post(ENDPOINT, json.dumps(body), content_type='application/json', **settings)

    def test_assignment_scopes_gateway_and_central_scheduler(self):
        self.assertFalse(central_configs(DatabaseConfig.objects.all()).filter(pk=self.config.pk).exists())
        self.assertEqual(self.client.get(ENDPOINT, secure=True, headers=self.headers).json()['assignments'][0]['id'],
                         self.config.pk)
        self.assertEqual(self.post(self.body, secure=False).status_code, 403)
        self.assertEqual(self.post(self.body, headers=self.headers | {'X-Regional-Gateway': 'wrong'}).status_code, 403)
        self.assertEqual(self.post(self.body | {'epoch': str(uuid.uuid4())}).status_code, 409)
        self.assertEqual(self.post(self.body | {'instance': self.config.pk + 1}).status_code, 409)

    def test_repeated_delivery_and_minimization(self):
        self.assertEqual(self.post(self.body).status_code, 201)
        self.assertEqual(self.post(self.body).status_code, 200)
        self.assertEqual(self.post(self.body | {'id': str(uuid.uuid4())}).status_code, 200)
        self.assertEqual(RegionalSample.objects.count(), 1)
        self.assertIsNone(RegionalSample.objects.get().payload['metrics']['sql'])


@tag('unit')
class OutboxTests(SimpleTestCase):
    def test_pending_and_assignment_survive_reopen(self):
        with TemporaryDirectory() as folder:
            file = Path(folder) / 'queue.sqlite3'
            first = Outbox(file, 100)
            first.remember([{'id': 3}])
            first.append({'id': 'demo'})
            second = Outbox(file, 100)
            self.assertEqual(second.assigned(), [{'id': 3}])
            [(entry, body)] = second.peek()
            self.assertEqual(json.loads(body), {'id': 'demo'})
            second.remove(entry)
            self.assertEqual(first.peek(), [])
