# -*- coding: utf-8 -*-
"""
Phase 6A: pipeline_worker (phase6/10 §6)。

三消费组单进程多线程:
  cg_detect  : events → incident_manager.ingest_event  (6A 完整)
  cg_diag    : diagnosis → run_diagnosis               (6B 填充; 6A 骨架 XACK)
  cg_verify  : verify → 验证回路                        (6C 填充; 6A 骨架 XACK)
"""
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from django.db import connection as dj_conn

from monitor import redis_bus as rb

logger = logging.getLogger("monitor.pipeline")


def _process_detect(payload):
    from monitor.incident_manager import ingest_event
    inc = ingest_event(payload)
    if inc:
        logger.info("[detect] event %s → incident %s (%s)",
                    payload.get('event_uid'), inc.incident_id, inc.status)


def _process_diag(payload):
    from monitor.diagnosis_pipeline import run_diagnosis
    from monitor.models import Incident
    incident_id = payload.get('incident_id')
    if payload.get('trigger') == 'created' and Incident.objects.filter(
            incident_id=incident_id, status__in=('plan_ready', 'executing', 'verifying', 'resolved', 'closed')).exists():
        return
    run_diagnosis(incident_id)


def _process_verify(payload, stop_event=None):
    from monitor.verify_loop import run_verify
    run_verify(payload, stop_event)


_CONSUMERS = [
    (rb.STREAM_EVENTS, rb.GROUP_DETECT, 'pipeline-detect', _process_detect),
    (rb.STREAM_DIAG, rb.GROUP_DIAG, 'pipeline-diag', _process_diag),
    (rb.STREAM_VERIFY, rb.GROUP_VERIFY, 'pipeline-verify', _process_verify),
]


class ConsumerThread(threading.Thread):
    def __init__(self, stream, group, consumer, handler, stop_event, leader):
        super().__init__(name=f"pipe-{group}", daemon=True)
        self.stream = stream
        self.group = group
        self.consumer = consumer + '-' + uuid.uuid4().hex
        self.handler = handler
        self.stop_event = stop_event
        self.leader = leader

    def _handle(self, msg_id, payload, bus):
        try:
            self.leader.assert_leader()
            if payload:
                if self.group == rb.GROUP_VERIFY:
                    self.handler(payload, self.stop_event)
                else:
                    self.handler(payload)
            self.leader.assert_leader()
            rb.ack(self.stream, self.group, msg_id, bus=bus)
        except Exception as exc:
            if not self.stop_event.is_set():
                logger.error('消费失败 %s/%s (%s)', self.group, msg_id, type(exc).__name__)
                self.leader.assert_leader()
                if rb.record_failed(self.stream, self.group, msg_id, payload, bus):
                    logger.error('超出重试次数，消息已记入失败流 %s/%s', self.group, msg_id)
        finally:
            dj_conn.close()

    def run(self):
        bus = rb.get_bus()
        cursor, retry_at = '0-0', 0.0
        width = 4 if self.group == rb.GROUP_VERIFY else 1
        with ThreadPoolExecutor(max_workers=width) as pool:
            while not self.stop_event.is_set():
                try:
                    self.leader.assert_leader()
                    batch = []
                    if time.monotonic() >= retry_at:
                        cursor, batch, deleted = rb.reclaim(self.stream, self.group, self.consumer,
                                                            cursor, width, bus)
                        if deleted:
                            logger.error('消费组 %s 有 %d 个待处理记录被流保留策略清除', self.group, len(deleted))
                        if cursor in ('0-0', b'0-0'):
                            retry_at = time.monotonic() + 2
                    if not batch:
                        batch = rb.read_group(self.stream, self.group, self.consumer,
                                              count=width if width > 1 else 50, block_ms=1500, bus=bus)
                    if width == 1:
                        for msg_id, payload in batch:
                            if self.stop_event.is_set():
                                break
                            self._handle(msg_id, payload, bus)
                    else:
                        tasks = [pool.submit(self._handle, mid, payload, bus) for mid, payload in batch]
                        for task in tasks:
                            task.result()
                except Exception as exc:
                    if 'NOGROUP' in str(exc):
                        try:
                            rb.ensure_groups(bus)
                        except Exception:
                            logger.warning('Redis 消费组暂时不可用')
                    logger.error('消费循环异常 %s (%s)', self.group, type(exc).__name__)
                    self.stop_event.wait(2)


class Pipeline:
    def __init__(self, leader):
        self.leader = leader
        self.stop_event = threading.Event()
        self.threads = []

    def run(self):
        rb.ensure_groups()
        for stream, group, consumer, handler in _CONSUMERS:
            t = ConsumerThread(stream, group, consumer, handler, self.stop_event, self.leader)
            t.start()
            self.threads.append(t)
        logger.info("pipeline_worker 启动 (3 消费组)")
        from monitor.self_monitor import report
        try:
            while not self.stop_event.is_set():
                self.leader.assert_leader()
                if any(not worker.is_alive() for worker in self.threads):
                    raise RuntimeError('流水线消费线程退出')
                report('pipeline')
                self.stop_event.wait(15)
        except (KeyboardInterrupt, SystemExit):
            self.stop()
        finally:
            self.stop()
            for worker in self.threads:
                worker.join()

    def stop(self):
        self.stop_event.set()


def process_pending_once(max_per_stream=100):
    """调试用: 各流处理一批待处理消息后返回处理计数 (不常驻)。"""
    rb.ensure_groups()
    bus = rb.get_bus()
    counts = {}
    for stream, group, consumer, handler in _CONSUMERS:
        n = 0
        batch = rb.read_group(stream, group, consumer + '-once', count=max_per_stream,
                              block_ms=500, bus=bus)
        for msg_id, payload in batch:
            if payload:
                try:
                    handler(payload)
                except Exception as e:
                    logger.error("once 处理失败: %s", type(e).__name__)
                    continue
            rb.ack(stream, group, msg_id, bus=bus)
            n += 1
        counts[group] = n
    return counts
