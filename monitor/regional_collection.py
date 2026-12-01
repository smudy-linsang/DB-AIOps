"""Authenticated handoff and durable receipts for regional collection."""

from contextlib import contextmanager
import datetime
import hashlib
import hmac
import json
import math
import re
import uuid

from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt

from monitor import appconf
from monitor.collection_privacy import minimize_observation
from monitor.models import DatabaseConfig, RegionalSample


MAX_BYTES = 256 * 1024
MAX_SAMPLE_AGE = datetime.timedelta(hours=24)
MAX_CLOCK_SKEW = datetime.timedelta(seconds=90)
COLLECTOR_NAME = re.compile(r'[a-zA-Z0-9_-]{1,64}')


def central_configs(queryset):
    if appconf.get('REGIONAL_COLLECTION_ENABLED'):
        return queryset.filter(regional_collector='')
    return queryset


@contextmanager
def central_ownership(config_id):
    if not appconf.get('REGIONAL_COLLECTION_ENABLED'):
        yield True
        return
    with transaction.atomic():
        configs = DatabaseConfig.objects.select_for_update().filter(pk=config_id, is_active=True)
        yield central_configs(configs).exists()


def _matches(secret, expected):
    if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected):
        return False
    if not 32 <= len(secret) <= 256:
        return False
    return hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(), expected)


def _collector(request):
    if not request.is_secure():
        return None
    if not _matches(request.headers.get('X-Regional-Gateway', ''),
                    appconf.get('REGIONAL_GATEWAY_TOKEN_SHA256')):
        return None
    name = request.headers.get('X-Regional-Collector', '')
    if not COLLECTOR_NAME.fullmatch(name):
        return None
    scheme, _, token = request.headers.get('Authorization', '').partition(' ')
    if scheme == 'Bearer' and _matches(token, appconf.get('REGIONAL_COLLECTOR_TOKEN_HASHES').get(name)):
        return name
    return None


def _parse_sample(request):
    size = int(request.headers.get('Content-Length') or '0')
    if not 0 < size <= MAX_BYTES:
        raise ValueError('invalid sample length')

    def reject_constant(value):
        raise ValueError('invalid numeric constant')

    def finite_float(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError('invalid numeric value')
        return parsed

    body = json.loads(request.body, parse_constant=reject_constant, parse_float=finite_float)
    if not isinstance(body, dict):
        raise ValueError('invalid sample')
    pk = body['instance']
    kind = body['kind']
    when = parse_datetime(body['observed_at'])
    data = body['data']
    if type(pk) is not int or not 0 < pk <= 2 ** 63 - 1 or when is None or not timezone.is_aware(when):
        raise ValueError('invalid sample instance or time')
    now = timezone.now()
    if when > now + MAX_CLOCK_SKEW:
        raise ValueError('collector clock is ahead')
    if kind == 'metrics':
        if not isinstance(data, dict) or data.get('status') not in ('UP', 'DOWN') or not isinstance(data.get('metrics'), dict):
            raise ValueError('invalid metric sample')
    elif kind == 'ash':
        if not isinstance(data, list) or len(data) > 300 or any(not isinstance(row, dict) for row in data):
            raise ValueError('invalid ASH sample')
    else:
        raise ValueError('invalid sample kind')
    return pk, uuid.UUID(body['id']), uuid.UUID(body['epoch']), kind, when, minimize_observation(data)


@csrf_exempt
def regional_samples(request):
    if not appconf.get('REGIONAL_COLLECTION_ENABLED'):
        return JsonResponse({'status': 'disabled'}, status=404)
    name = _collector(request)
    if name is None:
        return JsonResponse({'status': 'unauthorized'}, status=403)
    # This machine endpoint scopes to the TLS gateway identity and explicit assignment.
    assigned = DatabaseConfig.objects.filter(  # scope-check: allow authenticated machine assignment
        regional_collector=name, regional_epoch__isnull=False, is_active=True)
    if request.method == 'GET':
        return JsonResponse({'assignments': list(assigned.order_by('pk').values(
            'id', 'db_type', 'collect_interval_sec', 'regional_epoch'))})
    if request.method != 'POST':
        return JsonResponse({'status': 'method_not_allowed'}, status=405)
    try:
        pk, sample_id, epoch, kind, when, data = _parse_sample(request)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return JsonResponse({'status': 'invalid_sample'}, status=400)
    if when < timezone.now() - MAX_SAMPLE_AGE:
        return JsonResponse({'status': 'expired'}, status=410)
    try:
        with transaction.atomic():
            if not assigned.select_for_update().filter(pk=pk, regional_epoch=epoch).exists():
                return JsonResponse({'status': 'assignment_changed'}, status=409)
            row, created = RegionalSample.objects.get_or_create(
                sample_id=sample_id, defaults={
                    'config_id': pk, 'epoch': epoch, 'collector': name, 'kind': kind,
                    'observed_at': when, 'payload': data,
                })
            if not created and (row.config_id, row.epoch, row.collector, row.kind, row.observed_at) != (
                    pk, epoch, name, kind, when):
                return JsonResponse({'status': 'conflict'}, status=409)
    except IntegrityError:
        if not RegionalSample.objects.filter(config_id=pk, epoch=epoch, kind=kind, observed_at=when).exists():
            raise
        return JsonResponse({'status': 'duplicate'}, status=200)
    return JsonResponse({'status': 'accepted' if created else 'duplicate'}, status=201 if created else 200)
