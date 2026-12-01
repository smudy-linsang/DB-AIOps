"""Switch the owner of an instance's periodic collection."""

import uuid

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from monitor import appconf
from monitor.checkers import CHECKER_MAP
from monitor.models import DatabaseConfig
from monitor.regional_collection import COLLECTOR_NAME


class Command(BaseCommand):
    help = '为纳管实例启用区域采集，或使用 --central 恢复中心采集'

    def add_arguments(self, parser):
        parser.add_argument('instance', type=int)
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument('--collector')
        target.add_argument('--central', action='store_true')

    @transaction.atomic
    def handle(self, *args, **options):
        config = DatabaseConfig.objects.select_for_update().filter(pk=options['instance']).first()
        if config is None:
            raise CommandError('实例不存在')
        name = options['collector'] or ''
        if name and (not appconf.get('REGIONAL_COLLECTION_ENABLED')
                     or not COLLECTOR_NAME.fullmatch(name)
                     or name not in appconf.get('REGIONAL_COLLECTOR_TOKEN_HASHES')
                     or not config.is_active or config.db_type not in CHECKER_MAP):
            raise CommandError('区域采集未就绪、未授权或实例不支持')
        if name != config.regional_collector:
            config.regional_collector = name
            config.regional_epoch = uuid.uuid4() if name else None
            config.save(update_fields=['regional_collector', 'regional_epoch'])
        self.stdout.write(f'实例 {config.pk} 采集源 {name or "中心"}，批次 {config.regional_epoch or "无"}')
