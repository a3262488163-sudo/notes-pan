# 测试矩阵（TESTING）

> 启动时序 / 生命周期状态机见 `docs/notes-pan-lifecycle.drawio`；系统结构、模块（代码文件映射）、数据表与远端存储布局见 `docs/notes-pan.drawio`；14 张功能时序图见 `docs/notes-pan-features.drawio`。

- 运行方式（在 `D:\notes-pan` 下）：

```bash
PYTHONIOENCODING=utf-8 python -m unittest discover -s tests -v
# 单个文件
python -m unittest tests.test_notespan -v
python -m unittest tests.test_webdav -v
python -m unittest tests.test_app -v
```

- 当前总计：**118 个测试全部通过**（2026-12-28 新增 setup 15 个：【首次使用初始化向导】环境检查/AList 下载解压/管理员密码初始化/Baidu OAuth 等待/加入云端工作区并拉取全部数据/初始同步策略（全量·按时间·依据文档夹·依据项目）/失败重试与 HTTP 进度；另含此前 evict/restore 7 个 + progress 6 个 + batch-delete 9 个 + doc-sync-policy 4 个 + ner 4 个 + llm-elements 6 个 + notebook-sync 5 个 + tables 4 个 + pm 1 个 + userdb 1 个）。
  - `tests/test_notespan.py`：18 个（同步内核 / 合并 / 冲突 / 冲突解决 / 快照 / 健壮性 / 按时间拉取 / 日志压缩）
  - `tests/test_webdav.py`：6 个（WebDAV 后端 / 端到端 HTTP 同步 / 鉴权）
  - `tests/test_app.py`：19 个（主程序 API / 状态机 / 离线 / 重登 / 手动推送拉取 / 设置 / 冲突处理 API / 百度账号维护）
  - `tests/test_search.py`：8 个（分词 / 高亮区间 / 索引增量维护 / 时间前置过滤 / 子串与正则 / 冲突副本与快照 / 搜索 API）
  - `tests/test_assets.py`：5 个（HTML 清洗/纯文本提取 / 富文本块类型与搜索 / 素材上传-raw-自动推送-远端按需拉取 / manual·off 级别与设置校验）
  - `tests/test_evict.py`：7 个（仅删除本机副本 / 云端恢复 / 快照与仅云端文档 / 远端删除标记 / 主程序 API）
  - `tests/test_progress.py`：6 个（拉取进度事件 / 快照下载进度 / 按时间拉取进度 / 云端恢复进度 / WebDAV 流式字节进度 / 主程序状态字段）
  - `tests/test_batch_delete.py`：9 个（delete_doc 墓碑同步 / 按时间拉取应用删除墓碑 / evicted_skipped 计数 / 时间范围批量释放 / 未推送自动推送 / 永久删除多端同步 / 批量重建与 updated_ms / 拉取并重建 / 独立从快照重建）
  - `tests/test_doc_sync_policy.py`：4 个（策略 API 校验/持久化 / 调度判断 / worker 长间隔策略 / 同步状态概览）
  - `tests/test_ner.py`：4 个（BIO→span 解析 / 本地 CRF NER 例句识别 / 空文本 / 缺模型 NerUnavailable；无模型文件时模型用例自动 skip）
  - `tests/test_llm_elements.py`：6 个（LLM 设置默认关闭与 API Key 加密/清除/校验、结果归一化与过滤、生成/缓存/过期/测试连接/502、JSON 提取、URL 归一化、文档夹与按夹生成隔离）
  - `tests/test_notebook_sync.py`：5 个（关系表文档夹双设备同步 / 多对多归属与删单夹 / 快照与新设备 / 释放恢复与永久删除对齐 / 元数据初始化仅云端文档与恢复）
  - `tests/test_tables.py`：4 个（默认表 / 规范化与限制 / API 插入编辑搜索同步 / 表格块同步往返）
  - `tests/test_pm.py`：1 个（项目管理全生命周期 + 元数据同步 + 级联删除 + 元数据表接口）
  - `tests/test_userdb.py`：1 个（表格块汇入元数据视图 + SQL schema/select + 自定义表 CREATE/INSERT/DROP + 只读保护 + 同步）

> 真实外部依赖（AList、百度网盘 OAuth）不放进常规单元测试；WebDAV 用 `notespan/minidav.py` 进程内服务替代，主程序的百度接口用 `unittest.mock` 打桩。已做过的真实 AList + 百度网盘手工/脚本冒烟见 `CHANGELOG.md` v0.3/v0.4。

---

## 1. 同步内核 — `tests/test_notespan.py`（18）

对应模块：`notespan/order.py`、`hlc.py`、`workspace.py`、`sync.py`、`pack.py`、`crypto.py`、`backend.py`。

| 用例 | 验证点 | 主要覆盖代码 |
|---|---|---|
| `TestOrder.test_key_between_properties` | 顺序键：末尾追加、头部前插、同间隙反复细化、混合插入始终严格递增且唯一（回归 `a[:i]` 前插重复键 bug） | `order.key_between` |
| `TestHLC.test_monotonic_and_observe` | HLC 单调递增、observe 远端未来时间后本地不回退 | `hlc.HLC`、`hlc_key` |
| `TestSyncBasic.test_roundtrip_two_devices` | A 建文档/块 → 封段上传 → B join 拉取重放 → B 修改/新增 → A 拉回 | `workspace` 本地编辑、`sync.seal/push/pull`、`pack` |
| `TestSyncBasic.test_delete_and_more_edits` | 删除墓碑同步、后续编辑收敛 | `workspace.delete_block`、`_merge_op` |
| `TestSyncBasic.test_sequential_edit_has_no_conflict_copy` | 因果在后的连续编辑不产生假冲突副本 | `deps` 支配判断、`_merge_op` |
| `TestConcurrency.test_concurrent_edits_on_different_blocks_both_survive` | 不同块真并发各自保留 | `deps` 并发判定 |
| `TestConcurrency.test_concurrent_edits_on_same_block_conflict_copy` | 同块真并发：两端块集合/内容一致、恰好 1 份冲突副本、历史留存、再同步稳定 | `_merge_op`、`_create_conflict_copy`、`block_history` |
| `TestRobustness.test_pull_is_idempotent` | 重复 pull 不重复应用 op | `ops_seen`、`applied_cursor` |
| `TestRobustness.test_apply_is_atomic_on_crash` | 应用中途异常 → `blocks/ops_seen/applied_cursor` 整体回滚，恢复后可重试成功 | `sync._apply_segment` 事务 |
| `TestRobustness.test_tampered_segment_is_rejected` | 段密文被篡改 → 文件名哈希校验失败（`IntegrityError`），不应用 | `sync.pull` 哈希校验 |
| `TestRobustness.test_broken_prev_hash_chain_is_rejected` | 伪造 `prev_hash` 的段被拒（`ChainError`），不应用 | `_verify_segment` |
| `TestRobustness.test_put_timeout_after_commit_detected_via_listing` | PUT 超时但服务端已提交 → 下次 push list 发现同名文件直接标 uploaded，不重传 | `sync.push`、`FlakyBackend` |
| `TestSnapshot.test_snapshot_bootstrap_after_logs_gc_with_pending_local_ops` | 删光远端日志模拟 GC：离线设备带未同步编辑从快照恢复并重放；新设备仅靠快照+尾部日志恢复 | `snapshot()`、`_maybe_adopt_snapshot`、`_adopt_snapshot`、`_replay_local_ops` |
| `TestSnapshotCausality.test_edit_after_snapshot_adopt_is_causal_no_conflict_copy` | 快照 adopt 后再编辑不产生假冲突（回归 `knowledge_base` 修复） | `_adopt_snapshot`、`Workspace._knowledge` |
| `TestManualTimePull.test_pull_by_time_window_then_full_incremental` | 按时间拉取只合并窗口内 op、不推进增量游标；随后增量拉取补齐旧 op；`until` 上界过滤 | `SyncEngine.pull(since_ms, until_ms)`、`_pull_time_window`、`_segment_time_range` |
| `TestCompaction.test_auto_compact_creates_snapshot_and_gc_old_logs` | 达到段数阈值自动生成快照并删除被覆盖的旧日志段（保留最新 K 段）；新设备靠快照+尾段恢复全部内容 | `_maybe_compact`、`_gc_old_segments`、`snapshot(_from_compact=True)` |
| `TestConflictResolution.test_resolve_actions_and_sync` | 四种冲突处理动作（keep_original / use_copy / keep_both / merge）本地结果正确，并同步到另一设备收敛 | `Workspace.resolve_conflict`、`_emit_local_op`、跨端合并 |
| `TestConflictResolution.test_invalid_resolution_errors` | 不存在的块 KeyError；非冲突副本/未知动作/重复处理 ValueError | `Workspace.resolve_conflict` 校验 |

---

## 2. WebDAV 后端 — `tests/test_webdav.py`（6）

对应模块：`notespan/webdav.py`、`notespan/backend.py`、`notespan/minidav.py`（测试替身）、`notespan/sync.py`。

| 用例 | 验证点 | 主要覆盖代码 |
|---|---|---|
| `TestWebDavBackend.test_put_get_list_delete_nested` | 嵌套 PUT 自动 MKCOL、递归 PROPFIND list、size/指纹、GET、DELETE、404 → `FileNotFoundError` | `WebDavBackend.put/list/get/delete/_propfind` |
| `TestWebDavBackend.test_put_twice_overwrites` | 同名 PUT 覆盖写 | `WebDavBackend.put` |
| `TestWebDavBackend.test_empty_list_as_new_workspace_remote` | 空远端 list 不报错、push 可上传 key | `WebDavBackend.list("")`、`SyncEngine._ensure_remote_key` |
| `TestWebDavSync.test_two_devices_conflict_and_snapshot_over_webdav` | 走真实 HTTP：双设备同步、同块并发冲突副本、WebDAV 快照 + 删日志后新设备快照引导 | `webdav` + `sync` + `minidav` |
| `TestWebDavAuth.test_wrong_password_raises_auth_expired` | 401 → `AuthExpiredError`；本地数据不丢；换正确凭据可继续 push | `WebDavBackend._request`、`SyncEngine.push` |
| `TestWebDavAuth.test_join_with_wrong_password_fails` | 错误密码 join（取 key.enc）抛 `AuthExpiredError` | `Workspace.join`、`WebDavBackend.get` |

---

## 3. 主程序 — `tests/test_app.py`（19）

对应模块：`notespan/app.py`、`notespan/static/*`（接口契约）、`notespan/secret.py`、`notespan/workspace.py`、`notespan/sync.py`。

### 3.1 端到端 — `TestAppEndToEnd`（2）

| 用例 | 验证点 |
|---|---|
| `test_setup_notes_crud_and_two_device_sync` | 未登录 401；首次登录创建 DPAPI 配置（无明文密码/口令）；文档/块增改 API；同步后第二设备用同口令 `join` 同一工作区；双向同步、无假冲突副本 |
| `test_wrong_passphrase_join_is_rejected` | 加入已有远端工作区口令错误（InvalidTag）→ `code=passphrase` |

### 3.2 重启恢复 — `TestAppRestart`（1）

| 用例 | 验证点 |
|---|---|
| `test_auto_login_after_restart_using_saved_secrets` | 重启后 DPAPI 解密自动打开工作区并同步，无需再输账号密码/口令 |

### 3.3 状态机 / 退出重登 / 手动推送拉取 / 冲突 API — `TestAppStatus`（8）

| 用例 | 验证点 |
|---|---|
| `test_auth_expired_then_relogin_with_account_password_only` | 密码错误不创建工作区；模拟 401 → `auth_required`/`auth=expired`/`auth_blocked`；只填账号+密码重登恢复同步 |
| `test_offline_login_and_local_editing` | 远端不可达：离线登录成功、`sync=offline`/`service=offline`、离线可编辑、待同步计数 > 0 |
| `test_manual_push_and_pull_api_time_window` | `/api/push` 手动推送；`/api/pull` 增量与按时间参数转发到 `engine.pull(since_ms, until_ms)`；时间范围/模式非法返回 400；未登录 401；`last_pull_at` 更新 |
| `test_conflicts_api_list_resolve_and_counts` | `/api/conflicts` 列出冲突副本/原块/文档/历史；状态 `conflicts` 计数；非法动作 400、不存在 404；`merge` 解决后原块文本更新、副本删除、冲突清零；未登录 401 |
| `test_sync_error_classifications_with_fake_engine` | 假引擎抛 `AuthExpiredError`/`NetworkError`/`QuotaExceededError`/成功 → 状态字段与提示语 |
| `test_logout_keeps_local_notes_and_relogin_needs_only_account_password` | 退出登录：停同步/关工作区/清密码与百度账号缓存/保留本地笔记与工作区口令；`/api/docs` 401；仅账号+密码重登后笔记仍在、同步恢复；重复退出无害 |
| `test_start_service_without_exe` | AList 程序不存在时 `/api/start-service` 明确报错 |
| `test_baidu_route_helpers` | 百度授权 URL 生成、授权失败错误、`extract_baidu_code` 从 URL/报错文本提取 `code` |

### 3.4 同步设置 — `TestSettings`（3）

| 用例 | 验证点 |
|---|---|
| `test_settings_api_defaults_validation_and_persist` | `GET /api/settings` 默认值；`POST /api/settings` 保存并写入 `config.json`、反映到 `/api/state` 的 `config.settings`；越界/类型错误返回 400 且不修改 |
| `test_engine_compaction_reflects_settings` | `auto_compact=false` → 引擎 `compact_after_segments=0` 停用压缩；开启时按配置阈值/保留小时/保留段数构造引擎 |
| `test_worker_step_respects_settings` | 调度：`auto_push=false` 不自动推送但手动推送可用；防抖未到不推；`auto_pull=false` 不自动拉取；开启后按间隔拉取并推进 `next_pull_at`；手动拉取请求优先于自动推送 |

### 3.5 百度账号与授权维护 — `TestBaiduAccountMaintenance`（5）

| 用例 | 验证点 |
|---|---|
| `test_exchange_code_persists_account_and_status` | 授权码兑换 → 写回 AList 存储 → 拉取百度账号（`测试账号`）持久化到 config → `reauth=success`、清除 `netdisk_blocked` |
| `test_start_auth_auto_captures_code_with_browser_session` | 假 `BaiduBrowserSession` 轮询捕获 code → 兑换/写回/更新账号/关闭窗口/`reauth=success` |
| `test_baidu_logout_clears_authorization_and_disables_storage` | 退出百度账号：存储 `disabled=True`、`refresh_token/AccessToken` 清空（其余配置保留）、`baidu_account` 清空、状态 `netdisk_expired`、`netdisk_blocked` 置位、AList 登录保留；未登录时拒绝 |
| `test_start_auth_requires_login_and_route` | 未登录 `/api/baidu/start-auth` 拒绝；`/api/baidu/reauth-status` 默认 idle |
| `test_fetch_account_rotates_and_persists_refresh_token` | 刷新返回新 `refresh_token`/`access_token` 时，必须把轮换后的新值写回 AList 存储 |

---

## 4. 搜索 — `tests/test_search.py`（8）

对应模块：`notespan/search.py`、`notespan/workspace.py`（search_meta/search_fts 索引维护）、`notespan/app.py`（`/api/search`）、`notespan/static/*`（搜索界面契约）。

| 用例 | 验证点 |
|---|---|
| `TestTokenizer.test_cjk_english_mixed_and_nfkc` | 中文单字+二元组、英文词、数字、全角 NFKC、空串/纯符号 |
| `TestTokenizer.test_compute_matches` | FTS token 高亮、子串不区分大小写、多处命中、正则、重叠区间合并 |
| `TestSearchIndex.test_basic_query_title_update_edit_delete` | 中文 2 字/单字查询；英文大小写不敏感；标题命中（doc 根块/title_hit）；改名更新标题索引与子块 doc_title；编辑立即更新索引；删除后搜不到 |
| `TestSearchIndex.test_time_prefilter_on_fts_substring_and_regex` | **时间过滤前置**：`since_ms/until_ms` 在所有三种模式下先按 `hlc_wall` 过滤（旧块即使文本匹配也被时间窗口排除） |
| `TestSearchIndex.test_substring_and_regex_modes` | 子串精确匹配（`-world/`、`100%`）、正则匹配与高亮；非法正则/模式/时间范围抛 `SearchError` |
| `TestSearchIndex.test_filters_types_doc_and_conflict_copy` | doc_id / types 过滤；冲突副本默认排除、`include_conflict` 返回并带标记；`resolve_conflict(use_copy)` 后原块文本索引更新 |
| `TestSearchIndex.test_index_survives_sync_and_snapshot_adopt` | 双设备同步后仍可搜；快照 adopt 清空旧索引并重建（已删块搜不到、标题仍可搜） |
| `TestSearchAPI.test_search_api_modes_filters_time_and_errors` | `/api/search`：全文/子串/正则；doc_id、时间过滤、分页；非法参数 400；未登录 401 |

---

## 5. 富文本块与素材 — `tests/test_assets.py`（5）

对应模块：`notespan/htmlsafe.py`、`notespan/workspace.py`（assets 表 / 块类型 / HTML 索引）、`notespan/app.py`（`/api/assets/upload`、`/api/assets/<hash>/raw`、`_upload_pending_assets`、`asset_level_for`、设置校验）、`notespan/static/*`。

| 用例 | 验证点 |
|---|---|
| `TestHtmlSafe.test_sanitize_allowlist` | 白名单标签保留；script/iframe/onerror/javascript:/data 图片/不安全 style 被移除；data-asset 校验 |
| `TestHtmlSafe.test_html_to_text_and_content_to_text` | HTML 转纯文本；content.text 优先、仅 html 时自动提取 |
| `TestRichBlocksAndSearch.test_block_html_type_validation_and_search` | 块更新 html+text、类型 h1；html-only 块通过 html_to_text 可搜索；非法块类型/改 doc 根块类型报错 |
| `TestAssetsApp.test_upload_raw_html_block_push_and_remote_fetch` | multipart 上传 png（hash/level=auto/mime）；raw 本地返回；富文本块保存 HTML 经清洗+类型 h1+搜索可命中；自动推送上传 `assets/<hash>.enc`；删除本地缓存和记录后 raw 从远端拉取并校验 sha256 重建缓存；非法 hash/未登录错误码 |
| `TestAssetsApp.test_manual_and_off_levels_and_settings` | manual 级别自动推送不上传、手动推送上传；off 级别永不上传、本地可读、远端拉取被拒；设置 asset_default_level/asset_rules 规范化与非法值 400 |

---

## 6. 仅云端删除与云端恢复 — `tests/test_evict.py`（7）

对应模块：`notespan/workspace.py`（`evicted_docs` 表、`evict_doc`、`is_evicted`、`pending_ops_for_doc`、`_merge_op` 跳过、`Workspace.ephemeral`）、`notespan/sync.py`（`restore_doc`、`_build_remote_temp`、`_best_remote_base`、`_tail_segments`、`snapshot` 重建仅云端文档、`_adopt_snapshot` 跳过）、`notespan/app.py`（`POST /api/docs/<id>/evict` `/restore`、`GET /api/docs` 仅云端条目、409）。

| 用例 | 验证点 |
|---|---|
| `TestEvictRestoreCore.test_evict_then_restore_after_remote_edits` | B 释放本机副本后：块/历史/搜索索引清除、`evicted_docs` 记录；A 继续改名/编辑/加块并 push，B pull 跳过块但推进游标、更新云端标题；B restore 得到最新合并内容并重建索引；恢复后继续编辑无假冲突副本 |
| `TestEvictRestoreCore.test_evict_blocked_with_unpushed_ops` | 文档有未封段/未上传本地 op 时 `evict_doc` 抛 ValueError；push 后可释放 |
| `TestEvictRestoreCore.test_snapshot_with_evicted_doc_keeps_doc_restorable` | B 释放文档后仍能生成快照（从云端重建该文档块）；删除全部远端日志模拟 GC 后，新设备 C 仅靠快照看到该文档；B 也仅靠快照从云端恢复 |
| `TestEvictRestoreCore.test_snapshot_adopt_does_not_resurrect_evicted_doc` | A 生成覆盖更新的快照，B adopt 新快照时仅云端文档不会被写回本地，且元数据保留；B restore 得到快照中的最新内容 |
| `TestEvictRestoreCore.test_remote_delete_while_evicted_marks_cloud_deleted` | 仅云端期间 A 删除文档根块 → B 标记 `remote_deleted=1`；restore 返回 `deleted=True` 并移除仅云端记录 |
| `TestAppEvictRestore.test_api_evict_restore_and_second_device` | API 端到端：evict 返回释放字节数、`GET /api/docs` 含 `evicted` 条目、仅云端文档读取/加块/改名返回 `409 evicted`、搜索不到；第二设备改名后由 pull 更新云端标题；restore 恢复最新内容并重建搜索；有未推送改动的文档 evict 自动先推送；未登录 restore 401 |
| `TestAppEvictRestore.test_restore_offline_returns_503` | 网盘服务不可达时 restore 返回 `503 code=offline`，仅云端记录与本地状态保留 |

---

## 7. 拉取/恢复进度 — `tests/test_progress.py`（6）

对应模块：`notespan/sync.py`（`progress_cb`、`_progress_*`、`_dl_progress_cb`、`_backend_get`、pull/时间拉取/restore_doc 进度上报）、`notespan/webdav.py`（`get(progress=)`、`_request(on_chunk=)` 分块读取）、`notespan/backend.py`（`supports_get_progress`）、`notespan/app.py`（`progress` 状态字段、`_on_engine_progress`、`_pull_once`/`restore_doc` 清空）、`notespan/static/*`（进度面板）。

| 用例 | 验证点 |
|---|---|
| `TestPullProgress.test_incremental_pull_progress_events` | 多段增量拉取：首个事件 op=pull/阶段 snapshot/list/download；计划 total=段数、done 单调递增至 total；下载事件带段名与「下载日志段」消息；结束 active=False、percent=100、阶段全 done、消息含「拉取完成」 |
| `TestPullProgress.test_snapshot_adoption_shows_snapshot_progress` | 采用快照时产生「下载快照」「已采用快照」事件，snapshot 步骤 done，结束时 100% |
| `TestPullProgress.test_time_window_pull_progress_events` | 按时间拉取：title 含「按时间拉取」、阶段 list/inspect、有总量计划、结束 active=False/100%/「按时间拉取完成」 |
| `TestRestoreProgress.test_restore_progress_events` | 云端恢复：op=restore、阶段 snapshot/segments/write、出现重放消息、结束完成且阶段全 done |
| `TestStreamingProgress.test_webdav_get_streams_chunk_progress` | WebDAV GET 200KB 文件：progress 回调至少 2 次（64KB 分块），loaded 单调，终值与 Content-Length 等于文件大小 |
| `TestAppProgressWiring.test_state_progress_updated_and_cleared` | 登录后 engine.progress_cb 已挂载；回调写入 `/api/state.progress`；`_pull_once` 结束后 progress 清空、sync=ok |

---

## 8. 时间维度批量删除 / 拉取并重建 / 从快照重建 — `tests/test_batch_delete.py`（9）

对应模块：`notespan/workspace.py`（`delete_doc`、`doc_updated_ms`）、`notespan/sync.py`（`evicted_skipped` 统计）、`notespan/app.py`（`batch_delete`、`/api/docs/batch-delete`、`list_docs.updated_ms`）、`notespan/static/*`（批量删除弹窗）。

| 用例 | 验证点 |
|---|---|
| `TestDocDeleteCore.test_delete_doc_tombstones_all_blocks_and_syncs` | `delete_doc` 对根块+子块发墓碑（返回块数）；第二设备拉取后列表移除、块全部 deleted=1、搜索索引清除，其他文档不受影响 |
| `TestDocDeleteCore.test_time_window_pull_applies_doc_deletion_tombstone` | 远端永久删除后，另一设备按时间窗口拉取能应用删除墓碑（列表清空、根块 deleted） |
| `TestDocDeleteCore.test_evicted_skipped_counted_in_incremental_and_time_pull` | 仅云端文档收到远端编辑时，增量与按时间拉取均返回 `evicted_skipped>=1` 且不写回本地；随后恢复仍拿到最新内容 |
| `TestBatchDeleteApp.test_batch_evict_by_time_range_and_docs_list_updated_ms` | `/api/docs` 含 `updated_ms` 且新文档更大；按时间范围 `mode=evict` 只释放旧文档（返回 count/doc_ids/bytes_freed，409/200 状态正确）；`doc_ids` 永久删除；非法参数 400、未登录 401 |
| `TestBatchDeleteApp.test_batch_evict_auto_pushes_unpushed_docs` | 有未推送改动的文档批量释放前自动 push，第二设备可拉取到完整内容、释放无失败 |
| `TestBatchDeleteApp.test_batch_permanent_delete_syncs_to_second_device` | 批量永久删除后 push/pull，第二设备文档列表移除、读取 404、搜索无命中，保留文档仍可搜 |
| `TestDocDeleteCore.test_restore_docs_bulk_and_updated_ms_tracking` | 释放记录 `updated_ms=文档最后更新时间`；仅云端期间远端编辑会推进 `updated_ms` 并计入 `evicted_skipped`；`restore_docs` 一次重建多篇并写回最新内容；非仅云端 id 被忽略 |
| `TestBatchDeleteApp.test_pull_and_rebuild_evicted_docs_incremental_and_time` | 增量拉取 `rebuild_evicted=true`：跳过仅云端 op 后重建该文档到最新内容、`last_result.rebuild.count=1`、progress 清空；按时间拉取：窗口不含更新时间时重建 0 篇且仍为仅云端，窗口覆盖时重建 1 篇 |
| `TestBatchDeleteApp.test_standalone_rebuild_only_restores_without_pulling` | `POST /api/docs/rebuild` 只恢复选中的仅云端文档到云端最新内容，不把远端新文档拉进本地、progress 清空；时间窗过滤（未来窗口 0 篇仍仅云端、覆盖窗口恢复 1 篇）；云端已删除条目进 `failed` 不重建；时间反向 400、未登录 401 |

---

## 9. 文档级同步策略与同步状态视图 — `tests/test_doc_sync_policy.py`（4）

对应模块：`notespan/workspace.py`（`pending_doc_ops`）、`notespan/app.py`（`_auto_push_due`、`set_doc_sync_policy`、`POST /api/docs/<id>/sync-policy`、`list_docs.sync_policy`）、`notespan/static/*`（⏱ 按钮与策略弹窗）。

| 用例 | 验证点 |
|---|---|
| `TestDocSyncPolicyApi.test_policy_crud_validation_and_persistence` | 默认 `inherit`；设置 debounce/periodic（含默认值）/manual 并写入 `config.doc_sync_policies`、`/api/docs` 同步返回；`inherit` 删除覆盖项；非法 mode/秒数越界/非数字 400；未知文档 404；未登录 401 |
| `TestDocSyncPolicyScheduling.test_auto_push_due_respects_doc_policies` | 继承按全局 2 秒防抖；debounce 120 秒在 +60 不触发、+121 触发；manual 永不自动触发；periodic 300 秒在全局 `auto_push=false` 时仍按时间触发；待推送的 manual 文档不阻塞其他到期的继承文档 |
| `TestDocSyncPolicyScheduling.test_worker_waits_for_long_debounce_policy_then_pushes` | 文档策略 debounce 300 秒：`_worker_step(now+10)` 不推送（待推送仍在），`_worker_step(now+400)` 推送完成且 `sync=ok` |
| `TestSyncOverview.test_overview_pending_last_synced_and_policy` | `/api/sync/overview`：初始待推送数>0、无 last_synced_at；`_sync_once` 后每篇 `pending_ops=0`、`last_synced_at` 写入、`segments_local.uploaded_at>0`；仅编辑 doc1 时 doc1 待同步而 doc2 保持已同步；释放后 `evicted=true` 且 pending/last_synced 清空；未登录 401 |

---

## 10. 本地 NER 模型 — `tests/test_ner.py`（4）

对应模块：`notespan/ner.py`（`NerTagger` / `default_tagger` / `tag_text`）、`notespan/ner_features.py`（与 `D:\notes-pan-ml\src\features.py` 同一份特征）、`models/ner/cluener2020_crf.model`（独立训练工程 `D:\notes-pan-ml` 产出）、`requirements-extract.txt`。

| 用例 | 验证点 |
|---|---|
| `TestBioSpans.test_bio_to_spans` | BIO 标签转 span（B/I 合并、孤立 I 丢弃、O 分隔） |
| `TestNerTagger.test_meta_and_known_sentence` | 模型存在且 entities 含 name；`北京勘察设计协会副会长兼秘书长周荫如` 识别出的 span 与原文一致、含 name 周荫如，带 kind/kind_label；无模型时 skip |
| `TestNerTagger.test_empty_text` | 空文本返回 [] |
| `TestNerUnavailable.test_missing_model_raises` | 模型文件不存在时 `info.exists=False`，`tag` 抛 `NerUnavailable` 供上层回退 |

> 训练工程 `D:\notes-pan-ml` 的评估：CLUENER2020 验证集 1343 条实体级严格匹配 micro F1 0.7311（P 0.7532 / R 0.7103），macro F1 0.7237；详见其 README / `models/metrics.json`。

---

## 11. 高级功能：大模型要素图 — `tests/test_llm_elements.py`（6）

对应模块：`notespan/llm.py`、`notespan/ai_elements.py`、`notespan/app.py`（LLM 设置字段/`elements_graph_info`/`generate_elements_graph`/`test_llm`）、`notespan/workspace.py`（`llm_graph_cache`）、`notespan/static/*`（设置高级功能区、要素页）。

| 用例 | 验证点 |
|---|---|
| `TestLlmSettings.test_defaults_disabled_and_key_encrypted` | 默认 `llm_enabled=false`、无 API Key 不回显；未启用 generate 400；保存后 API Key 在 config.json 为 `dpapi:` 密文；`has_llm_api_key` true、graph info enabled/configured；清除 Key；非法 provider/超时范围 400；未登录 401 |
| `TestLlmGraph.test_normalize_result_validation` | 类别/角色/关系别名归一（逻辑/概念定义→logic/definition；定理→claim；角色→narrative/character；支撑→supports）；未知角色/关系/不存在端点被过滤并计数；doc_ids 过滤；关系连接生成自动分组 |
| `TestLlmGraph.test_generate_and_cache_and_stale` | mock 模型返回 JSON → 生成成功、计数正确、prompt 含文档 ID/文本/类别定义；结果缓存且 stale=false；文档编辑后 stale=true；`/api/llm/test` 返回延迟与回复；模型异常映射 502 |
| `TestLlmHttp.test_extract_json_tolerates_fences` | ```json 代码块与前后缀文本中的 JSON 可提取，无 JSON 抛 LlmError |
| `TestLlmHttp.test_url_normalization` | OpenAI 兼容（无路径补 /v1/chat/completions，已含 /v1 或完整端点）与 Anthropic /v1/messages URL 归一化 |
| `TestNotebooksAndScopedGraph.test_notebooks_crud_and_graph_scope` | 默认笔记本与文档 `notebook_id`；新建/重命名/删除文档夹与移动文档（删除后文档回默认）；按文档夹生成时 prompt 只包含该夹文档、结果 doc_ids 过滤、缓存按文档夹隔离；未知文档夹 400、默认夹删除 400、未知文档 404、未登录 401 |

---

## 11.1 文档夹关系表同步与文档目录 — `tests/test_notebook_sync.py`（5）

对应模块：`notespan/workspace.py`（独立关系表 `notebooks`/`doc_notebooks` 复合主键、hlc/deleted、`export_relations`/`merge_relations`、`doc_catalog`/`export_catalog`/`merge_catalog`/`list_cloud_only_docs`、`_migrate_notebooks_to_relations`、`_migrate_catalog`、`relations_dirty`/`catalog_dirty`）、`notespan/sync.py`（`_push_relations`/`_pull_relations`/`pull_metadata`、快照含关系与目录并在 adopt 时合并、`restore_doc(s)` 支持仅云端未下载文档）、`notespan/app.py`（登录/启动 `pull_metadata`、`list_docs` 云端条目、`restore_doc`）。

| 用例 | 验证点 |
|---|---|
| `TestNotebookSync.test_create_move_rename_delete_sync_across_devices` | B 创建文档夹并设置归属（关系表 dirty，blocks 表无 `nb:`/`docnb:` 块）→ push/A pull 后 A 看到相同文档夹与归属；A 改名/移除归属同步到 B；B 删文档夹后 A 拉取看到归属清除、只剩默认笔记本 |
| `TestNotebookSync.test_many_to_many_membership_and_delete_folder` | 同一文档加入两个文档夹并同步；移除一个归属后保留另一个；删除其中一个文档夹只墓碑该夹归属，另一个归属在其他设备仍保留 |
| `TestNotebookSync.test_notebooks_survive_snapshot_and_new_device` | 快照（含关系数据）+ 新设备 C 拉取后获得文档夹与归属；默认文档夹改名也能同步 |
| `TestNotebookSync.test_evict_and_delete_alignment` | 文档列表不含关系数据；释放（evict）与从云端恢复后归属保留；永久删除 `delete_doc` 把 `doc_notebooks` 行墓碑并同步到另一设备 |
| `TestCloudOnlyMetadataInit.test_metadata_init_shows_cloud_only_and_restores_document` | 设备 1 创建文档/块/文档夹并推送后，全新设备 2 仅登录（触发 `pull_metadata`，不调用块拉取）即可在 `/api/docs` 看到该文档 `evicted=true`、标题、created_ms、notebook_ids，`/api/notebooks` 文档夹含它且本地文档块数为 0；`POST restore` 后正文下载到本地、归属保留、列表转为本地文档 |

---

## 11.2 数据库表格块 — `tests/test_tables.py`（4）

对应模块：`notespan/tables.py`、`notespan/htmlsafe.py`（`content_to_text` 表格分支）、`notespan/workspace.py`（`BLOCK_TYPES` 含 `table`）、`notespan/app.py`（`add_block` 默认表、`update_block` 规范化）、`notespan/static/app.js`（`renderTableBlock`、`insertTableBlock`、`flushTableSave`）。

| 用例 | 验证点 |
|---|---|
| `TestTableNormalize.test_default_table` | 默认表 4 列（名称/状态/进度/日期）+ 1 行，派生 text 含列名 |
| `TestTableNormalize.test_normalize_types_and_limits` | 非法列类型回落 text；select 选项支持中文逗号并去重；number 转换、progress 夹紧 0~100、checkbox 归一、超长文本截断、忽略未知列；派生 text 行/百分比格式 |
| `TestTableBlockApp.test_insert_table_edit_search_and_sync` | `POST /api/docs/<id>/blocks {type:"table", after_id}` 返回默认表；PATCH 更新列/行/单元格后规范化并派生 text；`/api/search` 命中单元格文本；同步到第二设备后表格块内容一致；非法更新值被规范化 |
| `TestTableBlockCoreSync.test_table_block_roundtrip_local_backend` | LocalDirBackend 推送/加入拉取后表格块类型与内容完整保留 |

## 11.3 项目管理 — `tests/test_pm.py`（1）

对应模块：`notespan/pm.py`、`notespan/sync.py`（元数据文件/snapshot 中 `pm` 五表 LWW 合并）、`notespan/app.py`（`/api/pm/*`、`/api/meta/tables`）、`notespan/static/app.js`（项目弹窗、打卡/文档关联弹窗、数据表视图、表格块导入）。

| 用例 | 验证点 |
|---|---|
| `TestPmApp.test_project_lifecycle_and_sync` | 创建项目/里程碑、关联文档（未知 doc 被忽略并带标题）、更新进度生成日志、项目级与里程碑级打卡（同日覆盖、确定性 id、连续天数）、摘要/详情；同步到新设备仅登录（元数据初始化）即可看到项目/里程碑/打卡且关联文档为仅云端未下载；第二设备新增里程碑并标记完成同步回（总进度 50→75、done_count=1）；删除里程碑与级联删除项目；`/api/meta/tables` 包含 docs/notebooks/projects/milestones/checkins 且含文档行；校验 400/404/401 |

## 11.4 用户数据库 SQL 控制台 — `tests/test_userdb.py`（1）

对应模块：`notespan/userdb.py`、`notespan/app.py`（`meta_tables_payload` 聚合表格块/自定义表、`/api/sql/query`、`/api/sql/schema`）、`notespan/sync.py`（`custom_tables` 元数据同步）、`notespan/tables.py`（表名）、`notespan/static/app.js`（SQL 控制台/表名输入）。

| 用例 | 验证点 |
|---|---|
| `TestUserDb.test_meta_views_table_blocks_and_sql` | 文档表格块设表名后出现在 `table_blocks` 与 `block:<id>` 数据源及 SQL schema；SELECT 元数据表与表格块查看表；`CREATE TABLE`/`INSERT`/`SELECT WHERE`/`CREATE TABLE AS SELECT`/`DROP TABLE` 自定义表；自定义表出现在 `/api/meta/tables`；基础元数据表写入 400、PRAGMA/ATTACH 400；DROP 后视图移除；新设备登录（元数据同步）后可 SELECT 自定义表；未登录 401 |

---

## 12. 手工 / 脚本冒烟（不在自动测试内，记录在 CHANGELOG）

- 真实 AList v3.70.0（`tools/alist/alist.exe`，127.0.0.1:5244）Local 存储 `/`：CLI `init/doc/append/sync --snapshot` → `join/sync/ls`。
- 真实 AList → 百度网盘（`/dav/baidu/notes-pan`）：A 写入 → B 快照引导 → B 编辑回写 → A 拉回；远端文件 `meta/key.enc`、`logs/<dev>/*.pack.enc`、`snapshots/*.snap.enc`。
- 主程序对真实 AList → 百度网盘：`/api/login` + `_sync_once` + 建文档/块 + 落盘校验。
- 百度账号 `uinfo` 拉取（`测试账号`）、refresh_token 轮换写回后 AList 探测 `ok`。
- Edge 无头/带界面自动捕获 OAuth 回调 `code`（本地 302 模拟页实测约 3.3s）。
- 无头 Edge 截图检查主程序界面（登录框 / 笔记界面 / `[hidden]` 修复）。

## 14. 新增测试约定

1. 每个 bug 修复至少补一个回归测试，并在 `CHANGELOG.md` 记录。
2. 内核类测试继承 `tests/test_notespan.SyncBase`（临时目录 + `LocalDirBackend` + 多设备 helper）。
3. WebDAV 测试用 `MiniDavServer`（随机端口）或在其上包装 `FlakyBackend` 模拟故障。
4. 主程序测试用 `AppState(tmp_data_dir, start_worker=False)` + `create_app(state).test_client()`，断言后调用 `state._sync_once()` 做同步；外部 HTTP 用 `unittest.mock.patch` 打桩，**禁止在单元测试里访问真实 AList/百度**。
5. 测试目录内不能残留真实凭据或 token。
