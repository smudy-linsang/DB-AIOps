# -*- coding: utf-8 -*-
"""
中间件模块
==========

包含：
- RequestIdMiddleware: 请求关联 ID 注入与透传
- ExceptionMiddleware: 统一异常处理
- AuditLogMiddleware: 操作审计日志
"""

import json
import logging
import re
import traceback
import uuid

from django.http import JsonResponse
from django.conf import settings
from django.utils import timezone

from .exceptions import DBMonitorError
from .request_context import set_request_id, reset_request_id

logger = logging.getLogger(__name__)

# 关联 ID 请求头（Django META 键名）与响应头
REQUEST_ID_HEADER = 'HTTP_X_REQUEST_ID'
REQUEST_ID_RESPONSE_HEADER = 'X-Request-ID'
# 上游传入的关联 ID 白名单：防日志注入，只允许安全字符且限长
_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')


# =============================================================================
# 不记录审计日志的路径前缀
# =============================================================================
AUDIT_EXEMPT_PREFIXES = (
    '/api/v1/auth/',       # 登录/登出/刷新 Token
    '/admin/',             # Django Admin
    '/healthcheck',        # 健康检查
    '/api/v1/health/',     # 健康检查 API
    '/api/v1/events/',     # SSE 流
    '/favicon.ico',
    '/static/',
)

# 需要记录审计日志的 HTTP 方法
AUDIT_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}


class RequestIdMiddleware:
    """
    请求关联 ID 中间件

    为每个请求注入关联 ID 并透传：
    - 上游传入合法 X-Request-ID 时沿用（便于跨系统串联），否则自行生成；
    - 写入 ContextVar（monitor.request_context），日志 Filter 会将其附加到
      该请求期间产生的每条日志行，实现「同一请求日志用同一 ID 串联」；
    - 同时挂在 request.request_id 并回写响应头，便于前后端归因。

    必须放在 MIDDLEWARE 最外层，确保后续中间件/视图的日志都能带上 ID。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        incoming = request.META.get(REQUEST_ID_HEADER, '').strip()
        request_id = incoming if _REQUEST_ID_RE.match(incoming) else uuid.uuid4().hex
        request.request_id = request_id
        token = set_request_id(request_id)
        try:
            response = self.get_response(request)
        finally:
            # 线程复用场景下必须复位，避免关联 ID 串到下一个请求
            reset_request_id(token)
        response[REQUEST_ID_RESPONSE_HEADER] = request_id
        return response


class SecurityHeadersMiddleware:
    """
    安全响应头中间件（BUG-019）

    为响应补充 Content-Security-Policy 等安全头。CSP 策略通过
    settings.CONTENT_SECURITY_POLICY（或环境变量 CONTENT_SECURITY_POLICY）配置，
    未配置时不下发 CSP（避免默认策略误伤前端内联脚本/样式），由部署方按实际前端定制。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        csp = getattr(settings, 'CONTENT_SECURITY_POLICY', '')
        if csp and not response.has_header('Content-Security-Policy'):
            response['Content-Security-Policy'] = csp
        # 额外加固头（Django 默认已含 X-Frame-Options/X-Content-Type-Options，此处补充）
        if not response.has_header('X-Content-Type-Options'):
            response['X-Content-Type-Options'] = 'nosniff'
        if not response.has_header('Referrer-Policy'):
            response['Referrer-Policy'] = 'same-origin'
        return response


class AuditLogMiddleware:
    """
    操作审计中间件

    在业务执行前登记访问，在响应返回时记录结果。正文与查询参数不入审计。
    排除认证、健康检查、静态资源等路径。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from django.db import transaction
        from django.urls import Resolver404, resolve
        from monitor.models import AuditLog
        from monitor.request_context import get_request_id

        path = request.path_info
        if (not path.startswith('/api/') or path.startswith(AUDIT_EXEMPT_PREFIXES)
                or request.method not in AUDIT_METHODS | {'GET', 'HEAD'}):
            return self.get_response(request)
        try:
            match = resolve(path)
        except Resolver404:
            return self.get_response(request)
        action = {'GET': 'API_READ', 'HEAD': 'API_READ', 'POST': 'API_CREATE',
                  'PUT': 'API_UPDATE', 'PATCH': 'API_UPDATE', 'DELETE': 'API_DELETE'}[request.method]
        # Store the route template and numeric object keys, never arbitrary URL or request values.
        route = '/' + match.route.lstrip('/')
        target = {k: v for k, v in match.kwargs.items() if type(v) is int}
        context = {'request_id': get_request_id(), 'method': request.method, 'route': route,
                   'target': target, 'user_id': self._actor_id(request)}
        try:
            with transaction.atomic():
                audit = AuditLog.objects.create(
                    config_id=self._extract_db_config_id(path), action_type=action,
                    description=f'{request.method} {route}', sql_command='',
                    risk_level=self._assess_risk(request.method, route), status='executing',
                    execution_context=context)
        except Exception as exc:
            logger.error('审计登记失败，业务请求已拦截 (%s)', type(exc).__name__)
            return JsonResponse({'error': '审计服务暂不可用'}, status=503)

        code = 500
        try:
            response = self.get_response(request)
            code = response.status_code
            response["Cache-Control"] = "private, no-store"
            return response
        finally:
            user_id = getattr(getattr(request, 'user', None), 'pk', None) or context['user_id']
            context.update(user_id=user_id, http_status=code)
            status = 'success' if code < 400 else 'rejected' if code in (401, 403) else 'failed'
            # Structured, body-free stream for a separately administered collector.
            logging.getLogger('monitor.audit.access').info('%s', json.dumps(
                dict(context, audit_id=audit.pk, instance_id=audit.original_config_id,
                     occurred_at=timezone.now().isoformat(), status=status)))
            try:
                with transaction.atomic():
                    AuditLog.objects.filter(pk=audit.pk).update(
                        status=status, executor=str(user_id) if user_id else None,
                        execute_time=timezone.now(), execution_context=context)
            except Exception as exc:
                logger.error('审计结果回写失败 audit_id=%s (%s)', audit.pk, type(exc).__name__)

    @staticmethod
    def _actor_id(request):
        from monitor.auth import TokenManager
        header = request.META.get('HTTP_AUTHORIZATION', '').split(' ', 1)
        if len(header) == 2 and header[0] in ('Bearer', 'Token'):
            identity = TokenManager.validate_token(header[1])
            if identity:
                return identity.get('user_id')
        return getattr(getattr(request, 'user', None), 'pk', None)

    @staticmethod
    def _extract_db_config_id(path):
        """从 URL 路径中提取数据库配置 ID，如 /api/v1/databases/5/ → 5

        注意（V2.6 W1）：这里的 exists() 是**故意不受用户数据范围限制**的。
        审计中间件的职责是记录"这个写请求打在了哪个实例上"，必须先判断该 id
        是否真实存在，才能决定是否关联 AuditLog.config。若套上 visible_to()，
        越权请求的审计记录反而会丢失实例关联 —— 最需要留痕的场景查不到。
        故保留全局存在性判定，并显式标记豁免。
        """
        import re
        m = re.search(r'/databases/(\d+)', path)
        if m:
            from monitor.models import DatabaseConfig
            db_id = int(m.group(1))
            if DatabaseConfig.objects.filter(id=db_id).exists():  # scope-check: allow 审计中间件存在性判定(故意全局)
                return db_id
        return None

    @staticmethod
    def _assess_risk(method, path):
        """评估操作风险等级"""
        # DELETE 操作为高风险
        if method == 'DELETE':
            return 'high'
        # 涉及密码或关键配置的操作
        if 'password' in path.lower() or 'rotate' in path.lower():
            return 'high'
        # PUT/PATCH 更新操作为中风险
        if method in ('PUT', 'PATCH'):
            return 'medium'
        # POST 创建操作为低风险
        return 'low'


class ExceptionMiddleware:
    """
    统一异常处理中间件

    只处理未被视图内部 try/except 捕获的异常。
    视图层仍可按需捕获特定异常做精细处理，
    此中间件作为最后兜底，确保所有响应格式一致。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception) -> JsonResponse:
        """
        Django 在视图抛出异常时调用此方法。
        返回 JsonResponse 则表示"已处理"，不再向上传播。
        返回 None 则继续交给 Django 默认错误处理。
        """
        # ── 1. 自定义异常 ─────────────────────────────
        if isinstance(exception, DBMonitorError):
            body = exception.to_dict()
            status = body.pop('status', 500)
            logger.warning(
                "[%s] %s detail=%s path=%s",
                exception.__class__.__name__,
                exception.message,
                exception.detail,
                request.path,
            )
            return JsonResponse(body, status=status)

        # ── 2. Django 内置异常 ─────────────────────────
        from django.core.exceptions import PermissionDenied
        from django.http import Http404

        if isinstance(exception, Http404):
            return JsonResponse(
                {'error': 'NotFound', 'message': '资源不存在'},
                status=404,
            )

        if isinstance(exception, PermissionDenied):
            return JsonResponse(
                {'error': 'PermissionDenied', 'message': '权限不足'},
                status=403,
            )

        # ── 3. db_connector.DbConnectionError 映射 ─────
        if exception.__class__.__name__ == 'DbConnectionError':
            return JsonResponse(
                {'error': 'ConnectionFailedError', 'message': str(exception)},
                status=503,
            )

        # ── 4. 未预期异常 ─────────────────────────────
        logger.error(
            "Unhandled exception on %s %s:\n%s",
            request.method,
            request.path,
            traceback.format_exc(),
        )

        # 生产环境不暴露内部错误细节
        message = (
            str(exception)
            if settings.DEBUG
            else '服务器内部错误，请稍后重试'
        )
        return JsonResponse(
            {'error': 'InternalServerError', 'message': message},
            status=500,
        )
