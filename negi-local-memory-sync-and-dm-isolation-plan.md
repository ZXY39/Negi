# Negi 本地记忆同步设置与第三方私聊隔离记忆实施计划

- 日期：2026-12-02
- 状态：**已实现并完成单元/API/浏览器验收**
- 范围：记忆管理页按会话控制本地长期记忆的上下文同步；第三方私聊获得独立、可读写的长期记忆域；身份与设置变化无需重启即可在新回合生效。
- 本文是实施与交接的唯一计划载体。批准后按阶段实施、逐阶段验证并提交；本轮不修改运行时代码。

## 1. 现状与差距

### 1.1 已确认的现行实现

1. `g3ku/runtime/memory_scope_router.py:53-95` 的 `MemoryScopeView` 只有 `local / group / readonly_local`：
   - 本地与 owner 外部私聊读写本地 manager。
   - 群聊读写 `memory/groups/<scope>/` 下的独立 manager。
   - 第三方私聊读取本地记忆，`review_manager / writable_manager` 均为 `None`。
2. `g3ku/runtime/memory_scope_router.py:176-273` 的管理面作用域只枚举本地、注册表群聊和磁盘群聊；所有非 local 管理作用域都按群解析。
3. `g3ku/runtime/frontdoor/message_builder.py:78-176` 的长期记忆基座在首请求采纳，之后冻结到压缩边界；仅改变 `view_for_session()` 的返回值不会改变已采纳基座。
4. `g3ku/runtime/frontdoor/_ceo_runtime_ops.py:4959-5000` 已有本地与群两条增量车道；`g3ku/runtime/session_agent.py:2632-2643,2682-2730` 的复核、压缩冲刷与游标重置均经过当前视图。
5. continuous 根节点也消费同一路由：`main/service/runtime_service.py:14830-14855,15341-15381`；节点记忆头在 `main/runtime/react_loop.py:4087-4100` 按 roster epoch 冻结，不能只改前门。
6. `g3ku/runtime/external_sessions.py:246-340` 的入站信任保持“只降不升”，但管理面可通过 `trust_owner / clear_owner_trust` 显式升降。
7. QQ Master 注册/注销已经修改既有 DM 信任：`main/api/admin_rest.py:1737-1805`、`g3ku/runtime/qq_master_binding.py:227-325`。
8. 桥「当操作员」开关 `main/api/admin_rest.py:1193-1255` 目前只修改 `trustedSenders` 中的 `negi-mcp`：既有 `mcp:` 会话不会立即升级，撤销也要等下一条入站才降级。
9. `g3ku/config/config_bundle.py:95-107,291-320,668-687` 只对 `memory/groups` 做独立记忆根的导出、导入和路径安全校验。
10. 记忆页头部位于 `g3ku/web/frontend/org_graph.html:636-650`，API 域在 `g3ku/web/frontend/client_api/memory.js:12-169`，作用域状态在 `g3ku/web/frontend/memory/store.js:1-84`。

### 1.2 必须补齐的差距

- 本地记忆是否进入某会话上下文，目前没有逐会话设置。
- 第三方私聊没有自己的记忆 manager、notes、复核窗口、队列与管理页作用域。
- 信任变化后，前门冻结基座、节点冻结记忆头、增量游标与历史增量通知没有“作用域变化”边界。
- 「当操作员」变化与既有 MCP 会话的持久信任没有同步。
- 管理页与配置包只认识群隔离域。

## 2. 目标与非目标

### 2.1 目标

1. 记忆管理页新增 **【本地记忆同步设置】** 按钮与会话勾选窗口。
2. 默认值严格按会话类型与身份动态计算：
   - 本地会话、owner/当操作员外部桥接私聊：默认同步。
   - 群会话、第三方私聊：默认不同步。
3. 操作员可显式覆盖默认值；保存后无需重启，下一 fresh turn 使用新范围。
4. Master 注册/注销、「当操作员」开关变化后，既有会话无需等待额外入站消息即可切换到正确的记忆范围。
5. 第三方私聊拥有与群聊同级的独立记忆：独立 `MEMORY.md`、sqlite、notes/index、复核状态、queue/worker、失败与处理台账、管理页读写和配置包迁移。
6. continuous 根节点与前门使用同一作用域和同步判据。

### 2.2 非目标

- 不给每个本地 web 会话新建独立记忆库。
- 不把第三方私聊已有内容从本地记忆迁移或复制到新私聊域。
- 不删除、合并或改名既有 `memory/groups` 目录与群作用域键。
- 不改变共享人设：人设仍取本地 `note_persona`，不属于“本地长期记忆同步”开关。
- 不改变普通入站消息的信任“只降不升”规则，只允许现有管理面显式身份动作升降。
- 不用全量 runtime reset、全量 manager 重建或强制压缩实现“立即生效”。
- 不改写转录历史；历史可见性只在模型投影层处理。

## 3. 默认决策与行为矩阵

### 3.1 “同步”只控制读侧，不改变写入归属

| 会话 | 主记忆域 / 写入与复核 | 默认同步本地记忆 | 开启同步后的读取 | 关闭同步后的读取 |
|---|---|---:|---|---|
| 本地 `web:` / `internal:` / CLI | 本地 manager | 是 | 本地记忆与本地 notes | 不注入本地基座、本地 notes 或本地增量；写侧仍归本地 |
| owner 外部私聊（含当操作员 MCP） | 本地 manager | 是 | 同本地会话 | 同本地会话；写侧仍归本地 |
| 第三方私聊 | 独立 DM manager | 否 | 本私聊域 + 只读共享本地记忆/notes | 仅本私聊域 |
| 群会话 | 本群 manager | 否 | 本群域 + 只读共享本地记忆/notes | 仅本群域 |

约束：

- 群和第三方私聊即使显式开启本地同步，`memory_update`、主动写入与自动复核仍只写自己的隔离域，**绝不写本地 manager**。
- 本地/owner 会话关闭同步只改变上下文读侧，不新增写侧分域，也不禁用既有 `memory_update`；管理页仍可看到和处理这些本地写入。UI 必须明确“此设置控制上下文同步，不改变记忆写入归属”。
- 非本地域有 note 时先解析自己的 note；仅在同步开启时再解析本地 note，同名不串域。自己的域为空时也不得回落成本地内容。
- 人设读取与人设增量不受此开关影响。

### 3.2 三态设置，二态勾选

持久化使用三态：

- `inherit`：跟随当前身份默认，未保存过覆盖的存量会话全部落这一档。
- `enabled`：操作员显式允许同步。
- `disabled`：操作员显式禁止同步。

默认决策：

- 窗口仍使用普通 checkbox；后端同时返回 `default_enabled / override_enabled / effective_enabled / customized`，前端不自行推断身份。
- 行上显示“跟随默认 / 手动设置”和当前身份徽标；提供恢复 `inherit` 的方式。
- **显式覆盖在身份变化后保留**。例如操作员已明确允许某第三方读取本地记忆，Master 状态变化不撤销这项人工授权。
- 未覆盖的 owner DM 降级为第三方后，`inherit` 会从默认开启变为默认关闭；升级则反向生效。这是防止本地记忆继续暴露的关键默认。
- UI 在操作员对群/第三方开启同步时显示“该会话将能读取本地长期记忆与本地 notes，但新增记忆仍写入本会话隔离域”的后果说明。

### 3.3 身份切换时保留数据，不搬运数据

- 第三方 → owner：主记忆域从 DM 切换到本地；原 DM 目录保留，默认不再注入。
- owner → 第三方：主记忆域从本地切换到原 DM；本地内容不复制进 DM，默认不再读取本地。
- DM 管理作用域在升级为 owner 后仍可从磁盘枚举和管理，只是不再作为该 owner 会话的默认上下文。
- 群作用域键保持不变；DM 使用带 `dm` 前缀的新键，避免管理 API 的 scope 命名冲突。

### 3.4 “立即生效”的精确定义

- 管理操作成功返回后，设置与身份已经持久化，**无需重启、无需再等待一条身份消息**。
- 下一 fresh turn 的第一个模型请求前检测作用域签名；变化时重采纳基座、重置相关游标并刷新提示词缓存戳。
- 同一在途回合的工具往返继续遵守 append-only，不在中途替换稳定头部。正在运行的回合不被 retroactively 改写；下一次新用户/心跳/cron/节点 fresh turn 生效。
- 作用域变化允许一次预期的前缀冷付；签名不变的普通跳不得新增重印或缓存抖动。
- 请求工件新增 `memory_scope` 溯源（kind、scope、同步生效值、是否覆盖、签名 hash、采纳原因），采纳原因新增 `memory_scope_change`。

## 4. 持久化与路由设计

### 4.1 同步设置存储

新增 `g3ku/runtime/memory_sync_settings.py`：

- 进程内缓存 + 原子 JSON 落盘，读写模型参考 `g3ku/sandbox/state.py:1-13,56-117` 的轻量模式，但不混入沙箱状态文件。
- 落点使用数据根下的 `memory/local-sync.json`；只保存显式覆盖，不为 `inherit` 写行。
- API：`mode_for_session`、`set_session_mode`、`clear_session_mode`、`effective_local_sync`、作用域签名/修订读取。
- 坏文件 fail-closed：读取失败时按无覆盖处理，群/第三方默认仍关闭；写失败则管理 API 返回失败，不假装保存成功。
- 会话删除可清理对应覆盖；隐藏渠道会话不清理。
- 同步覆盖属于本机授权状态，**不随配置包导出/导入**；避免把源设备上“允许第三方读本地”的授权静默带到目标设备。

### 4.2 泛化 `MemoryScopeView`

修改 `g3ku/runtime/memory_scope_router.py`：

- `kind` 调整为 `local / group / dm`，删除 `readonly_local` 路由语义并更新全部引用。
- 将群专属的 manager/key 概念泛化为当前隔离域 manager/key；本地会话仍使用 `local_manager`。
- `review_manager / writable_manager`：local 返回本地，group/dm 返回各自 manager。
- `snapshot_text()`：按矩阵组合“自己的域 + 可选本地域”；DM 块标题使用 `## 私聊长期记忆`，不复用群文案。
- `read_note()`：按 3.1 的顺序和门禁解析。
- `reads_local_memory` 由有效同步设置决定，而不是简单等于 `kind != group`。
- 新增稳定的 `context_signature`，至少包含 `kind / scope_key / effective_local_sync / trust identity revision`；内容不得含原始 openid 或 token。
- 群与 DM manager 共用同一 LRU 容量和关闭流程，缓存键带 kind，避免同键碰撞。

### 4.3 第三方 DM 记忆根

- 新根：`memory/dms/<dm-scope>/`。
- scope 由 `bridge_id + external_key` 派生，规则与群相同：同桥同联系人跨设备稳定，不同桥不共享；使用安全可读段 + hash，并加 DM 类型前缀。
- 每个 DM 根都是普通 `MemoryManager` mini-workspace，懒创建；`list_scopes()` 与磁盘扫描不启动 worker。
- `MemoryManager` 增加明确的域类型/提示词语义，不再把 `persona_enabled=False` 一律写成“群聊记忆”：
  - 群：群级共享约定与事实。
  - DM：该第三方私聊自己的长期事实与偏好，不含操作员人设，不写本地。
- `review_manager_for_session()` 对 DM 与群保持同一规则：边界冲刷只冲当前域；从未写过记忆的已删除会话不凭空建目录。
- 会话删除不删除 DM 记忆根，和群现行行为一致。

### 4.4 管理作用域

`list_scopes() / manager_for_scope()` 同时支持：

- local；
- 注册表中的群与当前第三方 DM；
- 磁盘上已有的群与 DM（包括导入域、删除会话后的域、后来升级为 owner 的 DM 域）。

未知 scope 继续 `404 memory_scope_not_found`，不得回落本地。管理页返回 `kind=dm` 和“私聊”显示标签，所有现有 queue/processed/failed/current/notes/index-notes/dream/cancel 端点复用同一解析，不开第二套管理 API。

## 5. 运行时接入与即时生效

### 5.1 前门

修改：

- `g3ku/runtime/frontdoor/message_builder.py`
- `g3ku/runtime/session_agent.py`
- `g3ku/runtime/frontdoor/_ceo_runtime_ops.py`
- 必要时 `g3ku/runtime/skill_roster_notice.py`

工作项：

1. 在 fresh-turn 入口比较当前 `context_signature` 与已采纳签名；不同才调用 `adopt_memory_snapshot(reason=memory_scope_change)`。
2. 同时更新提示词 cache stamp、记忆 artifact 溯源和本地/隔离域游标；无变化时仍读冻结值。
3. 本地增量按 `reads_local_memory` 投递；DM 使用自己的隔离域增量小节与游标，群现有标题和游标行为不变。
4. 复核记录、压缩冲刷、手动压缩、会话边界删除都继续使用 `view.review_manager`，DM 因此获得与群相同的自动复核。
5. `memory_update` 不再拒绝第三方 DM，而是写 DM manager；`memory_note` 走组合后的读侧。
6. **历史投影安全**：关闭本地同步或身份降级后，fresh turn 的模型可见投影必须过滤旧 `[RUNTIME_NOTICE]` 中不再可读的 `### Long-term memory updates` 小节；切换隔离域时同样过滤旧域小节。只按固定 marker/heading 做结构化分节过滤，保留同条通知里的 skill、模式等其他内容，不修改转录原文。
7. 重置游标只影响未来投递，不以“旧通知还在请求里”为由保留已关闭的共享范围。

### 5.2 continuous 根节点

修改：

- `main/service/runtime_service.py`
- `main/runtime/react_loop.py`
- 必要时 `main/runtime/node_runner.py`
- `tests/resources/test_node_memory_access.py` 及相邻节点测试

工作项：

1. originating session 为第三方 DM 时，根节点读写本 DM；owner 源仍读写本地；群行为不变。
2. 节点记忆头缓存键加入同一 `context_signature`，在 fresh node turn 边界切换，不在同一工具往返中换头。
3. 节点本地增量、隔离域增量、note 读取、主动 `memory_update` 与 operator-action scope 都复用同一视图，不另写 DM 特判。
4. 子节点与验收节点仍无记忆块/记忆工具；节点仍不接自动复核窗口。

### 5.3 Master 与「当操作员」变化

修改：

- `g3ku/runtime/external_sessions.py`
- `g3ku/runtime/qq_master_binding.py`
- `main/api/admin_rest.py`
- 相关身份测试

工作项：

1. QQ 的 `trust_owner / clear_owner_trust` 保持唯一信任写口，在信任真正变化时同步推进记忆作用域修订并发布既有 CEO 目录快照，覆盖注册、绑定码和注销全部调用点。
2. 「当操作员」开关保存配置时，对该桥既有 `mcp:` 命名空间的非群会话显式重算信任：
   - 开启：按管理面授权升级为 owner。
   - 关闭：降级为 `third_party_dm`。
   - 不批量修改 QQ、OpenAI 兼容或其他 sender 的会话。
3. 该操作与配置保存、作用域修订、目录快照在同一管理动作内完成；下一条 fresh turn 即反映新身份，不再依赖额外入站。
4. 普通 `note_inbound_session_shape()` 的粘性规则保持不变；撤销授权后的下一条入站仍会再次确认降级，但不能升级已被管理面降级的会话。
5. 信任、档位、记忆、人设、任务继续同源，避免只把记忆切成 owner 而沙箱仍是第三方的分裂状态。

## 6. 管理 API 与前端

### 6.1 API

在 `main/api/admin_rest.py` 新增：

- `GET /api/memory/local-sync/sessions`
  - 返回本地与外部会话，字段包括 `session_key / title / session_kind / trust / default_enabled / override_enabled / effective_enabled / customized`。
  - 会话目录复用现有 CEO catalog 卸载车道，避免在事件循环中重新逐份扫描转录；注册表已有但隐藏的渠道行可附带 `hidden` 标记。
- `PUT /api/memory/local-sync/sessions`
  - 批量保存 `{items:[{session_key, mode}]}`，`mode ∈ inherit|enabled|disabled`。
  - 校验会话存在、字段形状与重复键；任何一项非法则整批拒绝，避免半批保存。
  - 原子落盘后返回最新有效矩阵和变化数；写 `memory/admin_audit.jsonl`，不记录记忆正文。

扩展 `GET /api/memory/scopes` 返回 DM；`_runtime_memory_manager()` 改为通用隔离域解析，现有管理端点的请求/响应形状不变。

### 6.2 前端

修改：

- `g3ku/web/frontend/org_graph.html`
- `g3ku/web/frontend/org_graph.css`
- `g3ku/web/frontend/client_api/memory.js`
- `g3ku/web/frontend/memory/store.js`
- `g3ku/web/frontend/memory/actions.js`
- 渲染入口 `g3ku/web/frontend/org_graph_app.js`（按现有分工）

行为：

1. 在记忆页头部作用域选择器附近放 **【本地记忆同步设置】**。
2. 点击打开窗口，按“本地会话 / 外部私聊 / 群会话”分组，显示名称、身份、默认状态、覆盖状态和 checkbox。
3. 打开时拉取，未变更时保存禁用；保存中防重复提交，成功 toast 后刷新设置与 scope 清单，失败保留当前勾选供重试。
4. 第三方/群手动开启显示 3.2 的共享说明；不允许前端自己按 title 或 bridge 猜身份。
5. 记忆作用域选择器与批次 chip 支持“私聊”；切换 DM 后，三列、查看记忆、notes、归并记忆、整理记忆与所有 mutation 继续携带同一 scope。
6. 不新增无关的批量授权、搜索、分页或全局开关。

## 7. 配置包与存量兼容

修改 `g3ku/config/config_bundle.py`：

- 将群的收集/恢复/路径白名单泛化为“群 + DM”两类隔离根；现有 `memory/groups` 逻辑名和解包结果保持字节兼容。
- 新增 `memory/dms/<scope>/...` 的 `MEMORY.md`、sqlite、notes/index 导出导入。
- 保留“只覆盖包内同名域，目标机包外域不删除”的现行语义。
- 拒绝 symlink、路径逃逸、非法 scope 和不支持文件类型。
- 同步设置 JSON 不进包；目标机按默认矩阵重新裁决，已有本机覆盖不被导入清空。
- 不迁移旧第三方 DM 的本地记忆；新 DM 域首次出现为空是预期，不是数据丢失。

## 8. 分阶段实施、验证与回滚

每阶段独立 commit；提交前跑该阶段相关测试。使用 `./.venv/Scripts/python.exe`，不在共享工作树使用 `git stash`，回滚用新 `git revert` commit，不 reset 用户工作。

### P0 — 同步策略存储与回归基线

改动：

- 新增 `memory_sync_settings.py`、纯策略默认矩阵与独立测试；此阶段不接运行时。
- 先补当前群/前门/节点行为的 characterization 测试，防后续泛化回归。
- 新矩阵、身份迁移和组合读取测试随对应实现阶段提交，不在 P0 留下红灯或跳过占位测试。

验收：三态持久化、重启读取、坏文件默认、默认矩阵和覆盖优先级；全部新增与既有测试通过，运行时行为中性。

回滚：还原该阶段 commit；无运行时状态迁移，新增设置文件可保留且不被旧代码读取。

### P1 — DM 隔离域与管理作用域

改动：`memory_scope_router.py`、`memory_agent_runtime.py`、`config_bundle.py` 及对应测试。

验收：

- DM 的 snapshot、notes、writable/review manager、queue、worker、LRU 与本地/群完全隔离。
- DM scope 跨设备稳定、跨桥不同；群全部旧测试保持通过。
- 管理 API 能列出并操作当前/磁盘 DM。
- DM 配置包 round-trip、包外域保留和路径安全通过。

回滚：代码回滚后旧版本仍可读本地并拒写 DM；已创建的 `memory/dms` 保留在盘上，不删除、不自动并回本地。

### P2 — 前门与节点同步门、作用域签名和增量

改动：5.1/5.2 所列运行时文件与测试。

验收：

- 默认矩阵与手动覆盖在真实请求体生效。
- fresh turn 换域，同 turn 多跳不换基座；签名不变不重印。
- 本地/群/DM 增量各自正确；关闭同步后旧本地增量通知不进入新投影，转录不变。
- DM 主动写入、自动复核、压缩冲刷、note 首跳提示、continuous 根节点读写均落本 DM；子节点/验收节点不变。

回滚：还原该阶段 commit 即恢复旧基座/游标逻辑，无需数据回滚。

### P3 — 身份变化即时切换

改动：`external_sessions.py`、`qq_master_binding.py`、`admin_rest.py` 与身份测试。

验收：

- QQ 注册、绑定码、注销三条路径都更新既有会话签名。
- MCP「当操作员」开/关立即改变既有 `mcp:` 会话的信任与记忆默认，不需额外入站；其他命名空间不受影响。
- `inherit` 跟随身份，显式覆盖保留；信任/沙箱/记忆/任务不分裂。

回滚：还原该阶段 commit；已发生的信任变化属于管理动作事实，不用破坏性脚本批量反写，测试环境使用独立临时 registry。

### P4 — 管理 API 与设置窗口

改动：第 6 节文件、`test_memory_management_frontend.py` 和 API 测试。

验收：

- GET/PUT 字段、校验、原子保存、审计与重启持久化。
- 按钮、分组、默认/覆盖徽标、保存/失败/恢复默认、后果说明完整。
- DM scope 下所有旧管理操作不串域；浏览器实测无控制台错误、布局无横向溢出。

回滚：还原 API/UI commit 不影响已保存设置和底层运行时。

### P5 — 架构文档、全量回归与实盘验收

按 `skills/negi-architecture-maintenance/SKILL.md` 更新：

- `docs/architecture/runtime-overview.md`：新读写矩阵、DM 根、同步设置、复核与管理作用域。
- `docs/architecture/sandbox-execution-plane.md`：身份默认、只读共享与写侧隔离、安全边界。
- `docs/architecture/context-and-cache-troubleshooting.md`：`memory_scope_change` 新边界、append-only 例外条件、游标和 artifact 判读。
- `docs/architecture/web-and-admin.md`：设置窗口、API、DM scope 与排障。
- `docs/architecture/external-agent-api.md`：Master/当操作员既有会话即时切换。
- `docs/architecture/config-and-models.md`：DM 配置包、同步授权不迁移。
- `docs/architecture/README.md`：更新第三方私聊写拒绝等旧排障描述与文档索引。

最终命令：

```bash
./.venv/Scripts/python.exe -m ruff check .
./.venv/Scripts/python.exe -m pytest tests/resources/test_memory_scope_router.py tests/resources/test_memory_management_frontend.py tests/resources/test_node_memory_access.py tests/resources/test_external_operator_trust.py tests/resources/test_external_api_admin_tokens.py tests/resources/test_qq_official_admin.py tests/resources/test_config_bundle_export_import.py -q
./.venv/Scripts/python.exe -m pytest tests/resources/test_react_runtime_regressions.py tests/resources/test_ceo_runtime_progress.py tests/resources/test_resource_runtime_smoke.py -q
./.venv/Scripts/python.exe scripts/check_architecture_docs.py
```

回滚：按 P4→P0 逆序 revert；任何阶段都不删除 `memory/groups`、`memory/dms` 或用户转录。

## 9. 测试矩阵

### 9.1 单元/集成

1. **默认与覆盖**：四类会话默认值；inherit 随身份；enabled/disabled 跨身份保留；重启后覆盖仍在。
2. **读侧**：本地/群/DM 基座、本地与私有 notes 同名解析、空域不回落、persona 不受开关影响。
3. **写侧**：DM/群始终写自己；owner/local 写本地；复核、压缩、删除边界目标正确。
4. **作用域**：跨设备稳定、跨桥隔离、群键不变、DM/群 scope 不冲突、磁盘域发现。
5. **即时性**：签名变化只在新 fresh turn 采纳；同 turn append-only；普通跳无额外前缀变化。
6. **历史投影**：关闭同步后旧本地增量节不可见，其他 RUNTIME_NOTICE 节保留，转录字节不变。
7. **身份**：QQ 三条管理路径、MCP 开关、普通入站只降不升、非 MCP 会话不误改。
8. **节点**：DM continuous 根节点读/写正确，签名切换只在 fresh node turn，其他节点仍无记忆。
9. **API/UI**：整批校验、原子保存、审计、DM 全 scope 操作、设置窗口交互和失败重试。
10. **配置包**：DM 往返、目标机包外域保留、恶意路径拒绝、同步覆盖不导出。

### 9.2 真服务与浏览器验收

实现后重启本地 web，用真实运行车道和请求工件验证，不以单测替代：

1. 在本地记忆放入 `LOCAL_SENTINEL`，本地会话默认可见；关闭同步后下一新回合基座、notes 与增量均不可见，保存无需重启。
2. 第三方 DM 默认看不到 `LOCAL_SENTINEL`；让它记住 `DM_SENTINEL`，确认只进入 `memory/dms/<scope>` 的 queue/sqlite/MEMORY.md，本地 queue 无该内容。
3. 手动开启该 DM 同步，下一 fresh turn 同时出现本地与 DM 内容；再写一条仍只落 DM。
4. 对该 DM 注册 Master，下一 fresh turn 默认回到本地；注销后下一 fresh turn 回到 DM，且旧本地增量通知也不在模型投影中。
5. 对既有 `mcp:` 会话切换「当操作员」，不额外发身份消息，验证 owner→第三方与第三方→owner 的信任、沙箱和记忆同源变化。
6. 群默认仍只看本群；手动同步只增加读侧，不写本地。
7. 从 DM 源运行 continuous 根节点，验证节点记忆头、note、memory_update 和增量均属于本 DM；子节点/验收节点无变化。
8. 在一个在途回合中途修改设置，确认同回合后续工具请求保持 append-only，下一 fresh turn 才换基座。
9. 浏览器打开记忆页，完成打开窗口→勾选→保存→刷新持久化→恢复默认→切换 DM scope→查看记忆/notes/整理记忆；检查控制台、toast、布局和请求 scope。
10. 导出再导入记忆包，确认 DM 内容恢复、目标机包外域保留、同步授权未跨机复制。

## 10. 风险与守护栏

| 风险 | 守护栏 |
|---|---|
| owner 降级后仍默认共享本地记忆 | 三态 inherit 动态默认；身份切换测试；旧本地增量投影过滤 |
| 同步被误实现成群/DM 写本地 | 读写矩阵常量与工具/复核双向测试；写侧永远由主记忆域决定 |
| 只改路由但冻结基座不变 | 统一 context signature + fresh-turn 采纳边界 + 请求 artifact 溯源 |
| 同回合换基座破坏 append-only | 只在 fresh turn 第 1 请求前检测；中途设置变化测试 |
| 群与 DM 管理 scope 串域 | 类型化 scope 键、manager 缓存带 kind、未知 scope 404、全部管理端点共享解析 |
| 「当操作员」只改配置不改既有信任 | 管理动作内显式重算 `mcp:` 既有会话；四条门同源验收 |
| 配置包把共享授权带到新机器 | 只迁移 DM 内容，不迁移同步覆盖 |
| 全量重建记忆运行时影响在途回合 | 禁止用 force_memory_sync/全 manager reset 实现本需求 |
| 泛化路由破坏既有群行为 | P0 characterization + 群旧测试全量保留，群目录与键不变 |

## 11. 当前进度与交接

### 实施提交

- P0 `0a57674d`：三态同步策略存储、默认矩阵、持久化/坏文件测试与计划。
- P1 `59e558b5`：群/DM 通用隔离路由、`memory/dms`、DM 提示词、管理作用域、配置包。
- P2 `a0b4b11a`：前门/节点本地同步门、`context_signature`、fresh-turn 重采纳、游标重置、历史通知过滤、请求工件溯源。
- P3 `222c7fc8`：「当操作员」对既有 `mcp:` DM 立即升降信任；QQ Master 路径复用既有信任入口。
- P4 `53c85729`：`/api/memory/local-sync/sessions`、批量保存、审计、前端设置弹窗、私聊 scope 标签。
- 收尾提交包含：架构文档更新、memory CLI 的 DM scope/doctor、本文状态与本验收记录。

### 已完成验证

- `ruff check .`：全树通过。
- `scripts/check_architecture_docs.py`：0 error；仅保留既有 `config-and-models.md:227` 日期警告。
- 单元/集成：P2 扩展批次 412 passed / 8 skipped；P4 批次 70 passed；CLI+配置包 81 passed；smoke 与身份/前端/admin 合计 227 passed。
- 真服务：优雅重启 18790；`GET /api/memory/scopes` 返回 `kind=dm`；`GET /api/memory/local-sync/sessions` 返回本地/私聊/群与默认值；`PUT` 保存、回读、恢复 `inherit` 均成功，数据根 `memory/local-sync.json` 与 `memory/admin_audit.jsonl` 落盘正确。
- 真浏览器（Chrome/Playwright）：记忆页按钮与弹窗可见；36 个本地会话、17 个外部私聊分组；本地默认勾选、DM 默认不勾选；勾选变更→保存→重开回读一致；17 个 DM scope 可在选择器切换；截图 `work/memory-local-sync-dialog.png`、`work/memory-page-private-scope.png`。测试设置已恢复。
- 真模型回合：临时本地会话请求工件 `memory_snapshot` 为 `{"signature":"local:-:local=1","kind":"local","includes_local":true,"scope_key":""}`，`adoption_reason=session_first_request`；临时会话已删除。关闭同步的第二个浏览器回合因上游/排队未在验收窗口内发出首个模型请求，已通过 WebSocket `client.pause_turn` 清理，未生成工件；`local=0` 分支由 `test_fresh_turn_scope_change_replaces_frozen_snapshot`、`test_local_sync_override_controls_reads_but_not_writes` 与路由签名测试覆盖。

### 交接约束

- 默认决策已固化：同步只控读侧；群/DM 写入永远隔离；显式覆盖跨身份保留；本地/owner 关闭同步仍写本地。
- 不改任何冻结品牌/协议标识；后续扩展必须保持 `memory_scope_change` 只在 fresh turn/压缩边界重印。
- 共享工作树不使用 `git stash`；提交时只暂存本功能文件，避免带上仓库已有未跟踪验收产物。
