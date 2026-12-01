import axios from 'axios'
import { safeReturnTo } from '../utils/experience'

const MAX_RETRIES = 2
const RETRY_DELAY_MS = 1000

// v1/v2 共用同一套认证、超时、重试与错误归一化策略。
const createApiClient = (baseURL) => {
  const client = axios.create({
    baseURL,
    timeout: 30000,
    headers: {
      'Content-Type': 'application/json',
    },
  })

  // 请求拦截器 - 添加 Token
  client.interceptors.request.use(
  (config) => {
    const token = localStorage.getItem('auth_token')
    if (token) {
      config.headers.Authorization = `Bearer ${token}`
    }
    // 标记是否可重试（默认允许 GET 请求重试）
    config.__retryCount = config.__retryCount || 0
    return config
  },
  (error) => {
    return Promise.reject(error)
  }
)

  // 响应拦截器 - 统一错误处理 + 自动重试
  client.interceptors.response.use(
  (response) => {
    return response.data
  },
  async (error) => {
    const config = error.config

    // 401 未授权：清除 Token 并跳转登录
    if (error.response?.status === 401) {
      // An old in-flight request must not invalidate a newly established session.
      const currentToken = localStorage.getItem('auth_token')
      const sentAuthorization = config?.headers?.Authorization
      const staleSession = currentToken && sentAuthorization && sentAuthorization !== `Bearer ${currentToken}`
      if (!staleSession) {
        localStorage.removeItem('auth_token')
        localStorage.removeItem('user')
      }
      // 避免在登录页重复跳转
      if (!staleSession && !window.location.pathname.includes('/login')) {
        window.location.href = '/login?returnTo=' + encodeURIComponent(safeReturnTo(window.location.pathname + window.location.search + window.location.hash))
      }
      const err = new Error(error.response?.data?.error || '登录已失效，请重新登录')
      err.response = error.response
      err.status = 401
      err.requestId = error.response?.headers?.['x-request-id']
      return Promise.reject(err)
    }
    if (axios.isCancel(error) || config?.signal?.aborted) return Promise.reject(error)

    // 5xx 服务端错误：对幂等请求自动重试
    // BUG-116: 上一版第 52 行用 `!config` 做了短路保护，第 53 行却无条件解引用
    // config.method —— error.config 为 undefined 时（请求拦截器抛错、请求被取消）
    // 这里抛 TypeError，整个 Promise 以 TypeError 拒绝，页面显示
    // "Cannot read properties of undefined (reading 'method')"，真实错误原因彻底丢失。
    // 同时变量名 isRetryable 的语义与实际含义相反，一并更正。
    const cfg = error.config
    const retriesExhausted = !cfg || (cfg.__retryCount || 0) >= MAX_RETRIES
    const isIdempotent = !!cfg && (!cfg.method || String(cfg.method).toLowerCase() === 'get')
    const isServerError = error.response?.status >= 500
    const isNetworkError = !error.response

    if (!retriesExhausted && isIdempotent && (isServerError || isNetworkError)) {
      cfg.__retryCount = (cfg.__retryCount || 0) + 1
      // 指数退避延迟
      const delay = RETRY_DELAY_MS * Math.pow(2, cfg.__retryCount - 1)
      await new Promise(resolve => setTimeout(resolve, delay))
      if (cfg.signal?.aborted) return Promise.reject(error)
      return client(cfg)
    }

    // BUG-117: 后端有两套错误契约 —— api_views.py 返回 {error: "..."}，
    // 而性能中心 api_views_perf.py 返回 {code: "TSDB_DOWN", message: "时序库不可用"}。
    // 旧代码只读 data.error，于是性能中心所有失败都退化成
    // "Request failed with status code 502"，后端准备好的可操作提示全被丢弃。
    const data = error.response?.data
    const message =
      data?.error ||
      data?.message ||
      data?.detail ||
      error.message ||
      '请求失败'
    const err = new Error(message)
    err.code = data?.code || error.response?.status
    err.status = error.response?.status
    err.payload = data
    err.requestId = error.response?.headers?.['x-request-id']
    return Promise.reject(err)
    }
  )

  return client
}

const api = createApiClient('/api/v1')
const v2Api = createApiClient('/api/v2')

// ==========================================
// 认证 API
// ==========================================

export const authAPI = {
  login: (username, password) => 
    api.post('/auth/login/', { username, password }),
  logout: () => 
    api.post('/auth/logout/'),
  getCurrentUser: () => 
    api.get('/users/me/'),
}

// ==========================================
// 健康检查 API
// ==========================================

export const healthAPI = {
  check: () => api.get('/health/'),
}

// ==========================================
// 数据库配置 API
// ==========================================

export const databaseAPI = {
  // 获取数据库列表
  list: (params) => api.get('/databases/', { params }),
  
  // 创建数据库配置
  create: (data) => api.post('/databases/', data),
  
  // 测试数据库连接（不保存）
  testConnection: (data) => api.post('/databases/test-connection/', data),
  
  // 获取数据库详情
  getDetail: (id) => api.get(`/databases/${id}/`),
  
  // 更新数据库配置
  update: (id, data) => api.put(`/databases/${id}/`, data),
  
  // 删除数据库配置
  delete: (id) => api.delete(`/databases/${id}/`),
  
  // 获取数据库状态
  getStatus: (id) => api.get(`/databases/${id}/status/`),
  collectionHealth: (id, signal) => api.get(`/databases/${id}/collection-health/`, { signal }),
  
  // 获取数据库指标
  getMetrics: (id, params = {}) =>
    api.get(`/databases/${id}/metrics/`, { params }),

  // 获取历史指标（支持自定义时间范围 start_time / end_time）
  getMetricsHistory: (id, params = {}) =>
    api.get(`/databases/${id}/metrics/history/`, { params }),

  // 获取基线
  getBaseline: (id) => api.get(`/databases/${id}/baseline/`),
  
  // 获取预测
  getPrediction: (id) => api.get(`/databases/${id}/prediction/`),
  
  // 获取健康评分
  getHealth: (id) => api.get(`/databases/${id}/health/`),
  
  // 获取统计信息
  getStats: () => api.get('/databases/stats/'),

  // 获取 Performance Hub 聚合数据（EMCC 风格）
  getPerformanceHub: (id, params = {}) =>
    api.get(`/databases/${id}/performance-hub/`, { params }),
}

// ==========================================
// 告警 API
// ==========================================

export const alertAPI = {
  // 获取告警列表
  list: (params = {}) => api.get('/alerts/', { params }),
  
  // 获取告警统计
  getStatistics: () => api.get('/alerts/statistics/'),
  
  // 确认告警（移入已确认列表，继续抑制重复触发）
  acknowledge: (id) => api.post(`/alerts/${id}/acknowledge/`),

  // 彻底删除告警（删除后该指标可重新触发告警）
  delete: (id) => api.delete(`/alerts/${id}/`),

  // 批量删除告警（管理员能力，权限 alerts.delete）
  batchDelete: (ids) => api.post('/alerts/batch-delete/', { ids }),

  // 获取数据库关联告警
  getByDatabase: (dbId) => api.get(`/databases/${dbId}/alerts/`),
}

// ==========================================
// 运维工单 API
// ==========================================

export const auditLogAPI = {
  // 获取工单列表
  list: (params = {}) => api.get('/auditlogs/', { params }),
  
  // 审批工单
  approve: (id) => api.post(`/auditlogs/${id}/approve/`),
  
  // 拒绝工单
  reject: (id, reason) => api.post(`/auditlogs/${id}/reject/`, { reason }),
  
  // 执行工单
  execute: (id) => api.post(`/auditlogs/${id}/execute/`),
  
  // 预执行（验证SQL语法）
  dryRun: (id) => api.post(`/auditlogs/${id}/dry-run/`),
}

// ==========================================
// 工单创建 API (Phase 5)
// ==========================================

export const ticketAPI = {
  create: (data) => api.post('/tickets/', data),
}

// ==========================================
// 用户管理 API
// ==========================================

export const userAPI = {
  // 获取用户列表
  list: () => api.get('/users/'),

  // 创建用户
  create: (data) => api.post('/users/', data),
  
  // 获取用户详情
  getDetail: (id) => api.get(`/users/${id}/`),
  
  // 更新用户
  update: (id, data) => api.put(`/users/${id}/`, data),

  // 删除用户
  delete: (id) => api.delete(`/users/${id}/`),
  
  // 修改密码
  changePassword: (id, password) => 
    api.put(`/users/${id}/password/`, { password }),
  
  // 获取当前用户
  getCurrentUser: () => api.get('/users/me/'),
}

// ==========================================
// 仪表盘 API
// ==========================================

export const dashboardAPI = {
  // 获取仪表盘统计
  getStats: () => api.get('/dashboard/stats/'),
  
  // 获取仪表盘图表数据
  getCharts: (hours = 24) => api.get('/dashboard/charts/', { params: { hours } }),
  
  // 获取健康评分趋势
  getHealthTrend: (days = 7) => 
    api.get('/dashboard/health-trend/', { params: { days } }),
  
  // 获取告警趋势
  getAlertTrend: (days = 7) => 
    api.get('/dashboard/alert-trend/', { params: { days } }),
}

// ==========================================
// 告警规则配置 API
// ==========================================

export const alertRuleAPI = {
  // 获取某数据库类型已采集到的所有可用指标键
  listAvailableMetrics: (db_type) =>
    api.get('/alert-rules/available-metrics/', { params: { db_type } }),

  // 获取模板列表（可按 db_type 过滤）
  listTemplates: (db_type) =>
    api.get('/alert-templates/', { params: db_type ? { db_type } : {} }),

  // 创建模板
  createTemplate: (data) => api.post('/alert-templates/', data),

  // 更新模板
  updateTemplate: (id, data) => api.put(`/alert-templates/${id}/`, data),

  // 删除模板
  deleteTemplate: (id) => api.delete(`/alert-templates/${id}/`),

  // 获取某数据库的覆盖配置（含模板基准值）
  listOverrides: (dbId) => api.get(`/databases/${dbId}/alert-overrides/`),

  // 保存（新建或更新）某数据库某指标的覆盖配置
  saveOverride: (dbId, data) => api.post(`/databases/${dbId}/alert-overrides/`, data),

  // 删除覆盖配置（恢复使用模板默认值）
  deleteOverride: (dbId, metricKey) =>
    api.delete(`/databases/${dbId}/alert-overrides/${metricKey}/`),
}

// ==========================================
// 告警模板管理 API（Phase 3: 多模板模式）
// ==========================================

export const alertTemplateAPI = {
  // 列出所有模板（可按 db_type 过滤，或全局）
  list: (params = {}) =>
    api.get('/alert-templates/', { params }),

  // 获取单个模板详情（含内嵌规则）
  getDetail: (id) =>
    api.get(`/alert-templates/${id}/`),

  // 创建模板
  create: (data) =>
    api.post('/alert-templates/', data),

  // 更新模板元信息
  update: (id, data) =>
    api.put(`/alert-templates/${id}/`, data),

  // 删除模板
  delete: (id) =>
    api.delete(`/alert-templates/${id}/`),

  // 克隆模板
  clone: (id, data) =>
    api.post(`/alert-templates/${id}/clone/`, data),

  // 获取模板内的规则列表
  listRules: (templateId) =>
    api.get(`/alert-templates/${templateId}/rules/`),

  // 添加规则到模板
  addRule: (templateId, data) =>
    api.post(`/alert-templates/${templateId}/rules/`, data),

  // 更新规则
  updateRule: (templateId, ruleId, data) =>
    api.put(`/alert-templates/${templateId}/rules/${ruleId}/`, data),

  // 删除规则
  deleteRule: (templateId, ruleId) =>
    api.delete(`/alert-templates/${templateId}/rules/${ruleId}/`),

  // 批量启用/禁用规则
  batchToggleRules: (templateId, ruleIds, enabled) =>
    api.post(`/alert-templates/${templateId}/rules/batch-toggle/`, { rule_ids: ruleIds, enabled }),

  // 为数据库分配模板
  assignTemplate: (dbId, templateId) =>
    api.post(`/databases/${dbId}/assign-template/`, { template_id: templateId }),

  // 获取数据库当前使用的模板
  getAssignedTemplate: (dbId) =>
    api.get(`/databases/${dbId}/assigned-template/`),
}

// ==========================================
// 采集与连接配置模板 API (一体化模板中心)
// ==========================================

export const collectTemplateAPI = {
  // 列出所有采集模板 (可按 db_type 过滤)
  list: (params = {}) =>
    api.get('/collect-templates/', { params }),

  // 获取单个采集模板详情
  getDetail: (id) =>
    api.get(`/collect-templates/${id}/`),

  // 创建自定义采集模板
  create: (data) =>
    api.post('/collect-templates/', data),

  // 更新采集模板
  update: (id, data) =>
    api.put(`/collect-templates/${id}/`, data),

  // 删除采集模板
  delete: (id) =>
    api.delete(`/collect-templates/${id}/`),

  // 克隆采集模板
  clone: (id, data) =>
    api.post(`/collect-templates/${id}/clone/`, data),
}

// ==========================================
// SQL 监控 API（Phase 5: SQL Monitoring）
// ==========================================

export const sqlMonitoringAPI = {
  // 获取慢查询列表 (GET /api/v1/databases/<dbId>/slow-queries/)
  list: (dbId, params = {}) =>
    api.get(`/databases/${dbId}/slow-queries/`, { params }),

  // 获取慢查询分析 (GET /api/v1/databases/<dbId>/slow-queries/analysis/)
  getAnalysis: (dbId, params = {}) =>
    api.get(`/databases/${dbId}/slow-queries/analysis/`, { params }),

  // SQL 文本搜索 (GET /api/v1/databases/<dbId>/slow-queries/search/)
  search: (dbId, params = {}) =>
    api.get(`/databases/${dbId}/slow-queries/search/`, { params }),
}

// ==========================================
// 便捷函数
// ==========================================

export const setAuthToken = (token) => {
  localStorage.setItem('auth_token', token)
}

export const clearAuthToken = () => {
  localStorage.removeItem('auth_token')
  localStorage.removeItem('user')
}

export const getAuthToken = () => {
  return localStorage.getItem('auth_token')
}

export const setUser = (user) => {
  localStorage.setItem('user', JSON.stringify(user))
}

export const getUser = () => {
  const userStr = localStorage.getItem('user')
  return userStr ? JSON.parse(userStr) : null
}

export const isAuthenticated = () => {
  return !!localStorage.getItem('auth_token')
}

// ==========================================
// 告警静默窗口 API (Phase 4)
// ==========================================

export const silenceWindowAPI = {
  list: (params = {}) => api.get('/silence-windows/', { params }),
  create: (data) => api.post('/silence-windows/', data),
  getDetail: (id) => api.get(`/silence-windows/${id}/`),
  update: (id, data) => api.put(`/silence-windows/${id}/`, data),
  delete: (id) => api.delete(`/silence-windows/${id}/`),
}

// ==========================================
// 通知规则 API (Phase 4)
// ==========================================

export const notificationRuleAPI = {
  list: (params = {}) => api.get('/notification-rules/', { params }),
  create: (data) => api.post('/notification-rules/', data),
  getDetail: (id) => api.get(`/notification-rules/${id}/`),
  update: (id, data) => api.put(`/notification-rules/${id}/`, data),
  delete: (id) => api.delete(`/notification-rules/${id}/`),
  test: (data) => api.post('/notification-rules/test/', data),
}

// ==========================================
// 告警通知日志 API (Phase 4)
// ==========================================

export const alertNotificationAPI = {
  list: (params = {}) => api.get('/alert-notifications/', { params }),
}

// ==========================================
// 业务系统 API (Phase 4)
// ==========================================

export const businessSystemAPI = {
  list: (params = {}) => api.get('/business-systems/', { params }),
  create: (data) => api.post('/business-systems/', data),
  getDetail: (id) => api.get(`/business-systems/${id}/`),
  update: (id, data) => api.put(`/business-systems/${id}/`, data),
  delete: (id) => api.delete(`/business-systems/${id}/`),
}

// ==========================================
// 数据库拓扑 API (Phase 4)
// ==========================================

export const topologyAPI = {
  // 获取数据库拓扑信息
  getTopology: (dbId) => api.get(`/databases/${dbId}/topology/`),
  // 创建/更新拓扑关系
  saveTopology: (dbId, data) => api.post(`/databases/${dbId}/topology/`, data),
  // 影响分析
  getImpact: (dbId) => api.get(`/databases/${dbId}/impact/`),
  // 全局拓扑总览
  getOverview: () => api.get('/topology/overview/'),
}

// ==========================================
// 报表 API (Phase 4)
// ==========================================

export const reportAPI = {
  list: (params = {}) => api.get('/reports/', { params }),
  preview: (id) => api.get(`/reports/${id}/preview/`, { responseType: 'blob' }),
  download: (id) => api.get(`/reports/${id}/download/`, { responseType: 'blob' }),
  generate: (data) => api.post('/reports/generate/', data),
}

// ==========================================
// 容量预测增强 API (Phase 5)
// ==========================================

export const capacityAPI = {
  overview: () => api.get('/capacity/overview/'),
  predictNow: (dbId) => api.post(`/databases/${dbId}/predict-now/`),
}

// ==========================================
// 角色管理 API (RBAC v2.0)
// ==========================================

export const roleAPI = {
  list: () => api.get('/roles/'),
  create: (data) => api.post('/roles/', data),
  getDetail: (id) => api.get(`/roles/${id}/`),
  update: (id, data) => api.put(`/roles/${id}/`, data),
  delete: (id) => api.delete(`/roles/${id}/`),
}

// ==========================================
// 告警 RCA 2.0 API (Phase 5 P0)
// ==========================================

export const alertRcaAPI = {
  // 一站式:上下文 + RCA + 影响 + 方案
  getDetail: (alertId) => api.get(`/alerts/${alertId}/rca/`),
  // 快速 RCA(不查上下文)
  quickRca: (data) => api.post('/alerts/quick-rca/', data),
  // 案例库
  listCases: (params = {}) => api.get('/alert-cases/', { params }),
  searchCases: (data) => api.post('/alert-cases/search/', data),
  // Phase 5 统计
  getStats: () => api.get('/phase5/stats/'),
}

// ==========================================
// 巡检 API (Phase 5 P1)
// ==========================================

export const inspectionAPI = {
  // 巡检执行
  listRuns: (params = {}) => api.get('/inspection/runs/', { params }),
  triggerRun: (data) => api.post('/inspection/runs/trigger/', data),
  getRunDetail: (runId) => api.get(`/inspection/runs/${runId}/`),
  // 巡检项定义
  listItems: (params = {}) => api.get('/inspection/items/', { params }),
  // 问题模式
  listPatterns: (params = {}) => api.get('/inspection/patterns/', { params }),
}

// Phase 6A: 事故中心
export const operationsAPI = {
  queue: (params, signal) => api.get('/work-queue/', { params, signal }),
}

export const incidentAPI = {
  list: (params = {}) => api.get('/incidents/', { params }),
  detail: (id, signal) => api.get(`/incidents/${id}/`, { signal }),
  context: (id, signal) => api.get(`/incidents/${encodeURIComponent(id)}/context/`, { signal }),
  saveHandoff: (id, data) => api.post(`/incidents/${encodeURIComponent(id)}/handoff/`, data),
  linkTicket: (id, ticket_id) => api.post(`/incidents/${encodeURIComponent(id)}/tickets/`, { ticket_id }),
  timeline: (id, signal) => api.get(`/incidents/${id}/timeline/`, { signal }),
  ack: (id) => api.post(`/incidents/${id}/ack/`, {}),
  close: (id, reason) => api.post(`/incidents/${id}/close/`, { reason }),
  rediagnose: (id) => api.post(`/incidents/${id}/rediagnose/`, {}),
  events: (params = {}) => api.get('/events/', { params }),
  // Phase 6C: 执行/审批/回滚/剧本/SLA/值班
  execute: (id, data) => api.post(`/incidents/${id}/execute/`, data),
  runDetail: (runId) => api.get(`/playbook-runs/${runId}/`),
  approveRun: (runId) => api.post(`/playbook-runs/${runId}/approve/`, {}),
  rollbackRun: (runId) => api.post(`/playbook-runs/${runId}/rollback/`, {}),
  playbooks: () => api.get('/playbooks/'),
  slaReport: (params = {}) => api.get('/sla/report/', { params }),
  oncall: () => api.get('/oncall/'),
  // Phase 8: AI 智能化 (契约 phase8/30)
  rcaFeedback: (id, data) => api.post(`/incidents/${id}/rca-feedback/`, data),
  planFeedback: (id, data) => api.post(`/incidents/${id}/plan-feedback/`, data),
  investigate: (id) => api.post(`/incidents/${id}/investigate/`, {}),
  agentTrace: (id) => api.get(`/incidents/${id}/agent-trace/`),
}

// Phase 8: AI 运营 (契约 phase8/30 §3.6-3.9)
export const aiOpsAPI = {
  stats: (params = {}) => api.get('/ai-ops/stats/', { params }),
  llmCalls: (params = {}) => api.get('/ai-ops/llm-calls/', { params }),
  ruleStats: (params = {}) => api.get('/ai-ops/rule-stats/', { params }),
  getLlmConfig: () => api.get('/llm/config/'),
  updateLlmConfig: (data) => api.put('/llm/config/', data),
  testLlm: (data = {}) => api.post('/llm/test-connection/', data),
  
  // v2.0: 多大模型凭据池与场景路由 API
  getCredentials: () => api.get('/llm/credentials/'),
  createCredential: (data) => api.post('/llm/credentials/', data),
  updateCredential: (id, data) => api.put(`/llm/credentials/${id}/`, data),
  deleteCredential: (id) => api.delete(`/llm/credentials/${id}/`),
  pingCredential: (id) => api.post(`/llm/credentials/${id}/ping/`, {}),
  getRoutes: () => api.get('/llm/routes/'),
  updateRoute: (data) => api.put('/llm/routes/', data),

  createChange: (data) => api.post('/changes/', data),
  changes: (configId, params = {}) => api.get(`/databases/${configId}/changes/`, { params }),
  getAutonomy: (configId) => api.get(`/databases/${configId}/autonomy/`),
  setAutonomy: (configId, level) => api.put(`/databases/${configId}/autonomy/`, { level }),
  causalGraph: (configId) => api.get(`/databases/${configId}/causal-graph/`),
  quickAssessment: (configId) => api.get(`/databases/${configId}/quick-assessment/`),
  chat: (data) => api.post('/copilot/chat/', data, { timeout: 90000 }),
}

// ==========================================
// DB-AIOps v2.0 智能运维中枢 API (1-5-15 闭环)
// ==========================================
export const apiV2 = {
  // 1-Min 活跃故障清单
  getActiveIncidents: () => v2Api.get('/incidents/realtime-active/'),
  // 5-Min WarRoom 全景排障上下文
  getWarRoomContext: (incidentId) => v2Api.get(`/incidents/${incidentId}/warroom-context/`),
  // 阻塞拓扑图
  getBlockingGraph: (configId) => v2Api.get(`/databases/${configId}/blocking-graph/`),
  // 15-Min Playbook 预演与自愈执行
  dryRunPlaybook: (data) => v2Api.post('/playbooks/execute-dryrun/', data),
  executePlaybook: (data) => v2Api.post('/playbooks/execute-safely/', data),
}

// Phase 7B: 性能中心 (契约 phase7/20)
export const perfAPI = {
  aas: (id, params = {}) => api.get(`/databases/${id}/perf/aas/`, { params }),
  topActivity: (id, params = {}) => api.get(`/databases/${id}/perf/top-activity/`, { params }),
  ashFacets: (id, params = {}) => api.get(`/databases/${id}/perf/ash-facets/`, { params }),
  sessions: (id) => api.get(`/databases/${id}/perf/sessions/`),
  blockingTree: (id, at = 'now') => api.get(`/databases/${id}/perf/blocking-tree/`, { params: { at } }),
  runningSql: (id) => api.get(`/databases/${id}/perf/running-sql/`),
  sqlDetail: (id, digest, params = {}) => api.get(`/databases/${id}/perf/sql/${digest}/`, { params }),
  sqlPlan: (id, digest, planHash) => api.get(`/databases/${id}/perf/sql/${digest}/plan/${planHash}/`),
  explain: (id, digest, sqlText) => api.post(`/databases/${id}/perf/sql/${digest}/explain/`, sqlText ? { sql_text: sqlText } : {}),
  compare: (id, params) => api.get(`/databases/${id}/perf/compare/`, { params }),
  // TDSQL_SLOWSQL_DESIGN.md §5.3：会在目标库真实执行查询（默认关闭，需 tickets.execute）
  explainAnalyze: (id, digest, body = {}) => api.post(`/databases/${id}/perf/sql/${digest}/explain-analyze/`, body),
  // §7：环比退化（自动基线）与周期 SQL
  sqlRegression: (id, params = {}) => api.get(`/databases/${id}/perf/sql-regression/`, { params }),
  sqlPeriodic: (id, params = {}) => api.get(`/databases/${id}/perf/sql-periodic/`, { params }),
  killSession: (id, sessionId, reason) => api.post(`/databases/${id}/perf/sessions/${sessionId}/kill/`, { reason }),
}

// W4: 系统自监控 (契约 PROJECT_IMPROVEMENT_DESIGN.md §4.1)
export const systemAPI = {
  health: signal => api.get('/system/health', { signal }),
  components: (params = {}, signal) => api.get('/system/components', { params, signal }),
  degradations: () => api.get('/system/degradations'),
}

// ==========================================
// DB-AIOps v3.0 OAM API（设计 §6）
// ==========================================
// 响应信封统一是 {code, message, timestamp, data}；上面 createApiClient 的
// 响应拦截器已经 `return response.data`，所以调用方拿到的就是信封本身，
// **要取 res.data 才是业务体**。
//
// 三条接口语义必须原样透传给页面，不得在 API 层"美化"：
//   · /oam/diagnose/ 只产出报告、不执行任何变更（变更走 v2 playbooks 审批链）；
//   · /oam/bench/report/<run_id>/ 缺 coverage 时返回 500 COVERAGE_MISSING
//     ——那是业务语义（按设计视为未完成评测），不是服务器错误；
//   · /oam/kb/rebuild/ 恒返回 501 NOT_IMPLEMENTED（后端刻意不从 HTTP 暴露）。
const v3Api = createApiClient('/api/v3')

export const oamAPI = {
  // 诊断：只给建议，绝不执行变更
  diagnose: (data) => v3Api.post('/oam/diagnose/', data),
  // 轨迹与证据审计（越权与不存在统一 404，前端文案不得区分）
  getTrajectory: (trajId) => v3Api.get(`/oam/trajectories/${encodeURIComponent(trajId)}/`),
  getTrajectoryAudit: (trajId) => v3Api.get(`/oam/trajectories/${encodeURIComponent(trajId)}/audit/`),
  // 基准用例（后端当前只有 POST 登记，没有 GET 列表）
  createCase: (data) => v3Api.post('/oam/cases/', data),
  uploadCaseSnapshot: (caseId, data) =>
    v3Api.post(`/oam/cases/${encodeURIComponent(caseId)}/snapshot/`, data),
  // 评测：成绩与覆盖度同屏
  benchRun: (data) => v3Api.post('/oam/bench/run/', data),
  benchReport: (runId) => v3Api.get(`/oam/bench/report/${encodeURIComponent(runId)}/`),
  // 知识库（rebuild 恒 501，走管理命令）
  kbStaleness: () => v3Api.get('/oam/kb/staleness/'),
  kbDocuments: () => v3Api.get('/oam/kb/documents/'),
  createKbDocument: (data) => v3Api.post('/oam/kb/documents/', data),
  kbRebuild: () => v3Api.post('/oam/kb/rebuild/'),
  // 工具目录（?db_type= 不传则只回方言列表）
  tools: (params = {}) => v3Api.get('/oam/tools/', { params }),
}

export default api
