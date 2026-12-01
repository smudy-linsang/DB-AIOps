# DB-AIOps v3.0.1 系统运维排障手册

## 1. 首次响应与止损

通过外部 HTTPS 入口和集群内部各做一次探针，记录时间和影响范围，核对平台版本、提交、部署上下文及变更记录。对异常截图与请求号进行保全，确认是否影响登录、列表、采集、时序、流水线、处置或通知。临时停用危险处置方案应按审批流程进行；在依赖不稳定时优先保护审计与数据完整性。

| 优先级 | 典型情形 | 第一动作 |
| --- | --- | --- |
| 平台级 | 大量用户无法登录或入口不可用、元库或 Redis 切换未恢复 | 查外部入口和 `/readyz`，核对数据库读写 Service、Redis 主节点与仲裁，保存时间线。 |
| 多实例 | 多个实例采集过期、告警处理滞后、时序大面积缺样 | 查分片租约、进程心跳、目标库共用网段和 Redis 流水线积压。 |
| 单实例 | 单个实例失败、权限问题、容量预测不足、目标库锁等待 | 查最近尝试和最后成功，核对连接配置、只读账户、方言、证书及验证证据。 |

报障至少记录影响用户、实例编号、事故或执行编号、请求号、时间窗、症状和可见状态。区域实例还需记录采集器标识、当前分配批次、最后观测和最后接收时间。凭据、真实 SQL、用户标识明细及网段信息只在受控系统内处理。

## 2. 健康探针及初始命令

- `/livez` 反映 Web 进程应答及版本。失败时先查容器、静态路由、网关和后端重启。
- `/readyz` 在 HA 下检查基础元数据库与共享认证缓存。出现 503 时核对当前主库、Redis 客户端视图、服务端点与超时。
- `/healthcheck/` 汇报平台依赖、数据库结构、采集活跃度和后台角色。Web 就绪时仍可能有时序或后台角色降级，需从完整健康与业务样本检查。
- `/api/v1/system/health` 为系统页面的业务健康入口。按授权查看实际结果和组件心跳。

```sh
curl -fsS "$APP_URL/livez"
curl -fsS "$APP_URL/readyz"
curl -sS "$APP_URL/healthcheck/"
kubectl --context "$KUBE_CONTEXT" -n "$NS" get pods -o wide
kubectl --context "$KUBE_CONTEXT" -n "$NS" get deploy,svc,pdb
kubectl --context "$KUBE_CONTEXT" -n "$NS" get events --sort-by=.metadata.creationTimestamp
kubectl --context "$KUBE_CONTEXT" -n "$NS" get cluster dbaiops-store
```

Compose 使用 `docker compose ps` 和 `docker compose logs --since 20m web collector sentinel pipeline`。拉取 Kubernetes 应用日志时限定命名空间、容器和时间窗，并将日志保存到受控位置再分享摘要。必要时查看上一实例日志及重启原因。将请求号与 `monitor.audit.access` 日志关联。

## 3. 逐故障排查

| 现象 | 取证顺序 | 恢复验证 |
| --- | --- | --- |
| 网页空白、资源 404 | 检查网关 HTTPS、转发头、Nginx、静态资产哈希和前端镜像标签。比对某个 Pod 与 Service 的返回，核对终止副本是否仍在流量端点。 | 首页、登录及列表通过真实浏览器打开，JS 与 API 状态可核。 |
| 登录失败 401 / 429 | 检查账号状态、角色配置、登录失败窗口、可信代理地址、Redis 访问和时间同步。集群中多个 Web 必须共用认证缓存。 | 合法账号可登录，失败计数按预期，原受限账号看不到越权实例。 |
| 登录成功但数据 403 / 404 | 先核对功能权限，再核对实例授权与目标是否已注销；核对路径及当前实例。报表导出需要独立权限。 | 用预期角色重试，按权限出现适当内容；复核访问审计。 |
| Web 503 或断续超时 | 验证 CNPG 当前主库、同步副本、读写 Service、证书、Redis 当前主库和 Web 就绪探针。比对 DNS 与连接超时。 | 外部就绪、登录、审计写入、列表和最近采集恢复。记录首个失败及恢复时刻。 |
| 单实例采集失败 | 看最后尝试、最后成功、采集周期、目标库状态与驱动。检查网络、只读授权、证书、服务名或 SID。达梦核对驱动和受控转发器。 | 由批准账号走测试连接，再取得至少一个新的真实成功样本。 |
| 某批实例过期 | 查看实例主键余数与分片数。核对该分片候补、租约持有者、过期时间、线程池空位、目标超时和共享网络。批量新增后关注初次派发时间。 | 受影响分片新租约正常，逐实例的最后成功时间恢复，其他分片持续采集。 |
| ASH 为空或阻塞图无数据 | 分别验证 Sentinel 启用、连接授权、目标方言数据源、session_sample、时间窗和聚合刷新。检查负载缓慢时的采样背压。区域实例改查同批次 ASH 收据、真实会话行或 `ash_empty_snapshot` 标记。 | 有活动会话时看到新样本，正式无活动证据与预期相符；确认 UI 对缺样有提示。 |
| 清单正常但趋势为空 | 检查时序库连接、`session_sample` 列、CAGG 物化时间与保留/压缩策略。检查元数据库日志是否仍存新成功样本。 | 对实例指定短窗查询，原始样本与聚合一致；后续采集能够持续入库。 |
| 告警有记录，事故未生成 | 检查生产者、Redis Streams、消费组未确认/积压和 `dbaiops:failed`，检索对应事件 UID。检查时钟和归并窗口。 | 消费组继续前进，事件 UID 只有一条持久记录，事故时间线和原始告警匹配。 |
| 处置完成，恢复仍未验证 | 查执行结果与事故状态、实际观测起点、样本是否独立、验证窗口和真实目标负载。查主备切换时未确认的验证消息。 | 从真实新采样中核对阈值、连续次数与时间，必要时手工复核并按流程结案。 |
| 追踪、巡检或报告功能受限 | 核对模块开关、场景路由、实例范围、角色权限、外部依赖与留存规则。一些页面仅在有证据或启用时显示完整数据。 | 审核可见数据，验证降级场景，并在合成或受控数据上复跑实际功能。 |
| 通知未发送或模型不可用 | 校验部署总开关、接收方名单、批准场景、出站 HTTPS、代理和服务状态，查看脱敏错误及投递回执。 | 用合成提示或批准事件验证通道送达，核对真实回执及日志。 |
| 容量预测超期或缺结果 | 对齐实例生命周期、指标定义、样本频率、异常删选、时间窗和最小证据门槛。校验 TS 留存与监控日志数据。 | 界面显示预测对象、有效数据窗和阈值，人工核验数据适用性。 |

### 区域采集断点定位

先按「采集节点产生观测 → 网关收件 → 中心接收 → 中心应用 → 实例页面」定位断点。点亮中心健康探针只能确认平台的一部分依赖可用，继续核对单实例的新鲜度和接收记录。

| 发现 | 排查与恢复验收 |
| --- | --- |
| 区域容器未产生样本 | 核对容器启动、目标库连通性、只读账号、数据库 TLS、实例编号和本地配置。分配缓存超过 24 小时后暂停本地采集，恢复 HTTPS 后核对分配刷新。 |
| 网关拒绝连接或返回 403 | 查客户端证书、有效期、服务端 CA 与主机名、双向 TLS 和网关信任路径。403 还需查网关令牌摘要、采集器标识和采集器令牌摘要。普通前端的区域上报路径返回 404 属于预期。 |
| 上报返回 409 或 410 | 409 先核对实例当前分配及批次，回切或重分配后拒收旧批次属于预期。410 核对观测时间是否已超 24 小时、时钟是否同步。区域端会记录并从队列移除终止接收的样本。 |
| 上报返回 400 或 413 | 区分 TLS 网关在证书检查时返回的 400 与应用的 `invalid_sample`。应用侧核对信封结构、时间格式、中心时钟和采集器时钟。413 核对请求大小上限 256 KiB。 |
| 区域队列增长，中心无新收据 | 查 DNS、网络、专用网关、TLS、身份校验和持久卷。查看 `regional.uplink`、`regional.outbox` 及 `regional.outbox_discard`。恢复后确认队列降低、收据持续推进；超过存储上限的观测须按缺样记录。 |
| 已接收但未应用 | 查实例所在中心分片的租约与进程日志、`regional.apply`、平台元库及 TimescaleDB 可用性。比较 `received_at` 和 `applied_at`。恢复后确认待应用量降低、时序和页面最新观测推进。 |
| 已应用但图表空白或未触发告警 | 核对收据与当前批次、查询时间窗、最新原始点、聚合刷新及事件流。旧批次收据可被清理而无实测数据；超窗或被更新样本超越的补传只写历史。恢复时用新鲜样本验证告警和趋势。 |
| Oracle 执行率或事务率出现断点 | 核对升级时间、实例及容器作用域、RAC 路由、启动时间、计数是否倒退及两次有效采样间隔。用采集结果和时序点复核，成功采集但缺少同源基线时记录为缺样。 |

## 4. 只读取证

以下 SQL 在平台库以受批准的只读审计角色运行。提供实例绑定参数，限制范围和时间窗。

```sql
SELECT config_id, status, create_time
FROM monitor_monitorlog
WHERE config_id = :instance_id
ORDER BY create_time DESC, id DESC
LIMIT 20;

SELECT id, regional_collector, regional_epoch
FROM monitor_databaseconfig
WHERE id = :instance_id;

SELECT sample_id, kind, epoch, observed_at, received_at, applied_at,
       received_at - observed_at AS receive_delay,
       applied_at - received_at AS apply_delay
FROM monitor_regionalsample
WHERE config_id = :instance_id
  AND observed_at >= now() - interval '1 hour'
ORDER BY observed_at DESC
LIMIT 30;

SELECT kind, count(*) AS pending, min(received_at) AS earliest_receipt
FROM monitor_regionalsample
WHERE config_id = :instance_id AND applied_at IS NULL
GROUP BY kind;

SELECT role, shard_key, fencing_token, heartbeat_at, expires_at
FROM process_lease
ORDER BY role, shard_key;

SELECT now() AS server_time, pg_is_in_recovery() AS standby;

SELECT pg_size_pretty(pg_total_relation_size('monitor_monitorlog')) AS collection_history_size;

SELECT c.relname, obj_description(c.oid, 'pg_class') AS comment
FROM pg_catalog.pg_class c
WHERE c.relname IN ('monitor_databaseconfig', 'monitor_monitorlog', 'metric_point')
  AND pg_table_is_visible(c.oid)
ORDER BY c.relname;
```

区域容器内可以用只读 SQLite URI 核对队列数量。`COLLECTOR_ENV` 是区域 Compose 插值文件。以下命令从部署目录执行。

```sh
docker compose --env-file "$COLLECTOR_ENV" -f deploy/regional/collector.compose.yaml logs --since 20m collector
docker compose --env-file "$COLLECTOR_ENV" -f deploy/regional/collector.compose.yaml exec -T collector python -c 'import sqlite3; c = sqlite3.connect("file:/app/logs/regional.sqlite3?mode=ro", uri=True); print(c.execute("SELECT count(*) FROM outbox").fetchone()[0]); c.close()'
```

核对队列及收据时记录数量、样本 ID、批次和时间差。控制诊断范围，避免导出 `payload` 或 SQLite 的 `body`。按观测时间和接收时间对照时先确认节点时钟。

使用时序库目录核查 `timescaledb_information.hypertables`、`continuous_aggregates` 与 `jobs`。使用部署允许的 Redis 管理通道查询 `SENTINEL CKQUORUM`、`INFO replication`、`XINFO GROUPS`、`XPENDING` 和故障流。生产取证避免大范围扫描、全量读业务快照或手工确认/删除团队仍在处理的消息。数据目录细节见 [系统数据字典](DATA_DICTIONARY.md)。

## 5. 恢复顺序与复盘

1. **基础服务**。确认当前数据库主节点、同步副本、持久卷、Redis 仲裁与 Service 路由。按批准的手册恢复失效副本和客户端连接。
2. **应用服务**。受控滚动一类组件，单次核对 Web 端点数及后台主备。租约依数据库时间过期；识别旧主是否仍存活，避免手工删除有效租约、同时启用新旧分片。
3. **数据链路**。先取得受影响实例的新成功采集，再检测时序、事件归并、消息未确认数和处置验证。保留错误流的编号，按证据及幂等策略处理重投。
4. **业务和安全验收**。以浏览器复核登录、实例范围、报告水印、事故审批和完成状态；在审计系统核对实际响应、请求号和原实例编号。
5. **归档和趋势**。记录持续时长、401/429/503、样本覆盖、切换时序、超时及处置结果。数据库增长按时序留存、TOAST、索引和审计日增量划分，容量和 RPO/RTO 用实际证据复核。
6. **区域采集回切**。优先恢复区域链路、中心应用处理和持久卷。在中心直达路径已获批准时，可按 [部署手册](DEPLOYMENT.md#6-区域采集部署与回切) 逐库执行 `--central`。记录切换时刻、批次和未处理队列，核对旧批次上报返回 409、中心出现连续成功样本、页面新鲜度恢复。需要重启区域容器时保留原队列卷。
7. **升级注释失败**。核对迁移 `0038` 和 `0039`、PostgreSQL 对象所有者、锁等待和当前搜索路径。使用 `schema_comments --check` 确认是结构缺失还是注释缺失。安装注释时选择对应 scope，已写入的中文备注保持。见 [部署手册](DEPLOYMENT.md)。

## 6. 例行巡检清单

每天核对登录、Web 与存储就绪、分片覆盖、事件积压、审计归档和本日故障交接。每周检查容量、证书到期、实例/角色清册、失败消息、报表数据来源和历史保留作业。区域部署同时核对时钟偏差、队列卷余量、待应用收据年龄及证书轮换日期。变更前核对备份可恢复，变更后关注指标新鲜度，定期在隔离环境演练关键组件接管和灾备。各指标的真实可接受值由目标环境验收确定。
