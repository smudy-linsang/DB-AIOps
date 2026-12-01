"""Container entry point for a regional database collector."""

from urllib.parse import urlsplit

from django.core.management.base import BaseCommand, CommandError

from monitor import appconf
from monitor.regional_agent import Outbox, Uplink, run_agent
from monitor.regional_collection import COLLECTOR_NAME


class Command(BaseCommand):
    help = '启动按中心分配采集的区域容器'

    def add_arguments(self, parser):
        for flag in ('collector', 'url', 'ca', 'cert', 'key', 'token-file', 'outbox'):
            parser.add_argument('--' + flag, required=True)
        parser.add_argument('--once', action='store_true')

    def handle(self, *args, **opts):
        url = urlsplit(opts['url'])
        if (url.scheme != 'https' or not url.hostname or url.username or url.password
                or url.query or url.fragment or url.path != '/api/v1/regional-collection/samples/'
                or not COLLECTOR_NAME.fullmatch(opts['collector'])):
            raise CommandError('区域采集要求专用 HTTPS 入口和有效采集器标识')
        outbox = Outbox(opts['outbox'], appconf.get('REGIONAL_OUTBOX_MAX_ROWS'))
        uplink = Uplink(opts['url'], opts['collector'], opts['token_file'], opts['ca'], opts['cert'], opts['key'], outbox)
        run_agent(uplink, appconf.get('REGIONAL_TARGETS'), once=opts['once'])
