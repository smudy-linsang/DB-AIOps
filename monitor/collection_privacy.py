"""Minimize collected data before persistence, indexing, event generation, or display."""
_PRIVATE_FIELDS = frozenset("""
    sql sql_text sql_text_sample sql_example sample_sql digest_text query statement statement_text query_text query_sample normalized_query
    blocker_query blocked_query waiter_query current_query info _sql_text sql_txt top_sql_text
    username user_name user osuser master_user blocker_user waiter_user usename
    host host_name hostname master_host client_host client_hostname client_addr machine ip
    port port_num master_port password passwd address endpoint tdsql_proxy_endpoints
""".split())


def minimize_observation(value):
    if isinstance(value, list):
        return [minimize_observation(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        name = str(key).lower()
        if name in ('plan_json', 'execution_plan_tree'):
            result[key] = plan_structure(item)
        elif name == 'plan_text' and value.get('plan_json') is not None:
            import json
            result[key] = json.dumps(plan_structure(value['plan_json']), ensure_ascii=False)
        elif (name in _PRIVATE_FIELDS or name.endswith(('_host', '_port', '_address', '_password'))
                or (isinstance(item, str) and name in {'top_sql', 'example', 'text', 'query_sample'})):
            result[key] = None
        elif isinstance(item, str) and item and (name == 'error' or name.endswith('_error')):
            result[key] = (item if item == 'DM 检测器未注册：缺 dmPython'
                           else '采集异常，详见受控诊断记录')
        else:
            result[key] = minimize_observation(item)
    return result


def plan_structure(node):
    """Keep structural plan fields. Expressions, predicates and free-form plan text can contain literals."""
    if isinstance(node, list):
        return [plan_structure(item) for item in node]
    if not isinstance(node, dict):
        return None
    result = {}
    for key, value in node.items():
        if isinstance(value, (dict, list)):
            if key in {'Plan', 'Plans', 'query_block', 'nested_loop', 'table', 'nodes',
                       'ordering_operation', 'grouping_operation', 'cost_info', 'duplicates_removal'}:
                result[key] = plan_structure(value)
        elif isinstance(value, (int, float, bool)) or key in {
                'Node Type', 'Join Type', 'Strategy', 'operation', 'options', 'access_type',
                'Relation Name', 'Index Name', 'table_name', 'object_name', 'key'}:
            result[key] = value
    return result
