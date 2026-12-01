"""Apply regional receipts on the existing collector shard."""

import datetime
import json

from django.db import transaction
from django.db.models import Min
from django.utils import timezone
from psycopg2.extras import execute_values

from monitor import appconf, degrade
from monitor.models import DatabaseConfig, MonitorLog, RegionalSample
from monitor.timeseries import get_timeseries_storage


def _write_timeseries(sample, data, status=None):
    """Use the observation time as an idempotent write key across stores."""
    storage = get_timeseries_storage()
    with storage.cursor() as cursor:
        if cursor is None:
            raise RuntimeError('区域采样需要可用的 TimescaleDB')
        cursor.execute('BEGIN')
        key = (sample.config_id, sample.observed_at)
        cursor.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                       [f'regional:{sample.kind}:{key[0]}:{key[1].isoformat()}'])
        if sample.kind == 'metrics':
            cursor.execute('SELECT 1 FROM collection_snapshot WHERE db_config_id=%s AND time=%s LIMIT 1', key)
            if cursor.fetchone() is None:
                cursor.execute(
                    'INSERT INTO collection_snapshot(time,db_config_id,status,raw_data,collection_ms) '
                    'VALUES(%s,%s,%s,%s,0)', [key[1], key[0], status, json.dumps(data, default=str)])
                points = [(key[1], key[0], name, value, status)
                          for name, raw in data.items()
                          if (value := storage._numeric_or_none(raw)) is not None and len(name) <= 100]
                if points:
                    execute_values(cursor,
                        'INSERT INTO metric_point(time,db_config_id,metric_key,value,status) VALUES %s', points)
        elif data:
            cursor.execute('SELECT 1 FROM session_sample WHERE db_config_id=%s AND time=%s LIMIT 1', key)
            if cursor.fetchone() is None:
                cols = storage._SESSION_COLS
                execute_values(cursor,
                    'INSERT INTO session_sample(time, db_config_id, db_type, ' + ', '.join(cols) + ') VALUES %s',
                    [(key[1], key[0], sample.config.db_type, *(row.get(col) for col in cols)) for row in data])
        else:
            cursor.execute(
                "INSERT INTO metric_point(time,db_config_id,metric_key,value,status) "
                "SELECT %s,%s,'ash_empty_snapshot',0,'normal' WHERE NOT EXISTS "
                "(SELECT 1 FROM metric_point WHERE db_config_id=%s AND time=%s AND metric_key='ash_empty_snapshot')",
                [key[1], key[0], *key])
        cursor.execute('COMMIT')


def persist_metrics(sample, status, data):
    _write_timeseries(sample, data, status)
    row = MonitorLog.objects.create(config_id=sample.config_id, status=status,
                                    message=json.dumps(data, ensure_ascii=False, default=str))
    MonitorLog.objects.filter(pk=row.pk).update(create_time=sample.observed_at)


def _publish_ash(config, rows, received):
    from monitor.detectors.l1_hard import detect_blocked_from_ash, detect_long_trx_from_ash
    from monitor.redis_bus import emit_event

    for event in detect_blocked_from_ash(config, rows, received) + detect_long_trx_from_ash(config, rows):
        emit_event(event)


def apply_next(config_id, collector):
    with transaction.atomic():
        config = DatabaseConfig.objects.select_for_update(skip_locked=True).filter(pk=config_id).first()
        if config is None:
            return False
        sample = RegionalSample.objects.filter(config=config, applied_at__isnull=True).order_by('observed_at', 'pk').first()
        if sample is None:
            return False
        sample.config = config
        if config.is_active and (config.regional_collector, config.regional_epoch) == (sample.collector, sample.epoch):
            collector._leader.assert_leader()
            latest = RegionalSample.objects.filter(config=config, kind=sample.kind, epoch=sample.epoch,
                                                    applied_at__isnull=False, observed_at__gt=sample.observed_at).exists()
            interval = (config.collect_interval_sec or 60) if sample.kind == 'metrics' else appconf.get('ASH_INTERVAL_SEC')
            live = not latest and timezone.now() - sample.observed_at <= datetime.timedelta(seconds=max(30, 3 * interval))
            if sample.kind == 'metrics':
                data = sample.payload
                collector.process_result(config, data['status'], data['metrics'], regional_sample=sample, live=live)
            else:
                rows = sample.payload
                _write_timeseries(sample, rows)
                if live and rows:
                    transaction.on_commit(lambda: _publish_ash(config, rows, sample.observed_at), robust=True)
        sample.applied_at = timezone.now()
        sample.payload = {}
        sample.save(update_fields=['applied_at', 'payload'])
        return True


def drain_pending(collector):
    instances = collector.shard.restrict(DatabaseConfig.objects.all()).values('pk')
    pending = RegionalSample.objects.filter(config_id__in=instances, applied_at__isnull=True).values(
        'config_id').annotate(oldest=Min('received_at')).order_by('oldest', 'config_id').values_list('config_id', flat=True)[:16]
    for config_id in list(pending):
        for _ in range(8):
            try:
                if not apply_next(config_id, collector):
                    break
            except Exception as exc:
                degrade.note('regional.apply', reason=f'实例 {config_id} 的区域样本暂未处理', exc=exc)
                break

def prune_receipts():
    cutoff = timezone.now() - datetime.timedelta(days=2)
    expired = RegionalSample.objects.filter(applied_at__lt=cutoff).order_by('applied_at').values('pk')[:1000]
    RegionalSample.objects.filter(pk__in=list(expired.values_list('pk', flat=True))).delete()
