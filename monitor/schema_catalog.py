"""Frozen application schema comments for the v3.0.1 database layout."""

from functools import lru_cache
import json
from pathlib import Path
import re

from psycopg2 import sql


@lru_cache(maxsize=1)
def load_catalog():
    path = Path(__file__).with_name('schema_comments_v301.json')
    return json.loads(path.read_text(encoding='utf-8'))


@lru_cache(maxsize=1)
def load_current_catalog():
    """Extend the frozen release catalog with comments from later migrations."""
    from copy import deepcopy

    from monitor.models import DatabaseConfig, RegionalSample

    catalog = deepcopy(load_catalog())
    platform = catalog['platform']
    for name in ('regional_collector', 'regional_epoch'):
        field = DatabaseConfig._meta.get_field(name)
        platform[DatabaseConfig._meta.db_table]['columns'][field.column] = field.db_comment
    platform[RegionalSample._meta.db_table] = {
        'comment': RegionalSample._meta.db_table_comment,
        'columns': {field.column: field.db_comment for field in RegionalSample._meta.local_fields},
    }
    return catalog


def read_relations(cursor, catalog):
    """Read physical column metadata from the active schema search path."""
    cursor.execute("""
        SELECT n.nspname, c.relname, c.relkind, c.oid,
               obj_description(c.oid, 'pg_class'),
               a.attname, format_type(a.atttypid, a.atttypmod),
               a.attnotnull, a.attidentity, a.attgenerated,
               pg_get_expr(d.adbin, d.adrelid), col_description(c.oid, a.attnum)
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
        LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
        WHERE c.relname = ANY(%s) AND pg_table_is_visible(c.oid)
          AND c.relkind IN ('r', 'p', 'v', 'm') AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY c.relname, a.attnum
    """, [list(catalog)])
    relations = {}
    for schema, name, kind, oid, comment, field, datatype, required, identity, generated, default, note in cursor:
        relation = relations.setdefault(name, {
            'schema': schema, 'kind': kind, 'oid': oid, 'comment': comment, 'columns': {},
        })
        relation['columns'][field] = {
            'type': datatype, 'required': required, 'identity': identity,
            'generated': generated, 'default': default, 'comment': note,
        }
    return relations


def check_shape(catalog, relations):
    failures = []
    for name, item in catalog.items():
        relation = relations.get(name)
        if relation is None:
            failures.append(f'{name} 缺失')
            continue
        want, current = set(item['columns']), set(relation['columns'])
        failures.extend(f'{name}.{field} 缺失' for field in sorted(want - current))
        failures.extend(f'{name}.{field} 未登记' for field in sorted(current - want))
    return failures


def chinese(comment):
    return bool(re.search(r'[\u3400-\u9fff]', comment or ''))


def missing_comments(relations):
    failures = []
    for name, relation in relations.items():
        if not chinese(relation['comment']):
            failures.append(name)
        failures.extend(f'{name}.{field}' for field, meta in relation['columns'].items()
                        if not chinese(meta['comment']))
    return failures


def apply_comments(cursor, catalog):
    relations = read_relations(cursor, catalog)
    if failures := check_shape(catalog, relations):
        raise ValueError('数据库结构与 v3.0.1 注释目录不同：' + '、'.join(failures))
    keywords = {'r': 'TABLE', 'p': 'TABLE', 'm': 'MATERIALIZED VIEW', 'v': 'VIEW'}
    updated = 0
    for name, relation in relations.items():
        target = sql.Identifier(relation['schema'], name)
        item = catalog[name]
        if not chinese(relation['comment']):
            statement = sql.SQL('COMMENT ON {} {} IS {}').format(
                sql.SQL(keywords[relation['kind']]), target, sql.Literal(item['comment']))
            cursor.execute(statement)
            updated += 1
        for field, meta in relation['columns'].items():
            if not chinese(meta['comment']):
                statement = sql.SQL('COMMENT ON COLUMN {}.{} IS {}').format(
                    target, sql.Identifier(field), sql.Literal(item['columns'][field]))
                cursor.execute(statement)
                updated += 1
    return updated
