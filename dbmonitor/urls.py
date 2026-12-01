from django.contrib import admin
from django.urls import path, re_path
from django.conf import settings
from django.views.static import serve
import os

from monitor.views_enhanced import (
    api_latest_metrics, api_baseline,
    api_intelligent_baseline, api_anomaly_detection, api_baseline_trend,
    api_rca,
    approve_operation, reject_operation,
    get_audit_detail, execute_operation, health_check, db_toggle_active,
)
from monitor.api_views import (
    HealthCheckView, LoginView, LogoutView, DatabaseListView,
    DatabaseTestConnectionView, DatabaseConfigDetailView,
    DatabaseStatusView, DatabaseMetricsView,
    DatabaseBaselineView, DatabasePredictionView, DatabaseHealthView,
    DatabaseAlertsView, AlertListView, AlertAcknowledgeView,
    AuditLogListView, AuditLogApproveView, AuditLogRejectView,
    AuditLogExecuteView, AuditLogExecuteDryRunView, UserListView,
    UserDetailView, UserPasswordView, CurrentUserView,
    AlertAvailableMetricsView, AlertDeleteView, AlertBatchDeleteView,
    AlertTemplateGroupListView, AlertTemplateGroupDetailView,
    AlertTemplateRuleListView, AlertTemplateRuleDetailView,
    AlertTemplateRuleBatchToggleView,
    DBCollectTemplateListView, DBCollectTemplateDetailView,
    DatabaseAlertOverrideListView, DatabaseAlertOverrideDetailView,
    DatabaseTemplateAssignmentView,
    DatabaseSlowQueriesView, DatabaseSlowQueryAnalysisView,
    DatabaseSQLTextSearchView,
    # Dashboard & 补充 API
    DashboardStatsView, DashboardChartsView,
    DashboardHealthTrendView, DashboardAlertTrendView,
    AlertStatisticsView, DatabasePerformanceHubView,
    DatabaseMetricsHistoryView,
    # Phase 4 API
    SilenceWindowListView, SilenceWindowDetailView,
    NotificationRuleListView, NotificationRuleDetailView,
    AlertNotificationLogView,
    BusinessSystemListView, BusinessSystemDetailView,
    DatabaseTopologyView, DatabaseImpactView,
    ReportListView, ReportDownloadView, ReportPreviewView,
    # Phase 5 API
    TicketCreateView, CapacityOverviewView, CapacityPredictNowView,
    TopologyOverviewView, ReportGenerateView, NotificationTestView,
    # RBAC v2.0 API
    RoleListView, RoleDetailView,
)
from monitor.api_views_phase5 import (
    # Phase 5: 告警 RCA 2.0
    AlertRCADetailView, AlertRCAQuickView,
    # Phase 5: 智能巡检
    InspectionRunListView, InspectionRunTriggerView, InspectionRunDetailView,
    InspectionItemListView, InspectionIssuePatternListView,
    # Phase 5: 告警案例库 + 统计
    AlertCaseListView, AlertCaseSearchView, Phase5StatsView,
)
from monitor.api_views_work_queue import CollectionHealthView, OperationsQueueView
from monitor.api_views_incident_context import IncidentContextView, IncidentHandoffView, IncidentLinkTicketView
from monitor.api_views_incident import (
    IncidentListView, IncidentDetailView, IncidentTimelineView,
    IncidentAckView, IncidentCloseView, IncidentRediagnoseView, EventListView,
    IncidentExecuteView, PlaybookRunDetailView, PlaybookRunApproveView,
    PlaybookRunRollbackView, PlaybookListView, SlaReportView, OnCallView,
)
from monitor.api_views_perf import (
    AasView, TopActivityView, AshFacetsView, SessionsLiveView, BlockingTreeView,
    RunningSqlView, SqlDetailView, SqlPlanDetailView, SqlExplainView, SqlExplainAnalyzeView,
    CompareView, SessionKillView, SqlRegressionView, SqlPeriodicView,
)
from monitor.sse_views import SSEView
from monitor.api_views_phase8 import (
    # Phase 8: AI 智能化与多大模型路由
    RcaFeedbackView, PlanFeedbackView, InvestigateView, AgentTraceListView,
    ChangeCreateView, ChangeListView, AiOpsStatsView, LlmCallListView,
    RuleStatListView, AutonomyView, CausalGraphView, LlmTestConnectionView,
    LlmConfigView, LlmCredentialsView, LlmCredentialDetailView, LlmCredentialPingView,
    LlmRoutesView, CopilotChatView, QuickAssessmentView,
)
from monitor.observability import prometheus_metrics_view
from monitor.regional_collection import regional_samples
from monitor.healthcheck import LivenessView, PlatformHealthCheckView, ReadinessView
from monitor.api_views_system import (
    SystemHealthView, SystemComponentsView, SystemDegradationsView,
)
from monitor.api_views_v2 import (
    RealtimeActiveIncidentsView, WarRoomContextView, BlockingGraphView,
    PlaybookDryRunView, PlaybookExecuteView,
)
from monitor.api_views_v3 import (
    OamBenchReportView, OamBenchRunView, OamCaseListView, OamCaseSnapshotView,
    OamDiagnoseView, OamKbDocumentsView, OamKbRebuildView, OamKbStalenessView,
    OamToolsView, OamTrajectoryAuditView, OamTrajectoryView,
)

FRONTEND_DIST = os.path.join(settings.BASE_DIR, 'frontend', 'dist')

def frontend_index(request, path=''):
    """Serve React frontend index.html"""
    from django.http import FileResponse, JsonResponse
    # BUG-018: 未匹配的 /api/ 路径应返回 404 JSON，而非 SPA HTML，
    # 否则会误导 API 消费方（把不存在的接口当成 200 成功）。
    if request.path.startswith('/api/'):
        return JsonResponse(
            {'error': 'Not found', 'message': f'API 端点不存在: {request.path}'},
            status=404
        )
    index_path = os.path.join(FRONTEND_DIST, 'index.html')
    if os.path.exists(index_path):
        return FileResponse(open(index_path, 'rb'), content_type='text/html')
    from django.http import HttpResponse
    return HttpResponse('Frontend not built. Run: cd frontend && npm run build', status=503)

def serve_frontend_assets(request, path):
    """Serve frontend static assets"""
    from django.http import FileResponse, HttpResponseNotFound
    file_path = os.path.join(FRONTEND_DIST, 'assets', path)
    if os.path.exists(file_path):
        return FileResponse(open(file_path, 'rb'))
    return HttpResponseNotFound('Not found')

urlpatterns = [
    path('livez', LivenessView.as_view(), name='liveness'),
    path('readyz', ReadinessView.as_view(), name='readiness'),
    # Admin
    path('admin/', admin.site.urls),

    # ========== REST API v1 ==========
    path('api/v1/health/', HealthCheckView.as_view()),
    path('api/v1/regional-collection/samples/', regional_samples),
    path('api/v1/auth/login/', LoginView.as_view()),
    path('api/v1/auth/logout/', LogoutView.as_view()),
    path('api/v1/databases/', DatabaseListView.as_view()),
    path('api/v1/databases/test-connection/', DatabaseTestConnectionView.as_view()),
    path('api/v1/databases/<int:config_id>/', DatabaseConfigDetailView.as_view()),
    path('api/v1/databases/<int:config_id>/status/', DatabaseStatusView.as_view()),
    path('api/v1/databases/<int:config_id>/metrics/', DatabaseMetricsView.as_view()),
    path('api/v1/databases/<int:config_id>/baseline/', DatabaseBaselineView.as_view()),
    path('api/v1/databases/<int:config_id>/prediction/', DatabasePredictionView.as_view()),
    path('api/v1/databases/<int:config_id>/health/', DatabaseHealthView.as_view()),
    path('api/v1/databases/<int:config_id>/alerts/', DatabaseAlertsView.as_view()),
    path('api/v1/databases/<int:config_id>/slow-queries/', DatabaseSlowQueriesView.as_view()),
    path('api/v1/databases/<int:config_id>/slow-queries/analysis/', DatabaseSlowQueryAnalysisView.as_view()),
    path('api/v1/databases/<int:config_id>/slow-queries/search/', DatabaseSQLTextSearchView.as_view()),
    path('api/v1/databases/<int:config_id>/performance-hub/', DatabasePerformanceHubView.as_view()),
    path('api/v1/databases/<int:config_id>/metrics/history/', DatabaseMetricsHistoryView.as_view()),
    path('api/v1/alerts/', AlertListView.as_view()),
    path('api/v1/alerts/statistics/', AlertStatisticsView.as_view()),
    path('api/v1/alerts/batch-delete/', AlertBatchDeleteView.as_view()),
    path('api/v1/alerts/<int:alert_id>/acknowledge/', AlertAcknowledgeView.as_view()),
    path('api/v1/alerts/<int:alert_id>/', AlertDeleteView.as_view()),
    path('api/v1/auditlogs/', AuditLogListView.as_view()),
    path('api/v1/auditlogs/<int:audit_id>/approve/', AuditLogApproveView.as_view()),
    path('api/v1/auditlogs/<int:audit_id>/reject/', AuditLogRejectView.as_view()),
    path('api/v1/auditlogs/<int:audit_id>/execute/', AuditLogExecuteView.as_view()),
    path('api/v1/auditlogs/<int:audit_id>/dry-run/', AuditLogExecuteDryRunView.as_view()),
    path('api/v1/users/', UserListView.as_view()),
    path('api/v1/users/me/', CurrentUserView.as_view()),
    path('api/v1/users/<int:user_id>/', UserDetailView.as_view()),
    path('api/v1/users/<int:user_id>/password/', UserPasswordView.as_view()),

    # Alert rule templates (multi-template Phase 3)
    path('api/v1/alert-rules/available-metrics/', AlertAvailableMetricsView.as_view()),

    # 告警模板组 CRUD
    path('api/v1/alert-templates/', AlertTemplateGroupListView.as_view()),
    path('api/v1/alert-templates/<int:template_id>/', AlertTemplateGroupDetailView.as_view()),
    path('api/v1/alert-templates/<int:template_id>/clone/', AlertTemplateGroupDetailView.as_view()),

    # 采集与连接配置模板 CRUD (一体化模板中心)
    path('api/v1/collect-templates/', DBCollectTemplateListView.as_view()),
    path('api/v1/collect-templates/<int:tpl_id>/', DBCollectTemplateDetailView.as_view()),
    path('api/v1/collect-templates/<int:tpl_id>/clone/', DBCollectTemplateDetailView.as_view()),

    # 模板组内规则管理
    path('api/v1/alert-templates/<int:template_id>/rules/', AlertTemplateRuleListView.as_view()),
    path('api/v1/alert-templates/<int:template_id>/rules/<int:rule_id>/', AlertTemplateRuleDetailView.as_view()),
    path('api/v1/alert-templates/<int:template_id>/rules/batch-toggle/', AlertTemplateRuleBatchToggleView.as_view()),

    # 数据库模板分配
    path('api/v1/databases/<int:config_id>/assigned-template/', DatabaseTemplateAssignmentView.as_view()),
    path('api/v1/databases/<int:config_id>/assign-template/', DatabaseTemplateAssignmentView.as_view()),

    # Per-database alert overrides
    path('api/v1/databases/<int:config_id>/alert-overrides/', DatabaseAlertOverrideListView.as_view()),
    path('api/v1/databases/<int:config_id>/alert-overrides/<str:metric_key>/', DatabaseAlertOverrideDetailView.as_view()),

    # Legacy API（向后兼容，新功能请在 api_views.py 中用 CBV 实现）
    path('api/metrics/<int:config_id>/', api_latest_metrics),
    path('api/baseline/<int:config_id>/', api_baseline),
    path('api/intelligent-baseline/<int:config_id>/', api_intelligent_baseline),
    path('api/anomaly-detection/<int:config_id>/', api_anomaly_detection),
    path('api/baseline-trend/<int:config_id>/', api_baseline_trend),
    path('api/rca/<int:config_id>/', api_rca),
    path('api/health/', health_check),

    # 自愈审批 JSON API
    path('api/v1/remediation/<int:audit_id>/approve/', approve_operation),
    path('api/v1/remediation/<int:audit_id>/reject/', reject_operation),
    path('api/v1/remediation/<int:audit_id>/detail/', get_audit_detail),
    path('api/v1/remediation/<int:audit_id>/execute/', execute_operation),

    # 数据库启停切换
    path('api/v1/databases/<int:config_id>/toggle-active/', db_toggle_active),

    # ========== Dashboard API ==========
    path('api/v1/dashboard/stats/', DashboardStatsView.as_view()),
    path('api/v1/dashboard/charts/', DashboardChartsView.as_view()),
    path('api/v1/dashboard/health-trend/', DashboardHealthTrendView.as_view()),
    path('api/v1/dashboard/alert-trend/', DashboardAlertTrendView.as_view()),

    # ========== SSE 实时推送 ==========
    path('api/v1/events/', SSEView.as_view()),

    # ========== Phase 4: 告警通知增强 ==========
    path('api/v1/silence-windows/', SilenceWindowListView.as_view()),
    path('api/v1/silence-windows/<int:pk>/', SilenceWindowDetailView.as_view()),
    path('api/v1/notification-rules/', NotificationRuleListView.as_view()),
    path('api/v1/notification-rules/<int:pk>/', NotificationRuleDetailView.as_view()),
    path('api/v1/alerts/<int:alert_id>/notifications/', AlertNotificationLogView.as_view()),
    path('api/v1/alert-notifications/', AlertNotificationLogView.as_view()),

    # ========== Phase 4: 业务系统 ==========
    path('api/v1/business-systems/', BusinessSystemListView.as_view()),
    path('api/v1/business-systems/<int:pk>/', BusinessSystemDetailView.as_view()),

    # ========== W4: 系统自监控 ==========
    path('api/v1/system/health', SystemHealthView.as_view()),
    path('api/v1/system/components', SystemComponentsView.as_view()),
    path('api/v1/system/degradations', SystemDegradationsView.as_view()),

    # ========== Phase 4: 数据库拓扑与影响分析 ==========
    path('api/v1/databases/<int:config_id>/topology/', DatabaseTopologyView.as_view()),
    path('api/v1/databases/<int:config_id>/impact/', DatabaseImpactView.as_view()),

    # ========== Phase 4: 报表 ==========
    path('api/v1/reports/', ReportListView.as_view()),
    path('api/v1/reports/<int:pk>/preview/', ReportPreviewView.as_view()),
    path('api/v1/reports/<int:pk>/download/', ReportDownloadView.as_view()),
    path('api/v1/reports/generate/', ReportGenerateView.as_view()),

    # ========== Phase 5: 工单创建 ==========
    path('api/v1/tickets/', TicketCreateView.as_view()),

    # ========== Phase 5: 容量预测增强 ==========
    path('api/v1/capacity/overview/', CapacityOverviewView.as_view()),
    path('api/v1/databases/<int:config_id>/predict-now/', CapacityPredictNowView.as_view()),

    # ========== Phase 5: 拓扑总览 ==========
    path('api/v1/topology/overview/', TopologyOverviewView.as_view()),

    # ========== Phase 5: 通知测试 ==========
    path('api/v1/notification-rules/test/', NotificationTestView.as_view()),

    # ========== RBAC v2.0: 角色管理 ==========
    path('api/v1/roles/', RoleListView.as_view()),
    path('api/v1/roles/<int:role_id>/', RoleDetailView.as_view()),

    # ========== Phase 5: 告警 RCA 2.0 ==========
    path('api/v1/alerts/<int:alert_id>/rca/', AlertRCADetailView.as_view()),
    path('api/v1/alerts/quick-rca/', AlertRCAQuickView.as_view()),

    # ========== Phase 5: 智能巡检 ==========
    # 注意: /runs/trigger/ 必须在 /runs/<run_id>/ 之前，否则 trigger 会被当作 run_id
    path('api/v1/inspection/runs/', InspectionRunListView.as_view()),
    path('api/v1/inspection/runs/trigger/', InspectionRunTriggerView.as_view()),
    path('api/v1/inspection/runs/<str:run_id>/', InspectionRunDetailView.as_view()),
    path('api/v1/inspection/items/', InspectionItemListView.as_view()),
    path('api/v1/inspection/patterns/', InspectionIssuePatternListView.as_view()),

    # ========== Phase 5: 告警案例库 + 统计 ==========
    path('api/v1/alert-cases/', AlertCaseListView.as_view()),
    path('api/v1/alert-cases/search/', AlertCaseSearchView.as_view()),
    path('api/v1/phase5/stats/', Phase5StatsView.as_view()),

    # ========== Phase 6A: 事故/事件 ==========
    # Phase 7B: 性能中心 (phase7/20)
    path('api/v1/databases/<int:config_id>/perf/aas/', AasView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/top-activity/', TopActivityView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/ash-facets/', AshFacetsView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/sessions/', SessionsLiveView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/blocking-tree/', BlockingTreeView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/running-sql/', RunningSqlView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/sql/<str:digest>/', SqlDetailView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/sql/<str:digest>/plan/<str:plan_hash>/', SqlPlanDetailView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/sql/<str:digest>/explain/', SqlExplainView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/sql/<str:digest>/explain-analyze/', SqlExplainAnalyzeView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/compare/', CompareView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/sql-regression/', SqlRegressionView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/sql-periodic/', SqlPeriodicView.as_view()),
    path('api/v1/databases/<int:config_id>/perf/sessions/<str:session_id>/kill/', SessionKillView.as_view()),

    path('api/v1/databases/<int:config_id>/collection-health/', CollectionHealthView.as_view()),
    path('api/v1/work-queue/', OperationsQueueView.as_view()),
    path('api/v1/incidents/', IncidentListView.as_view()),
    path('api/v1/incidents/<str:incident_id>/', IncidentDetailView.as_view()),
    path('api/v1/incidents/<str:incident_id>/context/', IncidentContextView.as_view()),
    path('api/v1/incidents/<str:incident_id>/handoff/', IncidentHandoffView.as_view()),
    path('api/v1/incidents/<str:incident_id>/tickets/', IncidentLinkTicketView.as_view()),
    path('api/v1/incidents/<str:incident_id>/timeline/', IncidentTimelineView.as_view()),
    path('api/v1/incidents/<str:incident_id>/ack/', IncidentAckView.as_view()),
    path('api/v1/incidents/<str:incident_id>/close/', IncidentCloseView.as_view()),
    path('api/v1/incidents/<str:incident_id>/rediagnose/', IncidentRediagnoseView.as_view()),
    path('api/v1/incidents/<str:incident_id>/execute/', IncidentExecuteView.as_view()),
    path('api/v1/events/', EventListView.as_view()),

    # ========== Phase 6C: Playbook 执行 ==========
    path('api/v1/playbooks/', PlaybookListView.as_view()),
    path('api/v1/playbook-runs/<str:run_id>/', PlaybookRunDetailView.as_view()),
    path('api/v1/playbook-runs/<str:run_id>/approve/', PlaybookRunApproveView.as_view()),
    path('api/v1/playbook-runs/<str:run_id>/rollback/', PlaybookRunRollbackView.as_view()),
    path('api/v1/sla/report/', SlaReportView.as_view()),
    path('api/v1/oncall/', OnCallView.as_view()),

    # ========== Phase 8: AI 智能化 ==========
    path('api/v1/incidents/<str:incident_id>/rca-feedback/', RcaFeedbackView.as_view()),
    path('api/v1/incidents/<str:incident_id>/plan-feedback/', PlanFeedbackView.as_view()),
    path('api/v1/incidents/<str:incident_id>/investigate/', InvestigateView.as_view()),
    path('api/v1/incidents/<str:incident_id>/agent-trace/', AgentTraceListView.as_view()),
    path('api/v1/changes/', ChangeCreateView.as_view()),
    path('api/v1/databases/<int:config_id>/changes/', ChangeListView.as_view()),
    path('api/v1/ai-ops/stats/', AiOpsStatsView.as_view()),
    path('api/v1/ai-ops/llm-calls/', LlmCallListView.as_view()),
    path('api/v1/ai-ops/rule-stats/', RuleStatListView.as_view()),
    path('api/v1/databases/<int:config_id>/autonomy/', AutonomyView.as_view()),
    path('api/v1/databases/<int:config_id>/causal-graph/', CausalGraphView.as_view()),
    path('api/v1/databases/<int:config_id>/quick-assessment/', QuickAssessmentView.as_view()),
    path('api/v1/llm/config/', LlmConfigView.as_view()),
    path('api/v1/llm/credentials/', LlmCredentialsView.as_view()),
    path('api/v1/llm/credentials/<int:cred_id>/', LlmCredentialDetailView.as_view()),
    path('api/v1/llm/credentials/<int:cred_id>/ping/', LlmCredentialPingView.as_view()),
    path('api/v1/llm/routes/', LlmRoutesView.as_view()),
    path('api/v1/llm/test-connection/', LlmTestConnectionView.as_view()),
    path('api/v1/copilot/chat/', CopilotChatView.as_view()),

    # ========== REST API v2.0 (1-5-15 智能运维中枢) ==========
    path('api/v2/incidents/realtime-active/', RealtimeActiveIncidentsView.as_view()),
    path('api/v2/incidents/<str:incident_id>/warroom-context/', WarRoomContextView.as_view()),
    path('api/v2/databases/<int:config_id>/blocking-graph/', BlockingGraphView.as_view()),
    path('api/v2/playbooks/execute-dryrun/', PlaybookDryRunView.as_view()),
    path('api/v2/playbooks/execute-safely/', PlaybookExecuteView.as_view()),

    # ========== REST API v3.0 OAM（V3.0_DBAGENT_REDESIGN.md §6）==========
    # 注意：必须放在下面的 SPA 兜底 re_path 之前，且 API 路由不写 name=（与 v1/v2 一致）。
    path('api/v3/oam/diagnose/', OamDiagnoseView.as_view()),
    path('api/v3/oam/trajectories/<str:traj_id>/', OamTrajectoryView.as_view()),
    path('api/v3/oam/trajectories/<str:traj_id>/audit/', OamTrajectoryAuditView.as_view()),
    path('api/v3/oam/cases/', OamCaseListView.as_view()),
    path('api/v3/oam/cases/<str:case_id>/snapshot/', OamCaseSnapshotView.as_view()),
    path('api/v3/oam/bench/run/', OamBenchRunView.as_view()),
    path('api/v3/oam/bench/report/<str:run_id>/', OamBenchReportView.as_view()),
    path('api/v3/oam/kb/staleness/', OamKbStalenessView.as_view()),
    path('api/v3/oam/kb/documents/', OamKbDocumentsView.as_view()),
    path('api/v3/oam/kb/rebuild/', OamKbRebuildView.as_view()),
    path('api/v3/oam/tools/', OamToolsView.as_view()),

    # ========== Observability ==========
    path('metrics', prometheus_metrics_view, name='prometheus-metrics'),
    path('metrics/', prometheus_metrics_view, name='prometheus-metrics-slash'),

    # ========== 自监控健康检查（供 Docker/K8s 探活） ==========
    path('healthcheck/', PlatformHealthCheckView.as_view(), name='platform-healthcheck'),
    path('healthcheck', PlatformHealthCheckView.as_view(), name='platform-healthcheck-no-slash'),
]

# Frontend routes - serve React app
if os.path.exists(FRONTEND_DIST):
    # Assets files
    urlpatterns += [
        re_path(r'^assets/(?P<path>.*)$', serve_frontend_assets),
    ]
    # Frontend routes - serve React app (使用 re_path 匹配所有路径，包括 /databases, /alerts 等)
    urlpatterns += [
        path('login/', frontend_index),
        re_path(r'^(?P<path>.*)$', frontend_index),
    ]
