"""Short-lived inventory snapshots. The authorized query itself identifies its scope."""
import gzip
import hashlib
import logging
import time
import uuid

from django.core.cache import cache
from django.core.exceptions import EmptyResultSet
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.http import HttpResponse
from django.utils.cache import patch_vary_headers

from monitor.models import DatabaseConfig

logger = logging.getLogger(__name__)
GENERATION = 'inventory:generation'
LISTED_FIELDS = {'name', 'db_type', 'host', 'port', 'service_name', 'is_active',
                 'collect_interval_sec', 'template_name'}


def _bump_generation():
    try:
        cache.set(GENERATION, uuid.uuid4().hex, timeout=None)
    except Exception as exc:
        logger.warning('无法刷新实例清单缓存版本 (%s)', type(exc).__name__)


@receiver(post_save, sender=DatabaseConfig)
@receiver(post_delete, sender=DatabaseConfig)
def invalidate_inventory(sender, update_fields=None, **kwargs):
    if update_fields is None or LISTED_FIELDS.intersection(update_fields):
        transaction.on_commit(_bump_generation, using=kwargs['using'])


def accepts_gzip(value):
    for part in value.lower().split(','):
        encoding, _, option = part.strip().partition(';')
        if encoding.strip() == 'gzip':
            if not option:
                return True
            quality = option.strip().removeprefix('q=')
            try:
                return 0 < float(quality) <= 1
            except ValueError:
                return False
    return False


def _representation(encoded, gzipped):
    response = HttpResponse(encoded if gzipped else gzip.decompress(encoded), content_type='application/json')
    if gzipped:
        response.headers['Content-Encoding'] = 'gzip'
    patch_vary_headers(response, ('Accept-Encoding',))
    return response


def cached_inventory(queryset, include_metrics, build, accept_encoding):
    gzipped = accepts_gzip(accept_encoding)
    try:
        scope = repr((queryset.query.sql_with_params(), include_metrics)).encode('utf-8')
    except EmptyResultSet:
        return build()
    suffix = hashlib.sha256(scope).hexdigest()
    try:
        version = cache.get(GENERATION, 'initial')
        key = f'inventory:v1:{version}:{suffix}'
        hit = cache.get(key)
        if hit is not None and time.time() - hit[0] <= 5:
            return _representation(hit[1], gzipped)
        if not cache.add(f'{key}:building', True, 3):
            if hit is not None:
                # Keep reads flowing while exactly one worker refreshes this scope.
                return _representation(hit[1], gzipped)
            for _ in range(12):
                time.sleep(.05)
                hit = cache.get(key)
                if hit is not None:
                    return _representation(hit[1], gzipped)
    except Exception as exc:
        logger.warning('实例清单缓存读取失败 (%s)', type(exc).__name__)
        return build()
    response = build()
    encoded = gzip.compress(response.content, compresslevel=3, mtime=0)
    try:
        cache.set(key, (time.time(), encoded), 15)
    except Exception as exc:
        logger.warning('实例清单缓存写入失败 (%s)', type(exc).__name__)
    return _representation(encoded, gzipped)
