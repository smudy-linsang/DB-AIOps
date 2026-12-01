# DB-AIOps 3.0.1 多节点容器部署

生产拓扑要求三个独立工作节点、可用区感知的持久卷、冗余入口和 Kubernetes 高可用控制面。Kubernetes 1.34 及以上。每类 Web/前端三副本，采集器、哨兵每分片两副本，流水线两副本。数据库和 Redis 各三个副本并跨节点放置。单机开发继续使用仓库原有 Compose。

## 发布配方

1. 在行内镜像仓库构建后端、前端及 TimescaleDB 镜像，扫描和推送后记录摘要。渲染时用同一套 `--backend-image`、`--frontend-image`、`--timescale-image` 参数。
2. 部署 CloudNativePG 1.28.4 或同一 API 的受支持版本，生产从不同节点运行控制器副本并启用 leader election。准备专用命名空间、支持扩容的存储类、启用 NetworkPolicy 的网络插件、TLS 入口、备份接收端和告警。
3. 使用行内 Secret 管理系统在目标命名空间创建 `dbaiops-platform`。键为 `DJANGO_SECRET_KEY`、`DB_MONITOR_SECRET_KEY`、`REDIS_PASSWORD`、`REDIS_SENTINEL_PASSWORD`。Redis 密钥使用足够长度的随机 URL 安全字符。CNPG 自动生成应用凭据和数据库 CA。Redis 使用独立网络域和 ACL 认证。需要全链路加密的生产网段应由网络层提供 Pod 间加密。入口应清理客户端自带的转发标头。
4. 先渲染 `data`，待 CNPG 集群与 Redis StatefulSet 就绪。然后渲染 `bootstrap`，全新环境附加 `--fresh`。等待 Job 完成后渲染 `app`，入口将站点转发到 frontend Service 8080。需要平台或生产目标库 CA 时，通过银行批准的挂载及配置下发。

```sh
docker build -t REGISTRY/dbaiops/backend:3.0.1 .
docker build -t REGISTRY/dbaiops/frontend:3.0.1 frontend
docker build -f deploy/ha/timescale.Dockerfile -t REGISTRY/dbaiops/timescale:16.16-ts2.32.1 .
python deploy/ha/render.py data --host DBAIOPS_HOST --proxy-cidr PROXY_CIDR \
  --backend-image BACKEND_IMAGE --frontend-image FRONTEND_IMAGE --timescale-image TIMESCALE_IMAGE \
  --storage-class CSI_CLASS | kubectl -n dbaiops-ha apply -f -
```

三个阶段保持共同参数一致。每次迁移使用新的 `--job` 名称，确认部署版本与应用镜像标签一致。升级已有系统前先验证 TimescaleDB 扩展兼容性，用受控备份导入新集群并核对记录数、采样、报表及回退点。旧 Compose 与新集群的工作进程不可同时接管同批实例。改变分片数前暂停旧采集及哨兵，确认旧租约无持有者，再用相同的新分片数启动全部工作负载。回退镜像和应用资源时保留索引及历史数据。

## 运行边界

- `/livez` 核对 Web 进程，`/readyz` 在 HA 模式核对元数据库及共享认证缓存，`/healthcheck/` 报告时序和全部后台分片是否可用。对实例数据的 RPO/SLO 以真实采集样本为准。
- PostgreSQL 以同步副本确认提交，通过稳定读写 Service 切换主库。上线前用备份归档和还原演练覆盖节点集群整体失效，检查长期存储容量与连接数。Redis 检查各 Sentinel 的仲裁、AOF 持久化和复制延迟。Redis 异步复制的尾部可能丢失，值班员可能需要重新认证。连续检查待处理和失败流，保留原消息 ID 以对照事件审计。
- Redis 持久卷保留 Sentinel 的最新拓扑与 Redis 角色。更换节点或 Redis 凭据时先验证剩余仲裁，按一次一个节点替换，滚动核实旧主角色与存储配置，并在受控窗口完成客户端换钥。
- 模型、通知和目标库处置沿用安全版默认拒绝与授权。Elasticsearch 默认关闭，搜索使用现有回退。高可用部署将审计 stdout 送独立归档，并监控数据库、容器和网关告警。
- 容量、浏览器和故障切换演练使用单独集群和合成凭据。用 `--rehearsal` 时数据库目标证书要求及采样开销与生产配置不同。当前配置、客户端数、故障注入方式及未演练的生产故障域均记录在验收证据。

## 复测容量与浏览器

在单独的测试集群创建 `dbaiops-platform`，为 `HA_UAT_BROWSER_PASSWORD` 提供独立合成凭据。使用 `--rehearsal` 生成应用，应用就绪后在该命名空间加载 `uat-targets.yaml`。六个目标服务各创建 200 个空 PostgreSQL 库。确认六个 Pod 就绪后，将 `scripts/seed-ha-uat.py` 通过标准输入交给测试 Web Pod 内的 Python，脚本只接受空的演练实例清单。

以 Playwright 启动实际 Chrome 或 Edge，提供 `UAT_ORIGIN`、`UAT_LOGIN`、`UAT_PASSWORD`、`UAT_TOOLS_DIR`、`UAT_EVIDENCE_DIR` 和可选的 `UAT_CHROME`，执行 `node scripts/ha-browser-uat.cjs`。浏览器在 1200 行中搜索并打开实例，并检查清单未单独请求每个实例的详情。锁等待验收沿用 `scripts/lock-wait-uat.cjs`，锁事务使用单独低权限用户。

[详细设计](../../docs/V3.0.1_HA_PERFORMANCE_DESIGN.md)
