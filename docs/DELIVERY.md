# 交付核对记录（停电日批发布 + 月度对账）

本次在既有“停运单复电核算台账”基线上，新增**按 UTC 日发布逐末端停电明细批次**与**月报前批号对账**两条主线，并保留原有选单核算、导入校验、台账版本与下载能力。需求逐条落地与实测结果如下。

## 一、需求 → 实现对照

| 需求（原话要点） | 实现位置 | 状态 |
| --- | --- | --- |
| 网页可按 UTC 日发布逐末端明细 | `GET /days/<date>` 工作台、`POST /days/<date>/publish`；模板 `day_workbench.html` | 已实现并实测 |
| 同一份已提交台账；路径上生效停运单落在当天的失电分钟合并去重；乘该版末端户数 | `app/daily_batches.py:compute_day_rows`（区间求交+`intervals.union/normalize` 去重，户数取快照）；发布时 `db.load_snapshot` 只读快照 | 已实现，单测锁定 |
| 同一天可发布新版 | `day_batches.seq` 按日递增，批号 `DYYYYMMDD-NNN`，`UNIQUE(utc_date,seq)` | 已实现 |
| 旧批仍能按号下载原明细 | 明细行发布时落 `day_batch_leaves`（含户数/区间/贡献单），`GET /batches/<no>`、`/download/batch/<no>.csv|json` 只读落库快照 | 已实现，台账更正后旧批数值不变（测试+HTTP 双验证） |
| 提交时若台账已变，本次发布退回 | 表单隐藏 `base_version`；`publish_day` 前后两次比对 `ledger_state.version`，不符抛 `StalePublishError`，路由返回 400 渲染最新预览与退回提示，不写批次 | 已实现并试跑 |
| 已发批次照常供数 | 批次表与台账解耦；退回/撤回/更正均不影响已落库批次的页面与下载 | 已实测 |
| 对账员填首尾日期与实际入账批号；同一批入账几次填几次 | `GET/POST /reconcile`，textarea 每行一个批号，`parse_batch_refs` 保留重复序列；也兼容逗号/分号/空白分隔 | 已实现 |
| 一次对账只用同一份已发布状态 | 创建时在一个只读事务内解析并计算，把每日最新批号选择与入账序列钉入 `reconciliations.state_json/entries_json`；`/reconcile/<id>` 读记录渲染，之后发新版不改写 | 已实现（含“事后发新版”钉住测试） |
| 各日最新批次合计 − 实际入账合计，按末端列应补扣户分钟 | `create_reconciliation` 按末端汇总 `latest_hm − booked_hm`（重复条目按次数累加），`reconcile_result.html` 差额表+合计+正负色标 | 已实现并核对总账 |
| 范围内有日期未发布 → 列缺日、暂不给差额 | `status='missing_days'`，存 `missing_days_json`，结果页只列缺日（带发布链接），不渲染差额表 | 已实现并试跑 |
| 用 Docker Compose 启动网页，附演示数据 | `docker-compose.yml`（8080、命名卷、samples 只读挂载、healthcheck）；`Dockerfile` 内置 `COPY samples`，启动命令先 `python -m app.seed`（幂等）再 gunicorn；新增 `.dockerignore` | 配置已核对；本沙箱无 Docker daemon，未实际 build（见“未完成项”） |
| 交付前核对改动，试跑漏导/重导/发布退回，说明功能/实测/未完成项 | 53 个单测 + `scripts/trial_http.sh` 43 项 HTTP 断言 + 本文件与 `docs/trial-transcript.txt` | 已完成 |

## 二、实际改动清单

### 新增

| 路径 | 作用 |
| --- | --- |
| `app/daily_batches.py` | UTC 日期/窗口、日明细纯计算（合并去重×户数）、台账指纹、批次发布（乐观版本校验/序号/落库）、批号解析、对账创建与钉住状态、记录查询 |
| `app/templates/batches.html` | 日批总览：按日分组、最新/旧版标记、下载、最近对账、日期工作台入口 |
| `app/templates/day_workbench.html` | 某日发布工作台：当前台账实时预览表、已有版本、带 `base_version` 的发布表单、退回错误态 |
| `app/templates/batch_detail.html` | 批次原明细详情（元数据/指纹/逐末端区间与贡献单/CSV·JSON 下载） |
| `app/templates/reconcile.html` | 对账表单（首尾日期+批号文本域）、演示快捷填充、历史记录 |
| `app/templates/reconcile_result.html` | 缺日清单或逐末端应补扣差额表、重复/非最新/整日未入账提示、入账序列、钉住的每日状态 |
| `tests/test_daily_batches.py` | 17 个新测试（计算、服务、Web、种子） |
| `scripts/trial_http.sh` | 可复现端到端试跑：重建演示库→gunicorn→curl 三场景 43 断言→自动清理 |
| `docs/trial-transcript.txt` | 最近一次试跑完整输出（`PASS=43 FAIL=0`） |
| `.dockerignore` | 排除 `.venv/data/.git/__pycache__/docs/tests/scripts` 等构建上下文 |

### 修改

| 路径 | 改动 |
| --- | --- |
| `app/db.py` | schema 新增 `day_batches`、`day_batch_leaves`、`reconciliations` 及 4 个索引（`CREATE TABLE IF NOT EXISTS`，旧库可直接升级） |
| `app/web.py` | 注册 `daily_batches` 服务与 11 个新路由/过滤器（`num`、`signed_num`）；首页传入批次/对账计数；新路由统一事务与 400/404 处理 |
| `app/seed.py` | 幂等播种：样例台账 + 2025-06-01～06-09 首版日批 + O-2603 更正修订与 `D20250603-002`；支持 `--force`、`--no-batches` |
| `app/templates/base.html` | 导航增加“UTC 日批/月度对账”；新增差额正负、标签、详情盒、`a.btn` 样式 |
| `app/templates/index.html` | 新增“月报核对：日批发布与对账”功能卡片与演示范围快捷链接 |
| `README.md` | 重写启动/演示数据/日批口径/对账算法/预期数字/测试与试跑说明 |
| `Dockerfile` | `COPY samples ./samples`；启动 CMD 改为 `sh -c "python -m app.seed && exec gunicorn …"`（容器首启自动附演示数据，幂等） |
| `.gitignore` | 增加 `data/*.log` |
| `docs/DELIVERY.md` | 本文件 |

未改动 `app/intervals.py`、`app/importer.py`、`app/outage_logic.py`、`app/templates/{outages,outage_detail,history,error}.html`、`samples/` 与既有 36 个测试——基线行为保持。

## 三、关键设计核对

- **同一份已提交台账**：发布计算在 `db.load_snapshot()` 的只读事务内完成，树与全部生效单取自同一快照；批次额外保存 `ledger_version` 与影响内容的 sha256 指纹（规范 JSON：节点三元组 + 生效单四元组排序）。
- **合并去重口径**：每个末端把路径上每张生效单与当日窗口的交集加入区间集，`iv.union` 归一合并（重叠/首尾相接均合并），分钟长度为整数；嵌套单（如样例 O-2602 嵌套在 O-2601 内）不重复计分钟——这正是“合并去重”。
- **版本户数**：批次行保存发布当时的 `households`；之后树改版不影响旧批合计，对账跨版本汇总时按末端节点名归并、各批用各自户数。
- **不可变旧批**：批次与明细只 INSERT，没有任何 UPDATE/DELETE 路径；下载端点从 `day_batch_leaves` 重放为 CSV/JSON，不重新计算。
- **发布退回**：`base_version` 双重校验（快照读取后 + 写事务内）；`StalePublishError` 是 `DataError` 子类，路由以 400 渲染工作台（此时用最新快照，隐藏域自动换成新版本，用户可直接改注记重发）。被拒请求在写事务内抛错回滚，不消耗当日序号（序号在事务内 `MAX(seq)+1`）。
- **对账钉住状态**：一次创建的所有读取位于同一 `read_transaction`；`state_json` 记录范围内每天的全部批号、采用的最新批号/序号/台账版本；结果与诊断随记录持久化。重复批号在 `entries_json` 中保留每条 `order/raw_ref`，汇总时按出现次数累加。
- **缺日优先**：只要 `missing_days` 非空，`result_json` 为 NULL，页面不出现差额表；补齐缺日后需用同一范围重新建对账（旧记录保留可查）。
- **事务安全**：对账先在只读事务内算定，再用独立写事务插入记录，避免事务嵌套（开发中曾遇到 “cannot start a transaction within a transaction”，已修复并有测试覆盖）。

## 四、实测结果（本机实测）

环境：Linux 7.0，Python 3.11.2（uv 建 `.venv`），Flask 3.1.3，gunicorn 27.0.1；curl 8.x；**本沙箱无 `docker`/`dockerd`/socket**（见“未完成项”）。

### 1. 自动化测试

```
.venv/bin/python -m unittest discover -s tests
→ Ran 53 tests … OK
```

- 基线 36 个测试全部保持通过（含样例锁定值：O-2601 可恢复 4,334,400 / 仍失电 1,411,200 户·分钟等）。
- 新增 17 个测试全部通过，覆盖上述口径与三场景的服务层/HTTP 层/种子。

### 2. 真实 HTTP 端到端试跑（`scripts/trial_http.sh`，gunicorn + curl）

`bash scripts/trial_http.sh` → **PASS=43 FAIL=0**（完整输出 `docs/trial-transcript.txt`）。试跑用全新 `data/trial.db`，脚本自行 `app.seed --force`、起 gunicorn 于 127.0.0.1:8099、结束自动回收进程。三条要求主线的实测数字：

**漏导（缺日不给差额）**

- `POST /reconcile`（2025-06-01～06-10，填 9 个已发布最新批号，6/3 取 `-002`）→ 302 `/reconcile/1`；
- 结果页含缺日 `2025-06-10` 与“暂不给出差额”，且不渲染差额表；该日恰有根节点单 O-2606 全天覆盖 1140 户（若发布，合计应为 1,641,600 户·分钟）。

**重导（三种填法）**

- 同一新版 `D20250603-002` 填两次 → 对账 #2：诊断“D20250603-002 填写 2 次”，差额合计 **−561,600**（恰为该批整批户·分钟），A1a 行 **−172,800**；
- 同一天新旧两批 `D20250603-001`+`-002` 都填 → 对账 #3：提示“使用了非当日最新批次”并标记旧批，差额合计 **−417,600**（恰为旧版 `-001` 整批 417,600）；
- 只填旧批 `D20250603-001`（最新为 `-002`）→ 对账 #4：应补扣合计 **+144,000**，A1a **+86,400**（120 户×(1440−720)）、A1b **+57,600**（80 户×720）；
- 对照：9 个最新批号各填一次 → 对账 #5：9 个末端差额全 0（11 个 `diff-zero` 单元格含合计），最新批次合计总账 **5,215,200 户·分钟**，与逐批合计复算一致。

**发布退回**

- 打开 `/days/2025-06-10`，隐藏基线 `v2`（种子修订后版本）；
- `POST /outage/O-2606/withdraw` → 302，台账 v2→v3（模拟提交前台账已变）；
- 用旧基线 `base_version=2` `POST /days/2025-06-10/publish` → **HTTP 400**，页面含“台账已变更”“本次发布已退回”“当前已提交台账为 v3”；
- `GET /batches/D20250610-001` → **404**（退回未产生批次、未占序号）；
- 台账变更后旧批照常供数：`/download/batch/D20250603-001.csv` → 200 且仍含 `A1a,120,720,86400`；`D20250603-002.csv` 仍含 `A1a,120,1440,172800`；旧批详情页 200；
- 刷新工作台取得新基线 `v3`，重新发布 → 302 `/batches/D20250610-001`；新批 CSV 反映新台账：撤回根单后仅受 O-2606 影响的 C1 为 `C1,150,0,0`，而 B1a 仍被 O-2605 全天覆盖 `B1a,340,1440,489600`。

### 3. 容器等价启动与全页面巡检

- 用与 Dockerfile 相同的启动链（`python -m app.seed --force` 后 gunicorn，端口 8080，`DATABASE_PATH=/workspace/data/ledger.db`）启动并巡检 25 个路径：`/healthz`、`/`、`/batches`、`/reconcile`、`/history`、`/outages*`、`/outage/O-2601|O-2603|O-2606`、三个日期工作台、三个批次详情、5 个既有下载、2 个批次下载，全部 **200 且无 Traceback/TemplateSyntaxError/UndefinedError**；`/reconcile/1` 在未建对账的库上正确 404。
- `docker-compose.yml` 已用 PyYAML 解析校验（服务 `web`、端口 `8080:8080`、卷 `ledger-data`、samples 只读挂载、healthcheck）；Dockerfile CMD 为合法 exec-form 数组，`sh -c` 启动链与上述实测命令一致。
- 种子脚本在临时库与默认库各跑通一次，输出与手算/独立复算一致（如 6/1=182,400、6/2=273,600、6/3 首版=417,600/新版=561,600、6/9=849,600）。

## 五、未完成项 / 已知限制

1. **本沙箱没有 Docker**：无 `docker`/`docker-compose` 二进制、无 dockerd、无 `/var/run/docker.sock`（仅有 Node 镜像自带的 `docker-entrypoint.sh`），因此**未能实际执行 `docker compose up --build` 与镜像构建**。已做的替代验证：compose YAML 语法/结构校验、Dockerfile 指令与 CMD 审查、用项目 `.venv` 以完全相同的 seed→gunicorn 命令在 8080/8099 实测。请在有 Docker 的机器上执行 `docker compose up --build` 做首次真实构建确认（容器首启会自动播种演示数据）。
2. 未做鉴权/多用户/操作人留痕（需求定位为内部复盘工具；对账员目前是表单填写人，未记录登录身份）。
3. 对账为“创建即钉住”的不可变记录，暂不提供对账记录的删除/作废与导出 CSV（结果页可打印；批次明细 CSV/JSON 已可下载）。
4. 日期按 UTC 日历日处理，未提供本地时区选择；批号为系统生成的 `D日期-序号`，不支持自定义批号前缀（对账按批号精确解析）。
5. 算法面向单条馈线/月报规模（末端与单数量级为百~千）；对账范围上限 370 天；超大台账未做分页/索引调优（已为日期、末端、批号建索引）。
6. 演示种子包含一次脚本化台账修订（O-2603 起始提前到 6/3 00:00）以制造同日新旧版差额场景；它只作用于演示库，不改动 `samples/` 原始样例与任何测试期望值。需要纯原样台账时可 `python -m app.seed --no-batches` 后自行导入，或 `docker compose exec web python -m app.seed --force` 复现整套演示。
