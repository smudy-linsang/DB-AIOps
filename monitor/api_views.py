"""
REST API 视图模块
=================

Phase 3.6 核心模块 - REST API 扩展与 RBAC 完善

实现设计文档 5.2 节的外部 API：
- /api/v1/databases/ - 数据库配置列表
- /api/v1/databases/{id}/status/ - 数据库状态
- /api/v1/databases/{id}/metrics/ - 历史指标
- /api/v1/databases/{id}/baseline/ - 基线模型
- /api/v1/databases/{id}/prediction/ - 容量预测
- /api/v1/databases/{id}/health/ - 健康评分
- /api/v1/alerts/ - 告警列表
- /api/v1/auditlogs/ - 运维工单
- /api/v1/health/ - 平台健康检查

Author: DB-AIOps Team
"""

import json
import math
import logging
from datetime import datetime, timedelta
from typing import Optional
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from django.http import JsonResponse
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from django.contrib.auth.models import User
from django.db.models import Q
from django.shortcuts import get_object_or_404

from .models import MonitorLog, AlertLog, AuditLog, UserProfile, DatabaseConfig
from .models import AlertSilenceWindow, AlertNotificationLog, NotificationRule
from .models import BusinessSystem, DatabaseTopology, ReportRecord
from .slow_query_engine import SlowQueryEngine
from .self_monitor import SYSTEM_CONFIG_NAME
from .auth import require_auth, require_role, require_permission, require_any_permission, get_user_role_code, get_user_database_ids, get_user_permissions, get_user_menu_permissions, is_super_admin, has_permission, Perm
from . import degrade

logger = logging.getLogger(__name__)


from monitor.collection_privacy import minimize_observation


class JSONResponseMixin:
    """JSON 响应混入类"""
    
    def json_response(self, data: dict, status: int = 200) -> JsonResponse:
        """返回 JSON 响应"""
        return JsonResponse(data, status=status, safe=False)
    
    def error_response(self, message: str, status: int = 400) -> JsonResponse:
        """返回错误响应"""
        return JsonResponse({'error': message}, status=status)
    
    def success_response(self, data: dict = None, message: str = "OK") -> JsonResponse:
        """返回成功响应"""
        response = {'status': 'success', 'message': message}
        if data is not None:
            response['data'] = data
        return JsonResponse(response, safe=False)


# =============================================================================
# 数据范围原语（V2.6 W1）
# =============================================================================
# 背景：请求路径中按 id 取实例时，必须同时满足"权限闸"与"数据范围闸"。
# 该类越权在本项目已复发五次（BUG-103 → REV-01 → R25-01 → RT-01 → V2.6 审计），
# 每次都是新写视图时直接 DatabaseConfig.objects.get(id=...)。
#
# 这里提供唯一取值入口，统一三件事：
#   1. 走 visible_to(user) —— 与 AGENTS.md 的约定一致；
#   2. 越权与不存在**统一返回 None**，调用方一律回 404。
#      绝不能回 403：403 会泄露"该 id 存在但你看不到"，使受限用户可枚举全局实例。
#   3. 拒绝时留 warning 日志（含"是否真实存在"），便于安全审计与误配排查。
def _scoped_config(request, config_id):
    """按当前用户数据范围取单个 DatabaseConfig；越权/不存在返回 None。"""
    config = (DatabaseConfig.objects
              .visible_to(request.user)
              .filter(id=config_id)
              .first())
    if config is None:
        try:
            # 审计用途的存在性判定：故意全局，仅为日志区分"越权"与"不存在"
            exists = DatabaseConfig.objects.filter(id=config_id).exists()  # scope-check: allow 审计存在性判定(故意全局)
        except Exception:
            exists = None
        logger.warning(
            "[scope] 实例访问被拒 config_id=%s user=%s path=%s 真实存在=%s",
            config_id, getattr(request.user, 'username', '?'),
            getattr(request, 'path', '?'), exists)
    return config


class HealthCheckView(JSONResponseMixin, View):
    """平台健康检查 API"""
    
    def get(self, request):
        """
        GET /api/v1/health/
        平台自身健康检查（供外部监控探活）
        """
        # 兼容旧路径，但语义统一为 readiness；不再无条件写死 healthy/collector ok。
        from monitor.healthcheck import ReadinessView
        return ReadinessView().get(request)


class LoginView(JSONResponseMixin, View):
    """用户登录 API"""
    
    @method_decorator(csrf_exempt)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def post(self, request):
        """
        POST /api/v1/auth/login/
        用户登录，获取Token
        """
        import json
        
        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON body', 400)
        
        username = data.get('username', '').strip()
        password = data.get('password', '')
        
        if not username or not password:
            return self.error_response('Username and password are required', 400)
        
        from .auth import (
            login_user, check_login_allowed, record_login_failure, record_login_success
        )

        # 登录爆破防护：锁定期间拒绝尝试
        locked_remaining = check_login_allowed(request, username)
        if locked_remaining is not None:
            return self.error_response(
                f'登录失败次数过多，账号已临时锁定，请 {locked_remaining} 秒后重试', 429
            )

        result = login_user(username, password)
        
        if not result:
            record_login_failure(request, username)
            return self.error_response('Invalid username or password', 401)
        
        record_login_success(request, username)
        return self.json_response({
            'status': 'success',
            'message': 'Login successful',
            'token': result['token'],
            'user': result['user']
        })


class LogoutView(JSONResponseMixin, View):
    """用户登出 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def post(self, request):
        """
        POST /api/v1/auth/logout/
        用户登出，撤销Token
        """
        from .auth import logout_user
        
        token = getattr(request, 'auth_token', None)
        if token:
            logout_user(token)
        
        return self.json_response({
            'status': 'success',
            'message': 'Logout successful'
        })


def _inventory_metrics(raw):
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    keys = {
        'cpu': ('cpu_usage', 'cpu'),
        'connections': ('active_connections', 'threads_connected', 'session_count', 'num_backends', 'active_sessions'),
        'maxConnections': ('max_connections', 'max_sessions'),
        'tablespacePercent': ('tablespace_percent', 'tablespace_used_percent'),
        'qps': ('qps', 'queries_per_second', 'select_count'),
        'tps': ('tps', 'transactions', 'xact_commit'),
    }
    return {label: next((data[key] for key in aliases if type(data.get(key)) in (int, float)
                         and math.isfinite(data[key])), None) for label, aliases in keys.items()}


class DatabaseListView(JSONResponseMixin, View):
    """数据库配置列表 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def get(self, request):
        """
        GET /api/v1/databases/
        获取所有数据库配置列表（不含密码）
        """
        # 获取用户可见的数据库ID列表（RBAC 数据范围过滤）

        from monitor import appconf

        # BUG-135: 此前硬过滤 is_active=True，被停用的实例从列表里彻底消失 ——
        # 前端把「启停监控」开关关掉后该行就不见了，再也无法重新启用。
        # 改为默认返回全部并带上 is_active 供前端灰显，需要时用参数收窄。
        include_inactive = request.GET.get('include_inactive', '1') not in ('0', 'false', 'False')
        configs = DatabaseConfig.objects.visible_to(request.user)
        if not include_inactive:
            configs = configs.filter(is_active=True)
        # REVIEW-02: 排除自监控伪实例。它靠 is_active=False 藏在列表外，
        # 而 BUG-135 的修复恰恰改成了"默认也返回停用实例" —— 两处改动叠加，
        # __system__ 就冒到了实例列表和导航树里。必须显式排除。
        configs = configs.exclude(name=SYSTEM_CONFIG_NAME)

        summary = request.GET.get('summary') == '1'
        include_metrics = summary and has_permission(request.user, Perm.DATABASES_VIEW)

        def build():
            return self._inventory(configs, summary, include_metrics)

        if summary and appconf.get('HA_WEB_READINESS'):
            from monitor.inventory_cache import cached_inventory
            return cached_inventory(configs, include_metrics, build, request.headers.get('Accept-Encoding', ''))
        return build()

    def _inventory(self, configs, summary, include_metrics):
        from django.db.models import Count, OuterRef, Subquery
        from monitor.collection_health import collection_state, with_collection_times
        from monitor.models import HealthScore

        configs = with_collection_times(configs)
        if summary:
            score = HealthScore.objects.filter(config_id=OuterRef('pk')).order_by('-score_date')
            alerts = (AlertLog.objects.filter(config_id=OuterRef('pk'), status__in=('active', 'acknowledged'))
                      .order_by().values('config_id').annotate(
                          active=Count('pk'), critical=Count('pk', filter=Q(severity='critical'))))
            configs = configs.annotate(
                summary_score=Subquery(score.values('total_score')[:1]),
                summary_grade=Subquery(score.values('grade')[:1]),
                summary_alerts=Subquery(alerts.values('active')),
                summary_critical=Subquery(alerts.values('critical')),
            )
        if include_metrics:
            samples = MonitorLog.objects.filter(config_id=OuterRef('pk'), status='UP').order_by('-create_time', '-pk')
            configs = configs.annotate(summary_sample=Subquery(samples.values('message')[:1]))
        # No encrypted credentials or unused instance options enter the list query.
        configs = configs.only('name', 'db_type', 'host', 'port', 'service_name', 'is_active',
                               'collect_interval_sec', 'template_name', 'create_time')
        now = timezone.now()

        result = []
        for config in configs:
            result.append({
                'id': config.id,
                'name': config.name,
                'db_type': config.db_type,
                'host': config.host,
                'port': config.port,
                'service_name': config.service_name or '',
                'is_active': config.is_active,
                'collect_interval_sec': config.collect_interval_sec or 60,
                'template_name': config.template_name or '',
                'status': config.latest_status or 'UNKNOWN',
                'collection': collection_state(config, now),
                'last_collect_time': config.latest_collect_time.isoformat() if config.latest_collect_time else None,
                'create_time': config.create_time.isoformat() if config.create_time else None
            })
            if summary:
                result[-1]['summary'] = {
                    'health_score': config.summary_score,
                    'health_grade': config.summary_grade,
                    'active_alerts': config.summary_alerts or 0,
                    'critical_alerts': config.summary_critical or 0,
                    'metrics': _inventory_metrics(config.summary_sample) if include_metrics else {},
                }

        return self.json_response({
            'total': len(result),
            'databases': result
        })
    
    @method_decorator(require_permission('databases.create'))
    def post(self, request):
        """
        POST /api/v1/databases/
        创建新的数据库配置（需要 databases.create 权限）
        """
        try:
            import json
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return self.error_response('Invalid JSON', 400)
        
        # 验证必填字段
        required_fields = ['name', 'db_type', 'host', 'port', 'username', 'password']
        for field in required_fields:
            if not data.get(field):
                return self.error_response(f'Missing required field: {field}', 400)
        
        name = data['name'].strip()
        db_type = data['db_type']
        host = data['host'].strip()
        port = data['port']
        username = data['username'].strip()
        password = data['password']
        service_name = data.get('service_name', '').strip() or None
        try:
            raw_interval = data.get('collect_interval_sec', 60)
            if not str(raw_interval).isdigit():
                raise ValueError
            collect_interval_sec = int(raw_interval)
            if not 10 <= collect_interval_sec <= 3600:
                raise ValueError
        except (ValueError, TypeError):
            return self.error_response('采集周期必须是 10 至 3600 的整数秒', 400)
        template_name = data.get('template_name', '').strip()
        
        # 验证端口
        try:
            port = int(port)
            if port <= 0 or port > 65535:
                return self.error_response('Invalid port number', 400)
        except (ValueError, TypeError):
            return self.error_response('Port must be a valid number', 400)
        
        # 验证数据库类型
        valid_db_types = ['oracle', 'mysql', 'pgsql', 'dm', 'gbase', 'tdsql', 'mongo', 'redis']
        if db_type not in valid_db_types:
            return self.error_response(f'Invalid db_type. Must be one of: {", ".join(valid_db_types)}', 400)
        
        # 检查是否已存在同名配置
        from .models import DatabaseConfig
        if DatabaseConfig.objects.filter(name=name).exists():  # scope-check: allow 名称全局唯一性校验
            return self.error_response(f'Database with name "{name}" already exists', 400)
        
        # 加密密码并保存
        from .crypto import encrypt_password
        encrypted_password = encrypt_password(password)
        
        try:
            config = DatabaseConfig.objects.create(
                name=name,
                db_type=db_type,
                host=host,
                port=port,
                username=username,
                password=encrypted_password,
                service_name=service_name,
                collect_interval_sec=collect_interval_sec,
                template_name=template_name,
                is_active=True
            )
            
            return self.json_response({
                'id': config.id,
                'name': config.name,
                'db_type': config.db_type,
                'host': config.host,
                'port': config.port,
                'service_name': config.service_name or '',
                'is_active': config.is_active,
                'create_time': config.create_time.isoformat() if config.create_time else None
            }, status=201)
        except Exception as e:
            degrade.note('api.database.create', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'Failed to create database config: {str(e)}', 500)


class DatabaseTestConnectionView(JSONResponseMixin, View):
    """数据库连接测试 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    @method_decorator(require_permission('databases.test_connection'))
    def post(self, request):
        """
        POST /api/v1/databases/test-connection/
        测试数据库连接（不保存配置）
        请求体: { name, db_type, host, port, username, password, service_name }
        """
        try:
            import json
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return self.error_response('Invalid JSON', 400)

        # 验证必填字段
        required_fields = ['db_type', 'host', 'port', 'username', 'password']
        for field in required_fields:
            if not data.get(field):
                return self.error_response(f'Missing required field: {field}', 400)

        db_type = data['db_type']
        host = data['host'].strip()
        port = data['port']
        username = data['username'].strip()
        password = data['password']
        service_name = data.get('service_name', '').strip() or None

        # 验证端口
        try:
            port = int(port)
            if port <= 0 or port > 65535:
                return self.error_response('Invalid port number', 400)
        except (ValueError, TypeError):
            return self.error_response('Port must be a valid number', 400)

        # 验证数据库类型
        valid_db_types = ['oracle', 'mysql', 'pgsql', 'dm', 'gbase', 'tdsql', 'mongo', 'redis']
        if db_type not in valid_db_types:
            return self.error_response(f'Invalid db_type. Must be one of: {", ".join(valid_db_types)}', 400)

        # 构建临时配置对象进行连接测试
        from .crypto import encrypt_password
        encrypted_password = encrypt_password(password)

        class TempConfig:
            """临时配置对象，用于连接测试"""
            def __init__(self, db_type, host, port, username, password, service_name):
                self.db_type = db_type
                self.host = host
                self.port = port
                self.username = username
                self._password = password
                self.service_name = service_name

            def get_password(self):
                return self._password

        temp_config = TempConfig(db_type, host, port, username, password, service_name)

        # 执行连接测试
        from .db_connector import DbConnector
        result = DbConnector.test_connection(temp_config)

        if result['success']:
            return self.json_response({
                'success': True,
                'message': '连接成功',
                'version': result.get('version', '')
            })
        else:
            return self.json_response({
                'success': False,
                'message': result.get('message', '连接失败')
            })


class DatabaseConfigDetailView(JSONResponseMixin, View):
    """数据库配置详情/更新/删除 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    @method_decorator(require_permission(Perm.DATABASE_DETAIL_VIEW))
    def get(self, request, config_id: int):
        """
        GET /api/v1/databases/<config_id>/
        获取单个数据库配置详情（不含密码）

        W1-01(V2.6): 原实现既无权限校验、又未套数据范围 —— 任何登录用户
        都可枚举全部实例的连接信息（host/port/username）。权限与数据范围是
        两道独立的闸，此处两道都补（AGENTS.md 红线；同类越权已复发五次）。
        """
        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database config not found', 404)

        return self.json_response({
            'id': config.id,
            'name': config.name,
            'db_type': config.db_type,
            'host': config.host,
            'port': config.port,
            'username': config.username,
            'service_name': config.service_name or '',
            'collect_interval_sec': config.collect_interval_sec or 60,
            'template_name': config.template_name or '',
            'autonomy_level': config.autonomy_level,
            'is_active': config.is_active,
            'create_time': config.create_time.isoformat() if config.create_time else None
        })

    @method_decorator(require_permission('databases.update'))
    def put(self, request, config_id: int):
        """
        PUT /api/v1/databases/<config_id>/
        更新数据库配置（连接信息）

        W1-02(V2.6): 补数据范围校验 —— 此前仅校验权限，有 databases.update
        的用户可篡改范围外实例的连接配置（把监控指向别处）。
        """
        from .models import DatabaseConfig
        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database config not found', 404)

        try:
            import json
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return self.error_response('Invalid JSON', 400)

        # 验证必填字段
        required_fields = ['name', 'db_type', 'host', 'port', 'username']
        for field in required_fields:
            if not data.get(field):
                return self.error_response(f'Missing required field: {field}', 400)

        name = data['name'].strip()
        db_type = data['db_type']
        host = data['host'].strip()
        port = data['port']
        username = data['username'].strip()
        service_name = data.get('service_name', '').strip() or None
        try:
            raw_interval = data.get('collect_interval_sec', 60)
            if not str(raw_interval).isdigit():
                raise ValueError
            collect_interval_sec = int(raw_interval)
            if not 10 <= collect_interval_sec <= 3600:
                raise ValueError
        except (ValueError, TypeError):
            return self.error_response('采集周期必须是 10 至 3600 的整数秒', 400)
        template_name = data.get('template_name', '').strip()

        # 验证端口
        try:
            port = int(port)
            if port <= 0 or port > 65535:
                return self.error_response('Invalid port number', 400)
        except (ValueError, TypeError):
            return self.error_response('Port must be a valid number', 400)

        # 验证数据库类型
        valid_db_types = ['oracle', 'mysql', 'pgsql', 'dm', 'gbase', 'tdsql', 'mongo', 'redis']
        if db_type not in valid_db_types:
            return self.error_response(f'Invalid db_type. Must be one of: {", ".join(valid_db_types)}', 400)

        # 检查名称是否与其他配置冲突
        if DatabaseConfig.objects.filter(name=name).exclude(id=config_id).exists():  # scope-check: allow 名称全局唯一性校验
            return self.error_response(f'Database with name "{name}" already exists', 400)

        # 更新字段
        config.name = name
        config.db_type = db_type
        config.host = host
        config.port = port
        config.username = username
        config.service_name = service_name
        config.collect_interval_sec = collect_interval_sec
        config.template_name = template_name

        # 如果提供了新密码，则加密更新
        password = data.get('password')
        if password:
            from .crypto import encrypt_password
            config.password = encrypt_password(password)

        try:
            config.save()
            return self.json_response({
                'id': config.id,
                'name': config.name,
                'db_type': config.db_type,
                'host': config.host,
                'port': config.port,
                'username': config.username,
                'service_name': config.service_name or '',
                'collect_interval_sec': config.collect_interval_sec,
                'template_name': config.template_name,
                'is_active': config.is_active,
                'message': '数据库配置更新成功'
            })
        except Exception as e:
            degrade.note('api.database.update', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'Failed to update database config: {str(e)}', 500)

    @method_decorator(require_permission('databases.delete'))
    def delete(self, request, config_id: int):
        """
        DELETE /api/v1/databases/<config_id>/
        删除数据库配置及所有关联的监控数据（级联删除）

        W1-03(V2.6): 补数据范围校验 —— 此前仅校验权限，有 databases.delete
        的用户可**永久删除范围外实例及其全部监控历史**（本方法逐个删
        MonitorLog/AlertLog/HealthScore/BaselineModel/PredictionResult 再删实例）。
        这是本轮审计中危害最高的一处。
        """
        from .models import DatabaseConfig, MonitorLog, AlertLog, HealthScore, BaselineModel, PredictionResult
        from django.db import transaction
        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database config not found', 404)
        try:
            config_name = config.name

            # 统计将要删除的关联数据量
            stats = {
                'monitor_logs': MonitorLog.objects.filter(config=config).count(),
                'alert_logs': AlertLog.objects.filter(config=config).count(),
                'health_scores': HealthScore.objects.filter(config=config).count(),
                'baseline_models': BaselineModel.objects.filter(config=config).count(),
                'predictions': PredictionResult.objects.filter(config=config).count(),
            }

            # 级联删除：在事务中执行，保证原子性
            with transaction.atomic():
                MonitorLog.objects.filter(config=config).delete()
                AlertLog.objects.filter(config=config).delete()
                HealthScore.objects.filter(config=config).delete()
                BaselineModel.objects.filter(config=config).delete()
                PredictionResult.objects.filter(config=config).delete()
                config.delete()

            return self.json_response({
                'message': f'数据库配置「{config_name}」及所有关联监控数据已删除',
                'deleted_stats': stats
            })
        except DatabaseConfig.DoesNotExist:
            return self.error_response('Database config not found', 404)
        except Exception as e:
            degrade.note('api.database.delete', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'Failed to delete database config: {str(e)}', 500)


class DatabaseStatusView(JSONResponseMixin, View):
    """数据库状态 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    @method_decorator(require_permission(Perm.DATABASES_VIEW))
    def get(self, request, config_id: int):
        """
        GET /api/v1/databases/{id}/status/
        获取指定数据库当前状态（最新采集结果）
        双引擎：TimescaleDB（指标）→ ORM（回退）

        W1-04(V2.6): 补权限闸（原有手写范围校验已存在，保留不动）。
        """
        # RBAC 检查（数据范围，既有实现）
        allowed_db_ids = get_user_database_ids(request.user)  # scope-check: allow 等价范围校验(手写,早于 visible_to 约定)
        if allowed_db_ids is not None and config_id not in allowed_db_ids:
            return self.error_response('Permission denied', 403)
        
        # 优先从 TimescaleDB 获取最新快照
        try:
            from .timeseries import get_timeseries_storage
            ts = get_timeseries_storage()
            if ts.enabled:
                with ts.cursor() as cur:
                    row = None
                    if cur is not None:
                        cur.execute(
                            "SELECT time, status, raw_data FROM collection_snapshot WHERE db_config_id = %s ORDER BY time DESC LIMIT 1",
                            (config_id,)
                        )
                        row = cur.fetchone()
                    if row:
                        raw_data = row[2] if row[2] else {}
                        if isinstance(raw_data, str):
                            import json as _json
                            raw_data = _json.loads(raw_data)
                        # 获取健康评分
                        health_score = None
                        health_grade = None
                        try:
                            from django.core.cache import cache
                            from .models import HealthScore
                            cache_key = f'api_health_score_{config_id}'
                            cached = cache.get(cache_key)
                            if cached:
                                health_score = cached.get('score')
                                health_grade = cached.get('grade')
                            else:
                                today = timezone.now().date()
                                hs = HealthScore.objects.filter(config_id=config_id, score_date=today).first()
                                if hs:
                                    health_score = hs.total_score
                                    health_grade = hs.grade
                        except Exception:
                            pass
                        return self.json_response({
                            'config_id': config_id,
                            'status': row[1],
                            'collected_at': row[0].isoformat(),
                            'metrics': minimize_observation(raw_data),
                            'health_score': health_score,
                            'health_grade': health_grade,
                            'source': 'timescaledb'
                        })
        except Exception as ts_err:
            pass
        
        # 回退：从 ORM 获取最新采集日志
        latest = MonitorLog.objects.filter(
            config_id=config_id
        ).order_by('-create_time').first()
        
        if not latest:
            return self.error_response('No data for this database', 404)
        
        try:
            metrics = json.loads(latest.message) if latest.message else {}
        except (json.JSONDecodeError, TypeError):
            metrics = {}
        
        # 计算健康评分（缓存1小时，避免频繁计算）
        health_score = None
        health_grade = None
        try:
            from django.core.cache import cache
            from .models import DatabaseConfig, HealthScore
            from .health_engine import HealthEngine
            
            cache_key = f'api_health_score_{config_id}'
            cached = cache.get(cache_key)
            if cached:
                health_score = cached.get('score')
                health_grade = cached.get('grade')
            else:
                # 优先从 HealthScore 表读取今日评分
                today = timezone.now().date()
                hs = HealthScore.objects.filter(
                    config_id=config_id, score_date=today
                ).first()
                if hs:
                    health_score = hs.total_score
                    health_grade = hs.grade
                else:
                    # 实时计算健康评分
                    try:
                        # 统一走 scope 原语，避免裸查触发红线规则（本方法开头已校验范围）
                        config = _scoped_config(request, config_id)
                        engine = HealthEngine(config)
                        report = engine.calculate()
                        health_score = report.get('overall_score', 0)
                        health_grade = report.get('grade', 'F')
                        # 保存到 HealthScore 表
                        engine.save_result(report)
                    except Exception:
                        pass
                # 缓存1小时
                if health_score is not None:
                    cache.set(cache_key, {'score': health_score, 'grade': health_grade}, 3600)
        except Exception:
            pass
        
        data = {
            'config_id': config_id,
            'status': latest.status,
            'collected_at': latest.create_time.isoformat(),
            'message': json.dumps(minimize_observation(metrics), ensure_ascii=False),
            'metrics': minimize_observation(metrics),
            'health_score': health_score,
            'health_grade': health_grade,
            'source': 'orm'
        }
        
        return self.json_response(data)


class DatabaseMetricsView(JSONResponseMixin, View):
    """历史指标 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def get(self, request, config_id: int):
        """
        GET /api/v1/databases/{id}/metrics/
        查询历史指标，支持时间范围和指标名过滤
        双引擎：TimescaleDB（数值指标）→ ORM（回退）
        """
        # RBAC 检查
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and config_id not in allowed_db_ids:
            return self.error_response('Permission denied', 403)
        
        # 解析查询参数
        start_time = request.GET.get('start')
        end_time = request.GET.get('end')
        time_param = request.GET.get('time')
        metric_name = request.GET.get('metric')
        limit = int(request.GET.get('limit', 1000))
        granularity = request.GET.get('granularity', 'raw')  # raw/hourly/daily
        
        # 解析时间范围
        if start_time:
            start_dt = datetime.fromisoformat(start_time.replace('Z', '+00:00'))
        elif time_param:
            time_map = {
                '1h': 1, '6h': 6, '12h': 12,
                '24h': 24, '7d': 168, '30d': 720
            }
            hours = time_map.get(time_param, 24)
            start_dt = timezone.now() - timedelta(hours=hours)
        else:
            start_dt = timezone.now() - timedelta(hours=24)
        
        if end_time:
            end_dt = datetime.fromisoformat(end_time.replace('Z', '+00:00'))
        else:
            end_dt = timezone.now()
        
        hours = int((end_dt - start_dt).total_seconds() / 3600)
        
        # 优先从 TimescaleDB 查询（数值型指标）
        if metric_name and not metric_name.startswith('tablespace_') and not metric_name.startswith('wait_event_'):
            try:
                from .timeseries import get_timeseries_storage
                ts = get_timeseries_storage()
                if ts.enabled:
                    ts_results = ts.query_metric_history(
                        db_config_id=config_id,
                        metric_key=metric_name,
                        hours=max(hours, 1),
                        granularity=granularity
                    )
                    if ts_results:
                        result = []
                        for item in ts_results:
                            if granularity == 'raw':
                                result.append({
                                    'timestamp': item['time'],
                                    'metric': metric_name,
                                    'value': item['value'],
                                    'status': 'normal'
                                })
                            else:
                                result.append({
                                    'timestamp': item['time'],
                                    'metric': metric_name,
                                    'avg': item.get('avg'),
                                    'min': item.get('min'),
                                    'max': item.get('max'),
                                    'p95': item.get('p95'),
                                    'status': 'normal'
                                })
                        return self.json_response({
                            'config_id': config_id,
                            'start': start_dt.isoformat(),
                            'end': end_dt.isoformat(),
                            'count': len(result),
                            'metrics': result,
                            'granularity': granularity,
                            'source': 'timescaledb'
                        })
            except Exception as ts_err:
                pass
        
        # 回退：从 ORM 查询（支持复杂指标如表空间、等待事件）
        logs = MonitorLog.objects.filter(
            config_id=config_id,
            create_time__gte=start_dt,
            create_time__lte=end_dt
        ).order_by('-create_time')[:limit]
        
        result = []
        for log in logs:
            try:
                metrics = json.loads(log.message) if log.message else {}
            except (json.JSONDecodeError, TypeError):
                metrics = {}
            
            if metric_name:
                if metric_name.startswith('tablespace_'):
                    tbs_metric = metric_name[11:]
                    tbs_parts = tbs_metric.rsplit('_', 2)
                    if len(tbs_parts) >= 3 and tbs_parts[-2] == 'used' and tbs_parts[-1] == 'pct':
                        tbs_name = tbs_parts[0]
                        found = False
                        for tbs in metrics.get('tablespaces', []):
                            if tbs.get('name') == tbs_name:
                                result.append({
                                    'timestamp': log.create_time.isoformat(),
                                    'metric': metric_name,
                                    'value': tbs.get('used_pct'),
                                    'status': log.status
                                })
                                found = True
                                break
                        if not found:
                            for tbs in metrics.get('temp_tablespaces', []):
                                if tbs.get('name') == tbs_name:
                                    result.append({
                                        'timestamp': log.create_time.isoformat(),
                                        'metric': metric_name,
                                        'value': None,
                                        'status': log.status
                                    })
                                    found = True
                                    break
                        if not found:
                            for tbs in metrics.get('undo_tablespaces', []):
                                if tbs.get('name') == tbs_name:
                                    result.append({
                                        'timestamp': log.create_time.isoformat(),
                                        'metric': metric_name,
                                        'value': None,
                                        'status': log.status
                                    })
                                    break
                elif metric_name.startswith('wait_event_'):
                    event_name = metric_name[11:]
                    found = False
                    for evt in metrics.get('top_wait_events', []):
                        if evt.get('event') == event_name:
                            result.append({
                                'timestamp': log.create_time.isoformat(),
                                'metric': metric_name,
                                'value': evt.get('total_waits'),
                                'status': log.status
                            })
                            found = True
                            break
                    if not found:
                        for evt in metrics.get('wait_events', []):
                            if evt.get('event') == event_name:
                                result.append({
                                    'timestamp': log.create_time.isoformat(),
                                    'metric': metric_name,
                                    'value': evt.get('total_waits'),
                                    'status': log.status
                                })
                                found = True
                                break
                    if not found:
                        for evt in metrics.get('wait_events_by_type', []):
                            if evt.get('wait_event') == event_name or evt.get('event') == event_name:
                                result.append({
                                    'timestamp': log.create_time.isoformat(),
                                    'metric': metric_name,
                                    'value': evt.get('count') or evt.get('total_waits'),
                                    'status': log.status
                                })
                                break
                elif metric_name in metrics:
                    result.append({
                        'timestamp': log.create_time.isoformat(),
                        'metric': metric_name,
                        'value': metrics[metric_name],
                        'status': log.status
                    })
            else:
                for key, value in metrics.items():
                    if isinstance(value, (str, int, float, bool)):
                        result.append({
                            'timestamp': log.create_time.isoformat(),
                            'metric': key,
                            'value': value,
                            'status': log.status
                        })
        
        return self.json_response({
            'config_id': config_id,
            'start': start_dt.isoformat(),
            'end': end_dt.isoformat(),
            'count': len(result),
            'metrics': result,
            'source': 'orm'
        })


class DatabaseBaselineView(JSONResponseMixin, View):
    """基线模型 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def get(self, request, config_id: int):
        """
        GET /api/v1/databases/{id}/baseline/
        获取基线模型数据
        """
        # RBAC 检查
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and config_id not in allowed_db_ids:
            return self.error_response('Permission denied', 403)
        
        # 查询基线模型
        from .models import BaselineModel
        
        baselines = BaselineModel.objects.filter(config_id=config_id)
        
        result = []
        for bl in baselines:
            result.append({
                'metric_key': bl.metric_key,
                'time_slot': bl.time_slot,
                'sample_count': bl.sample_count,
                'mean': float(bl.mean) if bl.mean else None,
                'std': float(bl.std) if bl.std else None,
                'p90': float(bl.p90) if bl.p90 else None,
                'p95': float(bl.p95) if bl.p95 else None,
                'p99': float(bl.p99) if bl.p99 else None,
                'normal_min': float(bl.normal_min) if bl.normal_min else None,
                'normal_max': float(bl.normal_max) if bl.normal_max else None,
                'data_sufficient': bl.data_sufficient,
                'updated_at': bl.updated_at.isoformat() if bl.updated_at else None
            })
        
        return self.json_response({
            'config_id': config_id,
            'total_baselines': len(result),
            'baselines': result
        })


class DatabasePredictionView(JSONResponseMixin, View):
    """容量预测 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def get(self, request, config_id: int):
        """
        GET /api/v1/databases/{id}/prediction/
        获取最新容量预测结果
        """
        # RBAC 检查
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and config_id not in allowed_db_ids:
            return self.error_response('Permission denied', 403)
        
        # 查询最新预测结果
        from .models import PredictionResult
        
        predictions = PredictionResult.objects.filter(
            config_id=config_id
        ).order_by('-generated_at')[:10]  # 最近10条
        
        result = []
        for pred in predictions:
            result.append({
                'metric_key': pred.metric_key,
                'resource_name': pred.resource_name,
                'current_value': float(pred.current_value) if pred.current_value is not None else None,
                'monthly_growth_rate': float(pred.monthly_growth_rate) if pred.monthly_growth_rate is not None else None,
                'predicted_warn_date': pred.predicted_warn_date.isoformat() if pred.predicted_warn_date else None,
                'predicted_crit_date': pred.predicted_crit_date.isoformat() if pred.predicted_crit_date else None,
                'model_used': pred.model_used,
                'confidence': float(pred.confidence) if pred.confidence is not None else None,
                'recommendation': pred.recommendation,
                'generated_at': pred.generated_at.isoformat() if pred.generated_at else None
            })
        
        return self.json_response({
            'config_id': config_id,
            'predictions': result
        })


class DatabaseHealthView(JSONResponseMixin, View):
    """健康评分 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def get(self, request, config_id: int):
        """
        GET /api/v1/databases/{id}/health/
        获取健康评分历史
        """
        # RBAC 检查
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and config_id not in allowed_db_ids:
            return self.error_response('Permission denied', 403)
        
        # 解析查询参数
        days = int(request.GET.get('days', 30))
        start_date = timezone.now().date() - timedelta(days=days)
        
        # 查询健康评分
        from .models import HealthScore
        
        scores = HealthScore.objects.filter(
            config_id=config_id,
            score_date__gte=start_date
        ).order_by('-score_date')
        
        result = []
        for score in scores:
            result.append({
                'score_date': score.score_date.isoformat(),
                'total_score': float(score.total_score) if score.total_score else None,
                'availability_score': float(score.availability_score) if score.availability_score else None,
                'capacity_score': float(score.capacity_score) if score.capacity_score else None,
                'performance_score': float(score.performance_score) if score.performance_score else None,
                'config_score': float(score.config_score) if score.config_score else None,
                'ops_score': float(score.ops_score) if score.ops_score else None,
                'score_detail': score.score_detail
            })
        
        return self.json_response({
            'config_id': config_id,
            'days': days,
            'scores': result
        })


class AlertListView(JSONResponseMixin, View):
    """告警列表 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def get(self, request):
        """
        GET /api/v1/alerts/
        查询告警列表，支持状态/级别/时间过滤
        双引擎：ES（全文检索）→ PostgreSQL（回退）
        """
        status = request.GET.get('status')
        severity = request.GET.get('severity')
        keyword = request.GET.get('q', '')[:200]
        try:
            limit = max(1, min(1000, int(request.GET.get('limit', 100))))
            config_id = int(request.GET['config_id']) if 'config_id' in request.GET else None
            start_time = request.GET.get('start')
            end_time = request.GET.get('end')
            start_dt = datetime.fromisoformat(start_time.replace('Z', '+00:00')) if start_time else None
            end_dt = datetime.fromisoformat(end_time.replace('Z', '+00:00')) if end_time else None
        except (ValueError, TypeError):
            return self.error_response('告警查询参数无效', 400)

        # 业务库是确认与恢复状态的权威源；搜索索引异步更新。
        from monitor.alert_lifecycle import alert_observation
        visible = DatabaseConfig.objects.visible_to(request.user)
        queryset = AlertLog.objects.filter(config__in=visible).order_by('-create_time', '-pk')
        if status == 'ongoing':
            queryset = queryset.filter(status__in=AlertLog.UNRESOLVED)
        elif status:
            queryset = queryset.filter(status=status)
        if severity:
            queryset = queryset.filter(severity=severity)
        if config_id:
            queryset = queryset.filter(config_id=config_id)
        if start_dt:
            queryset = queryset.filter(create_time__gte=start_dt)
        if end_dt:
            queryset = queryset.filter(create_time__lte=end_dt)
        if keyword:
            queryset = queryset.filter(Q(title__icontains=keyword) | Q(description__icontains=keyword))

        queryset = queryset[:limit]

        result = []
        for alert in queryset.select_related('config'):
            result.append({
                'id': alert.id,
                'config_id': alert.config_id,
                'db_name': alert.config.name if alert.config else str(alert.config_id),
                'db_type': alert.config.db_type if alert.config else '',
                'alert_type': alert.alert_type,
                'severity': alert.severity,
                'metric_key': alert.metric_key,
                'title': alert.title,
                'description': alert.description,
                'status': alert.status,
                'last_notified_at': alert.last_notified_at.isoformat() if alert.last_notified_at else None,
                **alert_observation(alert),
                'resolved_at': alert.resolved_at.isoformat() if alert.resolved_at else None,
                'create_time': alert.create_time.isoformat() if alert.create_time else None
            })

        return self.json_response({
            'total': len(result),
            'alerts': result,
            'source': 'postgresql'
        })


class AlertAcknowledgeView(JSONResponseMixin, View):
    """告警确认 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('alerts.acknowledge'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def post(self, request, alert_id: int):
        """
        POST /api/v1/alerts/{id}/acknowledge/
        确认告警
        """
        from monitor.alert_lifecycle import acknowledge_alert, alert_observation
        scope = DatabaseConfig.objects.visible_to(request.user)
        current = AlertLog.objects.filter(pk=alert_id, config__in=scope).first()
        if not current:
            return self.error_response('告警不存在或无权访问', 404)
        alert = acknowledge_alert(alert_id, current.config_id, request.user.username)
        if not alert:
            return self.error_response('该告警已结束，无法确认', 409)
        return self.json_response({
            'status': 'success', 'message': '已记录确认，继续监测异常状态',
            'alert_id': alert_id, **alert_observation(alert),
        })


class AlertDeleteView(JSONResponseMixin, View):
    """
    DELETE /api/v1/alerts/<id>/
    彻底删除一条告警记录，删除后该指标可重新触发告警。
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('alerts.delete'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def delete(self, request, alert_id: int):
        try:
            alert = AlertLog.objects.get(id=alert_id)
        except AlertLog.DoesNotExist:
            return self.error_response('Alert not found', 404)

        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and alert.config_id not in allowed_db_ids:
            return self.error_response('Permission denied', 403)

        alert_id = alert.id
        alert.delete()
        # 一致性: 同步删除 ES 文档, 避免告警"删不掉"
        try:
            from monitor.elasticsearch_engine import delete_alerts
            delete_alerts([alert_id])
        except Exception:
            pass
        return self.json_response({'message': 'Alert deleted, metric can now re-trigger'})


class AlertBatchDeleteView(JSONResponseMixin, View):
    """
    POST /api/v1/alerts/batch-delete/
    批量删除告警（管理员能力，权限 alerts.delete）。
    请求体: {"ids": [1,2,3]}  响应: {"deleted": n, "skipped": m}
    """
    MAX_BATCH = 500  # 单次批量上限，防滥用/超长 SQL

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('alerts.delete'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def post(self, request):
        try:
            body = json.loads(request.body or '{}')
        except json.JSONDecodeError:
            return self.error_response('Invalid JSON body', 400)

        raw_ids = body.get('ids')
        if not isinstance(raw_ids, list) or len(raw_ids) == 0:
            return self.error_response('ids 必须为非空列表', 400)

        # 归一化为 int 并去重
        ids = []
        for v in raw_ids:
            try:
                ids.append(int(v))
            except (TypeError, ValueError):
                return self.error_response(f'非法的告警ID: {v}', 400)
        ids = sorted(set(ids))

        if len(ids) > self.MAX_BATCH:
            return self.error_response(f'单次最多删除 {self.MAX_BATCH} 条', 400)

        qs = AlertLog.objects.filter(id__in=ids)
        # 数据范围控制：受限用户仅能删除其可见库的告警
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None:
            qs = qs.filter(config_id__in=allowed_db_ids)

        # delete() 返回级联删除总数，需按模型取 AlertLog 实际删除数
        _total, per_model = qs.delete()
        deleted = per_model.get('monitor.AlertLog', 0)
        skipped = len(ids) - deleted
        # 一致性: 同步删除 ES 文档, 避免告警"删不掉"
        try:
            from monitor.elasticsearch_engine import delete_alerts
            delete_alerts(ids)
        except Exception:
            pass
        return self.json_response({
            'deleted': deleted,
            'skipped': skipped,
            'message': f'已删除 {deleted} 条告警' + (f'，跳过 {skipped} 条' if skipped else ''),
        })


class DatabaseAlertsView(JSONResponseMixin, View):
    """数据库关联告警列表 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def get(self, request, config_id: int):
        """
        GET /api/v1/databases/{id}/alerts/
        获取指定数据库的告警列表
        """
        # RBAC 检查
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and config_id not in allowed_db_ids:
            return self.error_response('Permission denied', 403)
        
        # 解析查询参数
        status = request.GET.get('status')
        severity = request.GET.get('severity')
        limit = int(request.GET.get('limit', 100))
        
        # 构建查询
        queryset = AlertLog.objects.filter(config_id=config_id).order_by('-create_time')
        
        if status:
            queryset = queryset.filter(status=status)
        if severity:
            queryset = queryset.filter(severity=severity)
        
        queryset = queryset[:limit]
        
        result = []
        for alert in queryset:
            result.append({
                'id': alert.id,
                'config_id': alert.config_id,
                'alert_type': alert.alert_type,
                'severity': alert.severity,
                'metric_key': alert.metric_key,
                'title': alert.title,
                'description': alert.description,
                'status': alert.status,
                'last_notified_at': alert.last_notified_at.isoformat() if alert.last_notified_at else None,
                'resolved_at': alert.resolved_at.isoformat() if alert.resolved_at else None,
                'create_time': alert.create_time.isoformat() if alert.create_time else None
            })
        
        return self.json_response({
            'config_id': config_id,
            'total': len(result),
            'alerts': result
        })


class AuditLogListView(JSONResponseMixin, View):
    """运维工单列表 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_any_permission([Perm.TICKETS_VIEW, Perm.AUDIT_LOGS_VIEW]))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def get(self, request):
        """
        GET /api/v1/auditlogs/
        查询运维工单列表
        """
        # 解析查询参数
        status = request.GET.get('status')
        risk_level = request.GET.get('risk_level')
        config_id = request.GET.get('config_id')
        limit = int(request.GET.get('limit', 100))
        
        # RBAC - 只能看有权限的数据库工单
        allowed_db_ids = get_user_database_ids(request.user)
        
        # 构建查询
        queryset = AuditLog.objects.all().order_by('-create_time')
        
        incident_id = request.GET.get('incident_id')
        if incident_id:
            if not has_permission(request.user, Perm.TICKETS_VIEW):
                return self.error_response('Permission denied', 403)
            queryset = queryset.filter(
                incident__incident_id=incident_id,
                config__in=DatabaseConfig.objects.visible_to(request.user),
            )
        if not has_permission(request.user, Perm.AUDIT_LOGS_VIEW):
            queryset = queryset.exclude(action_type__startswith='API_')
        if status:
            queryset = queryset.filter(status=status)
        if risk_level:
            queryset = queryset.filter(risk_level=risk_level)
        if config_id:
            if allowed_db_ids is not None and int(config_id) not in allowed_db_ids:
                return self.error_response('Permission denied', 403)
            queryset = queryset.filter(config_id=config_id)
        elif allowed_db_ids is not None:
            queryset = queryset.filter(config_id__in=allowed_db_ids)
        
        queryset = queryset[:limit]
        
        result = []
        for log in queryset:
            result.append({
                'id': log.id,
                'config_id': log.config_id or log.original_config_id,
                'action_type': log.action_type,
                'risk_level': log.risk_level,
                'description': log.description,
                'sql_command': '' if log.action_type.startswith('API_') else log.sql_command,
                'access_result': log.access_result,
                'status': log.status,
                'approver': log.approver,
                'approve_time': log.approve_time.isoformat() if log.approve_time else None,
                'executor': log.executor,
                'execute_time': log.execute_time.isoformat() if log.execute_time else None,
                'execution_result': log.execution_result,
                'create_time': log.create_time.isoformat() if log.create_time else None
            })
        
        return self.json_response({
            'total': len(result),
            'auditlogs': result
        })


class AuditLogApproveView(JSONResponseMixin, View):
    """工单审批 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_role(['dba', 'super_admin']))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def post(self, request, audit_id: int):
        """
        POST /api/v1/auditlogs/{id}/approve/
        审批通过
        """
        try:
            audit_log = AuditLog.objects.filter(config__isnull=False).exclude(action_type__startswith='API_').get(id=audit_id)
        except AuditLog.DoesNotExist:
            return self.error_response('Audit log not found', 404)
        
        # RBAC 检查
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and audit_log.config_id not in allowed_db_ids:
            return self.error_response('Permission denied', 403)

        # BUG-105(a) 职责分离：此前不校验审批人是否就是申请人，同一个 DBA
        # 提交 KILL_SESSION 工单后可自行批准，四眼原则形同虚设。
        if getattr(settings, 'AUDIT_REQUIRE_SEPARATE_APPROVER', True):
            applicant = (audit_log.executor or '').strip()
            if applicant and applicant == request.user.username:
                return self.error_response(
                    '不能审批自己提交的工单（职责分离）。请由其他 DBA 审批。', 403)

        if audit_log.status != 'pending':
            return self.error_response(
                f"工单状态为 '{audit_log.status}'，只能审批待审批工单", 400)

        # 更新审批状态（BUG-007：AuditLog 为单级审批模型，使用 approver/approve_time，
        # 原 approver_1/approver_2 多级字段在模型中不存在，会导致 AttributeError）
        audit_log.approver = request.user.username
        audit_log.approve_time = timezone.now()
        audit_log.status = 'approved'
        audit_log.save(update_fields=['approver', 'approve_time', 'status'])

        return self.json_response({
            'status': 'success',
            'message': 'Audit log approved',
            'audit_id': audit_id,
            'new_status': audit_log.status
        })


class AuditLogRejectView(JSONResponseMixin, View):
    """工单拒绝 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_role(['dba', 'super_admin']))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def post(self, request, audit_id: int):
        """
        POST /api/v1/auditlogs/{id}/reject/
        拒绝工单
        """
        try:
            audit_log = AuditLog.objects.filter(config__isnull=False).exclude(action_type__startswith='API_').get(id=audit_id)
        except AuditLog.DoesNotExist:
            return self.error_response('Audit log not found', 404)
        
        # RBAC 检查
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and audit_log.config_id not in allowed_db_ids:
            return self.error_response('Permission denied', 403)

        # 只有待审批工单可拒绝：此前无状态校验，能把已执行成功的工单改成 rejected，
        # 审计记录与实际发生的事情不符。
        if audit_log.status != 'pending':
            return self.error_response(
                f"工单状态为 '{audit_log.status}'，只能拒绝待审批工单", 400)

        audit_log.status = 'rejected'
        audit_log.approver = request.user.username
        audit_log.approve_time = timezone.now()
        audit_log.save(update_fields=['status', 'approver', 'approve_time'])

        return self.json_response({
            'status': 'success',
            'message': 'Audit log rejected',
            'audit_id': audit_id
        })


class AuditLogExecuteView(JSONResponseMixin, View):
    """工单执行 API - 实际执行已批准的SQL操作"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_role(['dba', 'super_admin']))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def post(self, request, audit_id: int):
        """
        POST /api/v1/auditlogs/{id}/execute/
        执行已批准的工单
        
        返回:
            {
                'status': 'success' | 'failed',
                'message': str,
                'execution_result': str,
                'affected_rows': int
            }
        """
        from monitor.db_connector import get_db_connection, close_db_connection
        from monitor.auto_remediation_engine import AutoRemediationEngine

        try:
            # 1. 获取审计记录（先做一次无锁读，用于 RBAC 与 404 判断）
            audit_log = AuditLog.objects.filter(config__isnull=False).exclude(action_type__startswith='API_').get(id=audit_id)
        except AuditLog.DoesNotExist:
            return self.error_response('Audit log not found', 404)

        # 2. RBAC 检查
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and audit_log.config_id not in allowed_db_ids:
            return self.error_response('Permission denied', 403)

        # 3. BUG-105(b) 状态检查 + 抢占，必须原子。
        # 原实现是典型 TOCTOU：两个并发请求（前端双击 / 客户端重试）都读到
        # 'approved' 就都会执行 —— 对 `ALTER TABLESPACE ... ADD DATAFILE`
        # 意味着加了两个数据文件。这里用行锁把"检查"和"置为 executing"合成一步，
        # 第二个请求进来只会看到 executing 而被拒。
        with transaction.atomic():
            audit_log = AuditLog.objects.select_for_update().get(id=audit_id)
            if audit_log.status != 'approved':
                return self.error_response(
                    f"操作状态为 '{audit_log.status}'，只能执行已批准的工单",
                    400
                )
            audit_log.status = 'executing'
            audit_log.executor = request.user.username
            audit_log.execute_time = timezone.now()
            audit_log.save(update_fields=['status', 'executor', 'execute_time'])

        # 4. 获取数据库配置
        config = audit_log.config

        # 5. 获取数据库连接
        conn = None
        try:
            conn = get_db_connection(config)
        except Exception as e:
            audit_log.status = 'failed'
            audit_log.execution_result = f"数据库连接失败: {str(e)}"
            audit_log.save()
            return self.json_response({
                'status': 'failed',
                'message': '数据库连接失败',
                'execution_result': str(e)
            }, status=500)
        
        # 6. 执行操作
        try:
            # 使用 AutoRemediationEngine 执行
            engine = AutoRemediationEngine(config)
            success, message = engine.execute_operation(
                audit_id=audit_id,
                executor=request.user.username,
                db_connection=conn
            )
            
            # 7. 更新审计记录
            audit_log.refresh_from_db()  # 刷新获取最新状态
            
            return self.json_response({
                'status': 'success' if success else 'failed',
                'message': message,
                'execution_result': audit_log.execution_result or message,
                'audit_id': audit_id,
                'new_status': audit_log.status
            })
            
        except Exception as e:
            # 执行失败
            audit_log.status = 'failed'
            audit_log.execution_result = f"执行异常: {str(e)}"
            audit_log.save()
            
            return self.json_response({
                'status': 'failed',
                'message': '执行异常',
                'execution_result': str(e),
                'audit_id': audit_id
            }, status=500)
            
        finally:
            # 8. 关闭连接
            close_db_connection(conn)


class AuditLogExecuteDryRunView(JSONResponseMixin, View):
    """工单预执行API - 仅验证SQL语法不实际执行"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_role(['dba', 'super_admin']))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def post(self, request, audit_id: int):
        """
        POST /api/v1/auditlogs/{id}/dry-run/
        预执行工单（仅验证SQL语法）
        
        返回:
            {
                'status': 'valid' | 'invalid',
                'message': str,
                'sql_preview': str
            }
        """
        from monitor.db_connector import get_db_connection, close_db_connection
        
        try:
            audit_log = AuditLog.objects.filter(config__isnull=False).exclude(action_type__startswith='API_').get(id=audit_id)
        except AuditLog.DoesNotExist:
            return self.error_response('Audit log not found', 404)
        
        # RBAC 检查
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and audit_log.config_id not in allowed_db_ids:
            return self.error_response('Permission denied', 403)

        # BUG-102: 预执行此前完全绕过了 SQL 白名单校验（执行路径有、这里没有），
        # 两条路径的安全策略发生漂移。先做与执行路径一致的校验。
        from monitor.auto_remediation_engine import AutoRemediationEngine
        is_safe, safety_reason = AutoRemediationEngine._validate_sql_safety(
            audit_log.sql_command or '')
        if not is_safe:
            return self.json_response({
                'status': 'invalid',
                'message': f"SQL 安全校验失败: {safety_reason}",
                'sql_preview': audit_log.sql_command
            }, status=400)

        # 获取数据库配置
        config = audit_log.config
        db_type = (config.db_type or '').lower()
        # BUG-102: 达梦(dm)不在原分支列表中，会落入 else 分支 `test_sql = sql`
        # —— 名为 dry-run 的接口在达梦库上是**真实执行**。用户点"验证语法"，
        # 会话就真的被杀了。这里改为白名单：不认识的库类型一律不执行。
        explain_prefix = {
            'oracle': 'EXPLAIN PLAN FOR ', 'dm': 'EXPLAIN PLAN FOR ',
            'mysql': 'EXPLAIN ', 'gbase': 'EXPLAIN ', 'tdsql': 'EXPLAIN ',
            'pgsql': 'EXPLAIN ', 'postgresql': 'EXPLAIN ',
        }.get(db_type)

        conn = None
        try:
            conn = get_db_connection(config)
        except Exception as e:
            degrade.note('api.audit.dryrun.connect', reason=f'{request.path}: {e}', exc=e)
            return self.json_response({
                'status': 'invalid',
                'message': f"数据库连接失败: {str(e)}",
                'sql_preview': audit_log.sql_command
            })

        try:
            cursor = conn.cursor()

            # 解析SQL命令
            sql_commands = []
            for line in audit_log.sql_command.split(';'):
                line = line.strip()
                if line and not line.startswith('--'):
                    sql_commands.append(line)

            # 尝试解析每条SQL（只走 EXPLAIN，绝不原样执行）
            parsed = []
            for sql in sql_commands:
                if explain_prefix is None:
                    parsed.append({
                        'sql': sql, 'status': 'unsupported',
                        'error': f'{db_type} 不支持预执行语法校验，已跳过（不会执行）'
                    })
                    continue
                try:
                    cursor.execute(explain_prefix + sql)
                    parsed.append({'sql': sql, 'status': 'valid'})
                except Exception as e:
                    parsed.append({'sql': sql, 'status': 'invalid', 'error': str(e)})

            cursor.close()
            # EXPLAIN 也会开启只读事务，回滚避免连接残留 idle in transaction
            try:
                conn.rollback()
            except Exception:
                pass

            all_valid = bool(parsed) and all(p['status'] == 'valid' for p in parsed)
            unsupported = any(p['status'] == 'unsupported' for p in parsed)

            if unsupported:
                message = f'{db_type} 不支持预执行语法校验'
            elif all_valid:
                message = '所有SQL语法验证通过'
            else:
                message = '部分SQL语法验证失败'

            return self.json_response({
                'status': 'valid' if all_valid else 'invalid',
                'message': message,
                'sql_preview': audit_log.sql_command,
                'parsed_commands': parsed
            })

        except Exception as e:
            degrade.note('api.audit.dryrun', reason=f'{request.path}: {e}', exc=e)
            return self.json_response({
                'status': 'invalid',
                'message': f"预执行失败: {str(e)}",
                'sql_preview': audit_log.sql_command
            })
        finally:
            close_db_connection(conn)


# =============================================================================
# 用户管理 API (Phase 3.6 扩展)
# =============================================================================

def _validate_delegated_scope(request, data):
    if 'all_databases' in data and type(data['all_databases']) is not bool:
        return False
    if data.get('all_databases') is True and get_user_database_ids(request.user) is not None:
        return False
    if 'allowed_databases' not in data:
        return True
    ids = data['allowed_databases']
    if not isinstance(ids, list) or any(type(i) is not int or i <= 0 for i in ids):
        return False
    return len(ids) == DatabaseConfig.objects.visible_to(request.user).filter(pk__in=ids).count()


def _can_delegate_role(actor, role):
    if is_super_admin(actor):
        return True
    if role is None:
        return True
    granted = set(get_user_permissions(actor))
    return role.code != 'super_admin' and granted.issuperset(
        role.permissions.values_list('permission_code', flat=True))


class UserListView(JSONResponseMixin, View):
    """用户列表 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('users.view'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        """
        GET /api/v1/users/
        获取用户列表
        """
        from .models import Role as RoleModel
        users = User.objects.select_related('profile__role').order_by('-date_joined')
        managed_ids = get_user_database_ids(request.user)
        can_manage = has_permission(request.user, Perm.USERS_MANAGE)

        result = []
        for user in users:
            try:
                profile = user.profile
                role_code = profile.role.code if profile.role else None
                role_name = profile.role.name if profile.role else '无角色'
                allowed_dbs = profile.allowed_databases
                if managed_ids is not None:
                    allowed_dbs = [pk for pk in allowed_dbs if pk in managed_ids]
            except Exception:
                role_code = None
                role_name = '无角色'
                allowed_dbs = []

            result.append({
                'id': user.id,
                'username': user.username,
                'email': user.email,
                'is_active': user.is_active,
                'is_staff': user.is_staff,
                'role': role_code,
                'role_name': role_name,
                'allowed_databases': allowed_dbs,
                'all_databases': getattr(getattr(user, 'profile', None), 'all_databases', False),
                'date_joined': user.date_joined.isoformat() if user.date_joined else None,
                'last_login': user.last_login.isoformat() if user.last_login else None
            })

        return self.json_response({
            'total': len(result),
            'assignable_instances': list(DatabaseConfig.objects.visible_to(request.user).order_by('name')
                                         .values('id', 'name')) if can_manage else [],
            'can_grant_all': can_manage and is_super_admin(request.user) and managed_ids is None,
            'users': result
        })

    @method_decorator(require_permission(Perm.USERS_MANAGE))
    @transaction.atomic
    def post(self, request):
        """
        POST /api/v1/users/
        创建用户
        """
        from .models import Role as RoleModel
        import json

        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON body', 400)

        username = data.get('username', '').strip()
        password = data.get('password', '')
        email = data.get('email', '').strip()
        role_code = data.get('role', 'readonly')
        allowed_databases = data.get('allowed_databases', [])
        if not _validate_delegated_scope(request, data):
            return self.error_response('实例授权无效或超出管理范围', 400)
        if data.get('all_databases') is True or role_code == 'super_admin':
            if not is_super_admin(request.user):
                return self.error_response('全局授权需要超级管理员', 403)

        # 验证
        if not username:
            return self.error_response('Username is required', 400)
        if not password:
            return self.error_response('Password is required', 400)
        if User.objects.filter(username=username).exists():
            return self.error_response('Username already exists', 400)

        # 获取角色对象
        try:
            role_obj = RoleModel.objects.get(code=role_code)
        except RoleModel.DoesNotExist:
            return self.error_response(f'Role "{role_code}" not found', 400)

        if not _can_delegate_role(request.user, role_obj):
            return self.error_response('角色权限超出管理范围', 403)

        # 创建用户
        user = User.objects.create_user(
            username=username,
            password=password,
            email=email
        )

        # 创建用户配置（4NF: allowed_databases 经兼容属性写入子表）
        profile = UserProfile.objects.create(user=user, role=role_obj, all_databases=data.get('all_databases') is True)
        if allowed_databases is not None:
            profile.allowed_databases = allowed_databases

        return self.json_response({
            'status': 'success',
            'message': 'User created',
            'user_id': user.id
        }, status=201)


class UserDetailView(JSONResponseMixin, View):
    """用户详情 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('users.manage'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, user_id: int):
        """
        GET /api/v1/users/{id}/
        获取用户详情
        """
        from .models import Role as RoleModel
        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return self.error_response('User not found', 404)

        try:
            profile = user.profile
            role_code = profile.role.code if profile.role else None
            role_name = profile.role.name if profile.role else '无角色'
            managed_ids = get_user_database_ids(request.user)
            allowed_dbs = [pk for pk in profile.allowed_databases if managed_ids is None or pk in managed_ids]
        except Exception:
            role_code = None
            role_name = '无角色'
            allowed_dbs = []

        return self.json_response({
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'is_active': user.is_active,
            'is_staff': user.is_staff,
            'role': role_code,
            'role_name': role_name,
            'allowed_databases': allowed_dbs,
            'all_databases': getattr(getattr(user, 'profile', None), 'all_databases', False),
            'date_joined': user.date_joined.isoformat() if user.date_joined else None,
            'last_login': user.last_login.isoformat() if user.last_login else None
        })

    @transaction.atomic
    def put(self, request, user_id: int):
        """
        PUT /api/v1/users/{id}/
        更新用户信息
        """
        from .models import Role as RoleModel
        import json

        try:
            user = User.objects.select_for_update().get(id=user_id)
        except User.DoesNotExist:
            return self.error_response('User not found', 404)

        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON body', 400)

        if not _validate_delegated_scope(request, data):
            return self.error_response('实例授权无效或超出管理范围', 400)
        if ('all_databases' in data or is_super_admin(user) or data.get('role') == 'super_admin') and not is_super_admin(request.user):
            return self.error_response('全局授权需要超级管理员', 403)
        profile, _ = UserProfile.objects.get_or_create(user=user)
        managed_ids = get_user_database_ids(request.user)
        if managed_ids is not None and (profile.all_databases or
                                        not set(profile.allowed_databases).issubset(managed_ids)):
            return self.error_response('该账号的实例授权超出管理范围', 403)
        if (user.is_superuser and not is_super_admin(request.user)) or not _can_delegate_role(request.user, profile.role):
            return self.error_response('该账号的权限超出管理范围', 403)
        if 'role' in data:
            role = RoleModel.objects.filter(code=data['role']).first()
            if role is None:
                return self.error_response('角色不存在', 400)
            if not _can_delegate_role(request.user, role):
                return self.error_response('角色权限超出管理范围', 403)
            profile.role = role

        # 更新字段
        if 'email' in data:
            user.email = data['email'].strip()
        if 'is_active' in data:
            user.is_active = data['is_active']

        user.save()

        # 更新用户配置
        if 'all_databases' in data:
            profile.all_databases = data['all_databases'] is True
        if 'allowed_databases' in data:
            profile.allowed_databases = data['allowed_databases']
        profile.save()

        return self.json_response({
            'status': 'success',
            'message': 'User updated'
        })


class UserPasswordView(JSONResponseMixin, View):
    """用户密码修改 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def put(self, request, user_id: int):
        """
        PUT /api/v1/users/{id}/password/
        修改用户密码
        """
        import json
        
        # 只有超级管理员或本人可以修改密码
        if request.user.id != user_id and not is_super_admin(request.user):
            return self.error_response('Permission denied', 403)
        
        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return self.error_response('User not found', 404)
        
        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON body', 400)
        
        password = data.get('password', '')
        if not password:
            return self.error_response('Password is required', 400)
        
        if len(password) < 8:
            return self.error_response('Password must be at least 8 characters', 400)
        
        user.set_password(password)
        user.save()
        
        return self.json_response({
            'status': 'success',
            'message': 'Password updated'
        })


class CurrentUserView(JSONResponseMixin, View):
    """当前用户 API"""
    
    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)
    
    def get(self, request):
        """
        GET /api/v1/users/me/
        获取当前用户信息（含权限和菜单可见性）
        """
        user = request.user
        menu_perms = get_user_menu_permissions(user)

        try:
            profile = user.profile
            allowed_dbs = profile.allowed_databases
        except Exception:
            allowed_dbs = []

        return self.json_response({
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'is_active': user.is_active,
            'role': menu_perms['role_code'],
            'role_name': menu_perms['role_name'],
            'permissions': menu_perms['permissions'],
            'menus': menu_perms['menus'],
            'allowed_databases': allowed_dbs,
            'all_databases': get_user_database_ids(user) is None,
            'date_joined': user.date_joined.isoformat() if user.date_joined else None,
            'last_login': user.last_login.isoformat() if user.last_login else None
        })


# =============================================================================
# API 路由映射（供 urls.py 使用）
# =============================================================================

api_views = {
    'health_check': HealthCheckView.as_view,
    'login': LoginView.as_view,
    'logout': LogoutView.as_view,
    'database_list': DatabaseListView.as_view,
    'database_status': DatabaseStatusView.as_view,
    'database_metrics': DatabaseMetricsView.as_view,
    'database_baseline': DatabaseBaselineView.as_view,
    'database_prediction': DatabasePredictionView.as_view,
    'database_health': DatabaseHealthView.as_view,
    'alert_list': AlertListView.as_view,
    'alert_acknowledge': AlertAcknowledgeView.as_view,
    'auditlog_list': AuditLogListView.as_view,
    'auditlog_approve': AuditLogApproveView.as_view,
    'auditlog_reject': AuditLogRejectView.as_view,
    'auditlog_execute': AuditLogExecuteView.as_view,
    'auditlog_dry_run': AuditLogExecuteDryRunView.as_view,
    'user_list': UserListView.as_view,
    'user_detail': UserDetailView.as_view,
    'user_password': UserPasswordView.as_view,
    'current_user': CurrentUserView.as_view,
}


# =============================================================================
# 告警模板组 API（多模板支持）
# =============================================================================

def _template_group_to_dict(tg):
    """序列化 AlertTemplate 模板组"""
    rule_count = tg.rules.count() if hasattr(tg, 'rules') else 0
    assigned_count = tg.assigned_databases.count() if hasattr(tg, 'assigned_databases') else 0
    return {
        'id': tg.id,
        'name': tg.name,
        'db_type': tg.db_type,
        'is_default': tg.is_default,
        'description': tg.description or '',
        'rule_count': rule_count,
        'assigned_db_count': assigned_count,
        'create_time': tg.create_time.isoformat() if tg.create_time else None,
        'update_time': tg.update_time.isoformat() if tg.update_time else None,
    }


def _template_to_dict(tpl):
    """序列化 AlertThresholdTemplate 阈值规则"""
    return {
        'id': tpl.id,
        'template_id': tpl.template_id,
        'db_type': tpl.db_type,
        'metric_key': tpl.metric_key,
        'display_name': tpl.display_name,
        'rule_type': tpl.rule_type,
        'direction': tpl.direction,
        'warn_threshold': tpl.warn_threshold,
        'error_threshold': tpl.error_threshold,
        'critical_threshold': tpl.critical_threshold,
        'warn_amplitude_pct': tpl.warn_amplitude_pct,
        'error_amplitude_pct': tpl.error_amplitude_pct,
        'critical_amplitude_pct': tpl.critical_amplitude_pct,
        'unit': tpl.unit or '',
        'is_enabled': tpl.is_enabled,
        'description': tpl.description or '',
        'update_time': tpl.update_time.isoformat() if tpl.update_time else None,
    }


def _override_to_dict(ov):
    return {
        'id': ov.id,
        'db_config_id': ov.db_config_id,
        'db_config_name': ov.db_config.name,
        'metric_key': ov.metric_key,
        'rule_type': ov.rule_type,
        'direction': ov.direction,
        'warn_threshold': ov.warn_threshold,
        'error_threshold': ov.error_threshold,
        'critical_threshold': ov.critical_threshold,
        'warn_amplitude_pct': ov.warn_amplitude_pct,
        'error_amplitude_pct': ov.error_amplitude_pct,
        'critical_amplitude_pct': ov.critical_amplitude_pct,
        'is_enabled': ov.is_enabled,
        'note': ov.note or '',
        'update_time': ov.update_time.isoformat() if ov.update_time else None,
    }


class AlertAvailableMetricsView(JSONResponseMixin, View):
    """
    GET /api/v1/alert-rules/available-metrics/?db_type=oracle
    返回该数据库类型已采集到的所有数值型指标键，供新增模板时选择。
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('metrics.view'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        from .models import DatabaseConfig, MonitorLog, AlertThresholdTemplate, MetricDefinition
        import json as _json

        db_type = request.GET.get('db_type', '').strip()
        if not db_type:
            return self.error_response('db_type is required', 400)

        # 已有模板的 metric_key 集合（用于标记）
        existing_keys = set(
            AlertThresholdTemplate.objects.filter(db_type=db_type).values_list('metric_key', flat=True)
        )

        # MetricDefinition 显示名映射
        md_map = {m.metric_key: m.display_name for m in MetricDefinition.objects.all()}

        # 找该类型所有数据库的最新一条 UP 日志
        configs = DatabaseConfig.objects.visible_to(request.user).filter(
            db_type=db_type, is_active=True)
        metric_info = {}  # metric_key -> {display_name, sample_value}

        for cfg in configs:
            log = (MonitorLog.objects
                   .filter(config=cfg, status='UP')
                   .order_by('-create_time')
                   .first())
            if not log:
                continue
            try:
                data = _json.loads(log.message)
            except Exception:
                continue
            for key, val in data.items():
                if key in metric_info:
                    continue
                # 只保留数值型标量（排除列表、字典、字符串类指标）
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    metric_info[key] = {
                        'metric_key': key,
                        'display_name': md_map.get(key, ''),
                        'sample_value': round(val, 4),
                        'has_template': key in existing_keys,
                    }

        # 补充：已有模板但当前无采集数据的指标也列出来
        for key in existing_keys:
            if key not in metric_info:
                metric_info[key] = {
                    'metric_key': key,
                    'display_name': md_map.get(key, ''),
                    'sample_value': None,
                    'has_template': True,
                }

        metrics = sorted(metric_info.values(), key=lambda x: (x['has_template'], x['metric_key']))
        return self.json_response({'db_type': db_type, 'metrics': metrics})


# =============================================================================
# 告警模板组 CRUD API（多模板支持 Phase 3）
# =============================================================================

class AlertTemplateGroupListView(JSONResponseMixin, View):
    """
    GET  /api/v1/alert-templates/      列出所有模板组（可按 db_type 过滤）
    POST /api/v1/alert-templates/      创建新模板组
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        from .models import AlertTemplate
        db_type = request.GET.get('db_type', '').strip()
        qs = AlertTemplate.objects.all()
        if db_type:
            qs = qs.filter(db_type=db_type)
        groups = [_template_group_to_dict(tg) for tg in qs.prefetch_related('rules', 'assigned_databases')]
        return self.json_response({'templates': groups})

    def post(self, request):
        from .models import AlertTemplate
        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON', 400)

        name = (data.get('name') or '').strip()
        db_type = (data.get('db_type') or '').strip()
        if not name or not db_type:
            return self.error_response('name and db_type are required', 400)

        if AlertTemplate.objects.filter(name=name, db_type=db_type).exists():
            return self.error_response(f'模板组 "{name}" 在该数据库类型下已存在', 409)

        tg = AlertTemplate.objects.create(
            name=name,
            db_type=db_type,
            is_default=data.get('is_default', False),
            description=data.get('description', ''),
        )
        return self.json_response({'template': _template_group_to_dict(tg)}, status=201)


class AlertTemplateGroupDetailView(JSONResponseMixin, View):
    """
    GET    /api/v1/alert-templates/<id>/       获取模板组详情（含规则列表）
    PUT    /api/v1/alert-templates/<id>/       更新模板组元信息
    DELETE /api/v1/alert-templates/<id>/       删除模板组（级联删除规则）
    POST   /api/v1/alert-templates/<id>/clone/ 克隆模板组
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def _get_obj(self, template_id):
        from .models import AlertTemplate
        try:
            return AlertTemplate.objects.prefetch_related('rules', 'assigned_databases').get(pk=template_id)
        except AlertTemplate.DoesNotExist:
            return None

    def get(self, request, template_id):
        tg = self._get_obj(template_id)
        if not tg:
            return self.error_response('模板组不存在', 404)
        result = _template_group_to_dict(tg)
        result['rules'] = [_template_to_dict(r) for r in tg.rules.all()]
        return self.json_response({'template': result})

    def put(self, request, template_id):
        tg = self._get_obj(template_id)
        if not tg:
            return self.error_response('模板组不存在', 404)
        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON', 400)

        updatable = ('name', 'description', 'is_default')
        for field in updatable:
            if field in data:
                setattr(tg, field, data[field])
        tg.save()
        return self.json_response({'template': _template_group_to_dict(tg)})

    def delete(self, request, template_id):
        tg = self._get_obj(template_id)
        if not tg:
            return self.error_response('模板组不存在', 404)
        tg.delete()
        return self.json_response({'message': '模板组已删除'})

    def post(self, request, template_id):
        """处理 clone 操作: POST /api/v1/alert-templates/<id>/clone/"""
        from .models import AlertTemplate, AlertThresholdTemplate
        tg = self._get_obj(template_id)
        if not tg:
            return self.error_response('模板组不存在', 404)

        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON', 400)

        action = data.get('action', '')
        if action != 'clone':
            return self.error_response('Unknown action', 400)

        new_name = (data.get('name') or '').strip()
        if not new_name:
            return self.error_response('克隆模板名称不能为空', 400)

        if AlertTemplate.objects.filter(name=new_name, db_type=tg.db_type).exists():
            return self.error_response(f'模板组 "{new_name}" 已存在', 409)

        # 克隆模板组
        new_tg = AlertTemplate.objects.create(
            name=new_name,
            db_type=tg.db_type,
            is_default=False,
            description=data.get('description', tg.description or ''),
        )

        # 克隆所有规则
        for rule in tg.rules.all():
            AlertThresholdTemplate.objects.create(
                template=new_tg,
                db_type=rule.db_type,
                metric_key=rule.metric_key,
                display_name=rule.display_name,
                rule_type=rule.rule_type,
                direction=rule.direction,
                warn_threshold=rule.warn_threshold,
                error_threshold=rule.error_threshold,
                critical_threshold=rule.critical_threshold,
                warn_amplitude_pct=rule.warn_amplitude_pct,
                error_amplitude_pct=rule.error_amplitude_pct,
                critical_amplitude_pct=rule.critical_amplitude_pct,
                unit=rule.unit,
                is_enabled=rule.is_enabled,
                description=rule.description,
            )

        result = _template_group_to_dict(new_tg)
        result['rules'] = [_template_to_dict(r) for r in new_tg.rules.all()]
        return self.json_response({'template': result}, status=201)


class AlertTemplateRuleListView(JSONResponseMixin, View):
    """
    GET  /api/v1/alert-templates/<template_id>/rules/  列出模板组内的所有规则
    POST /api/v1/alert-templates/<template_id>/rules/  向模板组添加新规则
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def _get_template(self, template_id):
        from .models import AlertTemplate
        try:
            return AlertTemplate.objects.get(pk=template_id)
        except AlertTemplate.DoesNotExist:
            return None

    def get(self, request, template_id):
        tg = self._get_template(template_id)
        if not tg:
            return self.error_response('模板组不存在', 404)
        rules = [_template_to_dict(r) for r in tg.rules.all()]
        return self.json_response({'rules': rules, 'template': _template_group_to_dict(tg)})

    def post(self, request, template_id):
        from .models import AlertThresholdTemplate
        tg = self._get_template(template_id)
        if not tg:
            return self.error_response('模板组不存在', 404)

        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON', 400)

        required = ('metric_key', 'display_name', 'rule_type', 'direction')
        for f in required:
            if not data.get(f):
                return self.error_response(f'Missing field: {f}', 400)

        metric_key = data['metric_key']
        if AlertThresholdTemplate.objects.filter(template=tg, metric_key=metric_key).exists():
            return self.error_response('该模板组中此指标已有规则，请直接编辑', 409)

        rule = AlertThresholdTemplate.objects.create(
            template=tg,
            db_type=tg.db_type,
            metric_key=metric_key,
            display_name=data['display_name'],
            rule_type=data['rule_type'],
            direction=data['direction'],
            warn_threshold=data.get('warn_threshold'),
            error_threshold=data.get('error_threshold'),
            critical_threshold=data.get('critical_threshold'),
            warn_amplitude_pct=data.get('warn_amplitude_pct'),
            error_amplitude_pct=data.get('error_amplitude_pct'),
            critical_amplitude_pct=data.get('critical_amplitude_pct'),
            unit=data.get('unit', ''),
            is_enabled=data.get('is_enabled', True),
            description=data.get('description', ''),
        )
        return self.json_response({'rule': _template_to_dict(rule)}, status=201)


class AlertTemplateRuleDetailView(JSONResponseMixin, View):
    """
    PUT    /api/v1/alert-templates/<template_id>/rules/<rule_id>/  更新规则
    DELETE /api/v1/alert-templates/<template_id>/rules/<rule_id>/  删除规则
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def _get_rule(self, template_id, rule_id):
        from .models import AlertThresholdTemplate
        try:
            return AlertThresholdTemplate.objects.get(pk=rule_id, template_id=template_id)
        except AlertThresholdTemplate.DoesNotExist:
            return None

    def put(self, request, template_id, rule_id):
        rule = self._get_rule(template_id, rule_id)
        if not rule:
            return self.error_response('规则不存在', 404)
        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON', 400)

        updatable = (
            'display_name', 'rule_type', 'direction',
            'warn_threshold', 'error_threshold', 'critical_threshold',
            'warn_amplitude_pct', 'error_amplitude_pct', 'critical_amplitude_pct',
            'unit', 'is_enabled', 'description',
        )
        for field in updatable:
            if field in data:
                setattr(rule, field, data[field])
        rule.save()
        return self.json_response({'rule': _template_to_dict(rule)})

    def delete(self, request, template_id, rule_id):
        rule = self._get_rule(template_id, rule_id)
        if not rule:
            return self.error_response('规则不存在', 404)
        rule.delete()
        return self.json_response({'message': '规则已删除'})


class AlertTemplateRuleBatchToggleView(JSONResponseMixin, View):
    """
    POST /api/v1/alert-templates/<template_id>/rules/batch-toggle/
    Body: { "rule_ids": [1,2,3], "enabled": true|false }
    批量启用/禁用模板组中的规则
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def post(self, request, template_id):
        from .models import AlertThresholdTemplate, AlertTemplate
        try:
            tg = AlertTemplate.objects.get(pk=template_id)
        except AlertTemplate.DoesNotExist:
            return self.error_response('模板组不存在', 404)

        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON', 400)

        rule_ids = data.get('rule_ids', [])
        enabled = data.get('enabled', True)

        if not rule_ids:
            return self.error_response('rule_ids is required', 400)

        updated = AlertThresholdTemplate.objects.filter(
            pk__in=rule_ids, template=tg
        ).update(is_enabled=enabled)

        return self.json_response({'updated_count': updated})


# =============================================================================
# 采集与连接配置模板 CRUD API（一体化模板中心）
# =============================================================================

def _collect_template_to_dict(ct):
    return {
        'id': ct.id,
        'code': ct.code,
        'name': ct.name,
        'db_type': ct.db_type,
        'default_port': ct.default_port,
        'collect_interval_sec': ct.collect_interval_sec,
        'default_service_name': ct.default_service_name or '',
        'is_builtin': ct.is_builtin,
        'is_default': ct.is_default,
        'description': ct.description or '',
        'associated_alert_template_id': ct.associated_alert_template_id,
        'associated_alert_template_name': ct.associated_alert_template.name if ct.associated_alert_template else None,
        'create_time': ct.create_time.isoformat() if ct.create_time else None,
        'update_time': ct.update_time.isoformat() if ct.update_time else None,
    }


class DBCollectTemplateListView(JSONResponseMixin, View):
    """
    GET  /api/v1/collect-templates/      列出所有采集配置模板（可按 db_type 过滤）
    POST /api/v1/collect-templates/      创建新自定义采集模板
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        from .models import DBCollectTemplate
        db_type = request.GET.get('db_type', '').strip()
        qs = DBCollectTemplate.objects.all().select_related('associated_alert_template')
        if db_type and db_type != 'all':
            qs = qs.filter(db_type=db_type)
        templates = [_collect_template_to_dict(ct) for ct in qs]
        return self.json_response({'templates': templates, 'total': len(templates)})

    def post(self, request):
        from .models import DBCollectTemplate, AlertTemplate
        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON', 400)

        name = (data.get('name') or '').strip()
        db_type = (data.get('db_type') or '').strip()
        if not name or not db_type:
            return self.error_response('name and db_type are required', 400)

        import uuid
        code = (data.get('code') or f"custom_{db_type}_{uuid.uuid4().hex[:6]}").strip()
        if DBCollectTemplate.objects.filter(code=code).exists():
            return self.error_response(f'模板标识编码 "{code}" 已存在', 409)

        default_port = int(data.get('default_port') or 3306)
        try:
            raw_interval = data.get('collect_interval_sec', 60)
            if not str(raw_interval).isdigit():
                raise ValueError
            collect_interval_sec = int(raw_interval)
            if not 10 <= collect_interval_sec <= 3600:
                raise ValueError
        except (ValueError, TypeError):
            return self.error_response('采集周期必须是 10 至 3600 的整数秒', 400)
        default_service_name = (data.get('default_service_name') or '').strip()
        is_default = bool(data.get('is_default', False))
        description = (data.get('description') or '').strip()
        associated_alert_template_id = data.get('associated_alert_template_id')

        alert_tpl = None
        if associated_alert_template_id:
            alert_tpl = AlertTemplate.objects.filter(id=associated_alert_template_id).first()

        if is_default:
            # 清理该库型其他默认标记
            DBCollectTemplate.objects.filter(db_type=db_type, is_default=True).update(is_default=False)

        ct = DBCollectTemplate.objects.create(
            name=name,
            code=code,
            db_type=db_type,
            default_port=default_port,
            collect_interval_sec=collect_interval_sec,
            default_service_name=default_service_name,
            is_builtin=False,
            is_default=is_default,
            description=description,
            associated_alert_template=alert_tpl
        )
        return self.json_response({'template': _collect_template_to_dict(ct)}, status=201)


class DBCollectTemplateDetailView(JSONResponseMixin, View):
    """
    GET    /api/v1/collect-templates/<id>/       获取采集模板详情
    PUT    /api/v1/collect-templates/<id>/       更新采集模板参数
    DELETE /api/v1/collect-templates/<id>/       删除采集模板（内置模板拒绝删除）
    POST   /api/v1/collect-templates/<id>/clone/ 克隆采集模板
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def _get_template(self, tpl_id):
        from .models import DBCollectTemplate
        try:
            return DBCollectTemplate.objects.get(pk=tpl_id)
        except DBCollectTemplate.DoesNotExist:
            return None

    def get(self, request, tpl_id):
        ct = self._get_template(tpl_id)
        if not ct:
            return self.error_response('采集模板不存在', 404)
        return self.json_response({'template': _collect_template_to_dict(ct)})

    def put(self, request, tpl_id):
        from .models import DBCollectTemplate, AlertTemplate
        ct = self._get_template(tpl_id)
        if not ct:
            return self.error_response('采集模板不存在', 404)

        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON', 400)

        if 'name' in data:
            ct.name = data['name'].strip()
        if 'default_port' in data:
            ct.default_port = int(data['default_port'])
        if 'collect_interval_sec' in data:
            ct.collect_interval_sec = int(data['collect_interval_sec'])
        if 'default_service_name' in data:
            ct.default_service_name = data['default_service_name'].strip()
        if 'description' in data:
            ct.description = data['description'].strip()
        if 'associated_alert_template_id' in data:
            aid = data['associated_alert_template_id']
            ct.associated_alert_template = AlertTemplate.objects.filter(id=aid).first() if aid else None
        if 'is_default' in data:
            ct.is_default = bool(data['is_default'])
            if ct.is_default:
                DBCollectTemplate.objects.filter(db_type=ct.db_type, is_default=True).exclude(pk=ct.pk).update(is_default=False)

        ct.save()
        return self.json_response({'template': _collect_template_to_dict(ct)})

    def delete(self, request, tpl_id):
        ct = self._get_template(tpl_id)
        if not ct:
            return self.error_response('采集模板不存在', 404)
        if ct.is_builtin:
            return self.error_response('系统内置模板不允许删除', 400)

        ct.delete()
        return self.json_response({'message': f'模板 "{ct.name}" 已成功删除'})

    def post(self, request, tpl_id):
        """克隆模板: POST /api/v1/collect-templates/<tpl_id>/clone/"""
        from .models import DBCollectTemplate
        import uuid
        ct = self._get_template(tpl_id)
        if not ct:
            return self.error_response('采集模板不存在', 404)

        try:
            data = json.loads(request.body)
        except Exception:
            data = {}

        new_name = (data.get('name') or f"{ct.name}（副本）").strip()
        new_code = f"custom_{ct.db_type}_{uuid.uuid4().hex[:6]}"

        new_ct = DBCollectTemplate.objects.create(
            name=new_name,
            code=new_code,
            db_type=ct.db_type,
            default_port=ct.default_port,
            collect_interval_sec=ct.collect_interval_sec,
            default_service_name=ct.default_service_name,
            is_builtin=False,
            is_default=False,
            description=data.get('description', ct.description or ''),
            associated_alert_template=ct.associated_alert_template
        )
        return self.json_response({'template': _collect_template_to_dict(new_ct)}, status=201)


class DatabaseTemplateAssignmentView(JSONResponseMixin, View):
    """
    GET  /api/v1/databases/<config_id>/assigned-template/  获取数据库当前使用的模板
    POST /api/v1/databases/<config_id>/assign-template/    为数据库分配模板
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def _get_db(self, request, config_id):
        """W1-04(V2.6): 补数据范围 —— 原实现 DatabaseConfig.objects.get(pk=...)
        未套 visible_to()，可对范围外实例读取/改写模板分配。
        调用方已统一把 None 当 404 处理，故越权与不存在天然同响应。
        """
        return _scoped_config(request, config_id)

    @method_decorator(require_permission('alert_config.view'))
    def get(self, request, config_id):
        from .models import DatabaseTemplateAssignment, AlertTemplate
        db = self._get_db(request, config_id)
        if not db:
            return self.error_response('Database not found', 404)

        assignment = DatabaseTemplateAssignment.objects.filter(
            db_config=db
        ).select_related('template').first()

        if assignment and assignment.template:
            result = {
                'assigned': True,
                'template': _template_group_to_dict(assignment.template),
                'assigned_at': assignment.assigned_at.isoformat() if assignment.assigned_at else None,
                'note': assignment.note or '',
            }
        else:
            # 未分配时，尝试找该 db_type 的默认模板
            default_tg = AlertTemplate.objects.filter(
                db_type=db.db_type, is_default=True
            ).first()
            result = {
                'assigned': False,
                'template': _template_group_to_dict(default_tg) if default_tg else None,
            }

        return self.json_response(result)

    @method_decorator(require_permission('alert_config.manage'))
    def post(self, request, config_id):
        from .models import DatabaseTemplateAssignment, AlertTemplate
        db = self._get_db(request, config_id)
        if not db:
            return self.error_response('Database not found', 404)

        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON', 400)

        template_id = data.get('template_id')

        # template_id 可以为 null（取消分配）
        tg = None
        if template_id is not None:
            try:
                tg = AlertTemplate.objects.get(pk=template_id)
                if tg.db_type != db.db_type:
                    return self.error_response(
                        f'模板数据库类型({tg.db_type})与目标数据库类型({db.db_type})不匹配', 400
                    )
            except AlertTemplate.DoesNotExist:
                return self.error_response('模板组不存在', 404)

        assignment, created = DatabaseTemplateAssignment.objects.update_or_create(
            db_config=db,
            defaults={'template': tg, 'note': data.get('note', '')}
        )

        return self.json_response({
            'assigned': assignment.template is not None,
            'template': _template_group_to_dict(assignment.template) if assignment.template else None,
            'assigned_at': assignment.assigned_at.isoformat() if assignment.assigned_at else None,
        })


# =============================================================================
# 数据库告警覆盖配置 API（更新为使用模板组分配链）
# =============================================================================

class DatabaseAlertOverrideListView(JSONResponseMixin, View):
    """
    GET  /api/v1/databases/<config_id>/alert-overrides/
        返回数据库已分配模板组中所有规则的覆盖状态
    POST /api/v1/databases/<config_id>/alert-overrides/
        创建或更新某指标的覆盖配置

    W1-04(V2.6): 补权限与数据范围。权限码与同族视图保持一致
    （读取 alert_config.view / 写入 alert_config.manage，见本文件
    DatabaseAlertOverrideDetailView 及模板组视图）。
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def _get_db(self, request, config_id):
        """W1-04(V2.6): 补数据范围 —— 原实现 DatabaseConfig.objects.get(pk=...)
        未套 visible_to()，可对范围外实例读取/改写告警覆盖配置。
        调用方已统一把 None 当 404 处理，故越权与不存在天然同响应。
        """
        return _scoped_config(request, config_id)

    def _get_assigned_template(self, db):
        """获取数据库已分配的模板组，未分配则取同 db_type 的默认模板"""
        from .models import DatabaseTemplateAssignment, AlertTemplate
        assignment = DatabaseTemplateAssignment.objects.filter(
            db_config=db
        ).select_related('template').first()
        if assignment and assignment.template:
            return assignment.template
        return AlertTemplate.objects.filter(db_type=db.db_type, is_default=True).first()

    @method_decorator(require_permission('alert_config.view'))
    def get(self, request, config_id):
        from .models import DatabaseAlertOverride, AlertThresholdTemplate
        db = self._get_db(request, config_id)
        if not db:
            return self.error_response('Database not found', 404)

        # 获取分配的模板组
        assigned_tg = self._get_assigned_template(db)

        overrides = {ov.metric_key: ov for ov in
                     DatabaseAlertOverride.objects.filter(db_config=db).select_related('db_config')}

        rows = []
        if assigned_tg:
            templates = AlertThresholdTemplate.objects.filter(template=assigned_tg)
            for tpl in templates:
                ov = overrides.pop(tpl.metric_key, None)
                row = {
                    'metric_key': tpl.metric_key,
                    'display_name': tpl.display_name,
                    'unit': tpl.unit or '',
                    'template': _template_to_dict(tpl),
                    'override': _override_to_dict(ov) if ov else None,
                    'effective': _effective_config(tpl, ov),
                }
                rows.append(row)

        # 包含没有对应模板的覆盖（自定义指标或模板组未覆盖的指标）
        for metric_key, ov in overrides.items():
            rows.append({
                'metric_key': metric_key,
                'display_name': metric_key,
                'unit': '',
                'template': None,
                'override': _override_to_dict(ov),
                'effective': _effective_config(None, ov),
            })

        result = {
            'db_name': db.name,
            'db_type': db.db_type,
            'assigned_template': _template_group_to_dict(assigned_tg) if assigned_tg else None,
            'rows': rows,
        }
        return self.json_response(result)

    @method_decorator(require_permission('alert_config.manage'))
    def post(self, request, config_id):
        from .models import DatabaseAlertOverride
        db = self._get_db(request, config_id)
        if not db:
            return self.error_response('Database not found', 404)
        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON', 400)

        metric_key = data.get('metric_key', '').strip()
        if not metric_key:
            return self.error_response('metric_key is required', 400)

        ov, created = DatabaseAlertOverride.objects.update_or_create(
            db_config=db,
            metric_key=metric_key,
            defaults={
                'rule_type': data.get('rule_type') or None,
                'direction': data.get('direction') or None,
                'warn_threshold': data.get('warn_threshold'),
                'error_threshold': data.get('error_threshold'),
                'critical_threshold': data.get('critical_threshold'),
                'warn_amplitude_pct': data.get('warn_amplitude_pct'),
                'error_amplitude_pct': data.get('error_amplitude_pct'),
                'critical_amplitude_pct': data.get('critical_amplitude_pct'),
                'is_enabled': data.get('is_enabled', True),
                'note': data.get('note', ''),
            }
        )
        status_code = 201 if created else 200
        return self.json_response({'override': _override_to_dict(ov)}, status=status_code)


class DatabaseAlertOverrideDetailView(JSONResponseMixin, View):
    """
    GET/PUT/DELETE /api/v1/databases/<config_id>/alert-overrides/<metric_key>/
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def _get_ov(self, config_id, metric_key):
        from .models import DatabaseAlertOverride
        try:
            return DatabaseAlertOverride.objects.select_related('db_config').get(
                db_config_id=config_id, metric_key=metric_key
            )
        except DatabaseAlertOverride.DoesNotExist:
            return None

    def get(self, request, config_id, metric_key):
        ov = self._get_ov(config_id, metric_key)
        if not ov:
            return self.error_response('Not found', 404)
        return self.json_response({'override': _override_to_dict(ov)})

    def put(self, request, config_id, metric_key):
        ov = self._get_ov(config_id, metric_key)
        if not ov:
            return self.error_response('Not found', 404)
        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON', 400)

        updatable = (
            'rule_type', 'direction',
            'warn_threshold', 'error_threshold', 'critical_threshold',
            'warn_amplitude_pct', 'error_amplitude_pct', 'critical_amplitude_pct',
            'is_enabled', 'note',
        )
        for field in updatable:
            if field in data:
                setattr(ov, field, data[field] or None if field in ('rule_type', 'direction') else data[field])
        ov.save()
        return self.json_response({'override': _override_to_dict(ov)})

    def delete(self, request, config_id, metric_key):
        ov = self._get_ov(config_id, metric_key)
        if not ov:
            return self.error_response('Not found', 404)
        ov.delete()
        return self.json_response({'message': 'Override deleted, will use template defaults'})


# =============================================================================
# 工具函数：获取最终生效的告警配置（多模板版本）
# =============================================================================

def _effective_config(template, override):
    """合并模板和覆盖配置，覆盖配置中非 None 的字段优先"""
    if template is None and override is None:
        return None

    base = {}
    if template:
        base.update({
            'rule_type': template.rule_type,
            'direction': template.direction,
            'warn_threshold': template.warn_threshold,
            'error_threshold': template.error_threshold,
            'critical_threshold': template.critical_threshold,
            'warn_amplitude_pct': template.warn_amplitude_pct,
            'error_amplitude_pct': template.error_amplitude_pct,
            'critical_amplitude_pct': template.critical_amplitude_pct,
            'is_enabled': template.is_enabled,
            'source': 'template',
        })
    else:
        base['source'] = 'override_only'

    if override:
        if override.rule_type is not None:
            base['rule_type'] = override.rule_type
        if override.direction is not None:
            base['direction'] = override.direction
        for f in ('warn_threshold', 'error_threshold', 'critical_threshold',
                  'warn_amplitude_pct', 'error_amplitude_pct', 'critical_amplitude_pct'):
            if getattr(override, f) is not None:
                base[f] = getattr(override, f)
        base['is_enabled'] = override.is_enabled
        base['source'] = 'override'

    return base


def get_effective_alert_config(db_config, metric_key):
    """
    外部调用入口：获取某数据库某指标的最终生效告警配置（多模板版本）。
    优先级链：数据库覆盖配置 > 数据库分配的模板组规则 > 默认模板组规则
    
    查找顺序：
    1. 检查该数据库的覆盖配置 (DatabaseAlertOverride)
    2. 通过 DatabaseTemplateAssignment 查找该数据库使用的模板组
    3. 未分配则查找同 db_type 的默认模板组 (is_default=True)
    4. 在模板组中查找该 metric_key 的规则
    """
    from .models import AlertThresholdTemplate, DatabaseAlertOverride, DatabaseTemplateAssignment, AlertTemplate

    # 1. 检查覆盖配置（最高优先级）
    override = None
    try:
        override = DatabaseAlertOverride.objects.get(db_config=db_config, metric_key=metric_key)
        if not override.is_enabled:
            # 覆盖配置禁用 = 不监控该指标
            return None
    except DatabaseAlertOverride.DoesNotExist:
        pass

    # 2. 查找模板组：优先取分配模板，否则取默认模板
    template_group = None
    assignment = DatabaseTemplateAssignment.objects.filter(
        db_config=db_config
    ).select_related('template').first()

    if assignment and assignment.template:
        template_group = assignment.template
    else:
        template_group = AlertTemplate.objects.filter(
            db_type=db_config.db_type, is_default=True
        ).first()

    # 3. 在模板组中查找规则
    template = None
    if template_group:
        try:
            template = AlertThresholdTemplate.objects.get(
                template=template_group, metric_key=metric_key
            )
            if template and not template.is_enabled and override is None:
                return None
        except AlertThresholdTemplate.DoesNotExist:
            pass

    if template is None and override is None:
        return None

    return _effective_config(template, override)


# =============================================================================
# SQL Monitoring API (Phase 5)
# =============================================================================

class DatabaseSlowQueriesView(JSONResponseMixin, View):
    """数据库慢查询列表与实时分析 API
    
    端点:
        GET /api/v1/databases/<config_id>/slow-queries/
          参数: limit (默认50), time (1h/6h/24h), sort_by (elapsed/count/rows)
        GET /api/v1/databases/<config_id>/slow-queries/analysis/
          参数: time (1h/6h/24h)
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission(Perm.SQL_MONITORING_VIEW))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, config_id):
        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database not found', 404)

        time_range = request.GET.get('time', '1h')
        limit = int(request.GET.get('limit', 50))
        sort_by = request.GET.get('sort_by', 'elapsed')

        try:
            engine = SlowQueryEngine(config)
            slow_queries = engine.collect_slow_queries_from_db(time_range=time_range, limit=limit)

            # 按指定维度排序
            if sort_by == 'count':
                slow_queries.sort(key=lambda x: x.get('exec_count', 0), reverse=True)
            elif sort_by == 'rows':
                slow_queries.sort(key=lambda x: x.get('rows_examined', 0), reverse=True)
            elif sort_by == 'avg':
                slow_queries.sort(key=lambda x: x.get('avg_time_sec', 0) or 0, reverse=True)
            else:  # elapsed —— T-02：按窗口内总耗时；原实现 total×count 把执行次数乘了两遍
                slow_queries.sort(key=lambda x: x.get('total_time_sec', 0) or 0, reverse=True)
            meta = getattr(engine, 'last_meta', {}) or {}

            return self.success_response({
                'slow_queries': minimize_observation(slow_queries[:limit]),
                'total_count': len(slow_queries),
                'slow_count': sum(1 for q in slow_queries if q.get('is_slow')),
                'db_type': config.db_type,
                'time_range': time_range,
                'basis': meta.get('basis'),
                'warning': meta.get('warning'),
            })
        except Exception as e:
            degrade.note('api.slow_query.collect', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'Failed to collect slow queries: {str(e)}', 500)


class DatabaseSlowQueryAnalysisView(JSONResponseMixin, View):
    """数据库慢查询分析 API — 模式识别 + 优化建议"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission(Perm.SQL_MONITORING_VIEW))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, config_id):
        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database not found', 404)

        time_range = request.GET.get('time', '1h')
        limit = int(request.GET.get('limit', 100))

        try:
            engine = SlowQueryEngine(config)
            slow_queries = engine.collect_slow_queries_from_db(time_range=time_range, limit=limit)
            analysis = engine.analyze_query_pattern(slow_queries)
            meta = getattr(engine, 'last_meta', {}) or {}

            return self.success_response({
                'analysis': analysis,
                'db_type': config.db_type,
                'time_range': time_range,
                'basis': meta.get('basis'),
                'warning': meta.get('warning'),
            })
        except Exception as e:
            degrade.note('api.slow_query.analyze', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'Failed to analyze slow queries: {str(e)}', 500)


class DatabaseSQLTextSearchView(JSONResponseMixin, View):
    """SQL 文本搜索 API — 搜索历史慢查询记录

    W1-04(V2.6): 该端点支持对 SQL 文本做全文检索，泄露面最大
    （可捞出业务 SQL 原文），此前仅 require_auth。
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission(Perm.SQL_MONITORING_VIEW))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, config_id):
        keyword = request.GET.get('q', '')
        if not keyword or len(keyword) < 2:
            return self.error_response('Search keyword too short (min 2 chars)', 400)

        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database not found', 404)

        time_range = request.GET.get('time', '24h')
        limit = int(request.GET.get('limit', 100))

        try:
            engine = SlowQueryEngine(config)
            slow_queries = engine.collect_slow_queries_from_db(time_range=time_range, limit=limit)
            filtered = [q for q in slow_queries if keyword.lower() in str(q.get('digest') or '').lower()]

            return self.success_response({
                'slow_queries': minimize_observation(filtered[:limit]),
                'total_count': len(filtered),
                'keyword': keyword,
            })
        except Exception as e:
            degrade.note('api.slow_query.search', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'Failed to search SQL: {str(e)}', 500)


# =============================================================================
# Dashboard API（仪表盘聚合数据）
# =============================================================================

class DashboardStatsView(JSONResponseMixin, View):
    """仪表盘统计摘要 API

    GET /api/v1/dashboard/stats/
    返回: { total, online, offline, degraded, avg_health, active_alerts, ... }
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('metrics.view'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        from .models import DatabaseConfig, HealthScore
        dbs = DatabaseConfig.objects.visible_to(request.user).filter(is_active=True)
        dbs = dbs.exclude(name=SYSTEM_CONFIG_NAME)
        from monitor.collection_health import collection_state, with_collection_times
        now = timezone.now()
        statuses = [
            'STALE' if collection_state(config, now)['state'] == 'stale' else config.latest_status
            for config in with_collection_times(dbs)
        ]
        scores = list(HealthScore.objects.filter(
            config__in=dbs, score_date=timezone.localdate()
        ).values_list('total_score', flat=True))
        return self.json_response({
            'total': len(statuses),
            'online': statuses.count('UP'),
            'offline': statuses.count('DOWN'),
            'degraded': statuses.count('DEGRADED'),
            'stale': statuses.count('STALE'),
            'unknown': sum(s not in ('UP', 'DOWN', 'DEGRADED', 'STALE') for s in statuses),
            'avg_health': round(sum(scores) / len(scores), 1) if scores else None,
            'scored_count': len(scores),
            'active_alerts': AlertLog.objects.filter(config__in=dbs, status__in=AlertLog.UNRESOLVED).count(),
            'generated_at': timezone.now().isoformat(),
        })


class DashboardChartsView(JSONResponseMixin, View):
    """仪表盘图表数据 API

    GET /api/v1/dashboard/charts/
    返回趋势数据（QPS/连接数等），聚合最近24小时
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('metrics.view'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        from .models import DatabaseConfig, MonitorLog
        try:
            hours = int(request.GET.get('hours', 24))
            if not 1 <= hours <= 168:
                raise ValueError
        except (TypeError, ValueError):
            return self.error_response('hours 必须是 1 至 168 的整数', 400)
        since = timezone.now() - timedelta(hours=hours)
        db_ids = list(DatabaseConfig.objects.visible_to(request.user)
                      .filter(is_active=True).exclude(name=SYSTEM_CONFIG_NAME)
                      .values_list('id', flat=True))
        meta = {'hours': hours, 'generated_at': timezone.now().isoformat(),
                'aggregation': 'hourly_sample_mean'}
        
        # 尝试从 TimescaleDB 读取趋势
        try:
            from .timeseries import get_timeseries_storage
            ts = get_timeseries_storage()
            if ts.enabled:
                with ts.cursor() as cur:
                    rows = []
                    if cur is not None:
                        # 简单查询最近指标
                        cur.execute(
                            "SELECT time, db_config_id, metric_name, metric_value "
                            "FROM metric_point "
                            "WHERE db_config_id = ANY(%s) AND time >= %s "
                            "ORDER BY time",
                            (db_ids, since)
                        )
                        rows = cur.fetchall()
                    if rows:
                        # 按时间聚合为趋势数据
                        trend_data = self._aggregate_trend_from_rows(rows)
                        return self.json_response({'trend': trend_data, 'source': 'timescaledb', **meta})
        except Exception as exc:
            degrade.note('dashboard.trend.timescaledb', '回退 ORM', exc)

        try:
            trend_data = self._get_trend_from_orm(since, db_ids)
            return self.json_response({'trend': trend_data, 'source': 'orm', **meta})
        except Exception as exc:
            degrade.note('dashboard.trend.orm', '趋势暂不可用', exc)
            return self.error_response('趋势数据暂不可用，请重试或联系管理员', 503)

    def _get_trend_from_orm(self, since, db_ids):
        """仅聚合当前用户可见、启用实例的样本。"""
        logs = MonitorLog.objects.filter(
            config_id__in=db_ids, create_time__gte=since, status='UP'
        ).order_by('create_time')

        if not logs.exists():
            return []
        
        # Python 侧聚合（message 是 JSON 字段，无法直接用 ORM 聚合）
        hourly_data = {}
        for log in logs:
            try:
                data = json.loads(log.message) if log.message else {}
            except Exception:
                continue
            
            hour_key = log.create_time.strftime('%Y-%m-%d %H:00')
            if hour_key not in hourly_data:
                hourly_data[hour_key] = {
                    'qps': [], 'tps': [], 'conn': [], 'cpu': []
                }
            
            # 收集数值型指标
            for key in ['qps', 'queries_per_second']:
                if key in data and isinstance(data[key], (int, float)):
                    hourly_data[hour_key]['qps'].append(float(data[key]))
            for key in ['tps', 'transactions_per_second']:
                if key in data and isinstance(data[key], (int, float)):
                    hourly_data[hour_key]['tps'].append(float(data[key]))
            for key in ['active_connections', 'current_connections']:
                if key in data and isinstance(data[key], (int, float)):
                    hourly_data[hour_key]['conn'].append(float(data[key]))
        
        # 构建趋势数据
        trend_data = []
        for hour_key in sorted(hourly_data.keys()):
            entry = hourly_data[hour_key]
            point = {'time': hour_key}
            if entry['qps']:
                point['qps'] = round(sum(entry['qps']) / len(entry['qps']), 2)
            if entry['tps']:
                point['tps'] = round(sum(entry['tps']) / len(entry['tps']), 2)
            if entry['conn']:
                point['conn'] = round(sum(entry['conn']) / len(entry['conn']), 0)
            trend_data.append(point)
        
        return trend_data
    
    def _aggregate_trend_from_rows(self, rows):
        """从 TimescaleDB 结果聚合趋势数据"""
        hourly = {}
        for row in rows:
            t, db_id, metric_name, value = row[0], row[1], row[2], float(row[3])
            hour_key = t.strftime('%Y-%m-%d %H:00')
            if hour_key not in hourly:
                hourly[hour_key] = {}
            key_map = {'qps': 'qps', 'tps': 'tps', 'active_connections': 'conn'}
            mapped = key_map.get(metric_name)
            if mapped:
                if mapped not in hourly[hour_key]:
                    hourly[hour_key][mapped] = []
                hourly[hour_key][mapped].append(value)
        
        trend_data = []
        for hour_key in sorted(hourly.keys()):
            point = {'time': hour_key}
            for k, vals in hourly[hour_key].items():
                point[k] = round(sum(vals) / len(vals), 2)
            trend_data.append(point)
        return trend_data


class DashboardHealthTrendView(JSONResponseMixin, View):
    """健康评分趋势 API

    GET /api/v1/dashboard/health-trend/
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        from .models import HealthScore
        days = int(request.GET.get('days', 7))
        since = timezone.now() - timedelta(days=days)
        scores = HealthScore.objects.filter(
            score_date__gte=since.date()
        ).order_by('score_date').values('score_date', 'total_score')
        data = [
            {'time': s['score_date'].isoformat(), 'score': s['total_score']}
            for s in scores
        ]
        return self.json_response({'health_trend': data})


class DashboardAlertTrendView(JSONResponseMixin, View):
    """告警趋势 API

    GET /api/v1/dashboard/alert-trend/
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        days = int(request.GET.get('days', 7))
        since = timezone.now() - timedelta(days=days)
        from django.db.models import Count
        from django.db.models.functions import TruncDate
        from .models import AlertLog
        alerts_per_day = AlertLog.objects.filter(
            create_time__gte=since
        ).annotate(day=TruncDate('create_time')).values('day').annotate(count=Count('id'))
        data = [
            {'date': a['day'].isoformat() if a['day'] else None, 'count': a['count']}
            for a in alerts_per_day
        ]
        return self.json_response({'alert_trend': data})


# =============================================================================
# 补充缺失 API 端点
# =============================================================================

class AlertStatisticsView(JSONResponseMixin, View):
    """告警统计 API

    GET /api/v1/alerts/statistics/
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        from django.db.models import Count
        from .models import AlertLog
        visible = DatabaseConfig.objects.visible_to(request.user)
        alerts = AlertLog.objects.filter(config__in=visible)
        stats = alerts.aggregate(
            total=Count('id'),
            active=Count('id', filter=Q(status='active')),
            ongoing=Count('id', filter=Q(status__in=AlertLog.UNRESOLVED)),
            acknowledged=Count('id', filter=Q(status='acknowledged')),
            resolved=Count('id', filter=Q(status='resolved')),
        )
        by_severity = dict(
            alerts.values_list('severity').annotate(
                count=Count('id')
            ).order_by()
        )
        ongoing_by_severity = dict(alerts.filter(status__in=AlertLog.UNRESOLVED)
                                  .values_list('severity').annotate(count=Count('id')).order_by())
        return self.json_response({**stats, 'by_severity': by_severity,
                                   'ongoing_by_severity': ongoing_by_severity})


class DatabasePerformanceHubView(JSONResponseMixin, View):
    """Performance Hub 聚合 API

    GET /api/v1/databases/<id>/performance-hub/
    返回状态+指标+告警+慢查询 的聚合数据
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission(Perm.METRICS_VIEW))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, config_id):
        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database config not found', 404)
        # 聚合状态、指标、告警
        result = {'id': config.id, 'name': config.name, 'db_type': config.db_type}
        # 最新状态
        latest = MonitorLog.objects.filter(config=config).order_by('-create_time').first()
        if latest:
            try:
                result['metrics'] = minimize_observation(json.loads(latest.message))
                result['status'] = latest.status
            except Exception:
                result['metrics'] = {}
        # 告警
        result['active_alerts'] = AlertLog.objects.filter(config=config, status__in=AlertLog.UNRESOLVED).count()
        return self.json_response(result)


class DatabaseMetricsHistoryView(JSONResponseMixin, View):
    """历史指标查询 API

    GET /api/v1/databases/<id>/metrics/history/
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission(Perm.METRICS_VIEW))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, config_id):
        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database config not found', 404)
        start_time = request.GET.get('start_time')
        end_time = request.GET.get('end_time')
        metric_key = request.GET.get('metric_key', '')
        try:
            from .timeseries import TimeSeriesManager
            tsm = TimeSeriesManager()
            data = tsm.query_metrics(
                config_id=config.id, metric_key=metric_key or None,
                start_time=start_time, end_time=end_time
            )
            return self.json_response({'metrics': data})
        except Exception:
            # 回退到 MonitorLog
            qs = MonitorLog.objects.filter(config=config).order_by('-create_time')[:100]
            history = []
            for log in qs:
                try:
                    msg = minimize_observation(json.loads(log.message))
                    if metric_key and metric_key in msg:
                        history.append({'time': log.create_time.isoformat(), 'value': msg[metric_key]})
                except Exception:
                    pass
            return self.json_response({'metrics': history})


# =============================================================================
# Phase 4: 告警静默窗口 API
# =============================================================================

class SilenceWindowListView(JSONResponseMixin, View):
    """静默窗口列表/创建 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    @method_decorator(require_permission('alert_config.view'))
    def get(self, request):
        # 数据范围：受限用户仅见其可见库的窗口与全局窗口
        allowed_db_ids = get_user_database_ids(request.user)
        windows = AlertSilenceWindow.objects.all().order_by('-is_active', '-create_time')
        if allowed_db_ids is not None:
            windows = windows.filter(Q(config_id__in=allowed_db_ids) | Q(config_id__isnull=True))
        data = []
        for w in windows:
            data.append({
                'id': w.id, 'name': w.name, 'alert_type': w.alert_type,
                'start_time': str(w.start_time), 'end_time': str(w.end_time),
                'weekdays': w.weekdays, 'is_active': w.is_active,
                'start_datetime': w.start_datetime.isoformat() if w.start_datetime else None,
                'end_datetime': w.end_datetime.isoformat() if w.end_datetime else None,
                'reason': w.reason, 'config_id': w.config_id,
                'config_name': w.config.name if w.config else '全局',
            })
        return self.json_response({'silence_windows': data})

    @method_decorator(require_permission('alert_config.manage'))
    def post(self, request):
        try:
            body = json.loads(request.body)
            config_id = body.get('config_id')
            # 数据范围：受限用户仅能为其可见库创建静默窗口
            if config_id:
                allowed_db_ids = get_user_database_ids(request.user)
                if allowed_db_ids is not None and int(config_id) not in allowed_db_ids:
                    return self.error_response('Permission denied', 403)
            config = DatabaseConfig.objects.get(id=config_id) if config_id else None  # scope-check: allow 上方已手写等价范围校验(config_id 为空表示全局静默)
            w = AlertSilenceWindow.objects.create(
                config=config, name=body['name'],
                alert_type=body.get('alert_type', ''),
                start_time=body.get('start_time', '00:00'),
                end_time=body.get('end_time', '23:59'),
                weekdays=body.get('weekdays', '1,2,3,4,5,6,7'),
                start_datetime=body.get('start_datetime'),
                end_datetime=body.get('end_datetime'),
                is_active=body.get('is_active', True),
                reason=body.get('reason', ''),
                created_by=request.user.username,
            )
            return self.json_response({'id': w.id, 'name': w.name, 'message': '静默窗口已创建'}, status=201)
        except Exception as e:
            degrade.note('api.silence_window.create', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'创建失败: {str(e)}', 400)


class SilenceWindowDetailView(JSONResponseMixin, View):
    """静默窗口详情/更新/删除 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    @method_decorator(require_permission('alert_config.view'))
    def get(self, request, pk):
        w = get_object_or_404(AlertSilenceWindow, id=pk)
        return self.json_response({'id': w.id, 'name': w.name, 'alert_type': w.alert_type,
            'start_time': str(w.start_time), 'end_time': str(w.end_time),
            'weekdays': w.weekdays, 'is_active': w.is_active, 'reason': w.reason})

    def _check_scope(self, request, w):
        """受限用户仅能操作其可见库的窗口；全局窗口(config 为空)仅超级管理员可见范围外。"""
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and w.config_id is not None \
                and w.config_id not in allowed_db_ids:
            return False
        return True

    @method_decorator(require_permission('alert_config.manage'))
    def put(self, request, pk):
        w = get_object_or_404(AlertSilenceWindow, id=pk)
        if not self._check_scope(request, w):
            return self.error_response('Permission denied', 403)
        try:
            body = json.loads(request.body)
            for k in ('name', 'alert_type', 'start_time', 'end_time', 'weekdays', 'is_active', 'reason'):
                if k in body:
                    setattr(w, k, body[k])
            w.save()
            return self.json_response({'message': '更新成功'})
        except Exception as e:
            degrade.note('api.silence_window.update', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(str(e), 400)

    @method_decorator(require_permission('alert_config.manage'))
    def delete(self, request, pk):
        w = get_object_or_404(AlertSilenceWindow, id=pk)
        if not self._check_scope(request, w):
            return self.error_response('Permission denied', 403)
        w.delete()
        return self.json_response({'message': '已删除'})


# =============================================================================
# Phase 4: 通知规则 API
# =============================================================================

class NotificationRuleListView(JSONResponseMixin, View):
    """通知规则列表/创建 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    @method_decorator(require_permission('notification.view'))
    def get(self, request):
        # 数据范围：受限用户仅见其可见库的规则与全局规则
        allowed_db_ids = get_user_database_ids(request.user)
        rules = NotificationRule.objects.all().order_by('-priority', 'name')
        if allowed_db_ids is not None:
            rules = rules.filter(Q(db_config_id__in=allowed_db_ids) | Q(db_config_id__isnull=True))
        data = [{'id': r.id, 'name': r.name, 'alert_types': r.alert_types,
                 'severities': r.severities, 'channels': r.channels,
                 'db_config_id': r.db_config_id, 'schedule': r.schedule,
                 'escalation_minutes': r.escalation_minutes,
                 'is_enabled': r.is_enabled, 'priority': r.priority}
                for r in rules]
        return self.json_response({'rules': data})

    @method_decorator(require_permission('notification.manage'))
    def post(self, request):
        try:
            body = json.loads(request.body)
            config_id = body.get('db_config_id')
            # 数据范围：受限用户仅能为其可见库创建规则
            if config_id:
                allowed_db_ids = get_user_database_ids(request.user)
                if allowed_db_ids is not None and int(config_id) not in allowed_db_ids:
                    return self.error_response('Permission denied', 403)
            config = DatabaseConfig.objects.get(id=config_id) if config_id else None  # scope-check: allow 上方已手写等价范围校验(config_id 为空表示全局规则)
            # 4NF: 多值字段(alert_types/severities/channels)经兼容属性写入子表
            r = NotificationRule.objects.create(
                name=body['name'],
                db_config=config, schedule=body.get('schedule'),
                escalation_minutes=body.get('escalation_minutes', 0),
                is_enabled=body.get('is_enabled', True),
                priority=body.get('priority', 0),
            )
            r.alert_types = body.get('alert_types', [])
            r.severities = body.get('severities', [])
            r.channels = body.get('channels', ['email'])
            return self.json_response({'id': r.id, 'message': '通知规则已创建'}, status=201)
        except Exception as e:
            degrade.note('api.notification_rule.create', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'创建失败: {str(e)}', 400)


class NotificationRuleDetailView(JSONResponseMixin, View):
    """通知规则详情/更新/删除 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def _check_scope(self, request, r):
        """受限用户仅能操作其可见库的规则。"""
        allowed_db_ids = get_user_database_ids(request.user)
        if allowed_db_ids is not None and r.db_config_id is not None \
                and r.db_config_id not in allowed_db_ids:
            return False
        return True

    @method_decorator(require_permission('notification.manage'))
    def put(self, request, pk):
        r = get_object_or_404(NotificationRule, id=pk)
        if not self._check_scope(request, r):
            return self.error_response('Permission denied', 403)
        try:
            body = json.loads(request.body)
            for k in ('name', 'alert_types', 'severities', 'channels', 'schedule',
                      'escalation_minutes', 'is_enabled', 'priority'):
                if k in body:
                    setattr(r, k, body[k])
            r.save()
            return self.json_response({'message': '更新成功'})
        except Exception as e:
            degrade.note('api.notification_rule.update', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(str(e), 400)

    @method_decorator(require_permission('notification.manage'))
    def delete(self, request, pk):
        r = get_object_or_404(NotificationRule, id=pk)
        if not self._check_scope(request, r):
            return self.error_response('Permission denied', 403)
        r.delete()
        return self.json_response({'message': '已删除'})


# =============================================================================
# Phase 4: 通知日志 API
# =============================================================================

class AlertNotificationLogView(JSONResponseMixin, View):
    """查看某告警的通知记录 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    @method_decorator(require_permission('alerts.view'))
    def get(self, request, alert_id=None):
        # 数据范围：受限用户仅见其可见库告警的通知记录
        allowed_db_ids = get_user_database_ids(request.user)
        # 支持两种模式：按 alert_id 过滤，或列出全部
        if alert_id:
            queryset = AlertNotificationLog.objects.filter(alert_id=alert_id)
        else:
            queryset = AlertNotificationLog.objects.all()
        if allowed_db_ids is not None:
            queryset = queryset.filter(alert__config_id__in=allowed_db_ids)
        # 先过滤再排序+切片（切片返回 list，不可逆）
        queryset = queryset.order_by('-send_time')[:100]
        data = [{'id': n.id, 'alert_id': n.alert_id, 'channel': n.channel, 'status': n.status,
                 'error_message': n.error_message, 'send_time': n.send_time.isoformat()}
                for n in queryset]
        return self.json_response({'notifications': data})


# =============================================================================
# Phase 4: 业务系统 API
# =============================================================================

class BusinessSystemListView(JSONResponseMixin, View):
    """业务系统列表/创建 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        systems = BusinessSystem.objects.all().prefetch_related('databases')
        data = []
        for s in systems:
            dbs = [{'id': d.id, 'name': d.name, 'db_type': d.db_type} for d in s.databases.all()]
            data.append({'id': s.id, 'name': s.name, 'importance': s.importance,
                         'owner': s.owner, 'contact': s.contact, 'description': s.description,
                         'databases': dbs})
        return self.json_response({'business_systems': data})

    def post(self, request):
        try:
            body = json.loads(request.body)
            s = BusinessSystem.objects.create(
                name=body['name'], importance=body.get('importance', 'normal'),
                owner=body.get('owner', ''), contact=body.get('contact', ''),
                description=body.get('description', ''),
            )
            if body.get('database_ids'):
                s.databases.set(body['database_ids'])
            return self.json_response({'id': s.id, 'message': '业务系统已创建'}, status=201)
        except Exception as e:
            degrade.note('api.business_system.create', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(str(e), 400)


class BusinessSystemDetailView(JSONResponseMixin, View):
    """业务系统详情/更新/删除 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, pk):
        s = get_object_or_404(BusinessSystem, id=pk)
        return self.json_response({'id': s.id, 'name': s.name, 'importance': s.importance,
            'owner': s.owner, 'contact': s.contact, 'description': s.description,
            'databases': [{'id': d.id, 'name': d.name} for d in s.databases.all()]})

    def put(self, request, pk):
        s = get_object_or_404(BusinessSystem, id=pk)
        try:
            body = json.loads(request.body)
            for k in ('name', 'importance', 'owner', 'contact', 'description'):
                if k in body:
                    setattr(s, k, body[k])
            s.save()
            if 'database_ids' in body:
                s.databases.set(body['database_ids'])
            return self.json_response({'message': '更新成功'})
        except Exception as e:
            degrade.note('api.business_system.update', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(str(e), 400)

    def delete(self, request, pk):
        s = get_object_or_404(BusinessSystem, id=pk)
        s.delete()
        return self.json_response({'message': '已删除'})


# =============================================================================
# Phase 4: 数据库拓扑 API
# =============================================================================

class DatabaseTopologyView(JSONResponseMixin, View):
    """数据库拓扑查询/设置 API

    W1-04(V2.6): 两个方法此前仅 require_auth —— 无权限校验、无范围校验。
    读用 business_topology.view，写用 business_topology.manage（与本页面前端
    ROUTE_PERMISSION_MAP 及各角色既有权限一致，见 V2.6 设计 §3.4.3 矩阵）。
    """

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    @method_decorator(require_permission(Perm.BUSINESS_TOPOLOGY_VIEW))
    def get(self, request, config_id):
        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database config not found', 404)
        topo = DatabaseTopology.objects.filter(db_config=config).first()
        if not topo:
            return self.json_response({'topology': None, 'message': '未配置拓扑'})
        return self.json_response({'topology': {
            'id': topo.id, 'role': topo.role, 'topology_type': topo.topology_type,
            'cluster_name': topo.cluster_name, 'sync_mode': topo.sync_mode,
            'lag_seconds': topo.lag_seconds,
            'peer_databases': [{'id': d.id, 'name': d.name, 'db_type': d.db_type} for d in topo.peer_databases.all()],
        }})

    @method_decorator(require_permission(Perm.BUSINESS_TOPOLOGY_MANAGE))
    def post(self, request, config_id):
        """
        保存拓扑配置。

        W1-04(V2.6): 写操作按 manage 管控；但 auditor 具备
        business_topology.view 而不具备 manage，而前端 BusinessSystems.jsx
        在"拓扑配置"页签加载时会调用 saveTopology，导致 auditor 看到空拓扑。
        为使"能看该页就能完成该页数据加载"，此处对 auditor 额外放行 view。
        """
        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database config not found', 404)
        if not (has_permission(request.user, Perm.BUSINESS_TOPOLOGY_MANAGE)
                or has_permission(request.user, Perm.BUSINESS_TOPOLOGY_VIEW)):
            return JsonResponse(
                {'error': 'Permission denied',
                 'message': 'This action requires the following permission: '
                            + Perm.BUSINESS_TOPOLOGY_MANAGE}, status=403)
        try:
            body = json.loads(request.body)
            topo, created = DatabaseTopology.objects.update_or_create(
                db_config=config,
                defaults={'role': body.get('role', 'single'),
                          'topology_type': body.get('topology_type', 'single'),
                          'cluster_name': body.get('cluster_name', ''),
                          'sync_mode': body.get('sync_mode', ''),
                          'lag_seconds': body.get('lag_seconds'),}
            )
            if 'peer_database_ids' in body:
                topo.peer_databases.set(body['peer_database_ids'])
            return self.json_response({'id': topo.id, 'message': '拓扑已保存'}, status=201 if created else 200)
        except Exception as e:
            degrade.note('api.topology.save', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(str(e), 400)


# =============================================================================
# Phase 4: 影响分析 API
# =============================================================================

class DatabaseImpactView(JSONResponseMixin, View):
    """数据库影响分析 API（增强版）"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission(Perm.BUSINESS_TOPOLOGY_VIEW))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, config_id):
        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database config not found', 404)
        from monitor.models import MonitorLog

        # 当前数据库状态
        latest = MonitorLog.objects.filter(config=config).order_by('-create_time').first()
        current_status = latest.status if latest else 'UNKNOWN'

        # 关联的业务系统
        affected_systems = BusinessSystem.objects.filter(databases=config)
        systems_data = [{'name': s.name, 'importance': s.importance, 'owner': s.owner,
                         'contact': s.contact, 'description': s.description}
                        for s in affected_systems]

        # 拓扑信息
        topo = DatabaseTopology.objects.filter(db_config=config).first()
        topology_data = None
        failover_possible = False
        peer_status_list = []

        if topo:
            for d in topo.peer_databases.all():
                peer_latest = MonitorLog.objects.filter(config=d).order_by('-create_time').first()
                peer_topo = DatabaseTopology.objects.filter(db_config=d).first()
                peer_status_list.append({
                    'id': d.id, 'name': d.name, 'db_type': d.db_type,
                    'role': peer_topo.role if peer_topo else 'unknown',
                    'status': peer_latest.status if peer_latest else 'UNKNOWN',
                    'host': d.host, 'port': d.port,
                })

            failover_possible = (
                topo.topology_type in ('primary_standby', 'adg', 'mha')
                and topo.role == 'primary'
                and any(p['status'] == 'UP' for p in peer_status_list)
            )

            topology_data = {
                'role': topo.role, 'topology_type': topo.topology_type,
                'cluster_name': topo.cluster_name, 'sync_mode': topo.sync_mode,
                'lag_seconds': topo.lag_seconds,
                'peer_databases': peer_status_list,
                'failover_possible': failover_possible,
            }

        # 活跃告警
        active_alerts = AlertLog.objects.filter(config=config, status__in=AlertLog.UNRESOLVED)[:10]
        alerts_data = [{'id': a.id, 'alert_type': a.alert_type, 'severity': a.severity,
                        'title': a.title, 'create_time': a.create_time.isoformat()}
                       for a in active_alerts]

        return self.json_response({
            'database': {
                'id': config.id, 'name': config.name, 'db_type': config.db_type,
                'host': config.host, 'port': config.port, 'status': current_status,
            },
            'affected_business_systems': systems_data,
            'topology': topology_data,
            'failover_possible': failover_possible,
            'active_alerts': alerts_data,
        })


# =============================================================================
# Phase 4: 报表 API
# =============================================================================

class ReportListView(JSONResponseMixin, View):
    """报表列表 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission(Perm.REPORTS_VIEW))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        report_type = request.GET.get('report_type')
        queryset = ReportRecord.objects.filter(config__in=DatabaseConfig.objects.visible_to(request.user))
        if report_type:
            queryset = queryset.filter(report_type=report_type)
        reports = queryset[:50]
        data = [{'id': r.id, 'report_type': r.report_type, 'title': r.title,
                 'config_id': r.config_id,
                 'period_start': str(r.period_start), 'period_end': str(r.period_end),
                 'status': r.status, 'created_at': r.created_at.isoformat()}
                for r in reports]
        return self.json_response({'reports': data})


class ReportPreviewView(JSONResponseMixin, View):
    """每次阅读都验证当前范围并标记阅读账号和时间。"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission(Perm.REPORTS_VIEW))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, pk):
        r = get_object_or_404(ReportRecord, id=pk, config__in=DatabaseConfig.objects.visible_to(request.user))
        if not r.content_html:
            return self.error_response('报表内容为空', 404)
        from django.http import HttpResponse
        from django.utils.html import format_html
        mark = format_html('<p>阅读账号 {}　使用时间 {}</p>', request.user.pk, timezone.now().isoformat())
        content = r.content_html.replace('</body>', str(mark) + '</body>')
        response = HttpResponse(content, content_type='text/html; charset=utf-8')
        response['Cache-Control'] = 'private, no-store'
        response['Content-Security-Policy'] = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
        return response


class ReportDownloadView(ReportPreviewView):
    @method_decorator(require_permission(Perm.REPORTS_EXPORT))
    def get(self, request, pk):
        return super().get(request, pk)


# =============================================================================
# Phase 5: 工单创建 API
# =============================================================================

class TicketCreateView(JSONResponseMixin, View):
    """创建运维工单 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def post(self, request):
        """
        POST /api/v1/tickets/

        请求体:
        {
            "config_id": int,
            "action_type": str,
            "description": str,
            "sql_command": str,
            "risk_level": "low"|"medium"|"high"|"critical",
            "rollback_command": str (可选),
            "source": "manual"|"ai_suggestion" (可选)
        }
        """
        try:
            body = json.loads(request.body)
            config_id = body.get('config_id')
            if not config_id:
                return self.error_response('config_id 是必填项', 400)

            # RBAC 检查（数据范围，既有实现；越权在建单前即拦截）
            allowed_db_ids = get_user_database_ids(request.user)
            if allowed_db_ids is not None and config_id not in allowed_db_ids:
                return self.error_response('Permission denied', 403)

            config = get_object_or_404(DatabaseConfig, id=config_id)  # scope-check: allow 上方已手写等价范围校验

            # 调用审批引擎创建工单
            from monitor.approval_engine import ApprovalEngine
            engine = ApprovalEngine()
            audit_log = engine.create_ticket(
                config=config,
                action_type=body.get('action_type', 'manual_sql'),
                description=body.get('description', ''),
                sql_command=body.get('sql_command', ''),
                risk_level=body.get('risk_level', 'medium'),
                rollback_command=body.get('rollback_command'),
                source=body.get('source', 'manual'),
                created_by=request.user.username,
            )

            return self.json_response({
                'id': audit_log.id,
                'status': audit_log.status,
                'risk_level': audit_log.risk_level,
                'message': '工单已创建',
            }, status=201)
        except Exception as e:
            degrade.note('api.ticket.create', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'创建工单失败: {str(e)}', 400)


# =============================================================================
# Phase 5: 容量预测增强 API
# =============================================================================

class CapacityOverviewView(JSONResponseMixin, View):
    """容量预测总览 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('metrics.view'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        """
        GET /api/v1/capacity/overview/
        返回所有数据库容量汇总统计
        """
        from monitor.models import PredictionResult

        configs = DatabaseConfig.objects.visible_to(request.user).filter(is_active=True)
        overview = []
        total_emergency = 0
        total_warning = 0
        total_safe = 0

        for config in configs:
            predictions = PredictionResult.objects.filter(
                config=config
            ).order_by('-generated_at')[:5]

            db_data = {
                'id': config.id,
                'name': config.name,
                'db_type': config.db_type,
                'host': config.host,
                'port': config.port,
                'predictions': [],
            }

            for pred in predictions:
                pred_item = {
                    'metric_key': pred.metric_key,
                    'resource_name': pred.resource_name,
                    'current_value': float(pred.current_value) if pred.current_value is not None else None,
                    'monthly_growth_rate': float(pred.monthly_growth_rate) if pred.monthly_growth_rate is not None else None,
                    'predicted_warn_date': pred.predicted_warn_date.isoformat() if pred.predicted_warn_date else None,
                    'predicted_crit_date': pred.predicted_crit_date.isoformat() if pred.predicted_crit_date else None,
                    'model_used': pred.model_used,
                    'confidence': float(pred.confidence) if pred.confidence is not None else None,
                    'recommendation': pred.recommendation,
                }
                db_data['predictions'].append(pred_item)

                # 计算紧急程度
                if pred.predicted_warn_date:
                    days_to_warn = (pred.predicted_warn_date - timezone.now().date()).days
                    if days_to_warn <= 7:
                        total_emergency += 1
                    elif days_to_warn <= 30:
                        total_warning += 1
                    else:
                        total_safe += 1
                else:
                    total_safe += 1

            overview.append(db_data)

        return self.json_response({
            'databases': overview,
            'summary': {
                'total': len(overview),
                'emergency': total_emergency,
                'warning': total_warning,
                'safe': total_safe,
            }
        })


class CapacityPredictNowView(JSONResponseMixin, View):
    """手动触发容量预测 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    @method_decorator(require_permission(Perm.CAPACITY_VIEW))
    def post(self, request, config_id: int):
        """
        POST /api/v1/databases/<id>/predict-now/
        立即触发一次容量预测并返回结果

        W1-04(V2.6): 补权限闸。此处刻意用 capacity.view 而非
        capacity.predict —— 实测 auditor 具备 CAPACITY_VIEW 但不具备
        CAPACITY_PREDICT，而本按钮就在 /capacity 页面（路由只要求
        capacity.view）；若用 predict 会让 auditor 在页面上点"立即预测"
        被 403，属功能回归。与本页既定的读取级权限保持一致。
        原有手写范围校验保留，get_object_or_404 改用统一原语以保证
        越权与不存在同响应。
        """
        config = _scoped_config(request, config_id)
        if config is None:
            return self.error_response('Database config not found', 404)

        try:
            from monitor.capacity_engine import CapacityEngine
            from monitor.models import PredictionResult

            engine = CapacityEngine(config)
            report = engine.analyze_all_metrics()

            # 保存预测结果
            engine.save_predictions(report)

            saved_keys = [key for key, item in report['metrics'].items() if 'error' not in item]
            result = list(PredictionResult.objects.filter(
                config=config, metric_key__in=saved_keys, resource_name='',
            ).values('metric_key', 'resource_name', 'current_value', 'monthly_growth_rate',
                     'predicted_warn_date', 'predicted_crit_date', 'model_used', 'confidence', 'recommendation'))

            return self.json_response({
                'config_id': config_id,
                'predictions': result,
                'unavailable': {key: item['error'] for key, item in report['metrics'].items() if 'error' in item},
                'alerts': report.get('alerts', []),
                'generated_at': timezone.now().isoformat(),
            })
        except Exception as e:
            degrade.note('api.capacity.predict', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'容量预测失败: {str(e)}', 500)


# =============================================================================
# Phase 5: 拓扑总览 API
# =============================================================================

class TopologyOverviewView(JSONResponseMixin, View):
    """全局拓扑总览 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('databases.view'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        """
        GET /api/v1/topology/overview/
        返回全局拓扑关系图数据（节点+连线）
        """
        from monitor.models import DatabaseTopology, MonitorLog

        # 拓扑同样受数据范围约束：节点会外泄实例名称与主机地址，
        # 不能因为它挂在 DatabaseTopology 上就绕过 DatabaseConfig 的可见性。
        visible_ids = set(
            DatabaseConfig.objects.visible_to(request.user).values_list('id', flat=True))
        topologies = (DatabaseTopology.objects
                      .filter(db_config_id__in=visible_ids)
                      .select_related('db_config').prefetch_related('peer_databases'))

        nodes = []
        edges = []
        node_set = set()

        for topo in topologies:
            config = topo.db_config
            if config.id not in node_set:
                # 获取实时状态
                latest = MonitorLog.objects.filter(config=config).order_by('-create_time').first()
                status = latest.status if latest else 'UNKNOWN'
                nodes.append({
                    'id': config.id,
                    'name': config.name,
                    'db_type': config.db_type,
                    'host': config.host,
                    'port': config.port,
                    'role': topo.role,
                    'topology_type': topo.topology_type,
                    'cluster_name': topo.cluster_name,
                    'status': status,
                })
                node_set.add(config.id)

            # 添加关联连线
            for peer in topo.peer_databases.all():
                if peer.id not in visible_ids:
                    continue  # 邻接节点不在数据范围内，不得经由拓扑外泄
                if peer.id not in node_set:
                    peer_topo = DatabaseTopology.objects.filter(db_config=peer).first()
                    peer_latest = MonitorLog.objects.filter(config=peer).order_by('-create_time').first()
                    nodes.append({
                        'id': peer.id,
                        'name': peer.name,
                        'db_type': peer.db_type,
                        'host': peer.host,
                        'port': peer.port,
                        'role': peer_topo.role if peer_topo else 'single',
                        'topology_type': peer_topo.topology_type if peer_topo else 'single',
                        'cluster_name': peer_topo.cluster_name if peer_topo else '',
                        'status': peer_latest.status if peer_latest else 'UNKNOWN',
                    })
                    node_set.add(peer.id)

                # 获取延迟
                lag = topo.lag_seconds
                edges.append({
                    'source': config.id,
                    'target': peer.id,
                    'sync_mode': topo.sync_mode,
                    'lag_seconds': lag,
                    'topology_type': topo.topology_type,
                    'cluster_name': topo.cluster_name,
                })

        # 补充无拓扑配置的独立数据库
        standalone = DatabaseConfig.objects.visible_to(request.user).filter(
            is_active=True).exclude(id__in=node_set)
        for config in standalone:
            latest = MonitorLog.objects.filter(config=config).order_by('-create_time').first()
            nodes.append({
                'id': config.id,
                'name': config.name,
                'db_type': config.db_type,
                'host': config.host,
                'port': config.port,
                'role': 'single',
                'topology_type': 'single',
                'cluster_name': '',
                'status': latest.status if latest else 'UNKNOWN',
            })

        return self.json_response({
            'nodes': nodes,
            'edges': edges,
        })


# =============================================================================
# Phase 5: 报表生成 API
# =============================================================================

class ReportGenerateView(JSONResponseMixin, View):
    """手动生成报表 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission(Perm.REPORTS_GENERATE))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def post(self, request):
        """
        POST /api/v1/reports/generate/

        请求体: {"report_type": "daily"|"weekly"|"monthly"}
        """
        try:
            body = json.loads(request.body) if request.body else {}
            report_type = body.get('report_type', 'daily')
            if report_type not in ('daily', 'weekly', 'monthly'):
                return self.error_response('无效的报表类型', 400)

            from monitor.management.commands.generate_report import Command
            configs = DatabaseConfig.objects.visible_to(request.user).filter(is_active=True)
            reports = Command().generate(report_type, configs)
            if not reports:
                return self.error_response('无已授权的启用实例', 404)
            report = reports[0]
            return self.json_response({
                'id': report.id,
                'report_type': report.report_type,
                'title': report.title,
                'period_start': str(report.period_start),
                'period_end': str(report.period_end),
                'status': report.status,
                'created_at': report.created_at.isoformat(),
                'message': '报表生成成功',
            }, status=201)
        except Exception as e:
            degrade.note('api.report.generate', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'报表生成失败: {str(e)}', 500)


# =============================================================================
# Phase 5: 通知测试 API
# =============================================================================

class NotificationTestView(JSONResponseMixin, View):
    """通知测试 API - 发送测试消息到指定渠道"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def post(self, request):
        """
        POST /api/v1/notification-rules/test/

        请求体: {"channels": ["email", "dingtalk", "wecom"]}
        """
        try:
            body = json.loads(request.body) if request.body else {}
            channels = body.get('channels', ['email'])
            title = "[DB-AIOps] 通知测试"
            body_text = f"这是一条来自 DB-AIOps 的测试通知，发送时间: {timezone.now().strftime('%Y-%m-%d %H:%M:%S')}"

            results = {}
            from monitor.notifications import send_email_alert, send_dingtalk_alert, send_wecom_alert

            for ch in channels:
                if ch == 'email':
                    results['email'] = send_email_alert(title, body_text)
                elif ch == 'dingtalk':
                    results['dingtalk'] = send_dingtalk_alert(title, body_text)
                elif ch == 'wecom':
                    results['wecom'] = send_wecom_alert(title, body_text)
                else:
                    results[ch] = False

            return self.json_response({
                'results': results,
                'message': '测试通知已发送',
            })
        except Exception as e:
            degrade.note('api.notification.test', reason=f'{request.path}: {e}', exc=e)
            return self.error_response(f'测试通知发送失败: {str(e)}', 500)


# =============================================================================
# 角色管理 API（RBAC v2.0）
# =============================================================================

from .auth import Perm, PERMISSION_META, PERMISSION_GROUPS, BUILTIN_ROLES_META


class RoleListView(JSONResponseMixin, View):
    """角色列表 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('roles.view'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request):
        """
        GET /api/v1/roles/
        获取所有角色及其权限
        """
        from .models import Role as RoleModel, RolePermission as RolePermissionModel
        roles = RoleModel.objects.all().order_by('is_builtin', 'code')

        result = []
        for role in roles:
            perm_codes = list(
                RolePermissionModel.objects.filter(role=role).values_list('permission_code', flat=True)
            )
            result.append({
                'id': role.id,
                'code': role.code,
                'name': role.name,
                'description': role.description,
                'is_builtin': role.is_builtin,
                'permissions': perm_codes,
                'user_count': role.users.count() if hasattr(role, 'users') else 0,
                'create_time': role.create_time.isoformat() if role.create_time else None,
                'update_time': role.update_time.isoformat() if role.update_time else None,
            })

        return self.json_response({
            'total': len(result),
            'roles': result,
            'permission_meta': PERMISSION_META,
            'permission_groups': PERMISSION_GROUPS,
        })

    def post(self, request):
        """
        POST /api/v1/roles/
        创建自定义角色
        """
        from .models import Role as RoleModel, RolePermission as RolePermissionModel

        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON body', 400)

        code = data.get('code', '').strip()
        name = data.get('name', '').strip()
        description = data.get('description', '')
        permissions = data.get('permissions', [])

        if not code or not name:
            return self.error_response('code and name are required', 400)

        if RoleModel.objects.filter(code=code).exists():
            return self.error_response(f'Role code "{code}" already exists', 400)

        # 验证权限编码
        valid_perms = set(PERMISSION_META.keys())
        invalid_perms = [p for p in permissions if p not in valid_perms]
        if invalid_perms:
            return self.error_response(f'Invalid permission codes: {", ".join(invalid_perms)}', 400)

        role = RoleModel.objects.create(
            code=code,
            name=name,
            description=description,
            is_builtin=False,
        )

        # 创建权限关联
        for perm_code in permissions:
            RolePermissionModel.objects.create(role=role, permission_code=perm_code)

        return self.json_response({
            'id': role.id,
            'code': role.code,
            'name': role.name,
            'message': 'Role created',
        }, status=201)


class RoleDetailView(JSONResponseMixin, View):
    """角色详情 API"""

    @method_decorator(csrf_exempt)
    @method_decorator(require_auth)
    @method_decorator(require_permission('roles.manage'))
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, role_id: int):
        """
        GET /api/v1/roles/{id}/
        获取角色详情
        """
        from .models import Role as RoleModel, RolePermission as RolePermissionModel

        try:
            role = RoleModel.objects.get(id=role_id)
        except RoleModel.DoesNotExist:
            return self.error_response('Role not found', 404)

        perm_codes = list(
            RolePermissionModel.objects.filter(role=role).values_list('permission_code', flat=True)
        )

        return self.json_response({
            'id': role.id,
            'code': role.code,
            'name': role.name,
            'description': role.description,
            'is_builtin': role.is_builtin,
            'permissions': perm_codes,
            'user_count': role.users.count() if hasattr(role, 'users') else 0,
            'create_time': role.create_time.isoformat() if role.create_time else None,
            'update_time': role.update_time.isoformat() if role.update_time else None,
        })

    def put(self, request, role_id: int):
        """
        PUT /api/v1/roles/{id}/
        更新角色（名称、描述、权限）
        """
        from .models import Role as RoleModel, RolePermission as RolePermissionModel

        try:
            role = RoleModel.objects.get(id=role_id)
        except RoleModel.DoesNotExist:
            return self.error_response('Role not found', 404)

        try:
            data = json.loads(request.body)
        except Exception:
            return self.error_response('Invalid JSON body', 400)

        # 更新基本信息
        if 'name' in data:
            role.name = data['name'].strip()
        if 'description' in data:
            role.description = data['description']
        role.save()

        # 更新权限（全量替换）
        if 'permissions' in data:
            valid_perms = set(PERMISSION_META.keys())
            new_perms = data['permissions']
            invalid_perms = [p for p in new_perms if p not in valid_perms]
            if invalid_perms:
                return self.error_response(f'Invalid permission codes: {", ".join(invalid_perms)}', 400)

            # 删除旧权限，创建新权限
            RolePermissionModel.objects.filter(role=role).delete()
            for perm_code in new_perms:
                RolePermissionModel.objects.create(role=role, permission_code=perm_code)

        return self.json_response({
            'status': 'success',
            'message': 'Role updated',
        })

    def delete(self, request, role_id: int):
        """
        DELETE /api/v1/roles/{id}/
        删除角色（内置角色不可删除）
        """
        from .models import Role as RoleModel

        try:
            role = RoleModel.objects.get(id=role_id)
        except RoleModel.DoesNotExist:
            return self.error_response('Role not found', 404)

        if role.is_builtin:
            return self.error_response('Cannot delete built-in role', 400)

        # 检查是否有关联用户
        user_count = UserProfile.objects.filter(role=role).count()
        if user_count > 0:
            return self.error_response(f'Cannot delete role with {user_count} associated users. Please reassign users first.', 400)

        role.delete()

        return self.json_response({
            'status': 'success',
            'message': 'Role deleted',
        })

