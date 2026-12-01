# -*- coding: utf-8 -*-
"""
Phase 6A: 哨兵 + ASH-lite 采样 (phase6/10 §2.1/§2.2)。

每实例一个采样线程, 每实例独占一个长连接:
- 每 SENTINEL_INTERVAL_SEC: 探活(判 DOWN) + 黄金状态量(触发 L1)
- 每 ASH_INTERVAL_SEC: 会话采样写 session_sample + 即时阻塞检测

由 management command start_sentinel 驱动。
"""
import logging

import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.db import close_old_connections, connection as dj_conn
from django.utils import timezone

from monitor.regional_collection import central_configs, central_ownership

logger = logging.getLogger("monitor.sentinel")

# BUG-127: 默认值此前散落两处且不一致 (__init__ 用 5, 启动日志打印 15)。
# 更要命的是 timeseries 的 session_ash_1m 连续聚合用 COALESCE(sample_gap_sec, 15)
# 兜底 —— 若 sample_gap_sec 写入失败, AAS 会按 15s 计算, 比真实值高 3 倍。
# W5: 默认值统一收敛到 monitor/appconf.py（单一事实源），调用时求值。
DEFAULT_ASH_INTERVAL_SEC = 5
DEFAULT_SENTINEL_INTERVAL_SEC = 8


def ash_interval_sec() -> int:
    from monitor import appconf
    return appconf.get('ASH_INTERVAL_SEC')


def sentinel_interval_sec() -> int:
    from monitor import appconf
    return appconf.get('SENTINEL_INTERVAL_SEC')


# ---- 逐库 ASH 采样 SQL v2 (phase7/10 §4): 等待类/指纹/锁明细/长事务 ----
from monitor import degrade  # noqa: E402
from monitor.detectors.wait_class import classify  # noqa: E402
from monitor.sqlfingerprint import unified_digest  # noqa: E402


# 阻塞边查询双路径（REVIEW-07）。两者返回同样的列名，供 _mysql_blocking_edges 复用。
# 路径一：MySQL 8.0 的 performance_schema.data_lock_waits
_BLOCK_SQL_PS = (
    "SELECT r.trx_mysql_thread_id AS waiter, b.trx_mysql_thread_id AS blocker, "
    "TIMESTAMPDIFF(SECOND, r.trx_started, NOW()) AS trx_age_secs, "
    "TIMESTAMPDIFF(SECOND, COALESCE(r.trx_wait_started, NOW()), NOW()) AS lock_wait_secs "
    "FROM performance_schema.data_lock_waits w "
    "JOIN information_schema.innodb_trx b ON w.blocking_engine_transaction_id=b.trx_id "
    "JOIN information_schema.innodb_trx r ON w.requesting_engine_transaction_id=r.trx_id")
# 路径二：MariaDB / MySQL 5.7 的 information_schema.INNODB_LOCK_WAITS
_BLOCK_SQL_IS = (
    "SELECT r.trx_mysql_thread_id AS waiter, b.trx_mysql_thread_id AS blocker, "
    "TIMESTAMPDIFF(SECOND, r.trx_started, NOW()) AS trx_age_secs, "
    "TIMESTAMPDIFF(SECOND, COALESCE(r.trx_wait_started, NOW()), NOW()) AS lock_wait_secs "
    "FROM information_schema.INNODB_LOCK_WAITS w "
    "JOIN information_schema.INNODB_TRX b ON w.blocking_trx_id = b.trx_id "
    "JOIN information_schema.INNODB_TRX r ON w.requesting_trx_id = r.trx_id")


def _mysql_blocking_edges(cur, rows, sql) -> bool:
    """执行一条阻塞边查询并回填 rows。成功(哪怕零行)返回 True，SQL 不被支持返回 False。"""
    try:
        cur.execute(sql)
    except Exception:
        return False
    for r in cur.fetchall():
        waiter = str(r['waiter'])
        if waiter in rows:
            rows[waiter]['is_blocked'] = True
            rows[waiter]['blocker_id'] = str(r['blocker'])
            rows[waiter]['wait_secs'] = r.get('lock_wait_secs') or 0
            rows[waiter]['trx_age_secs'] = r.get('trx_age_secs')
    return True


def _ash_mysql_family(cur, db_type='mysql'):
    """MySQL/TDSQL/GBase: processlist(∪空闲中事务) + digest + 阻塞边 + 锁明细。"""
    # ① 会话主体 (排除采样连接自身, 避免 AAS 恒 +1); 空闲中事务归 application
    #
    # 「空闲中的事务」这一段依赖 `information_schema.innodb_trx` —— **GBase 8a
    # 没有这张表**。原实现直接整段 execute，于是 GBase/TDSQL 的会话采样整体
    # 抛异常，`sample_sessions` 无返回、ASH 采样静默中断。该路径此前无任何
    # 方言用例覆盖（见 `V3.0_DIALECT_MATRIX.md` §四.6.3），所以一直没人发现。
    #
    # 处置沿用本文件既有的降级口径（见 `_mysql_blocking_edges`：SQL 不被支持
    # 返回 False 而非抛出）：**先试完整的，失败则退回只有 processlist 的版本**。
    # 代价是丢掉「空闲事务」的补充信息，收益是 GBase 至少能采到会话主体 ——
    # 丢一部分远好过一条都没有。
    _SQL_BODY = (
        "SELECT p.id AS session_id, p.user AS user_name, p.host AS client_host, "
        "p.db AS db_name, p.command, p.state, p.time AS active_secs, "
        "LEFT(COALESCE(p.info,''),500) AS sql_text "
        "FROM information_schema.processlist p "
        "WHERE p.command NOT IN ('Sleep','Daemon') AND p.id <> CONNECTION_ID()")
    _SQL_PLUS_IDLE_TRX = (
        _SQL_BODY + " "
        "UNION ALL "
        "SELECT p.id, p.user, p.host, p.db, p.command, 'idle_in_trx', "
        "TIMESTAMPDIFF(SECOND, t.trx_started, NOW()), LEFT(COALESCE(t.trx_query,''),500) "
        "FROM information_schema.innodb_trx t "
        "JOIN information_schema.processlist p ON p.id = t.trx_mysql_thread_id "
        "WHERE p.command = 'Sleep'")
    try:
        cur.execute(_SQL_PLUS_IDLE_TRX)
    except Exception as e:
        from monitor import degrade
        degrade.note('sentinel.ash_mysql_family',
                     f'{db_type} 不支持 information_schema.innodb_trx，'
                     f'退回只采 processlist（缺「空闲中事务」补充信息）', e)
        cur.execute(_SQL_BODY)
    rows = {}
    for r in cur.fetchall():
        sid = str(r['session_id'])
        rows[sid] = {
            'session_id': sid, 'user_name': r.get('user_name'),
            'client_host': r.get('client_host'), 'db_name': r.get('db_name'),
            'command': r.get('command'), 'state': r.get('state'),
            'wait_event': r.get('state'), 'active_secs': r.get('active_secs') or 0,
            'is_blocked': False, 'blocker_id': None,
            'sql_text': r.get('sql_text') or None,
            'sql_id': None, 'program': None, 'module': None,
            'lock_type': None, 'lock_mode': None, 'lock_object': None,
            'wait_secs': None, 'trx_age_secs': None,
        }
    if not rows:
        return []
    # ② 原生 digest
    native = {}
    try:
        cur.execute(
            "SELECT t.PROCESSLIST_ID AS session_id, sc.DIGEST AS digest "
            "FROM performance_schema.events_statements_current sc "
            "JOIN performance_schema.threads t ON t.THREAD_ID = sc.THREAD_ID "
            "WHERE t.PROCESSLIST_ID IS NOT NULL AND sc.DIGEST IS NOT NULL")
        native = {str(r['session_id']): r['digest'] for r in cur.fetchall()}
    except Exception as e:
        # REVIEW-07: MariaDB 默认 performance_schema=OFF，原生 digest 取不到，
        # 指纹会退化为按 SQL 文本归一化 —— 可用但精度下降，必须留痕
        degrade.note('ash.mysql_native_digest', 'performance_schema 不可用，指纹降级为文本归一化', e)
    # ③ 阻塞边
    # BUG-123: 原先把 TIMESTAMPDIFF(trx_started, NOW()) —— 也就是**整个事务的年龄**
    # —— 塞进 active_secs 当作"等待秒"。一个跑了 2 小时的事务刚开始等锁 1 秒，
    # 界面会显示"等待 7200 秒"，DBA 无法判断锁等待的真实紧迫度。
    # 现在锁等待时长取 trx_wait_started，事务年龄单独存 trx_age_secs。
    #
    # REVIEW-07: 原实现只查 performance_schema.data_lock_waits（MySQL 8.0 专有），
    # 失败就静默 pass。而 **MariaDB 压根没有这张表**，且 performance_schema
    # 默认 OFF —— 于是整个 MariaDB 系上「阻塞分析」这个核心功能**完全不工作**，
    # 界面永远显示"当前无阻塞链"，和 BUG-111 一样是"数据库在死锁而系统报正常"。
    # MariaDB 用 information_schema.INNODB_LOCK_WAITS，这里做双路回退。
    if not _mysql_blocking_edges(cur, rows, _BLOCK_SQL_PS):
        if not _mysql_blocking_edges(cur, rows, _BLOCK_SQL_IS):
            for row in rows.values():
                row['is_blocked'] = None
            degrade.note('ash.mysql_blocking_edges',
                         'performance_schema 与 information_schema 两条路径均不可用，'
                         '该实例的阻塞检测处于失效状态')
    # ④ 锁明细 (被阻塞行)
    try:
        cur.execute(
            "SELECT r.trx_mysql_thread_id AS waiter, l.LOCK_TYPE AS lock_type, "
            "l.LOCK_MODE AS lock_mode, CONCAT(l.OBJECT_SCHEMA,'.',l.OBJECT_NAME) AS lock_object "
            "FROM performance_schema.data_lock_waits w "
            "JOIN performance_schema.data_locks l ON l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID "
            "JOIN information_schema.innodb_trx r ON w.REQUESTING_ENGINE_TRANSACTION_ID = r.trx_id")
        for r in cur.fetchall():
            waiter = str(r['waiter'])
            if waiter in rows:
                rows[waiter].update({'lock_type': r.get('lock_type'),
                                     'lock_mode': r.get('lock_mode'),
                                     'lock_object': r.get('lock_object')})
    except Exception as e:
        degrade.note('ash.mysql_lock_detail', '锁明细不可用(performance_schema.data_locks)', e)
    out = []
    for r in rows.values():
        nd = native.get(r['session_id'])
        r['sql_id'] = (nd or '')[:32] or None
        r['sql_digest'] = unified_digest(db_type, nd, r['sql_text'])
        r['wait_class'] = classify(db_type, r)
        out.append(r)
    return out


def _ash_pg(cur, *, scope_database=False):
    # pg_blocking_pids takes an exclusive lock-manager snapshot. Call it only
    # for actual lock waiters and evaluate once per row.
    database_filter = "AND a.datname = current_database() " if scope_database else ""
    cur.execute(
        "WITH sampled AS MATERIALIZED ("
        "SELECT a.pid AS session_id, a.usename AS user_name, a.client_addr AS client_host, "
        "a.datname AS db_name, a.state AS command, a.state, "
        "a.wait_event_type, a.wait_event, a.application_name AS module, "
        "a.backend_type AS program, a.query_id, "
        "EXTRACT(EPOCH FROM (now()-a.query_start))::int AS active_secs, "
        "LEFT(a.query,500) AS sql_text, "
        "CASE WHEN a.wait_event_type = 'Lock' THEN pg_blocking_pids(a.pid) ELSE '{}'::integer[] END AS blockers "
        "FROM pg_stat_activity a "
        "WHERE a.state IS NOT NULL AND a.state<>'idle' "
        + database_filter +
        "AND NOT (a.application_name = 'dbaiops-target' AND a.usename = current_user) "
        "AND a.backend_type='client backend' AND a.pid <> pg_backend_pid()) "
        "SELECT sampled.*, blockers[1] AS blocker_id, cardinality(blockers)>0 AS is_blocked FROM sampled")
    cols = [d[0] for d in cur.description]
    raw_rows = [dict(zip(cols, row)) for row in cur.fetchall()]
    # 锁明细 (被阻塞行)
    lock_detail = {}
    if any(r.get('is_blocked') for r in raw_rows):
        try:
            cur.execute(
                "SELECT l.pid, l.locktype AS lock_type, l.mode AS lock_mode, "
                "COALESCE(n.nspname||'.'||c.relname, l.locktype) AS lock_object "
                "FROM pg_locks l "
                "LEFT JOIN pg_class c ON c.oid = l.relation "
                "LEFT JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE NOT l.granted")
            for pid, lt, lm, lo in cur.fetchall():
                lock_detail[str(pid)] = (lt, lm, lo)
        except Exception as e:
            # W6-L2: 取不到锁明细时阻塞页的"争用对象"列会是空的 ——
            # 看起来像"没有争用"，其实是查不到，必须留痕区分
            degrade.note('ash.pg_lock_detail', 'pg_locks 不可读(通常是权限不足)', e)
    out = []
    for r in raw_rows:
        sid = str(r.get('session_id'))
        qid = r.get('query_id')
        lt, lm, lo = lock_detail.get(sid, (None, None, None))
        row = {
            'session_id': sid, 'user_name': r.get('user_name'),
            'client_host': str(r.get('client_host') or ''), 'db_name': r.get('db_name'),
            'command': r.get('command'), 'state': r.get('state'),
            'wait_event_type': r.get('wait_event_type'),
            'wait_event': r.get('wait_event'), 'active_secs': r.get('active_secs') or 0,
            'is_blocked': bool(r.get('is_blocked')),
            'blocker_id': str(r.get('blocker_id')) if r.get('blocker_id') else None,
            'sql_text': r.get('sql_text'),
            'sql_id': str(qid) if qid not in (None, 0) else None,
            'program': r.get('program'), 'module': r.get('module'),
            'lock_type': lt, 'lock_mode': lm, 'lock_object': lo,
            # PG 的 query_start 即当前语句起点，被阻塞时就是锁等待时长
            'wait_secs': (r.get('active_secs') or 0) if r.get('is_blocked') else None,
            'trx_age_secs': None,
        }
        row['sql_digest'] = unified_digest('pgsql', row['sql_id'], row['sql_text'])
        row['wait_class'] = classify('pgsql', row)
        out.append(row)
    return out


# Oracle row_wait 对象名缓存。
# BUG-114: 原先键只有 object_id，注释写"object_id 全库唯一即可按连接域缓存" ——
# 这个前提不成立：object_id 只在**单个数据库内**唯一。纳管多套 Oracle 时，
# 阻塞分析页的"争用对象"列会显示另一套库的表名，DBA 据此排查会走进死胡同。
# 监控系统给出错误的线索，比不给更有害。现在键加 config_id，并改用 LRU
# 淘汰（原实现满了就整体 clear()，命中率会周期性归零）。
_ORA_OBJ_CACHE = OrderedDict()   # (config_id, object_id) -> owner.object_name
_ORA_OBJ_CACHE_MAX = 2048
_ORA_OBJ_LOCK = threading.Lock()


def _obj_cache_get(config_id, objno):
    with _ORA_OBJ_LOCK:
        key = (config_id, objno)
        if key in _ORA_OBJ_CACHE:
            _ORA_OBJ_CACHE.move_to_end(key)
            return _ORA_OBJ_CACHE[key]
    return None


def _obj_cache_put(config_id, objno, name):
    with _ORA_OBJ_LOCK:
        key = (config_id, objno)
        _ORA_OBJ_CACHE[key] = name
        _ORA_OBJ_CACHE.move_to_end(key)
        while len(_ORA_OBJ_CACHE) > _ORA_OBJ_CACHE_MAX:
            _ORA_OBJ_CACHE.popitem(last=False)


def _ash_oracle(cur, db_type='oracle', config_id=None):
    cur.execute(
        "SELECT s.sid||','||s.serial# AS session_id, s.sql_id, s.username AS user_name, "
        "s.machine AS client_host, s.program, s.module, s.status AS command, "
        "s.state, s.event AS wait_event, s.wait_class AS raw_wait_class, "
        "s.last_call_et AS active_secs, s.blocking_session AS blocker_id, "
        "CASE WHEN s.blocking_session IS NOT NULL THEN 1 ELSE 0 END AS is_blocked, "
        "s.row_wait_obj# AS wait_objno, s.sid AS sid_only "
        "FROM v$session s WHERE s.type='USER' "
        "AND (s.status='ACTIVE' OR s.blocking_session IS NOT NULL) "
        "AND NOT (s.wait_class='Idle' AND s.blocking_session IS NULL) "
        "AND s.sid <> SYS_CONTEXT('USERENV','SID')")
    cols = [d[0].lower() for d in cur.description]
    raw_rows = [dict(zip(cols, row)) for row in cur.fetchall()]
    # 对象名批量补查 + 缓存 (按 config_id 隔离)
    need_obj = sorted({int(r['wait_objno']) for r in raw_rows
                       if r.get('wait_objno') and int(r['wait_objno']) > 0
                       and _obj_cache_get(config_id, int(r['wait_objno'])) is None})
    if need_obj:
        try:
            chunk = need_obj[:50]
            binds = ','.join(f':{i + 1}' for i in range(len(chunk)))
            cur.execute(f"SELECT object_id, owner||'.'||object_name FROM dba_objects "
                        f"WHERE object_id IN ({binds})", chunk)
            for oid, name in cur.fetchall():
                _obj_cache_put(config_id, int(oid), name)
        except Exception as e:
            # W6-L2: 可选字段补查失败不中断采样，但必须留痕
            from monitor import degrade
            degrade.note('ash.oracle_objname', exc=e)
    # BUG-124: Oracle 分支此前硬编码 sql_text=None，连锁导致 _raw_sql_text() 在
    # ASH/sql_stat 里都找不到 Oracle 原文 → SQL 详情页 sql_text_sample 为空 →
    # 索引优化建议整块失效。Oracle 是本项目最重要的纳管对象，SQL 监控 Tab
    # 在 Oracle 上基本是空的。这里从 v$sqlstats 批量补查原文。
    sql_texts = {}
    ora_sql_ids = sorted({r['sql_id'] for r in raw_rows if r.get('sql_id')})
    if ora_sql_ids:
        try:
            chunk = ora_sql_ids[:100]
            binds = ','.join(f':{i + 1}' for i in range(len(chunk)))
            cur.execute(f"SELECT sql_id, SUBSTR(sql_text,1,500) FROM v$sqlstats "
                        f"WHERE sql_id IN ({binds})", chunk)
            sql_texts = {sid: txt for sid, txt in cur.fetchall()}
        except Exception as e:
            logger.debug("[ASH] Oracle sql_text 补查失败: %s", e)
            # W6-L2: 补查失败 → SQL 详情页原文缺失，属功能降级，留痕
            from monitor import degrade
            degrade.note('ash.oracle_sqltext', exc=e)
    # 锁类型/模式补查 (被阻塞行)
    lock_detail = {}
    blocked_sids = [int(r['sid_only']) for r in raw_rows if r.get('is_blocked')]
    if blocked_sids:
        try:
            chunk = blocked_sids[:50]
            binds = ','.join(f':{i + 1}' for i in range(len(chunk)))
            cur.execute(f"SELECT sid, type, request FROM v$lock "
                        f"WHERE sid IN ({binds}) AND request > 0", chunk)
            for sid, ltype, req in cur.fetchall():
                lock_detail[int(sid)] = (ltype, f"req:{req}")
        except Exception as e:
            # W6-L2: 锁明细补查失败不中断，留痕
            from monitor import degrade
            degrade.note('ash.oracle_lockdetail', exc=e)
    out = []
    for r in raw_rows:
        objno = int(r['wait_objno']) if r.get('wait_objno') else 0
        lt, lm = lock_detail.get(int(r['sid_only']), (None, None))
        # Oracle 的 last_call_et 是"距上次调用的秒数"，被阻塞时即等待时长
        active = r.get('active_secs') or 0
        row = {
            'session_id': str(r.get('session_id')), 'user_name': r.get('user_name'),
            'client_host': r.get('client_host'), 'db_name': None,
            'command': r.get('command'), 'state': r.get('state'),
            'raw_wait_class': r.get('raw_wait_class'),
            'wait_event': r.get('wait_event'), 'active_secs': active,
            'is_blocked': bool(r.get('is_blocked')),
            'blocker_id': str(r.get('blocker_id')) if r.get('blocker_id') else None,
            'sql_text': sql_texts.get(r.get('sql_id')),
            'sql_id': r.get('sql_id'), 'program': r.get('program'), 'module': r.get('module'),
            'lock_type': lt, 'lock_mode': lm,
            'lock_object': _obj_cache_get(config_id, objno) if objno > 0 else None,
            'wait_secs': active if r.get('is_blocked') else None,
            'trx_age_secs': None,
        }
        row['sql_digest'] = unified_digest(db_type, row['sql_id'], row['sql_text'])
        row['wait_class'] = classify(db_type, row)
        out.append(row)
    return out


def _ash_dm(cur, config_id=None):
    """达梦 DM8 ASH 采样。

    DB-009 实测（127.0.0.1:5236 DM8）：DM8 无 v$session（单数）视图，也无
    V$SESSIONS.USER_ID 列；实际会话视图为 V$SESSIONS，列为
    SESS_ID / USER_NAME / STATE / CLNT_IP / CLNT_HOST / APPNAME /
    SQL_TEXT / SQL_ID / TRX_ID / CREATE_TIME。

    桌面端复核补强（2026-11-06）：
      * V$SESSIONS 无阻塞列 ⇒ 阻塞判定改由 V$LOCK.BLOCKED 得出，
        关联键是 **TRX_ID**（V$LOCK 没有 SESS_ID 列）；
      * 会话存活时长用 (SYSDATE - CREATE_TIME)*86400，不再恒为 0。
    两条均已在 DM8 实库直连实测通过。
    """
    cur.execute(
        "SELECT SESS_ID, USER_NAME, STATE, CLNT_IP, CLNT_HOST, APPNAME, "
        "SUBSTR(SQL_TEXT, 1, 500) as SQL_TEXT, SQL_ID, TRX_ID, CREATE_TIME, "
        "ROUND((SYSDATE - CREATE_TIME) * 86400, 1) as ACTIVE_SECS "
        "FROM V$SESSIONS WHERE USER_NAME IS NOT NULL")
    cols = [d[0].lower() for d in cur.description]
    raw_rows = [dict(zip(cols, row)) for row in cur.fetchall()]

    # 阻塞判定：V$LOCK.BLOCKED = 1 表示该事务的锁正被别的会话等待
    blocked_trx = {}
    try:
        cur.execute(
            "SELECT TRX_ID, COUNT(*), MAX(LMODE), MAX(LTYPE) FROM V$LOCK "
            "WHERE BLOCKED > 0 GROUP BY TRX_ID")
        for trx_id, cnt, lmode, ltype in cur.fetchall():
            blocked_trx[str(trx_id)] = (int(cnt or 0), lmode, ltype)
    except Exception as e:  # noqa: BLE001
        logger.debug("[ASH] DM 阻塞判定补查失败: %s", e)
        from monitor import degrade
        degrade.note('ash.dm_block_detail', exc=e)

    out = []
    for r in raw_rows:
        b = blocked_trx.get(str(r.get('trx_id')))
        active = r.get('active_secs') or 0
        row = {
            'session_id': str(r.get('sess_id')), 'user_name': r.get('user_name'),
            'client_host': r.get('clnt_host'), 'db_name': None,
            'command': r.get('state'), 'state': r.get('state'),
            'raw_wait_class': None,
            'wait_event': None, 'active_secs': active,
            'is_blocked': bool(b),
            'blocker_id': None,
            'sql_text': r.get('sql_text'),
            'sql_id': r.get('sql_id'), 'program': r.get('appname'), 'module': None,
            'lock_type': b[2] if b else None,
            'lock_mode': b[1] if b else None,
            'lock_object': None,
            'wait_secs': active if b else None,
            'trx_age_secs': None,
        }
        row['sql_digest'] = unified_digest('dm', row['sql_id'], row['sql_text'])
        row['wait_class'] = classify('dm', row)
        out.append(row)
    return out


def sample_sessions(cur, db_type: str, config_id=None, *, scope_database=False) -> list:
    """采样一次会话快照。

    config_id 用于按实例隔离 Oracle 对象名缓存（BUG-114）；
    其余库型不需要，保持可选以兼容既有调用点。
    """
    if db_type in ('mysql', 'tdsql', 'gbase'):
        return _ash_mysql_family(cur, db_type)
    if db_type in ('pgsql', 'postgresql'):
        return _ash_pg(cur, scope_database=scope_database)
    if db_type == 'oracle':
        return _ash_oracle(cur, db_type, config_id=config_id)
    if db_type == 'dm':
        return _ash_dm(cur, config_id=config_id)
    return []


# ---- 黄金状态量 (轻量; 仅用于 L1 conn_high 兜底) ----
def golden_metrics(cur, db_type: str) -> dict:
    m = {}
    try:
        if db_type in ('mysql', 'tdsql', 'gbase'):
            cur.execute("SHOW GLOBAL STATUS LIKE 'Threads_connected'")
            r = cur.fetchone()
            tc = int(r['Value']) if r else 0
            cur.execute("SHOW VARIABLES LIKE 'max_connections'")
            r = cur.fetchone()
            mc = int(r['Value']) if r else 0
            m['threads_connected'] = tc
            m['max_connections'] = mc
            m['conn_usage_pct'] = round(tc / mc * 100, 2) if mc else 0
        elif db_type in ('pgsql', 'postgresql'):
            cur.execute("SELECT count(*) FROM pg_stat_activity")
            tc = cur.fetchone()[0]
            cur.execute("SHOW max_connections")
            mc = int(cur.fetchone()[0])
            m['threads_connected'] = tc
            m['max_connections'] = mc
            m['conn_usage_pct'] = round(tc / mc * 100, 2) if mc else 0
        elif db_type == 'oracle':
            cur.execute("SELECT count(*) FROM v$session WHERE type='USER'")
            tc = cur.fetchone()[0]
            cur.execute("SELECT value FROM v$parameter WHERE name='sessions'")
            row = cur.fetchone()
            mc = int(row[0]) if row and row[0] else 0
            m['threads_connected'] = tc
            m['max_connections'] = mc
            m['conn_usage_pct'] = round(tc / mc * 100, 2) if mc else 0
        elif db_type == 'dm':
            # DM8 会话视图为 V$SESSIONS（复数），上限参数名为 MAX_SESSIONS
            cur.execute("SELECT count(*) FROM V$SESSIONS")
            tc = cur.fetchone()[0]
            cur.execute("SELECT value FROM v$parameter WHERE name='MAX_SESSIONS'")
            row = cur.fetchone()
            mc = int(row[0]) if row and row[0] else 0
            m['threads_connected'] = tc
            m['max_connections'] = mc
            m['conn_usage_pct'] = round(tc / mc * 100, 2) if mc else 0
    except Exception as e:
        logger.debug("golden_metrics(%s) 部分失败: %s", db_type, e)
        # W6-L2: 黄金状态量部分缺失，仪表盘数据不完整，留痕
        from monitor import degrade
        degrade.note(f'sentinel.golden_metrics.{db_type}', exc=e)
    return m


class InstanceSentinel:
    """单实例哨兵线程逻辑。"""

    def __init__(self, config, assert_owner=None, *, scope_database=False):
        self.config = config
        self.assert_owner = assert_owner or (lambda: None)
        self.scope_database = scope_database
        self.db_type = config.db_type.lower()
        self.conn = None
        self._conn_created_at = 0.0
        self.consecutive_fail = 0
        self.first_fail_at = None
        self.down_reported = False
        self.last_ash_at = 0.0
        self._stop = threading.Event()
        # 配置指纹: 供 SentinelManager 检测实例配置变更后重建 (BUG-113)
        self.config_fingerprint = config_fingerprint(config)
        # 7A-05: ASH 背压降频 (采样过慢时间隔翻倍, 恢复后逐步回落)
        self.ash_interval_cfg = ash_interval_sec()
        self.ash_interval_eff = self.ash_interval_cfg
        self._ash_slow_streak = 0
        self._ash_fast_streak = 0

    def stop(self):
        self._stop.set()

    def _connect(self):
        from monitor.db_connector import DbConnector
        # 采集一律只读；语句超时略小于采样间隔，避免慢查询把采样线程钉住
        self.conn = DbConnector.get_connection(
            self.config,
            statement_timeout_ms=max(2000, self.ash_interval_eff * 1000 - 500),
            readonly=True)
        self._conn_created_at = time.time()
        return self.conn

    def _close_conn(self):
        try:
            if self.conn:
                self.conn.close()
        except Exception:
            pass
        self.conn = None

    def _recycle_if_stale(self):
        """BUG-110: 长连接定期重建，避免任何形式的资源累积（游标句柄、
        服务端会话内存、以及驱动侧未回收的事务状态）。"""
        from monitor import appconf
        max_age = appconf.get('SENTINEL_CONN_MAX_AGE_SEC')
        if self.conn and max_age > 0 and (time.time() - self._conn_created_at) > max_age:
            logger.debug("[哨兵] %s 连接超龄(%ds), 重建", self.config.name, max_age)
            self._close_conn()

    def _end_txn(self):
        """结束隐式事务。连接已开 autocommit 时是无害的空操作；
        对未开启 autocommit 的驱动（pyodbc/oracledb）则避免长事务残留。"""
        try:
            if self.conn is not None and hasattr(self.conn, 'rollback'):
                self.conn.rollback()
                if self.db_type == 'oracle':
                    from contextlib import closing
                    with closing(self.conn.cursor()) as cur:
                        cur.execute('SET TRANSACTION READ ONLY')
        except Exception as exc:
            logger.warning('哨兵事务重置失败，连接已废弃 (%s)', type(exc).__name__)
            self._close_conn()

    def _cursor(self):
        return self.conn.cursor()

    def _ping(self):
        cur = self._cursor()
        try:
            cur.execute("SELECT 1 FROM DUAL" if self.db_type in ('oracle', 'dm') else "SELECT 1")
            cur.fetchone()
        finally:
            try:
                cur.close()
            except Exception:
                pass

    def _recent_collect_success(self, within_sec=90) -> bool:
        """双路确认: 最近 within_sec 内是否有成功采集 (MonitorLog status=UP)。"""
        import datetime
        since = timezone.now() - datetime.timedelta(seconds=within_sec)
        try:
            from monitor.models import MonitorLog
            return MonitorLog.objects.filter(
                config=self.config, status='UP', create_time__gte=since).exists()
        except Exception:
            return False

    def _emit_down(self, recovered=False):
        self.assert_owner()
        from monitor.redis_bus import emit_event
        from monitor.detectors.metric_category import category_for_signal
        emit_event({
            'config_id': self.config.id, 'db_type': self.db_type, 'source': 'sentinel',
            'signal': 'instance_down', 'metric_key': 'instance_down',
            'value': 0 if recovered else 1, 'threshold': 1,
            'severity': 'info' if recovered else 'critical',
            'occurred_at': (self.first_fail_at or timezone.now()).isoformat(),
            'dedup_key': f"{self.config.id}:instance_down",
            'category': category_for_signal('instance_down'),
            'detail': {'recovered': recovered, 'consecutive_fail': self.consecutive_fail},
        })

    def probe(self):
        """一次探活 + 黄金量 → 命中 L1 则发事件。"""
        from monitor.redis_bus import emit_event
        from monitor.detectors.l1_hard import detect_l1
        try:
            self._recycle_if_stale()
            if self.conn is None:
                self._connect()
            self._ping()
            self.assert_owner()
            # 探活成功
            if self.consecutive_fail > 0 and self.down_reported:
                self._emit_down(recovered=True)  # 恢复
            self.consecutive_fail = 0
            self.first_fail_at = None
            self.down_reported = False
            # 黄金量 → L1 conn_high
            try:
                cur = self._cursor()
                try:
                    gm = golden_metrics(cur, self.db_type)
                finally:
                    cur.close()
                for e in detect_l1(self.config, gm):
                    if e['signal'] == 'conn_high':
                        e['source'] = 'sentinel'
                        emit_event(e)
            except Exception as e:
                # W6-L2: 这里静默会让 conn_high 这条 L1 告警**彻底失效**，
                # 而连接数打满恰恰是最需要及时发现的故障之一
                degrade.note('sentinel.golden_metrics',
                             f'{self.config.name} 黄金指标采集或 L1 检测失败', e)
            finally:
                self._end_txn()
        except Exception as e:
            self.consecutive_fail += 1
            if self.first_fail_at is None:
                self.first_fail_at = timezone.now()
            self._close_conn()
            from monitor import appconf
            threshold = appconf.get('SENTINEL_FAIL_THRESHOLD')
            if self.consecutive_fail >= threshold and not self.down_reported:
                if not self._recent_collect_success(90):
                    self._emit_down(recovered=False)
                    self.down_reported = True
            logger.debug("哨兵探活失败 %s (fail=%d): %s",
                         self.config.name, self.consecutive_fail, e)

    def _ash_backpressure(self, elapsed: float):
        """7A-05: 连续 2 次采样 >800ms → 间隔×2(上限30s); 恢复 10 次后逐步减半回落。"""
        if elapsed > 0.8:
            self._ash_slow_streak += 1
            self._ash_fast_streak = 0
            if self._ash_slow_streak >= 2 and self.ash_interval_eff < 30:
                self.ash_interval_eff = min(self.ash_interval_eff * 2, 30)
                self._ash_slow_streak = 0
                logger.warning("[ASH背压] %s 采样慢(%.2fs), 间隔升至 %ds",
                               self.config.name, elapsed, self.ash_interval_eff)
                try:
                    from monitor.timeseries import get_timeseries_storage
                    get_timeseries_storage().write_metric(
                        self.config.id, 'ash_backoff', self.ash_interval_eff)
                except Exception:
                    pass
        else:
            self._ash_slow_streak = 0
            if self.ash_interval_eff > self.ash_interval_cfg:
                self._ash_fast_streak += 1
                if self._ash_fast_streak >= 10:
                    self.ash_interval_eff = max(self.ash_interval_cfg,
                                                self.ash_interval_eff // 2)
                    self._ash_fast_streak = 0
                    logger.info("[ASH背压] %s 恢复, 间隔回落至 %ds",
                                self.config.name, self.ash_interval_eff)

    def ash_sample(self):
        """一次 ASH 采样 → 写 session_sample + 即时阻塞检测。"""
        if not getattr(settings, 'ASH_ENABLED', True):
            return
        if self.conn is None:
            return  # 连接不可用时跳过(探活会重建)
        t0 = time.time()
        try:
            cur = self._cursor()
            try:
                rows = sample_sessions(cur, self.db_type, config_id=self.config.id,
                                       scope_database=self.scope_database)
            finally:
                cur.close()
        except Exception as e:
            logger.debug("ASH 采样失败 %s: %s", self.config.name, e)
            # W6-L2: 单次采样失败本轮跳过，但性能数据出现断点，留痕
            from monitor import degrade
            degrade.note('ash.sample', reason=self.config.name, exc=e)
            return
        finally:
            self._end_txn()
        self.assert_owner()
        self._ash_backpressure(time.time() - t0)
        if not rows:
            # PG enumerated all active client sessions successfully. Record the
            # empty snapshot separately so it never appears as a synthetic session.
            if self.db_type in ('pgsql', 'postgresql'):
                from monitor.timeseries import get_timeseries_storage
                get_timeseries_storage().write_metric(self.config.id, 'ash_empty_snapshot', 0)
            return
        from monitor.collection_privacy import minimize_observation
        rows = minimize_observation(rows)
        gap = int(self.ash_interval_eff)
        for r in rows:
            r['sample_gap_sec'] = gap
        # 写超表
        try:
            from monitor.timeseries import get_timeseries_storage
            get_timeseries_storage().write_session_samples(self.config.id, self.db_type, rows)
        except Exception as e:
            logger.debug("session_sample 写入失败: %s", e)
            # W6-L2: 采样成功但时序写入失败 → 图表断点，留痕
            from monitor import degrade
            degrade.note('ash.write_samples', exc=e)
        # 即时阻塞检测 + 长事务检测 (7D-02)
        try:
            from monitor.detectors.l1_hard import (detect_blocked_from_ash,
                                                   detect_long_trx_from_ash)
            from monitor.redis_bus import emit_event
            for e in detect_blocked_from_ash(self.config, rows, timezone.now()):
                emit_event(e)
            for e in detect_long_trx_from_ash(self.config, rows):
                emit_event(e)
        except Exception as e:
            logger.debug("阻塞检测失败: %s", e)
            # W6-L2: 阻塞/长事务检测失败 → 告警缺口，留痕
            from monitor import degrade
            degrade.note('ash.blocking_detect', exc=e)

    def run_loop(self):
        """采样主循环。

        BUG-113(a): 原实现里 close_old_connections() 未被 try 包裹 —— Django
        数据库短暂不可用时抛异常，循环直接退出、线程结束。而 _refresh() 只判断
        `cid not in self.sentinels`，条目还在字典里，于是**永远不会重建**：
        该实例的探活与 ASH 采样静默停止，监控大盘上看不出任何异常，
        直到有人发现某个库的性能数据断了几天。
        """
        probe_interval = sentinel_interval_sec()
        last_probe_at = 0.0
        while not self._stop.is_set():
            try:
                close_old_connections()
                with central_ownership(self.config.id) as owned:
                    now = time.time()
                    if owned and now - last_probe_at >= probe_interval:
                        self.probe()
                        last_probe_at = now
                    if owned and time.time() - self.last_ash_at >= self.ash_interval_eff:
                        self.ash_sample()
                        self.last_ash_at = time.time()
            except Exception as e:
                logger.exception("[哨兵] %s 主循环异常，本轮跳过: %s",
                                 self.config.name, e)
                # W6-L2: 主循环异常留痕（BUG-113 的教训：静默停止不可接受）
                from monitor import degrade
                degrade.note('sentinel.loop', reason=self.config.name, exc=e)
            finally:
                try:
                    dj_conn.close()
                except Exception:
                    pass
            # W4 自监控：上报哨兵心跳（失败不影响主循环）
            from monitor.self_monitor import report as _hb_report
            _hb_report('sentinel', {'config_id': self.config.id})
            # 步进 = 两周期的较小者 (ASH 5s < 探活 8s 时以 ASH 为准)
            self._stop.wait(max(1, min(probe_interval, self.ash_interval_eff)))
        self._close_conn()


def config_fingerprint(cfg):
    """实例连接相关配置的指纹。任一项变化都需要重建哨兵。"""
    return (cfg.host, cfg.port, cfg.username, cfg.service_name,
            cfg.db_type, cfg.password)


class SentinelManager:
    """管理所有实例哨兵线程, 每 60s 刷新实例列表。"""

    SUPPORTED = ('mysql', 'tdsql', 'gbase', 'pgsql', 'oracle', 'dm')

    def __init__(self):
        self.sentinels = {}   # config_id -> InstanceSentinel
        self.threads = {}     # config_id -> Thread
        self._stop = threading.Event()

    def _start_one(self, cfg):
        s = InstanceSentinel(cfg)
        t = threading.Thread(target=s.run_loop, name=f"sentinel-{cfg.id}", daemon=True)
        self.sentinels[cfg.id] = s
        self.threads[cfg.id] = t
        t.start()
        return s

    def _refresh(self):
        """对齐实例列表。

        BUG-113: 除了新增/移除，还必须处理两种此前被忽略的情况：
          (a) 线程已死（未捕获异常导致 run_loop 退出）→ 重建，否则永久静默
          (b) 实例连接配置变更（改了 host/port/密码）→ 重建，
              否则哨兵一直用启动时快照的旧配置连接，并持续误报 instance_down
        """
        from monitor.models import DatabaseConfig
        active = {c.id: c for c in central_configs(DatabaseConfig.objects.filter(is_active=True))
                  if c.db_type in self.SUPPORTED}

        for cid, cfg in active.items():
            s = self.sentinels.get(cid)
            t = self.threads.get(cid)
            if s is None:
                self._start_one(cfg)
                logger.info("哨兵启动: %s (%s)", cfg.name, cfg.db_type)
                continue
            thread_dead = t is None or not t.is_alive()
            cfg_changed = s.config_fingerprint != config_fingerprint(cfg)
            if thread_dead or cfg_changed:
                logger.warning("哨兵重建: %s (线程已死=%s, 配置变更=%s)",
                               cfg.name, thread_dead, cfg_changed)
                s.stop()
                self._start_one(cfg)

        for cid in list(self.sentinels.keys()):
            if cid not in active:
                self.sentinels[cid].stop()
                del self.sentinels[cid]
                self.threads.pop(cid, None)
                logger.info("哨兵停止: config_id=%s", cid)

    def run(self):
        from monitor.redis_bus import ensure_groups
        ensure_groups()
        logger.info("哨兵进程启动 (interval=%ss, ash=%ss)",
                    sentinel_interval_sec(), ash_interval_sec())
        while not self._stop.is_set():
            try:
                close_old_connections()
                self._refresh()
            except Exception as e:
                logger.error("哨兵刷新实例失败: %s", e)
            # W4 自监控：管理器级心跳（含当前哨兵数）
            from monitor.self_monitor import report as _hb_report
            _hb_report('sentinel', {'instances': len(self.sentinels)})
            self._stop.wait(60)

    def stop(self):
        self._stop.set()
        for s in self.sentinels.values():
            s.stop()


class PooledSentinelManager:
    """Schedule probe and ASH deadlines without a permanent thread per database."""

    def __init__(self, shard, leader):
        from monitor import appconf
        self.shard = shard
        self.leader = leader
        self.width = appconf.get('SENTINEL_WORKERS')
        self.instances = {}
        self.deadlines = {}
        self.in_flight = {}
        self._stop = threading.Event()

    def _refresh(self, now):
        from monitor.models import DatabaseConfig
        eligible = central_configs(DatabaseConfig.objects.filter(is_active=True, db_type__in=SentinelManager.SUPPORTED))
        configs = {cfg.pk: cfg for cfg in self.shard.restrict(eligible)}
        for pk, sentinel in list(self.instances.items()):
            if pk in self.in_flight:
                continue
            cfg = configs.get(pk)
            if cfg is None or sentinel.config_fingerprint != config_fingerprint(cfg):
                sentinel._close_conn()
                del self.instances[pk]
                del self.deadlines[pk]
        for pk, cfg in configs.items():
            if pk not in self.instances:
                self.instances[pk] = InstanceSentinel(cfg, self.leader.assert_leader, scope_database=True)
                at = now + (pk // self.shard.count % 100) * min(ash_interval_sec(), 5) / 100
                self.deadlines[pk] = (at, at)

    def _sample(self, sentinel, probe, ash):
        try:
            self.leader.assert_leader()
            with central_ownership(sentinel.config.id) as owned:
                if not owned:
                    return
                if probe:
                    sentinel.probe()
                elif ash and not sentinel.consecutive_fail:
                    sentinel._connect()
                if ash and sentinel.conn is not None:
                    self.leader.assert_leader()
                    sentinel.ash_sample()
        finally:
            # Concurrent slots bound both threads and target connections.
            sentinel._close_conn()
            dj_conn.close()

    def _dispatch(self, pool, now):
        for pk, task in list(self.in_flight.items()):
            if task.done():
                del self.in_flight[pk]
                try:
                    task.result()
                except Exception:
                    logger.exception('哨兵任务失败 config_id=%s', pk)
        slots = self.width - len(self.in_flight)
        if slots <= 0:
            return
        ordered = sorted(self.deadlines, key=lambda pk: min(self.deadlines[pk]))
        for pk in ordered:
            probe_at, ash_at = self.deadlines[pk]
            if min(probe_at, ash_at) > now:
                break
            if pk in self.in_flight:
                continue
            sentinel = self.instances[pk]
            probe, ash = probe_at <= now, ash_at <= now
            self.in_flight[pk] = pool.submit(self._sample, sentinel, probe, ash)
            self.deadlines[pk] = (now + sentinel_interval_sec() if probe else probe_at,
                                  now + sentinel.ash_interval_eff if ash else ash_at)
            slots -= 1
            if slots == 0:
                break

    def run(self):
        from monitor.self_monitor import report
        next_refresh = 0.0
        try:
            with ThreadPoolExecutor(max_workers=self.width, thread_name_prefix='ash') as pool:
                while not self._stop.is_set():
                    self.leader.assert_leader()
                    now = time.monotonic()
                    try:
                        if now >= next_refresh:
                            close_old_connections()
                            self._refresh(now)
                            report('sentinel', {'shard': self.shard.key, 'instances': len(self.instances)})
                            next_refresh = now + 15
                        self._dispatch(pool, now)
                    except Exception:
                        logger.exception('哨兵分片调度失败 %s', self.shard.key)
                    self._stop.wait(0.25)
        finally:
            for sentinel in self.instances.values():
                sentinel._close_conn()

    def stop(self):
        self._stop.set()
