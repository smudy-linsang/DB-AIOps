# -*- coding: utf-8 -*-
"""
Phase 6A: Redis Stream 消息总线 (跨进程唯一契约源)
详细设计: phase6/00_conventions.md §3, phase6/10_phase6A_discovery.md §3

三条 Stream + 三个消费组:
  dbaiops:events    (生产: sentinel/collector; 消费组 cg_detect)
  dbaiops:diagnosis (生产: pipeline-detect;    消费组 cg_diag)
  dbaiops:verify    (生产: pipeline-执行后;     消费组 cg_verify)

编码约定: 每条消息塞单个 field "data" = json.dumps(payload)，消费端 json.loads。
"""
import json
import threading
import uuid

from django.conf import settings

STREAM_EVENTS = "dbaiops:events"
STREAM_DIAG = "dbaiops:diagnosis"
STREAM_VERIFY = "dbaiops:verify"

GROUP_DETECT = "cg_detect"
GROUP_DIAG = "cg_diag"
GROUP_VERIFY = "cg_verify"

_STREAM_GROUPS = {
    STREAM_EVENTS: GROUP_DETECT,
    STREAM_DIAG: GROUP_DIAG,
    STREAM_VERIFY: GROUP_VERIFY,
}


# BUG-112: 进程级单例客户端。原实现每次 emit 都 redis.from_url() 新建一个
# Redis 实例及其独立 ConnectionPool —— N 实例 × 每 5s ASH 采样 × 多个事件,
# 每分钟数百个连接池, 最终耗尽 Redis 的 maxclients 使整条事件流水线中断。
# redis-py 的客户端对象本身线程安全 (内部按需从池中取连接), 可安全共享。
_BUS = None
_BUS_LOCK = threading.Lock()


def get_bus():
    """获取 Redis 客户端单例 (复用 settings.REDIS_URL)"""
    global _BUS
    if _BUS is None:
        with _BUS_LOCK:
            if _BUS is None:
                from monitor.redis_client import create_client
                _BUS = create_client()
    return _BUS


def reset_bus():
    """丢弃当前客户端单例 (测试隔离 / 配置变更后重建)。"""
    global _BUS
    with _BUS_LOCK:
        old, _BUS = _BUS, None
    if old is not None:
        try:
            old.close()
        except Exception:
            pass


def ensure_groups(bus=None):
    """幂等创建三个消费组 (XGROUP CREATE ... MKSTREAM)。已存在则忽略 BUSYGROUP。"""
    bus = bus or get_bus()
    for stream, group in _STREAM_GROUPS.items():
        try:
            bus.xgroup_create(name=stream, groupname=group, id='0', mkstream=True)
        except Exception as e:
            if 'BUSYGROUP' not in str(e):
                raise
    return True


def _maxlen():
    return int(getattr(settings, 'PIPELINE_STREAM_MAXLEN', 100000))


def _xadd(stream, payload, bus=None):
    bus = bus or get_bus()
    return bus.xadd(stream, {'data': json.dumps(payload, default=str)},
                    maxlen=_maxlen(), approximate=True)


def emit_event(payload: dict, bus=None) -> str:
    """发布事件到 dbaiops:events。payload 需符合 conventions#3.1。
    自动补 schema/event_uid (缺失时)。返回 stream message id (str)。"""
    payload = dict(payload)
    payload.setdefault('schema', '1')
    payload.setdefault('event_uid', 'EVT-' + uuid.uuid4().hex[:12])
    mid = _xadd(STREAM_EVENTS, payload, bus)
    return mid.decode() if isinstance(mid, bytes) else str(mid)


def emit_diagnosis(incident_id: str, config_id: int, trigger: str = 'created', bus=None) -> str:
    payload = {'schema': '1', 'incident_id': incident_id,
               'config_id': config_id, 'trigger': trigger}
    mid = _xadd(STREAM_DIAG, payload, bus)
    return mid.decode() if isinstance(mid, bytes) else str(mid)


def emit_verify(payload: dict, bus=None) -> str:
    payload = dict(payload)
    payload.setdefault('schema', '1')
    mid = _xadd(STREAM_VERIFY, payload, bus)
    return mid.decode() if isinstance(mid, bytes) else str(mid)


def read_group(stream, group, consumer, count=50, block_ms=2000, bus=None):
    """XREADGROUP 读一批新消息。返回 [(msg_id_str, payload_dict), ...]。"""
    bus = bus or get_bus()
    resp = bus.xreadgroup(groupname=group, consumername=consumer,
                          streams={stream: '>'}, count=count, block=block_ms)
    return [_decode(msg_id, fields) for _, messages in resp for msg_id, fields in messages]


def _decode(msg_id, fields):
    mid = msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)
    try:
        payload = json.loads(fields.get(b'data') or fields.get('data') or '{}')
    except (ValueError, TypeError):
        payload = {}
    return mid, payload if isinstance(payload, dict) else {}


def reclaim(stream, group, consumer, cursor, count, bus):
    """Redis 7 returns the next PEL scan cursor, reclaimed items and trimmed IDs."""
    next_cursor, messages, deleted = bus.xautoclaim(
        stream, group, consumer, min_idle_time=10000, start_id=cursor, count=count,
    )
    return next_cursor, [_decode(mid, fields) for mid, fields in messages], deleted


def record_failed(stream, group, msg_id, payload, bus):
    """Store safe identifiers for investigation and remove the message from the PEL atomically."""
    pending = bus.xpending_range(stream, group, min=msg_id, max=msg_id, count=1)
    if not pending or pending[0]['times_delivered'] < 5:
        return False
    fields = {'source': stream, 'group': group, 'message_id': msg_id}
    for key in ('event_uid', 'incident_id', 'playbook_run_id'):
        if isinstance(payload.get(key), str):
            fields[key] = payload[key][:64]
    with bus.pipeline() as tx:
        tx.xadd('dbaiops:failed', fields, maxlen=10000, approximate=True)
        tx.xack(stream, group, msg_id)
        tx.execute()
    return True


def ack(stream, group, msg_id, bus=None):
    bus = bus or get_bus()
    return bus.xack(stream, group, msg_id)
