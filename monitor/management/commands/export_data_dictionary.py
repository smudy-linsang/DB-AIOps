"""Generate the Markdown reference from the migrated schema, without reading business rows."""

from collections import defaultdict
import re
from pathlib import Path

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db.models import NOT_PROVIDED

from monitor.bank_simulator.dialect import get_dialect
from monitor.management.commands.schema_comments import platform_cursor
from monitor.schema_catalog import check_shape, load_current_catalog, read_relations
from monitor.timeseries import get_timeseries_storage


def pg_details(cursor, section):
    expected = load_current_catalog()[section]
    data = read_relations(cursor, expected)
    if issues := check_shape(expected, data):
        raise CommandError('、'.join(issues))
    object_ids = [entry['oid'] for entry in data.values()]
    cursor.execute("""
        SELECT conrelid, conname, pg_get_constraintdef(oid)
        FROM pg_catalog.pg_constraint
        WHERE conrelid = ANY(%s::oid[])
        ORDER BY conname
    """, [object_ids])
    constraints = defaultdict(list)
    for oid, name, definition in cursor.fetchall():
        constraints[oid].append((name, definition))
    cursor.execute("""
        SELECT indrelid, c.relname, pg_get_indexdef(indexrelid)
        FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
        WHERE indrelid = ANY(%s::oid[])
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint con WHERE con.conindid = i.indexrelid)
        ORDER BY c.relname
    """, [object_ids])
    indexes = defaultdict(list)
    for oid, name, definition in cursor.fetchall():
        indexes[oid].append((name, definition))
    for name, relation in data.items():
        oid = relation['oid']
        relation['constraints'] = constraints[oid]
        relation['indexes'] = indexes[oid]
        relation['comment'] = expected[name]['comment']
        for column, meta in relation['columns'].items():
            meta['comment'] = expected[name]['columns'][column]
    return data


def orm_columns():
    return {
        (model._meta.db_table, field.column): field
        for model in apps.get_models(include_auto_created=True)
        for field in model._meta.local_fields if model._meta.managed and not model._meta.proxy
    }


def format_default(meta, field):
    if meta['identity']:
        return '身份列自动生成'
    if meta['generated']:
        return f"数据库生成表达式 {meta['default']}"
    if meta['default'] is not None:
        return f"数据库：{meta['default']}"
    if field is None:
        return '—'
    if getattr(field, 'auto_now', False):
        return 'ORM：保存时更新时间'
    if getattr(field, 'auto_now_add', False):
        return 'ORM：首次保存时赋时间'
    default = field.default
    if default is NOT_PROVIDED:
        return '—'
    return 'ORM：' + (getattr(default, '__name__', type(default).__name__) + '()'
                     if callable(default) else repr(default))


def field_rules(field):
    if not field:
        return '—'
    hints = []
    if field.primary_key:
        hints.append('主键')
    elif field.unique:
        hints.append('唯一')
    if field.is_relation and field.remote_field:
        other = field.remote_field.model._meta.db_table
        column = field.target_field.column
        if field.db_constraint:
            hints.append(f'外键 → {other}.{column}')
        else:
            hints.append(f'逻辑关联 → {other}.{column}')
        hints.append(f'ORM 删除行为 {field.remote_field.on_delete.__name__}')
    if field.choices:
        choices = [f'{value}（{label}）' for value, label in field.flatchoices]
        hints.append('枚举 ' + '、'.join(choices))
    return '；'.join(hints) or '—'


def cell(value):
    return ' '.join(str(value).split()).replace('|', r'\|')


def render_relations(lines, data, fields):
    for name, relation in data.items():
        lines.extend([
            f'### {name}', '', relation['comment'], '',
            '| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |',
            '| --- | --- | --- | --- | --- | --- |',
        ])
        for col, meta in relation['columns'].items():
            field = fields.get((name, col))
            values = (col, meta['type'], '否' if meta['required'] else '是',
                      format_default(meta, field), meta['comment'], field_rules(field))
            lines.append('| ' + ' | '.join(map(cell, values)) + ' |')
        lines.append('')
        for label, definitions in (('数据库约束', relation['constraints']), ('附加索引', relation['indexes'])):
            if definitions:
                lines.append(f'**{label}**')
                lines.append('')
                for key, definition in definitions:
                    lines.append(f'- `{key}`。 `{definition}`')
                lines.append('')


def render_simulator(lines):
    catalog = load_current_catalog()['simulator']
    variants = {}
    for kind in ('mysql', 'pgsql', 'oracle'):
        dialect = get_dialect(kind)
        # Use the declared columns and preserve the original dialect types and literals.
        variants[kind] = {}
        for text in dialect.all_ddl():
            name = next(
                name for name in catalog if re.search(r'\b' + name + r'\s*\(', text, re.I))
            for line in text.splitlines():
                match = re.match(r'\s*([a-z_][a-z_0-9]*)\s+(.+?)\s*,?\s*$', line, re.I)
                if match and match[1].lower() in catalog[name]['columns']:
                    variants[kind][(name, match[1].lower())] = re.split(r'\s+COMMENT\s+', match[2], maxsplit=1)[0]
    for name, item in catalog.items():
        lines.extend([f'### {name}', '', item['comment'], '',
                      '| 字段 | MySQL 族定义 | PostgreSQL 定义 | Oracle 定义 | 中文注释 |',
                      '| --- | --- | --- | --- | --- |'])
        for column, comment in item['columns'].items():
            values = [column, *(variants[kind][(name, column)] for kind in variants), comment]
            lines.append('| ' + ' | '.join(map(cell, values)) + ' |')
        lines.append('')


class Command(BaseCommand):
    help = '从已应用迁移的 PostgreSQL 和已初始化的时序库导出数据字典'

    def add_arguments(self, parser):
        parser.add_argument('--output', required=True)

    def handle(self, *args, **options):
        with platform_cursor() as cursor:
            platform = pg_details(cursor, 'platform')
        with get_timeseries_storage().cursor() as cursor:
            if cursor is None:
                raise CommandError('请先在参考环境初始化 TimescaleDB')
            series = pg_details(cursor, 'timeseries')
        lines = [
            '# DB-AIOps v3.0.1 系统数据字典', '',
            '以 v3.0.1 应用结构为基准，类型、可空性、数据库约束和索引来自 PostgreSQL 物理目录。'
            '字段说明来自冻结的中文注释目录。模拟器使用对应方言 DDL。', '',
            '| 存储域 | 对象 | 字段 | 说明 |', '| --- | ---: | ---: | --- |',
        ]
        comments = load_current_catalog()
        for name, label, note in (
            ('platform', '平台元数据库', '业务、隐式多对多、Django 框架和迁移记录'),
            ('timeseries', '时序库', '四个采样超表与三个连续聚合'),
            ('simulator', '可选银行业务模拟器', '独立测试目标内的六张模拟表'),
        ):
            group = comments[name]
            lines.append(f"| {label} | {len(group)} | {sum(len(item['columns']) for item in group.values())} | {note} |")
        lines.extend([
            '', '## 阅读约定', '',
            '- 可空记录物理列是否允许 NULL。连续聚合的可空性属于视图目录标记，聚合表达式可另外保证值。',
            '- ORM 默认在应用写入时生效，直接 SQL 写入需遵守数据库约束。删除行为是 Django ORM 规则，实际物理外键定义见各表。',
            '- 实例编号通常关联 `monitor_databaseconfig.id`。时序库可单独部署，因此时序表的实例编号使用逻辑关联。',
            '- AuditLog 的原实例编号用于注销后追溯。报表的空实例历史条目在网页上隔离。'
            '密码、令牌、审计详情、历史 SQL 样本及报表正文需要按适用规则保护。',
            '- Django、PostgreSQL 和 TimescaleDB 维护各自的序列、系统目录及分块内部表。'
            '本字典登记平台负责的对象、Django 应用框架表及公开连续聚合。纳管数据库的原业务表由其所有者维护。',
            '- Redis 保存共享认证、限流、缓存和事件队列。Elasticsearch 用于可选索引。两者的逻辑数据见系统架构说明书。',
            '', '## 平台元数据库', '',
            '身份与权限从 `auth_user`、`monitor_userprofile`、`monitor_role` 及实例范围关系追溯。'
            '告警与事故从实例、事件、事故、计划、执行和反馈表追溯。'
            '配置变化、操作工单、审批和审计记录以各自的记录主键和业务编号关联。', '',
        ])
        fields = orm_columns()
        render_relations(lines, platform, fields)
        lines.extend([
            '## 时序库', '',
            '时序保留、压缩和刷新由 TimescaleDB 策略执行。采集快照、SQL 指纹、活动时长和计数增量采用各表列明的不同口径。'
            '公开连续聚合在 PostgreSQL 目录中可表现为视图，分块引用和刷新状态由扩展管理。', '',
        ])
        render_relations(lines, series, {})
        lines.extend(['## 可选模拟器测试库', '',
                      'GBase/TDSQL 在模拟器中复用 MySQL 族 DDL。用于模拟账户和交易的关联编号按应用逻辑使用。'
                      '索引覆盖账户客户、交易账户、交易时间和贷款账户。', ''])
        render_simulator(lines)
        lines.extend(['## 重新生成', '',
                      '```sh', 'python manage.py schema_comments --check',
                      'python manage.py export_data_dictionary --output docs/v3.0.1/DATA_DICTIONARY.md',
                      '```', ''])
        Path(options['output']).write_text('\n'.join(lines), encoding='utf-8', newline='\n')
        self.stdout.write(self.style.SUCCESS('数据字典已导出'))
