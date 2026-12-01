# DB-AIOps v3.0.1 系统数据字典

以 v3.0.1 混合采集维护基线 `754d553` 为准。PostgreSQL 物理类型、可空性、约束和索引依据应用到 `0039_regional_collection` 后的目录。`0038` 安装原有对象注释，`0039` 随区域采集表和字段写入新增中文注释。模拟器采用各自方言的建表定义。

| 存储域 | 对象 | 字段 | 说明 |
| --- | ---: | ---: | --- |
| 平台元数据库 | 99 | 901 | 业务、隐式多对多、Django 框架和迁移记录 |
| 时序库 | 7 | 81 | 四个采样超表与三个连续聚合 |
| 可选银行业务模拟器 | 6 | 50 | 独立测试目标内的六张模拟表 |
| 可选区域采集器本地 SQLite | 2 | 4 | 每个区域采集器持久卷的两张内部表 |

## 阅读约定

- 可空记录物理列是否允许 NULL。连续聚合的可空性属于视图目录标记，聚合表达式可另外保证值。
- ORM 默认在应用写入时生效，直接 SQL 写入需遵守数据库约束。删除行为是 Django ORM 规则，实际物理外键定义见各表。
- 实例编号通常关联 `monitor_databaseconfig.id`。时序库可单独部署，因此时序表的实例编号使用逻辑关联。
- AuditLog 的原实例编号用于注销后追溯。报表的空实例历史条目在网页上隔离。密码、令牌、审计详情、历史 SQL 样本及报表正文需要按适用规则保护。
- Django、PostgreSQL 和 TimescaleDB 维护各自的序列、系统目录及分块内部表。本字典登记平台负责的对象、Django 应用框架表及公开连续聚合。纳管数据库的原业务表由其所有者维护。
- Redis 保存共享认证、限流、缓存和事件队列。Elasticsearch 用于可选索引。两者的逻辑数据见系统架构说明书。

## 区域采集与指标口径

| 数据项 | 读写约定 |
| --- | --- |
| `monitor_databaseconfig.regional_collector` 与 `regional_epoch` | 中心功能开关开启后，空采集器标识表示中心直连。区域实例记录采集器标识和分配批次 UUID。重新分配到不同采集器会轮换批次，回切中心时采集器标识设为空字符串，批次设为 NULL。 |
| `monitor_regionalsample.sample_id` | 采集器落盘时生成的 UUID，重试复用该值。中心还对 `(config_id, epoch, kind, observed_at)` 做唯一约束。 |
| `monitor_regionalsample.kind` | `metrics` 表示带 `UP` 或 `DOWN` 状态和指标对象的观测。`ash` 表示会话样本数组，空数组代表区域采样成功但本次未取得活动会话。 |
| `monitor_regionalsample.observed_at` | 区域观测时刻，写入时序快照和指标的 `time`，以及区域指标对应的 `monitor_monitorlog.create_time`。时间戳含时区，查询按同一时区和时间窗对照。 |
| `monitor_regionalsample.received_at` | 中心持久化收据的时间。`received_at - observed_at` 可用于估算上传延迟，包含节点时钟差。 |
| `monitor_regionalsample.applied_at` | 中心处理完成时间。空值表示待处理。已失效分配的收据也会完成清理，因此是否写入实测数据需对照当前批次及快照。`applied_at - received_at` 可用于观察中心排队与写入耗时。 |
| `monitor_regionalsample.payload` | 待处理的最小化观测 JSON，处理后置为 `{}`。已完成收据在两日后分批清理。 |
| 在线处理窗口 | 按观测时间计算，窗口为 30 秒与三倍对应采样周期的较大值。指标周期取实例配置，ASH 取中心 `ASH_INTERVAL_SEC`。已被同批次同类更新样本超越的收据也只补写历史。 |
| `ash_empty_snapshot` | 区域会话采样成功且返回空数组时在 `metric_point` 写入值为 0 的标记，便于区分空会话与采样缺失。 |

Oracle 速率保存在 `metric_point.metric_key` 及采集快照 JSON 中。原始基线位于观测对象的 `oracle_counters`，包括 Oracle 取样时间和计数作用域。作用域为数据库 DBID、实例编号、容器标识和实例启动时间。分母是相邻两次有效 Oracle 采样的实际秒差，超过三倍实例指标周期时不计算。初次采样、重启或路由切换后需要重新建立基线。计数缺失或倒退时对应速率缺样，计数不变时可以得到真实零值。

| 指标键 | Oracle 短窗口径 | 单位 |
| --- | --- | --- |
| `qps` | `execute count` 增量除以实际秒差。维护版本上线前的历史点来自旧口径，跨上线窗口比较时按变更点划分。 | SQL 执行次数/秒 |
| `oracle_user_calls_per_sec` | `user calls` 增量除以实际秒差。 | 用户调用次数/秒 |
| `tps` | `user commits` 与 `user rollbacks` 的增量之和除以实际秒差。 | 提交及回滚次数/秒 |

### 区域采集器本地 SQLite

数据库位于采集容器的 `/app/logs/regional.sqlite3`，使用 WAL，独立于平台元数据库。综表中的 SQLite 表和字段从程序定义核对。

| 表 | 字段 | 类型与约束 | 中文说明 |
| --- | --- | --- | --- |
| `outbox` | `id` | INTEGER PRIMARY KEY | 本地队列顺序编号，用于按序发送与确认删除。 |
| `outbox` | `body` | TEXT NOT NULL | 已最小化的采样信封 JSON，包含样本 UUID、实例编号、分配批次、种类、观测时间及观测数据。 |
| `assignments` | `id` | INTEGER PRIMARY KEY，CHECK(id=1) | 固定单行的分配缓存编号。 |
| `assignments` | `body` | TEXT NOT NULL | 分配 JSON，含缓存时刻 `fetched` 及当前授权实例列表 `items`。 |

## 平台元数据库

身份与权限从 `auth_user`、`monitor_userprofile`、`monitor_role` 及实例范围关系追溯。告警与事故从实例、事件、事故、计划、执行和反馈表追溯。配置变化、操作工单、审批和审计记录以各自的记录主键和业务编号关联。

### auth_group

Django 用户组

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | integer | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(150) | 否 | — | 名称 | 唯一 |

**数据库约束**

- `auth_group_name_key`。 `UNIQUE (name)`
- `auth_group_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `auth_group_name_a6ea08ec_like`。 `CREATE INDEX auth_group_name_a6ea08ec_like ON public.auth_group USING btree (name varchar_pattern_ops)`

### auth_group_permissions

Django 用户组与权限关联

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| group_id | integer | 否 | — | 关联 Django 用户组主键 | 外键 → auth_group.id；ORM 删除行为 CASCADE |
| permission_id | integer | 否 | — | 关联 Django 权限定义主键 | 外键 → auth_permission.id；ORM 删除行为 CASCADE |

**数据库约束**

- `auth_group_permissio_permission_id_84c5c92e_fk_auth_perm`。 `FOREIGN KEY (permission_id) REFERENCES auth_permission(id) DEFERRABLE INITIALLY DEFERRED`
- `auth_group_permissions_group_id_b120cbf9_fk_auth_group_id`。 `FOREIGN KEY (group_id) REFERENCES auth_group(id) DEFERRABLE INITIALLY DEFERRED`
- `auth_group_permissions_group_id_permission_id_0cd325b0_uniq`。 `UNIQUE (group_id, permission_id)`
- `auth_group_permissions_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `auth_group_permissions_group_id_b120cbf9`。 `CREATE INDEX auth_group_permissions_group_id_b120cbf9 ON public.auth_group_permissions USING btree (group_id)`
- `auth_group_permissions_permission_id_84c5c92e`。 `CREATE INDEX auth_group_permissions_permission_id_84c5c92e ON public.auth_group_permissions USING btree (permission_id)`

### auth_permission

Django 权限定义

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | integer | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(255) | 否 | — | 名称 | — |
| content_type_id | integer | 否 | — | 内容类型 | 外键 → django_content_type.id；ORM 删除行为 CASCADE |
| codename | character varying(100) | 否 | — | 代码名称 | — |

**数据库约束**

- `auth_permission_content_type_id_2f476e4b_fk_django_co`。 `FOREIGN KEY (content_type_id) REFERENCES django_content_type(id) DEFERRABLE INITIALLY DEFERRED`
- `auth_permission_content_type_id_codename_01ab375a_uniq`。 `UNIQUE (content_type_id, codename)`
- `auth_permission_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `auth_permission_content_type_id_2f476e4b`。 `CREATE INDEX auth_permission_content_type_id_2f476e4b ON public.auth_permission USING btree (content_type_id)`

### auth_user

平台登录账号（Django 用户）

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | integer | 否 | 身份列自动生成 | 记录主键 | 主键 |
| password | character varying(128) | 否 | — | 登录口令散列及其算法参数，不存储口令明文 | — |
| last_login | timestamp with time zone | 是 | — | 上次登录 | — |
| is_superuser | boolean | 否 | ORM：False | 超级用户状态。指明该用户缺省拥有所有权限。 | — |
| username | character varying(150) | 否 | — | 用户名。必填；长度为150个字符或以下；只能包含字母、数字、特殊字符“@”、“.”、“-”和“_”。 | 唯一 |
| first_name | character varying(150) | 否 | — | 名字 | — |
| last_name | character varying(150) | 否 | — | 姓氏 | — |
| email | character varying(254) | 否 | — | 电子邮件地址 | — |
| is_staff | boolean | 否 | ORM：False | 工作人员状态。指明用户是否可以登录到这个管理站点。 | — |
| is_active | boolean | 否 | ORM：True | 有效。指明用户是否被认为是活跃的。以反选代替删除帐号。 | — |
| date_joined | timestamp with time zone | 否 | ORM：now() | 加入日期 | — |

**数据库约束**

- `auth_user_pkey`。 `PRIMARY KEY (id)`
- `auth_user_username_key`。 `UNIQUE (username)`

**附加索引**

- `auth_user_username_6821ab7c_like`。 `CREATE INDEX auth_user_username_6821ab7c_like ON public.auth_user USING btree (username varchar_pattern_ops)`

### auth_user_groups

Django 账号与用户组关联

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| user_id | integer | 否 | — | 关联登录账号主键 | 外键 → auth_user.id；ORM 删除行为 CASCADE |
| group_id | integer | 否 | — | 关联 Django 用户组主键 | 外键 → auth_group.id；ORM 删除行为 CASCADE |

**数据库约束**

- `auth_user_groups_group_id_97559544_fk_auth_group_id`。 `FOREIGN KEY (group_id) REFERENCES auth_group(id) DEFERRABLE INITIALLY DEFERRED`
- `auth_user_groups_pkey`。 `PRIMARY KEY (id)`
- `auth_user_groups_user_id_6a12ed8b_fk_auth_user_id`。 `FOREIGN KEY (user_id) REFERENCES auth_user(id) DEFERRABLE INITIALLY DEFERRED`
- `auth_user_groups_user_id_group_id_94350c0c_uniq`。 `UNIQUE (user_id, group_id)`

**附加索引**

- `auth_user_groups_group_id_97559544`。 `CREATE INDEX auth_user_groups_group_id_97559544 ON public.auth_user_groups USING btree (group_id)`
- `auth_user_groups_user_id_6a12ed8b`。 `CREATE INDEX auth_user_groups_user_id_6a12ed8b ON public.auth_user_groups USING btree (user_id)`

### auth_user_user_permissions

Django 账号与直接授予权限关联

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| user_id | integer | 否 | — | 关联登录账号主键 | 外键 → auth_user.id；ORM 删除行为 CASCADE |
| permission_id | integer | 否 | — | 关联 Django 权限定义主键 | 外键 → auth_permission.id；ORM 删除行为 CASCADE |

**数据库约束**

- `auth_user_user_permi_permission_id_1fbb5f2c_fk_auth_perm`。 `FOREIGN KEY (permission_id) REFERENCES auth_permission(id) DEFERRABLE INITIALLY DEFERRED`
- `auth_user_user_permissions_pkey`。 `PRIMARY KEY (id)`
- `auth_user_user_permissions_user_id_a95ead1b_fk_auth_user_id`。 `FOREIGN KEY (user_id) REFERENCES auth_user(id) DEFERRABLE INITIALLY DEFERRED`
- `auth_user_user_permissions_user_id_permission_id_14a6b632_uniq`。 `UNIQUE (user_id, permission_id)`

**附加索引**

- `auth_user_user_permissions_permission_id_1fbb5f2c`。 `CREATE INDEX auth_user_user_permissions_permission_id_1fbb5f2c ON public.auth_user_user_permissions USING btree (permission_id)`
- `auth_user_user_permissions_user_id_a95ead1b`。 `CREATE INDEX auth_user_user_permissions_user_id_a95ead1b ON public.auth_user_user_permissions USING btree (user_id)`

### copilot_memory

Copilot 长期记忆

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| memory_type | character varying(32) | 否 | ORM：'episodic' | 记忆类型 | 枚举 episodic（情景记忆 (故障处置/自愈工单/事故总结)）、semantic（语义记忆 (架构特征/业务重要性/拓扑知识)）、preference（偏好记忆 (DBA 运维习惯/禁忌/首选方案)） |
| locus_key | character varying(128) | 否 | — | 记忆宫殿坐标 Key。如 oracle:tablespace:full / mysql:deadlock | — |
| title | character varying(255) | 否 | — | 记忆摘要/标题 | — |
| content | text | 否 | — | 记忆详细内容/排障推导/处置证据 | — |
| tags | jsonb | 否 | ORM：list() | 记忆标签列表 | — |
| importance | integer | 否 | ORM：5 | 重要度 (1-10)。越高在检索时越优先唤醒 | — |
| access_count | integer | 否 | ORM：0 | 被回忆/引用次数 | — |
| last_recalled_at | timestamp with time zone | 是 | — | 最后一次回忆时间 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 沉淀时间 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| audit_log_id | bigint | 是 | — | 关联工单 | 外键 → monitor_auditlog.id；ORM 删除行为 SET_NULL |
| config_id | bigint | 是 | — | 关联数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |
| incident_id | bigint | 是 | — | 关联事故 | 外键 → monitor_incident.id；ORM 删除行为 SET_NULL |

**数据库约束**

- `copilot_memory_audit_log_id_f5111581_fk_monitor_auditlog_id`。 `FOREIGN KEY (audit_log_id) REFERENCES monitor_auditlog(id) DEFERRABLE INITIALLY DEFERRED`
- `copilot_memory_config_id_ca52959a_fk_monitor_databaseconfig_id`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `copilot_memory_incident_id_2b051c90_fk_monitor_incident_id`。 `FOREIGN KEY (incident_id) REFERENCES monitor_incident(id) DEFERRABLE INITIALLY DEFERRED`
- `copilot_memory_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `copilot_memory_audit_log_id_f5111581`。 `CREATE INDEX copilot_memory_audit_log_id_f5111581 ON public.copilot_memory USING btree (audit_log_id)`
- `copilot_memory_config_id_ca52959a`。 `CREATE INDEX copilot_memory_config_id_ca52959a ON public.copilot_memory USING btree (config_id)`
- `copilot_memory_incident_id_2b051c90`。 `CREATE INDEX copilot_memory_incident_id_2b051c90 ON public.copilot_memory USING btree (incident_id)`
- `copilot_memory_locus_key_33bcf754`。 `CREATE INDEX copilot_memory_locus_key_33bcf754 ON public.copilot_memory USING btree (locus_key)`
- `copilot_memory_locus_key_33bcf754_like`。 `CREATE INDEX copilot_memory_locus_key_33bcf754_like ON public.copilot_memory USING btree (locus_key varchar_pattern_ops)`

### copilot_skill

Copilot 专家 Skill

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| code | character varying(64) | 否 | — | Skill 唯一编码 | 唯一 |
| name | character varying(128) | 否 | — | Skill 名称 | — |
| source | character varying(32) | 否 | ORM：'builtin' | Skill 来源 | 枚举 builtin（系统内置专家 Skill）、self_learned（智能体自总结沉淀 Skill）、mcp_imported（MCP 协议纳管 Skill）、community（社区/外部导入 Skill） |
| db_types | jsonb | 否 | ORM：list() | 适用数据库类型列表。如 ['oracle', 'mysql'] | — |
| description | text | 否 | — | Skill 职能说明 | — |
| trigger_patterns | jsonb | 否 | ORM：list() | 触发关键词/意图规则 | — |
| system_instruction | text | 否 | ORM：'' | Skill 专属推理指导 Prompt | — |
| diagnostic_sqls | jsonb | 否 | ORM：list() | 标准诊断 SQL 库 | — |
| recommended_playbooks | jsonb | 否 | ORM：list() | 推荐自愈剧本编码列表 | — |
| mcp_server_name | character varying(128) | 否 | ORM：'' | MCP Server 标识 | — |
| mcp_tool_name | character varying(128) | 否 | ORM：'' | MCP Tool 名称 | — |
| mcp_schema | jsonb | 是 | — | MCP Tool Schema 定义 | — |
| is_active | boolean | 否 | ORM：True | 是否启用 | — |
| usage_count | integer | 否 | ORM：0 | 调用次数 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `copilot_skill_code_key`。 `UNIQUE (code)`
- `copilot_skill_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `copilot_skill_code_2e745408_like`。 `CREATE INDEX copilot_skill_code_2e745408_like ON public.copilot_skill USING btree (code varchar_pattern_ops)`
- `copilot_skill_is_active_876ce530`。 `CREATE INDEX copilot_skill_is_active_876ce530 ON public.copilot_skill USING btree (is_active)`

### django_admin_log

Django 管理后台操作日志

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | integer | 否 | 身份列自动生成 | 记录主键 | 主键 |
| action_time | timestamp with time zone | 否 | ORM：now() | 操作时间 | — |
| object_id | text | 是 | — | 对象id | — |
| object_repr | character varying(200) | 否 | — | 对象表示 | — |
| action_flag | smallint | 否 | — | 动作标志 | 枚举 1（添加）、2（修改）、3（删除） |
| change_message | text | 否 | — | 修改消息 | — |
| content_type_id | integer | 是 | — | 内容类型 | 外键 → django_content_type.id；ORM 删除行为 SET_NULL |
| user_id | integer | 否 | — | 用户 | 外键 → auth_user.id；ORM 删除行为 CASCADE |

**数据库约束**

- `django_admin_log_action_flag_check`。 `CHECK ((action_flag >= 0))`
- `django_admin_log_content_type_id_c4bce8eb_fk_django_co`。 `FOREIGN KEY (content_type_id) REFERENCES django_content_type(id) DEFERRABLE INITIALLY DEFERRED`
- `django_admin_log_pkey`。 `PRIMARY KEY (id)`
- `django_admin_log_user_id_c564eba6_fk_auth_user_id`。 `FOREIGN KEY (user_id) REFERENCES auth_user(id) DEFERRABLE INITIALLY DEFERRED`

**附加索引**

- `django_admin_log_content_type_id_c4bce8eb`。 `CREATE INDEX django_admin_log_content_type_id_c4bce8eb ON public.django_admin_log USING btree (content_type_id)`
- `django_admin_log_user_id_c564eba6`。 `CREATE INDEX django_admin_log_user_id_c564eba6 ON public.django_admin_log USING btree (user_id)`

### django_content_type

Django 应用模型类型注册

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | integer | 否 | 身份列自动生成 | 记录主键 | 主键 |
| app_label | character varying(100) | 否 | — | 所属应用编码 | — |
| model | character varying(100) | 否 | — | python 模型类名 | — |

**数据库约束**

- `django_content_type_app_label_model_76bd3d3b_uniq`。 `UNIQUE (app_label, model)`
- `django_content_type_pkey`。 `PRIMARY KEY (id)`

### django_migrations

Django 数据库迁移应用记录

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 迁移记录主键 | — |
| app | character varying(255) | 否 | — | 迁移所属应用编码 | — |
| name | character varying(255) | 否 | — | 迁移文件名（不含扩展名） | — |
| applied | timestamp with time zone | 否 | — | 数据库迁移应用时间 | — |

**数据库约束**

- `django_migrations_pkey`。 `PRIMARY KEY (id)`

### django_session

Django 服务端会话

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| session_key | character varying(40) | 否 | — | 会话密钥 | 主键 |
| session_data | text | 否 | — | Django 编码后的服务端会话载荷，限制读取 | — |
| expire_date | timestamp with time zone | 否 | — | 过期时间 | — |

**数据库约束**

- `django_session_pkey`。 `PRIMARY KEY (session_key)`

**附加索引**

- `django_session_expire_date_a5c62663`。 `CREATE INDEX django_session_expire_date_a5c62663 ON public.django_session USING btree (expire_date)`
- `django_session_session_key_c0390e0f_like`。 `CREATE INDEX django_session_session_key_c0390e0f_like ON public.django_session USING btree (session_key varchar_pattern_ops)`

### llm_provider_credential

LLM 提供商凭据

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(64) | 否 | — | 配置名称。如 MiniMax-主力账号01 | — |
| provider_type | character varying(32) | 否 | ORM：'custom' | 供应商类型 | 枚举 minimax（MiniMax 名之梦）、gemini（Google Gemini）、deepseek（DeepSeek 深度求索）、openai（OpenAI 官方）、qwen（阿里通义千问）、moonshot（月之暗面 Kimi）、ollama（本地私有 Ollama）、custom（自定义兼容端点） |
| base_url | character varying(255) | 否 | — | API 接入端点 Base URL | — |
| api_key | character varying(512) | 否 | ORM：'' | 模型接入密钥密文，只由服务端按批准端点使用 | — |
| model_name | character varying(64) | 否 | — | 模型 ID。如 MiniMax-Text-01 / gemini-1.5-pro | — |
| is_active | boolean | 否 | ORM：True | 是否启用 | — |
| priority | integer | 否 | ORM：10 | 优先级。数字越小优先级越高 (1-100) | — |
| weight | integer | 否 | ORM：1 | 负载权重 | — |
| is_healthy | boolean | 否 | ORM：True | 是否健康 | — |
| cooldown_until | timestamp with time zone | 是 | — | 429 冷却截止时间 | — |
| consecutive_fails | integer | 否 | ORM：0 | 连续失败计数 | — |
| last_error_message | text | 否 | ORM：'' | 最近一次错误 | — |
| last_latency_ms | integer | 否 | ORM：0 | 最近一次响应耗时(ms) | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| proxy_url | character varying(255) | 否 | ORM：'' | 已停用的历史代理 URL。仅为迁移兼容保留；运行时忽略，代理由部署期 LLM_PROXY_URL 管理 | — |

**数据库约束**

- `llm_provider_credential_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `llm_provider_credential_is_active_81a1f63f`。 `CREATE INDEX llm_provider_credential_is_active_81a1f63f ON public.llm_provider_credential USING btree (is_active)`

### llm_scene_routing_rule

LLM 场景路由规则

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| scene_code | character varying(64) | 否 | — | 场景编码 | 唯一；枚举 global_default（全局默认兜底）、copilot_chat（Copilot 专家日常对话）、rca_deep_reasoning（RCA 3.0 根因深度推理）、sql_explain_opt（SQL 执行计划与索引优化）、incident_warroom（排障作战室自愈决策） |
| scene_name | character varying(64) | 否 | — | 场景名称 | — |
| description | character varying(255) | 否 | ORM：'' | 场景说明 | — |
| temperature | double precision | 否 | ORM：0.1 | 发散度 Temperature | — |
| timeout_sec | integer | 否 | ORM：20 | 超时时间(秒) | — |
| max_tokens | integer | 否 | ORM：2048 | 最大 Tokens | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| primary_credential_id | bigint | 是 | — | 主选模型凭据 | 外键 → llm_provider_credential.id；ORM 删除行为 SET_NULL |

**数据库约束**

- `llm_scene_routing_ru_primary_credential_i_353b479d_fk_llm_provi`。 `FOREIGN KEY (primary_credential_id) REFERENCES llm_provider_credential(id) DEFERRABLE INITIALLY DEFERRED`
- `llm_scene_routing_rule_pkey`。 `PRIMARY KEY (id)`
- `llm_scene_routing_rule_scene_code_key`。 `UNIQUE (scene_code)`

**附加索引**

- `llm_scene_routing_rule_primary_credential_id_353b479d`。 `CREATE INDEX llm_scene_routing_rule_primary_credential_id_353b479d ON public.llm_scene_routing_rule USING btree (primary_credential_id)`
- `llm_scene_routing_rule_scene_code_a023202e_like`。 `CREATE INDEX llm_scene_routing_rule_scene_code_a023202e_like ON public.llm_scene_routing_rule USING btree (scene_code varchar_pattern_ops)`

### llm_scene_routing_rule_fallback_credentials

模型场景路由与候补凭据关联

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| llmsceneroutingrule_id | bigint | 否 | — | 关联模型场景路由主键 | 外键 → llm_scene_routing_rule.id；ORM 删除行为 CASCADE |
| llmprovidercredential_id | bigint | 否 | — | 关联后备模型凭据主键 | 外键 → llm_provider_credential.id；ORM 删除行为 CASCADE |

**数据库约束**

- `llm_scene_routing_ru_llmprovidercredentia_d64c4ec0_fk_llm_provi`。 `FOREIGN KEY (llmprovidercredential_id) REFERENCES llm_provider_credential(id) DEFERRABLE INITIALLY DEFERRED`
- `llm_scene_routing_ru_llmsceneroutingrule__8de979a3_fk_llm_scene`。 `FOREIGN KEY (llmsceneroutingrule_id) REFERENCES llm_scene_routing_rule(id) DEFERRABLE INITIALLY DEFERRED`
- `llm_scene_routing_rule_f_llmsceneroutingrule_id_l_b8e56ffc_uniq`。 `UNIQUE (llmsceneroutingrule_id, llmprovidercredential_id)`
- `llm_scene_routing_rule_fallback_credentials_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `llm_scene_routing_rule_fal_llmprovidercredential_id_d64c4ec0`。 `CREATE INDEX llm_scene_routing_rule_fal_llmprovidercredential_id_d64c4ec0 ON public.llm_scene_routing_rule_fallback_credentials USING btree (llmprovidercredential_id)`
- `llm_scene_routing_rule_fal_llmsceneroutingrule_id_8de979a3`。 `CREATE INDEX llm_scene_routing_rule_fal_llmsceneroutingrule_id_8de979a3 ON public.llm_scene_routing_rule_fallback_credentials USING btree (llmsceneroutingrule_id)`

### monitor_agenttrace

Agent排查轨迹

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| trace_id | character varying(48) | 否 | — | 轨迹ID | 唯一 |
| status | character varying(16) | 否 | ORM：'running' | 状态 | 枚举 running（运行中）、done（完成）、failed（失败）、budget_exceeded（预算耗尽） |
| conclusion | jsonb | 否 | ORM：dict() | 最终结论 | — |
| triggered_by | character varying(50) | 否 | ORM：'system' | 触发人 | — |
| started_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 开始时间 | — |
| finished_at | timestamp with time zone | 是 | — | 结束时间 | — |
| incident_id | bigint | 否 | — | 事故 | 外键 → monitor_incident.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_agenttrace_incident_id_089f626d_fk_monitor_incident_id`。 `FOREIGN KEY (incident_id) REFERENCES monitor_incident(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_agenttrace_pkey`。 `PRIMARY KEY (id)`
- `monitor_agenttrace_trace_id_key`。 `UNIQUE (trace_id)`

**附加索引**

- `monitor_agenttrace_incident_id_089f626d`。 `CREATE INDEX monitor_agenttrace_incident_id_089f626d ON public.monitor_agenttrace USING btree (incident_id)`
- `monitor_agenttrace_trace_id_08ad8f7d_like`。 `CREATE INDEX monitor_agenttrace_trace_id_08ad8f7d_like ON public.monitor_agenttrace USING btree (trace_id varchar_pattern_ops)`

### monitor_agenttracestep

智能体排查轨迹步骤

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| seq | integer | 否 | ORM：0 | 同一父记录内的步骤顺序号 | — |
| payload | jsonb | 否 | ORM：dict() | 该条目的结构化内容 | — |
| trace_id | bigint | 否 | — | 关联排查轨迹主键 | 外键 → monitor_agenttrace.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_agenttracest_trace_id_f74896bf_fk_monitor_a`。 `FOREIGN KEY (trace_id) REFERENCES monitor_agenttrace(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_agenttracestep_pkey`。 `PRIMARY KEY (id)`
- `monitor_agenttracestep_trace_id_seq_9caa572c_uniq`。 `UNIQUE (trace_id, seq)`

**附加索引**

- `monitor_agenttracestep_trace_id_f74896bf`。 `CREATE INDEX monitor_agenttracestep_trace_id_f74896bf ON public.monitor_agenttracestep USING btree (trace_id)`

### monitor_alertcase

告警案例库

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| case_id | character varying(64) | 否 | — | 案例ID | 唯一 |
| title | character varying(200) | 否 | — | 案例标题 | — |
| db_type | character varying(20) | 否 | — | 数据库类型 | 枚举 oracle（Oracle）、mysql（MySQL）、redis（Redis）、pgsql（PostgreSQL）、mongo（MongoDB）、dm（达梦数据库）、gbase（Gbase 8a）、tdsql（TDSQL） |
| symptom_signature | jsonb | 否 | ORM：dict() | 症状特征向量。触发该案例的关键指标快照，如 {conn_usage_pct: 95, ...} | — |
| root_cause | text | 否 | — | 根因描述 | — |
| resolution | text | 否 | — | 解决方案 | — |
| sql_used | text | 否 | ORM：'' | 使用的SQL | — |
| severity | character varying(20) | 否 | ORM：'warning' | 严重程度 | — |
| success_count | integer | 否 | ORM：0 | 成功引用次数 | — |
| fail_count | integer | 否 | ORM：0 | 失败引用次数 | — |
| confidence | double precision | 否 | ORM：0.0 | 案例置信度。基于成功/失败比计算 | — |
| created_by | character varying(100) | 否 | ORM：'' | 创建人 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| last_used_at | timestamp with time zone | 是 | — | 最后引用时间 | — |
| embedding_indexed | boolean | 否 | ORM：False | 向量已索引。True=已写入 ES db_cases 向量索引 | — |
| source | character varying(12) | 否 | ORM：'manual' | 案例来源。manual=人工录入 distilled=事故自动蒸馏 seed=初始化种子 | — |
| source_incident | character varying(48) | 否 | ORM：'' | 来源事故ID | — |

**数据库约束**

- `monitor_alertcase_case_id_key`。 `UNIQUE (case_id)`
- `monitor_alertcase_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_ale_db_type_a48ee8_idx`。 `CREATE INDEX monitor_ale_db_type_a48ee8_idx ON public.monitor_alertcase USING btree (db_type, severity)`
- `monitor_alertcase_case_id_0cfa6a83_like`。 `CREATE INDEX monitor_alertcase_case_id_0cfa6a83_like ON public.monitor_alertcase USING btree (case_id varchar_pattern_ops)`
- `monitor_alertcase_source_dc5447e4`。 `CREATE INDEX monitor_alertcase_source_dc5447e4 ON public.monitor_alertcase USING btree (source)`
- `monitor_alertcase_source_dc5447e4_like`。 `CREATE INDEX monitor_alertcase_source_dc5447e4_like ON public.monitor_alertcase USING btree (source varchar_pattern_ops)`
- `monitor_alertcase_source_incident_3e3aa3d3`。 `CREATE INDEX monitor_alertcase_source_incident_3e3aa3d3 ON public.monitor_alertcase USING btree (source_incident)`
- `monitor_alertcase_source_incident_3e3aa3d3_like`。 `CREATE INDEX monitor_alertcase_source_incident_3e3aa3d3_like ON public.monitor_alertcase USING btree (source_incident varchar_pattern_ops)`

### monitor_alertcasecommand

告警案例操作命令

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | text | 否 | — | 案例中用于验证或处置的命令 | — |
| case_id | bigint | 否 | — | 关联案例主键 | 外键 → monitor_alertcase.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_alertcasecom_case_id_ebbb6d47_fk_monitor_a`。 `FOREIGN KEY (case_id) REFERENCES monitor_alertcase(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_alertcasecommand_case_id_value_0c779a8d_uniq`。 `UNIQUE (case_id, value)`
- `monitor_alertcasecommand_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_alertcasecommand_case_id_ebbb6d47`。 `CREATE INDEX monitor_alertcasecommand_case_id_ebbb6d47 ON public.monitor_alertcasecommand USING btree (case_id)`

### monitor_alertcasereference

告警案例引用资料

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | text | 否 | — | 案例的参考资料或引用 | — |
| case_id | bigint | 否 | — | 关联案例主键 | 外键 → monitor_alertcase.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_alertcaseref_case_id_43c21547_fk_monitor_a`。 `FOREIGN KEY (case_id) REFERENCES monitor_alertcase(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_alertcasereference_case_id_value_eb388de6_uniq`。 `UNIQUE (case_id, value)`
- `monitor_alertcasereference_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_alertcasereference_case_id_43c21547`。 `CREATE INDEX monitor_alertcasereference_case_id_43c21547 ON public.monitor_alertcasereference USING btree (case_id)`

### monitor_alertcasetag

告警案例标签

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | character varying(50) | 否 | — | 案例标签文本 | — |
| case_id | bigint | 否 | — | 关联案例主键 | 外键 → monitor_alertcase.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_alertcasetag_case_id_9aa0095a_fk_monitor_alertcase_id`。 `FOREIGN KEY (case_id) REFERENCES monitor_alertcase(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_alertcasetag_case_id_value_24d47e2c_uniq`。 `UNIQUE (case_id, value)`
- `monitor_alertcasetag_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_alertcasetag_case_id_9aa0095a`。 `CREATE INDEX monitor_alertcasetag_case_id_9aa0095a ON public.monitor_alertcasetag USING btree (case_id)`

### monitor_alertlog

告警日志

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| alert_type | character varying(50) | 否 | — | 告警类型 | 枚举 down（实例 DOWN/UP）、tablespace（表空间容量）、connection（连接数使用率）、lock（锁等待）、baseline（基线偏离） |
| metric_key | character varying(100) | 否 | ORM：'' | 指标键 | — |
| severity | character varying(20) | 否 | ORM：'warning' | 严重程度 | — |
| title | character varying(200) | 否 | — | 告警标题 | — |
| description | text | 否 | — | 告警详情 | — |
| status | character varying(20) | 否 | ORM：'active' | 状态 | 枚举 active（活跃）、acknowledged（已确认）、resolved（已恢复）、superseded（历史重复记录） |
| last_notified_at | timestamp with time zone | 否 | ORM：now() | 最后通知时间 | — |
| resolved_at | timestamp with time zone | 是 | — | 恢复时间 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 首次告警时间 | — |
| config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |
| related_ticket_id | bigint | 是 | — | 关联工单 | 外键 → monitor_auditlog.id；ORM 删除行为 SET_NULL |
| acknowledged_at | timestamp with time zone | 是 | — | 值班员确认知晓的时间 | — |
| acknowledged_by | character varying(150) | 否 | ORM：'' | 确认告警的操作者账号 | — |
| recovery_evidence | jsonb | 否 | ORM：dict() | 告警恢复采样与核验依据 | — |

**数据库约束**

- `monitor_alertlog_config_id_e6d04b90_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_alertlog_pkey`。 `PRIMARY KEY (id)`
- `monitor_alertlog_related_ticket_id_71d7bb72_fk_monitor_a`。 `FOREIGN KEY (related_ticket_id) REFERENCES monitor_auditlog(id) DEFERRABLE INITIALLY DEFERRED`

**附加索引**

- `monitor_ale_config__438e96_idx`。 `CREATE INDEX monitor_ale_config__438e96_idx ON public.monitor_alertlog USING btree (config_id, alert_type, metric_key, status)`
- `monitor_alertlog_config_id_e6d04b90`。 `CREATE INDEX monitor_alertlog_config_id_e6d04b90 ON public.monitor_alertlog USING btree (config_id)`
- `monitor_alertlog_related_ticket_id_71d7bb72`。 `CREATE INDEX monitor_alertlog_related_ticket_id_71d7bb72 ON public.monitor_alertlog USING btree (related_ticket_id)`
- `uniq_unresolved_alert_per_metric`。 `CREATE UNIQUE INDEX uniq_unresolved_alert_per_metric ON public.monitor_alertlog USING btree (config_id, alert_type, metric_key) WHERE ((status)::text = ANY ((ARRAY['active'::character varying, 'acknowledged'::character varying])::text[]))`

### monitor_alertnotificationlog

告警通知日志

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| channel | character varying(20) | 否 | — | 通知渠道 | 枚举 email（邮件）、dingtalk（钉钉）、wecom（企业微信）、sms（短信） |
| status | character varying(20) | 否 | — | 发送状态 | 枚举 success（发送成功）、failed（发送失败）、skipped（跳过） |
| error_message | text | 是 | — | 错误信息 | — |
| send_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 发送时间 | — |
| alert_id | bigint | 否 | — | 告警 | 外键 → monitor_alertlog.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_alertnotific_alert_id_7f017546_fk_monitor_a`。 `FOREIGN KEY (alert_id) REFERENCES monitor_alertlog(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_alertnotificationlog_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_alertnotificationlog_alert_id_7f017546`。 `CREATE INDEX monitor_alertnotificationlog_alert_id_7f017546 ON public.monitor_alertnotificationlog USING btree (alert_id)`

### monitor_alertsilencewindow

告警静默窗口

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(100) | 否 | — | 静默窗口名称 | — |
| alert_type | character varying(50) | 否 | ORM：'' | 告警类型。为空表示所有类型 | — |
| start_time | time without time zone | 否 | — | 开始时间 | — |
| end_time | time without time zone | 否 | — | 结束时间 | — |
| weekdays | character varying(20) | 否 | ORM：'1,2,3,4,5,6,7' | 星期几。逗号分隔，1=周一,7=周日 | — |
| start_datetime | timestamp with time zone | 是 | — | 精确开始时间 | — |
| end_datetime | timestamp with time zone | 是 | — | 精确结束时间 | — |
| is_active | boolean | 否 | ORM：True | 是否启用 | — |
| reason | text | 是 | — | 静默原因 | — |
| created_by | character varying(100) | 是 | — | 创建人 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| config_id | bigint | 是 | — | 数据库。为空表示全局静默 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_alertsilence_config_id_2b781ba6_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_alertsilencewindow_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_alertsilencewindow_config_id_2b781ba6`。 `CREATE INDEX monitor_alertsilencewindow_config_id_2b781ba6 ON public.monitor_alertsilencewindow USING btree (config_id)`

### monitor_alerttemplate

告警模板组

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(100) | 否 | — | 模板名称。例如：生产库-严格、测试库-宽松 | — |
| db_type | character varying(20) | 否 | — | 数据库类型 | 枚举 oracle（Oracle）、mysql（MySQL）、redis（Redis）、pgsql（PostgreSQL）、mongo（MongoDB）、dm（达梦数据库）、gbase（Gbase 8a）、tdsql（TDSQL） |
| is_default | boolean | 否 | ORM：False | 是否为默认模板 | — |
| description | text | 是 | — | 模板描述 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `monitor_alerttemplate_name_db_type_718d76c8_uniq`。 `UNIQUE (name, db_type)`
- `monitor_alerttemplate_pkey`。 `PRIMARY KEY (id)`

### monitor_alertthresholdtemplate

告警阈值规则

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| db_type | character varying(20) | 否 | — | 数据库类型 | 枚举 oracle（Oracle）、mysql（MySQL）、redis（Redis）、pgsql（PostgreSQL）、mongo（MongoDB）、dm（达梦数据库）、gbase（Gbase 8a）、tdsql（TDSQL） |
| metric_key | character varying(100) | 否 | — | 指标键 | — |
| display_name | character varying(100) | 否 | — | 指标显示名 | — |
| rule_type | character varying(30) | 否 | ORM：'threshold' | 规则类型 | 枚举 threshold（固定阈值）、baseline_amplitude（基线振幅） |
| direction | character varying(10) | 否 | ORM：'up' | 触发方向 | 枚举 up（上升触发）、down（下降触发）、both（双向触发） |
| warn_threshold | double precision | 是 | — | 一级告警阈值(warning) | — |
| error_threshold | double precision | 是 | — | 二级告警阈值(error) | — |
| critical_threshold | double precision | 是 | — | 三级告警阈值(critical) | — |
| warn_amplitude_pct | double precision | 是 | — | 一级振幅阈值(%) warning | — |
| error_amplitude_pct | double precision | 是 | — | 二级振幅阈值(%) error | — |
| critical_amplitude_pct | double precision | 是 | — | 三级振幅阈值(%) critical | — |
| unit | character varying(20) | 是 | — | 单位 | — |
| is_enabled | boolean | 否 | ORM：True | 是否启用 | — |
| description | text | 是 | — | 描述 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| template_id | bigint | 是 | — | 所属模板组 | 外键 → monitor_alerttemplate.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_alertthresho_template_id_b60c3534_fk_monitor_a`。 `FOREIGN KEY (template_id) REFERENCES monitor_alerttemplate(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_alertthresholdte_template_id_metric_key_4d96f203_uniq`。 `UNIQUE (template_id, metric_key)`
- `monitor_alertthresholdtemplate_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_alertthresholdtemplate_template_id_b60c3534`。 `CREATE INDEX monitor_alertthresholdtemplate_template_id_b60c3534 ON public.monitor_alertthresholdtemplate USING btree (template_id)`

### monitor_approvalrecord

审批记录

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| step_order | integer | 否 | — | 步骤顺序 | — |
| approver | character varying(100) | 否 | — | 审批人 | — |
| approver_role | character varying(50) | 否 | — | 审批角色 | — |
| action | character varying(20) | 否 | — | 审批动作 | 枚举 approve（批准）、reject（拒绝）、comment（评论） |
| comment | text | 是 | — | 审批意见 | — |
| action_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 审批时间 | — |
| audit_log_id | bigint | 否 | — | 工单 | 外键 → monitor_auditlog.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_approvalreco_audit_log_id_afb89443_fk_monitor_a`。 `FOREIGN KEY (audit_log_id) REFERENCES monitor_auditlog(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_approvalrecord_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_approvalrecord_audit_log_id_afb89443`。 `CREATE INDEX monitor_approvalrecord_audit_log_id_afb89443 ON public.monitor_approvalrecord USING btree (audit_log_id)`

### monitor_approvalstep

审批步骤

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| risk_level | character varying(20) | 否 | — | 风险等级 | 枚举 low（低风险）、medium（中风险）、high（高风险）、critical（极高风险） |
| step_order | integer | 否 | — | 步骤顺序。从1开始 | — |
| approver_role | character varying(50) | 否 | — | 审批角色。如 admin, supervisor | — |
| description | character varying(200) | 是 | — | 步骤描述 | — |
| is_required | boolean | 否 | ORM：True | 是否必须 | — |

**数据库约束**

- `monitor_approvalstep_pkey`。 `PRIMARY KEY (id)`
- `monitor_approvalstep_risk_level_step_order_7bc6a371_uniq`。 `UNIQUE (risk_level, step_order)`

### monitor_auditlog

运维操作审计

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| action_type | character varying(50) | 否 | — | 操作类型 | 枚举 KILL_SESSION（终止会话）、RESIZE_DATAFILE（扩容数据文件）、ADD_DATAFILE（添加数据文件）、DROP_INDEX（删除索引）、PURGE_TABLE（清理表数据）、REBALANCE_SHARD（分片重平衡）、EXECUTE_SQL（执行自定义 SQL）、API_READ（API 读取）、API_CREATE（API 创建）、API_UPDATE（API 更新）、API_DELETE（API 删除） |
| description | text | 否 | — | 操作描述 | — |
| sql_command | text | 否 | — | 治理操作关联的 SQL 或摘要，API 访问审计不保存请求正文 | — |
| risk_level | character varying(20) | 否 | ORM：'medium' | 风险等级 | 枚举 low（低风险）、medium（中风险）、high（高风险）、critical（极高风险） |
| rollback_command | text | 是 | — | 回滚命令 | — |
| status | character varying(20) | 否 | ORM：'pending' | 状态 | 枚举 pending（待执行）、approved（已批准）、executing（执行中）、success（执行成功）、failed（执行失败）、rejected（已拒绝）、cancelled（已取消） |
| approver | character varying(100) | 是 | — | 审批人 | — |
| approve_time | timestamp with time zone | 是 | — | 审批时间 | — |
| executor | character varying(100) | 是 | — | 执行人 | — |
| execute_time | timestamp with time zone | 是 | — | 执行时间 | — |
| execution_result | text | 是 | — | 执行结果 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| config_id | bigint | 是 | — | 数据库。平台级操作（登录/用户/角色）无关联实例，可为空 | 外键 → monitor_databaseconfig.id；ORM 删除行为 SET_NULL |
| related_log_id | bigint | 是 | — | 关联监控日志 | 外键 → monitor_monitorlog.id；ORM 删除行为 SET_NULL |
| execution_context | jsonb | 是 | — | 执行上下文 | — |
| execution_evidence | jsonb | 是 | — | 执行证据 | — |
| triggered_by_alert_id | bigint | 是 | — | 触发告警 | 外键 → monitor_alertlog.id；ORM 删除行为 SET_NULL |
| incident_id | bigint | 是 | — | 关联事故编号 | 外键 → monitor_incident.id；ORM 删除行为 SET_NULL |
| original_config_id | bigint | 是 | — | 原纳管实例编号，实例删除后仍用于历史追溯 | — |

**数据库约束**

- `monitor_auditlog_config_id_f5e1cca6_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_auditlog_incident_id_e1a71fff_fk_monitor_incident_id`。 `FOREIGN KEY (incident_id) REFERENCES monitor_incident(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_auditlog_original_config_id_check`。 `CHECK ((original_config_id >= 0))`
- `monitor_auditlog_pkey`。 `PRIMARY KEY (id)`
- `monitor_auditlog_related_log_id_faf49d00_fk_monitor_m`。 `FOREIGN KEY (related_log_id) REFERENCES monitor_monitorlog(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_auditlog_triggered_by_alert_i_c1e469e6_fk_monitor_a`。 `FOREIGN KEY (triggered_by_alert_id) REFERENCES monitor_alertlog(id) DEFERRABLE INITIALLY DEFERRED`

**附加索引**

- `monitor_auditlog_config_id_f5e1cca6`。 `CREATE INDEX monitor_auditlog_config_id_f5e1cca6 ON public.monitor_auditlog USING btree (config_id)`
- `monitor_auditlog_incident_id_e1a71fff`。 `CREATE INDEX monitor_auditlog_incident_id_e1a71fff ON public.monitor_auditlog USING btree (incident_id)`
- `monitor_auditlog_related_log_id_faf49d00`。 `CREATE INDEX monitor_auditlog_related_log_id_faf49d00 ON public.monitor_auditlog USING btree (related_log_id)`
- `monitor_auditlog_triggered_by_alert_id_c1e469e6`。 `CREATE INDEX monitor_auditlog_triggered_by_alert_id_c1e469e6 ON public.monitor_auditlog USING btree (triggered_by_alert_id)`

### monitor_baselinemodel

基线模型

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| metric_key | character varying(100) | 否 | — | 指标键 | — |
| time_slot | integer | 否 | — | 时间槽。0-167（星期几×24 + 小时） | — |
| sample_count | integer | 否 | ORM：0 | 样本数 | — |
| mean | double precision | 否 | ORM：0.0 | 均值 | — |
| std | double precision | 否 | ORM：0.0 | 标准差 | — |
| p90 | double precision | 否 | ORM：0.0 | 第九十分位值 | — |
| p95 | double precision | 否 | ORM：0.0 | 第九十五分位值 | — |
| p99 | double precision | 否 | ORM：0.0 | 第九十九分位值 | — |
| normal_min | double precision | 否 | ORM：0.0 | 正常下限 | — |
| normal_max | double precision | 否 | ORM：0.0 | 正常上限 | — |
| data_sufficient | boolean | 否 | ORM：False | 数据充分 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_baselinemode_config_id_40f1b375_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_baselinemodel_config_id_metric_key_tim_d073cd89_uniq`。 `UNIQUE (config_id, metric_key, time_slot)`
- `monitor_baselinemodel_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_bas_config__da5dac_idx`。 `CREATE INDEX monitor_bas_config__da5dac_idx ON public.monitor_baselinemodel USING btree (config_id, metric_key, time_slot)`
- `monitor_baselinemodel_config_id_40f1b375`。 `CREATE INDEX monitor_baselinemodel_config_id_40f1b375 ON public.monitor_baselinemodel USING btree (config_id)`

### monitor_biadimension

业务影响评估维度

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | character varying(50) | 否 | — | 纳入评估的业务影响维度 | — |
| assessment_id | bigint | 否 | — | 关联业务影响评估主键 | 外键 → monitor_businessimpactassessment.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_biadimension_assessment_id_a79a8554_fk_monitor_b`。 `FOREIGN KEY (assessment_id) REFERENCES monitor_businessimpactassessment(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_biadimension_assessment_id_value_557e5210_uniq`。 `UNIQUE (assessment_id, value)`
- `monitor_biadimension_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_biadimension_assessment_id_a79a8554`。 `CREATE INDEX monitor_biadimension_assessment_id_a79a8554 ON public.monitor_biadimension USING btree (assessment_id)`

### monitor_biasystem

业务影响评估涉及系统

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| seq | integer | 否 | ORM：0 | 同一父记录内的步骤顺序号 | — |
| payload | jsonb | 否 | ORM：dict() | 该条目的结构化内容 | — |
| assessment_id | bigint | 否 | — | 关联业务影响评估主键 | 外键 → monitor_businessimpactassessment.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_biasystem_assessment_id_7f35db99_fk_monitor_b`。 `FOREIGN KEY (assessment_id) REFERENCES monitor_businessimpactassessment(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_biasystem_assessment_id_seq_ac6d2e26_uniq`。 `UNIQUE (assessment_id, seq)`
- `monitor_biasystem_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_biasystem_assessment_id_7f35db99`。 `CREATE INDEX monitor_biasystem_assessment_id_7f35db99 ON public.monitor_biasystem USING btree (assessment_id)`

### monitor_businessimpactassessment

业务影响评估

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| overall_severity | character varying(20) | 否 | — | 综合严重度 | 枚举 fatal（致命）、severe（严重）、moderate（中等）、minor（轻微）、none（无影响） |
| health_score_before | double precision | 否 | — | 健康度评估前 | — |
| health_score_after | double precision | 否 | — | 健康度评估后 | — |
| critical_systems_affected | integer | 否 | ORM：0 | 核心系统受影响数 | — |
| estimated_loss_per_minute | double precision | 否 | ORM：0.0 | 估算损失(元/分钟) | — |
| estimated_loss_per_hour | double precision | 否 | ORM：0.0 | 估算损失(元/小时) | — |
| sla_breach_risk | character varying(20) | 否 | ORM：'low' | SLA违约风险 | — |
| detail | jsonb | 否 | ORM：dict() | 详细评估数据 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| alert_id | bigint | 是 | — | 关联告警 | 外键 → monitor_alertlog.id；ORM 删除行为 CASCADE |
| db_config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_businessimpa_alert_id_33b672f6_fk_monitor_a`。 `FOREIGN KEY (alert_id) REFERENCES monitor_alertlog(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_businessimpa_db_config_id_d6c198f4_fk_monitor_d`。 `FOREIGN KEY (db_config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_businessimpactassessment_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_businessimpactassessment_alert_id_33b672f6`。 `CREATE INDEX monitor_businessimpactassessment_alert_id_33b672f6 ON public.monitor_businessimpactassessment USING btree (alert_id)`
- `monitor_businessimpactassessment_db_config_id_d6c198f4`。 `CREATE INDEX monitor_businessimpactassessment_db_config_id_d6c198f4 ON public.monitor_businessimpactassessment USING btree (db_config_id)`

### monitor_businesssystem

业务系统

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(100) | 否 | — | 业务系统名称 | — |
| importance | character varying(20) | 否 | ORM：'normal' | 重要程度 | 枚举 critical（核心）、important（重要）、normal（一般） |
| owner | character varying(100) | 是 | — | 负责人 | — |
| contact | character varying(200) | 是 | — | 联系方式 | — |
| description | text | 是 | — | 描述 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `monitor_businesssystem_pkey`。 `PRIMARY KEY (id)`

### monitor_businesssystem_databases

业务系统与纳管实例关联

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| businesssystem_id | bigint | 否 | — | 关联业务系统主键 | 外键 → monitor_businesssystem.id；ORM 删除行为 CASCADE |
| databaseconfig_id | bigint | 否 | — | 关联纳管实例配置主键 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_businesssyst_businesssystem_id_00bedde2_fk_monitor_b`。 `FOREIGN KEY (businesssystem_id) REFERENCES monitor_businesssystem(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_businesssyst_databaseconfig_id_235f54fc_fk_monitor_d`。 `FOREIGN KEY (databaseconfig_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_businesssystem_d_businesssystem_id_databa_72b327f7_uniq`。 `UNIQUE (businesssystem_id, databaseconfig_id)`
- `monitor_businesssystem_databases_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_businesssystem_databases_businesssystem_id_00bedde2`。 `CREATE INDEX monitor_businesssystem_databases_businesssystem_id_00bedde2 ON public.monitor_businesssystem_databases USING btree (businesssystem_id)`
- `monitor_businesssystem_databases_databaseconfig_id_235f54fc`。 `CREATE INDEX monitor_businesssystem_databases_databaseconfig_id_235f54fc ON public.monitor_businesssystem_databases USING btree (databaseconfig_id)`

### monitor_causaledge

因果边

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| cause_metric | character varying(64) | 否 | — | 因指标 | — |
| effect_metric | character varying(64) | 否 | — | 果指标 | — |
| lag_minutes | integer | 否 | ORM：5 | 滞后(分) | — |
| strength | double precision | 否 | ORM：0.0 | 强度(相关系数) | — |
| sample_days | integer | 否 | ORM：7 | 样本天数 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_causaledge_config_id_8ae080a9_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_causaledge_pkey`。 `PRIMARY KEY (id)`
- `uniq_causal_cfg_cause_effect`。 `UNIQUE (config_id, cause_metric, effect_metric)`

**附加索引**

- `monitor_causaledge_config_id_8ae080a9`。 `CREATE INDEX monitor_causaledge_config_id_8ae080a9 ON public.monitor_causaledge USING btree (config_id)`

### monitor_changeevent

变更事件

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| source | character varying(16) | 否 | — | 来源 | 枚举 config_drift（参数漂移）、ddl（DDL变更）、manual（人工登记）、audit（审计提取） |
| change_type | character varying(40) | 否 | ORM：'' | 变更类型 | — |
| title | character varying(200) | 否 | — | 标题 | — |
| detail | jsonb | 否 | ORM：dict() | 详情。如 {param, old, new} 或 {ddl_text} | — |
| operator | character varying(50) | 否 | ORM：'' | 操作人 | — |
| dedup_key | character varying(64) | 否 | — | 去重键 | 唯一 |
| occurred_at | timestamp with time zone | 否 | — | 发生时间 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 入库时间 | — |
| config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_changeevent_config_id_39f4d050_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_changeevent_dedup_key_key`。 `UNIQUE (dedup_key)`
- `monitor_changeevent_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_cha_config__5db899_idx`。 `CREATE INDEX monitor_cha_config__5db899_idx ON public.monitor_changeevent USING btree (config_id, occurred_at)`
- `monitor_changeevent_config_id_39f4d050`。 `CREATE INDEX monitor_changeevent_config_id_39f4d050 ON public.monitor_changeevent USING btree (config_id)`
- `monitor_changeevent_dedup_key_439d3e22_like`。 `CREATE INDEX monitor_changeevent_dedup_key_439d3e22_like ON public.monitor_changeevent USING btree (dedup_key varchar_pattern_ops)`
- `monitor_changeevent_occurred_at_7c053d55`。 `CREATE INDEX monitor_changeevent_occurred_at_7c053d55 ON public.monitor_changeevent USING btree (occurred_at)`
- `monitor_changeevent_source_f808e43d`。 `CREATE INDEX monitor_changeevent_source_f808e43d ON public.monitor_changeevent USING btree (source)`
- `monitor_changeevent_source_f808e43d_like`。 `CREATE INDEX monitor_changeevent_source_f808e43d_like ON public.monitor_changeevent USING btree (source varchar_pattern_ops)`

### monitor_componentheartbeat

组件心跳

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| component | character varying(32) | 否 | — | 组件 | 枚举 collector（指标采集器）、sentinel（哨兵/ASH采样）、pipeline（事件流水线消费者）、notifier（通知发送器） |
| instance | character varying(128) | 否 | — | 实例标识。hostname:pid，区分多副本部署 | — |
| last_beat_at | timestamp with time zone | 否 | — | 最后心跳时间 | — |
| status | character varying(8) | 否 | ORM：'up' | 状态 | 枚举 up（正常）、down（失联） |
| meta | jsonb | 否 | ORM：dict() | 附加信息。如采集实例数、队列积压等，仅供展示 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 首次上报 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `monitor_componentheartbeat_component_instance_d37056b6_uniq`。 `UNIQUE (component, instance)`
- `monitor_componentheartbeat_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_com_status_cb6cc3_idx`。 `CREATE INDEX monitor_com_status_cb6cc3_idx ON public.monitor_componentheartbeat USING btree (status, last_beat_at)`
- `monitor_componentheartbeat_last_beat_at_d9f3b58e`。 `CREATE INDEX monitor_componentheartbeat_last_beat_at_d9f3b58e ON public.monitor_componentheartbeat USING btree (last_beat_at)`

### monitor_databasealertoverride

数据库告警配置覆盖

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| db_config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |
| metric_key | character varying(100) | 否 | — | 指标键 | — |
| rule_type | character varying(30) | 是 | — | 规则类型覆盖 | 枚举 threshold（固定阈值）、baseline_amplitude（基线振幅） |
| direction | character varying(10) | 是 | — | 触发方向覆盖 | 枚举 up（上升触发）、down（下降触发）、both（双向触发） |
| warn_threshold | double precision | 是 | — | 一级告警阈值覆盖 | — |
| error_threshold | double precision | 是 | — | 二级告警阈值覆盖 | — |
| critical_threshold | double precision | 是 | — | 三级告警阈值覆盖 | — |
| warn_amplitude_pct | double precision | 是 | — | 一级振幅阈值覆盖(%) | — |
| error_amplitude_pct | double precision | 是 | — | 二级振幅阈值覆盖(%) | — |
| critical_amplitude_pct | double precision | 是 | — | 三级振幅阈值覆盖(%) | — |
| is_enabled | boolean | 否 | ORM：True | 是否启用 | — |
| note | text | 是 | — | 备注 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `monitor_databasealer_db_config_id_618e3135_fk_monitor_d`。 `FOREIGN KEY (db_config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_databasealertove_db_config_id_metric_key_bc7f0392_uniq`。 `UNIQUE (db_config_id, metric_key)`
- `monitor_databasealertoverride_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_databasealertoverride_db_config_id_618e3135`。 `CREATE INDEX monitor_databasealertoverride_db_config_id_618e3135 ON public.monitor_databasealertoverride USING btree (db_config_id)`

### monitor_databaseconfig

数据库配置

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(100) | 否 | — | 连接别名。例如: 核心交易库_主节点 | — |
| db_type | character varying(20) | 否 | — | 数据库类型 | 枚举 oracle（Oracle）、mysql（MySQL）、redis（Redis）、pgsql（PostgreSQL）、mongo（MongoDB）、dm（达梦数据库）、gbase（Gbase 8a）、tdsql（TDSQL） |
| host | character varying(100) | 否 | — | IP地址 | — |
| port | integer | 否 | — | 端口号 | — |
| username | character varying(100) | 否 | — | 用户名 | — |
| password | character varying(512) | 否 | — | 目标库密码密文，旧数据可在受控窗口通过轮换或迁移加密 | — |
| is_active | boolean | 否 | ORM：True | 是否开启监控 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| service_name | character varying(100) | 是 | — | 服务名/SID。Oracle必填服务名，其他库可留空 | — |
| password_changed_at | timestamp with time zone | 是 | — | 密码最后修改时间 | — |
| password_expiry_days | integer | 否 | ORM：90 | 密码过期天数。默认90天，0表示不过期 | — |
| cpu_cores | integer | 是 | — | CPU核数 | — |
| autonomy_level | integer | 是 | — | 自治等级。留空表示跟随全局默认; 0-3 逐级放权 | — |
| collect_interval_sec | integer | 否 | ORM：60 | 指标采集周期(秒)。默认60秒 (支持10s-3600s) | — |
| template_name | character varying(64) | 否 | ORM：'' | 配置模板名称。如 standard_oracle / high_frequency_mysql | — |
| regional_collector | character varying(64) | 否 | ORM：'' | 区域采集器标识，留空使用中心采集 | — |
| regional_epoch | uuid | 是 | — | 当前区域采集分配批次，重新分配时轮换 | — |

**数据库约束**

- `monitor_databaseconfig_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_databaseconfig_regional_collector_904fc4e8`。 `CREATE INDEX monitor_databaseconfig_regional_collector_904fc4e8 ON public.monitor_databaseconfig USING btree (regional_collector)`
- `monitor_databaseconfig_regional_collector_904fc4e8_like`。 `CREATE INDEX monitor_databaseconfig_regional_collector_904fc4e8_like ON public.monitor_databaseconfig USING btree (regional_collector varchar_pattern_ops)`

### monitor_databasemetricprofile

实例画像基线

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| profile_type | character varying(32) | 否 | ORM：'mixed' | 负载分类 | 枚举 oltp（高频联机交易 OLTP）、olap（分析统计报表 OLAP）、mixed（混合负载 MIXED）、batch（夜间批处理 BATCH） |
| cpu_cores | integer | 是 | — | CPU核数 | — |
| memory_gb | numeric(8,2) | 是 | — | 内存(GB) | — |
| data_disk_gb | numeric(10,2) | 是 | — | 磁盘空间(GB) | — |
| max_qps | integer | 否 | ORM：0 | 峰值QPS | — |
| peak_hours_json | jsonb | 否 | ORM：list() | 高峰时间段(0-23) | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| config_id | bigint | 否 | — | 数据库配置 | 唯一；外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_databasemetr_config_id_cbd2e182_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_databasemetricprofile_config_id_key`。 `UNIQUE (config_id)`
- `monitor_databasemetricprofile_pkey`。 `PRIMARY KEY (id)`

### monitor_databasetemplateassignment

数据库模板分配

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| assigned_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 分配时间 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| note | text | 是 | — | 备注 | — |
| db_config_id | bigint | 否 | — | 数据库 | 唯一；外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |
| template_id | bigint | 是 | — | 使用的模板组 | 外键 → monitor_alerttemplate.id；ORM 删除行为 SET_NULL |

**数据库约束**

- `monitor_databasetemp_db_config_id_04677320_fk_monitor_d`。 `FOREIGN KEY (db_config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_databasetemp_template_id_c15dbd62_fk_monitor_a`。 `FOREIGN KEY (template_id) REFERENCES monitor_alerttemplate(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_databasetemplateassignment_db_config_id_key`。 `UNIQUE (db_config_id)`
- `monitor_databasetemplateassignment_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_databasetemplateassignment_template_id_c15dbd62`。 `CREATE INDEX monitor_databasetemplateassignment_template_id_c15dbd62 ON public.monitor_databasetemplateassignment USING btree (template_id)`

### monitor_databasetopology

数据库拓扑

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| role | character varying(20) | 否 | ORM：'single' | 角色 | 枚举 primary（主库）、standby（备库）、rac_node（RAC节点）、dsc_node（DSC节点）、single（单机） |
| topology_type | character varying(20) | 否 | ORM：'single' | 拓扑类型 | 枚举 primary_standby（主从）、rac（RAC）、adg（Active Data Guard）、mha（MHA）、dsc（DSC集群）、dts（DTS复制）、single（单机） |
| cluster_name | character varying(100) | 否 | ORM：'' | 集群名称 | — |
| sync_mode | character varying(20) | 否 | ORM：'' | 同步模式 | 枚举 sync（同步）、async（异步）、semi_sync（半同步）、（未知） |
| lag_seconds | double precision | 是 | — | 延迟秒数 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| db_config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_databasetopo_db_config_id_2b596d65_fk_monitor_d`。 `FOREIGN KEY (db_config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_databasetopology_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_databasetopology_db_config_id_2b596d65`。 `CREATE INDEX monitor_databasetopology_db_config_id_2b596d65 ON public.monitor_databasetopology USING btree (db_config_id)`

### monitor_databasetopology_peer_databases

数据库拓扑与同组实例关联

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| databasetopology_id | bigint | 否 | — | 关联数据库拓扑主键 | 外键 → monitor_databasetopology.id；ORM 删除行为 CASCADE |
| databaseconfig_id | bigint | 否 | — | 关联纳管实例配置主键 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_databasetopo_databaseconfig_id_80a1b97f_fk_monitor_d`。 `FOREIGN KEY (databaseconfig_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_databasetopo_databasetopology_id_c41dee33_fk_monitor_d`。 `FOREIGN KEY (databasetopology_id) REFERENCES monitor_databasetopology(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_databasetopology_databasetopology_id_data_f1158bcb_uniq`。 `UNIQUE (databasetopology_id, databaseconfig_id)`
- `monitor_databasetopology_peer_databases_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_databasetopology_p_databaseconfig_id_80a1b97f`。 `CREATE INDEX monitor_databasetopology_p_databaseconfig_id_80a1b97f ON public.monitor_databasetopology_peer_databases USING btree (databaseconfig_id)`
- `monitor_databasetopology_p_databasetopology_id_c41dee33`。 `CREATE INDEX monitor_databasetopology_p_databasetopology_id_c41dee33 ON public.monitor_databasetopology_peer_databases USING btree (databasetopology_id)`

### monitor_dbcollecttemplate

采集配置模板

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(100) | 否 | — | 模板名称。例如：Oracle 核心高频模板 | — |
| code | character varying(64) | 否 | — | 模板编码。如 oracle_core_high_freq | 唯一 |
| db_type | character varying(20) | 否 | — | 数据库类型 | 枚举 oracle（Oracle）、mysql（MySQL）、redis（Redis）、pgsql（PostgreSQL）、mongo（MongoDB）、dm（达梦数据库）、gbase（Gbase 8a）、tdsql（TDSQL） |
| default_port | integer | 否 | ORM：3306 | 推荐端口 | — |
| collect_interval_sec | integer | 否 | ORM：60 | 推荐采集周期(秒)。10-3600秒 | — |
| default_service_name | character varying(100) | 否 | ORM：'' | 默认服务名/SID | — |
| is_builtin | boolean | 否 | ORM：False | 是否为系统内置模板 | — |
| is_default | boolean | 否 | ORM：False | 是否为该类型默认模板 | — |
| description | text | 否 | ORM：'' | 模板描述 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| associated_alert_template_id | bigint | 是 | — | 推荐关联告警模板组 | 外键 → monitor_alerttemplate.id；ORM 删除行为 SET_NULL |

**数据库约束**

- `monitor_dbcollecttem_associated_alert_tem_86a68bc7_fk_monitor_a`。 `FOREIGN KEY (associated_alert_template_id) REFERENCES monitor_alerttemplate(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_dbcollecttemplate_code_key`。 `UNIQUE (code)`
- `monitor_dbcollecttemplate_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_dbcollecttemplate_associated_alert_template_id_86a68bc7`。 `CREATE INDEX monitor_dbcollecttemplate_associated_alert_template_id_86a68bc7 ON public.monitor_dbcollecttemplate USING btree (associated_alert_template_id)`
- `monitor_dbcollecttemplate_code_9a54e474_like`。 `CREATE INDEX monitor_dbcollecttemplate_code_9a54e474_like ON public.monitor_dbcollecttemplate USING btree (code varchar_pattern_ops)`

### monitor_event

事件

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| event_uid | character varying(32) | 否 | — | 事件UID | 唯一 |
| db_type | character varying(20) | 否 | — | 数据库类型 | — |
| source | character varying(20) | 否 | — | 来源 | 枚举 sentinel（哨兵）、collector（采集器）、baseline（基线）、ml（机器学习）、inspection（巡检） |
| signal | character varying(40) | 否 | — | 信号 | — |
| metric_key | character varying(100) | 否 | ORM：'' | 指标键 | — |
| value | double precision | 否 | ORM：0.0 | 值 | — |
| threshold | double precision | 否 | ORM：0.0 | 阈值 | — |
| severity | character varying(20) | 否 | — | 严重度 | 枚举 critical（严重）、error（错误）、warning（警告）、info（信息） |
| dedup_key | character varying(120) | 否 | — | 去重键 | — |
| occurred_at | timestamp with time zone | 否 | — | 发生时刻 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 入库时刻 | — |
| detail | jsonb | 否 | ORM：dict() | 证据 | — |
| config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |
| incident_id | bigint | 是 | — | 归属事故 | 外键 → monitor_incident.id；ORM 删除行为 SET_NULL |

**数据库约束**

- `monitor_event_config_id_bde75823_fk_monitor_databaseconfig_id`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_event_event_uid_key`。 `UNIQUE (event_uid)`
- `monitor_event_incident_id_8059be97_fk_monitor_incident_id`。 `FOREIGN KEY (incident_id) REFERENCES monitor_incident(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_event_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_eve_config__976bf6_idx`。 `CREATE INDEX monitor_eve_config__976bf6_idx ON public.monitor_event USING btree (config_id, signal, occurred_at)`
- `monitor_eve_dedup_k_e639e7_idx`。 `CREATE INDEX monitor_eve_dedup_k_e639e7_idx ON public.monitor_event USING btree (dedup_key, occurred_at)`
- `monitor_event_config_id_bde75823`。 `CREATE INDEX monitor_event_config_id_bde75823 ON public.monitor_event USING btree (config_id)`
- `monitor_event_dedup_key_209add8a`。 `CREATE INDEX monitor_event_dedup_key_209add8a ON public.monitor_event USING btree (dedup_key)`
- `monitor_event_dedup_key_209add8a_like`。 `CREATE INDEX monitor_event_dedup_key_209add8a_like ON public.monitor_event USING btree (dedup_key varchar_pattern_ops)`
- `monitor_event_event_uid_36c47d03_like`。 `CREATE INDEX monitor_event_event_uid_36c47d03_like ON public.monitor_event USING btree (event_uid varchar_pattern_ops)`
- `monitor_event_incident_id_8059be97`。 `CREATE INDEX monitor_event_incident_id_8059be97 ON public.monitor_event USING btree (incident_id)`
- `monitor_event_occurred_at_01bf91d1`。 `CREATE INDEX monitor_event_occurred_at_01bf91d1 ON public.monitor_event USING btree (occurred_at)`
- `monitor_event_severity_3f330d4d`。 `CREATE INDEX monitor_event_severity_3f330d4d ON public.monitor_event USING btree (severity)`
- `monitor_event_severity_3f330d4d_like`。 `CREATE INDEX monitor_event_severity_3f330d4d_like ON public.monitor_event USING btree (severity varchar_pattern_ops)`
- `monitor_event_signal_20226726`。 `CREATE INDEX monitor_event_signal_20226726 ON public.monitor_event USING btree (signal)`
- `monitor_event_signal_20226726_like`。 `CREATE INDEX monitor_event_signal_20226726_like ON public.monitor_event USING btree (signal varchar_pattern_ops)`

### monitor_healthscore

健康评分

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| score_date | date | 否 | — | 评分日期 | — |
| total_score | double precision | 否 | — | 总分 | — |
| availability_score | double precision | 否 | ORM：0.0 | 可用性得分 | — |
| capacity_score | double precision | 否 | ORM：0.0 | 容量得分 | — |
| performance_score | double precision | 否 | ORM：0.0 | 性能得分 | — |
| config_score | double precision | 否 | ORM：0.0 | 配置得分 | — |
| ops_score | double precision | 否 | ORM：0.0 | 运维得分 | — |
| grade | character varying(5) | 是 | — | 等级 | — |
| score_detail | jsonb | 是 | — | 评分详情 | — |
| config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_healthscore_config_id_d8b3745e_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_healthscore_config_id_score_date_4c560236_uniq`。 `UNIQUE (config_id, score_date)`
- `monitor_healthscore_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_healthscore_config_id_d8b3745e`。 `CREATE INDEX monitor_healthscore_config_id_d8b3745e ON public.monitor_healthscore USING btree (config_id)`

### monitor_incident

事故

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| incident_id | character varying(48) | 否 | — | 事故ID | 唯一 |
| db_type | character varying(20) | 否 | — | 数据库类型 | — |
| category | character varying(20) | 否 | — | 类别 | 枚举 availability（可用性）、lock（锁）、connection（连接）、capacity（容量）、replication（复制）、performance（性能）、config（配置）、other（其他） |
| title | character varying(200) | 否 | — | 标题 | — |
| priority | character varying(4) | 否 | — | 优先级 | 枚举 P1（P1）、P2（P2）、P3（P3）、P4（P4） |
| status | character varying(20) | 否 | ORM：'open' | 状态 | 枚举 open（待处理）、diagnosing（诊断中）、plan_ready（方案就绪）、executing（执行中）、verifying（验证中）、resolved（已解决）、closed（已关闭） |
| dedup_key | character varying(120) | 否 | — | 聚合键 | — |
| event_count | integer | 否 | ORM：1 | 事件数 | — |
| is_storm | boolean | 否 | ORM：False | 事件风暴 | — |
| is_flapping | boolean | 否 | ORM：False | 抖动 | — |
| occurred_at | timestamp with time zone | 否 | — | 发生时刻 | — |
| detected_at | timestamp with time zone | 是 | — | 发现时刻 | — |
| plan_ready_at | timestamp with time zone | 是 | — | 方案就位时刻 | — |
| acked_at | timestamp with time zone | 是 | — | 确认时刻 | — |
| acked_by | character varying(50) | 否 | ORM：'' | 确认人 | — |
| executing_at | timestamp with time zone | 是 | — | 执行时刻 | — |
| resolved_at | timestamp with time zone | 是 | — | 解决时刻 | — |
| closed_at | timestamp with time zone | 是 | — | 关闭时刻 | — |
| rca_result | jsonb | 否 | ORM：dict() | 根因诊断 | — |
| impact | jsonb | 否 | ORM：dict() | 影响评估 | — |
| health_snapshot | double precision | 否 | ORM：0.0 | 生成时健康分 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |
| problem_id | bigint | 是 | — | 关联问题 | 外键 → monitor_problem.id；ORM 删除行为 SET_NULL |
| handoff_at | timestamp with time zone | 是 | — | 事故交接登记时间 | — |
| handoff_by | character varying(150) | 否 | ORM：'' | 登记事故交接的账号 | — |
| next_step | character varying(500) | 否 | ORM：'' | 事故交接的下一项行动 | — |
| owner | character varying(150) | 否 | ORM：'' | 事故交接负责人账号 | — |

**数据库约束**

- `monitor_incident_config_id_655c0031_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_incident_incident_id_key`。 `UNIQUE (incident_id)`
- `monitor_incident_pkey`。 `PRIMARY KEY (id)`
- `monitor_incident_problem_id_e36a82fb_fk_monitor_problem_id`。 `FOREIGN KEY (problem_id) REFERENCES monitor_problem(id) DEFERRABLE INITIALLY DEFERRED`

**附加索引**

- `monitor_inc_config__6c0d33_idx`。 `CREATE INDEX monitor_inc_config__6c0d33_idx ON public.monitor_incident USING btree (config_id, category, status)`
- `monitor_inc_status_95275c_idx`。 `CREATE INDEX monitor_inc_status_95275c_idx ON public.monitor_incident USING btree (status, priority)`
- `monitor_incident_category_d470ece0`。 `CREATE INDEX monitor_incident_category_d470ece0 ON public.monitor_incident USING btree (category)`
- `monitor_incident_category_d470ece0_like`。 `CREATE INDEX monitor_incident_category_d470ece0_like ON public.monitor_incident USING btree (category varchar_pattern_ops)`
- `monitor_incident_config_id_655c0031`。 `CREATE INDEX monitor_incident_config_id_655c0031 ON public.monitor_incident USING btree (config_id)`
- `monitor_incident_dedup_key_74942de6`。 `CREATE INDEX monitor_incident_dedup_key_74942de6 ON public.monitor_incident USING btree (dedup_key)`
- `monitor_incident_dedup_key_74942de6_like`。 `CREATE INDEX monitor_incident_dedup_key_74942de6_like ON public.monitor_incident USING btree (dedup_key varchar_pattern_ops)`
- `monitor_incident_incident_id_f57f90a3_like`。 `CREATE INDEX monitor_incident_incident_id_f57f90a3_like ON public.monitor_incident USING btree (incident_id varchar_pattern_ops)`
- `monitor_incident_occurred_at_8c6da9bc`。 `CREATE INDEX monitor_incident_occurred_at_8c6da9bc ON public.monitor_incident USING btree (occurred_at)`
- `monitor_incident_priority_6665dd12`。 `CREATE INDEX monitor_incident_priority_6665dd12 ON public.monitor_incident USING btree (priority)`
- `monitor_incident_priority_6665dd12_like`。 `CREATE INDEX monitor_incident_priority_6665dd12_like ON public.monitor_incident USING btree (priority varchar_pattern_ops)`
- `monitor_incident_problem_id_e36a82fb`。 `CREATE INDEX monitor_incident_problem_id_e36a82fb ON public.monitor_incident USING btree (problem_id)`
- `monitor_incident_status_6e00ba9b`。 `CREATE INDEX monitor_incident_status_6e00ba9b ON public.monitor_incident USING btree (status)`
- `monitor_incident_status_6e00ba9b_like`。 `CREATE INDEX monitor_incident_status_6e00ba9b_like ON public.monitor_incident USING btree (status varchar_pattern_ops)`

### monitor_incidentcausechain

故障因果链节点

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| step_seq | integer | 否 | — | 步骤序号 | — |
| node_type | character varying(32) | 否 | — | 节点类型 | 枚举 CHANGE（变更事件/DDL）、SQL（SQL执行/全表扫）、RESOURCE（资源耗尽/水位）、LOCK（锁等待/阻塞源）、CLUSTER（集群节点/复制延迟） |
| node_name | character varying(128) | 否 | — | 节点名称 | — |
| description | text | 否 | — | 节点推理描述 | — |
| evidence_refs | jsonb | 否 | ORM：list() | 关联证据编号列表 | — |
| confidence | numeric(4,3) | 否 | ORM：1.0 | 置信度 | — |
| metric_snapshot | jsonb | 否 | ORM：dict() | 触发时指标快照 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| incident_id | bigint | 否 | — | 关联事故 | 外键 → monitor_incident.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_incidentcaus_incident_id_38d6b765_fk_monitor_i`。 `FOREIGN KEY (incident_id) REFERENCES monitor_incident(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_incidentcausechain_incident_id_step_seq_00832916_uniq`。 `UNIQUE (incident_id, step_seq)`
- `monitor_incidentcausechain_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_incidentcausechain_incident_id_38d6b765`。 `CREATE INDEX monitor_incidentcausechain_incident_id_38d6b765 ON public.monitor_incidentcausechain USING btree (incident_id)`

### monitor_incidentplan

事故候选处置计划

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| seq | integer | 否 | ORM：0 | 同一父记录内的步骤顺序号 | — |
| payload | jsonb | 否 | ORM：dict() | 该条目的结构化内容 | — |
| incident_id | bigint | 否 | — | 关联事故编号 | 外键 → monitor_incident.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_incidentplan_incident_id_97d6d9bb_fk_monitor_i`。 `FOREIGN KEY (incident_id) REFERENCES monitor_incident(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_incidentplan_incident_id_seq_200c18bc_uniq`。 `UNIQUE (incident_id, seq)`
- `monitor_incidentplan_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_incidentplan_incident_id_97d6d9bb`。 `CREATE INDEX monitor_incidentplan_incident_id_97d6d9bb ON public.monitor_incidentplan USING btree (incident_id)`

### monitor_inspectionfinding

巡检发现

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| item_code | character varying(64) | 否 | — | 巡检项ID | — |
| title | character varying(200) | 否 | — | 问题标题 | — |
| category | character varying(30) | 否 | — | 分类 | — |
| severity | character varying(20) | 否 | — | 严重程度 | — |
| risk_score | double precision | 否 | ORM：0.0 | 风险评分 | — |
| raw_data | jsonb | 否 | ORM：dict() | 原始检测数据 | — |
| threshold_violated | jsonb | 否 | ORM：dict() | 违反的阈值 | — |
| recommendation | text | 否 | ORM：'' | 修复建议 | — |
| auto_fixable | boolean | 否 | ORM：False | 是否可自动修复 | — |
| status | character varying(20) | 否 | ORM：'open' | 状态 | — |
| auto_fixed | boolean | 否 | ORM：False | 是否已自动修复 | — |
| fix_record | text | 否 | ORM：'' | 修复记录 | — |
| related_object | character varying(200) | 否 | ORM：'' | 关联对象 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| item_id | bigint | 是 | — | 巡检项 | 外键 → monitor_inspectionitem.id；ORM 删除行为 CASCADE |
| run_id | bigint | 否 | — | 巡检执行 | 外键 → monitor_inspectionrun.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_inspectionfi_item_id_26348009_fk_monitor_i`。 `FOREIGN KEY (item_id) REFERENCES monitor_inspectionitem(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_inspectionfi_run_id_f280f934_fk_monitor_i`。 `FOREIGN KEY (run_id) REFERENCES monitor_inspectionrun(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_inspectionfinding_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_ins_run_id_4c9be3_idx`。 `CREATE INDEX monitor_ins_run_id_4c9be3_idx ON public.monitor_inspectionfinding USING btree (run_id, severity)`
- `monitor_ins_status_aa6121_idx`。 `CREATE INDEX monitor_ins_status_aa6121_idx ON public.monitor_inspectionfinding USING btree (status)`
- `monitor_inspectionfinding_item_id_26348009`。 `CREATE INDEX monitor_inspectionfinding_item_id_26348009 ON public.monitor_inspectionfinding USING btree (item_id)`
- `monitor_inspectionfinding_run_id_f280f934`。 `CREATE INDEX monitor_inspectionfinding_run_id_f280f934 ON public.monitor_inspectionfinding USING btree (run_id)`

### monitor_inspectionissuepattern

巡检问题模式

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| pattern_signature | character varying(128) | 否 | — | 模式签名 | 唯一 |
| description | character varying(200) | 否 | — | 模式描述 | — |
| category | character varying(30) | 否 | — | 分类 | — |
| occurrence_count | integer | 否 | ORM：1 | 发生次数 | — |
| first_seen | timestamp with time zone | 否 | — | 首次发现 | — |
| last_seen | timestamp with time zone | 否 | — | 最近发现 | — |
| recommended_action | text | 否 | ORM：'' | 推荐处理 | — |
| auto_resolve_possible | boolean | 否 | ORM：False | 可自动修复 | — |
| severity | character varying(20) | 否 | ORM：'warn' | 典型严重度 | — |
| avg_risk_score | double precision | 否 | ORM：0.0 | 平均风险评分 | — |
| sample_item_id | character varying(64) | 否 | ORM：'' | 样本巡检项 | — |
| last_db_config_id | bigint | 是 | — | 最近发生数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 SET_NULL |

**数据库约束**

- `monitor_inspectionis_last_db_config_id_edbb8059_fk_monitor_d`。 `FOREIGN KEY (last_db_config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_inspectionissuepattern_pattern_signature_key`。 `UNIQUE (pattern_signature)`
- `monitor_inspectionissuepattern_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_inspectionissuepattern_last_db_config_id_edbb8059`。 `CREATE INDEX monitor_inspectionissuepattern_last_db_config_id_edbb8059 ON public.monitor_inspectionissuepattern USING btree (last_db_config_id)`
- `monitor_inspectionissuepattern_pattern_signature_9c5b29df_like`。 `CREATE INDEX monitor_inspectionissuepattern_pattern_signature_9c5b29df_like ON public.monitor_inspectionissuepattern USING btree (pattern_signature varchar_pattern_ops)`

### monitor_inspectionitem

巡检项定义

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| item_id | character varying(64) | 否 | — | 巡检项ID | 唯一 |
| title | character varying(200) | 否 | — | 巡检项标题 | — |
| category | character varying(30) | 否 | — | 分类 | 枚举 tablespace（表空间）、index（索引）、object（对象）、log（日志）、replication（复制）、cluster（集群）、task（自动任务）、performance（性能）、security（安全）、capacity（容量）、config（配置）、awr（AWR）、sequence（序列）、statistics（统计信息） |
| level | character varying(20) | 否 | — | 巡检级别 | 枚举 daily（日检）、weekly（周检）、monthly（月检） |
| severity | character varying(20) | 否 | ORM：'warn' | 默认严重度 | 枚举 info（信息）、warn（警告）、error（错误）、critical（严重） |
| description | text | 否 | ORM：'' | 描述 | — |
| detect_sql | text | 否 | ORM：'' | 检测SQL | — |
| detect_method | character varying(100) | 否 | ORM：'' | 检测方法。如 detect_high_blevel_index | — |
| threshold | jsonb | 否 | ORM：dict() | 阈值配置。如 {warn: 5, error: 10, critical: 20} | — |
| recommendation | text | 否 | ORM：'' | 修复建议 | — |
| auto_fixable | boolean | 否 | ORM：False | 是否可自动修复 | — |
| auto_fix_sql | text | 否 | ORM：'' | 自动修复SQL | — |
| est_inspect_time_sec | integer | 否 | ORM：10 | 预计耗时(秒) | — |
| is_enabled | boolean | 否 | ORM：True | 是否启用 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `monitor_inspectionitem_item_id_key`。 `UNIQUE (item_id)`
- `monitor_inspectionitem_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_ins_categor_9c2f15_idx`。 `CREATE INDEX monitor_ins_categor_9c2f15_idx ON public.monitor_inspectionitem USING btree (category)`
- `monitor_ins_level_8f7e49_idx`。 `CREATE INDEX monitor_ins_level_8f7e49_idx ON public.monitor_inspectionitem USING btree (level, is_enabled)`
- `monitor_inspectionitem_item_id_e912abe1_like`。 `CREATE INDEX monitor_inspectionitem_item_id_e912abe1_like ON public.monitor_inspectionitem USING btree (item_id varchar_pattern_ops)`

### monitor_inspectionitemdbtype

巡检项适用数据库类型

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | character varying(20) | 否 | — | 巡检项适用数据库方言编码 | — |
| item_id | bigint | 否 | — | 关联巡检项主键 | 外键 → monitor_inspectionitem.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_inspectionit_item_id_c0bea6b5_fk_monitor_i`。 `FOREIGN KEY (item_id) REFERENCES monitor_inspectionitem(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_inspectionitemdbtype_item_id_value_f6846072_uniq`。 `UNIQUE (item_id, value)`
- `monitor_inspectionitemdbtype_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_inspectionitemdbtype_item_id_c0bea6b5`。 `CREATE INDEX monitor_inspectionitemdbtype_item_id_c0bea6b5 ON public.monitor_inspectionitemdbtype USING btree (item_id)`

### monitor_inspectionitemreference

巡检项参考依据

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | text | 否 | — | 巡检项的参考规则或资料 | — |
| item_id | bigint | 否 | — | 关联巡检项主键 | 外键 → monitor_inspectionitem.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_inspectionit_item_id_1915d43f_fk_monitor_i`。 `FOREIGN KEY (item_id) REFERENCES monitor_inspectionitem(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_inspectionitemreference_item_id_value_5f55bef0_uniq`。 `UNIQUE (item_id, value)`
- `monitor_inspectionitemreference_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_inspectionitemreference_item_id_1915d43f`。 `CREATE INDEX monitor_inspectionitemreference_item_id_1915d43f ON public.monitor_inspectionitemreference USING btree (item_id)`

### monitor_inspectionrun

巡检执行

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| run_id | character varying(64) | 否 | — | 执行ID | 唯一 |
| level | character varying(20) | 否 | — | 巡检级别 | 枚举 daily（日检）、weekly（周检）、monthly（月检） |
| status | character varying(20) | 否 | ORM：'running' | 状态 | 枚举 running（执行中）、success（成功）、partial（部分成功）、failed（失败） |
| started_at | timestamp with time zone | 否 | — | 开始时间 | — |
| finished_at | timestamp with time zone | 是 | — | 结束时间 | — |
| duration_sec | double precision | 是 | — | 耗时(秒) | — |
| total_items | integer | 否 | ORM：0 | 总项数 | — |
| executed_items | integer | 否 | ORM：0 | 已执行项数 | — |
| passed_items | integer | 否 | ORM：0 | 通过项数 | — |
| failed_items | integer | 否 | ORM：0 | 失败项数 | — |
| error_items | integer | 否 | ORM：0 | 错误项数 | — |
| critical_count | integer | 否 | ORM：0 | 严重问题数 | — |
| error_count | integer | 否 | ORM：0 | 错误问题数 | — |
| warn_count | integer | 否 | ORM：0 | 警告问题数 | — |
| info_count | integer | 否 | ORM：0 | 信息提示数 | — |
| total_risk_score | double precision | 否 | ORM：0.0 | 总风险评分 | — |
| summary | jsonb | 否 | ORM：dict() | 汇总数据 | — |
| error_message | text | 否 | ORM：'' | 错误信息 | — |
| triggered_by | character varying(50) | 否 | ORM：'scheduler' | 触发方式 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| db_config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_inspectionru_db_config_id_16d89e9f_fk_monitor_d`。 `FOREIGN KEY (db_config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_inspectionrun_pkey`。 `PRIMARY KEY (id)`
- `monitor_inspectionrun_run_id_key`。 `UNIQUE (run_id)`

**附加索引**

- `monitor_ins_db_conf_f3114e_idx`。 `CREATE INDEX monitor_ins_db_conf_f3114e_idx ON public.monitor_inspectionrun USING btree (db_config_id, started_at DESC)`
- `monitor_ins_status_492e18_idx`。 `CREATE INDEX monitor_ins_status_492e18_idx ON public.monitor_inspectionrun USING btree (status)`
- `monitor_inspectionrun_db_config_id_16d89e9f`。 `CREATE INDEX monitor_inspectionrun_db_config_id_16d89e9f ON public.monitor_inspectionrun USING btree (db_config_id)`
- `monitor_inspectionrun_run_id_ddd7640c_like`。 `CREATE INDEX monitor_inspectionrun_run_id_ddd7640c_like ON public.monitor_inspectionrun USING btree (run_id varchar_pattern_ops)`

### monitor_llmcalllog

LLM调用日志

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| scene | character varying(12) | 否 | — | 场景 | 枚举 diagnosis（事故诊断）、plan_draft（方案草拟）、distill（案例蒸馏）、agent（主动排查）、embed（向量化）、test（连通测试） |
| incident_id | character varying(48) | 否 | ORM：'' | 关联事故 | — |
| provider | character varying(20) | 否 | ORM：'' | 模型调用使用的服务商标识 | — |
| model | character varying(64) | 否 | ORM：'' | 模型 | — |
| status | character varying(12) | 否 | — | 状态 | 枚举 ok（成功）、timeout（超时）、unavailable（不可用）、bad_json（输出不合法）、error（其他错误） |
| latency_ms | integer | 否 | ORM：0 | 耗时(ms) | — |
| prompt_tokens | integer | 否 | ORM：0 | 提示词token | — |
| completion_tokens | integer | 否 | ORM：0 | 补全token | — |
| prompt_chars | integer | 否 | ORM：0 | 提示词字符数 | — |
| error_message | text | 否 | ORM：'' | 错误信息 | — |
| response_digest | character varying(32) | 否 | ORM：'' | 响应摘要指纹 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |

**数据库约束**

- `monitor_llmcalllog_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_llmcalllog_created_at_a734708c`。 `CREATE INDEX monitor_llmcalllog_created_at_a734708c ON public.monitor_llmcalllog USING btree (created_at)`
- `monitor_llmcalllog_incident_id_c29e2df0`。 `CREATE INDEX monitor_llmcalllog_incident_id_c29e2df0 ON public.monitor_llmcalllog USING btree (incident_id)`
- `monitor_llmcalllog_incident_id_c29e2df0_like`。 `CREATE INDEX monitor_llmcalllog_incident_id_c29e2df0_like ON public.monitor_llmcalllog USING btree (incident_id varchar_pattern_ops)`
- `monitor_llmcalllog_scene_21301bbb`。 `CREATE INDEX monitor_llmcalllog_scene_21301bbb ON public.monitor_llmcalllog USING btree (scene)`
- `monitor_llmcalllog_scene_21301bbb_like`。 `CREATE INDEX monitor_llmcalllog_scene_21301bbb_like ON public.monitor_llmcalllog USING btree (scene varchar_pattern_ops)`
- `monitor_llmcalllog_status_0f357bb4`。 `CREATE INDEX monitor_llmcalllog_status_0f357bb4 ON public.monitor_llmcalllog USING btree (status)`
- `monitor_llmcalllog_status_0f357bb4_like`。 `CREATE INDEX monitor_llmcalllog_status_0f357bb4_like ON public.monitor_llmcalllog USING btree (status varchar_pattern_ops)`

### monitor_metricdefinition

指标定义

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| metric_key | character varying(100) | 否 | — | 指标键 | 主键 |
| display_name | character varying(100) | 否 | — | 显示名称 | — |
| unit | character varying(20) | 是 | — | 单位 | — |
| alert_direction | character varying(10) | 否 | ORM：'up' | 告警方向 | 枚举 up（上升敏感）、down（下降敏感）、both（双向敏感） |
| sigma_k | double precision | 否 | ORM：2.0 | Sigma倍数。正常范围 = mean ± k*std | — |
| fixed_warn_val | double precision | 是 | — | 固定阈值兜底。基线未就绪时使用 | — |
| is_capacity | boolean | 否 | ORM：False | 是否容量指标。是否参与容量预测 | — |
| description | text | 是 | — | 描述 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |

**数据库约束**

- `monitor_metricdefinition_pkey`。 `PRIMARY KEY (metric_key)`

**附加索引**

- `monitor_metricdefinition_metric_key_fd993952_like`。 `CREATE INDEX monitor_metricdefinition_metric_key_fd993952_like ON public.monitor_metricdefinition USING btree (metric_key varchar_pattern_ops)`

### monitor_metricdefinitiondbtype

指标定义适用数据库类型

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | character varying(20) | 否 | — | 指标可用的数据库方言编码 | — |
| metric_id | character varying(100) | 否 | — | 关联指标定义编码 | 外键 → monitor_metricdefinition.metric_key；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_metricdefini_metric_id_0733026f_fk_monitor_m`。 `FOREIGN KEY (metric_id) REFERENCES monitor_metricdefinition(metric_key) DEFERRABLE INITIALLY DEFERRED`
- `monitor_metricdefinitiondbtype_metric_id_value_79ca5cc8_uniq`。 `UNIQUE (metric_id, value)`
- `monitor_metricdefinitiondbtype_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_metricdefinitiondbtype_metric_id_0733026f`。 `CREATE INDEX monitor_metricdefinitiondbtype_metric_id_0733026f ON public.monitor_metricdefinitiondbtype USING btree (metric_id)`
- `monitor_metricdefinitiondbtype_metric_id_0733026f_like`。 `CREATE INDEX monitor_metricdefinitiondbtype_metric_id_0733026f_like ON public.monitor_metricdefinitiondbtype USING btree (metric_id varchar_pattern_ops)`

### monitor_monitorlog

监控日志

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| status | character varying(10) | 否 | ORM：'UP' | 状态 | — |
| message | text | 否 | — | 一次采集的最小化指标快照或故障说明，序列化为 JSON 文本 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 巡检时间 | — |
| config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_monitorlog_config_id_c0fcdf93_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_monitorlog_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_monitorlog_config_id_c0fcdf93`。 `CREATE INDEX monitor_monitorlog_config_id_c0fcdf93 ON public.monitor_monitorlog USING btree (config_id)`
- `monlog_config_latest_idx`。 `CREATE INDEX monlog_config_latest_idx ON public.monitor_monitorlog USING btree (config_id, create_time DESC, id DESC)`
- `monlog_status_latest_idx`。 `CREATE INDEX monlog_status_latest_idx ON public.monitor_monitorlog USING btree (config_id, status, create_time DESC, id DESC)`

### monitor_notificationrule

通知规则

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(100) | 否 | — | 规则名称 | — |
| schedule | jsonb | 是 | — | 时间策略 | — |
| escalation_minutes | integer | 否 | ORM：0 | 升级等待时间(分钟)。0 表示不升级，>0 表示未确认 N 分钟后自动提升等级 | — |
| is_enabled | boolean | 否 | ORM：True | 是否启用 | — |
| priority | integer | 否 | ORM：0 | 优先级。数字越大优先级越高，同告警匹配多规则时取最高优先级 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| db_config_id | bigint | 是 | — | 数据库。为空表示全局规则 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_notification_db_config_id_ce5414f4_fk_monitor_d`。 `FOREIGN KEY (db_config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_notificationrule_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_notificationrule_db_config_id_ce5414f4`。 `CREATE INDEX monitor_notificationrule_db_config_id_ce5414f4 ON public.monitor_notificationrule USING btree (db_config_id)`

### monitor_notificationrulealerttype

通知规则适用告警类型

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | character varying(50) | 否 | — | 通知规则触发的告警类型编码 | — |
| rule_id | bigint | 否 | — | 关联通知规则主键 | 外键 → monitor_notificationrule.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_notification_rule_id_58a12921_fk_monitor_n`。 `FOREIGN KEY (rule_id) REFERENCES monitor_notificationrule(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_notificationrulealerttype_pkey`。 `PRIMARY KEY (id)`
- `monitor_notificationrulealerttype_rule_id_value_b11f6eff_uniq`。 `UNIQUE (rule_id, value)`

**附加索引**

- `monitor_notificationrulealerttype_rule_id_58a12921`。 `CREATE INDEX monitor_notificationrulealerttype_rule_id_58a12921 ON public.monitor_notificationrulealerttype USING btree (rule_id)`

### monitor_notificationrulechannel

通知规则投递渠道

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | character varying(20) | 否 | — | 通知规则启用的投递渠道编码 | — |
| rule_id | bigint | 否 | — | 关联通知规则主键 | 外键 → monitor_notificationrule.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_notification_rule_id_06f06260_fk_monitor_n`。 `FOREIGN KEY (rule_id) REFERENCES monitor_notificationrule(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_notificationrulechannel_pkey`。 `PRIMARY KEY (id)`
- `monitor_notificationrulechannel_rule_id_value_32fe8c73_uniq`。 `UNIQUE (rule_id, value)`

**附加索引**

- `monitor_notificationrulechannel_rule_id_06f06260`。 `CREATE INDEX monitor_notificationrulechannel_rule_id_06f06260 ON public.monitor_notificationrulechannel USING btree (rule_id)`

### monitor_notificationruleseverity

通知规则适用严重程度

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | character varying(20) | 否 | — | 通知规则覆盖的告警级别编码 | — |
| rule_id | bigint | 否 | — | 关联通知规则主键 | 外键 → monitor_notificationrule.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_notification_rule_id_1393c072_fk_monitor_n`。 `FOREIGN KEY (rule_id) REFERENCES monitor_notificationrule(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_notificationruleseverity_pkey`。 `PRIMARY KEY (id)`
- `monitor_notificationruleseverity_rule_id_value_5e1bca92_uniq`。 `UNIQUE (rule_id, value)`

**附加索引**

- `monitor_notificationruleseverity_rule_id_1393c072`。 `CREATE INDEX monitor_notificationruleseverity_rule_id_1393c072 ON public.monitor_notificationruleseverity USING btree (rule_id)`

### monitor_oncallschedule

值班表

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(100) | 否 | — | 班次名 | — |
| user | character varying(50) | 否 | — | 值班人 | — |
| contact_dingtalk | character varying(120) | 否 | ORM：'' | 钉钉 | — |
| contact_wecom | character varying(120) | 否 | ORM：'' | 企微 | — |
| contact_phone | character varying(120) | 否 | ORM：'' | 电话 | — |
| weekday_mask | integer | 否 | ORM：127 | 值班星期位掩码。bit0=周一 | — |
| start_hour | integer | 否 | ORM：0 | 值班开始小时 | — |
| end_hour | integer | 否 | ORM：24 | 值班结束小时 | — |
| escalate_to | character varying(50) | 否 | ORM：'' | 升级联系人 | — |
| enabled | boolean | 否 | ORM：True | 启用 | — |

**数据库约束**

- `monitor_oncallschedule_pkey`。 `PRIMARY KEY (id)`

### monitor_planfeedback

方案反馈

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| scenario | character varying(20) | 否 | — | 方案场景 | — |
| verdict | character varying(16) | 否 | — | 结论 | 枚举 adopted（采纳且有效）、adopted_failed（采纳但无效）、rejected（未采纳） |
| comment | text | 否 | ORM：'' | 备注 | — |
| user | character varying(50) | 否 | — | 反馈人 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| incident_id | bigint | 否 | — | 事故 | 外键 → monitor_incident.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_planfeedback_incident_id_9f492c8f_fk_monitor_i`。 `FOREIGN KEY (incident_id) REFERENCES monitor_incident(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_planfeedback_pkey`。 `PRIMARY KEY (id)`
- `uniq_planfb_inc_scen_user`。 `UNIQUE (incident_id, scenario, "user")`

**附加索引**

- `monitor_planfeedback_incident_id_9f492c8f`。 `CREATE INDEX monitor_planfeedback_incident_id_9f492c8f ON public.monitor_planfeedback USING btree (incident_id)`

### monitor_platformmetric

平台指标

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(100) | 否 | — | 指标名称 | — |
| metric_type | character varying(20) | 否 | — | 指标类型 | 枚举 counter（计数器）、gauge（仪表盘）、histogram（直方图） |
| value | double precision | 否 | — | 当前值 | — |
| labels | jsonb | 是 | — | 标签 | — |
| help_text | character varying(200) | 是 | — | 说明 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `monitor_platformmetric_name_labels_abc34ac0_uniq`。 `UNIQUE (name, labels)`
- `monitor_platformmetric_pkey`。 `PRIMARY KEY (id)`

### monitor_playbook

处置剧本

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| playbook_id | character varying(48) | 否 | — | 剧本ID | 唯一 |
| name | character varying(200) | 否 | — | 名称 | — |
| category | character varying(20) | 否 | — | 类别 | 枚举 availability（可用性）、lock（锁）、connection（连接）、capacity（容量）、replication（复制）、performance（性能）、config（配置）、other（其他） |
| signal | character varying(40) | 否 | ORM：'' | 适用信号 | — |
| risk_level | character varying(10) | 否 | — | 风险级 | 枚举 low（低）、mid（中）、high（高） |
| verify | jsonb | 否 | ORM：dict() | 验证判据 | — |
| params_schema | jsonb | 否 | ORM：dict() | 参数定义 | — |
| est_minutes | integer | 否 | ORM：5 | 预计耗时(分) | — |
| enabled | boolean | 否 | ORM：True | 启用 | — |
| auto_execute | boolean | 否 | ORM：False | 允许自动执行 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `monitor_playbook_pkey`。 `PRIMARY KEY (id)`
- `monitor_playbook_playbook_id_key`。 `UNIQUE (playbook_id)`

**附加索引**

- `monitor_playbook_category_36b22813`。 `CREATE INDEX monitor_playbook_category_36b22813 ON public.monitor_playbook USING btree (category)`
- `monitor_playbook_category_36b22813_like`。 `CREATE INDEX monitor_playbook_category_36b22813_like ON public.monitor_playbook USING btree (category varchar_pattern_ops)`
- `monitor_playbook_playbook_id_553c3465_like`。 `CREATE INDEX monitor_playbook_playbook_id_553c3465_like ON public.monitor_playbook USING btree (playbook_id varchar_pattern_ops)`
- `monitor_playbook_signal_625f68a7`。 `CREATE INDEX monitor_playbook_signal_625f68a7 ON public.monitor_playbook USING btree (signal)`
- `monitor_playbook_signal_625f68a7_like`。 `CREATE INDEX monitor_playbook_signal_625f68a7_like ON public.monitor_playbook USING btree (signal varchar_pattern_ops)`

### monitor_playbookdbtype

剧本适用数据库类型

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | character varying(20) | 否 | — | 剧本适用数据库方言编码 | — |
| playbook_id | bigint | 否 | — | 关联处置剧本主键 | 外键 → monitor_playbook.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_playbookdbty_playbook_id_79189ee6_fk_monitor_p`。 `FOREIGN KEY (playbook_id) REFERENCES monitor_playbook(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_playbookdbtype_pkey`。 `PRIMARY KEY (id)`
- `monitor_playbookdbtype_playbook_id_value_9746cea3_uniq`。 `UNIQUE (playbook_id, value)`

**附加索引**

- `monitor_playbookdbtype_playbook_id_79189ee6`。 `CREATE INDEX monitor_playbookdbtype_playbook_id_79189ee6 ON public.monitor_playbookdbtype USING btree (playbook_id)`

### monitor_playbookrun

剧本执行

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| run_id | character varying(48) | 否 | — | 执行ID | 唯一 |
| params | jsonb | 否 | ORM：dict() | 实际参数 | — |
| status | character varying(20) | 否 | ORM：'pending_approval' | 状态 | 枚举 pending_approval（待审批）、prechecking（前置检查）、executing（执行中）、verifying（验证中）、succeeded（成功）、failed（失败）、rolled_back（已回滚）、timeout（验证超时） |
| trigger_mode | character varying(12) | 否 | — | 触发方式 | 枚举 auto（自动）、one_click（一键）、approved（审批通过） |
| approved_by | character varying(50) | 否 | ORM：'' | 审批人 | — |
| verify_result | jsonb | 否 | ORM：dict() | 验证结果 | — |
| error_message | text | 否 | ORM：'' | 错误信息 | — |
| started_at | timestamp with time zone | 是 | — | 开始时间 | — |
| finished_at | timestamp with time zone | 是 | — | 结束时间 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| incident_id | bigint | 否 | — | 事故 | 外键 → monitor_incident.id；ORM 删除行为 CASCADE |
| playbook_id | bigint | 否 | — | 剧本 | 外键 → monitor_playbook.id；ORM 删除行为 PROTECT |

**数据库约束**

- `monitor_playbookrun_incident_id_74e4db68_fk_monitor_incident_id`。 `FOREIGN KEY (incident_id) REFERENCES monitor_incident(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_playbookrun_pkey`。 `PRIMARY KEY (id)`
- `monitor_playbookrun_playbook_id_6b0a2728_fk_monitor_playbook_id`。 `FOREIGN KEY (playbook_id) REFERENCES monitor_playbook(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_playbookrun_run_id_key`。 `UNIQUE (run_id)`

**附加索引**

- `monitor_playbookrun_incident_id_74e4db68`。 `CREATE INDEX monitor_playbookrun_incident_id_74e4db68 ON public.monitor_playbookrun USING btree (incident_id)`
- `monitor_playbookrun_playbook_id_6b0a2728`。 `CREATE INDEX monitor_playbookrun_playbook_id_6b0a2728 ON public.monitor_playbookrun USING btree (playbook_id)`
- `monitor_playbookrun_run_id_6ee79b7e_like`。 `CREATE INDEX monitor_playbookrun_run_id_6ee79b7e_like ON public.monitor_playbookrun USING btree (run_id varchar_pattern_ops)`
- `monitor_playbookrun_status_ec4d3483`。 `CREATE INDEX monitor_playbookrun_status_ec4d3483 ON public.monitor_playbookrun USING btree (status)`
- `monitor_playbookrun_status_ec4d3483_like`。 `CREATE INDEX monitor_playbookrun_status_ec4d3483_like ON public.monitor_playbookrun USING btree (status varchar_pattern_ops)`

### monitor_playbookrunrecord

自愈执行记录

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| run_id | character varying(64) | 否 | — | 执行ID | 主键 |
| operator | character varying(64) | 否 | — | 操作人 | — |
| status | character varying(32) | 否 | ORM：'dryrun_passed' | 执行状态 | 枚举 dryrun_passed（预演通过）、dryrun_rejected（预演驳回）、approved（已审批待执行）、running（正在执行）、success（执行成功）、failed（执行失败）、rolled_back（已自动回滚） |
| dryrun_result | jsonb | 否 | ORM：dict() | 预演评估结果 | — |
| execution_result | jsonb | 否 | ORM：dict() | 执行产出结果 | — |
| started_at | timestamp with time zone | 是 | — | 开始时间 | — |
| finished_at | timestamp with time zone | 是 | — | 完成时间 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| config_id | bigint | 否 | — | 目标数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |
| incident_id | bigint | 是 | — | 关联事故 | 外键 → monitor_incident.id；ORM 删除行为 SET_NULL |
| template_id | bigint | 否 | — | 关联剧本 | 外键 → monitor_playbooktemplate.id；ORM 删除行为 PROTECT |

**数据库约束**

- `monitor_playbookrunr_config_id_2750352d_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_playbookrunr_incident_id_85a9c31f_fk_monitor_i`。 `FOREIGN KEY (incident_id) REFERENCES monitor_incident(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_playbookrunr_template_id_d8e8da45_fk_monitor_p`。 `FOREIGN KEY (template_id) REFERENCES monitor_playbooktemplate(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_playbookrunrecord_pkey`。 `PRIMARY KEY (run_id)`

**附加索引**

- `monitor_playbookrunrecord_config_id_2750352d`。 `CREATE INDEX monitor_playbookrunrecord_config_id_2750352d ON public.monitor_playbookrunrecord USING btree (config_id)`
- `monitor_playbookrunrecord_incident_id_85a9c31f`。 `CREATE INDEX monitor_playbookrunrecord_incident_id_85a9c31f ON public.monitor_playbookrunrecord USING btree (incident_id)`
- `monitor_playbookrunrecord_run_id_363679da_like`。 `CREATE INDEX monitor_playbookrunrecord_run_id_363679da_like ON public.monitor_playbookrunrecord USING btree (run_id varchar_pattern_ops)`
- `monitor_playbookrunrecord_template_id_d8e8da45`。 `CREATE INDEX monitor_playbookrunrecord_template_id_d8e8da45 ON public.monitor_playbookrunrecord USING btree (template_id)`

### monitor_playbookrunstepresult

剧本执行步骤结果

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| seq | integer | 否 | ORM：0 | 同一父记录内的步骤顺序号 | — |
| payload | jsonb | 否 | ORM：dict() | 该条目的结构化内容 | — |
| run_id | bigint | 否 | — | 关联剧本执行主键 | 外键 → monitor_playbookrun.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_playbookruns_run_id_14228fd9_fk_monitor_p`。 `FOREIGN KEY (run_id) REFERENCES monitor_playbookrun(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_playbookrunstepresult_pkey`。 `PRIMARY KEY (id)`
- `monitor_playbookrunstepresult_run_id_seq_f4a76a46_uniq`。 `UNIQUE (run_id, seq)`

**附加索引**

- `monitor_playbookrunstepresult_run_id_14228fd9`。 `CREATE INDEX monitor_playbookrunstepresult_run_id_14228fd9 ON public.monitor_playbookrunstepresult USING btree (run_id)`

### monitor_playbookstep

剧本步骤

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| phase | character varying(12) | 否 | — | 步骤所在的执行阶段 | — |
| seq | integer | 否 | ORM：0 | 同一父记录内的步骤顺序号 | — |
| payload | jsonb | 否 | ORM：dict() | 该条目的结构化内容 | — |
| playbook_id | bigint | 否 | — | 关联处置剧本主键 | 外键 → monitor_playbook.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_playbookstep_pkey`。 `PRIMARY KEY (id)`
- `monitor_playbookstep_playbook_id_2e15a4f8_fk_monitor_p`。 `FOREIGN KEY (playbook_id) REFERENCES monitor_playbook(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_playbookstep_playbook_id_phase_seq_a7e5e342_uniq`。 `UNIQUE (playbook_id, phase, seq)`

**附加索引**

- `monitor_playbookstep_playbook_id_2e15a4f8`。 `CREATE INDEX monitor_playbookstep_playbook_id_2e15a4f8 ON public.monitor_playbookstep USING btree (playbook_id)`

### monitor_playbooktemplate

自愈剧本模板

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| code | character varying(64) | 否 | — | 剧本编码 | 唯一 |
| name | character varying(128) | 否 | — | 剧本名称 | — |
| db_types | jsonb | 否 | ORM：list() | 适用数据库类型 | — |
| risk_level | character varying(16) | 否 | ORM：'medium' | 风险等级 | 枚举 low（低风险 (可自愈)）、medium（中风险 (建议确认)）、high（高风险 (需双人审批)）、critical（极高风险 (强制阻断)） |
| min_autonomy_level | integer | 否 | ORM：1 | 最低自治等级 | — |
| steps_payload | jsonb | 否 | ORM：list() | 执行步骤序列 | — |
| rollback_payload | jsonb | 否 | ORM：list() | 逆向回滚步骤 | — |
| description | text | 否 | — | 剧本描述 | — |
| is_active | boolean | 否 | ORM：True | 是否启用 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `monitor_playbooktemplate_code_key`。 `UNIQUE (code)`
- `monitor_playbooktemplate_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_playbooktemplate_code_4dc5d1ca_like`。 `CREATE INDEX monitor_playbooktemplate_code_4dc5d1ca_like ON public.monitor_playbooktemplate USING btree (code varchar_pattern_ops)`

### monitor_predictionresult

容量预测结果

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| metric_key | character varying(100) | 否 | — | 指标键 | — |
| resource_name | character varying(100) | 是 | — | 资源名称。如表空间名 | — |
| current_value | double precision | 是 | — | 当前值 | — |
| monthly_growth_rate | double precision | 是 | — | 月增长率(%) | — |
| predicted_warn_date | date | 是 | — | 预计触达告警线日期 | — |
| predicted_crit_date | date | 是 | — | 预计触达危险线日期 | — |
| model_used | character varying(50) | 是 | — | 使用的模型 | — |
| confidence | double precision | 是 | — | 置信度 | — |
| recommendation | text | 是 | — | 建议 | — |
| generated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 生成时间 | — |
| config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_predictionre_config_id_d8614b82_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_predictionresult_config_id_metric_key_res_258262f3_uniq`。 `UNIQUE (config_id, metric_key, resource_name)`
- `monitor_predictionresult_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_predictionresult_config_id_d8614b82`。 `CREATE INDEX monitor_predictionresult_config_id_d8614b82 ON public.monitor_predictionresult USING btree (config_id)`

### monitor_problem

问题

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| problem_id | character varying(48) | 否 | — | 问题ID | 唯一 |
| signature | character varying(200) | 否 | — | 归一签名 | — |
| title | character varying(200) | 否 | — | 标题 | — |
| incident_count | integer | 否 | ORM：0 | 累计事故数 | — |
| first_seen_at | timestamp with time zone | 是 | — | 首次出现 | — |
| last_seen_at | timestamp with time zone | 是 | — | 最近出现 | — |
| kb_ref | character varying(64) | 否 | ORM：'' | 知识库引用 | — |
| status | character varying(20) | 否 | ORM：'active' | 状态 | 枚举 active（活跃）、mitigated（已缓解）、archived（已归档） |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |

**数据库约束**

- `monitor_problem_pkey`。 `PRIMARY KEY (id)`
- `monitor_problem_problem_id_key`。 `UNIQUE (problem_id)`

**附加索引**

- `monitor_problem_problem_id_36a524ec_like`。 `CREATE INDEX monitor_problem_problem_id_36a524ec_like ON public.monitor_problem USING btree (problem_id varchar_pattern_ops)`
- `monitor_problem_signature_e3dfca31`。 `CREATE INDEX monitor_problem_signature_e3dfca31 ON public.monitor_problem USING btree (signature)`
- `monitor_problem_signature_e3dfca31_like`。 `CREATE INDEX monitor_problem_signature_e3dfca31_like ON public.monitor_problem USING btree (signature varchar_pattern_ops)`

### monitor_rcafeedback

根因反馈

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| rule_id | character varying(24) | 否 | — | 规则/假设ID | — |
| source | character varying(12) | 否 | ORM：'rules' | 根因来源 | — |
| verdict | character varying(12) | 否 | — | 结论 | 枚举 correct（准确）、wrong（不准）、partial（部分准确） |
| actual_cause | text | 否 | ORM：'' | 实际根因(否定时填) | — |
| user | character varying(50) | 否 | — | 反馈人 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| incident_id | bigint | 否 | — | 事故 | 外键 → monitor_incident.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_rcafeedback_incident_id_7a886b7f_fk_monitor_incident_id`。 `FOREIGN KEY (incident_id) REFERENCES monitor_incident(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_rcafeedback_pkey`。 `PRIMARY KEY (id)`
- `uniq_rcafb_inc_rule_user`。 `UNIQUE (incident_id, rule_id, "user")`

**附加索引**

- `monitor_rcafeedback_incident_id_7a886b7f`。 `CREATE INDEX monitor_rcafeedback_incident_id_7a886b7f ON public.monitor_rcafeedback USING btree (incident_id)`
- `monitor_rcafeedback_rule_id_b2cd58be`。 `CREATE INDEX monitor_rcafeedback_rule_id_b2cd58be ON public.monitor_rcafeedback USING btree (rule_id)`
- `monitor_rcafeedback_rule_id_b2cd58be_like`。 `CREATE INDEX monitor_rcafeedback_rule_id_b2cd58be_like ON public.monitor_rcafeedback USING btree (rule_id varchar_pattern_ops)`

### monitor_regionalsample

区域采集样本收据与待处理数据

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| sample_id | uuid | 否 | — | 采样时生成的唯一编号，重复投递复用此编号 | 主键 |
| epoch | uuid | 否 | — | 采样时生效的区域分配批次 | — |
| collector | character varying(64) | 否 | — | 提交样本的区域采集器标识 | — |
| kind | character varying(8) | 否 | — | 采样种类，metrics 或 ash | — |
| observed_at | timestamp with time zone | 否 | — | 区域节点采样时间 | — |
| received_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 中心确认持久化时间 | — |
| applied_at | timestamp with time zone | 是 | — | 中心完成处理时间 | — |
| payload | jsonb | 否 | — | 经过数据最小化后的待处理样本，处理后清空 | — |
| config_id | bigint | 否 | — | 纳管数据库实例编号 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_regionalsamp_config_id_d8715d41_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_regionalsample_pkey`。 `PRIMARY KEY (sample_id)`
- `regional_sample_timestamp_unique`。 `UNIQUE (config_id, epoch, kind, observed_at)`

**附加索引**

- `monitor_regionalsample_config_id_d8715d41`。 `CREATE INDEX monitor_regionalsample_config_id_d8715d41 ON public.monitor_regionalsample USING btree (config_id)`
- `regional_sample_pending_idx`。 `CREATE INDEX regional_sample_pending_idx ON public.monitor_regionalsample USING btree (config_id, applied_at, observed_at)`

### monitor_remediationplan

处置方案

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| plan_id | character varying(64) | 否 | — | 方案ID | 唯一 |
| rule_id | character varying(20) | 否 | ORM：'' | RCA规则ID | — |
| scenario | character varying(20) | 否 | — | 方案类型 | 枚举 conservative（保守方案）、standard（标准方案）、aggressive（激进方案） |
| risk_level | character varying(20) | 否 | — | 风险等级 | 枚举 low（低风险）、medium（中风险）、high（高风险）、critical（极高风险） |
| title | character varying(200) | 否 | — | 方案标题 | — |
| description | text | 否 | — | 方案描述 | — |
| rollback_plan | text | 否 | ORM：'' | 回滚方案 | — |
| estimated_impact | text | 否 | ORM：'' | 预期影响 | — |
| business_impact_summary | jsonb | 否 | ORM：dict() | 业务影响摘要 | — |
| requires_approval | boolean | 否 | ORM：False | 是否需要审批 | — |
| status | character varying(20) | 否 | ORM：'pending' | 状态 | 枚举 pending（待执行）、approved（已批准）、rejected（已拒绝）、executing（执行中）、success（执行成功）、failed（执行失败）、cancelled（已取消） |
| matched_case_similarity | double precision | 否 | ORM：0.0 | 案例相似度 | — |
| executed_by | character varying(100) | 否 | ORM：'' | 执行人 | — |
| executed_at | timestamp with time zone | 是 | — | 执行时间 | — |
| execution_result | text | 否 | ORM：'' | 执行结果 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| alert_id | bigint | 是 | — | 关联告警 | 外键 → monitor_alertlog.id；ORM 删除行为 CASCADE |
| db_config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |
| matched_case_id | bigint | 是 | — | 匹配案例 | 外键 → monitor_alertcase.id；ORM 删除行为 SET_NULL |

**数据库约束**

- `monitor_remediationp_alert_id_92667b89_fk_monitor_a`。 `FOREIGN KEY (alert_id) REFERENCES monitor_alertlog(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_remediationp_db_config_id_469c7c1a_fk_monitor_d`。 `FOREIGN KEY (db_config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_remediationp_matched_case_id_1e5bdf15_fk_monitor_a`。 `FOREIGN KEY (matched_case_id) REFERENCES monitor_alertcase(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_remediationplan_pkey`。 `PRIMARY KEY (id)`
- `monitor_remediationplan_plan_id_key`。 `UNIQUE (plan_id)`

**附加索引**

- `monitor_remediationplan_alert_id_92667b89`。 `CREATE INDEX monitor_remediationplan_alert_id_92667b89 ON public.monitor_remediationplan USING btree (alert_id)`
- `monitor_remediationplan_db_config_id_469c7c1a`。 `CREATE INDEX monitor_remediationplan_db_config_id_469c7c1a ON public.monitor_remediationplan USING btree (db_config_id)`
- `monitor_remediationplan_matched_case_id_1e5bdf15`。 `CREATE INDEX monitor_remediationplan_matched_case_id_1e5bdf15 ON public.monitor_remediationplan USING btree (matched_case_id)`
- `monitor_remediationplan_plan_id_86d0a524_like`。 `CREATE INDEX monitor_remediationplan_plan_id_86d0a524_like ON public.monitor_remediationplan USING btree (plan_id varchar_pattern_ops)`

### monitor_remediationplanstep

处置方案执行步骤

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| seq | integer | 否 | ORM：0 | 同一父记录内的步骤顺序号 | — |
| payload | jsonb | 否 | ORM：dict() | 该条目的结构化内容 | — |
| plan_id | bigint | 否 | — | 关联处置方案主键 | 外键 → monitor_remediationplan.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_remediationp_plan_id_6e9d8399_fk_monitor_r`。 `FOREIGN KEY (plan_id) REFERENCES monitor_remediationplan(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_remediationplanstep_pkey`。 `PRIMARY KEY (id)`
- `monitor_remediationplanstep_plan_id_seq_c00e37c7_uniq`。 `UNIQUE (plan_id, seq)`

**附加索引**

- `monitor_remediationplanstep_plan_id_6e9d8399`。 `CREATE INDEX monitor_remediationplanstep_plan_id_6e9d8399 ON public.monitor_remediationplanstep USING btree (plan_id)`

### monitor_reportrecord

报表记录

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| report_type | character varying(20) | 否 | — | 报表类型 | 枚举 daily（日报）、weekly（周报）、monthly（月报） |
| title | character varying(200) | 否 | — | 报表标题 | — |
| content_html | text | 否 | ORM：'' | HTML内容 | — |
| file_path | character varying(500) | 否 | ORM：'' | 文件路径 | — |
| period_start | date | 否 | — | 统计周期开始 | — |
| period_end | date | 否 | — | 统计周期结束 | — |
| status | character varying(20) | 否 | ORM：'generated' | 状态 | 枚举 generated（已生成）、sent（已发送）、failed（发送失败） |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| config_id | bigint | 是 | — | 报表所属纳管实例，空值包括隔离的历史跨实例报表 | 外键 → monitor_databaseconfig.id；ORM 删除行为 SET_NULL |

**数据库约束**

- `monitor_reportrecord_config_id_c9a5347c_fk_monitor_d`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_reportrecord_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_reportrecord_config_id_c9a5347c`。 `CREATE INDEX monitor_reportrecord_config_id_c9a5347c ON public.monitor_reportrecord USING btree (config_id)`

### monitor_reportrecordrecipient

报表接收方历史条目

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| value | character varying(200) | 否 | — | 历史接收方条目，按报表权限保护 | — |
| report_id | bigint | 否 | — | 关联报表主键 | 外键 → monitor_reportrecord.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_reportrecord_report_id_1a6e1329_fk_monitor_r`。 `FOREIGN KEY (report_id) REFERENCES monitor_reportrecord(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_reportrecordrecipient_pkey`。 `PRIMARY KEY (id)`
- `monitor_reportrecordrecipient_report_id_value_91ee6ea4_uniq`。 `UNIQUE (report_id, value)`

**附加索引**

- `monitor_reportrecordrecipient_report_id_1a6e1329`。 `CREATE INDEX monitor_reportrecordrecipient_report_id_1a6e1329 ON public.monitor_reportrecordrecipient USING btree (report_id)`

### monitor_role

角色

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| code | character varying(50) | 否 | — | 角色编码。如 super_admin, dba, auditor | 唯一 |
| name | character varying(100) | 否 | — | 角色名称。如 超级管理员, 数据库管理员 | — |
| description | text | 否 | ORM：'' | 角色描述 | — |
| is_builtin | boolean | 否 | ORM：False | 是否内置角色。内置角色不可删除 | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `monitor_role_code_key`。 `UNIQUE (code)`
- `monitor_role_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_role_code_5d2e51f2_like`。 `CREATE INDEX monitor_role_code_5d2e51f2_like ON public.monitor_role USING btree (code varchar_pattern_ops)`

### monitor_rolepermission

角色权限

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| permission_code | character varying(100) | 否 | — | 权限编码。格式: module.action，如 databases.view | — |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| role_id | bigint | 否 | — | 角色 | 外键 → monitor_role.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_rolepermission_pkey`。 `PRIMARY KEY (id)`
- `monitor_rolepermission_role_id_4ce7a18e_fk_monitor_role_id`。 `FOREIGN KEY (role_id) REFERENCES monitor_role(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_rolepermission_role_id_permission_code_9e0849e0_uniq`。 `UNIQUE (role_id, permission_code)`

**附加索引**

- `monitor_rol_permiss_7a0333_idx`。 `CREATE INDEX monitor_rol_permiss_7a0333_idx ON public.monitor_rolepermission USING btree (permission_code)`
- `monitor_rolepermission_role_id_4ce7a18e`。 `CREATE INDEX monitor_rolepermission_role_id_4ce7a18e ON public.monitor_rolepermission USING btree (role_id)`

### monitor_rulestat

规则统计

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| rule_id | character varying(24) | 否 | — | 规则ID | 主键 |
| hit_count | integer | 否 | ORM：0 | 命中次数 | — |
| correct_count | integer | 否 | ORM：0 | 确认准确次数 | — |
| wrong_count | integer | 否 | ORM：0 | 确认不准次数 | — |
| accuracy | double precision | 否 | ORM：0.0 | 准确率 | — |
| calibrated_base | double precision | 否 | ORM：0.6 | 校准后基础置信度 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `monitor_rulestat_pkey`。 `PRIMARY KEY (rule_id)`

**附加索引**

- `monitor_rulestat_rule_id_6c51a28b_like`。 `CREATE INDEX monitor_rulestat_rule_id_6c51a28b_like ON public.monitor_rulestat USING btree (rule_id varchar_pattern_ops)`

### monitor_sqlplan

SQL执行计划

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| sql_digest | character varying(32) | 否 | — | SQL指纹 | — |
| plan_hash | character varying(32) | 否 | — | 计划指纹 | — |
| plan_json | jsonb | 否 | ORM：dict() | 计划(JSON) | — |
| plan_text | text | 否 | ORM：'' | 计划(文本) | — |
| cost_total | double precision | 是 | — | 总代价 | — |
| source | character varying(12) | 否 | ORM：'auto' | 来源 | 枚举 auto（自动）、manual（手动）、incident（事故） |
| captured_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 采集时间 | — |
| is_current | boolean | 否 | ORM：True | 当前计划 | — |
| config_id | bigint | 否 | — | 数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_sqlplan_config_id_db9b1699_fk_monitor_databaseconfig_id`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_sqlplan_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `monitor_sql_config__e893db_idx`。 `CREATE INDEX monitor_sql_config__e893db_idx ON public.monitor_sqlplan USING btree (config_id, sql_digest, is_current)`
- `monitor_sqlplan_config_id_db9b1699`。 `CREATE INDEX monitor_sqlplan_config_id_db9b1699 ON public.monitor_sqlplan USING btree (config_id)`
- `monitor_sqlplan_sql_digest_ef6e9fff`。 `CREATE INDEX monitor_sqlplan_sql_digest_ef6e9fff ON public.monitor_sqlplan USING btree (sql_digest)`
- `monitor_sqlplan_sql_digest_ef6e9fff_like`。 `CREATE INDEX monitor_sqlplan_sql_digest_ef6e9fff_like ON public.monitor_sqlplan USING btree (sql_digest varchar_pattern_ops)`
- `uniq_current_plan_per_digest`。 `CREATE UNIQUE INDEX uniq_current_plan_per_digest ON public.monitor_sqlplan USING btree (config_id, sql_digest) WHERE is_current`

### monitor_userprofile

用户配置

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| create_time | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| update_time | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |
| user_id | integer | 否 | — | 用户 | 唯一；外键 → auth_user.id；ORM 删除行为 CASCADE |
| role_id | bigint | 是 | — | 角色 | 外键 → monitor_role.id；ORM 删除行为 SET_NULL |
| all_databases | boolean | 否 | ORM：False | 是否明确授权全部实例，默认关闭，空实例授权无访问范围 | — |

**数据库约束**

- `monitor_userprofile_pkey`。 `PRIMARY KEY (id)`
- `monitor_userprofile_role_id_a632c7a0_fk_monitor_role_id`。 `FOREIGN KEY (role_id) REFERENCES monitor_role(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_userprofile_user_id_d658e32e_fk_auth_user_id`。 `FOREIGN KEY (user_id) REFERENCES auth_user(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_userprofile_user_id_key`。 `UNIQUE (user_id)`

**附加索引**

- `monitor_userprofile_role_id_a632c7a0`。 `CREATE INDEX monitor_userprofile_role_id_a632c7a0 ON public.monitor_userprofile USING btree (role_id)`

### monitor_userprofiledatabase

平台用户配置与授权实例关联

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| config_id | integer | 否 | — | 可访问数据库 | 外键 → monitor_databaseconfig.id；ORM 删除行为 CASCADE |
| profile_id | bigint | 否 | — | 关联平台用户配置主键 | 外键 → monitor_userprofile.id；ORM 删除行为 CASCADE |

**数据库约束**

- `monitor_upd_config_id_fk`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) ON DELETE CASCADE`
- `monitor_userprofiled_profile_id_99a3ae6e_fk_monitor_u`。 `FOREIGN KEY (profile_id) REFERENCES monitor_userprofile(id) DEFERRABLE INITIALLY DEFERRED`
- `monitor_userprofiledatabase_pkey`。 `PRIMARY KEY (id)`
- `monitor_userprofiledatabase_profile_id_config_id_449c67ba_uniq`。 `UNIQUE (profile_id, config_id)`

**附加索引**

- `monitor_userprofiledatabase_config_id_ba818ce8`。 `CREATE INDEX monitor_userprofiledatabase_config_id_ba818ce8 ON public.monitor_userprofiledatabase USING btree (config_id)`
- `monitor_userprofiledatabase_profile_id_99a3ae6e`。 `CREATE INDEX monitor_userprofiledatabase_profile_id_99a3ae6e ON public.monitor_userprofiledatabase USING btree (profile_id)`

### oam_bench_run

OAM 基准评测批次

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| run_id | character varying(64) | 否 | — | 基准评测批次编号 | 主键 |
| split | character varying(16) | 否 | ORM：'test' | 基准数据集分区 | — |
| category | character varying(20) | 否 | ORM：'' | 业务或诊断类别 | — |
| difficulty | character varying(16) | 否 | ORM：'' | 用例难度级别 | — |
| policy_backend | character varying(16) | 否 | ORM：'prompted' | 诊断策略后端标识 | — |
| policy_version | character varying(64) | 否 | ORM：'' | 诊断策略版本 | — |
| status | character varying(16) | 否 | ORM：'running' | 处理状态 | 枚举 running（运行中）、done（完成）、failed（失败） |
| total | integer | 否 | ORM：0 | 本批次评测用例总数 | — |
| success_rate | double precision | 是 | — | 按类别宏平均的成功率 | — |
| success_rate_weighted | double precision | 是 | — | 按用例数加权的成功率（仅供对照） | — |
| hallucination_rate | double precision | 是 | — | 批次的幻觉判定比例 | — |
| escalated_count | integer | 否 | ORM：0 | 本批次转人工或升级的用例数 | — |
| avg_turns | double precision | 是 | — | 每条评测轨迹平均轮次 | — |
| avg_tool_calls | double precision | 是 | — | 每条评测轨迹平均工具调用次数 | — |
| per_category | jsonb | 否 | ORM：dict() | 按故障类别统计的评测指标 | — |
| coverage | jsonb | 否 | ORM：dict() | 覆盖度报告；与成绩同屏，缺它即视为未完成 | — |
| detail | jsonb | 否 | ORM：dict() | 本批次评测明细 | — |
| started_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 执行开始时间 | — |
| finished_at | timestamp with time zone | 是 | — | 执行结束时间 | — |

**数据库约束**

- `oam_bench_run_pkey`。 `PRIMARY KEY (run_id)`

**附加索引**

- `oam_bench_run_run_id_b36c4dd1_like`。 `CREATE INDEX oam_bench_run_run_id_b36c4dd1_like ON public.oam_bench_run USING btree (run_id varchar_pattern_ops)`

### oam_case

OAM 用例

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| case_id | character varying(64) | 否 | — | 基准用例编号 | 主键 |
| category | character varying(16) | 否 | — | 业务或诊断类别 | 枚举 inspection（日常巡检）、tuning（查询性能调优）、overload（系统过载诊断）、consultation（数据库咨询） |
| difficulty | character varying(8) | 否 | — | 用例难度级别 | 枚举 easy（易）、hard（难） |
| db_type | character varying(20) | 否 | — | 方言 | — |
| symptom | text | 否 | — | 自然语言症状描述 | — |
| gt_root_cause | character varying(128) | 否 | — | 专家标注根因（封闭标签空间） | — |
| fix_spec | jsonb | 否 | ORM：dict() | 修复规格（验证用） | — |
| fix_executable | boolean | 否 | ORM：False | 修复是否可在集群内直接执行校验 | — |
| required_evidence | jsonb | 否 | ORM：list() | 咨询类必需证据集合（KB 文档编号，判定要求集合完全相等） | — |
| source_ticket | character varying(128) | 否 | ORM：'' | 来源工单 | — |
| split | character varying(16) | 否 | ORM：'train' | 基准数据集分区 | 枚举 train（训练集）、test（测试集）、ood（异分布留出集） |
| is_deidentified | boolean | 否 | ORM：False | 已去标识 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| source_config_id | bigint | 是 | — | 用例采样的数据库实例 | 外键 → monitor_databaseconfig.id；ORM 删除行为 SET_NULL |

**数据库约束**

- `oam_case_category_valid`。 `CHECK (((category)::text = ANY ((ARRAY['inspection'::character varying, 'tuning'::character varying, 'overload'::character varying, 'consultation'::character varying])::text[])))`
- `oam_case_difficulty_valid`。 `CHECK (((difficulty)::text = ANY ((ARRAY['easy'::character varying, 'hard'::character varying])::text[])))`
- `oam_case_pkey`。 `PRIMARY KEY (case_id)`
- `oam_case_source_config_id_a1484708_fk_monitor_databaseconfig_id`。 `FOREIGN KEY (source_config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `oam_case_split_valid`。 `CHECK (((split)::text = ANY ((ARRAY['train'::character varying, 'test'::character varying, 'ood'::character varying])::text[])))`

**附加索引**

- `oam_case_case_id_a4b7ab1c_like`。 `CREATE INDEX oam_case_case_id_a4b7ab1c_like ON public.oam_case USING btree (case_id varchar_pattern_ops)`
- `oam_case_categor_2670b8_idx`。 `CREATE INDEX oam_case_categor_2670b8_idx ON public.oam_case USING btree (category, difficulty, split)`
- `oam_case_category_af3bb870`。 `CREATE INDEX oam_case_category_af3bb870 ON public.oam_case USING btree (category)`
- `oam_case_category_af3bb870_like`。 `CREATE INDEX oam_case_category_af3bb870_like ON public.oam_case USING btree (category varchar_pattern_ops)`
- `oam_case_db_type_db94f5c4`。 `CREATE INDEX oam_case_db_type_db94f5c4 ON public.oam_case USING btree (db_type)`
- `oam_case_db_type_db94f5c4_like`。 `CREATE INDEX oam_case_db_type_db94f5c4_like ON public.oam_case USING btree (db_type varchar_pattern_ops)`
- `oam_case_difficulty_c59186d2`。 `CREATE INDEX oam_case_difficulty_c59186d2 ON public.oam_case USING btree (difficulty)`
- `oam_case_difficulty_c59186d2_like`。 `CREATE INDEX oam_case_difficulty_c59186d2_like ON public.oam_case USING btree (difficulty varchar_pattern_ops)`
- `oam_case_gt_root_cause_9035620f`。 `CREATE INDEX oam_case_gt_root_cause_9035620f ON public.oam_case USING btree (gt_root_cause)`
- `oam_case_gt_root_cause_9035620f_like`。 `CREATE INDEX oam_case_gt_root_cause_9035620f_like ON public.oam_case USING btree (gt_root_cause varchar_pattern_ops)`
- `oam_case_source_config_id_a1484708`。 `CREATE INDEX oam_case_source_config_id_a1484708 ON public.oam_case USING btree (source_config_id)`
- `oam_case_split_5a1a60f8`。 `CREATE INDEX oam_case_split_5a1a60f8 ON public.oam_case USING btree (split)`
- `oam_case_split_5a1a60f8_like`。 `CREATE INDEX oam_case_split_5a1a60f8_like ON public.oam_case USING btree (split varchar_pattern_ops)`

### oam_kb_chunk

OAM 知识库片段

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| chunk_id | character varying(64) | 否 | — | 知识库片段编号 | 主键 |
| text | text | 否 | — | 知识库片段正文 | — |
| token_count | integer | 否 | ORM：0 | 知识库片段估算令牌数量 | — |
| split_strategy | character varying(16) | 否 | — | 正文切分策略 | 枚举 recursive（递归切分（叙述性））、structure_aware（结构感知切分（配置手册）） |
| embedding_indexed | boolean | 否 | ORM：False | 片段向量是否已写入检索索引 | — |
| document_id | character varying(64) | 否 | — | 来源文档 | 外键 → oam_kb_document.doc_id；ORM 删除行为 CASCADE |

**数据库约束**

- `oam_kb_chunk_document_id_75dac351_fk_oam_kb_document_doc_id`。 `FOREIGN KEY (document_id) REFERENCES oam_kb_document(doc_id) DEFERRABLE INITIALLY DEFERRED`
- `oam_kb_chunk_pkey`。 `PRIMARY KEY (chunk_id)`

**附加索引**

- `oam_kb_chunk_chunk_id_754fe325_like`。 `CREATE INDEX oam_kb_chunk_chunk_id_754fe325_like ON public.oam_kb_chunk USING btree (chunk_id varchar_pattern_ops)`
- `oam_kb_chunk_document_id_75dac351`。 `CREATE INDEX oam_kb_chunk_document_id_75dac351 ON public.oam_kb_chunk USING btree (document_id)`
- `oam_kb_chunk_document_id_75dac351_like`。 `CREATE INDEX oam_kb_chunk_document_id_75dac351_like ON public.oam_kb_chunk USING btree (document_id varchar_pattern_ops)`
- `oam_kb_chunk_embedding_indexed_aa1962d0`。 `CREATE INDEX oam_kb_chunk_embedding_indexed_aa1962d0 ON public.oam_kb_chunk USING btree (embedding_indexed)`

### oam_kb_document

OAM 知识库文档

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| doc_id | character varying(64) | 否 | — | 知识库文档编号 | 主键 |
| category | character varying(32) | 否 | — | 业务或诊断类别 | 枚举 config_manual（配置参数手册）、fault_solution（故障处理方案）、best_practice（最佳实践指南）、basic_fact（基础事实知识） |
| db_types | jsonb | 否 | ORM：list() | 适用方言 | — |
| title | character varying(255) | 否 | — | 知识库文档标题 | — |
| body | text | 否 | — | 知识库文档正文 | — |
| version | character varying(64) | 否 | — | 来源版本号 | — |
| source_uri | character varying(512) | 否 | ORM：'' | 知识文档来源地址或引用 | — |
| db_versions | jsonb | 否 | ORM：dict() | 适用版本区间 {db_type: [min, max]}；检索须按实例真实版本过滤 | — |
| ingested_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 并入时间（新鲜度基准） | — |
| reviewed_at | timestamp with time zone | 是 | — | 最近一次人工复核时间 | — |
| approved_by | character varying(64) | 否 | ORM：'' | 人工复核人（并入 KB 的前置闸门） | — |
| is_active | boolean | 否 | ORM：True | 是否启用 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 最后更新时间 | — |

**数据库约束**

- `oam_kb_document_pkey`。 `PRIMARY KEY (doc_id)`

**附加索引**

- `oam_kb_document_category_98569152`。 `CREATE INDEX oam_kb_document_category_98569152 ON public.oam_kb_document USING btree (category)`
- `oam_kb_document_category_98569152_like`。 `CREATE INDEX oam_kb_document_category_98569152_like ON public.oam_kb_document USING btree (category varchar_pattern_ops)`
- `oam_kb_document_doc_id_ec3963ac_like`。 `CREATE INDEX oam_kb_document_doc_id_ec3963ac_like ON public.oam_kb_document USING btree (doc_id varchar_pattern_ops)`
- `oam_kb_document_is_active_a50c1569`。 `CREATE INDEX oam_kb_document_is_active_a50c1569 ON public.oam_kb_document USING btree (is_active)`
- `oam_kb_document_version_d202f1b3`。 `CREATE INDEX oam_kb_document_version_d202f1b3 ON public.oam_kb_document USING btree (version)`
- `oam_kb_document_version_d202f1b3_like`。 `CREATE INDEX oam_kb_document_version_d202f1b3_like ON public.oam_kb_document USING btree (version varchar_pattern_ops)`

### oam_kb_record

OAM 症状-成因-动作记录

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| record_id | character varying(64) | 否 | — | 知识规则记录编号 | 主键 |
| symptom | character varying(255) | 否 | — | 归一化症状 | — |
| db_types | jsonb | 否 | ORM：list() | 适用方言 | — |
| candidate_causes | jsonb | 否 | ORM：list() | 候选成因；须与根因标签空间一致 | — |
| probe_actions | jsonb | 否 | ORM：list() | 诊断探查动作（工具名） | — |
| fix_actions | jsonb | 否 | ORM：list() | 修复动作 | — |
| db_versions | jsonb | 否 | ORM：dict() | 适用版本区间；与 KbDocument 同口径 | — |
| version | character varying(64) | 否 | — | 来源版本号 | — |
| ingested_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 知识规则入库时间 | — |
| is_active | boolean | 否 | ORM：True | 是否启用 | — |
| source_document_id | character varying(64) | 是 | — | 来源文档（溯源与版本都经此字段） | 外键 → oam_kb_document.doc_id；ORM 删除行为 SET_NULL |

**数据库约束**

- `oam_kb_record_pkey`。 `PRIMARY KEY (record_id)`
- `oam_kb_record_source_document_id_e09808bd_fk_oam_kb_do`。 `FOREIGN KEY (source_document_id) REFERENCES oam_kb_document(doc_id) DEFERRABLE INITIALLY DEFERRED`

**附加索引**

- `oam_kb_record_record_id_f26046f2_like`。 `CREATE INDEX oam_kb_record_record_id_f26046f2_like ON public.oam_kb_record USING btree (record_id varchar_pattern_ops)`
- `oam_kb_record_source_document_id_e09808bd`。 `CREATE INDEX oam_kb_record_source_document_id_e09808bd ON public.oam_kb_record USING btree (source_document_id)`
- `oam_kb_record_source_document_id_e09808bd_like`。 `CREATE INDEX oam_kb_record_source_document_id_e09808bd_like ON public.oam_kb_record USING btree (source_document_id varchar_pattern_ops)`
- `oam_kb_record_symptom_f629e7b3`。 `CREATE INDEX oam_kb_record_symptom_f629e7b3 ON public.oam_kb_record USING btree (symptom)`
- `oam_kb_record_symptom_f629e7b3_like`。 `CREATE INDEX oam_kb_record_symptom_f629e7b3_like ON public.oam_kb_record USING btree (symptom varchar_pattern_ops)`

### oam_retrieval_miss

OAM 检索未命中

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| trajectory_id | character varying(64) | 否 | ORM：'' | 关联诊断轨迹编号 | — |
| kb_category | character varying(32) | 否 | — | 检索使用的知识库类别 | — |
| query_text | text | 否 | — | 知识检索词或查询文本 | — |
| db_type | character varying(20) | 否 | ORM：'' | 适用的数据库方言编码 | — |
| top_similarity | double precision | 是 | — | 最高相似度；为空表示零结果 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |

**数据库约束**

- `oam_retrieval_miss_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `oam_retrieval_miss_created_at_b2032e42`。 `CREATE INDEX oam_retrieval_miss_created_at_b2032e42 ON public.oam_retrieval_miss USING btree (created_at)`
- `oam_retrieval_miss_kb_category_159c0468`。 `CREATE INDEX oam_retrieval_miss_kb_category_159c0468 ON public.oam_retrieval_miss USING btree (kb_category)`
- `oam_retrieval_miss_kb_category_159c0468_like`。 `CREATE INDEX oam_retrieval_miss_kb_category_159c0468_like ON public.oam_retrieval_miss USING btree (kb_category varchar_pattern_ops)`
- `oam_retrieval_miss_trajectory_id_823ce32a`。 `CREATE INDEX oam_retrieval_miss_trajectory_id_823ce32a ON public.oam_retrieval_miss USING btree (trajectory_id)`
- `oam_retrieval_miss_trajectory_id_823ce32a_like`。 `CREATE INDEX oam_retrieval_miss_trajectory_id_823ce32a_like ON public.oam_retrieval_miss USING btree (trajectory_id varchar_pattern_ops)`

### oam_snapshot

OAM 冻结快照

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| window_start | timestamp with time zone | 否 | — | 冻结观测窗口开始时刻 | — |
| window_end | timestamp with time zone | 否 | — | 冻结观测窗口结束时刻 | — |
| kpi_series | jsonb | 否 | ORM：dict() | {metric_key: [[ts, value], ...]}；每条 ≤500 点 | — |
| session_samples | jsonb | 否 | ORM：list() | ASH 采样行 | — |
| plans | jsonb | 否 | ORM：list() | 执行计划 [{sql_id, plan_text, captured_at}] | — |
| logs | jsonb | 否 | ORM：list() | 冻结窗口内的日志证据结构 | — |
| config_meta | jsonb | 否 | ORM：dict() | 参数与资源配置 | — |
| schema_meta | jsonb | 否 | ORM：dict() | 冻结数据的结构元信息 | — |
| case_id | character varying(64) | 否 | — | 用例 | 唯一；外键 → oam_case.case_id；ORM 删除行为 CASCADE |

**数据库约束**

- `oam_snapshot_case_id_448e4386_fk_oam_case_case_id`。 `FOREIGN KEY (case_id) REFERENCES oam_case(case_id) DEFERRABLE INITIALLY DEFERRED`
- `oam_snapshot_case_id_key`。 `UNIQUE (case_id)`
- `oam_snapshot_pkey`。 `PRIMARY KEY (id)`

**附加索引**

- `oam_snapshot_case_id_448e4386_like`。 `CREATE INDEX oam_snapshot_case_id_448e4386_like ON public.oam_snapshot USING btree (case_id varchar_pattern_ops)`

### oam_step

OAM 轨迹轮次

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| turn | integer | 否 | — | 诊断交互轮次 | — |
| thought | text | 否 | ORM：'' | 供评测使用的诊断说明摘要 | — |
| tool_name | character varying(64) | 否 | ORM：'' | 调用的工具名称 | — |
| tool_params | jsonb | 否 | ORM：dict() | 工具输入参数结构 | — |
| tool_error_code | character varying(32) | 否 | ORM：'' | 结构化错误信号 | — |
| observation | text | 否 | ORM：'' | 本轮观察结果结构 | — |
| observation_evidence | jsonb | 否 | ORM：dict() | 观测的原始证据引用（指标/算子/文档编号） | — |
| step_reward | double precision | 是 | — | 本轮评测奖励值 | — |
| belief_entropy | double precision | 是 | — | 本轮诊断信念分布的熵 | — |
| trajectory_id | character varying(64) | 否 | — | 轨迹 | 外键 → oam_trajectory.traj_id；ORM 删除行为 CASCADE |

**数据库约束**

- `oam_step_pkey`。 `PRIMARY KEY (id)`
- `oam_step_trajectory_id_4a32b777_fk_oam_trajectory_traj_id`。 `FOREIGN KEY (trajectory_id) REFERENCES oam_trajectory(traj_id) DEFERRABLE INITIALLY DEFERRED`
- `oam_step_trajectory_id_turn_c86e8329_uniq`。 `UNIQUE (trajectory_id, turn)`

**附加索引**

- `oam_step_trajectory_id_4a32b777`。 `CREATE INDEX oam_step_trajectory_id_4a32b777 ON public.oam_step USING btree (trajectory_id)`
- `oam_step_trajectory_id_4a32b777_like`。 `CREATE INDEX oam_step_trajectory_id_4a32b777_like ON public.oam_step USING btree (trajectory_id varchar_pattern_ops)`

### oam_tool_spec

OAM 工具规格

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| name | character varying(64) | 否 | — | 工具规格名称 | — |
| db_type | character varying(20) | 否 | — | 方言；空串表示通用 | — |
| kind | character varying(16) | 否 | — | 工具归类 | 枚举 kb（知识检索）、os（OS 级指标）、db（DB 级指标）、meta（元数据或配置）、fix（修复类） |
| params_schema | jsonb | 否 | ORM：dict() | 工具参数的结构校验定义 | — |
| enriched_description | text | 否 | — | 语义增强后的自然语言描述 | — |
| mutating | boolean | 否 | ORM：False | 是否变更类；变更类一律禁止智能体直接调用 | — |
| replayable | boolean | 否 | ORM：True | 工具是否可对冻结数据回放 | — |
| is_active | boolean | 否 | ORM：True | 是否启用 | — |

**数据库约束**

- `oam_tool_kind_valid`。 `CHECK (((kind)::text = ANY ((ARRAY['kb'::character varying, 'os'::character varying, 'db'::character varying, 'meta'::character varying, 'fix'::character varying])::text[])))`
- `oam_tool_spec_name_db_type_4eee9bce_uniq`。 `UNIQUE (name, db_type)`
- `oam_tool_spec_pkey`。 `PRIMARY KEY (id)`

### oam_trajectory

OAM 轨迹

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| traj_id | character varying(64) | 否 | — | 诊断轨迹编号 | 主键 |
| policy_backend | character varying(16) | 否 | — | 诊断策略后端标识 | 枚举 prompted（提示词策略）、sft（监督微调策略）、rl（强化学习策略） |
| policy_version | character varying(64) | 否 | — | 诊断策略版本 | — |
| report | jsonb | 否 | ORM：dict() | 最终报告 | — |
| passed | boolean | 是 | — | 验证器判定 | — |
| verdict_reason | text | 否 | ORM：'' | 诊断判定依据 | — |
| escalated | boolean | 否 | ORM：False | 是否转人工 | — |
| hallucinated | boolean | 是 | — | 审计是否发现无支撑主张 | — |
| reward_total | double precision | 是 | — | 轨迹累计评测奖励值 | — |
| reward_parts | jsonb | 否 | ORM：dict() | format/tool/answer/step 分量 | — |
| turns | integer | 否 | ORM：0 | 轨迹交互总轮次 | — |
| started_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 执行开始时间 | — |
| finished_at | timestamp with time zone | 是 | — | 执行结束时间 | — |
| case_id | character varying(64) | 否 | — | 用例 | 外键 → oam_case.case_id；ORM 删除行为 CASCADE |
| config_id | bigint | 是 | — | 线上诊断时的目标实例 | 外键 → monitor_databaseconfig.id；ORM 删除行为 SET_NULL |

**数据库约束**

- `oam_traj_backend_valid`。 `CHECK (((policy_backend)::text = ANY ((ARRAY['prompted'::character varying, 'sft'::character varying, 'rl'::character varying])::text[])))`
- `oam_traj_turns_nonneg`。 `CHECK ((turns >= 0))`
- `oam_trajectory_case_id_0c8cb155_fk_oam_case_case_id`。 `FOREIGN KEY (case_id) REFERENCES oam_case(case_id) DEFERRABLE INITIALLY DEFERRED`
- `oam_trajectory_config_id_7498660e_fk_monitor_databaseconfig_id`。 `FOREIGN KEY (config_id) REFERENCES monitor_databaseconfig(id) DEFERRABLE INITIALLY DEFERRED`
- `oam_trajectory_pkey`。 `PRIMARY KEY (traj_id)`

**附加索引**

- `oam_traject_case_id_54e889_idx`。 `CREATE INDEX oam_traject_case_id_54e889_idx ON public.oam_trajectory USING btree (case_id, policy_backend, passed)`
- `oam_trajectory_case_id_0c8cb155`。 `CREATE INDEX oam_trajectory_case_id_0c8cb155 ON public.oam_trajectory USING btree (case_id)`
- `oam_trajectory_case_id_0c8cb155_like`。 `CREATE INDEX oam_trajectory_case_id_0c8cb155_like ON public.oam_trajectory USING btree (case_id varchar_pattern_ops)`
- `oam_trajectory_config_id_7498660e`。 `CREATE INDEX oam_trajectory_config_id_7498660e ON public.oam_trajectory USING btree (config_id)`
- `oam_trajectory_traj_id_35fc9348_like`。 `CREATE INDEX oam_trajectory_traj_id_35fc9348_like ON public.oam_trajectory USING btree (traj_id varchar_pattern_ops)`

### process_lease

进程租约

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| id | bigint | 否 | 身份列自动生成 | 记录主键 | 主键 |
| role | character varying(32) | 否 | — | 后台角色 | — |
| shard_key | character varying(128) | 否 | ORM：'global' | 分片键 | — |
| owner_id | character varying(160) | 否 | ORM：'' | 持有者 | — |
| fencing_token | bigint | 否 | ORM：0 | 隔离令牌 | — |
| expires_at | timestamp with time zone | 是 | — | 租约到期时间 | — |
| heartbeat_at | timestamp with time zone | 是 | — | 续租时间 | — |
| metadata | jsonb | 否 | ORM：dict() | 租约元数据 | — |
| created_at | timestamp with time zone | 否 | ORM：首次保存时赋时间 | 创建时间 | — |
| updated_at | timestamp with time zone | 否 | ORM：保存时更新时间 | 更新时间 | — |

**数据库约束**

- `process_lease_pkey`。 `PRIMARY KEY (id)`
- `uniq_process_lease_role_shard`。 `UNIQUE (role, shard_key)`

**附加索引**

- `process_lea_role_8156eb_idx`。 `CREATE INDEX process_lea_role_8156eb_idx ON public.process_lease USING btree (role, expires_at)`
- `process_lease_expires_at_10fccc7e`。 `CREATE INDEX process_lease_expires_at_10fccc7e ON public.process_lease USING btree (expires_at)`

## 时序库

时序保留、压缩和刷新由 TimescaleDB 策略执行。采集快照、SQL 指纹、活动时长和计数增量采用各表列明的不同口径。公开连续聚合在 PostgreSQL 目录中可表现为视图，分块引用和刷新状态由扩展管理。

### collection_snapshot

实例巡检采集快照超表

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| time | timestamp with time zone | 否 | — | 巡检快照采集时间，带时区 | — |
| db_config_id | integer | 否 | — | 应用元数据库中的实例编号，跨库逻辑关联 | — |
| status | character varying(10) | 否 | — | 本轮巡检结果状态 | — |
| raw_data | jsonb | 是 | — | 按保护策略最小化后的结构化采集快照 | — |
| collection_ms | integer | 是 | — | 采集耗时，单位毫秒 | — |

**附加索引**

- `collection_snapshot_time_idx`。 `CREATE INDEX collection_snapshot_time_idx ON public.collection_snapshot USING btree ("time" DESC)`

### metric_daily

原始指标日连续聚合

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| bucket | timestamp with time zone | 是 | — | 聚合窗口起点，带时区 | — |
| db_config_id | integer | 是 | — | 应用元数据库中的实例编号 | — |
| metric_key | character varying(100) | 是 | — | 统一指标代码 | — |
| avg_value | double precision | 是 | — | 窗口内非空测量值的平均数 | — |
| min_value | double precision | 是 | — | 窗口内测量值最小值 | — |
| max_value | double precision | 是 | — | 窗口内测量值最大值 | — |
| p95_value | double precision | 是 | — | 窗口内非空测量值的第九十五分位数 | — |
| sample_count | bigint | 是 | — | 窗口内原始点行数 | — |

### metric_hourly

原始指标小时连续聚合

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| bucket | timestamp with time zone | 是 | — | 聚合窗口起点，带时区 | — |
| db_config_id | integer | 是 | — | 应用元数据库中的实例编号 | — |
| metric_key | character varying(100) | 是 | — | 统一指标代码 | — |
| avg_value | double precision | 是 | — | 窗口内非空测量值的平均数 | — |
| min_value | double precision | 是 | — | 窗口内测量值最小值 | — |
| max_value | double precision | 是 | — | 窗口内测量值最大值 | — |
| p95_value | double precision | 是 | — | 窗口内非空测量值的第九十五分位数 | — |
| sample_count | bigint | 是 | — | 窗口内原始点行数 | — |

### metric_point

原始指标超表，每行记录一个指标采样点

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| time | timestamp with time zone | 否 | — | 指标采样时间，带时区 | — |
| db_config_id | integer | 否 | — | 应用元数据库中的实例编号，跨库逻辑关联 | — |
| metric_key | character varying(100) | 否 | — | 统一指标代码，指标单位见指标定义 | — |
| value | double precision | 是 | — | 指标测量数值，空值表示没有有效读数 | — |
| status | character varying(20) | 是 | 数据库：'normal'::character varying | 采样状态标记，默认 normal，采集器可写入实例状态 | — |

**附加索引**

- `idx_metric_point_config_metric_time`。 `CREATE INDEX idx_metric_point_config_metric_time ON public.metric_point USING btree (db_config_id, metric_key, "time" DESC)`
- `metric_point_time_idx`。 `CREATE INDEX metric_point_time_idx ON public.metric_point USING btree ("time" DESC)`

### session_ash_1m

活动会话每分钟连续聚合

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| bucket | timestamp with time zone | 是 | — | 分钟时间窗起点，带时区 | — |
| db_config_id | integer | 是 | — | 应用元数据库中的实例编号 | — |
| wait_class | character varying | 是 | — | 平台统一的等待类别 | — |
| sql_digest | character varying | 是 | — | 标准化 SQL 指纹摘要，缺失时使用空串 | — |
| user_name | character varying | 是 | — | 历史用户名聚合维度，缺失时使用空串 | — |
| db_name | character varying | 是 | — | 逻辑库聚合维度，缺失时使用空串 | — |
| active_sec | integer | 是 | — | 各采样行的采样间隔秒数之和 | — |
| samples | bigint | 是 | — | 窗口内会话采样行数 | — |
| blocked_sec | integer | 是 | — | 有阻塞行的采样间隔秒数之和 | — |

### session_sample

活动会话采样超表

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| time | timestamp with time zone | 否 | — | 会话采样时间，带时区 | — |
| db_config_id | integer | 否 | — | 应用元数据库中的实例编号 | — |
| db_type | character varying(20) | 否 | — | 采样使用的目标库方言编码 | — |
| session_id | character varying(64) | 是 | — | 目标库内的会话编号或进程编号 | — |
| user_name | character varying(100) | 是 | — | 历史目标库会话用户名，新采样按最小化规则清空 | — |
| client_host | character varying(120) | 是 | — | 历史会话客户端地址，新采样按最小化规则清空 | — |
| db_name | character varying(100) | 是 | — | 采样会话所属逻辑库标签 | — |
| command | character varying(40) | 是 | — | 数据库返回的会话操作状态或命令类别 | — |
| state | character varying(120) | 是 | — | 目标库会话状态 | — |
| wait_event | character varying(120) | 是 | — | 目标库报告的等待事件名称 | — |
| active_secs | integer | 是 | — | 查询或会话活动时间，单位秒 | — |
| is_blocked | boolean | 是 | 数据库：false | 会话是否正在等待阻塞会话释放锁 | — |
| blocker_id | character varying(64) | 是 | — | 直接阻塞会话编号 | — |
| sql_digest | character varying(64) | 是 | — | 标准化 SQL 指纹摘要 | — |
| sql_text | text | 是 | — | 历史采样 SQL 文本，新采样按最小化规则清空 | — |
| wait_class | character varying(20) | 是 | — | 平台统一的等待事件分类 | — |
| sql_id | character varying(32) | 是 | — | 目标库提供的 SQL 标识 | — |
| program | character varying(120) | 是 | — | 目标库返回的客户端程序类型或标签 | — |
| module | character varying(120) | 是 | — | 目标库返回的客户端模块标签 | — |
| lock_type | character varying(40) | 是 | — | 争用锁类型 | — |
| lock_mode | character varying(40) | 是 | — | 争用锁模式 | — |
| lock_object | character varying(200) | 是 | — | 争用对象的定位标签 | — |
| sample_gap_sec | smallint | 是 | — | 该轮采样间隔，单位秒 | — |
| wait_secs | integer | 是 | — | 锁等待持续时间，单位秒 | — |
| trx_age_secs | integer | 是 | — | 事务已经持续的时间，单位秒 | — |

**附加索引**

- `idx_session_sample_blocked`。 `CREATE INDEX idx_session_sample_blocked ON public.session_sample USING btree (db_config_id, is_blocked, "time" DESC)`
- `idx_session_sample_config_time`。 `CREATE INDEX idx_session_sample_config_time ON public.session_sample USING btree (db_config_id, "time" DESC)`
- `idx_ss_config_class_time`。 `CREATE INDEX idx_ss_config_class_time ON public.session_sample USING btree (db_config_id, wait_class, "time" DESC)`
- `idx_ss_config_digest_time`。 `CREATE INDEX idx_ss_config_digest_time ON public.session_sample USING btree (db_config_id, sql_digest, "time" DESC)`
- `session_sample_time_idx`。 `CREATE INDEX session_sample_time_idx ON public.session_sample USING btree ("time" DESC)`

### sql_stat

按实例、SQL 指纹及分片记录的性能计数增量超表

| 字段 | PostgreSQL 类型 | 可空 | 默认值或生成方式 | 业务说明 | 关系和编码 |
| --- | --- | --- | --- | --- | --- |
| time | timestamp with time zone | 否 | — | 增量样本采集时间，带时区 | — |
| db_config_id | integer | 否 | — | 应用元数据库中的实例编号 | — |
| sql_digest | character varying(32) | 否 | — | 本采集路径产生的 SQL 指纹 | — |
| db_name | character varying(100) | 是 | — | 逻辑库标签 | — |
| exec_delta | bigint | 是 | 数据库：0 | 相邻采样之间执行次数增量 | — |
| elapsed_ms_delta | bigint | 是 | 数据库：0 | 相邻采样之间总执行耗时增量，毫秒 | — |
| rows_delta | bigint | 是 | 数据库：0 | 相邻采样之间处理行数增量 | — |
| reads_delta | bigint | 是 | 数据库：0 | 相邻采样之间读计数增量，口径由目标方言决定 | — |
| sql_text_sample | text | 是 | — | 历史 SQL 样本文本，新采样按最小化规则清空 | — |
| set_name | character varying(64) | 是 | 数据库：''::character varying | TDSQL 采集分片标识，无分片时为空串 | — |
| lock_ms_delta | bigint | 是 | 数据库：0 | 相邻采样之间锁等待耗时增量，毫秒 | — |
| cpu_ms_delta | bigint | 是 | 数据库：0 | 相邻采样之间 CPU 耗时增量，毫秒 | — |
| tmp_tables_delta | bigint | 是 | 数据库：0 | 创建临时表的次数增量 | — |
| tmp_disk_delta | bigint | 是 | 数据库：0 | 创建磁盘临时表的次数增量 | — |
| sort_merge_delta | bigint | 是 | 数据库：0 | 排序归并趟数增量 | — |
| sort_rows_delta | bigint | 是 | 数据库：0 | 排序行数增量 | — |
| scan_delta | bigint | 是 | 数据库：0 | 扫描计数增量 | — |
| full_join_delta | bigint | 是 | 数据库：0 | 全连接扫描计数增量 | — |
| no_index_delta | bigint | 是 | 数据库：0 | 未使用索引计数增量 | — |
| errors_delta | bigint | 是 | 数据库：0 | SQL 执行错误计数增量 | — |
| sql_example | text | 是 | — | 历史 SQL 示例，新采样按最小化规则清空 | — |

**附加索引**

- `idx_sqlstat_config_digest_time`。 `CREATE INDEX idx_sqlstat_config_digest_time ON public.sql_stat USING btree (db_config_id, sql_digest, "time" DESC)`
- `idx_sqlstat_config_time`。 `CREATE INDEX idx_sqlstat_config_time ON public.sql_stat USING btree (db_config_id, "time" DESC)`
- `sql_stat_time_idx`。 `CREATE INDEX sql_stat_time_idx ON public.sql_stat USING btree ("time" DESC)`

## 可选模拟器测试库

GBase/TDSQL 在模拟器中复用 MySQL 族 DDL。用于模拟账户和交易的关联编号按应用逻辑使用。索引覆盖账户客户、交易账户、交易时间和贷款账户。

### bsim_customer

银行业务模拟器客户样本

| 字段 | MySQL 族定义 | PostgreSQL 定义 | Oracle 定义 | 中文注释 |
| --- | --- | --- | --- | --- |
| customer_id | BIGINT AUTO_INCREMENT PRIMARY KEY | BIGSERIAL PRIMARY KEY | NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY PRIMARY KEY | 模拟客户主键 |
| customer_no | VARCHAR(20) NOT NULL | VARCHAR(20) NOT NULL UNIQUE | VARCHAR2(20) NOT NULL UNIQUE | 模拟客户业务编号 |
| name | VARCHAR(64) NOT NULL | VARCHAR(64) NOT NULL | VARCHAR2(64) NOT NULL | 模拟客户姓名 |
| id_type | TINYINT NOT NULL DEFAULT 1 | SMALLINT NOT NULL DEFAULT 1 | NUMBER(3) DEFAULT 1 NOT NULL | 模拟证件种类编码 |
| id_no | VARCHAR(32) | VARCHAR(32) | VARCHAR2(32) | 模拟证件号码 |
| mobile | VARCHAR(20) | VARCHAR(20) | VARCHAR2(20) | 模拟联系电话 |
| cust_level | VARCHAR(16) NOT NULL DEFAULT 'NORMAL' | VARCHAR(16) NOT NULL DEFAULT 'NORMAL' | VARCHAR2(16) DEFAULT 'NORMAL' NOT NULL | 模拟客户等级 |
| created_at | DATETIME NOT NULL | TIMESTAMP NOT NULL | TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL | 客户样本生成时间 |

### bsim_account

银行业务模拟器账户样本

| 字段 | MySQL 族定义 | PostgreSQL 定义 | Oracle 定义 | 中文注释 |
| --- | --- | --- | --- | --- |
| account_id | BIGINT AUTO_INCREMENT PRIMARY KEY | BIGSERIAL PRIMARY KEY | NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY PRIMARY KEY | 模拟账户主键 |
| account_no | VARCHAR(24) NOT NULL | VARCHAR(24) NOT NULL UNIQUE | VARCHAR2(24) NOT NULL UNIQUE | 模拟账户业务编号 |
| customer_id | BIGINT NOT NULL | BIGINT NOT NULL | NUMBER NOT NULL | 关联模拟客户主键 |
| account_type | VARCHAR(16) NOT NULL | VARCHAR(16) NOT NULL | VARCHAR2(16) NOT NULL | 模拟账户类别 |
| currency | VARCHAR(3) NOT NULL DEFAULT 'CNY' | VARCHAR(3) NOT NULL DEFAULT 'CNY' | VARCHAR2(3) DEFAULT 'CNY' NOT NULL | 账户币种代码 |
| balance | DECIMAL(18,2) NOT NULL DEFAULT 0 | NUMERIC(18,2) NOT NULL DEFAULT 0 | NUMBER(18,2) DEFAULT 0 NOT NULL | 账面余额 |
| available_balance | DECIMAL(18,2) NOT NULL DEFAULT 0 | NUMERIC(18,2) NOT NULL DEFAULT 0 | NUMBER(18,2) DEFAULT 0 NOT NULL | 可用余额 |
| status | TINYINT NOT NULL DEFAULT 1 | SMALLINT NOT NULL DEFAULT 1 | NUMBER(3) DEFAULT 1 NOT NULL | 账户状态编码 |
| opened_at | DATETIME NOT NULL | TIMESTAMP NOT NULL | TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL | 模拟开户时间 |
| updated_at | DATETIME NOT NULL | TIMESTAMP NOT NULL | TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL | 样本最后更新时间 |

### bsim_transaction

银行业务模拟器交易流水

| 字段 | MySQL 族定义 | PostgreSQL 定义 | Oracle 定义 | 中文注释 |
| --- | --- | --- | --- | --- |
| tx_id | BIGINT AUTO_INCREMENT PRIMARY KEY | BIGSERIAL PRIMARY KEY | NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY PRIMARY KEY | 模拟交易主键 |
| tx_no | VARCHAR(32) NOT NULL | VARCHAR(32) NOT NULL | VARCHAR2(32) NOT NULL | 模拟交易业务编号 |
| account_id | BIGINT NOT NULL | BIGINT NOT NULL | NUMBER NOT NULL | 关联模拟账户主键 |
| tx_type | VARCHAR(16) NOT NULL | VARCHAR(16) NOT NULL | VARCHAR2(16) NOT NULL | 交易类型 |
| amount | DECIMAL(18,2) NOT NULL | NUMERIC(18,2) NOT NULL | NUMBER(18,2) NOT NULL | 交易金额 |
| balance_after | DECIMAL(18,2) NOT NULL | NUMERIC(18,2) NOT NULL | NUMBER(18,2) NOT NULL | 交易后的账面余额 |
| channel | VARCHAR(16) NOT NULL | VARCHAR(16) NOT NULL | VARCHAR2(16) NOT NULL | 模拟交易渠道 |
| counterparty_account | VARCHAR(24) | VARCHAR(24) | VARCHAR2(24) | 模拟对手账户号 |
| remark | VARCHAR(128) | VARCHAR(128) | VARCHAR2(128) | 模拟交易备注 |
| tx_time | DATETIME NOT NULL | TIMESTAMP NOT NULL | TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL | 模拟交易发生时间 |

### bsim_loan

银行业务模拟器贷款样本

| 字段 | MySQL 族定义 | PostgreSQL 定义 | Oracle 定义 | 中文注释 |
| --- | --- | --- | --- | --- |
| loan_id | BIGINT AUTO_INCREMENT PRIMARY KEY | BIGSERIAL PRIMARY KEY | NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY PRIMARY KEY | 模拟贷款主键 |
| loan_no | VARCHAR(32) NOT NULL | VARCHAR(32) NOT NULL | VARCHAR2(32) NOT NULL | 模拟贷款业务编号 |
| account_id | BIGINT NOT NULL | BIGINT NOT NULL | NUMBER NOT NULL | 关联模拟账户主键 |
| principal | DECIMAL(18,2) NOT NULL | NUMERIC(18,2) NOT NULL | NUMBER(18,2) NOT NULL | 模拟贷款本金 |
| rate | DECIMAL(8,4) NOT NULL | NUMERIC(8,4) NOT NULL | NUMBER(8,4) NOT NULL | 模拟贷款利率 |
| start_date | DATE NOT NULL | DATE NOT NULL | DATE NOT NULL | 模拟起贷日期 |
| term_days | INT NOT NULL | INT NOT NULL | NUMBER NOT NULL | 模拟贷款期限，单位天 |
| accrued_interest | DECIMAL(18,2) NOT NULL DEFAULT 0 | NUMERIC(18,2) NOT NULL DEFAULT 0 | NUMBER(18,2) DEFAULT 0 NOT NULL | 模拟已累计利息 |
| status | VARCHAR(16) NOT NULL DEFAULT 'ACTIVE' | VARCHAR(16) NOT NULL DEFAULT 'ACTIVE' | VARCHAR2(16) DEFAULT 'ACTIVE' NOT NULL | 模拟贷款状态 |

### bsim_daily_summary

银行业务模拟器账户日汇总

| 字段 | MySQL 族定义 | PostgreSQL 定义 | Oracle 定义 | 中文注释 |
| --- | --- | --- | --- | --- |
| summary_id | BIGINT AUTO_INCREMENT PRIMARY KEY | BIGSERIAL PRIMARY KEY | NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY PRIMARY KEY | 账户日汇总主键 |
| summary_date | DATE NOT NULL | DATE NOT NULL | DATE NOT NULL | 汇总所属交易日 |
| account_id | BIGINT NOT NULL | BIGINT NOT NULL | NUMBER NOT NULL | 关联模拟账户主键 |
| deposit_count | INT NOT NULL DEFAULT 0 | INT NOT NULL DEFAULT 0 | NUMBER DEFAULT 0 NOT NULL | 当日存入交易笔数 |
| deposit_amount | DECIMAL(18,2) NOT NULL DEFAULT 0 | NUMERIC(18,2) NOT NULL DEFAULT 0 | NUMBER(18,2) DEFAULT 0 NOT NULL | 当日存入总金额 |
| withdraw_count | INT NOT NULL DEFAULT 0 | INT NOT NULL DEFAULT 0 | NUMBER DEFAULT 0 NOT NULL | 当日取出交易笔数 |
| withdraw_amount | DECIMAL(18,2) NOT NULL DEFAULT 0 | NUMERIC(18,2) NOT NULL DEFAULT 0 | NUMBER(18,2) DEFAULT 0 NOT NULL | 当日取出总金额 |
| eod_balance | DECIMAL(18,2) NOT NULL DEFAULT 0 | NUMERIC(18,2) NOT NULL DEFAULT 0 | NUMBER(18,2) DEFAULT 0 NOT NULL | 日终余额 |

### bsim_audit_log

银行业务模拟器操作样本日志

| 字段 | MySQL 族定义 | PostgreSQL 定义 | Oracle 定义 | 中文注释 |
| --- | --- | --- | --- | --- |
| log_id | BIGINT AUTO_INCREMENT PRIMARY KEY | BIGSERIAL PRIMARY KEY | NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY PRIMARY KEY | 模拟操作日志主键 |
| op_type | VARCHAR(32) NOT NULL | VARCHAR(32) NOT NULL | VARCHAR2(32) NOT NULL | 模拟操作类别 |
| op_user | VARCHAR(32) NOT NULL | VARCHAR(32) NOT NULL | VARCHAR2(32) NOT NULL | 模拟操作用户标签 |
| op_time | DATETIME NOT NULL | TIMESTAMP NOT NULL | TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL | 模拟操作发生时间 |
| detail | TEXT | TEXT | CLOB | 模拟操作明细 |

## 复核物理目录

在已迁移并初始化时序库的参考环境，导出一份物理目录用于对照。将确认过的表、字段、约束和索引同步到本字典。采集协议、Oracle 指标口径及本地 SQLite 章节按对应维护提交单独复核。

```sh
python manage.py schema_comments --check
python manage.py export_data_dictionary --output "$CATALOG_EXPORT"
```

`CATALOG_EXPORT` 指向临时导出文件。该命令用于对照平台元库、时序库和可选模拟器的物理定义。
