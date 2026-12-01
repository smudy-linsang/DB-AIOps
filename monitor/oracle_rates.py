"""Derive current Oracle rates from two successful samples in the same instance scope."""

import datetime
import json

from monitor.models import MonitorLog


def oracle_rates(previous, current, max_gap_seconds):
    if not previous.get('scope') or previous['scope'] != current.get('scope'):
        return {}
    try:
        seconds = (datetime.datetime.fromisoformat(current['sampled_at']) -
                   datetime.datetime.fromisoformat(previous['sampled_at'])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return {}
    if not 0 < seconds <= max_gap_seconds:
        return {}

    def increase(*names):
        pairs = [(previous.get(name), current.get(name)) for name in names]
        if any(type(before) is not int or type(after) is not int or before < 0 or after < before
               for before, after in pairs):
            return None
        return round(sum(after - before for before, after in pairs) / seconds, 2)

    rates = {
        'qps': increase('execute count'),
        'oracle_user_calls_per_sec': increase('user calls'),
        'tps': increase('user commits', 'user rollbacks'),
    }
    return {name: rate for name, rate in rates.items() if rate is not None}


def enrich_oracle_sample(config, data, *, before=None):
    counters = data.get('oracle_counters')
    if not counters:
        return
    history = MonitorLog.objects.filter(config_id=config.pk, status='UP')
    if before is not None:
        history = history.filter(create_time__lt=before)
    previous = history.order_by('-create_time', '-pk').values_list('message', flat=True).first()
    if not previous:
        return
    try:
        previous_counters = json.loads(previous).get('oracle_counters') or {}
    except (ValueError, AttributeError):
        return
    data.update(oracle_rates(previous_counters, counters, 3 * (config.collect_interval_sec or 60)))
