# DB-AQ-002 报告（AQMan）：MySQL 方言时序敏感测试加固

**有条件通过**

## 一、结论摘要

代码层面的改动要求（工作量数字调整）**已在仓库当前内容中满足**（实测读取文件确认，见二）；但任务单要求的「本机按 AQMAN-ENV 报告§六方法重跑方言套件（MySQL/PG）至少 3 轮全量，均须通过；并跑一轮后端 unit 确认无回归」**未能执行** —— 本机唯一可用的命令执行通道（编码代理 Kiro，经 Smudy 调用）本轮返回 `Internal error: The monthly usage limit has been reached`（request_id `79c41018-37cf-4857-b688-8ba7690a7a39`），无法代为在设备上跑命令。本工具侧没有被开放直接的 Shell/终端执行工具，只能通过 Kiro 代理执行命令，故本轮无法完成要求 2 的实测验证。

## 二、要求 1 核对（实测：直接读取仓库文件）

读取 `monitor/tests_dialect.py` 第 291–308 行，`MySQLSlowSqlDialectTests.test_live_fallback_reports_real_seconds_and_sorts_by_total`：

- 第 294 行：`self._run('SELECT COUNT(*) FROM sqlstat_probe WHERE pad LIKE CONCAT(%d, "%%")', 20)` —— 全表扫描工作量为 **20 次**（任务单要求目标值）。
- 第 295 行：`self._run('SELECT id FROM sqlstat_probe WHERE id = %d', 50)` —— 主键点查工作量为 **50 次**（与要求「点查保持 50 次」一致）。
- 第 305 行断言仍为 `assertGreater(scan['total_time_sec'], pk['total_time_sec'], ...)`（按总耗时比较），第 307 行断言仍为 `assertLess(rows.index(scan), rows.index(pk), '按总耗时排序')`（按总耗时排序）——**两处断言均未改动**，符合任务单限制。
- 搜索整份文件未发现在 `setUp` 中清空 `performance_schema` 的代码（`ripgrep` 全文件匹配 `performance_schema` 仅命中两处注释性文字，L462、L721，均非 setUp 清空逻辑）——符合「不得在 setUp 里清空 performance_schema」的限制。

以上为**直接读取仓库当前文件内容**所得的事实，不是推断。但**无法确认**这一改动具体由哪次提交、何时引入（本轮未能执行 `git log` / `git blame`，见「未测/未核实」），也不清楚是否是本单之前已有人改动过。

## 三、要求 2（本机方言套件 3 轮 + unit 回归）：未执行

本应执行 AQMAN-ENV 报告 §六 的 PowerShell 命令（先 `docker start aqman-mysql80-test aqman-targetpg16-test`，设 `DIALECT_MYSQL_DSN`/`DIALECT_PG_DSN`，跑 `manage.py test monitor.tests_dialect -v 2`，重复 3 轮；再跑一轮 `manage.py test monitor --tag unit -v 2`）。

委托编码代理 Kiro 执行时，Kiro 返回服务端错误：

```
Agent error: Internal error: Encountered an error in the response stream: The monthly usage limit has been reached (request_id: 79c41018-37cf-4857-b688-8ba7690a7a39)
```

这是 Kiro 侧的月度用量上限，不是本单代码或环境问题；本次运行没有其他命令执行通道可用，因此 3 轮方言套件与 1 轮 unit 回归均**未能实测**。

## 四、未测 / 未核实

1. `monitor.tests_dialect.MySQLSlowSqlDialectTests.test_live_fallback_reports_real_seconds_and_sorts_by_total` 本机 3 轮全量运行结果——未测（Kiro 月度用量上限阻塞）。
2. 后端 `--tag unit` 一轮回归结果——未测（同上）。
3. 该工作量数字改动（294/295 行 4→20、50）具体由哪次提交引入、提交时间——未核实（`git log`/`git blame` 未执行）。
4. 推送后 CI 结论——未核实（见下方推送记录）。

## 五、建议

请 Muse 协调：Kiro 月度用量何时重置，或是否有其他命令执行通道可用于补齐本机 3 轮方言套件 + 1 轮 unit 回归的实测；在拿到实测通过证据前，本单按「有条件通过」处理，不升级为「通过」。
