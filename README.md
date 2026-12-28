# notes-pan

本地优先、单用户多设备的块式笔记应用：SQLite 块模型 + 追加日志段（segment）+ 游标拉取 + 冲突处理 + 富文本块（HTML）+ 本地素材（文件/图片，按需从百度网盘拉取）+ 本地全文搜索 + 大纲导航；通过本机 AList 的 WebDAV 把加密数据同步到百度网盘。
远端已实现两种后端：`LocalDirBackend`（本地目录，用于协议验证/测试）和 `WebDavBackend`（对接 AList 的 `/dav`，进而挂百度网盘）。两者共用同一个 `StorageBackend` 接口。
启动与生命周期见 `docs/notes-pan-lifecycle.drawio`，系统结构、模块（代码文件映射）、数据表与远端存储布局见 `docs/notes-pan.drawio`，14 张功能时序图见 `docs/notes-pan-features.drawio`，测试矩阵见 `docs/TESTING.md`，修改记录见 `CHANGELOG.md`。

> **仓库说明**：本仓库不包含本机运行数据与第三方二进制。`app-data/`（本地配置、DPAPI 加密凭据、笔记数据库、百度授权用的 Edge 配置目录）与 `tools/alist/`、`tools/alist-download/`（AList 可执行文件、zip 及含 token 的本地数据）均已在 `.gitignore` 中排除。AList 是独立开源项目（AGPL-3.0，<https://github.com/AlistGo/alist>），本项目仅通过 HTTP/WebDAV 与之交互，不分发其代码或二进制；需要时请自行下载放到 `tools/alist/`，或在设置中填写任意兼容的 WebDAV 地址。本地 CRF NER 模型位于 `models/ner/`，训练工程单独维护（`notes-pan-ml`），其数据集（CLUENER2020）不随本仓库分发。

## 主程序（桌面应用）

### 启动步骤

1. 启动 AList（本机网盘服务，127.0.0.1:5244；主程序检测到未运行且 exe 存在时也会自动拉起）：
   `cd /d D:\notes-pan\tools\alist && alist.exe server --data D:\notes-pan\tools\alist\data`
2. 启动主程序（会自动用 Edge 应用窗口打开 `http://127.0.0.1:8765/`；无控制台）：

```bat
D:\notes-pan\start_notes.bat
```

或者命令行启动（能看日志，排错用）：

```bash
cd /d D:\notes-pan
python -m notespan.app            # 可选：--port 8765 --data-dir D:/notes-pan/app-data --no-browser --no-worker
```

首次/换机登录填：网盘地址 `http://127.0.0.1:5244/dav/baidu/notes-pan`、账号 `admin`、密码（AList 管理员密码）、工作区口令（多设备一致）。本机 `app-data/config.json` 已有 DPAPI 加密凭据时会自动登录；登录失效时只需重输网盘账号+密码。

- 界面：左侧笔记列表 + 块编辑器（Enter 新建下一段、自动保存）；顶部状态胶囊：**服务在线/离线/未启动**、**网盘已登录/登录失效/百度授权异常/离线**、**已同步/同步中/离线/出错**、待同步条数、百度账号。
- 顶栏操作：**推送** / **拉取**（手动：增量或按时间）/ **从快照重建**（独立恢复仅云端文档，不拉取其他改动）/ **生成快照** / **搜索**（Ctrl+K）/ **冲突处理**（有冲突时显示 N）/ **设置** / 账号·重新登录 / 退出登录。默认自动同步只做推送（编辑后约 2 秒防抖 + 30 秒轮询），**拉取为手动**（这些自动化/定时/压缩规则都可以在「设置」弹窗里改）：
  - 增量拉取：从上次游标继续，自动采用最新快照；
  - 按时间拉取：选择开始/结束时间（有 1 小时 / 24 小时 / 7 天快捷按钮），只应用该时间段内的远端改动，不移动增量游标。
  - **拉取并重建**（弹窗内勾选「拉取并重建：同时从云端重建仅云端文档」）：拉取完成后，再从云端快照+日志重建仅云端文档——增量拉取时重建全部，按时间拉取时只重建最后更新/释放时间落在所选时间段内的；结果 toast 汇总，进度面板继续显示重建阶段。API：`POST /api/pull` 的 `rebuild_evicted=true`，结果在 `last_result.rebuild`。
  - **从快照重建（独立功能）**：顶栏「从快照重建」按钮 → 按最后更新/释放时间筛选并勾选仅云端文档（云端已删除的禁选）→ 仅从云端最新快照 + 尾日志恢复这些文档，不拉取其他远端改动、不推进游标；进度面板显示恢复阶段，完成后 toast 汇总。API：`POST /api/docs/rebuild`（`doc_ids` 或 `since_ms/until_ms`）。
- 日志压缩：自上次快照以来累计上传段数达到阈值（默认 20）时自动生成快照，并清理被快照覆盖且超过保留时间（默认 24 小时，且每设备保留最新 2 段）的旧日志段，避免日志重放越积越慢。
- **富文本块（直接存 HTML）**：编辑器基于 `contenteditable`，支持块类型（正文 / 一~三级标题 / 无序·有序列表 / 引用 / 代码块）、行内格式（加粗、斜体、下划线、删除线、行内代码、清除格式）、文字颜色、块底色；后端 `htmlsafe.sanitize_html` 白名单清洗 HTML；旧纯文本块兼容。Enter 新建下一段、Shift+Enter 换行、空块 Backspace 删除，自动保存。
- **文件 / 图片素材（按需从百度网盘拉取）**：
  - 工具栏「插入文件」上传后插入链接（`<a data-asset>`），点击链接时本地无缓存则从百度网盘拉取并打开/下载；
  - 「插入图片」/ 编辑器内直接粘贴图片文件，上传后插入 `<img data-asset>`；`auto` 级图片显示即自动拉取（与文本同级），其它级别显示占位、点击后拉取；
  - 素材存 `workspace/assets/<sha256>`，远端加密存 `ws/<ws_id>/assets/<sha256>.enc`（AES-256-GCM + sha256 校验），全局去重；
  - 设置弹窗新增「文件 / 图片素材同步级别」：默认级别 + 按后缀规则列表（默认图片 auto、音视频/压缩包 manual、文本/markdown/html/文档 on_demand、临时文件 off），可增删改，级别影响推送（自动/手动上传）与拉取（显示自动/点击拉取/不同步）；
  - API：`POST /api/assets/upload`、`GET /api/assets/<hash>/raw`。
- **大纲导航**：侧栏「笔记 / 大纲」标签页，列出当前文档 h1/h2/h3 块（按级别缩进、实时更新），点击跳转到对应块并闪烁定位。
- **数据库表格块（正文内自定义多列表格）**：编辑器工具栏「插入表格」在当前块后插入 `type=table` 的块；表头可改列名、切换列类型（文本/数字/单选/日期/勾选/进度/链接）、编辑单选选项、增删列；行可增删；单元格按类型渲染对应控件（进度滑条 0~100%）；编辑自动保存（450ms 防抖）并作为普通块参与同步/搜索/冲突；工具栏「导入」支持 CSV/TSV/Markdown 文本或文件、自动推断列类型、覆盖或按列名追加。后端 `notespan/tables.py` 规范化数据并派生纯文本（上限 50 列/2000 行/5000 字）。
- **项目管理（高级同步元数据）**：顶栏「项目」→ 左侧项目列表、右侧项目详情 + 里程碑数据库表格（标题/状态/进度/目标日期/关联文档/最近跟进/操作），支持多选关联本地或仅云端文档、点击打开（仅云端自动恢复）、进度变化或「跟进」写入时间线日志、项目级/里程碑级打卡与连续天数、最近打卡列表；项目/里程碑/打卡/日志五张表走元数据文件同步（HLC LWW+墓碑），初始化登录即拉取，删除项目/里程碑级联墓碑不删文档。API：`/api/pm/projects*`、`/api/pm/milestones*`、`/api/pm/checkins*`。
- **元数据表视图 + 文档表格块汇入**：顶栏「数据表」→ 只读查看 文档 / 文档夹 / 项目 / 里程碑 / 打卡记录 元数据表（`GET /api/meta/tables`），以及 **文档里的数据库表格块**（`table_blocks` 汇总 + 每个块独立的 `block:<id>` 数据源；表格块工具栏可设表名供引用）和 **自定义表**（`custom:<id>`）；并可将当前表作为 `table` 块快照导入到当前文档。
- **SQL 控制台（CREATE / SELECT）**：数据表弹窗内 SQL 输入框，在一次性内存 SQLite 中执行：可 SELECT 上述元数据视图、文档表格块（按表名/自动名）、自定义表；可 `CREATE TABLE`、`INSERT/UPDATE/DELETE`、`CREATE TABLE ... AS SELECT ...`、`DROP TABLE` 自定义表（基础元数据表只读、禁止 ATTACH/PRAGMA）；自定义表存 `custom_tables` 并随元数据文件同步（HLC LWW）。API：`POST /api/sql/query`、`GET /api/sql/schema`。
- **高级功能：大模型要素图（默认关闭，需要时再配置/构建）**：
  - 在「设置 → 高级功能：大模型要素图」配置并启用：支持 OpenAI 兼容接口（如 DeepSeek `/v1/chat/completions`）或 Anthropic `/v1/messages`；API Key 用 DPAPI 加密保存、不回显、不随笔记同步；可填 Base URL、模型名、超时，并可「测试已保存配置」。
  - 侧栏「要素」页：启用并配置后点「生成」，把当前工作区本地文档交给模型，按代码内定义的两类创作要素（逻辑要素 / 叙事要素）与关系类型输出 JSON；代码校验过滤非法项、归一锚点，计算共享锚点与自动分组，并缓存到本地 `llm_graph_cache`（文档变化后提示过期）；页面展示自动布局的只读 SVG 要素关系图、按类别要素列表（角色/锚点/文档/证据）、关系列表（证据/权重）、共享锚点与自动分组。
  - 不启用时完全离线、不调用任何外部 API；API：`GET /api/elements/graph?notebook_id=`、`POST /api/elements/generate {notebook_id}`、`POST /api/llm/test`。
  - **文档夹（笔记本，多对多归属，独立关系表并参与云端同步）**：左侧文档列表有两个视图——**按月份**（默认，按创建时间每月分组显示全量文档）和**按文档夹**（文档可同时属于多个文档夹，未归属的显示在默认笔记本）。「＋夹」新建、文档悬停 📁 打开「文档夹归属」多选弹窗、文档夹名双击重命名、× 删除（只移出该夹，不删文档）、「图」按钮切到该文档夹要素页。关系表 `notebooks(id,name,order_key,created_at,hlc,deleted)` 与 `doc_notebooks(doc_id,notebook_id,hlc,deleted)`（复合主键）+ 文档目录表 `doc_catalog(doc_id,title,order_key,created_ms,updated_ms,deleted,hlc)` 在 `SyncEngine.push/pull/snapshot` 构建时介入：有本地变更时上传 `ws/<ws_id>/relations/<dev>.json.enc`（含 notebooks/doc_notebooks/doc_catalog），拉取/快照 adopt 按每条记录 HLC 做 LWW 合并；永久删除文档同时墓碑归属行，释放/恢复保留归属。**初始化即拉元数据**：登录/启动时 `pull_metadata()` 只拉关系与目录（不下载正文），因此**本地没有正文的文档会直接以「☁ 仅云端」出现在月份/文档夹视图中**，点击即可像释放的文档一样从云端快照+日志重建恢复整篇文档并保留归属。要素图范围 = **一个文档夹**（文档收集、digest、缓存、生成结果按文档夹隔离）；力导向自动布局 + 曲线箭头边。
- **文档级同步策略**（左侧文档列表每项悬停出现 ⏱ 按钮；保存在本机 `app-data/config.json` 的 `doc_sync_policies`，不随笔记同步）：
  - 跟随全局（默认）：使用设置里的「编辑后延迟推送」「定时推送间隔」与「自动推送」开关；
  - 编辑后长间隔同步（N 秒，1~86400）：忽略全局节奏，最后一条未推送编辑静默满 N 秒后才自动推送；
  - 仅在线定时同步（N 秒，1~86400）：最早已等待的未推送改动满 N 秒时自动推送（仍只在线时真正上传）；
  - 仅手动推送：不触发自动推送；但其他文档触发自动推送或手动点「推送/生成快照」时，会一并封存上传当时全部待推送改动（日志段按设备序号连续打包，无法只跳过某篇的 op）；
  - 文档级 debounce/periodic 策略不受全局「自动推送」开关限制；API：`POST /api/docs/<doc_id>/sync-policy`（`mode=inherit|debounce|periodic|manual` + 秒数），`GET /api/docs` 返回 `sync_policy`。
- **「同步」状态视图**（左侧栏 笔记 / 大纲 / **同步** 标签页；API `GET /api/sync/overview`）：
  - 顶部全局摘要：当前同步状态、最后推送/最后拉取时间、自动推送开关与全局防抖/定时、待推送总数；
  - 每篇文档一行：标题、状态徽标（已同步 / 待同步 N 条 / ☁ 仅云端 / 云端已删除）、当前同步策略按钮（点击修改）、**最晚同步时间**（该文档本机改动最后一次成功上传的时间，来自已上传日志段的 `uploaded_at`）与最后编辑时间；
  - 点击本地文档行回到笔记页打开该文档；停留在同步页时随 2 秒轮询自动刷新，也可点「刷新」。
- **仅删除本机副本（释放本地空间）/ 从云端恢复**（面向手机等存储受限设备）：
  - 左侧文档列表每项悬停出现 **☁** 按钮 → 确认后**只删除本机**该文档的 blocks、本地历史版本与搜索索引（`evicted_docs` 本地表记录标题/顺序等元数据，不参与同步），云端和其他设备不受影响；
  - 删除前会检查该文档的本地改动是否已推送：有未推送改动时先自动推送一次，推送不成功（离线/失败）则拒绝释放，避免丢数据；
  - 释放后的文档在列表中显示为「☁ 仅云端」（灰色），**点击即从云端恢复**：程序下载最新可用快照 + 后续日志段，在内存里重放得到该文档的最新合并状态（包含其他设备之后的改名/编辑），再写回本地并重建索引；离线时提示无法恢复；
  - 仅云端期间远端对该文档的改名/删除会更新列表标题与「云端已删除」标记；本机读取/编辑仅云端文档返回 `409 code=evicted`；
  - 快照安全性：本机存在仅云端文档时，「生成快照」/自动压缩会先从云端重建这些文档再写入快照，所以其他设备或恢复时不会因本机释放而丢文档；拉取（增量/按时间）与快照 adopt 会跳过仅云端文档的块，游标照常推进；
  - API：`POST /api/docs/<doc_id>/evict`、`POST /api/docs/<doc_id>/restore`。
  - **按时间维度批量删除**：侧栏「批量删除」按钮 → 选择「仅释放本机副本」或「永久删除」（后者同步到云端与其他设备，不可恢复）→ 按开始/结束时间筛选文档最后更新时间（快捷：最近 1/7/30 天、早于 30 天、全部时间）→ 预览匹配文档列表并勾选 → 执行；永久删除会二次确认。API：`POST /api/docs/batch-delete`（`mode=evict|delete`、`doc_ids` 或 `since_ms/until_ms`），`GET /api/docs` 带 `updated_ms`。具体单文档永久删除用 `Workspace.delete_doc`（对全部块发墓碑 op）。
  - **仅云端文档提示**：拉取时被跳过的仅云端文档 op 数在结果 `evicted_skipped` 中返回，完成 toast 会提示“点击列表 ☁ 仅云端 可恢复”。按时间拉取不会把已释放的仅云端文档拉回本地（避免又占满存储），恢复请点列表里的 ☁ 仅云端条目；如果远端是**永久删除**，按时间拉取会正常应用删除墓碑（前提是该删除 op 的 HLC 时间落在所选窗口内且对应日志段尚未被压缩 GC）。
- **本地搜索（块级全文）**：顶栏「搜索」或 **Ctrl+K** 打开搜索弹窗；支持「全文（分词，中文单字/二元组 + 英文词）/ 子串精确 / 正则表达式」三种查询方式；**先按时间过滤**（块更新时间 `since_ms/until_ms` + 最近 1/7/30 天快捷按钮），再按范围（全部/当前文档）、块类型、是否包含冲突副本筛选；结果按文档分组、高亮命中片段，点击打开文档并定位/闪烁对应块。索引为本地 SQLite FTS5（`search_meta` + `search_fts`），随编辑/合并/删除/快照 adopt 增量维护，离线可用；API：`GET /api/search`。
- **拉取冲突处理**：并发拉取产生冲突副本后，顶栏出现红色「冲突处理 N」按钮 → 弹窗逐条对比原块与冲突副本（可展开历史版本）→ 选择「采用原块 / 采用冲突副本 / 保留两份（副本转为普通块）/ 编辑合并结果后应用」；处理结果作为本地 op 自动同步。API：`GET /api/conflicts`、`POST /api/conflicts/<copy_id>/resolve`。
- **拉取 / 恢复进度**：执行拉取（增量或按时间）或从云端恢复文档时，右下角显示进度面板——标题、百分比、进度条（总量未知时滚动）、阶段步骤列表（检查/采用快照 → 列出远端日志段 → 下载并合并日志段）、当前日志段名与「已下载/总字节」（WebDAV 按 64KB 分块流式更新）及已用时间；完成后 toast 汇总应用条数/是否采用快照；`/api/state` 字段 `progress`，同步中前端轮询自动加快到 0.5s。
- 「设置」弹窗（`GET/POST /api/settings`，保存在 `app-data/config.json`）：
  - 推送：`auto_push` 自动推送开关、`push_debounce_sec` 编辑后延迟秒数、`sync_interval` 定时推送间隔（0=关闭定时，只按编辑/手动）；
  - 拉取：`auto_pull` 允许自动拉取开关（默认关）、`auto_pull_interval_sec` 间隔、`pull_default_hours` 按时间拉取默认最近 N 小时；
  - 压缩：`auto_compact` 开关、`compact_after_segments` 阈值、`compact_retain_hours` 保留小时、`compact_keep_segments` 每设备保留最新段数；
  - 素材级别：`asset_default_level`（未匹配后缀时的默认级别）、`asset_rules`（按后缀顺序匹配的 `{suffixes, level}` 列表，level ∈ auto/on_demand/manual/off）、`asset_max_upload_mb`（默认 200）；
  - 弹窗底部附只读的合并/拉取/压缩/素材级别规则说明。
- **状态提示与恢复**
  - 离线或网盘服务未启动：顶部黄色/红色横幅提示“改动已保存在本地，联网后自动同步”；本机 AList 程序存在时可点「启动网盘服务」（也会在离线时自动尝试拉起）。
  - 网盘服务（AList）登录失效（401）：红色横幅“网盘登录已失效，请重新输入账号和密码”，点「重新登录」**只填账号+密码**即可恢复（工作区口令已用 Windows DPAPI 保存在本机）。
  - 百度网盘账号与授权维护（系统内维护）：
    - 顶栏胶囊显示已绑定的百度账号（如「百度: 测试账号」，通过 refresh_token 调 `pan.baidu.com/.../uinfo` 获取并存在 `app-data/config.json`）；点击任意时候可打开「百度网盘账号与授权」弹窗。
    - 授权凭证（refresh_token）维护在本地 AList 的百度网盘存储中。程序刷新 token 时会把百度**轮换后的新 refresh_token + access_token 写回 AList**（百度刷新会轮换 refresh_token，必须持久化）。
    - 重新授权：弹窗点「打开百度授权页（自动获取授权）」→ 程序用独立 Edge 配置目录（`app-data/baidu-auth-profile`）打开百度官方 OAuth 页并开启本地 DevTools 调试端口，你在百度页面输账号密码/扫码同意后，程序自动从 `/json/list` 捕获回调里的 `code=`，本机换 token → 写回/新建 AList 百度存储 → 更新账号名 → 关窗口并触发同步。失败时保留“手动粘贴回调 URL”兜底。
    - 按所选方案，**百度密码不存进系统**（只在百度官方页面输入）；系统只维护百度账号名 + 授权凭证。
  - 配额/空间不足、数据校验失败等其他错误也会在横幅和同步胶囊里显示，本地数据不会丢。
- **登录信息**：账号、密码、工作区口令用 Windows DPAPI（`CryptProtectData`）加密存在 `app-data/config.json`，不落明文；下次启动自动登录。
- **多设备加入**：另一台设备填同一个网盘地址 + 账号密码 + 已有的工作区口令，会自动 `join` 同一个工作区（口令不对会提示，不会建重复工作区）。
- 自动同步（默认）：只做**推送**——编辑后约 2 秒防抖 + 每 30 秒定时推送（可在设置里改/关闭）；**拉取默认手动**（点「拉取」），设置里可开启定时自动拉取。顶栏操作：推送 / 拉取 / 生成快照 / 搜索 / 冲突处理 / 设置 / 账号·重新登录 / 退出登录。

## 已实现

- **块模型**：文档和块都存 `blocks` 表；文档是 `type='doc'` 的根块；`order_key` 用 fractional indexing，插入/移动不重写兄弟。
- **本地 op log**：每次编辑写 `ops_local`（WAL）+ 立即更新本地状态；`deps` 记录生成该 op 时已知的各设备游标（用于判断因果先后/真并发）。
- **段格式**：`NPK1` 明文（zstd + JSON）→ AES-256-GCM 加密（`NPE1`）；文件名带 `from-seq-to-seq` 和密文哈希前 16 位；头里带 `prev_hash` 链。
- **密钥**：工作区密钥随机 32 字节，口令经 scrypt 派生 KEK 包住密钥（`key.enc`），首次 push 上传到 `meta/key.enc`；新设备 `join` 用口令解开。
- **上传（push）**：空闲/满阈值封段（默认 200 ops 或 512KB，可调）→ 按序上传到 `logs/<自己>/`；不覆盖任何文件；PUT 超时但服务端已成功时，下次 push 通过 list 发现同名文件直接标 `uploaded`；失败指数退避；`AuthExpiredError` 直接冒泡暂停（留给上层提示重新授权）。
- **拉取（pull）**：
  - 先看 `snapshots/`，满足「快照的 included 覆盖本地所有游标且至少一个更靠前」时整库替换为快照状态，并重放本地尚未被包含的 op（unsealed ops 不会丢）。
  - 再列 `logs/`，对每个远端设备从 `applied_cursor+1` 找连续段：校验密文哈希 → 解密 → 校验 `ws_id/dev/seq 区间/count/prev_hash/op 连续性` → 单事务应用（`ops_seen` + 合并 + 游标 + `last_hash`），崩溃自动回滚。
  - 自己的段跳过。
- **合并**：块级 LWW（HLC + device_id + seq 决胜）；用 `deps` 判断因果：
  - 因果在后的直接覆盖，不产生冲突副本；
  - 真并发且内容不同：HLC 大者生效，败者写入 `block_history`；**败者设备**额外生成一个 `conflict_copy_of` 块并作为本地 op 同步出去（所以全局只会有一份副本，不会重复）。
- **快照**：`snapshot()` 先 push/seal，再把全部 `blocks` + 各设备游标 + 各设备 chain 末尾哈希 + hlc_max 打包加密上传。
- **WebDAV 后端**（`webdav.py`）：纯标准库 urllib，支持 `PROPFIND Depth:1` 递归 list、`GET/PUT/DELETE/MKCOL`（自动建父集合、缓存已建目录）；401 → `AuthExpiredError`（暂停队列等重新授权）、507/413 → `QuotaExceededError`、5xx/超时 → `BackendError`（交给引擎退避重试）、404 → `FileNotFoundError`；Basic 认证，默认不走系统代理。
- **测试用迷你 WebDAV 服务**（`minidav.py`）：进程内 `ThreadingHTTPServer`，支持 PROPFIND/GET/PUT/DELETE/MKCOL/Basic 认证，用于无 AList 环境下的真实 HTTP 集成测试，也可用于本地开发。
- **CLI**：`init / join / doc / append / edit / delete / ls / sync / snapshot / status / demo`；`--remote` 传目录走 Local，传 `http(s)://...` 走 WebDAV（配 `--webdav-user/--webdav-pass`）。

## 目录

```
notespan/
  hlc.py        混合逻辑时钟
  crypto.py     密钥包装 + AES-256-GCM
  order.py      fractional indexing
  pack.py       段/快照编解码
  backend.py    StorageBackend 抽象 + LocalDirBackend
  webdav.py     WebDavBackend（AList /dav 等 WebDAV 服务）
  htmlsafe.py   富文本块 HTML 白名单清洗与纯文本提取
  search.py     本地块级搜索（CJK 分词、FTS5 查询、子串/正则、时间前置过滤）
  workspace.py  SQLite 模型、本地编辑 API、合并与冲突副本、搜索索引维护
  sync.py       SyncEngine：seal / push / pull / snapshot
  cli.py        命令行
  app.py        主程序（Flask 后端 + 后台同步线程 + 状态机 + 登录/重授权）
  secret.py     Windows DPAPI 加密保存账号密码/工作区口令
  static/       主程序前端（index.html / style.css / app.js）
  minidav.py    进程内迷你 WebDAV 服务（测试替身 / 本地开发）
tests/
  test_notespan.py  18 个内核/快照因果/按时间拉取/日志压缩/冲突解决单元测试
  test_webdav.py    6 个 WebDAV 后端 + 端到端 HTTP 同步测试
  test_app.py       19 个主程序 API/状态/离线/重登录/退出/手动推送拉取/设置/冲突处理/百度账号维护测试
  test_search.py    8 个搜索分词/索引增量/时间过滤/子串正则/搜索 API 测试
  test_assets.py    5 个 HTML 清洗/富文本块/素材上传拉取/同步级别设置测试
  test_evict.py     7 个 仅删除本机副本/云端恢复/快照与仅云端文档/API 测试
  test_progress.py  6 个 拉取/按时间拉取/云端恢复进度事件、WebDAV 流式字节进度、状态字段测试
  test_batch_delete.py 6 个 文档永久删除墓碑同步、按时间批量释放/删除、仅云端跳过计数测试
  test_doc_sync_policy.py 4 个 文档级同步策略 API、自动推送调度判断、worker 长间隔推送、同步状态概览测试
  test_ner.py       4 个 本地 CRF NER 模型集成（BIO 解析 / 例句识别 / 缺模型降级）
  test_tables.py    4 个 数据库表格块（规范化/插入编辑搜索同步/同步往返）
  test_pm.py        1 个 项目管理（项目/里程碑/文档关联/打卡/进度日志）与同步
  test_userdb.py    1 个 元数据表/表格块汇入 + SQL 控制台 CREATE/SELECT + 自定义表同步
  test_llm_elements.py 5 个 高级功能：LLM 设置/API Key 加密、要素图生成校验与缓存、JSON 容错、URL 归一
start_notes.bat   启动主程序
docs/
  notes-pan.drawio            系统结构图 + 模块图（代码文件映射）+ 数据表与远端存储布局，用 draw.io 打开
  notes-pan-features.drawio   14 张功能时序图（启动初始化/推送/增量拉取/按时间拉取/快照压缩/仅云端生命周期/文档夹/同步策略/冲突/搜索/表格块/项目管理/要素图/百度授权）
  notes-pan-lifecycle.drawio  启动时序图 + 生命周期与运行状态机，用 draw.io 打开
  TESTING.md                  全部 119 个测试 → 模块/验证点矩阵
models/ner/                  本地训练的中文 NER 模型（cluener2020_crf.model 8.6MB + labels/metrics）
requirements.txt              Python 运行依赖（Flask/cryptography/zstandard/jieba/python-crfsuite）
requirements-extract.txt     要素抽取可选依赖（python-crfsuite、jieba 等）
packaging/                   PyInstaller 打包 spec/入口/构建脚本与便携版说明
CHANGELOG.md                  v0.1 → v0.11 修改记录（功能、修复、涉及文件、测试数量）
```

## 运行

```bash
cd D:/notes-pan

# 演示：两设备并发编辑同一块 -> 冲突副本；快照 + 删日志模拟 GC -> 新设备仅靠快照恢复
PYTHONIOENCODING=utf-8 python -m notespan.cli demo

# 手动
python -m notespan.cli init   D:/ws/A --dev devA --pass secret
python -m notespan.cli doc    D:/ws/A --pass secret --title "我的笔记"
python -m notespan.cli append D:/ws/A --pass secret <doc_id> "第一段"
python -m notespan.cli sync   D:/ws/A --pass secret --remote D:/remote --snapshot
python -m notespan.cli join   D:/ws/B --dev devB --pass secret --remote D:/remote
python -m notespan.cli ls     D:/ws/B --pass secret --doc <doc_id>

# 通过 AList WebDAV 同步（先把 AList 跑起来，WebDAV 端点一般是 http://127.0.0.1:5244/dav）
python -m notespan.cli sync   D:/ws/A --pass secret     --remote http://127.0.0.1:5244/dav --webdav-user admin --webdav-pass <alist密码> --snapshot
python -m notespan.cli join   D:/ws/B --dev devB --pass secret     --remote http://127.0.0.1:5244/dav --webdav-user admin --webdav-pass <alist密码>

# 测试
PYTHONIOENCODING=utf-8 python -m unittest discover -s tests -v
```

## 打包成 Windows 桌面版（便携 exe）

```bash
python -m pip install pyinstaller
python packaging/build_portable.py                 # -> dist/notes-pan-win64.zip（约 41MB）
python packaging/build_portable.py --with-alist    # 另出 dist/notes-pan-win64-full.zip（附带 tools/alist/alist.exe）
```

`NotesPan.exe` 由 PyInstaller 单文件打包（无控制台窗口，日志写 `logs/notes-pan.log`，资源/模型/静态文件内嵌；数据目录默认为 exe 同级 `app-data/`）。每台设备都是独立客户端：首次启动显示「首次使用初始化」向导，以进度列表执行 **检查运行环境 → 准备依赖（内置/下载 AList）→ 初始化本机 AList（自动生成管理员密码并加密保存）→ 关联百度网盘（OAuth 授权并创建 BaiduNetdisk 存储；专用浏览器把 alistgo.com 指向本机临时 HTTPS 回调接收服务，不访问外网 alistgo 页，并以 DevTools 网络监听兜底，code 在本地直接换取凭证）→ 输入工作区口令（端到端加密口令）并选择初始同步策略（全量 / 按时间 / 依据文档夹 / 依据项目）后加入云端工作区并拉取**。未选中的文档保留为「仅云端」可随时恢复。新设备只要关联同一个百度网盘账号和同一工作区口令，就能从百度网盘同步数据，不依赖局域网中的其他电脑。详见包内 `README.txt` 与 `packaging/README-使用说明.txt`。

## 测试覆盖

| 用例 | 验证点 |
|---|---|
| key_between / HLC | 顺序键性质、时钟单调与 observe |
| roundtrip_two_devices | 封段→上传→join→下载重放→B 改→A 拉 |
| delete_and_more_edits | 删除墓碑同步、后续编辑收敛 |
| sequential_edit_has_no_conflict_copy | 因果在后的编辑不产生假冲突 |
| concurrent_edits_on_different_blocks | 不同块并发各自保留 |
| concurrent_edits_on_same_block_conflict_copy | 同块真并发：全局一致、恰好 1 份冲突副本、历史留存、再次同步稳定 |
| pull_is_idempotent | 重复拉取不重复应用 |
| apply_is_atomic_on_crash | 应用到一半崩溃整个事务回滚，之后可重试成功 |
| tampered_segment_is_rejected | 篡改段哈希校验失败被拒 |
| broken_prev_hash_chain_is_rejected | 伪造 prev_hash 的段被拒 |
| put_timeout_after_commit_detected_via_listing | PUT 超时但服务端成功：list 发现并跳过重传 |
| snapshot_bootstrap_after_logs_gc_with_pending_local_ops | 删光日志后：离线设备带未同步编辑从快照恢复并重放；新设备仅靠快照+尾部段恢复 |
| WebDAV: put/get/list/delete_nested | WebDAV 后端的目录创建、嵌套递归 list、指纹、删除、404 |
| WebDAV: two_devices_conflict_and_snapshot_over_webdav | 走真实 HTTP：双设备同步、同块并发冲突副本、快照 + 删日志后新设备恢复 |
| WebDAV: wrong_password_raises_auth_expired | 401 归类为 AuthExpiredError，本地数据不丢，换正确凭据可继续 push |
| App: setup_notes_crud_and_two_device_sync | 主程序 API 登录→建笔记/改块→同步→第二台设备用同口令 join 并双向同步（无假冲突副本） |
| App: wrong_passphrase_join_is_rejected | 加入已有工作区口令错误被拒（InvalidTag） |
| App: auth_expired_then_relogin_with_account_password_only | 401 后状态 auth_required；只填账号+密码即可恢复同步 |
| App: offline_login_and_local_editing | 离线登录→状态 offline→本地照常编辑、待同步计数>0 |
| App: sync_error_classifications_with_fake_engine | Auth/Network/Quota/成功 四类异常→状态字段与提示语 |
| App: auto_login_after_restart_using_saved_secrets | 重启后 DPAPI 解密自动打开工作区并同步，无需再次输入 |
| App: start_service_without_exe / baidu_route_helpers | 启动服务缺程序提示、百度授权 URL 与 code 提取 |
| App: logout_keeps_local_notes_and_relogin_needs_only_account_password | 退出登录保留本地笔记与工作区口令，仅账号+密码重登即可恢复同步 |
| App: baidu_logout_clears_authorization_and_disables_storage | 退出百度账号：停用存储、清空 token 与账号显示、暂停自动同步，AList 登录保留 |
| App: manual_push_and_pull_api_time_window | 手动推送；手动拉取（增量/按时间）参数校验与转发、last_pull_at 更新 |
| Core: pull_by_time_window_then_full_incremental | 按时间窗口拉取不推进游标；后续增量拉取补齐；until 过滤 |
| Core: auto_compact_creates_snapshot_and_gc_old_logs | 段数阈值触发自动快照 + 旧日志段 GC；新设备快照+尾段恢复 |
| App: settings_api_defaults_validation_and_persist / engine_compaction_reflects_settings / worker_step_respects_settings | 设置读写校验持久化；压缩参数生效；自动/定时/手动/自动拉取调度 |
| Core: resolve_actions_and_sync / invalid_resolution_errors | 四种冲突处理动作 + 同步收敛；非法/重复处理报错 |
| App: conflicts_api_list_resolve_and_counts | 冲突列表/历史/计数、解决动作、错误码、未登录 401 |
| Search: tokenizer / matches | 中文单字+二元组、英文大小写、NFKC、高亮区间合并 |
| Search: basic / time prefilter / substring+regex / filters / snapshot adopt | 索引增量维护、时间前置过滤、三种查询方式、冲突副本与快照重建 |
| Search API: modes_filters_time_and_errors | `/api/search` 参数校验、过滤、分页、401 |
| Assets: sanitize_allowlist / html_to_text_and_content_to_text | HTML 白名单清洗（去 script/iframe/事件/不安全 style）、纯文本提取 |
| Assets: block_html_type_validation_and_search | 富文本块 html+text、块类型校验、html-only 块可被搜索 |
| Assets: upload_raw_html_block_push_and_remote_fetch | 上传→raw→自动推送 `assets/<sha256>.enc`→删缓存后从远端按需拉取并校验 sha256 |
| Assets: manual_and_off_levels_and_settings | manual/off 级别推送与拉取策略；asset 设置规范化与非法值 400 |
| App: exchange_code_persists_account_and_status / start_auth_auto_captures_code_with_browser_session / fetch_account_rotates_and_persists_refresh_token / start_auth_requires_login | 百度账号显示与持久化、Edge 自动捕获授权码、refresh_token 轮换写回、未登录拒绝 |
| Evict/Restore: evict_then_restore_after_remote_edits / evict_blocked_with_unpushed_ops / snapshot_with_evicted_doc_keeps_doc_restorable / snapshot_adopt_does_not_resurrect_evicted_doc / remote_delete_while_evicted / api_evict_restore_and_second_device / restore_offline_returns_503 | 仅删除本机副本释放空间（云端保留）、远端继续编辑后从云端恢复最新状态、快照/快照 adopt 不丢文档不复活文档、仅云端文档 409、离线恢复 503 |

## 已知边界 / 下一步

- **已完成的真实联调**：AList v3.70.0（本机 `tools/alist`，WebDAV `http://127.0.0.1:5244/dav`）→ 百度网盘 `/baidu/notes-pan`；日志段/快照/素材加密上传、按需拉取、百度账号 uinfo 显示、refresh_token 轮换写回、退出/重新授权均已跑通。
- **素材（文件/图片）**：当前按整文件加密上传/下载（未分片/断点续传）；远端 `assets/<sha256>.enc` 暂无 GC（删除引用后不会自动清理网盘文件），本地缓存也无 LRU 清理；大文件建议后续加分片上传、大小提示与清理策略。外部网页富文本粘贴只保留纯文本（图片文件会自动上传插入），内嵌 base64 图片会被清洗掉。
- **富文本/块模型**：块直接存 HTML（白名单标签：b/strong/i/em/u/s/strike/code/br/span/div/font/a/img/mark/sub/sup）；列表为“单块=列表项”，暂无嵌套列表/待办勾选；不支持 Markdown（按需求明确不做）。
- **搜索**：索引本地 `search_meta` + `search_fts`（FTS5，CJK 单字+二元组），支持 fts/子串/正则与时间前置过滤；未索引 `block_history` 历史版本、素材文件名、标签属性；子串/正则模式最多扫描 5000 条候选。
- **同步/压缩**：块级 LWW + deps 因果判定，真并发按 HLC 决胜并保留冲突副本/历史；日志压缩按「段数阈值 + 保留小时 + 每设备保留 K 段」保守 GC（无设备心跳 ack），离线超保留期的设备通过快照 adopt 恢复；全局令牌桶限速尚未实现（仅指数退避）。
- **并发模型**：主程序单进程，`AppState.lock` 串行 SQLite，同步/拉取期间其他写接口可能短暂等待；单用户多设备设计，无多人实时协同。
- **加密/凭据**：工作区/素材 AES-256-GCM；工作区口令 scrypt n=2^14 为 PoC 参数（生产建议 2^17 或 Argon2id 并把参数随文件存储）；网盘服务账号密码/工作区口令用 Windows DPAPI 存 `app-data/config.json`；**百度账号密码不存系统**（只在百度官方授权页输入），系统维护百度账号名 + AList 中的 refresh_token。
- **界面**：Flask 同源托管静态前端（未做前后端物理分离）；桌面为 Edge `--app` 窗口（可后续换 Tauri/Electron 壳，API 边界已按 `/api/*` 分层）。
- **后续可迭代**：素材分片/GC/缓存清理、嵌套列表与待办、搜索历史版本/附件名/标签、限速令牌桶、Tauri 打包、多人协同（另一量级）。
