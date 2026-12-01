"""Apply or verify Chinese descriptions without recreating any schema."""

from contextlib import contextmanager

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from monitor.schema_catalog import apply_comments, check_shape, load_current_catalog, missing_comments, read_relations
from monitor.timeseries import get_timeseries_storage


@contextmanager
def platform_cursor():
    if connection.vendor != 'postgresql':
        raise CommandError('平台注释需要 PostgreSQL')
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        yield cursor


class Command(BaseCommand):
    help = '安装或检查 PostgreSQL 平台及 TimescaleDB 时序对象的中文注释'

    def add_arguments(self, parser):
        parser.add_argument('--scope', choices=('platform', 'timeseries', 'all'), default='all')
        parser.add_argument('--check', action='store_true', help='只读核对对象、列和中文注释')

    def handle(self, *args, **options):
        scope = options['scope']
        if scope in ('platform', 'all'):
            with platform_cursor() as cursor:
                self.inspect(cursor, 'platform', options['check'])
        if scope in ('timeseries', 'all'):
            storage = get_timeseries_storage()
            if scope == 'all' and not storage.enabled:
                self.stdout.write('timeseries 已关闭')
                return
            with storage.cursor() as cursor:
                if cursor is None:
                    raise CommandError('时序库不可用或未启用')
                self.inspect(cursor, 'timeseries', options['check'])

    def inspect(self, cursor, scope, check_only):
        catalog = load_current_catalog()[scope]
        if not check_only:
            try:
                changed = apply_comments(cursor, catalog)
            except ValueError as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(f'{scope} 已安装 {changed} 项注释')
            return
        relations = read_relations(cursor, catalog)
        failures = check_shape(catalog, relations)
        failures.extend(f'{item} 缺中文注释' for item in missing_comments(relations))
        if failures:
            raise CommandError('；'.join(failures))
        total_fields = sum(len(item['columns']) for item in relations.values())
        self.stdout.write(self.style.SUCCESS(f'{scope} 已通过：{len(relations)} 个对象、{total_fields} 个字段'))
