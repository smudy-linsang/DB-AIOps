# DB-AIOps v3.0.1 系统部署手册

## 1. 目标、发布输入和实施选择

应用版本为 v3.0.1，原发布快照由 Git 标签 `v3.0.1` 标识。本手册覆盖混合采集维护基线 `754d553`。构建时记录实际提交，确认后端镜像包含 `0038_v301_chinese_schema_comments` 和 `0039_regional_collection`。记录实际构建提交、镜像摘要、数据库版本和变更单号。发布物包括后端镜像、前端镜像、HA 用 PostgreSQL/TimescaleDB 镜像、部署渲染脚本和数据库迁移。Compose 适用于开发及单宿主环境，生产多故障域优先采用 Kubernetes HA。实例通过平台纳管页面录入。中心配置和区域节点的只读凭据分别由受控入口提供。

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
| 区域采集 | 中心的 `REGIONAL_COLLECTION_ENABLED` 默认关闭。启用时提供 `REGIONAL_GATEWAY_TOKEN_SHA256`、`REGIONAL_COLLECTOR_TOKEN_HASHES`，并同步中心、哨兵及实际启用的 Celery 进程。区域节点配置本地只读目标及 TLS，详见第 6 节。 |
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
| 已运行的 v3.0.1 升级 | 记录镜像、备份和迁移状态。以对象所有者角色运行 `python manage.py migrate --noinput` 至 `0039`。如已有时序库缺注释，可执行 `python manage.py schema_comments --scope timeseries` 补齐。随后运行 `python manage.py schema_comments --check`。 |
| 注释启动失败 | 检查锁等待、对象所有者、实际迁移状态及 TimescaleDB 支持的扩展版本。平台迁移有事务，执行失败先核实 `showmigrations`，修复依赖后重跑。对时序库重试注释命令是幂等的。 |
| 镜像滚动 | 保持分片数、Secret 与数据库端点稳定。先一次性迁移，再滚动 Web 和 worker，验证租约、实际采样、积压及访问审计。 |
| 扩缩分片 | 准备新分片分布和连接预算，暂停旧组，等待旧租约无持有者，再为新组一致配置分片数。用各分片的最近成功覆盖校验接管。 |
| 回退 | 在已确认直达的实例上逐库回切中心，确认连续采样恢复后再关闭区域开关。保留区域持久卷与取证记录。回退中心镜像前，评估迁移与数据兼容性，按批准的恢复点执行。 |
| 备份与恢复 | 记录 PG/TS 扩展版本、备份或 WAL 归档方式、Redis AOF 与必要的部署 Secret 引用。隔离恢复后校验角色、实例数、报表、审计、时序查询和数据库 TLS。 |

升级可选的银行模拟器时，先确认纳管指向独立模拟环境。启动初始化会为现有模拟表补写中文注释。MySQL 族的字段注释需要重述实际字段定义，可能取得 DDL 锁，安排在模拟工作负载暂停的窗口。核对模拟库自己的目录后再恢复压测。

Kubernetes 元库和时序库通常共享一个数据库，备份要记录范围与顺序。时序数据规模大时优先采用已验证的物理备份、WAL 归档和恢复机制。清除数据库卷、执行 `--drop`、重新创建时序表只适用于经批准的数据销毁或临时环境。

## 6. 区域采集部署与回切

### 部署前核对

1. 中心已完成 `0039`，平台和时序库可用，中心采集分片持租正常。只对完成网络、目标库证书和只读权限确认的实例启用区域采集。
2. 在区域节点到目标库之间开放数据库端口，在区域节点到中心专用入口之间开放 HTTPS。网关到中心 Web 使用受信私网链路。将网关来源纳入可信代理配置，由网关覆盖转发头。中心 Web 使用非调试安全设置，识别网关转发的 HTTPS 请求。普通前端的 `/api/v1/regional-collection/` 路径应返回 404。
3. 为网关和每个区域采集器分别签发证书和分配随机令牌。中心保留网关令牌 SHA-256 摘要，以及以采集器标识为键的令牌摘要 JSON 对象。分开配置网关持有的原始令牌、采集器只读挂载的令牌文件和各自的私钥。令牌、私钥和目标库配置由受控分发渠道交付。
4. 通过部署定义把中心区域采集环境变量传给 Web、Collector、Sentinel 和已启用的 Celery 进程。Compose 使用服务环境覆盖，Kubernetes 用容器 `env` 或受控的 `secretKeyRef`。现有主编排文件和 HA 渲染器需要这些部署覆盖，单独填写 Compose 插值文件不会将参数自动传入中心容器。中心和区域节点的 `ASH_INTERVAL_SEC` 采用同一配置并核对时钟同步。

| 配置位置 | 参数与文件 |
| --- | --- |
| 中心应用 | `REGIONAL_COLLECTION_ENABLED=True`、`REGIONAL_GATEWAY_TOKEN_SHA256`、`REGIONAL_COLLECTOR_TOKEN_HASHES`。分配命令在带同一配置的管理容器内执行。 |
| 专用网关 | `REGIONAL_UPSTREAM` 为私网 Web 地址及端口，`REGIONAL_UPSTREAM_HOST` 为 Web 已允许的 Host。设置 `REGIONAL_RECEIVER_NETWORK`、`REGIONAL_GATEWAY_BIND` 和 `REGIONAL_GATEWAY_TLS_DIR`，外部端口默认 8443。TLS 目录需包含 `server.crt`、`server.key` 和 `client-ca.crt`，网关环境持有 `REGIONAL_GATEWAY_TOKEN`。 |
| 区域采集容器 | `REGIONAL_IMAGE` 使用对应维护镜像。配置 `REGIONAL_COLLECTOR_NAME`、`REGIONAL_COLLECTOR_URL`、`REGIONAL_CONFIG_FILE`、`REGIONAL_COLLECTOR_TLS_DIR`。URL 为 `https://<网关地址>:8443/api/v1/regional-collection/samples/`，端口按发布配置。TLS 目录包含 `server-ca.crt`、`client.crt`、`client.key` 和 `token`。 |
| 区域节点配置文件 | 区域的受保护 `.env` 由 `REGIONAL_CONFIG_FILE` 指向。`REGIONAL_TARGETS` 为以中心实例编号字符串为键的 JSON 对象，条目字段是 `host`、`port`、`username`、`password` 和适用的 `service_name`。生产配方要求目标库 TLS，`TARGET_DB_CA_FILE` 指向已挂载的 CA。 |
| 区域队列 | `/app/logs/regional.sqlite3` 位于持久卷，须由运行用户读写。每个采集器身份和卷只运行一个活动进程。`REGIONAL_OUTBOX_MAX_ROWS` 默认 20,000，允许 100 至 100,000，按离线时长、采样量和可用磁盘选取。 |

单机环境为区域网关准备一条可发布获批私网端口的接入网络，并让中心 Web 或受控上游服务在该网络可达。默认 Compose 的 `backend` 是内部网络，给网关单独使用它时要先验证区域节点到发布端口的实际连通。可通过 Compose 覆盖给 Web 增加受控网关网络，同时维持 Web 到元库与 Redis 的原后端网络。挂载的证书、密钥及令牌应由对应的非根进程按需读取。

### 启动、验证与回切

先上线并验证中心维护镜像，再在各自部署节点校验 Compose。`GATEWAY_ENV`、`COLLECTOR_ENV` 指受控的 Compose 插值文件。

```sh
docker compose --env-file "$GATEWAY_ENV" -f deploy/regional/gateway.compose.yaml config --quiet
docker compose --env-file "$GATEWAY_ENV" -f deploy/regional/gateway.compose.yaml up -d
docker compose --env-file "$COLLECTOR_ENV" -f deploy/regional/collector.compose.yaml config --quiet
docker compose --env-file "$COLLECTOR_ENV" -f deploy/regional/collector.compose.yaml up -d
```

在中心管理容器内执行分配。`INSTANCE_ID` 为纳管实例编号，`COLLECTOR_NAME` 为已配置的采集器标识。

```sh
python manage.py assign_regional_collector "$INSTANCE_ID" --collector "$COLLECTOR_NAME"
```

核对当前分配批次、同批次的指标及会话收据、收据应用时间和页面「最后成功」。在隔离测试中关闭上报链路，确认持久卷保留待发数据，再恢复链路验证补传与去重。链路中断后可按缓存分配采样，缓存最长 24 小时，超过 24 小时的观测会被中心拒收。验收参考 [混合采集与验收](../HYBRID_COLLECTION_DESIGN.md#本轮隔离验收)。

只有中心已获授权且可直接访问目标库时才执行回切，回切后以新的中心成功样本确认恢复。中心将拒绝旧区域批次，尚未发送的旧批次样本不会继续补入。切换窗口内记录断点和待发量。有条件时先等待现有队列应用完成，再执行计划性回切。

```sh
python manage.py assign_regional_collector "$INSTANCE_ID" --central
```

## 7. 上线核对

1. 入口 HTTPS、静态资源、`/livez`、`/readyz`、`/healthcheck/` 均符合预期，页面显示 3.0.1。在维护基线核对时序库 7 个对象、81 个字段，以及平台元库 99 个对象、901 个字段的注释检查输出。
2. 用实名测试角色浏览实例、筛选告警并打开详情。纳管一个批准的隔离实例，等待至少一个实际采集周期，核对最近成功时间和指标数据。
3. 在测试域演练 Web 副本、采集进程和数据存储切换。验证租约接管、Redis 待处理消息恢复、审计归档、受控处置和连续达标佐证。
4. 建立运行交接，记录镜像摘要、升级窗口、监控视图、值班联系、留存归档位置及下一次演练日期。有关失败检查见 [运维排障手册](OPERATIONS.md)。
