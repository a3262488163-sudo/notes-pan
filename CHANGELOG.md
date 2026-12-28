# 修改记录（CHANGELOG）

本文件维护 notes-pan 每次迭代的功能、修复、涉及文件与测试变更。日期为 2026-12-27（单日内多轮迭代，按版本号区分）。

---

## v0.31 — 百度授权回调改为本机 HTTPS 拦截（彻底绕开 alistgo 回调页）

**修复**
- 授权窗口启动时在本机 `127.0.0.1:443` 启动临时 HTTPS 回调接收服务：动态生成 `alistgo.com` 自签证书，通过 `--no-proxy-server`、`--host-resolver-rules=MAP alistgo.com 127.0.0.1` 与 `--ignore-certificate-errors-spki-list=<本次证书 SPKI>` 仅让专用授权浏览器把 alistgo.com 指向本机。
- 百度授权完成后重定向到 `https://alistgo.com/tool/baidu/callback?code=...` 时，请求直接落到本机服务，返回「授权成功」页面并立刻提取 code；**完全不访问外网 alistgo 回调页**（不再出现其转圈/报错）。
- 保留 DevTools WebSocket `Network.requestWillBeSent` 捕获作为 443 端口不可用时的备用；授权页直接加载（本机拦截成功时无需 about:blank 中转）。
- 修复系统代理开启时 host-resolver-rules 被代理绕过的问题（授权窗口不经系统代理）。
- 新增本地 HTTPS 回调拦截单元测试；全套 **119 个测试全部通过**。

---

## v0.30 — 修复百度授权回调页长时间转圈/报错 + 初始化向导支持选择同步策略

**修复**
- 百度 OAuth 自动捕获改为先启动浏览器到 `about:blank`，通过 DevTools WebSocket（最小 RFC6455 客户端，无新依赖）开启 `Network.enable`/`Page.enable` 后再 `Page.navigate` 到授权页，实时监听 `Network.requestWillBeSent` 捕获 `alistgo.com/tool/baidu/callback?code=...`。
  - 不再等待 alistgo 回调页返回：即使其服务端连百度超时导致页面转圈很久/报错，只要浏览器发起回调请求就已经拿到 code 并立即关闭窗口、在本机向 `openapi.baidu.com/oauth/2.0/token` 换取 token。
  - 复用浏览器配置（已有百度登录态）的二次授权即使瞬间自动跳转也能捕获。
  - 查找浏览器扩展到 `%LOCALAPPDATA%` 下的 Edge/Chrome；找不到时自动回退默认浏览器并在向导中展开「手动提交百度授权回调」。
- 授权后验证网盘目录改为最多 3 次短超时探测并显示具体错误，避免此前 20 次 × 10s 的长时间转圈。
- 同步/登录期间实时显示「已获取授权码，正在本地换取凭证…」「正在验证网盘目录…」等消息。

**新增**
- 初始化向导最后一步增加**初始同步策略**选择：
  - 全量同步（默认）
  - 按时间：按 `doc_catalog.updated_ms` 选择时间段内更新的文档
  - 依据文档夹：登录并拉取关系元数据后暂停，展示文档夹及文档数供多选
  - 依据项目：展示项目及其里程碑关联文档数供多选
  - 后三种策略通过既有 `evicted_docs` 跳过规则只把选中文档落到本地，其余保留为「☁ 仅云端」（可随时点开恢复）；`sync.py` 同步内核语义未改。
- 向导明确端到端口令含义：工作区口令由用户自设/原设备沿用，云端只存其加密的 `meta/key.enc`，不是百度/AList 密码；API `POST /api/setup/scope` 提交文档夹/项目选择。

**测试**
- `tests/test_setup.py` 新增 3 个策略测试（文档夹暂停+API 选择+本地过滤、项目范围过滤、按时间范围过滤）；全套 **118 个全部通过**。

---

## v0.29 — 独立客户端首次初始化向导（进度列表）+ Windows 便携版打包

**新增**
- 首次使用初始化向导（`GET /api/setup/status`、`POST /api/setup/start`），以进度列表展示：
  1. 检查运行环境（Windows/目录写入权限/Edge/端口 5244）
  2. 准备依赖组件（`tools/alist/alist.exe` 已内置则跳过；缺失时从 AList 官方 Release 下载 zip 并解压，支持自定义下载地址）
  3. 初始化本地网盘服务（`alist --data ... admin set` 创建数据目录并设置随机管理员密码，DPAPI 加密保存；启动 AList 并验证管理员登录）
  4. 关联百度网盘（自动打开百度 OAuth 授权窗口；成功后写入/创建本机 AList 的 `BaiduNetdisk` 存储，必要时创建 `/baidu/notes-pan` 目录；支持手动粘贴回调地址）
  5. 初始化工作区并同步（加入云端已有工作区或创建新工作区，自动拉取全部文档/文档夹/项目/数据表等云端数据）
- 新客户端为**完全独立客户端**：每台设备自带本地 AList，用同一百度网盘账号授权、输入同一工作区口令，即可直接从百度网盘同步全部数据，不依赖局域网其他电脑。
- 向导失败可重试（已完成步骤自动跳过），步骤带状态/消息/日志；旧登录方式保留为「已有 WebDAV？手动登录」。

**打包**
- `packaging/notes-pan.spec`、`packaging/notes_pan_entry.py`、`packaging/build_portable.py`：PyInstaller 单文件便携 exe（`dist/notes-pan-win64.zip` / `with-alist` 完整版 `notes-pan-win64-full.zip`）。
- frozen 模式：资源/模型/静态文件从 `_MEIPASS` 读取，数据目录与 AList 默认位于 exe 同级目录；无控制台窗口时日志写 `logs/notes-pan.log`。
- 文档更新：README、`packaging/README-使用说明.txt`（修正为独立客户端通过百度网盘同步，不再使用局域网地址）。

**测试**
- 新增 `tests/test_setup.py` 12 个；全套 **115 个全部通过**。

---

## v0.28 — 文档表格块汇入元数据表视图 + 自定义表格 SQL 控制台（CREATE/SELECT）

**新增**
- 文档表格块纳入元数据数据源：`/api/meta/tables`（及 SQL 视图）新增
  - `table_blocks` 汇总表（所属文档、表格名、列数、行数、更新时间）
  - 每个表格块一个独立数据源 `block:<block_id>`（标签 `文档表格块：文档标题 / 表名`，列按表格列名展开，行值格式化）；表格块支持设置**表名**（`content.table.name`，`normalize_table` 保留，表格块工具栏新增表名输入框）
  - 自定义表 `custom:<id>`（标签 `自定义表：名称`，列/行来自 custom_tables）
- 新增用户数据库 `notespan/userdb.py` + API `POST /api/sql/query`、`GET /api/sql/schema`：
  - 每次 SQL 在**一次性内存 SQLite** 中执行（绝不碰工作区 DB）；把基础元数据加载为内存表：`docs / notebooks / doc_notebooks / doc_catalog / projects / milestones / milestone_docs / checkins / milestone_logs / table_blocks`，每个文档表格块按其表名（规范化+CJK 支持，重名自动加后缀）建为可 SELECT 的表；自定义表建为真实可写表；
  - SQLite authorizer：基础元数据表只读（写入被拒），`CREATE TABLE / INSERT / UPDATE / DELETE / DROP TABLE` 仅允许作用于自定义表；禁止 `ATTACH/PRAGMA/VACUUM/load_extension` 等；支持多条语句、`CREATE TABLE ... AS SELECT ...`；
  - 自定义表持久化到同步元数据表 `custom_tables(id,name,columns_json,rows_json,created_ms,updated_ms,hlc,deleted)`，随元数据文件 `relations/<dev>.json.enc`（字段 `custom_tables`）上传，`pull_metadata/pull/snapshot/_adopt_snapshot` 按 HLC LWW 合并；`userdb_dirty` 触发自动推送；无块 op 时 pending 计 1 条；
  - 执行结果返回 `{kind, result:{columns, rows, row_count}, changed, message}`；非 SELECT 持久化变更后置 `_mark_edit`。
- 前端「数据表」弹窗新增 **SQL 控制台**：多行 SQL 输入（Ctrl+Enter 执行）、「执行 SQL」「查看可用表」按钮、结果表格/执行状态；执行 CREATE/INSERT/DROP 后自动刷新数据源列表（自定义表立即出现在下拉中）；表格块工具栏新增表名输入框。
- 新增测试 `tests/test_userdb.py::TestUserDb.test_meta_views_table_blocks_and_sql`：表格块带表名并汇入 `table_blocks` 与 `block:<id>` 数据源；SQL schema 包含元数据与 `数学史里程碑` 表；SELECT 元数据/表格块；CREATE/INSERT/SELECT/CREATE AS SELECT/DROP 自定义表；自定义表出现在元数据视图；基础表写入与 PRAGMA/ATTACH 被拒 400；DROP 后从元数据视图消失；同步到新设备仅登录即可 SELECT 自定义表数据；未登录 401。

**涉及文件**：`notespan/userdb.py`、`notespan/workspace.py`（custom_tables 表）、`notespan/tables.py`（name 字段）、`notespan/app.py`（`meta_tables_payload` 汇总表格块/自定义表、SQL API）、`notespan/sync.py`（custom_tables 元数据同步）、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`tests/test_userdb.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 1 个，全套 **103 个全部通过**。

---

## v0.27 — 架构图更新 + 14 张功能时序图

**文档/图**
- 更新 `docs/notes-pan.drawio`（3 页）：
  - `系统结构图`：加入前端所有视图/弹窗、`app.py` 全部 API 分组、`pm.py`/`tables.py`/`ai_elements.py`/`llm.py`/`ner.py`、本地 SQLite 新增表（doc_catalog/notebooks/doc_notebooks/projects/milestones/milestone_docs/checkins/milestone_logs/llm_graph_cache）、`relations/<dev>.json.enc` 元数据文件、LLM API/百度 OAuth/AList/notes-pan-ml 外部依赖；
  - `模块图（代码文件映射）`：后端/前端/测试/文档/训练工程/依赖分组，标注核心文件与职责、102 个测试分布；
  - 新增 `数据表与远端存储布局`：本地 SQLite 各表字段要点 + `config.json` + 远端 `meta/key.enc`、logs、snapshots（含关系/catalog/pm）、assets、relations 文件 + 推送/拉取/冲突规则要点。
- 新增 `docs/notes-pan-features.drawio`（14 页功能时序图）：
  1. 启动与登录初始化（元数据先行） 2. 推送同步（编辑→封段→上传→压缩） 3. 增量拉取（快照+日志段+元数据）
  4. 按时间拉取（窗口内 op 合并） 5. 生成快照/自动压缩与日志压缩 6. 仅云端生命周期（释放本机副本/恢复/永久删除）
  7. 文档夹（多对多）与文档目录同步 8. 文档级同步策略与 Worker 调度 9. 冲突处理 10. 本地搜索（FTS5+时间预过滤）
  11. 数据库表格块（编辑/CSV·Markdown 导入/同步） 12. 项目管理（项目→里程碑→文档/打卡/进度同步）
  13. 大模型要素图（设置→按文档夹生成→校验缓存→展示） 14. 百度授权/重新授权/退出账号。

**涉及文件**：`docs/notes-pan.drawio`、`docs/notes-pan-features.drawio`、`README.md`、`docs/TESTING.md`、`CHANGELOG.md`

**测试**：无代码变更，**102 个测试全部通过**。

---

## v0.26 — 项目管理模块（项目/里程碑/文档关联/打卡/进度）+ 元数据表视图 + 表格块 CSV/Markdown 导入

**新增**
- 项目管理数据表（同步元数据，均带 `hlc/deleted`）：`projects`、`milestones`、`milestone_docs`（里程碑↔文档多对多，支持仅云端文档）、`checkins`（确定性 id `ck:<project>:<milestone|*>:<YYYY-MM-DD>`，同日多端 LWW 合并）、`milestone_logs`（进度跟进时间线）；`notespan/pm.py` 实现 CRUD、级联墓碑删除、项目摘要（总进度=里程碑平均、完成数、最近打卡、连续打卡天数）、文档标题映射（本地+仅云端）。
- 同步：元数据文件 `ws/<ws_id>/relations/<dev>.json.enc` 扩展携带 `pm` 五张表全量状态（含墓碑）；`push()`/`pull()`/`pull_metadata()`/`snapshot()`/`_adopt_snapshot` 全部按记录 HLC LWW 合并；`pm_dirty` 单独触发自动推送；初始化登录/启动即拉回项目/里程碑/打卡；无块 op 时 `pending_ops` 计 1 条。
- API：`GET/POST /api/pm/projects`、`GET/PATCH/DELETE /api/pm/projects/<id>`、`POST /api/pm/projects/<id>/milestones`、`PATCH/DELETE /api/pm/milestones/<id>`（进度变化或 `log_note` 自动写 `milestone_logs`）、`POST /api/pm/milestones/<id>/docs`（替换关联文档列表）、`POST /api/pm/projects/<id>/checkins`、`DELETE /api/pm/checkins/<id>`、`GET /api/meta/tables`。
- 前端：
  - 顶栏「项目」按钮 → 项目管理弹窗：左侧项目列表（进度/里程碑完成数）、新建项目；右侧项目头（名称/状态/描述保存/删除、总进度、打卡/连续天数）、里程碑数据库表格（标题、状态下拉、进度滑条、目标日期、关联文档 chips 可点击打开或恢复仅云端文档、＋文档多选弹窗、最近跟进、跟进按钮 prompt 写日志、删除）、最近打卡列表（可删）；今日打卡弹窗（日期/可选里程碑/分钟/备注）。
  - 顶栏「数据表」按钮 → 元数据表视图：可切换 文档 / 文档夹 / 项目 / 里程碑 / 打卡记录 只读表格（时间格式化、文档表首列可点击打开），「导入到当前文档为表格块」把当前元数据快照作为 `table` 块追加到当前文档。
  - 数据库表格块工具栏新增「导入」：支持粘贴 CSV/TSV/Markdown 表格或选择 CSV/TSV 文件，首行作为表头，自动推断 number/date/checkbox/progress 列类型；支持覆盖当前表或按列名追加（缺少列自动新增）。
- 新增测试 `tests/test_pm.py::TestPmApp.test_project_lifecycle_and_sync`：项目/里程碑创建、关联文档（过滤未知 doc）、进度更新写日志、项目级/里程碑级打卡与同日覆盖、项目摘要/详情、同步到新设备（登录元数据初始化即见项目/里程碑/打卡、关联文档为仅云端未下载状态）、第二设备新增里程碑并标完成同步回第一设备（总进度 50→75、done_count=1）、删除里程碑与级联删除项目、元数据表接口、参数校验与 401。

**涉及文件**：`notespan/pm.py`、`notespan/workspace.py`（PM 表结构）、`notespan/sync.py`、`notespan/app.py`、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`tests/test_pm.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 1 个，全套 **102 个全部通过**。

---

## v0.25 — 通用数据库表格块（正文内自定义多列数据表）

**新增**
- 新增块类型 `table`（数据库表格，像 Notion/飞书多维表格的固定初版）：
  - 内容格式 `content = {"table": {"columns": [{id,name,type,options?}], "rows": [{id,cells:{colId:value}}]}, "text": 派生纯文本}`；
  - 列类型：`text / number / select(单选，带 options) / date / checkbox / progress(0~100) / url`；上限 50 列、2000 行、单元格 5000 字；`notespan/tables.py` 提供 `normalize_table_content` / `table_to_text` / `default_table_content`；非法列类型回落 text、数字/进度/勾选值强制转换（进度夹紧 0~100）、忽略未知列；派生 text 参与搜索/冲突显示/摘要；
  - `htmlsafe.content_to_text` 支持 table 内容；`Workspace.BLOCK_TYPES` 增加 `table`；`AppState.add_block(type="table")` 自动写入默认表（名称/状态/进度/日期 4 列 + 1 行）；`PATCH /api/blocks/<id>` 接收 `content.table` 时自动规范化并补 `text`；表格块作为普通块走现有 op/日志/快照同步与合并；
  - 编辑器工具栏新增「插入表格」按钮：在当前块后插入表格块（无选中块时追加到文档末尾）。
- 前端表格块渲染（`renderTableBlock`）：
  - 表格工具栏显示 N 列×M 行、「＋ 列」「＋ 行」；
  - 表头可直接改列名、切换列类型、为 select 列编辑选项（逗号分隔）、删除列（至少保留一列）；
  - 单元格按列类型渲染控件：文本/数字/日期/链接输入框、单选下拉、勾选框、进度滑条（0~100% 实时显示）；
  - 行删除（至少保留一行）、整块删除；编辑 450ms 防抖自动 PATCH 保存（`tableSaveTimers` / `flushTableSave`），`flushAllBlocks` 同步刷新表格保存；
  - 结构变更（增删行列/改类型/改选项）立即更新本地缓冲并重绘；冲突副本/冲突标记沿用块级机制；搜索类型标签增加「数据库表格」。
- 新增测试 `tests/test_tables.py`（4 个）：默认表内容；规范化（列类型回退、select 选项去重/中文逗号、单元格转数字/夹紧进度/勾选、截断超长文本、忽略未知列）；主程序插入表格→编辑行列单元格→搜索命中→同步到第二设备→非法数据规范化；LocalDirBackend 表格块同步往返验证。

**涉及文件**：`notespan/tables.py`、`notespan/htmlsafe.py`、`notespan/workspace.py`、`notespan/app.py`、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`tests/test_tables.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 4 个，全套 **101 个全部通过**。

---

## v0.24 — 文档目录（catalog）元数据同步 + 初始化即显示「仅云端」文档并可恢复

**新增**
- 新增本地同步元数据表 `doc_catalog(doc_id PK, title, order_key, created_ms, updated_ms, deleted, hlc)`：
  - 本地文档编辑（`_emit_local_op`）时从 `blocks` 聚合更新标题/排序/创建时间/更新时间/最大 HLC 并置 `catalog_dirty`；远端合并（`_merge_op` 包装）只更新不置 dirty；`_migrate_catalog` 打开工作区时用现有 blocks/evicted_docs 种子填充；
  - 关系同步文件扩展为元数据文件：`_push_relations` 在 `relations_dirty` 或 `catalog_dirty` 时上传 `notebooks/doc_notebooks/doc_catalog` 全量状态（含墓碑）；`_pull_relations` 对 `doc_catalog` 同样按每条 HLC LWW 合并；`snapshot()` 附带 `doc_catalog`，`_adopt_snapshot` 合并并刷新本地文档目录；
  - 新增 `SyncEngine.pull_metadata()`（只拉关系/目录元数据，不下载任何文档块）。
- 初始化即拉元数据：`AppState.login`（远端可达时）与 `boot` 在建好 engine 后调用 `pull_metadata()`，无需做完整拉取就能得到远端文档夹、归属和文档目录；`Restore`/`evict` 等同步保留/更新目录。
- 「仅云端」文档统一呈现：
  - `Workspace.list_cloud_only_docs()` 汇总本地没有正文块但目录/`evicted_docs` 已知的文档（标题、created/updated、归属、remote_deleted、显式释放信息等）；`/api/docs` 返回它们 `evicted=true`（月度/文档夹视图都显示 ☁ 仅云端），本地文档仍 `evicted=false`；
  - 恢复：`AppState.restore_doc` / `SyncEngine.restore_doc(s)` 不再要求 `evicted_docs` 中存在，只要不是本地文档且目录已知即可从云端（最新快照+尾日志）重建写入本地并保留文档夹归属；重建后更新 catalog；对从未下载过的远端文档同样适用；
  - `set_doc_notebooks` 允许给仅云端文档（catalog 已知）设置文档夹归属；
  - 自动推送：`relations_dirty` 单独触发自动推送；`catalog_dirty` 在无待推送块 op 时触发，有块 op 时随该文档策略/推送一并上传（不绕过文档级同步策略）；`pending_ops` 在无块 op 但有未同步元数据时计 1 条。
- 新增测试 `tests/test_notebook_sync.py::TestCloudOnlyMetadataInit.test_metadata_init_shows_cloud_only_and_restores_document`：设备 1 建文档+块+文档夹并推送；全新设备 2 仅凭登录时元数据初始化就在 `/api/docs` 看到该文档（标题、created_ms、notebook_ids、`evicted=true`），`/api/notebooks` 文档夹包含它，且本地文档块数为 0；点击恢复（POST restore）后正文块写入本地、归属保留、列表变为本地文档。

**涉及文件**：`notespan/workspace.py`、`notespan/sync.py`、`notespan/app.py`、`tests/test_notebook_sync.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 1 个，全套 **97 个全部通过**。

---

## v0.23 — 文档夹改为独立关系表（多对多）+ 同步构建时介入 + 文档列表双视图

**变更**
- 废弃“元数据块放进 blocks”的方案；文档夹与归属改回**独立关系表**并支持多对多：
  - `notebooks(id,name,order_key,created_at,hlc,deleted)`；`doc_notebooks(doc_id,notebook_id,hlc,deleted)` 复合主键（一篇文档可加入多个文档夹；无归属=默认笔记本；删除文档夹只墓碑该夹的归属行；默认夹改名存 `default` 行）。
  - 旧库自动迁移：`_connect` 给旧表补 `hlc/deleted` / 重建 `doc_notebooks` 复合主键；`_migrate_notebooks_to_relations` 把上一版已推送的 `nb:`/`docnb:` meta 块转回关系表并给 meta 块发 del 墓碑（现网“要素图测试”已迁移完成、meta 块 active=0）。
  - 永久删除文档时同时墓碑 `doc_notebooks` 行（`delete_doc`）；释放/恢复保留归属。
- 同步在构建时介入（不改 blocks/段格式）：
  - 关系表有本地变更时置 `relations_dirty=1` + `relations_local_ts`；`pending_ops` 把未推送关系变更计 1 条；`_auto_push_due` 支持仅关系变更也会按全局防抖自动推送；`AppState` 的文档夹 CRUD 调 `_mark_edit()`。
  - `SyncEngine.push()` 末尾 `_push_relations()`：当 dirty 时把本机全量关系状态（含墓碑行）加密上传到 `ws/<ws_id>/relations/<dev>.json.enc`（AES-GCM，AAD=`notespan-relations`），成功后清 dirty；
  - `SyncEngine.pull()` 增量拉取末尾 `_pull_relations()`：列出所有设备 relation 文件、解密校验 ws_id、按每条记录 `hlc` 做 LWW 合并；结果新增 `relations_changed`；
  - `snapshot()` 附带 `notebooks`/`doc_notebooks` 全量关系；`_adopt_snapshot` 在同一事务里按 HLC LWW 合并快照中的关系；
  - 合并规则：新 HLC 大者胜（`(hlc_key, hlc)` 比较；旧行无 hlc 时新值直接覆盖），墓碑行保留。
- 前端文档列表双视图：
  - **按月份（默认）**：按文档创建时间（`created_ms`：取文档内块的最小 HLC 时间；仅云端文档用释放时记录的 created_ms）分 `YYYY年MM月` 组，显示全量文档（本地+仅云端），月份倒序、月内按创建时间倒序；
  - **按文档夹**：按文档夹分组显示；一篇文档可同时出现在多个文档夹；“默认笔记本”只显示未加入任何文档夹的文档；
  - 文档悬停 📁 改为「文档夹归属」多选弹窗（勾选多个文档夹，全不选=归默认）；文档夹删除提示改为“仅移出该文档夹，不删除文档”；
  - `GET /api/docs` 文档条目新增 `created_ms`、`notebook_ids`（数组，替代旧的单值 `notebook_id`）；`POST /api/docs/<id>/notebook` 支持 `{notebook_ids:[...]}`（兼容旧的 `notebook_id`）。
- 要素图按文档夹范围：`ai_elements._doc_texts` 按多归属过滤（默认笔记本电脑为无任何归属的文档）；`/api/notebooks` 的 `doc_ids` 默认夹=无归属文档、其他夹=包含该夹的文档。

**涉及文件**：`notespan/workspace.py`、`notespan/sync.py`、`notespan/app.py`、`notespan/ai_elements.py`、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`tests/test_notebook_sync.py`、`tests/test_llm_elements.py`、`README.md`、`docs/TESTING.md`

**测试**：重写/新增文档夹同步测试为 4 个（含多对多归属、删除单夹保留其他归属、快照/新设备、释放恢复与永久删除对齐），全套 **96 个全部通过**。

---

## v0.22 — 文档夹参与云端同步（元数据块走 op 日志）

**新增**
- 文档夹/归属改为通过现有同步协议同步：在保留 `doc_id="__meta__"` 下使用特殊块
  - 文档夹：`id="nb:<notebook_id>"`、`type="notebook"`、`content={"name":...}`、`order_key`；新建/改名/删除分别发 `put`/`put`/`del` op；
  - 文档归属：`id="docnb:<doc_id>"`、`type="doc_notebook"`、`props={"notebook_id":...}`；移动 = `put`，移回默认 = `del`；默认笔记本隐含（不存块，除非改名）；
  - 删除文档夹：发本夹 `del` + 所有本地已知归属该夹的 `docnb:` 块 `del`（文档回默认笔记本）；
  - 元数据块自动进入日志段/快照/合并流程（因果/HLC LWW/冲突规则与普通块一致），其他设备拉取后看到同样的文档夹与归属；旧版本设备会忽略它们不影响正文。
- 旧库迁移 `_migrate_local_notebooks_to_ops`：打开工作区时把旧本地表 `notebooks`/`doc_notebooks` 中的非默认文档夹与归属转为 meta 块 op 并清空旧表（现有“要素图测试”文档夹会在首次打开后自动推送同步）。
- 索引隔离：搜索索引（`_index_block` / `rebuild_search_index`）与要素索引（`_index_elements` / `rebuild_element_index`）跳过 `notebook` / `doc_notebook` 元数据块；文档列表/块查询/释放/恢复/永久删除/快照均不受影响（释放文档时归属块保留）。
- 新增测试 `tests/test_notebook_sync.py`（3 个）：双设备创建/移动/改名/删除文档夹同步；快照引导新设备获得文档夹、默认文档夹改名同步；元数据块不出现在文档列表/搜索索引，释放与恢复后归属保留。

**涉及文件**：`notespan/workspace.py`、`tests/test_notebook_sync.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 3 个，全套 **95 个全部通过**。

---

## v0.21 — 文档夹（笔记本）分组 + 要素图按文档夹生成 + 力导向自动布局

**新增**
- 本地「文档夹」（notebook）结构：`notebooks(id,name,order_key,created_at)` + `doc_notebooks(doc_id,notebook_id)`（本地分组，不参与同步）；默认自动创建「默认笔记本」（id=`default`），未归类的文档都属于它。
  - `GET /api/notebooks`、`POST /api/notebooks`、`PATCH /api/notebooks/<id>`、`DELETE /api/notebooks/<id>`（默认笔记本不可删，删除文档夹时其中文档回到默认笔记本）、`POST /api/docs/<doc_id>/notebook`；`/api/docs` 条目新增 `notebook_id`。
  - 侧栏文档列表按文档夹分组显示（📁 文档夹名 + 文档数 + 「图」按钮切到该文档夹的要素页生成图 + × 删除；双击文档夹名重命名）；顶部「＋夹」新建；每个本地文档悬停出现 📁 按钮弹出「移动到文档夹」。
- 要素图按文档夹隔离：`ai_elements` 的文档收集/摘要/缓存 key 全部按 notebook_id 隔离；`GET /api/elements/graph?notebook_id=`、`POST /api/elements/generate {notebook_id}`；结果 meta 记录 `notebook_id/notebook_name`；要素页新增文档夹下拉选择，切换后读取/生成对应文档夹的图；空文档夹报错提示。
- 要素图布局算法从“类别分列等距 + 直线”改为**确定性力导向布局**：按类别中心做初始环形撒点（带固定种子伪随机）→ 320/220 轮迭代：所有节点两两斥力、有关系的节点按权重弹簧吸引、类别质心牵引、中心弱重力、温度冷却 + 边界约束；边改为二次贝塞尔曲线并带箭头 marker；节点圆半径与标签/副标题随放大视图调整，悬停显示关系/证据。
- 测试：`tests/test_llm_elements.py` 追加 `TestNotebooksAndScopedGraph.test_notebooks_crud_and_graph_scope`：默认笔记本与文档归属、新建/重命名/删除文档夹、移动文档、按文档夹生成要素图时 prompt 只含该夹文档且 doc_ids 过滤、缓存按文档夹隔离、未知文档夹 400、默认夹删除 400、404/401。

**涉及文件**：`notespan/workspace.py`、`notespan/ai_elements.py`、`notespan/app.py`、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`tests/test_llm_elements.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 1 个，全套 **92 个全部通过**。

---

## v0.20 — 高级功能：大模型 API 生成要素图（默认关闭，设置页配置）

**新增**
- 设置页新增「高级功能：大模型要素图（实验，默认关闭）」：`llm_enabled`（默认 false）、`llm_provider`（openai 兼容 / anthropic）、`llm_base_url`、`llm_model`、`llm_api_key`（用 DPAPI 加密存 `llm_api_key_enc`，设置接口只返回 `has_llm_api_key`，不回显明文）、`llm_clear_api_key`、`llm_timeout_sec`（5~600）；提供「测试已保存配置」按钮调用 `POST /api/llm/test`。
- `notespan/llm.py`：轻量 OpenAI 兼容 `/chat/completions` 与 Anthropic `/v1/messages` 客户端（标准库 urllib，无新依赖）；容忍 ```json 包裹/前后缀的 JSON 提取。
- 要素图生成 `notespan/ai_elements.py`：
  - 代码内类别定义：逻辑要素（概念/定义、问题/目标、假设/前提、论断/结论、论证/推导、例证/反例、依据/观察/数据、引用/来源、待解/开放问题）与叙事要素（角色、场景/地点、时间/时期、事件/情节点、目标/动机、冲突/障碍、线索/伏笔、揭示/转折、道具/物件、规则/设定）；关系类型（支撑/推导、依赖/使用、实例化/例证、反驳/对比、时序/先于、出现/位于、持有/使用、回收/照应、约束、同锚共享、相关）；
  - 按当前工作区本地文档构建 prompt（全量文档文本上限 24000 字符，超出截断并标记），调用模型输出 JSON `{elements, relations}`；
  - 结果强校验：类别/角色/关系别名归一、非法类别角色/关系丢弃并计数、doc_ids 过滤、id 唯一化、上限 120 要素 / 300 关系；代码自动计算共享锚点 hubs 与基于关系+同锚的自动分组 groups；
  - 生成结果缓存到本地表 `llm_graph_cache`（含文档 digest；文档变更后 `stale=true`，提示重新生成）；API：`GET /api/elements/graph`、`POST /api/elements/generate`；模型 API 失败 502；未启用 400。
- 前端「要素」标签页（高级功能）：
  - 未启用/未配置时显示引导文案，不联网；
  - 已启用且已缓存时：显示模型、生成时间、文档数、截断/过期提示；按类别着色、自动布局的只读 SVG 要素关系图（点击悬停看锚点/证据）；按逻辑/叙事分组列出要素（角色徽标、锚点、文档、证据）；关系列表（证据+权重）；共享锚点与自动分组；
  - 右上角「生成」调用模型 API（调用期间显示生成中），「刷新」重读缓存；保存设置后若停留在要素页自动刷新。
- 新增测试 `tests/test_llm_elements.py`（5 个）：设置默认关闭/API Key DPAPI 加密不回显/清除/参数校验/401；normalize 结果别名归一与非法项过滤、关系、分组；mock 模型生成→缓存→GET/过期 stale→测试连接→API 失败 502；JSON 提取容错；OpenAI/Anthropic URL 归一化。

**涉及文件**：`notespan/llm.py`、`notespan/ai_elements.py`、`notespan/app.py`、`notespan/workspace.py`（`llm_graph_cache` 表）、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`tests/test_llm_elements.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 5 个，全套 **91 个全部通过**。

---

## v0.19 — 本地训练的中文 NER 模型集成（notes-pan-ml 独立训练工程）

**新增**
- 独立训练工程 `D:\notes-pan-ml`（与主程序分开维护）：
  - 数据：CLUENER2020 中文细粒度 NER（10 类：address/book/company/game/government/movie/name/organization/position/scene），从 HuggingFace 镜像下载 parquet（train 10748 + validation 1343）；
  - 特征：字符窗口/类型/二元组 + jieba 分词与词性（词、词长、词内位置、前后词性）；
  - 模型：`python-crfsuite` CRF（L-BFGS，c1=0.1/c2=0.1，max_iter=150，possible_transitions=True），CPU 训练约 350s，模型 8.6MB；
  - 验证集实体级严格匹配：**micro F1 0.7311（P 0.7532 / R 0.7103），macro F1 0.7237**；name 0.781、organization 0.752、position 0.762、scene 0.580、address 0.557；
  - 产物：`models/cluener2020_crf.model`、`labels.json`、`metrics.json`；`scripts/export_to_notespan.py` 一键复制到主程序。
- 主程序集成：
  - 新增 `notespan/ner.py`（`NerTagger` / `default_tagger` / `tag_text`）：加载 `models/ner/cluener2020_crf.model`，输出 `{start,end,text,label,kind,kind_label}`；CLUENER 标签映射到要素候选类型（name→character、address/scene→place、organization/company/government→organization、position→position、game/movie/book→work）；模型或可选依赖缺失时抛 `NerUnavailable` 供上层回退；`python -m notespan.ner "文本"` 可直接试跑；
  - `notespan/ner_features.py` 与训练工程 `src/features.py` 同一份特征实现（保证训练/推理特征一致）；`requirements-extract.txt` 声明可选依赖 `python-crfsuite`、`jieba`；模型文件放到 `D:\notes-pan\models\ner\`；
  - 新增测试 `tests/test_ner.py`（4 个）：BIO→span 解析、真实模型对已知例句识别出 name/organization/position 与字段完整、空文本、缺模型抛 `NerUnavailable`（无模型时自动 skip 模型用例）。

**涉及文件**：`D:\notes-pan-ml\`（独立工程）、`notespan/ner.py`、`notespan/ner_features.py`、`requirements-extract.txt`、`models/ner/*`、`tests/test_ner.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 4 个，全套 **86 个全部通过**。

---

## v0.18 — 文档同步状态视图（每篇文档的最晚同步时间 / 待同步数）

**新增**
- 段上传时间记录：`segments_local` 新增 `uploaded_at` 列（旧库自动 `ALTER TABLE`，已上传段用其 op 最大 HLC 时间回填）；`SyncEngine.push` 上传成功（含服务端已有同名段的超时恢复路径）时写入当前时间。
- `Workspace.doc_sync_overview()`：按文档统计
  - `pending`：未封段或所在段未上传的 op 数（`json_extract(payload,'$.doc_id')` 关联 `segments_local`）；
  - `last_synced`：包含该文档本机 op 的已上传段的 `MAX(uploaded_at)`（即该文档最近一次成功上传时间）。
- 接口 `GET /api/sync/overview`（`AppState.sync_overview`）：返回
  - `global`：`sync/message/last_sync_at/last_pull_at/pending_ops/auto_push/push_debounce_sec/sync_interval/auto_pull/auto_pull_interval_sec`；
  - `docs`：`/api/docs` 的全部条目（含 `sync_policy/updated_ms/evicted/...`）+ 每篇 `pending_ops` 与 `last_synced_at`（仅云端文档为 0/null）。
- 前端左侧栏新增 **「同步」** 标签页（笔记 / 大纲 / 同步）：
  - 顶部全局摘要：同步状态、最后推送/最后拉取时间、自动推送开/关与全局防抖/定时、待推送总数；
  - 文档列表逐条显示：标题、状态徽标（`已同步` / `待同步 N 条` / `☁ 仅云端` / `云端已删除`）、策略按钮（点击打开该文档同步策略弹窗修改）、`最晚同步：<时间>` 与 `最后编辑：<时间>`（仅云端显示释放大小与更新时间）；
  - 点击本地文档行切回笔记页并打开该文档；每 2 秒轮询时若停留在「同步」页会同步刷新概览；保存文档策略后自动刷新；标题栏有「刷新」按钮。
- 新增测试 `tests/test_doc_sync_policy.py::TestSyncOverview.test_overview_pending_last_synced_and_policy`：初始待同步数/无同步时间；`_sync_once` 后每篇 `pending_ops=0`、`last_synced_at` 写入且 `segments_local.uploaded_at>0`；仅编辑 doc1 时 doc1 待同步、doc2 仍保持已同步；释放后该条目 `evicted=true` 且 `pending_ops=0/last_synced_at=null`；未登录 401。

**涉及文件**：`notespan/workspace.py`、`notespan/sync.py`、`notespan/app.py`、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`tests/test_doc_sync_policy.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 1 个，全套 **82 个全部通过**。

---

## v0.17 — 文档级同步策略（可覆盖全局自动推送节奏）

**新增**
- `Workspace.pending_doc_ops()`：按文档统计未封段本地 op 的条数、最旧/最新 HLC 毫秒时间（`json_extract(payload,'$.doc_id')`）。
- 文档级同步策略（保存在本机 `app-data/config.json` 的 `doc_sync_policies`，**不随笔记同步**）：
  - `inherit`（默认）：跟随全局设置；
  - `debounce` + `debounce_sec`（1~86400）：编辑后长间隔同步——最后一条未推送编辑静默满 N 秒才触发自动推送（忽略全局防抖与全局定时）；
  - `periodic` + `interval_sec`（1~86400）：仅在线定时同步——最早已等待的未推送改动满 N 秒时触发自动推送；
  - `manual`：仅手动推送——不触发自动推送（点「推送」/「生成快照」/其他文档触发自动推送时仍会一并封存上传当前全部待推送改动，因为日志段按设备序号连续打包）；
  - 文档级策略**不受全局 `auto_push` 开关限制**（全局关闭自动推送时，per-doc debounce/periodic 仍按各自节奏触发）；全局 `auth_blocked`/`netdisk_blocked` 或失败退避窗口内不会触发自动推送。
- 调度重构：`AppState._auto_push_due(now)` 取代原 `quick_due/periodic_due`（无本地工作区/单元测试场景回退原全局逻辑），`_worker_step` 改为 `manual_request || snapshot_request || auto_due`；每次自动推送仍封存上传当时全部未封段 op。
- API：`POST /api/docs/<doc_id>/sync-policy`（`mode` + 对应秒数，校验范围与数字类型，非法 400、文档不存在 404、未登录 401；`inherit` 删除覆盖项）；`GET /api/docs` 每个条目新增 `sync_policy`（规范化后的策略）。
- 前端：
  - 左侧文档列表每项标题旁新增 **⏱** 按钮（悬停显示，非默认策略时高亮；tooltip 显示当前策略），点击打开「文档同步策略」弹窗；
  - 弹窗显示文档名、当前全局设置摘要（自动推送开/关 · 编辑后延迟 X 秒 · 定时推送间隔），四个单选项（跟随全局 / 编辑后长间隔同步+秒数 / 仅在线定时同步+秒数 / 仅手动推送），非本模式的秒数输入框自动禁用；保存后更新列表图标并 toast 提示；底部说明本机保存、仅控制“何时触发自动推送”、触发时会一并上传当时全部待推送改动。
- 新增测试 `tests/test_doc_sync_policy.py`（3 个）：策略 API 校验/规范化/持久化/inherit 清除/404/401；`_auto_push_due` 对继承(全局防抖)/长间隔/仅手动/在线定时(全局 auto_push 关闭仍生效)/manual 不阻塞其它文档的判断；`_worker_step` 遵守 300 秒长间隔策略（+10s 不推、+400s 推送成功）。

**涉及文件**：`notespan/workspace.py`、`notespan/app.py`、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`tests/test_doc_sync_policy.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 3 个，全套 **81 个全部通过**。

---

## v0.16 — 独立的「从快照重建」功能（仅拉取与重建解耦）

**新增**
- 独立重建接口 `POST /api/docs/rebuild`（`AppState.rebuild_docs`）：
  - 只从云端最新快照 + 尾日志重建已释放的仅云端文档，**不拉取**其他本地文档的远端改动、不推进增量游标；
  - 支持 `doc_ids` 显式列表，或 `since_ms/until_ms` 按仅云端文档的 `updated_ms`（最后更新/释放时间）筛选；两者都不传 = 全部仅云端文档；
  - 云端已删除（`remote_deleted=1`）的仅云端文档不重建，记入 `failed`（「云端已删除，无法恢复内容」）；云端找不到的记入 `missing`；
  - 错误映射：离线 503、登录失效 401、校验失败 422、其他 400/502；未登录 401；重建期间 `/api/state.progress` 实时显示恢复进度（op=restore），结束后清空；返回 `count/doc_ids/blocks/missing/failed/docs`。
- 前端顶栏新增 **「从快照重建」** 按钮（在「拉取」旁），弹窗：
  - 说明只重建仅云端文档、不拉取其他改动；
  - 时间筛选（开始/结束 `datetime-local`，结束包含整分钟）+ 快捷「最近 1/7/30 天、早于 30 天、全部时间」，按 `updated_ms` 过滤仅云端条目；
  - 预览列表（复选框，显示标题与「更新/释放 时间」；云端已删除的条目灰显、禁选并标「云端已删除」），汇总匹配篇数；按钮显示「重建 N 篇」；
  - 执行时调用 `/api/docs/rebuild`（`doc_ids`），完成后 toast 汇总重建/缺失/失败篇数并刷新文档列表；
  - 轮询加快条件扩展为 `sync === "syncing"` **或** `progress.active`，独立重建时进度面板同样 0.5s 刷新。
- 拉取弹窗的「拉取并重建」勾选项保留：不勾选 = 仅拉取；需要“先拉取再从快照重建”仍可勾选，或分两步：先「拉取」，再点「从快照重建」。
- 新增测试 `tests/test_batch_delete.py::test_standalone_rebuild_only_restores_without_pulling`：独立重建恢复被释放文档到云端最新内容、不把远端新建的 d2 拉进本地、progress 清空；时间窗口过滤（未来窗口 0 篇仍为仅云端、覆盖窗口恢复 1 篇）；云端已删除条目记入 `failed` 不重建；参数校验 400 与未登录 401。

**涉及文件**：`notespan/app.py`、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`tests/test_batch_delete.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 1 个，全套 **78 个全部通过**。

---

## v0.15 — 拉取并重建（拉取时一并从云端重建仅云端文档）

**新增**
- 批量重建：`SyncEngine.restore_docs(doc_ids)` / `_restore_docs_impl` —— 云端状态（最新快照 + 尾日志）只重建一次，一次写入多篇仅云端文档，保留溯源信息与搜索索引；`restore_doc(doc_id)` 复用同一实现；缺失文档记入 `missing`（单篇恢复仍抛 `FileNotFoundError`）；进度标题「正在从云端重建 N 篇文档…」，结束消息汇总恢复篇数/块数与缺失数。
- `evicted_docs` 新增 `updated_ms`（文档最后更新时间，毫秒）：
  - 表结构新增列，并在 `_connect` 里对旧库自动 `ALTER TABLE` + 用 `evicted_at` 回填；
  - 释放时记录文档块的最大 HLC 时间；仅云端期间收到远端 op（`_merge_op` 跳过路径）与采用快照（`_adopt_snapshot`）都会把 `updated_ms` 更新为较大值；`/api/docs` 的仅云端条目返回真实 `updated_ms`。
- 拉取支持「拉取并重建」：`POST /api/pull` 新增 `rebuild_evicted` 布尔参数（`request_pull(..., rebuild_evicted=True)` → 写入 `pull_request` → worker `_pull_once(..., rebuild_evicted)`）：
  - 增量拉取 + `rebuild_evicted=true`：拉取完成后重建**全部**仅云端文档（排除 `remote_deleted`）；
  - 按时间拉取 + `rebuild_evicted=true`：拉取完成后只重建 **`updated_ms`（最后更新或释放时间）落在所选时间窗内**的仅云端文档；
  - 重建结果写入 `last_result.rebuild`（`count/doc_ids/blocks/missing/details`；出错时为 `{"error": ...}` 不影响本次拉取成功）；进度面板会接着显示恢复进度（`op=restore`）。
- 前端拉取弹窗新增勾选项 **「拉取并重建：同时从云端重建仅云端文档」**（根据模式动态提示：增量=全部仅云端文档；按时间=时间段内更新或释放过的仅云端文档），请求体传 `rebuild_evicted`；完成 toast 追加「已重建 N 篇仅云端文档 / 没有需要重建的仅云端文档 / 重建失败原因」；toast 显示时长按文字长度自适应（2.6s~9s）。
- 新增测试（`tests/test_batch_delete.py` 追加 2 个）：`test_restore_docs_bulk_and_updated_ms_tracking`（释放记录 updated_ms、远端编辑更新 updated_ms、批量恢复一次重建多篇、非仅云端 id 被忽略）；`test_pull_and_rebuild_evicted_docs_incremental_and_time`（增量拉取+重建恢复被释放文档到最新内容；按时间拉取窗口不含更新时间则不重建、窗口覆盖则重建成功；进度清空）。

**涉及文件**：`notespan/workspace.py`、`notespan/sync.py`、`notespan/app.py`、`notespan/static/index.html`、`notespan/static/app.js`、`tests/test_batch_delete.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 2 个，全套 **77 个全部通过**。

---

## v0.14 — 按时间维度批量删除（释放本机副本 / 永久删除）+ 仅云端文档跳过提示

**新增**
- 文档级永久删除：`Workspace.delete_doc(doc_id)` 对该文档所有未删除块（含根块、冲突副本）逐块发出 `del` 墓碑 op（根块最后），返回删除块数；其他设备拉取后同步删除。`Workspace.doc_updated_ms()` 按块 HLC wall 计算每篇文档最后更新时间（毫秒）。
- 批量删除接口 `POST /api/docs/batch-delete`（`AppState.batch_delete`）：
  - `mode="evict"`：按选中文档批量释放本机副本（云端保留可恢复）；若任一选中文档有未推送改动，先 `engine.push()` 一次，仍推送失败的文档记入 `failed` 不释放，其余成功；返回 `count/doc_ids/bytes_freed/failed/docs`；
  - `mode="delete"`：批量永久删除（墓碑同步到云端和其他设备），返回 `count/doc_ids/failed/docs`；
  - 支持 `doc_ids` 显式列表，或 `since_ms/until_ms` 按 `updated_ms` 时间范围筛选（均不传 = 全部本机文档）；非法 mode/时间反向/doc_ids 非数组返回 400，未登录 401；
  - `GET /api/docs` 本地文档条目新增 `updated_ms`（仅云端条目为 `null`）。
- 前端文档侧栏新增「批量删除」按钮与弹窗：
  - 操作方式单选：**仅释放本机副本（云端保留，可随时恢复）**（默认）/ **永久删除（云端和其他设备同步后也会删除，不可恢复）**；
  - 时间筛选：开始/结束 `datetime-local`（结束按整分钟包含）+ 快捷按钮「最近 1 天 / 7 天 / 30 天 / 早于 30 天 / 全部时间」；按文档最后更新时间过滤并实时预览匹配列表（复选框全选，显示标题与更新时间），仅列出本机已有副本的文档；
  - 执行按钮按模式显示「释放 N 篇本机副本 / 永久删除 N 篇」，永久删除有二次确认；成功 toast 汇总数量/释放 KB 与失败数；若当前打开的文档被删除/释放则清空编辑区并刷新列表。
- 仅云端文档跳过提示：`_apply_segment` 返回跳过的仅云端 op 数，增量拉取与按时间拉取结果新增 `evicted_skipped`；进度结束消息与前端完成 toast 若存在跳过会提示「N 条仅云端文档改动未合并，点列表 ☁ 仅云端 可恢复」。
- 新增测试 `tests/test_batch_delete.py`（6 个）：`delete_doc` 墓碑全量同步与搜索清理；按时间拉取能应用远端文档删除墓碑（回归验证）；增量/按时间拉取的 `evicted_skipped` 计数且恢复仍取到最新内容；主程序按时间范围批量释放本机副本 / 按 doc_ids 永久删除 / 参数校验与 401；未推送文档批量释放前自动推送并可见于第二设备；永久删除同步到第二设备（列表、文档读取 404、搜索清空）。

**涉及文件**：`notespan/workspace.py`、`notespan/sync.py`、`notespan/app.py`、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`tests/test_batch_delete.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 6 个，全套 **75 个全部通过**。

---

## v0.13 — 拉取 / 云端恢复进度（进度条 + 阶段列表 + 下载字节）

**新增**
- 同步引擎进度事件：`SyncEngine` 新增 `progress_cb` 与进度状态机（`_progress_begin/_progress_update/_progress_step/_finish_progress/_dl_progress_cb`），每次进度变化回调一份快照：`op(pull|restore)`、`title`、`steps[{key,label,state}]`、`message`、`item`、`current/total/done`、`bytes_done/bytes_total`、`bytes_current/bytes_current_total`、`percent`、`active`、`started_at/updated_at`。
  - 增量拉取 `pull()`：阶段「检查/采用快照」→「列出远端日志段」→「下载并合并日志段」；先计算待拉取的连续段计划得到总数，再逐段下载并合并，上报段序号、段名、已下载/总字节、当前文件字节；采用快照时上报候选快照名、大小与字节进度；结束发 100% / active=False / “拉取完成：应用 N 条改动（已采用快照）”。
  - 按时间拉取 `_pull_time_window()`：阶段「列出远端日志段」→「检查并按时间合并日志段」，对每个候选段上报检查/处理进度与耗时窗口内实际合并的条数。
  - 云端恢复 `restore_doc()`：阶段「检查/下载快照」→「下载并重放日志段」→「写入本地并重建索引」。
- WebDAV 流式下载字节进度：`StorageBackend.supports_get_progress`（默认 False）；`WebDavBackend` 支持 `get(name, progress=cb)`，`_request(..., on_chunk=cb)` 以 64KB 分块读取并按 `Content-Length` 上报 `(已下载字节, 总字节)`；`SyncEngine._backend_get` 对支持的后端传入回调（非流式后端退回文件级进度）。
- 主程序：状态新增 `progress` 字段（`_blank_status`、`AppState._on_engine_progress` 挂到 `engine.progress_cb`）；`_pull_once` 开始清空、`finally` 清空；`restore_doc` 在 `finally` 清空；`/api/state` 直接暴露给前端。
- 前端：右下角新增进度面板（`#progress-panel`）——标题、百分比、进度条（未知总量时为滚动不定进度）、当前消息、阶段步骤列表（✓ 完成 / ● 进行中 / ○ 待执行）、底部已完成/总数量、已下载/总字节、当前文件字节、当前文件名、已用时；拉取/恢复进行中轮询间隔从 2s 自动加快到 0.5s（`scheduleStatePoll`）；同步结束弹出结果 toast（“拉取完成：应用 N 条改动，已采用最新快照 / 按时间窗口”，失败时提示错误消息）。
- 新增测试 `tests/test_progress.py`（6 个）：增量拉取事件序列/阶段/总数与单调进度/结束态；采用快照时的快照下载进度；按时间拉取进度；云端恢复进度；WebDAV 分块字节进度（200KB 文件多次回调、终值等于文件大小）；AppState 进度字段写入与拉取后清空。

**涉及文件**：`notespan/sync.py`、`notespan/webdav.py`、`notespan/backend.py`、`notespan/app.py`、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`tests/test_progress.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 6 个，全套 **69 个全部通过**。

---

## v0.12 — 本地仅云端删除（释放本地空间）+ 从云端恢复

**新增**
- 文档级「仅删除本机副本 / 从云端恢复」（为手机等存储受限设备设计，云端与其它设备不受影响）：
  - `Workspace` 新增本地表 `evicted_docs(doc_id, title, order_key, evicted_at, remote_deleted, bytes_freed)`（不参与同步）与 `evict_doc/is_evicted/evicted_doc_ids/list_evicted_docs/pending_ops_for_doc`；`evict_doc` 在单个事务内删除该文档的 `blocks`、`block_history` 与搜索索引（`search_meta`/`search_fts`），返回释放字节数；存在未封段/未上传到网盘的本地 op 时拒绝释放；
  - 释放期间 `_merge_op` 跳过该文档的远端 op（仍推进游标/写 `ops_seen`），仅更新 `evicted_docs` 的标题、顺序与 `remote_deleted` 标记；`_adopt_snapshot` 不将仅云端文档的块写回本地，同样刷新元数据；
  - `SyncEngine.restore_doc(doc_id)` + `_build_remote_temp()/ _best_remote_base()/_tail_segments()`：选择最新可用快照（校验哈希/解密/ws_id，且剩余日志段连续可重放；无可用快照时从全部日志段重放），在内存工作区（`Workspace.ephemeral`，使用临时 `dev_id` 避免生成冲突副本）中重放快照 + 后续所有设备日志段（含本设备已推送段），提取该文档的全部块（含墓碑）并保留 `hlc/src_dev/src_seq/src_deps` 溯源写回本地、重建搜索索引、移除 `evicted_docs` 记录；恢复后的块可与后续远端 op 正常因果合并；
  - `SyncEngine.snapshot()` 本地存在仅云端文档时，先从云端重建这些文档的块并一并写入快照，避免设备释放本地副本后生成的快照/GC 丢文档；
  - 主程序：`GET /api/docs` 返回本地文档 + `evicted` 仅云端条目（合并按 `order_key,id` 排序）；`POST /api/docs/<id>/evict`（有未推送改动时先自动 `engine.push()`，仍失败返回 400）、`POST /api/docs/<id>/restore`（网络/鉴权/校验错误分别映射 503/401/422/502）；对仅云端文档的读取/改名/加块返回 `409 code=evicted`；
  - 前端文档列表：本地文档悬停显示 **☁**「仅删除本机副本」按钮（确认后调用 evict，释放后 toast 约多少 KB）；仅云端文档灰色斜体 +「☁ 仅云端」/「云端已删除」徽标，点击调用 restore 恢复并选中；`loadDocs` 自动选中跳过仅云端文档。
- 新增测试 `tests/test_evict.py`（7 个）：`test_evict_then_restore_after_remote_edits`、`test_evict_blocked_with_unpushed_ops`、`test_snapshot_with_evicted_doc_keeps_doc_restorable`（释放本机副本后生成快照 + 删日志，新设备从快照可见文档、本机从快照恢复）、`test_snapshot_adopt_does_not_resurrect_evicted_doc`、`test_remote_delete_while_evicted_marks_cloud_deleted`、`test_api_evict_restore_and_second_device`、`test_restore_offline_returns_503`。

**涉及文件**：`notespan/workspace.py`（`DocEvictedError`、`evicted_docs` 表、evict/pending 方法、`_merge_op`/`Workspace.ephemeral`）、`notespan/sync.py`（`restore_doc`、云端状态重建、`snapshot`/`_adopt_snapshot` 仅云端处理）、`notespan/app.py`（列表/读取/evict/restore API 与校验）、`notespan/static/app.js`、`notespan/static/style.css`、`tests/test_evict.py`、`README.md`、`docs/TESTING.md`

**测试**：新增 7 个，全套 **63 个全部通过**。

---

## v0.11 — 文档与图收尾

**新增/维护**
- 新增 `docs/notes-pan-lifecycle.drawio`（两页）：
  - 启动时序（冷启动）：用户/Edge UI → `main()`/`boot()`/`/api/login` → 后台线程（SyncWorker、baidu-auth、baidu-account）→ AList → 百度网盘/开放平台；
  - 生命周期与运行状态机：进程/线程生命周期、退出/重启续传、`idle/syncing/ok/offline/auth_required/netdisk_expired/error/未登录` 状态转换、`_worker_step` 单次调度循环。
- `docs/notes-pan.drawio`（结构图 + 模块图）同步到最新：补充 `htmlsafe.py`、素材（`/api/assets/upload` `/raw`）、`/api/search`、`/api/settings`、冲突处理、富文本工具栏/大纲、`test_search.py`（8）/`test_assets.py`（5）；更新测试总数 56、CHANGELOG 至 v0.11、文档索引含 lifecycle 图。
- `README.md` 整理：
  - 标题/简介更新为完整应用（不再是 PoC 内核）；修正 Windows 启动路径转义问题；补充启动步骤（AList + 主程序 + 首次登录字段）；
  - 补充素材同步级别设置项、自动化默认策略（自动只推送、拉取默认手动）；
  - 目录/测试数量（56）、测试覆盖表补齐 Assets 用例、文档列表加入 lifecycle 图与 CHANGELOG v0.11；
  - 重写「已知边界 / 下一步」，去除“资产/UI 未实现”等过期描述，改为当前真实边界（素材 GC/分片、嵌套列表、搜索范围、保守 GC、单进程锁、加密参数、同源前端等）。
- `docs/TESTING.md`：确认总计 56 个测试（`test_notespan.py` 18 + `test_webdav.py` 6 + `test_app.py` 19 + `test_search.py` 8 + `test_assets.py` 5）与各节用例一致，补充对启动/生命周期图的引用。

**涉及文件**：`README.md`、`CHANGELOG.md`、`docs/TESTING.md`、`docs/notes-pan.drawio`、`docs/notes-pan-lifecycle.drawio`

**测试**：仍为 **56 个全部通过**（文档维护，无代码逻辑变更）。

---

## v0.10 — 富文本块（原生 HTML）+ 文件/图片素材（按需从网盘拉取）+ 素材同步级别 + 大纲导航

**新增**
- 富文本块（HTML，不再使用 Markdown）
  - 块内容支持 `content.html`（+ 派生 `content.text` 供搜索/冲突显示/摘要）；旧数据 `content.text` 兼容显示。编辑器由 `textarea` 改为 `contenteditable`：
    - 块类型：正文 / 一级标题(h1) / 二级标题(h2) / 三级标题(h3) / 无序列表(ul) / 有序列表(ol) / 引用(quote) / 代码块(code)，带对应样式与列表标记；
    - 行内格式：加粗、斜体、下划线、删除线、行内代码、清除格式；**文字颜色**（`foreColor`）；**块底色**（`props.bg_color`，可清除）；
    - Enter 新建下一段、Shift+Enter 换行、空块 Backspace 删除；自动保存为 `content:{html,text}`。
  - HTML 安全清洗 `notespan/htmlsafe.py`：白名单标签/属性（b/strong/i/em/u/s/strike/code/br/span/div/font/a/img/mark/sub/sup），只保留安全 `style` 属性与颜色值、安全 `href`（http/https/mailto/#），`data-asset` 必须为 64 位 sha256；去除 script/iframe/事件属性/javascript:/data 图片；`html_to_text` / `content_to_text` 供纯文本提取。
  - `Workspace.update_block` 支持 `type` 与 `content`（块类型校验，禁止改 doc 根块类型）；AppState 保存前做 `sanitize_html` 并补全 `text`；搜索索引对 HTML-only 块自动用 `html_to_text` 提取文本。
- 素材（文件/图片）系统
  - 工作区新增 `assets` 表 + 本地缓存 `workspace/assets/<sha256>`；远端加密存储 `ws/<ws_id>/assets/<sha256>.enc`（AES-256-GCM，aad=`notespan-asset`，下载后校验 sha256）。
  - `POST /api/assets/upload`（multipart `file`）：保存本地、算 sha256、按文件名后缀解析同步级别，返回 `{hash,name,mime,size,level,raw_url}`。
  - `GET /api/assets/<hash>/raw`：本地有缓存直接返回；没有则按需从网盘拉取→解密→校验 sha256→写缓存→返回；`off` 级别禁止远端拉取；未登录 401、校验失败 422、离线 503。
  - 推送时 `_upload_pending_assets(manual)` 按级别上传：`auto`/`on_demand` 随自动推送上传，`manual` 只在手动「推送/生成快照」时上传，`off` 永不上传；`last_result.assets_uploaded` 记录数量。
  - 块工具栏：「插入文件」（上传后插入 `<a data-asset data-name data-mime>` 链接，点击链接时本地无缓存则从百度网盘拉取并打开/下载）、「插入图片」（`<img data-asset>`；支持编辑器内**粘贴图片文件**自动上传插入）。
    - 图片渲染按级别：`auto` 自动加载（拉取同文本级，显示即取）；`on_demand`/`manual` 显示占位，点击后才从网盘拉取；`off` 提示不同步。
    - 点击文件链接/占位图片通过 `/api/assets/<hash>/raw` 按需拉取；图片/文本/pdf 新窗口打开，其余下载。
- 设置（`GET/POST /api/settings`）新增素材级别配置
  - `asset_default_level`：未匹配后缀时的默认级别；
  - `asset_rules`：按后缀顺序匹配的规则列表（规范化后缀、校验级别），默认包含：图片 `png,jpg,jpeg,gif,webp,bmp,svg,ico` → auto；音视频 `mp4,mov,avi,mkv,webm,mp3,wav,flac,aac,ogg` → manual；压缩包/安装包 `zip,rar,7z,tar,gz,iso,exe,msi` → manual；文本/文档/Markdown/HTML `txt,md,markdown,html,htm,json,xml,csv,tsv,yaml,yml,log,pdf,doc,docx,xls,xlsx,ppt,pptx` → on_demand；临时文件 `tmp,part,bak,swp` → off；
  - `asset_max_upload_mb`（默认 200，1~4096）；
  - 界面设置弹窗新增「文件 / 图片素材同步级别」：默认级别下拉 + 可增删的后缀规则行（后缀串 + 级别），保存后立即生效。
- 大纲导航
  - 侧栏新增「笔记 / 大纲」标签页；大纲列出当前文档的 h1/h2/h3 块（按级别缩进，实时随编辑/改类型刷新），点击跳转到对应块并闪烁定位；无标题时给出设置提示。
- 其它：搜索界面与冲突处理界面继续复用新的富文本块内容（冲突文本取 `content.text`）。

**涉及文件**
- 新增：`notespan/htmlsafe.py`、`tests/test_assets.py`
- 修改：`notespan/workspace.py`（assets 表、块类型/内容更新、HTML 文本索引、search_meta 维护不变）、`notespan/app.py`（素材上传/拉取/推送、设置校验与 `asset_level_for`、block PATCH 支持 content/type）、`notespan/static/index.html`、`style.css`、`app.js`（富文本编辑器/工具栏/上传粘贴/大纲/设置素材规则/图片按级别加载）
- 文档：`README.md`、`docs/TESTING.md`、`docs/notes-pan.drawio`

**修复**
- 重建前端编辑器时遗漏 `scheduleTitleSave/saveTitle` 导致脚本初始化报 `ReferenceError`（无头 Edge 检查发现并补回）。
- `_upsert` 统一挂搜索索引的时机修正（覆盖远端合并/快照重放而不只本地 emit）。

**测试**：51 → **56 个全部通过**（`test_notespan.py` 18 + `test_webdav.py` 6 + `test_app.py` 19 + `test_search.py` 8 + `test_assets.py` 5）。

---

## v0.9 — 本地块级搜索（FTS5 + 时间前置过滤 + 多种查询方式 + 搜索界面）

**新增**
- 搜索模块 `notespan/search.py`
  - CJK 分词：NFKC + 小写；连续 CJK 段输出 **单字 + 相邻二元组**（`块式笔记` → `块 式 笔 记 块式 式笔 笔记`）；英文/数字按词；解决 FTS5 `unicode61` 不分中文、`trigram` 不支持 1~2 字查询的问题（实测 SQLite 3.39.4 支持 FTS5 `unicode61`/`trigram`）。
  - 三种查询方式：
    - `fts`（默认）：分词全文，`title_tokens` 权重 6 / `body_tokens` 权重 1（bm25），支持中文单字/双字/多关键词 AND、英文大小写不敏感；
    - `substring`：大小写不敏感的字面子串（任意符号、路径、`100%` 等）；
    - `regex`：Python 正则（非法正则返回 400）。
  - **时间前置过滤**：`since_ms` / `until_ms` 对 `search_meta.hlc_wall`（块最后一次 op 的 HLC 墙钟毫秒）先在 `search_meta` 上过滤（`idx_search_meta_hlc` / `idx_search_meta_doc` 索引），再与 FTS `MATCH` 连接或做子串/正则匹配；窗口外的块不会进入文本匹配。
  - 过滤/排序/分页：`doc_id`、`types`（doc/paragraph/heading/code/quote/…）、`include_conflict`（默认排除冲突副本，开启后带 `is_conflict_copy` 标记）、`sort=relevance|time`、`limit`（1..100）/`offset`；子串/正则扫描上限 5000 条并返回 `truncated`。
  - 返回按文档分组的命中（`groups[].hits[]`），包含原文、块类型、`hlc_wall`、`matches` 高亮区间（重叠合并）；标题命中标 `title_hit`（匹配 doc 根块）。
- 索引维护（`notespan/workspace.py`）
  - 新增 `search_meta`（原文/块类型/doc_title/hlc_wall/is_conflict_copy/props）+ `search_fts`（FTS5，rowid 与 `search_meta.id` 对齐）。
  - 所有块写入统一经过 `_upsert()` → `_index_block()` 增量更新：本地编辑、远端合并、冲突副本、冲突解决、删除（从索引移除）、文档改名（更新该文档所有块 `doc_title` 与标题 token）。
  - 快照 adopt（`sync._adopt_snapshot`）先清空搜索表，再用快照块 `_upsert` 重建；本地未同步 op 重放同样入索引。
  - 启动/打开工作区检查 `sync_state.search_schema_version`，缺失/版本不符自动 `rebuild_search_index()` 全量重建；索引纯本地派生数据，不参与同步。
- 主程序（`notespan/app.py` / `notespan/static/`）
  - `AppState.search()` + `GET /api/search`：参数校验（模式/排序/时间范围/limit/offset/regex），未登录 401、非法参数 400。
  - 顶栏新增「搜索」按钮 + **Ctrl+K** 快捷键；搜索弹窗：
    - 关键词输入（350ms 防抖 / Enter 立即搜索）、查询方式下拉（全文/子串精确/正则表达式）；
    - 范围（全部/当前文档）、类型、排序（相关度/时间最新）、包含冲突副本开关；
    - 时间过滤区：`datetime-local` 开始/结束 + 「最近 1 天 / 7 天 / 30 天 / 全部时间」快捷按钮，提示“先按时间过滤（块更新时间）”；
    - 结果按文档分组：文档标题、标题命中标记、命中块类型标签（冲突副本高亮标记）、更新时间、`<mark>` 高亮（后端 `matches`）；点击命中打开文档并滚动到对应块闪烁定位（标题命中定位到标题输入框）。
    - 离线可用（仅查本地索引）。

**涉及文件**
- 新增：`notespan/search.py`、`tests/test_search.py`
- 修改：`notespan/workspace.py`（search schema、`_index_block` / `rebuild_search_index` / `_ensure_search_index`、`_upsert` 挂钩）、`notespan/sync.py`（adopt 清空索引表）、`notespan/app.py`（`search()`、`/api/search`）、`notespan/static/index.html`、`style.css`、`app.js`
- 文档：`README.md`、`docs/TESTING.md`、`docs/notes-pan.drawio`

**测试**：43 → **51 个全部通过**（`test_notespan.py` 18 + `test_webdav.py` 6 + `test_app.py` 19 + `test_search.py` 8）。

---

## v0.8 — 拉取冲突处理界面

**新增**
- 冲突解决内核（`notespan/workspace.py`）
  - `Workspace.resolve_conflict(copy_id, action, merged_text=None)`：对拉取产生的「冲突副本」块（`props.conflict_copy_of`）执行解决动作，并作为本地 op 同步给其他设备：
    | action | 行为 |
    |---|---|
    | `keep_original` | 保留原块，删除冲突副本（丢弃副本内容） |
    | `use_copy` | 原块内容 ← 副本内容（原块被删则复活），删除副本 |
    | `keep_both` | 去掉副本的冲突标记，副本转为普通块（两块都保留） |
    | `merge` | 原块文本 ← `merged_text`，删除副本 |
  - 非法动作/非冲突副本/重复处理抛 `ValueError`，不存在抛 `KeyError`。
- 主程序 API（`notespan/app.py`）
  - `GET /api/conflicts`：列出所有待处理冲突（副本/原块文本、原块是否已删、文档标题、来源 HLC、该块最近 10 条 `block_history` 历史版本）。
  - `POST /api/conflicts/<copy_id>/resolve`：`{action, merged_text?}` → 调 `resolve_conflict`，返回最新冲突列表与状态；处理会触发 `_mark_edit`（自动推送开关打开时自动同步）。
  - 状态新增 `conflicts` 计数（在 `_refresh_pending_locked` 中统计 `deleted=0 AND props LIKE '%conflict_copy_of%'`），随 `/api/state` 下发。
- 主程序界面（`notespan/static/`）
  - 顶栏在有冲突时出现红色「冲突处理 N」按钮；拉取后冲突数增加会 toast 提醒“发现 N 个拉取冲突”。
  - 「拉取冲突处理」弹窗：逐条卡片展示原块版本 vs 冲突副本（只读），可展开查看 `block_history` 历史版本；提供「合并结果」可编辑文本框（默认原块 + 副本拼接，可改）；四个按钮：采用原块 / 采用冲突副本 / 保留两份（副本转为普通块）/ 应用合并结果；处理完自动刷新冲突列表、状态与当前笔记编辑器。

**涉及文件**
- `notespan/workspace.py`：`resolve_conflict`
- `notespan/app.py`：`list_conflicts` / `resolve_conflict` / `conflicts` 状态计数 / `/api/conflicts` 路由
- `notespan/static/index.html`、`style.css`、`app.js`：冲突按钮/徽标、冲突处理弹窗、卡片渲染与动作调用
- `tests/test_notespan.py`：新增 `TestConflictResolution`（2 个用例：四种动作本地结果 + 双端同步；非法参数/重复处理报错）
- `tests/test_app.py`：新增 `test_conflicts_api_list_resolve_and_counts`
- `README.md`、`docs/TESTING.md`、`docs/notes-pan.drawio`

**测试**：40 → **43 个全部通过**（`test_notespan.py` 18 + `test_webdav.py` 6 + `test_app.py` 19）。

---

## v0.7 — 「设置」页面：推送/拉取自动化、定时、压缩规则可配置

**新增**
- 主程序设置 API（`notespan/app.py`）
  - `GET /api/settings` 读取当前设置；`POST /api/settings` 校验并保存到 `app-data/config.json`，同时刷新运行中的调度状态；设置也随 `/api/state` 的 `config.settings` 下发给界面。
  - 可配置项（默认值）：
    | 键 | 默认 | 说明 |
    |---|---|---|
    | `auto_push` | `true` | 自动推送（编辑后防抖 + 定时）；关掉后只能手动「推送」 |
    | `push_debounce_sec` | `2.0` | 编辑后延迟多少秒自动推送 |
    | `sync_interval` | `30` | 定时推送间隔（秒，0 = 关闭定时推送） |
    | `auto_pull` | `false` | 是否允许定时自动拉取（默认手动） |
    | `auto_pull_interval_sec` | `300` | 自动拉取间隔（秒，最小 10） |
    | `auto_compact` | `true` | 自动压缩：达到段数阈值后自动快照 + 清理旧日志段 |
    | `compact_after_segments` | `20` | 累计多少段后自动压缩 |
    | `compact_retain_hours` | `24.0` | 旧日志保留小时数 |
    | `compact_keep_segments` | `2` | 每设备至少保留最新段数 |
    | `pull_default_hours` | `24` | 「按时间拉取」弹窗默认最近 N 小时 |
  - 校验：布尔/数字类型与范围校验，非法输入返回 400 且不修改配置；压缩相关设置变化时自动重建 `SyncEngine`（`auto_compact=false` 时 `compact_after_segments` 传 0 停用压缩）。
  - 调度重构：`AppState._worker_step(now=None)` 从 worker 循环中拆出（便于测试）；手动拉取请求优先于自动推送；`auto_push=false` 时编辑防抖/定时推送都跳过，但手动推送/快照不受影响；`auto_pull=true` 时按 `next_pull_at` 定时增量拉取（成功/失败都会推进下一次时间，失败退避 ≥30 秒）。
  - `_sync_once` 成功后按配置的 `sync_interval` 计算下次定时推送（0 视为关闭）；启动/登录时按 `auto_pull` 初始化 `next_pull_at`。
- 主程序界面（`notespan/static/`）
  - 顶栏新增「设置」按钮与设置弹窗：分「推送 / 拉取 / 日志压缩」三组，含开关与数字输入，底部只读说明合并规则/拉取规则/压缩规则。
  - 「拉取」弹窗的时间范围默认值读取 `pull_default_hours`。
  - 保存设置后立即刷新状态与提示。

**涉及文件**
- `notespan/app.py`：`get_settings` / `update_settings` / `_worker_step` / `_make_engine`（`auto_compact` 开关、复用 backend）/ `/api/settings` 路由 / `public_state.config.settings`。
- `notespan/static/index.html`、`style.css`、`app.js`：设置按钮、设置弹窗、读取/保存设置、拉取默认时间范围。
- `tests/test_app.py`：新增 `TestSettings`（3 个用例）。
- `README.md`、`docs/TESTING.md`、`docs/notes-pan.drawio`。

**测试**：37 → **40 个全部通过**（`test_notespan.py` 16 + `test_webdav.py` 6 + `test_app.py` 18）。

---

## v0.6 — 手动拉取（增量 / 按时间）+ 日志压缩（自动快照 + 旧段 GC）

**背景**：日志段随时间积累会让拉取重放和远端列表变慢；UI 只有“立即同步”，没有明确的拉取入口。

**新增**
- 同步引擎（`notespan/sync.py`）
  - `SyncEngine.pull(since_ms=None, until_ms=None)`：
    - 默认/增量：游标顺序拉取 + 自动采用最新快照（原有行为，推进 `applied_cursor` / `last_hash`）。
    - 按时间拉取（`since_ms` / `until_ms`，epoch 毫秒）：只合并 HLC 时间落在窗口内的 op；**不采用快照、不推进增量游标**（`ops_seen` 仍去重），之后做一次正常增量拉取会补齐被跳过的旧 op，不会丢数据/重复应用。
    - 段时间范围缓存 `sync_state.segment_times`（首次需解密段获取，之后免下载）。
    - 时间拉取校验：密文哈希 + `ws_id/dev/seq 区间/count/op 连续性`（不校验 `prev_hash` 链，因为旧段可能已被压缩清理）。
  - 日志压缩（自动）：`_maybe_compact()` / `_gc_old_segments()`：
    - 自上次快照以来上传段数达到阈值（默认 20，可配置 `compact_after_segments`）→ 自动生成快照；
    - 删除被快照 `included` 覆盖、且超过保留时间（默认 24h，`compact_retain_hours`）、并保留每设备最新 K 段（默认 2，`compact_keep_segments`）之外的旧远端日志段；
    - 快照基线记录在 `sync_state.segments_at_last_snapshot`；压缩失败不影响已成功的上传。
- 主程序（`notespan/app.py`）
  - 自动同步改为 **只推送**（编辑后 2 秒防抖 + 30 秒轮询上传本地改动）；**拉取改为手动**。
  - 新 API：`POST /api/push`、`POST /api/pull`（`{"mode":"incremental"}` 或 `{"mode":"time","since_ms":...,"until_ms":...}`，校验时间范围）；`/api/sync` 保留为“推送 + 全量增量拉取”。
  - `_push_once`（原 `_sync_once` 语义）与 `_pull_once` 分离；`_report_sync_exception` 统一错误分类；状态新增 `last_pull_at`（持久化到工作区 `sync_state`，重启后仍显示）。
  - 错误处理复用：拉取期间 401/离线/配额/校验失败同样进入横幅提示与对应状态。
- 主程序界面（`notespan/static/`）
  - 顶栏按钮改为：**推送** / **拉取** / **生成快照** / 账号·重新登录 / 退出登录。
  - 「拉取」弹窗：可选「增量拉取（自动采用最新快照）」或「按时间拉取」；按时间模式提供开始/结束 `datetime-local` 与「最近 1 小时 / 24 小时 / 7 天」快捷按钮，显示上次拉取时间。
  - 手动拉取完成后自动刷新当前笔记列表与编辑器内容。
- 配置默认值：`compact_after_segments=20`、`compact_retain_hours=24.0`、`compact_keep_segments=2`。

**修复**
- （无独立 bug 修复；含一处 UI 细节：拉取后紧跟自动推送时，刷新等待同步结束再执行，避免错过编辑器刷新。）

**涉及文件**
- 修改：`notespan/sync.py`、`notespan/app.py`、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`
- 测试：`tests/test_notespan.py`（新增 `TestManualTimePull`、`TestCompaction`）、`tests/test_app.py`（新增 `test_manual_push_and_pull_api_time_window`，调整 E2E 使用手动 `_pull_once` / FakeEngine 适配 push-only）
- 文档：`README.md`、`docs/TESTING.md`、`docs/notes-pan.drawio`

**测试**：34 → **37 个全部通过**（`test_notespan.py` 16 + `test_webdav.py` 6 + `test_app.py` 15）。

---

## v0.5 — 账号退出/重登 + 百度授权解除 + 文档与结构图

**新增**
- 主程序「退出登录 / 重新登录」：
  - 顶栏新增 `退出登录` 按钮（登录后显示）与 `账号 / 重新登录` 按钮。
  - `POST /api/logout`：停止同步、关闭工作区连接、清除 DPAPI 保存的网盘服务密码与缓存的百度账号信息；**本地笔记与工作区口令保留**（下次只需输入网盘账号+密码）。
  - 登录弹窗按状态区分：首次设置 / 加入已有工作区 / 退出后重新登录 / 登录态下手动重登。
- 百度网盘授权解除：
  - 「百度网盘账号与授权」弹窗新增 `退出百度账号（解除授权）`。
  - `POST /api/baidu/logout`：清空 AList 百度存储中的 `refresh_token` / `AccessToken` 并停用该存储、清除 `baidu_account`、删除专用 Edge 授权配置目录 `app-data/baidu-auth-profile`（清掉百度登录 Cookie）、置 `netdisk_blocked` 暂停自动同步；本地笔记与 AList 登录保留。
  - 重新授权成功后自动恢复启用存储、清空 `netdisk_blocked`、更新百度账号显示。
- 项目文档：
  - `docs/notes-pan.drawio`：2 页图 —— 「系统结构图」「模块图（代码文件映射）」。
  - `docs/TESTING.md`：测试矩阵（每个测试文件/用例 → 验证点 → 对应模块）。
  - `CHANGELOG.md`：本文件。

**修复**
- 百度网盘弹窗「点一下闪一下」：历史 `reauth=success` 状态被前端误当成本次授权完成而自动关窗；改为仅本次弹窗内发起的授权流程才自动关闭，历史状态只显示“上次授权成功”。
- 退出百度账号时同步清理专用 Edge Profile，确保下次授权必须重新输入百度账号密码（不再用残留 Cookie 自动通过）。

**涉及文件**
- `notespan/app.py`：`AppState.logout`、`AppState.logout_baidu`、`netdisk_blocked` 调度、`/api/logout`、`/api/baidu/logout`、`has_saved_passphrase`、`shutil` 清理 profile。
- `notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`：退出/重登按钮、百度退出按钮、弹窗轮询状态修复、`resetNotesView`。
- `tests/test_app.py`：新增 `test_logout_keeps_local_notes_and_relogin_needs_only_account_password`、`test_baidu_logout_clears_authorization_and_disables_storage`；`test_exchange_code_persists_account_and_status` 增加 `netdisk_blocked` 复位断言。
- `README.md`：补充退出/重登、百度账号维护、文档入口。

**测试**：34 个全部通过（`test_notespan.py` 14 + `test_webdav.py` 6 + `test_app.py` 14）。

---

## v0.4 — 主程序（桌面应用）+ 状态提示 + 百度账号维护

**新增**
- 主程序 `notespan/app.py`（Flask 本地服务 127.0.0.1:8765）+ 前端 `notespan/static/`，用 Edge `--app` 窗口打开；`start_notes.bat` 启动（pythonw 无控制台）。
- 笔记功能：笔记列表、新建/重命名笔记、块编辑器（Enter 新建下一段、空行 Backspace 删除、自动保存、冲突副本标记）、立即同步、生成快照。
- 状态机与提示：
  - 顶部胶囊：服务在线/离线/未启动、网盘已登录/登录失效/百度授权异常/离线、已同步/同步中/离线/出错、待同步条数、百度账号。
  - 横幅：离线（本地保存自动补同步）、服务未启动（可一键拉起 AList / 自动尝试拉起）、网盘登录失效（重新输入账号+密码）、百度授权异常（重新授权弹窗）、空间配额/校验失败/同步错误。
  - 后台同步线程：编辑后约 2 秒防抖 + 30 秒轮询；401→`auth_required`、`NetworkError`→离线、`QuotaExceededError`→配额提示、`IntegrityError/ChainError`→校验失败提示。
- 凭据保存：`notespan/secret.py` 使用 Windows DPAPI（`CryptProtectData`）加密账号密码与工作区口令到 `app-data/config.json`；重启自动登录。
- 多设备加入：同网盘地址 + 账号密码 + 原工作区口令自动 `Workspace.join`（口令错误提示，不建重复工作区）。
- 百度账号维护（用户选定“官方授权页登录”方案）：
  - 通过 refresh_token 调百度 `uinfo` 获取并保存百度账号显示（当前 `测试账号`）。
  - `BaiduBrowserSession`：独立 Edge Profile + 本地 `--remote-debugging-port`，官方 OAuth 页授权后轮询 `/json/list` 自动捕获回调里的 `code=`，本机换 token → 写回/缺失时创建 AList `BaiduNetdisk` 存储；失败保留手动粘贴回调地址。
  - 发现并处理 **百度 refresh_token 轮换**：刷新得到的新 `refresh_token` + `access_token` 写回 AList 存储。
- 新增模块：`notespan/app.py`、`notespan/secret.py`、`notespan/static/*`、`start_notes.bat`。

**修复**
- 快照 adopt 后把 `included` 写入 `knowledge_base`：修复“新设备用快照引导后再编辑正常内容被误判成并发冲突生成冲突副本”的 bug（`notespan/sync.py`、`notespan/workspace.py`，新增回归测试 `TestSnapshotCausality`）。
- SQLite 跨线程访问错误：`Workspace._connect` 改为 `check_same_thread=False`，应用层用 `AppState.lock` 串行化（Flask 请求线程 + 同步线程 + 授权线程共享连接）。
- 前端 `hidden` 属性被 `.pill` / `.empty` 的 `display` 覆盖：CSS 增加 `[hidden] { display: none !important; }`。
- 工作区不匹配保护：`SyncEngine._ensure_remote_key` 发现远端 `meta/key.enc` 的 `ws_id` 与本地不一致时抛 `IntegrityError`，避免把两套工作区混写。
- AList 登录错误响应（HTTP 200 + code 400）归类为 `AuthError`。

**涉及文件**
- `notespan/sync.py`、`notespan/workspace.py`、`notespan/webdav.py`、`notespan/backend.py`、`notespan/__init__.py`
- `notespan/app.py`、`notespan/secret.py`、`notespan/static/index.html`、`notespan/static/style.css`、`notespan/static/app.js`、`start_notes.bat`
- `tests/test_app.py`（新增主程序 API/状态/离线/重启/百度账号维护测试）、`tests/test_notespan.py`（快照因果测试）

**测试**：13 → 20（快照因果）→ 28（主程序 8）→ 32（百度账号维护 4）→ 33（退出登录）/ 34（百度解除授权）。

---

## v0.3 — WebDAV 后端 + 真实 AList / 百度网盘联调

**新增**
- `notespan/webdav.py`：`WebDavBackend`（纯标准库 urllib）—— `PROPFIND Depth:1` 递归 list、`GET/PUT/DELETE/MKCOL`（自动建父目录并缓存）、Basic 认证、默认直连不走系统代理；错误映射 401→`AuthExpiredError`、507/413→`QuotaExceededError`、网络/超时→`NetworkError`、404→`FileNotFoundError`、其余→`BackendError`。
- `notespan/minidav.py`：进程内迷你 WebDAV 服务（测试/本地开发）。
- CLI 支持 WebDAV：`--remote` 为 `http(s)://...` 时走 `WebDavBackend`，新增 `--webdav-user/--webdav-pass`。
- 下载并本地运行 AList v3.70.0（`tools/alist/alist.exe`，数据目录 `tools/alist/data`，127.0.0.1:5244）；挂载 Local 存储 `/` 用于实测。
- 百度网盘接入：本机用授权码置换 `refresh_token`，经 AList 管理 API 创建 `BaiduNetdisk` 存储（`/baidu`），在百度网盘创建 `notes-pan` 目录；notes-pan 远端 URL 定为 `http://127.0.0.1:5244/dav/baidu/notes-pan`。
- 实测：A init/doc/append → sync --snapshot → B join（快照引导）→ edit → sync → A pull 全链路经 AList 写入/读回百度网盘成功。

**修复**
- `order.key_between` 公共前缀未使用 `b[:i]` 导致前插返回重复键（`'01' < '01'` 失败）。
- 冲突副本创建时 loser 缺少 `hlc` 字段（`KeyError: 'hlc'`）。
- SQLite `remote_segments` UPSERT 语句误写为 `UPDATE` 导致语法错误。
- 并发追加同一父块可能算出相同 `order_key`：所有排序查询加 `id` 二级排序，保证各端顺序一致。
- WebDAV `MKCOL` 已有目录返回 405/3xx 视为已存在。

**涉及文件**
- 新增：`notespan/webdav.py`、`notespan/minidav.py`、`tests/test_webdav.py`
- 修改：`notespan/cli.py`、`notespan/order.py`、`notespan/workspace.py`、`notespan/sync.py`、`notespan/backend.py`、`notespan/__init__.py`、`README.md`

**测试**：19 个通过（内核 13 + WebDAV 6）。

---

## v0.2 — 同步协议健壮性补全（同属 P0）

**新增/完善**
- 冲突判定：op 携带 `deps`（生成时已知的各设备游标），区分因果先后与真并发；仅真并发且内容不同才生成冲突副本（且只由败者设备生成，全局恰好一份）；败者内容进 `block_history`。
- 快照：`SyncEngine.snapshot()`（全量 blocks + included 游标 + last_hash + hlc_max）与 `_maybe_adopt_snapshot`（快照覆盖本地所有游标才 adopt，重放本地未包含的 op）。
- 上传幂等：PUT 超时但服务端已成功时，下次 push 通过 list 发现同名文件直接标 `uploaded`；失败指数退避并保持段链顺序。
- 段校验：密文哈希、`ws_id/dev/seq 区间/count`、`prev_hash` 链、op 连续性；`ChainError`。
- 拉取事务性：`ops_seen + 合并 + approved_cursor + last_hash` 单事务提交，崩溃回滚可重试。
- 顺序键：并发 append 撞键用 `(order_key, id)` 排序保证确定性。

**涉及文件**：`notespan/workspace.py`、`notespan/sync.py`、`notespan/pack.py`、`notespan/crypto.py`、`notespan/hlc.py`、`notespan/backend.py`、`notespan/cli.py`、`tests/test_notespan.py`

**测试**：从 13 增至 20（含冲突副本、崩溃回滚、篡改拒绝、链校验、PUT 超时、快照恢复、快照因果回归）。

---

## v0.1 — 同步内核 PoC（P0）

**新增**
- 本地优先块模型：SQLite `blocks`（文档 = `type='doc'` 根块；`order_key` 使用 fractional indexing）；`ops_local` 本地 op log（含 `deps`）。
- 混合逻辑时钟 `hlc.py`（`wall:counter:dev`，observe 合并）。
- 加密 `crypto.py`：工作区随机 32B 密钥；口令经 scrypt 派生 KEK 包住密钥（`key.enc`）；数据 AES-256-GCM（`NPE1`）。
- 段/快照格式 `pack.py`：`NPK1` + zstd + JSON，文件名带 seq 区间与密文哈希前 16 位。
- `StorageBackend` 抽象 + `LocalDirBackend`；`SyncEngine`：seal → push（追加 `logs/<dev>/`）→ pull（游标顺序重放）→ snapshot。
- CLI：`init / join / doc / append / edit / delete / ls / sync / snapshot / status / demo`。
- `tests/test_notespan.py` 13 个测试；`README.md` 初版。

**涉及文件**：`notespan/__init__.py`、`hlc.py`、`crypto.py`、`order.py`、`pack.py`、`backend.py`、`workspace.py`、`sync.py`、`cli.py`、`tests/test_notespan.py`、`README.md`

**测试**：13 个通过。
