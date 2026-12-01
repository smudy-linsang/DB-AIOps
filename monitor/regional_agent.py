"""Run a regional read-only collector without access to the platform database."""

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
import uuid

import requests
from django.utils import timezone

from monitor import appconf, degrade
from monitor.checkers import CHECKER_MAP
from monitor.collection_privacy import minimize_observation
from monitor.db_connector import DbConnector
from monitor.regional_collection import MAX_BYTES
from monitor.sentinel import sample_sessions


logger = logging.getLogger(__name__)


class Outbox:
    def __init__(self, path, max_rows):
        self.path = path
        self.max_rows = max_rows
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        with closing(self.connect()) as conn, conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY, body TEXT NOT NULL)')
            conn.execute('CREATE TABLE IF NOT EXISTS assignments (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)')

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.execute('PRAGMA max_page_count=32768')
        return conn

    def append(self, sample):
        body = json.dumps(sample, ensure_ascii=False, allow_nan=False, default=str, separators=(',', ':'))
        if len(body.encode()) > MAX_BYTES:
            raise ValueError('区域采样超出单条上限')
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute('SELECT count(*) FROM outbox').fetchone()[0] >= self.max_rows:
                raise RuntimeError('区域采集待发送队列已满')
            conn.execute('INSERT INTO outbox(body) VALUES(?)', [body])

    def peek(self, limit=8):
        with closing(self.connect()) as conn:
            return conn.execute('SELECT id, body FROM outbox ORDER BY id LIMIT ?', [limit]).fetchall()

    def remove(self, key):
        with closing(self.connect()) as conn, conn:
            conn.execute('DELETE FROM outbox WHERE id=?', [key])

    def remember(self, assignments):
        with closing(self.connect()) as conn, conn:
            conn.execute('INSERT OR REPLACE INTO assignments(id, body) VALUES(1, ?)',
                         [json.dumps({'fetched': time.time(), 'items': assignments})])

    def assigned(self):
        with closing(self.connect()) as conn:
            row = conn.execute('SELECT body FROM assignments WHERE id=1').fetchone()
        if not row:
            return []
        cached = json.loads(row[0])
        return cached['items'] if 0 <= time.time() - cached['fetched'] <= 86400 else []


class Uplink:
    def __init__(self, endpoint, name, token_file, ca_file, cert_file, key_file, outbox):
        self.endpoint = endpoint
        self.outbox = outbox
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.verify = str(Path(ca_file))
        self.session.cert = (cert_file, key_file)
        self.session.headers.update({
            'X-Regional-Collector': name,
            'Authorization': 'Bearer ' + Path(token_file).read_text(encoding='utf-8').strip(),
        })

    def assignments(self):
        with self.session.get(self.endpoint, timeout=(3, 5), allow_redirects=False) as response:
            if response.status_code != 200:
                raise RuntimeError(f'区域分配同步失败 HTTP {response.status_code}')
            self.outbox.remember(response.json()['assignments'])

    def flush(self):
        for key, body in self.outbox.peek():
            with self.session.post(self.endpoint, data=body.encode(), timeout=(3, 5), allow_redirects=False,
                                   headers={'Content-Type': 'application/json'}) as response:
                if response.status_code in (200, 201):
                    self.outbox.remove(key)
                elif response.status_code in (400, 409, 410):
                    degrade.note('regional.outbox_discard', reason=f'中心终止接收 HTTP {response.status_code}')
                    self.outbox.remove(key)
                else:
                    raise RuntimeError(f'区域上报待重试 HTTP {response.status_code}')

    def run(self, stop):
        next_refresh = 0
        while not stop.is_set():
            try:
                if time.monotonic() >= next_refresh:
                    self.assignments()
                    next_refresh = time.monotonic() + 10
                self.flush()
            except Exception as exc:
                degrade.note('regional.uplink', reason='区域上报暂不可用', exc=exc)
                stop.wait(3)
            else:
                stop.wait(1)


def _target(assignment, credentials):
    if not isinstance(credentials, dict) or assignment['db_type'] not in CHECKER_MAP:
        return None
    passwords = credentials.get('password')
    host, username, port = (credentials.get(key) for key in ('host', 'username', 'port'))
    if not host or not username or not passwords or type(port) is not int or not 0 < port < 65536:
        return None
    pk = assignment['id']
    return SimpleNamespace(
        id=pk, pk=pk, db_type=assignment['db_type'], name=f'实例 {pk}', host=host, username=username, port=port,
        service_name=credentials.get('service_name', ''), get_password=lambda: passwords,
    )


def _collect(assignment, credentials, kind, outbox):
    cfg = _target(assignment, credentials)
    if cfg is None:
        degrade.note('regional.target', reason=f'实例 {assignment["id"]} 的本地凭据配置缺失')
        return
    try:
        with closing(DbConnector.get_connection(cfg, statement_timeout_ms=appconf.get(
                'TARGET_DB_STATEMENT_TIMEOUT_MS'), readonly=True)) as conn:
            if kind == 'metrics':
                data = {'status': 'UP', 'metrics': CHECKER_MAP[cfg.db_type](None).collect_metrics(cfg, conn)}
            else:
                with closing(conn.cursor()) as cursor:
                    rows = sample_sessions(cursor, cfg.db_type, config_id=cfg.pk)
                data = [{**row, 'sample_gap_sec': appconf.get('ASH_INTERVAL_SEC')} for row in rows[:300]]
    except Exception as exc:
        degrade.note('regional.collect', reason=f'实例 {cfg.pk} 采样失败 ({type(exc).__name__})')
        if kind != 'metrics':
            return
        data = {'status': 'DOWN', 'metrics': {'error': '采集异常，详见受控诊断记录'}}
    outbox.append({
        'id': str(uuid.uuid4()), 'instance': cfg.pk, 'epoch': assignment['regional_epoch'], 'kind': kind,
        'observed_at': timezone.now().isoformat(), 'data': minimize_observation(data),
    })


def run_agent(uplink, credentials, once=False):
    if once:
        uplink.assignments()
        for assignment in uplink.outbox.assigned():
            for kind in ('metrics', 'ash'):
                _collect(assignment, credentials.get(str(assignment['id'])), kind, uplink.outbox)
        uplink.flush()
        return
    stop = threading.Event()
    sender = threading.Thread(target=uplink.run, args=(stop,), name='regional-uplink', daemon=True)
    sender.start()
    pending = {}
    due = {}
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            while not stop.is_set():
                for key, job in list(pending.items()):
                    if job.done():
                        del pending[key]
                        try:
                            job.result()
                        except Exception as exc:
                            degrade.note('regional.outbox', reason='区域样本未能加入待发送队列', exc=exc)
                now = time.monotonic()
                for assignment in uplink.outbox.assigned():
                    pk = assignment['id']
                    for kind, interval in (
                        ('metrics', assignment['collect_interval_sec'] or 60),
                        ('ash', appconf.get('ASH_INTERVAL_SEC')),
                    ):
                        key = (pk, kind)
                        if len(pending) < 4 and key not in pending and due.get(key, 0) <= now:
                            pending[key] = pool.submit(_collect, assignment, credentials.get(str(pk)), kind, uplink.outbox)
                            due[key] = now + interval
                stop.wait(0.5)
    finally:
        stop.set()
        sender.join(timeout=10)
