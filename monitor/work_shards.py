"""Stable worker partitioning shared by collector, sentinel and platform health."""
from django.core.management.base import CommandError
from django.db.models import F, Value
from django.db.models.functions import Mod

from monitor import appconf


class WorkShard:
    def __init__(self, index):
        self.count = appconf.get('MONITOR_SHARD_COUNT')
        if index is None:
            if self.count != 1:
                raise CommandError('多分片部署必须指定 --shard-index')
            index = 0
        if not 0 <= index < self.count:
            raise CommandError('--shard-index 超出部署分片范围')
        self.index = index

    @property
    def key(self):
        return 'global' if self.count == 1 else f'{self.index}/{self.count}'

    def restrict(self, queryset):
        if self.count == 1:
            return queryset
        return queryset.alias(worker_shard=Mod(F('pk'), Value(self.count))).filter(worker_shard=self.index)
