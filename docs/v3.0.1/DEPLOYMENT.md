# DB-AIOps v3.0.1 系统部署手册

## 1. 目标、发布输入和实施选择

v3.0.1 的代码基准为 Git 标签 `v3.0.1`。包含中文注释的交付提交应纳入构建；其迁移名称为 `0038_v301_chinese_schema_comments`，应用版本保持 3.0.1。记录实际构建提交、镜像摘要、数据库版本和变更单号。发布物包括后端镜像、前端镜像、HA 用 PostgreSQL/TimescaleDB 镜像、部署渲染脚本和数据库迁移。Compose 适用于开发及单宿主环境，生产多故障域优先采用 Kubernetes HA。目标库实例通过平台 UI 操作，凭据仅进入受控存储或纳管页面。

| 项目 | 核对内容 |
| --- | --- |
| 节点与资源 | 绑定正确集群上下文。Kubernetes 1.34+、高可用控制面、至少三个独立工作节点，存储按故障域分布。以目标采样频率、ASH 行数、保留周期和压测修正 CPU、IOPS、连接数、容量。 |
| 镜像与工具 | Docker、镜像仓库、可用的 kubectl、Python 3.11。前端构建使用仓库 Dockerfile 钉住的 Node。生产核验镜像摘要与软件清单。 |
| 外部依赖 | CloudNativePG、具备 NetworkPolicy 的 CNI、受控持久卷、冗余 TLS 入口及备份归档端。HA 模板以 PostgreSQL 16.16 和 TimescaleDB 2.32.1 为基线。 |
| 网络 | 浏览器只经可信 HTTPS 入口；内部前端 8080、Web 8000、数据库 5432、Redis 6379、Sentinel 26379。目标库、通知及模型仅开放配置所需的受控方向。 |
| 安全基线 | 网关正确重写转发头。提供受控 Secret、目标库 CA、独立采集与处置账号、可用的审计归档及数据保留策略。 |

## 2. 配置和密钥清册

| 配置域 | 关键项与用途 |
| --- | --- |
| 站点 | `DJANGO_ENV=production`，`DJANGO_ALLOWED_HOSTS`、`DJANGO_CSRF_TRUSTED_ORIGINS`、`DJANGO_TRUSTED_PROXY_IPS` 对齐真实 HTTPS 入口，核对可信代理层数。 |
| 独立密钥 | `DJANGO_SECRET_KEY` 保持签名期内一致，`DB_MONITOR_SECRET_KEY` 用于持久化凭据保护。更换前按行内流程准备轮换、回退和备份。 |
| 元数据库 | `POSTGRES_HOST/PORT/DB/USER/PASSWORD` 指向平台元库。生产 HA 使用 CNPG 读写 Service，`PLATFORM_DB_SSLMODE=verify-full` 配合受信 CA。 |
| 时序 | `TIMESCALEDB_ENABLED`、`TIMESCALEDB_HOST/PORT/NAME/USER/PASSWORD`、`TIMESCALEDB_POOL_MAX`。独立实例部署时分别验证元库和时序库。 |
| Redis | `USE_REDIS_CACHE`、`REDIS_URL` 用于单机。HA 使用 `REDIS_SENTINELS`、`REDIS_SENTINEL_SERVICE`、`REDIS_PASSWORD` 与 `REDIS_SENTINEL_PASSWORD`。 |
| 调度 | `MONITOR_SHARD_COUNT`、`MONITOR_DISPATCH_INTERVAL_SEC`、`COLLECT_WORKERS`、`SENTINEL_WORKERS`、探活及 ASH 周期。确认每个分片的两个副本，主备共享同一参数。 |
| 目标库 | `TARGET_DB_CA_FILE` 配置行内 CA。生产强制 TLS。写处置凭据用 `TARGET_DB_OPERATOR_PROFILES` 绑定同目标的独立停用记录。达梦使用受控本地转发，见数据保护文档。 |
| 外发 | `LLM_ENABLED`、`LLM_ALLOWED_ENDPOINT_HOSTS`、`LLM_APPROVED_ROUTES`、`LLM_INTERNAL_ENDPOINT_HOSTS`、`NOTIFICATION_APPROVED_CHANNELS` 与 SMTP/Webhook 配置。按场景及接收方审批后启用。 |
| 日志和检索 | `ES_ENABLED` / `ES_URL`、应用日志收集、独立审计及归档。HA 样例默认关闭 ES。 |

Compose 的 Secret 通过受控环境文件传入，HA 模板引用命名空间内的 `dbaiops-platform`。它应包含两项 Django 密钥、两项 Redis 密钥。Redis 密钥使用足够随机的 URL 安全字符；CNPG 管理 `dbaiops-store-app` 和 `dbaiops-store-ca`。直接修改 Pod 文件会在滚动部署时丢失，正式配置应从部署定义或受控 Secret 入口持久化。模型状态与批准路由见 [数据保护设计](../BANK_DATA_PROTECTION.md)。

## 3. 构建、镜像校验和 HA 初始化

在源代码根目录，以实际仓库替换参数后构建并按组织流程推送。生产记录并引用同一组镜像摘要。下面命令需要使用明确的 `--context`。操作前核对上下文、命名空间和目标版本。

```sh
docker build -t REGISTRY/dbaiops/backend:3.0.1 .
docker build -t REGISTRY/dbaiops/frontend:3.0.1 frontend
docker build -f deploy/ha/timescale.Dockerfile -t REGISTRY/dbaiops/timescale:16.16-ts2.32.1 .
kubectl --context "$KUBE_CONTEXT" get nodes
```

1. 安装受支持的 CloudNativePG 1.28.4 或兼容版本。生产控制器采用节点分散与 leader election。准备专用命名空间、受控 Secret、持久卷类型、网络策略、入口证书与审计归档。
2. 设置三阶段共用的参数，包括 `--host`、`--proxy-cidr`、三项镜像、`--storage-class`、`--database-size`、`--shards` 等。生产不选 `--rehearsal`。用服务端 dry-run 校验，审查生成资源后分阶段应用。
3. 渲染 `data` 创建三副本 PG/TS 与 Redis。数据库集群就绪后，核对当前主库、两个健康副本及同步复制；Redis 核对三个 Pod 和 Sentinel 仲裁合法。
4. 渲染 `bootstrap`，首次安装附加 `--fresh`。Job 应成功执行迁移、初始化时序结构，并在新环境初始化角色与基础剧本。既有环境使用新的 Job 名称，按需分开升级应用。检查 `schema_comments --check` 的实际输出。
5. 渲染 `app` 部署 Web、前端、采集器、哨兵、流水线。确认各副本就绪、拓扑分布正确，入口将站点流量送到 `frontend:8080`，Pod 内部能与对应 Secret、CA 和 Service 连通。
6. 初始化登录管理员。在受控 Web 容器中运行 `python manage.py createsuperuser --username admin` 交互录入口令，再运行 `python manage.py init_roles` 为已存在的 Django 超级账号 `admin` 完成应用角色绑定。先登录确认具备用户与角色管理权限，再按审批准入创建实名账号、分配范围和处置权限。

```bash
RENDER_ARGS=(
  --host "$APP_HOST" --proxy-cidr "$PROXY_CIDR"
  --backend-image "$BACKEND_IMAGE" --frontend-image "$FRONTEND_IMAGE"
  --timescale-image "$TIMESCALE_IMAGE" --storage-class "$STORAGE_CLASS"
  --database-size "$DATABASE_SIZE" --shards "$SHARDS"
)

python deploy/ha/render.py data "${RENDER_ARGS[@]}" > ha-data.json
kubectl --context "$KUBE_CONTEXT" -n "$NS" apply --dry-run=server -f ha-data.json
kubectl --context "$KUBE_CONTEXT" -n "$NS" apply -f ha-data.json
kubectl --context "$KUBE_CONTEXT" -n "$NS" wait --for=condition=Ready cluster/dbaiops-store --timeout=600s
kubectl --context "$KUBE_CONTEXT" -n "$NS" rollout status statefulset/redis --timeout=300s

python deploy/ha/render.py bootstrap "${RENDER_ARGS[@]}" --job bootstrap-v301-docs --fresh > ha-bootstrap.json
kubectl --context "$KUBE_CONTEXT" -n "$NS" apply -f ha-bootstrap.json
kubectl --context "$KUBE_CONTEXT" -n "$NS" wait --for=condition=Complete job/bootstrap-v301-docs --timeout=600s

python deploy/ha/render.py app "${RENDER_ARGS[@]}" > ha-app.json
kubectl --context "$KUBE_CONTEXT" -n "$NS" apply -f ha-app.json
kubectl --context "$KUBE_CONTEXT" -n "$NS" rollout status deploy/web --timeout=300s
kubectl --context "$KUBE_CONTEXT" -n "$NS" rollout status deploy/frontend --timeout=300s
```

`RENDER_ARGS` 指共用 CLI 参数，在命令行逐项传入。示例为 Bash。详细镜像参数和演练见 [HA 配方](../../deploy/ha/README.md)。

## 4. 单机 Compose 与开发服务

使用 `docker-compose.yml` 运行单宿主容器组合。受控环境文件须提供 `DJANGO_ALLOWED_HOSTS`、`DJANGO_CSRF_TRUSTED_ORIGINS`、`DJANGO_SECRET_KEY`、`DB_MONITOR_SECRET_KEY`、`POSTGRES_PASSWORD`、`REDIS_PASSWORD` 和 `ELASTIC_PASSWORD`。该配方默认启用 Elasticsearch。检查 `DBMONITOR_BACKEND_SUBNET` 与宿主网络是否冲突，并确认端口、挂载卷、探针及镜像版本。

```sh
docker compose --env-file "$APP_ENV" -f docker-compose.yml config --quiet
docker compose --env-file "$APP_ENV" -f docker-compose.yml up -d --build
docker compose --env-file "$APP_ENV" -f docker-compose.yml ps
docker compose --env-file "$APP_ENV" -f docker-compose.yml exec web python manage.py schema_comments --check
```

Web 容器启动执行迁移和时序初始化，再启动 Gunicorn。需要独立初始化管理员和应用角色。Compose 默认把前端映射到宿主回环地址 3000，需要受控 TLS 代理。用于本地开发的 `docker-compose.dev.yml` 还提供测试目标库等基础设施。可在本地创建 Python 虚拟环境、安装锁定依赖，运行迁移、时序初始化、三个后台命令及前端 Vite。开发配置和初始化示例应使用专用环境与合成数据。

## 5. 升级、注释、回退与灾备

| 场景 | 操作步骤 |
| --- | --- |
| 已运行的 v3.0.1 升级注释 | 记录备份与当前迁移状态。用对象所有者角色执行 `python manage.py migrate --noinput`。现有时序库执行 `python manage.py schema_comments --scope timeseries`，无需删表或重建超表。以 `--check` 核对。 |
| 注释启动失败 | 检查锁等待、对象所有者、实际迁移状态及 TimescaleDB 支持的扩展版本。平台迁移有事务，执行失败先核实 `showmigrations`，修复依赖后重跑。对时序库重试注释命令是幂等的。 |
| 镜像滚动 | 保持分片数、Secret 与数据库端点稳定。先一次性迁移，再滚动 Web 和 worker，验证租约、实际采样、积压及访问审计。 |
| 扩缩分片 | 准备新分片分布和连接预算，暂停旧组，等待旧租约无持有者，再为新组一致配置分片数。用各分片的最近成功覆盖校验接管。 |
| 回退 | 回退到已验镜像和部署定义。先确认兼容的数据库结构和不可逆的数据影响；中文注释保留。时序结构升级或数据恢复按批准的恢复点实施。 |
| 备份与恢复 | 记录 PG/TS 扩展版本、备份或 WAL 归档方式、Redis AOF 与必要的部署 Secret 引用。隔离恢复后校验角色、实例数、报表、审计、时序查询和数据库 TLS。 |

升级可选的银行模拟器时，先确认纳管指向独立模拟环境。启动初始化会为现有模拟表补写中文注释。MySQL 族的字段注释需要重述实际字段定义，可能取得 DDL 锁，安排在模拟工作负载暂停的窗口。核对模拟库自己的目录后再恢复压测。

Kubernetes 元库和时序库通常共享一个数据库，备份要记录范围与顺序。时序数据规模大时优先采用已验证的物理备份、WAL 归档和恢复机制。清除数据库卷、执行 `--drop`、重新创建时序表只适用于经批准的数据销毁或临时环境。

已获批的同网段区域采集由维护迁移 0039 支持。启用、证书部署和实例回切见 [混合采集与验收](../HYBRID_COLLECTION_DESIGN.md)。

## 6. 上线核对

1. 入口 HTTPS、静态资源、`/livez`、`/readyz`、`/healthcheck/` 均符合预期，页面显示 3.0.1。核对七个时序对象及平台 98 个对象的注释检查输出。
2. 用实名测试角色浏览实例、筛选告警并打开详情。纳管一个批准的隔离实例，等待至少一个实际采集周期，核对最近成功时间和指标数据。
3. 在测试域演练 Web 副本、采集进程和数据存储切换。验证租约接管、Redis 待处理消息恢复、审计归档、受控处置和连续达标佐证。
4. 建立运行交接，记录镜像摘要、升级窗口、监控视图、值班联系、留存归档位置及下一次演练日期。有关失败检查见 [运维排障手册](OPERATIONS.md)。
