"""Blocking relationships from a single session snapshot."""

def _find_cycles(edges, exclude):
    """在 waiter->blocker 有向图中找出所有环。

    每个节点出度 <= 1（一个会话只会被一个 blocker 挡住），因此从任一未访问节点
    沿边前进，要么走到没有出边的终点，要么撞回自己走过的路径 —— 即环。
    """
    seen = set(exclude)
    cycles = []
    for start in edges:
        if start in seen:
            continue
        path, index, cur = [], {}, start
        while cur in edges and cur not in seen:
            if cur in index:                      # 撞回路径 → 找到环
                cycles.append(path[index[cur]:])
                break
            index[cur] = len(path)
            path.append(cur)
            cur = edges[cur]
        seen.update(path)
    return cycles


def _build_blocking_tree(rows):
    """构建阻塞树。

    BUG-111: 原实现用 `roots = set(edges.values()) - set(edges.keys())` 求根，
    即"是别人的 blocker 且自己不是 waiter"。出现环时（A 等 B、B 等 A —— 也就是
    死锁/循环等待），环上每个节点都同时是 blocker 和 waiter，全被减掉，roots 为空，
    返回空树，前端于是显示绿色的"当前无阻塞链"。
    数据库正在死锁，而 DBA 打开阻塞分析页看到的是"一切正常" —— 比不实现更有害。
    现在补齐环检测，把环作为独立的 deadlock_cycle 根输出并优先排序。
    """
    nodes = {r['session_id']: dict(r) for r in rows if r.get('session_id')}
    edges = {}
    for r in rows:
        if r.get('is_blocked') and r.get('blocker_id'):
            edges[r['session_id']] = str(r['blocker_id'])
    # blocker 可能不在活跃样本 (Oracle 空闲持锁) → 占位节点
    for waiter, blocker in list(edges.items()):
        if blocker not in nodes:
            # Oracle session_id 形如 sid,serial; blocker_id 只有 sid → 前缀匹配
            hit = next((k for k in nodes if k.split(',')[0] == blocker), None)
            if hit:
                edges[waiter] = hit
            else:
                nodes[blocker] = {'session_id': blocker, 'user_name': None,
                                  'sql_text': None, 'active_secs': None,
                                  'wait_class': None, 'placeholder': True}
    children = {}
    for waiter, blocker in edges.items():
        children.setdefault(blocker, []).append(waiter)

    def build(sid, visited, path):
        if sid in path:
            # 回到本次下行路径上的节点：标记为环引用，终止递归（不再返回 None，
            # 否则环会被整体丢弃）
            n = dict(nodes.get(sid, {'session_id': sid}))
            n.update({'children': [], 'subtree_waiters': 0,
                      'cycle_ref': True, 'killable': False})
            return n
        if sid in visited:
            return None
        visited.add(sid)
        n = dict(nodes.get(sid, {'session_id': sid}))
        kids = [build(c, visited, path | {sid}) for c in sorted(children.get(sid, []))]
        n['children'] = [k for k in kids if k]
        n['subtree_waiters'] = sum(1 + k.get('subtree_waiters', 0) for k in n['children'])
        # BUG-123: wait_secs 优先用采集端算出的真实锁等待时长，
        # 老数据无该列时回退 active_secs
        n['wait_secs'] = n.get('wait_secs') if n.get('wait_secs') is not None \
            else n.get('active_secs')
        n['killable'] = not n.get('placeholder', False)
        return n

    visited = set()
    tree = []
    # ① 常规根：是 blocker 但不是 waiter
    for r in sorted(set(edges.values()) - set(edges.keys())):
        t = build(r, visited, frozenset())
        if t:
            t['role'] = 'root_blocker'
            tree.append(t)
    # ② 环：上一步走不到的、仍在 edges 中的节点必然构成循环等待
    for cyc in _find_cycles(edges, exclude=visited):
        t = build(cyc[0], visited, frozenset())
        if t:
            t['role'] = 'deadlock_cycle'
            t['cycle_members'] = cyc
            tree.append(t)
    # 死锁环排最前，其余按影响面降序
    tree.sort(key=lambda n: (n.get('role') != 'deadlock_cycle', -n['subtree_waiters']))
    return tree

def summarize_chains(chains):
    rows = []
    for edge in chains:
        waiter = edge.get('waiter')
        blocker = edge.get('blocker') or edge.get('blocker_id')
        if not waiter or not blocker or str(blocker) == 'None':
            return {'roots': [], 'complete': False}
        rows.append({'session_id': str(waiter), 'blocker_id': str(blocker), 'is_blocked': True})
    tree = _build_blocking_tree(rows)
    return {
        'roots': [node['session_id'] for node in tree if node['role'] == 'root_blocker'],
        'complete': bool(tree) and all(node['role'] == 'root_blocker' for node in tree),
    }


def incident_lock_evidence(incident):
    event = incident.events.filter(config_id=incident.config_id, signal='blocked_session').order_by(
        '-occurred_at', '-pk').first()
    if not event:
        return None
    chains = (event.detail or {}).get('chains') or []
    return {**summarize_chains(chains), 'chains': chains, 'event_uid': event.event_uid,
            'sampled_at': event.occurred_at.isoformat()}


def single_root(evidence):
    if evidence and evidence['complete'] and len(evidence['roots']) == 1:
        return evidence['roots'][0]
    return None
