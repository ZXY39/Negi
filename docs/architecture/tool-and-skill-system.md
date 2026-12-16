# Negi 工具与技能系统说明

本文档解释 Negi 当前的工具/技能模型，重点面向新接手者说明：

- 工具是如何注册和执行的
- skill 是如何被发现和加载的
- 为什么 Agent 每轮只能看到一部分工具
- candidate tool/skill、callable tool、契约在场分别是什么意思

## 1. 总体设计

Negi 的工具/技能体系分成几层，而不是一次性把所有东西注入给模型：

1. 固定内置工具
   当前轮直接可调用。

2. 候选工具
   这轮只“可见但不可直接调用”，需要先 `load_tool_context(...)`。

3. 候选技能
   这轮只“可见但不自动注入正文”，需要 `load_skill_context(...)`。

4. 契约在场的工具
   它的 toolskill 契约块在这一跳的模型可见请求视图里，因此这一跳真能执行。块不在场也照样能调用它，只是那一跳交回契约。

这个设计的核心目标，是控制上下文大小、减少工具误用、同时保留扩展能力。

## 2. 关键模块

### `g3ku/agent/tools/registry.py`

`ToolRegistry` 是底层工具执行容器，负责：

- 工具注册与动态替换
- 参数校验
- 注入 runtime context
- 接入 tool watchdog 和资源管理器

这是“工具执行层”的核心，不负责策略选择。

### `g3ku/agent/skills.py`

`SkillsLoader` 负责从共享 `ResourceManager` 中列出和加载 skills：

- `list_skills()`
- `load_skill()`
- `load_skills_for_context()`
- `build_skills_summary()`

它负责“技能资源读取”，不负责“本轮 skill 是否可见”。

### `g3ku/runtime/context/`

这是“本轮上下文选择层”，决定：

- 本轮候选工具有哪些
- 本轮候选 skill 有哪些
- 节点上下文怎么拼
- 执行模型应该看到哪些可调用工具

对新人最重要的文件：

- `node_context_selection.py`
- `execution_tool_selection.py`

### `main/service/runtime_service.py`

这是工具/技能系统与任务运行时的集成中心。它把：

- 固定内置工具
- 治理/RBAC
- 候选池选择
- 契约在场判定
- model 可见工具集

全部接到任务运行时里。

### 建议阅读顺序

1. `g3ku/agent/tools/registry.py`
2. `g3ku/agent/skills.py`
3. `g3ku/runtime/context/node_context_selection.py`
4. `g3ku/runtime/context/execution_tool_selection.py`
5. `g3ku/runtime/frontdoor/prompt_builder.py`
6. `main/service/runtime_service.py`

## 3. 四个概念必须分清

### 3.1 fixed builtin tools

指系统预定义、可直接调用的核心工具。

从 `main/service/runtime_service.py` 当前常量看，节点固定内置工具包括：

- `submit_final_result`
- `spawn_child_nodes`
- `exec`
- `content_open` / `content_search`：exec 截断或外置后的续读原语，与 exec 同档常驻；用法说明住工具 `description` 与 toolskill，调用不需要契约投递那一跳。
- `filesystem_write` / `filesystem_edit` / `filesystem_copy` / `filesystem_move` / `filesystem_delete` / `filesystem_propose_patch` / `filesystem_stat`：文件原语，与 exec 同档常驻；`allowed_roles` 仍决定可见性（`filesystem_stat` 含 inspection，验收节点可直接测量目录与文件）。
- `memory_note` / `memory_update` / `memory_search`：记忆工具在节点道常驻，调用不需要契约投递那一跳。`memory_note` 按 RBAC 开放（子节点拿到 note 句柄就能读正文）；`memory_update` 与 `memory_search` 是权限派生工具，只有同步记忆的根节点可见，非根节点由 `_node_visible_tool_names` 剔除。`memory_search` 只能搜调用方读得到的记忆，因此对一份记忆都没同步的调用方不暴露。`memory_search` 的出参分两区：`retired_memories` 带 `retired_memory_id`（退场行按关键词或正文命中，只有关键词完全一致的命中才计入使用信号），`resident_memories` 是已回流的常驻行，只按关键词命中、不给 id——常驻记忆永远不给 id。`memory_update` 一次只针对一个区：常驻区给自然语言（不填 id），归并区给 `retired_memory_ids` + `retired_content`；两边都要改就分两次调用，两条队列行永不合并。id 只在调用方读得到的域里解析：查不到或所在域不可读整次拒绝，按 id 所属域路由（`scope` 作废并在回执说明），id 对应的行已回流则自动按常驻请求入队。
- `load_skill_context`
- `load_tool_context`
- 节点树与信箱工具：`list_child_nodes`（无限制入参时列直接子节点一行一个，带状态/未读/是否终态；`state` / `settled` 是**限制开关、不是过滤器**——带任一限制调用时返回以调用节点为根的整颗子树：结构化行带 level/relation/状态/目标/未读/`messageable`/`controllable`/`acceptance`，另附对齐前门 `task_progress` 呈现的 `tree_text`（`|-` 缩进、`(id,状态,目标)`，验收节点走 `([验收:被验节点] …)` 括号形态）；限制条件只随 `requested_filter` 回显、不参与选行，任何子节点都不会被过滤藏出视野；行数受 `MAX_TREE_NODES` 封顶，超限置 `truncated` 并给 `read_child_progress` 指针）、`read_child_progress`、`view_node_tree`（`scope=subtree|family`，带 `messageable`/`controllable`/`acceptance`）、`view_message_history`（信箱行 + `append_notice_context` 台账 + pending root 通知；含已从提示词退场的已消费记录）、`enter_wait`（仅 `note`）、`send_message`（`to/content/ref`）、`manage_child_nodes`（仅执行节点；验收节点只保留 `submit_final_result` + RBAC `inspection` 类工具）。
- 时钟、自设闹钟与群聊主动 @：`time`、`schedule_wake`、`mention_member`。三颗都没有 `tools/<name>/resource.yaml`，因此**不在**上面那份常量里（`NODE_FIXED_BUILTIN_TOOL_NAMES` / `CEO_FIXED_BUILTIN_TOOL_NAMES` 同时是 RBAC 与可见性口径，把合成工具写进去等于给它编一条治理记录），而是由 `main/runtime/tool_names.py::SYNTHETIC_RESIDENT_TOOL_NAMES` 与 `silent` 一起恒定注入。注入点少一处的症状见「3.1.1 为什么"常驻"需要独立机制」。
- `mention_member(target, message)` 只在 `ext:` 群聊/频道会话有实际效果：`target` 是 `Master` 或来源标注里的会话内编号（如 `0002`），解析不到或传原始 openid 一律拒绝；同一会话 60 秒最多 1 发、1 小时最多 10 发。它通过 `publish_channel_notice` 走持久 outbox，`metadata["mentions"]` 由 QQ 桥渲染成群 markdown `<qqbot-at-user id="member_openid" />`。主动消息权限不足时由桥判 `undeliverable`，工具只返回“已提交”。

CEO/frontdoor 另有任务生命周期、分发控制与贴纸选图类固定工具。治理记录、RBAC、启停、删除、核心保护都以**工具**为单位：一个 `tools/<name>/` 目录就是一条记录，没有中间的分组层。各工具的当前契约与守卫如下：

| 工具 | 当前契约 | 守卫 |
| --- | --- | --- |
| `create_async_task` | CEO/frontdoor 创建 detached 任务的固定 builtin。参数：`task`、`core_requirement`、`execution_policy`、可选 final-acceptance 字段、可选结构化 `file_targets`；`file_targets` 条目若带 `path`，必须已是绝对路径且指向已存在的文件。frontdoor 运行时合同的 `attachment_reopen_targets` 提供可 reopen 的上传条目，模型需自己把精确 `path` / `ref` 抄进 `file_targets`；`user_uploads`、`current_uploads`、`user_image_and_docx` 等占位符不是有效目标（出现时按 frontdoor prompt/contract 引导失败处理，不是 content 工具漂移）。 | 创建前对当前会话**正在运行**的任务池做两层重复预检：已暂停（`is_paused`）或已进入终态（success/failed）的任务不参与匹配，暂停旧任务或等待其失败后即可重新创建同一需求的任务。第一层是确定性精确匹配（规范化目标文本 + 精确关键词指纹），命中后不短路首条：收集池中**全部**命中任务的 id（`matched_task_ids`，`matched_task_id` 只保留第一个做兼容），`reason` 标注命中类型。第二层是巡检模型语义审查（返回 `approve_new` / `reject_duplicate` / `reject_use_append_notice`），仅当 `main_runtime.duplicate_precheck.llm_review_enabled=true`（默认）且池非空时执行；关闭或巡检不可用时 fail-open 放行（`decision_source` 分别为 `rule` / `fallback`），关闭语义审查后丢失模糊重复与 append-notice 识别。`create_task(...)` 前再做一次确定性精确重验，拦截预检放行后的陈旧读视图或重放竞争。唯一实现是资源工具 `tools/create_async_task_cn`（委托 `MainRuntimeService.precheck_async_task_creation(...)` / `revalidate_async_task_creation_before_create(...)`）；出现重复 detached 任务时，先核对创建是否走这条预检路径而非并行的 create 路径。`reject_duplicate` 拒绝文案枚举全部重复 id，并把拦截口径同步回传给调用模型（只有正在运行的任务才会拦截；暂停旧任务或等待其进入终态（如失败）后即可重新创建），再给出两条出路：补充约束/验收细节 → 对现有任务用 `manage_task_nodes` 继续推进（如 resume）；确需重做 → 先暂停旧任务或等待其失败后重新创建，文案不引导模型自行删除，删除旧任务仍需用户同意（删除侧另有 paused/terminal 守卫与 preview+confirm 两段式）。前门解析只把 `创建任务成功` 当派发，任何 `任务未创建：` 前缀都归为重复判定（`rejection_kind=duplicate`），不按拒绝理由再分档。`file_targets` 路径校验是 reject-only，不做自动改写/补全。前门解析只把显式成功形式 `创建任务成功task:...` 当作已核实派发；拒绝消息里提到的 `task:...` id 不算新建任务。派发核实成功后，graph 与 legacy 两条执行路径都会在下一次请求尾部注入一次性提示 `Dispatch result is already available. Reply naturally based on the verified task id ...`，明确允许模型直接以文本收尾（轮末收尾契约见 `tool-hydration-and-callable-chain.md`「严格纯文本打回与固定内置集合」）。 |
| `send_message` / `view_message_history`（前门车道，资源工具） | 前门 `send_message` 是 `CEO_FIXED_BUILTIN_TOOL_NAMES` 里的常驻内置（节点侧同名内部工具由 `NodeRunner._build_tools` 注入，不在这份名单）。前门用 `send_message(to/content/ref)` 只回投本会话任务里的执行节点；验收节点、终态节点拒收；`waiting_acceptance` 执行节点接受前门消息（落箱不唤醒，工具回执带英文 notice）。收件人规则是"任务级补充只投根节点、定向通知才点名具体节点"：`content` 对一次调用里的全部收件人相同，而父节点收不到投给子节点的那一份，广播式的同文多投会让父节点再向下转述一遍（模型面表述见 `tools/send_message/toolskills/SKILL.md` 与前门提示词 §2.5）。`view_message_history` 读 `frontdoor_node_messages`，返回本前门会话收到的节点消息 artifact；节点→前门的消息由那颗节点自己 `send_message(to="frontdoor")` 写入同一张持久表（任何执行节点都可以，不必经父节点递到根节点；验收节点不通）。投递与回复车道、`payload.expects_reply` 的注入尾句见 `main-task-runtime.md`「节点信箱与唤醒（现行）」。 | 前门侧同名资源工具与节点内部工具分开注册；节点侧 `send_message` 不接受任意任务 id，前门侧不接受 `parent`/`frontdoor` 哨兵。 |
| `submit_final_result` | 执行/验收节点结束当前回合的结构化提交工具。连续执行节点不注入此工具（它们没有提交/验收通道，结束走上游消息）；**执行节点**参数是 `{summary, answer, evidence, remaining_work}`——没有 `status`/`delivery_status`/`blocking_reason`，提交即「本轮完成」；**验收节点**参数是 `{verdict: pass|reject|reject_no_progress, feedback}`。工具回执统一为 `{outcome, submission_id, acceptance_node_id}`。 | 执行节点提交后若配置了验收节点则进入 `waiting_acceptance`；`reject` 无次数上限，`reject_no_progress` 仅在已有 `rejection_history` 时可用（首轮运行时直接拒绝），并把被验节点转 `暂停·异常` + 父节点 high `child_abnormal_pause`。详见 `main-task-runtime.md`「验收三档裁决」。 |
| `task_summary` / `task_list` | CEO 任务查询工具（资源工具 `tools/task_summary_cn` / `tools/task_fetch_cn`；`runtime_service` 内另有同名内嵌 handler，两处参数契约必须同步修改）。默认按当前 `session_key` 只查**本会话**任务；模型可传 `scope=global` 跨会话查询全部任务。summary 文本自带口径标注（`Tasks[global]` / `Tasks[session <id>]`）并把 in_progress 中处于 paused 的数量单列。task_list 的过滤参数是 `status`（`all`/`in_progress`/`success`/`failed`，缺省 `all`）加两个独立布尔：`long_term`（true/false=只列长期（连续待命）/一次性任务，缺省不过滤）与 `unread_only`（只列有会话还没看过的更新的任务）；状态过滤与未读过滤是两个正交维度，不得合并回单一参数。每行输出 `任务id [状态·未读·长期] 创建于 <时间>（全局口径附 session_id）｜ 目标：<title> ｜ 进展：<brief>`——「目标」来自任务 title（创建时取 prompt 前 60 字），「进展」是 `refresh_task_view` 派生的 brief_text；两者同文（brief 回退成 user_request）时只写一次。长期位读根节点 `metadata.continuous` 唯一真值（`SQLiteTaskStore.map_task_root_continuous` 批量读），不是任务行上的副本。错误读数只算 `task_error_logs.kind='failure'`，按任务批量取（`count_task_error_logs_by_task`）；行尾在 >0 时给 `｜ 错误：N（M 个节点）`。 | 状态标签如实分档：in_progress 且 paused 标 `进行中/暂停`、连续任务空闲标 `待命`——paused/待命任务并没有真在跑，转述时不得当作运行中任务。「某会话查不到其它会话的任务」是默认口径而非数据丢失，先确认调用是否带了 `scope=global`。任务大厅 REST `GET /api/tasks` 的外部 `scope` 整数契约不变，由 `main/api/rest.py` 映射到同一套过滤。 |
| `task_progress` | CEO/frontdoor 读一台任务的进度与节点树（资源工具 `tools/task_progress_cn`，正文由 `main/monitoring/query_service.py::view_progress` 组装）。返回带节点树时，结果**最上方**固定一句路由指引：想了解节点具体情况和有关信息就发消息问那颗节点而不是自己翻；要把一次整体改变（例如任务变更）传到多颗节点、而它们的父节点也需要知道时，投给那些节点的父节点，由它往下分发。 | 这句只在返回确实是进度体（首行 `Task status:` 且下面还有节点/活动行）时印——单行状态与 `Error: Task not found:` 原样返回，那时没有可问的节点。句子落在工具包装层而不是 `view_progress` 的字符串车道：内部读路拿到的字节不变。错误读数：头行在 >0 时给 `错误: N 条（M 个节点，最近 node:... @ ...）`，树行在 >0 时追加 `,错误:k`，正文末尾给 `错误原文: task_node_detail(task_id=..., node_id=...) → errors 段`；计数只算 `kind='failure'` 的行，诊断行不计。 |
| `perf_inspect` | CEO-only 普通候选工具（资源 `tools/perf_inspect_cn`，工具 id 就是 `perf_inspect`；先 `load_tool_context(tool_id="perf_inspect")`，或直接调用它——契约不在场时那一跳交回契约，下一跳起执行）。用途：读任务大厅顶部性能条背后的同一份数据，判断任务停滞是资源排队还是节点/工具逻辑造成。参数 `mode` ∈ `window`（默认，只读降采样历史）/ `live`（当前 worker 快照 + 同一窗口历史），`window_minutes` 1-1440（默认 10）。返回有界文本报告：档位区间与 `restricted_share`、工具/节点队列等待、CPU/内存/磁盘、库层写等待与事件循环延迟、采样空档、最多 40 行的序列。数据源、采样节拍与聚合口径的唯一契约见 `runtime-overview.md`「Worker Performance History」。 | 不进 fixed builtin：停滞判读是低频排障动作，常驻会挤占 provider `tools[]` 前缀稳定性，代价是起手多一轮 load。`allowed_roles` 只含 `ceo`，执行/验收节点拿不到它（不暴露资源排障能力到每条子任务上下文）。报告里的 `Samples=0` 与采样空档只表示"没有记录"，不得转述成"当时没有压力"；窗口超过 24h 保留期时读到的是空区间而非错误。 |
| `process_kill` | 普通候选工具（先 `load_tool_context(tool_id="process_kill")`，或直接调用它拿契约；不进常驻 `tools[]`）。只停 `exec background=true` 起的进程：`pid`（或批量 `pids`）必须来自那次 exec 结果的 `pid`，且属于当前 scope（CEO 会话按 `session:<session_key>`，执行节点按 `task:<task_id>`，条目 `node_id` 必须等于调用节点；空 `node_id` 的 legacy 条目放行一次）。单 `pid` 返回一条裁决；`pids` 去重后逐项独立裁决，一个失败不短路其余项，`results` 每项与单 pid 同形，顶层 `ok` 仅在全部终止时为 true，`status` 取 `terminated`（全成）/ `partial`（部分成）/ 同一失败原因（全败）/ `failed`（混合失败原因）。单条裁决带 `status`（`terminated` / `already_exited` / `identity_mismatch` / `not_owned` / `kill_failed`）、`purpose`、`cmd`、`log_path` 与被终止进程的 `log_tail`；任一 pid 因 `not_owned` 等被拒时附本节点台账（含 legacy 空归属，有界，只出一份）。 | 归属登记表是 `g3ku/runtime/owned_processes.py`，条目落数据根 `owned-processes/`（每个进程一个 json + 一个日志）。三条硬规矩：**scope 隔离**（跨会话/跨任务的 pid 等于没登记；节点内再按 `node_id` 收窄）、**`create_time` 身份校验**（PID 复用不会被误杀）、**只向下杀树**（`kill_process_tree_pid`，祖先不可达）。`allowed_roles` 默认 `ceo` + `execution`，验收/巡检拿不到。裸 shell 的终止形态仍被宿主进程保护拒绝——本工具是那条车道的唯一出口，不是绕过它的后门（见 `operations-and-maintenance.md`「任务执行了全局进程清理 / Web 与 worker 同时退出」）。生命周期三处回收：会话清空回收该 session scope、任务终态回收该 task scope、运行时启动把 `owner_pid` 已死的条目改写成 `.notice` 并由服务启动消费。 |
| `content_describe` / `content_open` / `content_search` | `content_open` / `content_search` 是两条车道的 fixed builtin（同在 `CEO_FIXED_BUILTIN_TOOL_NAMES` 与 `NODE_FIXED_BUILTIN_TOOL_NAMES`），常驻可直接调用、不消耗普通候选选择预算；`content_describe` 是普通候选工具（先 `load_tool_context(tool_id="content_describe")`，或直接调用它拿契约）。三者是同一 content navigation 契约的三个入口：`artifact:` 外部化内容引用优先传 `ref`；本地文件优先传绝对 `path`；`path` 不接受 `artifact:`（塞进 `path` 会返回 path-mode 错误）；`path` 只接受**单个已存在文件**：目录按 `path is not a file` 失败，文案自带两条出路（列目录走 `filesystem_stat`、跨文件正文检索走 `exec`）。这条目录口径必须同时住在三处——`path` 参数描述、该工具自己的 toolskill、错误文案本身——只写其中一处时，另两个工具的调用方要重试同一目录才学得到，因此改一处必须三处同改（`tests/test_content_path_mode_copy.py` 钉住三份同时在场）。组合目标结果里失败的一侧只落在 `targets.ref` / `targets.path` 的内层 `error`，顶层仍可以是 `ok: true`，判读目录误用按内层而不是顶层状态；`content_search` / `content_open` 同时收到 `ref` 和 `path` 时分别尝试两个目标并返回组合结果，一侧失败不覆盖另一侧成功结果。artifact content ref 的规范形态是单前缀 `artifact:<hex>`（artifact id 本身即 `artifact:<hex>`，ref 与 id 同形）；历史双前缀 `artifact:artifact:<hex>` 仍按同一 artifact 解析，两套形态可互换。ref 由系统分配，模型必须原样使用任务终态事件、任务/节点详情或先前 content 工具结果中给出的 ref，不得猜测或改写 artifact id；artifact 未命中时错误文案会显式提示这一点。 | `content_open` 的 agent-facing 寻址参数是两族数值选择器：1-based 行范围 `start_line` / `end_line`，以及 1-based 字符偏移 `start_char` / `end_char`（单行/超大内容按字符分页）。两族同时在场按固定优先级取行寻址：字符族被丢弃，回执顶层带 `selector_conflict`（`{"used": "line", "discarded": {"start_char": …, "end_char": …}}`），回执其余字段与一次正常行模式调用同形；非冲突调用不带这个字段。行优先的依据是行模式对首行超限已有字符兜底（更小摘录 + `start_char` 续读指引），运行时不按窗口大小猜意图；只给字符族、只给行族或都不给时行为不变。`around_line` / `window` 只保留在 content navigation service 层，模型面载体不出现这两个名字，出现在 service 层不算 split 契约回退。图片 reopen 仍走 `content_open` 本身：成功结果返回结构化 payload（`content_kind=image`、`multimodal_open_pending=true`、`runtime_image_target`），其中 `multimodal_open_pending` 是运行时识别"这是一张待附带的图"的机器闸门字段，模型面的语义由 `summary` 承担——它逐字写明像素随**下一次请求**到达并贴在该请求末尾、以及读不到时在那跳之前再 `content_open` 同一路径；回执里不留"pending / 稍后"这类会被模型读成"这一跳没有图"的措辞；是否允许取决于**这一发落到的那颗模型**的 `image_multimodal_enabled`（判据与装配层、咽喉点同源，见 `web-and-admin.md`「Image Upload Gating」），判为收不了图时返回点名该配置的 `当前模型配置名称是(xxx)没有勾选多模态能力因此无法打开图片…`，文案给出的出路只指向**本会话**的模型选择并明写不要为此改全局模型链（模型可见文案里的动作指引就是写路径，泛指"换配置"会被模型当成改全局 CEO 链的指令）；历史上下文里的图片 `path` / `ref` 是 reopen 入口；`image_retention.enabled` 开启时已打开的图由会话台账在后续请求里持续重展开直到按预算退休（机制见 `web-and-admin.md`「Image Upload Gating」），关闭时重新查看像素需再次调用。path 形态的图片目标与文本目标共用同一存在性校验：路径不存在或不是文件时直接返回 `ok:false`（`path not found: …` / `path is not a file: …`），不返回 `ok:true` + 待附带承诺——路径写错必须在当轮就以工具错误回到模型手里。真正读字节的时机在下一次请求的图像 overlay 构造处，而那一点在工具错误道之外：那里抛出的异常不会变成 `Error executing <tool>` 结果，会一路撞到节点执行的兜底 except 并把整个节点转成 error-pause，同时待附带队列只是请求期局部状态、不落帧，resume 后图片静默丢失而模型手里仍留着那条 `ok:true`。所以 overlay 按单张图降级：读失败（缺文件、非文件、不可读）在该图位置放一条 `[图片 <display_name> …未能附带]` 文本说明并跳过，其余图片照常附带。frontdoor 道额外把超过 5 MiB 的目标图压缩到上限以内（先降 JPEG 质量、不够再降分辨率），压不进上限时同样跳过该图并附文本说明。单张图问题不中断整轮、不波及后续轮次。图片目标在开图闸门处还要过 `g3ku/runtime/image_admission.py` 的本地准入（真解码、png/jpeg/gif/webp 白名单、最小单边、2000px 单边 / 4MP 总像素、5 MiB 字节、可选 sha256），字节/像素超限先做确定性归一化（只作用于请求投影、原文件不动），修不好才返回 `ok:false` + `invalid_reason` + 绝对路径与原因文案；SVG 即使 MIME 以 `image/` 开头也拒。准入结果按路径+mtime+size 进程内缓存，不每跳重复解码。`content_open` 节选与 `content_search` 结果的 inline 守卫只量正文 `excerpt` 字符、不计元数据：正文超过当次模式上限（行模式 16000 / 字符模式 128000）才外置为新 artifact，模型只拿到 summary + ref（超大结果以 content envelope 出现在上下文里属于预期交付）。元数据不计入正文上限，避免“节选 + 元数据”合计撑过闸门被误外部化、触发打开→外部化→指回原 ref 的循环。`content_open` 节选按字符上限行对齐取整：行模式上限 `OPEN_EXCERPT_CHAR_LIMIT`（16000）、字符模式上限 `CHAR_MODE_OPEN_CHAR_LIMIT`（128000），只回显完整行、不在行中途截断；未传寻址参数时从第 1 行起按上限行对齐读取（小文件一次读全）。单行超长内容走行字符兜底：截断到上限并提示改用 `start_char` / `end_char` 分页，MB 级单行文件提示改用 `exec` 定向提取，绝不把整行内联进上下文；显式 `start_line` / `end_line` 区间仍受 `MAX_OPEN_LINES`（200 行）span 约束。 |
| `filesystem_*` | 两条车道的 fixed builtin（同在 `CEO_FIXED_BUILTIN_TOOL_NAMES` 与 `NODE_FIXED_BUILTIN_TOOL_NAMES`），常驻可直接调用、不消耗普通候选选择预算。每个变更工具各是一条独立的治理记录，也只以这些名字被调用与授权：`filesystem_write`（整文件“创建或替换”）、`filesystem_edit`（单文件文本区域替换，契约见下一行）、`filesystem_copy` / `filesystem_move`（`operations=[{source, destination}, ...]`）、`filesystem_delete`（`paths=[...]`）、`filesystem_propose_patch`。`copy` / `move` / `delete` 是路径级批量操作，变更单位本来就是整个文件系统对象路径，不采用文本区域定位契约。每条记录的资源 uri 是 `negi://resource/tool/<tool_id>`（写侧只出这个方案名，已沉淀在转录与工具结果里的 `g3ku://…` 继续按同一规则识别）。 | 授权按被调用的那一条工具判（`filesystem_write` 的 `allowed_roles` 只管写）。所有路径必须绝对路径，并先经过现有 workspace policy（拦截系统临时目录与 legacy `tmp/`、`.g3ku/tmp`；`tools/` 只放行 resource.yaml/main/toolskills 注册内容；`tmp_*` / `temp_*` 前缀命名——含点前缀 `.tmp_*` / `.temp_*`——以及日志、压缩包、下载产物等临时工件必须落在 temp_root（runtime 注入的 `task_temp_dir`，缺省 `<数据根>/temp`）或 `externaltools/` 下）。目录 `copy` / `move` 只允许目标路径不存在；目录 `delete` 必须显式 `recursive=true`。不存在可调用的 legacy 兼容入口（如 `filesystem(action=...)`、`filesystem.search`、`filesystem.open`）。 `filesystem_stat` 是目录清单与度量的归属工具（`paths` 收到目录时返回 `entries` 与整树聚合），它只列与量、不搜文件正文；content path 模式拒绝目录时给出的两条出路里，列目录归它，跨文件正文检索归 `exec`。 |
| `filesystem_edit` | 模型可见契约是**平面必填字段对**：`path + old_text + new_text`，不含任何 object 字段。`old_text` 须逐字节匹配且唯一，用相邻行扩到唯一为止；`new_text: ""` 即删除该区域。定位方式只有这一条车道，因此没有 `by` / `mode` 判别器、也没有“车道互斥”的散文约束。成功文本回显被替换的行区间（`resolved lines N-M`），调用方不必重读文件即可确认改在了哪一段。 | 校验面 `parameters` 有意宽于模型面：`target.by` ∈ `exact_text` / `anchor_pair` / `line_range` 与 `mode + old_text/new_text`、`mode + start_line/end_line/replacement` 仍是可执行车道，历史转录与 adapter 形状继续可跑（`anchor_pair` 车道因此仍然存在，只是不向模型曝光——模型面没有 object，就不存在“把替换文本塞进定位器对象”这个错法）；判定 legacy 类别前先剥离对侧车道的占位值（`start_line=0` / `replacement=""` 等）吸收自动填充噪声，但 `target + legacy 字段` 不是受支持组合。模型面不出现 object 字段的原因：provider schema 管线无法表达互斥与条件必填（组合关键字会被压平），所以定位变体只能拆字段车道或拆工具，不能靠散文约束。重复提交同一编辑安全：`old_text` 已不在文件而 `new_text` 唯一在盘（锚点车道为区域已等于 `new_text`）时返回 `Already applied:` 且不写文件，属成功车道；`main/runtime/recovery_check.py` 判定“结果丢失但磁盘已生效”用同一条判据。`load_tool_context` / `get_tool_toolskill` 的参数摘要与示例只渲染模型面。 |

#### CEO/frontdoor 常驻内置工具行

| 工具 | 当前契约 | 边界 |
| --- | --- | --- |
| `silent` | CEO/frontdoor 专属的常驻内置控制工具：调用它 = 本轮不向用户投递任何回复，同时把正文留在上下文里（参数 `reason` 必填，`subject` / `superseded_by` 可选，三者都进转录行元数据供审计与后续轮次判读）。它是回合终态：同批其余工具照常执行完，随后直接收尾，不回模型。节点侧不暴露。合同与理由见 `runtime-overview.md`「3.3 静默回复（`silent` 工具）」。 | 常驻靠一条独立机制，不靠 `RESERVED_INTERNAL_TOOLS`，也不靠 `CEO_FIXED_BUILTIN_TOOL_NAMES`——那两个集合都只保证"已可见时排在本轮 callable 最前面"，**不具备注入能力**（`stop_tool_execution` 就是反例：它没有 `tools/<name>/resource.yaml`，也不在默认治理表里，因此根本进不了 exposure 名单）。它吃的是「3.1.1 为什么"常驻"需要独立机制」里那五处，当年"名单齐全而执行束缺实例"的实盘失败形状也记在那里。顺序上一律追加在真实能力之后，两条路径同一位置口径。它恒可调用，不受任何前置动作约束；这条豁免同时写在提示词里（`ceo_frontdoor.md` 的静默条目与契约的 `silent_help` 都点名"静默不需要前置动作"），否则模型会为静默一轮白跑一次工具轮。名字出现在 callable 名单时，契约另渲染一行 `silent_help:` 告诉模型何时用它，并说明"静默没有文本写法"——措辞里刻意不重提被禁的字面串：在纠正里拼写它等于把它送回模型上下文（`runtime-overview.md`「3.3 静默回复（`silent` 工具）」）。 |
| `show_sticker_category` | CEO/frontdoor 固定内置的贴纸选图工具（资源 `tools/show_sticker_category`，没有 toolskill）。参数 `pack` / `category`（`_` 前缀的隐身分类拒绝）；把该分类**已注册**图片拼成一张每格带序号徽标的拼图，以与 `content_open` 同形的 image payload 交付，图只附在**本轮下一次请求**。模型看到后在同一条回复最后一行写 `[[sticker:<包>/<分类>/<序号>]]`；当前会话模型未勾多模态时返回点名该模型配置的提醒，并指引改用类别语法 `[[sticker:<包>/<分类>]]`。 | 常驻在 `CEO_FIXED_BUILTIN_TOOL_NAMES`：选图是回合内动作，走候选车道时第一次调用只交回契约、不渲染拼图，等于每次精确选图都白跑一轮模型请求。拼图按已注册列表做内容哈希缓存（`.g3ku/sticker-sheets`，不写 `stickers/` 目录，否则会被扫成表情包），`rerun_safe=true` 的重放只复用缓存。受限档默认集合包含它（渲染缓存，不碰用户文件与网络，见 `sandbox-execution-plane.md`「受限档」）。 |
| `list_sessions` / `register_stickers` / `task_failed_nodes` / `task_node_detail` / `view_message_history` | 前门查询与展示类常驻内置（同在 `CEO_FIXED_BUILTIN_TOOL_NAMES`）：这五颗资源没有 `toolskills/SKILL.md` 正文，候选车道投递的契约只带参数表、`content` 为空，起手那次 load 拿不到说明却照样占掉一轮模型请求，因此按常驻直接调用。`view_message_history` 在清单里显式声明 `toolskill.enabled=false`；其余四颗按默认视为带 toolskill，`tools/<id>/toolskills/SKILL.md` 缺件只在注册时记一条 warning，不判待修复、不影响可调用性。 | 这五颗的常驻只作用于前门名单；它们在节点道仍按契约块在场判定（不在 `NODE_NEVER_CONTRACT_TOOL_NAMES` 里），否则带 toolskill 的资源工具会在节点上成批失能（D13）。`allowed_roles` 各自决定可见性，常驻不改变授权。漂移由 `tests/resources/test_ceo_resident_query_tools.py` 钉住：名单成员、节点道不豁免、零契约块仍进前门 callable 三条。 |
| `time` | 读当前时刻，**零参数**。返回 `now`（本地墙钟）、`utc`、`epoch_ms`、`weekday`、`utc_offset`，正文全英文。两条车道共用同一份实现（`g3ku/runtime/wake_clock.py`，只依赖标准库——它被 web 与 worker 两侧读，不能 import `main.runtime`）。它是模型唯一的"现在几点"来源：绝对时刻从这一发读数取，不靠对别的字段做心算。 | 同参重复调用是正当动作（核对时钟、跑完一次长工具后再看时间），所以它是 `PROGRESS_NEUTRAL_TOOL_NAMES` 的唯一成员：`main/runtime/react_loop.py` 的跨回合熔断与 `main/runtime/node_watchdog.py` 的 `repeated_identical_tool_call` 都跳过它，并且它**不算进度**——只看时钟的节点照样该被判失速。判据见本文「8. Duplicate Tool Call Guard」。`rerun_safe=True`（纯读，恢复车道可自动重放）、带 `hide_universal_timeout_parameter`、进 `_NO_CONTRACT_SIGNAL_TOOL_NAMES`。 |
| `schedule_wake` | 给自己设**一次**唤醒：`note` 必填，时刻二选一——`after_seconds` 或未来的 `at`（`at` 抄 `time` 的读数；读侧容忍 ISO、`YYYY-MM-DD HH:MM`、epoch 秒/毫秒，裸日期按本地时区）。设闹钟**不停回合**（停靠另有出口 `enter_wait`），到点收到一条带着自己 `note` 与当前时刻的通知。重设只替换自己那条待触发的闹钟，一条车道上最多一份。 | 后端按车道分叉、模型契约同一份：节点落 `task_node_timers`（一节点一行，worker 侧每 5 秒扫一次，到期经 `deliver_node_message` 投一条 `wake_timer` 系统消息，所以暂停/终态/去重语义全部复用信箱那条道，见 `main-task-runtime.md`「节点信箱与唤醒」）；前门落会话自己的 cron 一次性 `at` 任务（见 `heartbeat-system.md`「Cron Reminder Contract」）。时钟到点而节点停靠⇒通知照常入箱并唤醒；节点被操作员暂停⇒只入箱不叫醒，暂停位仍归操作员。 overdue 到点的正文自带"晚了多久、先重新对钟再按原计划推日期"。`at`/`after_seconds` 的互斥形状住在函数级 `description`（provider 边界剥掉参数级描述，只有函数级送达模型）。它带 `rerun_safe`，理由是可证明的那一种而不是"看起来无害"：两条车道的写点都是"每个调用方至多一份待触发唤醒"的 upsert / 按名替换，重放只会换掉同一份，不会排进第二次（判据归 `tool-hydration-and-callable-chain.md`「工具可重放声明」）。同 `time` 一起进 `_NO_CONTRACT_SIGNAL_TOOL_NAMES`：两颗都没有 toolskill，请求视图里永远不会出现它们的契约块，因此不能当"契约在场"的读数用。 |

### 3.1.1 为什么"常驻"需要独立机制

`fixed builtin`（不参与候选挑选）与"恒定 callable/visible"（一定进 provider `tools[]`）是两件事，容易混为一谈：

- `CEO_FIXED_BUILTIN_TOOL_NAMES` 与 `RESERVED_INTERNAL_TOOLS` 的作用点都在**已经可见**的名单内部：`_callable_tool_names` 把其中可见的名字排在**本轮 callable 最前面**（先 RESERVED 再 FIXED，然后才是契约在场的名字），所以它们不进取予候选行；同一对集合又把它们从在场读数里剔掉（`CEO_NEVER_CONTRACT_TOOL_NAMES` / `NODE_NEVER_CONTRACT_TOOL_NAMES`），免得常驻名被当成"本轮靠契约块进来的"。两者都会跳过不在 exposure 名单里的名字。
- 让一个不在 `tools/` 注册表里的工具恒定出现，名单只有一份——`main/runtime/tool_names.py::SYNTHETIC_RESIDENT_TOOL_NAMES`（当前是 `silent` / `time` / `schedule_wake`），而**读它的落点有五处**，加一颗新常驻工具就是把名加进元组后逐处核对：
  ① 两条车道各自的**工具对象字典**：前门在 `_frontdoor_execution_bundle` 里就地构造合成实例（同时进 `all_tools` 与 `declared_tools`），节点在 `NodeRunner._build_tools` 里注册实例。两处都不查注册表，所以注册缺失不会悄悄把条目丢掉。
  ② `ALWAYS_CALLABLE_INTERNAL_TOOLS`（`g3ku/runtime/frontdoor/message_builder.py`）——唯一不看 exposure 的 callable 追加名单。
  ③④ 前门 callable 名单与 runtime-visible 名单各自的恒定点名。
  ⑤ provider `tools[]` 的钉住名字与按名取参数表的声明面。
  反方向还有一处**减法**：按名从 registry 取实例的那份名单要把它们剔掉（对象在束里，不在注册表），否则排障视图里全是空转取实例。另有两个集合因为 import 方向拿不到那份正本（`base → tool_visibility → main.runtime…` 会绕回 `base` 成真循环），各自保留字面量副本——`g3ku/runtime/tool_visibility.py::_NO_CONTRACT_SIGNAL_TOOL_NAMES` 与 `g3ku/runtime/tool_error_guidance.py` 的"无需加载"文案名单——漂移由 `tests/resources/test_reuse_args_surface.py` 逐名钉红，不靠人记。

少一处的症状分成两类，都不会指向注册环节：名字没进任何名单 ⇒ "模型从不使用它"；名字进了 callable/visible 却没进对象字典或 `tools[]` ⇒ "调了就报错"。实盘两种形态都出现过——`silent` 曾在名单齐全而执行束缺实例时被回成 `Error: tool not available: silent`（名字可见 ≠ 对象可解析），时钟那条则是完全没有曝光面时模型只能心算时刻或用 `exec` 问系统时间。契约测试：`tests/resources/test_frontdoor_silent_tool_exposure.py` 与 `tests/resources/test_frontdoor_time_wake_resident_tools.py` 逐处钉前门五处，节点侧由 `tests/test_node_time_and_wake_tools.py` 钉注册与持久化。

### 3.1.2 内容检索的流式后端（ripgrep）

`content_search` 的目标按体积分两条车道（`g3ku/content/navigation.py` 的 `search()` 分发，后端在 `g3ku/content/rg_backend.py`）：

- **≤ `rg_search_threshold_bytes`（默认 1 MiB）**：整读实现，行为与既有口径逐字节一致。
- **> 阈值**：定位目标（不读正文）→ 流式预检 → 用 ripgrep 的 `--json` 事件流搜索，命中行文本直接来自事件流。payload 键集合、行号栏、`preview` 截断、`requires_refine` 语义与整读实现同形。
- **不进流式车道**：gzip artifact（必须解压）、图片 MIME、UTF-8 预检失败（二进制占位/字节通道）、超过 `rg_search_max_bytes`（默认 256 MiB，报独立的 streaming limit 错误）。

预检（`preflight_text`）在一次流式解码里产出与 `read_text` + `splitlines` 完全一致的读数，是两条车道 payload 相等的根据：

- universal newlines：`\r\n` / `\n` 归一，`char_count` / 内容字节数按归一后文本算；**裸 `\r` 拒绝**（rg 不把它当行分隔，行号会错位）。
- 行数公式与 `str.splitlines` 对齐；BOM、`\v \f \x1c-\x1e \x85 \u2028 \u2029`、单行超过 4 MiB 判不适用。
- 大小写折叠差集：`İ`(U+0130) / `ı`(U+0131) 与 `i`/`I` 的互相匹配只在 CPython 侧成立（UnicodeData 简单映射 vs CaseFolding），目标或查询里出现这两个字符即回退。

rg 调用是固定 argv：`--json --no-config --no-ignore --text --crlf --no-messages -j 1 -i --max-count limit+1`。`--no-config` 隔离用户配置，`--text` 让含 NUL 的合法 UTF-8 可搜，`--crlf` 让 `$`/`.` 与归一后行内容对齐，`--max-count` 按**命中行**计数（一行多条 match 事件按 `line_number` 去重）。正则降级顺序对齐 Python 实现：默认引擎 → `--pcre2` → `-F` 字面量；单次调用 30 s 超时并杀进程树。

回退矩阵：rg 缺失、超时、预检不适用、正则三个引擎都编不过 → 整读实现；> 8 MiB 的目标在原整读实现里仍报 `CONTENT_SIZE_LIMIT_HINT`。≤ 阈值的目标永远走整读实现，不承担 rg 的进程启动成本。工具层把 `search` 放进 `asyncio.to_thread`，大目标搜索不阻塞事件循环。

配置面：`ContentToolSettings` 的 `rg_search_threshold_bytes` / `rg_search_max_bytes` / `rg_path`，经 `tools/content_search/resource.yaml` 的 `settings:` 下发；`bins` 保持为空——rg 是可选的加速器，不是工具可用性前提。二进制由安装器分发到用户 bin 目录（`~/.local/bin`），解析顺序为显式 `rg_path` → `PATH` → 安装器落点兜底（详见 `operations-and-maintenance.md`「安装器与外部二进制分发」）。沙箱内的 `content_search` 由 `g3ku/sandbox/router.py` 独立实现，不走这条车道。

### 3.2 candidate tools

候选工具是“本轮推荐给 agent 的具体工具列表”，默认可见但不可直接调用；需要先 `load_tool_context(tool_id="...")`。来源链路：资源注册表 → RBAC 过滤 → 检索/排序 → 节点上下文选择。

当前选择规则：

- `candidate_tool_names` 的上界是 RBAC 治理可见集，**不是**本轮已构建的可执行对象字典：候选 = 治理可见工具 −（本轮 callable ∪ 已提升）。候选生成只做一次集合差。`candidate_skill_ids` 与它同一语义。
- 由此得到一条必须成立的三态划分：任一治理可见的工具在任一时刻恰属于「本轮契约在场、直接执行」/「本轮不在场、调用即交回契约」/「不可见（RBAC 关闭或 repair-required）」之一。第四态（名字看得见、调用既不通也不给契约）才是合同被破坏，排查路径见 `context-and-cache-troubleshooting.md`「节点侧排查要点」与 `tool-hydration-and-callable-chain.md`「契约在场与 callable」。
- 普通候选数量由 RBAC 可见工具决定，节点与 CEO/frontdoor 都不截断、不排名。
- 候选集与候选顺序只由集合差决定：两条车道都按治理可见集的原有顺序给出，不按 query 增减意图权重、不打分。写意图 query 下 `agent_browser` / `process_kill` 出现在候选里，是因为它们在可见集里且尚未提升，不是因为被排序提前；`exec` 与 `filesystem_*` 是固定 builtin、常驻 callable，所以任何意图下它们都不进取予候选。唯一还按 query 排序的地方是 `load_tool_context(search_query=...)` 的搜索面（`runtime_service._search_visible_tools`），它是搜索结果的排序，不参与候选生成。

加载门控：

- 精确 `tool_id` 加载对两类 concrete tool 开放：当前 canonical `candidate_tool_names` 中的，以及当前 `rbac_visible_tool_names` 中仍然 surfaced 的，都可以读取 toolskill / 参数说明。`load_tool_context(search_query=...)` 维持可见工具搜索路径，不是枚举所有 RBAC 可见工具的 API。两条加载门禁都有同一条实时回退：工具与 skill 的候选/可见快照未命中时，回退查询实时治理可见集（工具 `list_visible_tools`、skill `list_contract_visible_skill_resources`），命中即放行到服务层加载——这条回退让任务运行中途新注册的资源（如 `skill-installer` 在节点运行中装入的、addtools 装上的 MCP 工具）对当前车道立即可判定，RBAC 与 repair-required 语义仍由 `load_tool_context_v2` / `load_skill_context_v2` 强制；两边都未命中才返回门禁错误，该错误因此只表示"未注册/不可见"，不表示快照滞后。
- 工具只有一类：可执行资源，`main/tool.py` 必须存在。第三方能力的本机安装放在 `externaltools/<tool_id>/`，由 `exec` 或某个工具的 handler 驱动；声明 `tool_type: external` 的清单在发现阶段就被拒，错误文案点名两条出路（包成工具、或改成 skill）。把外部 MCP 服务接成工具的合同归 `skills/add-tool/references/mcp-client-tool.md`，本文件不复述。`install_dir` 仍被读取，但不属于任何清单要求：它只用于删除一条陈旧记录时连带收走它的安装目录。
- 门禁与"不可用"类错误文本必须自带可判定信息，不能把模型推回猜名字：`load_tool_context` 的候选/可见门禁拒绝要枚举它自己要求的那份名单（`本轮候选工具：…` / `本轮候选技能：…`，有界上限、超出只报总数）；被拒名字若是该 `actor_role` 的 fixed builtin（`exec` 等常驻内置工具，本就没有 toolskill），先答"无需加载即可直接调用"再说别的——模型常把常驻工具当候选去加载。`tool not available` 要区分「本轮只是候选、尚未水化 → 先 `load_tool_context`」与「既不可调用也不在候选里」，并分别给出动作与两个名单。三条渲染入口共用 `g3ku/runtime/tool_error_guidance` 的 `availability_hint` / `no_load_needed_hint` / `format_name_group`，各调用点不自拼名单。
- `load_tool_context` 只做一件事：把该工具的契约块送进上下文。它不跑入参校验、不落暂存、不"提升"任何状态——对已经 callable、契约已在场、fixed builtin，或当前仅 RBAC 可见但不在 candidate 里的 direct-load lane，它都只是 read-only toolskill 加载。
- 例外：运行时还有一条免模型的复开提醒——`exec` 结果的交付被切割时，运行时在这条 exec 结果尾部注入一句续读指引，指向同为常驻内置的 `content_open` / `content_search`。触发判据、文案形状与幂等见 `tool-hydration-and-callable-chain.md`「交付被切割时的复开提醒」。
- 节点的可执行对象字典（`_tool_provider` 交付给执行循环的 `tools`）按治理可见集兜底构建，frame 里的候选被写成空时也不塌缩。这一条与上一条是一对：候选决定"能不能被提升"，对象字典决定"提升后能不能真被解析执行"，两者各自按治理可见集取上界，才不会出现"名字可见却调不动"。
- repair-required 资源从普通候选中剥离：工具进 `repair_required_tools`（不进 agent-facing `candidate_tools`，也从在场判据里剔掉，所以永不进 callable），skill 进 `repair_required_skills`（机器状态，留在合同 payload 里供诊断；渲染行已从尾块删除——skill 待修复的信号由 `load_skill_context` 的 repair 载荷承载）。这些列表不影响 provider-facing `tools[]` 变化。
- `requires` 是可用性硬探测：skill 查 `tools` / `bins` / `env`，tool 查 `tools` / `bins` / `paths` / `env`。`requires.tools` 在两侧都按已发现工具名比对，缺失即 `available=false` + `missing required tools`；定向刷新在算出本轮工具名全集后对本次重建的 tool descriptor 复核同一项，`requires.tools` 命中本轮变更的工具会被连带重建，依赖链按不动点展开。

exec 与 memory 工具：

- 部分工具同时是资源支撑与固定内置（CEO 的 `exec` / `content_open` / `content_search` / `memory_update` / `memory_note` / `memory_search` / `show_sticker_category`，节点的 `exec` / `content_open` / `content_search` / `memory_update` / `memory_note` / `memory_search` / loader tools），通过 fixed-builtin 路径直接可调用。
- `exec` 除 RBAC 外还有一条契约轴：surfaced 工具 `exec` 可携带持久化 `metadata.execution_mode`；`governed` 保留 exec 侧守卫，`full_access` 移除 exec 侧 read-only / 路径 / 安全检查，但不绕过 Tool Admin 启用状态与 RBAC。当前模式的权威暴露位置是运行时工具合同 / `load_tool_context` payload。governed 内部分两层：**路径监禁层**（temp/系统路径策略与工作区边界）永不可豁免；**命令形态层**（只读约束 + 破坏性命令黑名单，黑名单默认开启）命中后有两条放行通道——命令白名单豁免（归一化锚定模板匹配，作用域 all/ceo/tasks）或操作者审批（管理端 `/resources/tools/exec-*` 端点裁决；审批请求持久化于 governance sqlite，执行进程轮询等待、web 管理台裁决，天然跨进程；等待到期自动拒绝，时长可配置，近窗连续未获批的同命令快速拒绝防刷屏）。形态层的命令起始锚点按「语句起始」匹配，换行与 `;` `&` `|` 同等算语句分隔（正则带 MULTILINE，行首缩进不算豁免），所以 `Get-Content a\nremove-item b` 这类分行写法不会绕过守卫；改这些锚点时必须同时保持只读约束与黑名单两条判据。白名单与审批的裁决权只在管理端，模型侧无任何自我豁免参数。**另有不可绕过的宿主进程完整性边界**：`exec` 在进入 execution mode、白名单和审批判定之前，拒绝常见的进程终止表达（PowerShell `Stop-Process`/`Spps`、Windows `taskkill`、POSIX `pkill`/`killall`/`kill`、Python `os.kill`/`signal.kill`，以及 WMI/CIM terminate/delete 等）；该边界在 `full_access`、白名单和审批下仍生效。只读 `Get-Process` / `ps` 等检查允许。它是命令形态防护，不是 OS 沙箱；允许任意 native code、动态解码或外部二进制时，仍必须用独立 worker/container/低权限账户隔离。`exec` 自己启动的子进程应通过 `timeout_seconds`、任务 pause/cancel 或进程树收尾机制清理，不应让任务按 PID/名称清理宿主。
- `exec` 是发现/探测工具（目录结构、文件名搜索、环境检查）；具体本地文件正文证据应来自 `content_open(path=..., start_line, end_line)`。`exec` 的 agent-facing payload 按内联额度交付：捕获到的正文不超过 `_EXEC_INLINE_CHAR_LIMIT`（5000 字符）时**整篇**放进 `head_preview`，`tail_preview` 只承载运行时指引；超限时 exec 不做任何切割——整篇留在载荷里，由工具结果的统一外置闸门（`content.navigation.INLINE_CHAR_LIMIT` = 6000，按序列化长度判）把它换成信封：信封带 6 行 / ≤800 字符预览、成败标注与 `content_open(ref=...)` 指引，正文一字不丢地存在 artifact 里。额度必须落在通用闸门之下，否则 exec 自己凑齐的整篇会被信封缩回 800 字符。`output_truncated` 是"本次没有整篇交付"的读数；它与 `stdout_truncated` / `stderr_truncated`（64 KB 捕获环有没有丢中段）不同源——正文短于捕获环但超出内联额度时只有前者为真。捕获环只保头环与尾环各 64 KB，中段字节在捕获时就从内存删除。为了让中段可取回，exec 从第一个 chunk 起把原始字节 tee 到数据根 `exec-tmp/<scope sha1>/` 下的中转文件；环真丢过中段时把该文件流式登记成 artifact，并在载荷里声明 `full_output_ref` 与全量的行数/字符数/字节数，投递道据此让信封 ref 指向**全量**，而不是另存一份头尾拼接。中转文件在登记后删除；未超捕获上限时环里已是全量，不登记也不留文件。全量文件自身有 64 MiB 上限，超限停止写盘并如实标注。登记失败或档位不允许写数据根时退回原语义：正文中间插「…（超出捕获上限，中段未保留）…」，不声称有全量。信封契约、三态文案与导航整读上限见 `tool-hydration-and-callable-chain.md`「外置工具结果信封」。节点反复用 `exec` 提取源码片段时，应把引导转向 `content_open`；运行时代模型完成那次转向的机制见 `tool-hydration-and-callable-chain.md`「交付被切割时的复开提醒」。
- `exec` 解码子进程 stdout/stderr 优先 UTF-8，Windows 上先回退宿主首选代码页再替换字节；Windows 子进程 Python 命令注入 `PYTHONIOENCODING=utf-8`（只稳定 Python traceback / `print()` 输出，不改变 RBAC 或 `execution_mode`）；文件系统校验命令等子进程车道共用同一输出解码 helper——某条 Windows 路径仍乱码时，先确认它是否走了共享 subprocess-text helper。Windows 上起 PowerShell 5.1 时还要在 `-Command` 前拼一段预置（`_WINDOWS_UTF8_PRELUDE`）：把 `Get-Content` / `Select-String` / `Import-Csv` 的默认编码设成 UTF-8，并把控制台输出与 `$OutputEncoding` 统一到无 BOM UTF-8。5.1 在文件没有 BOM 时按系统 ANSI 代码页（简中 cp936）读，UTF-8 文档在**读入阶段**就成串成乱码，而那一串本身是合法 UTF-8，输出侧的解码 helper 无从察觉——乱码归读入层修，不归解码层。预置只认字符串 `'utf8'`：5.1 的 `-Encoding` 是枚举参数，传 `Encoding` 对象会绑定失败并静默退回旧行为。写文件编码不进预置（5.1 的 `utf8` 带 BOM，落盘统一走 `filesystem_*`），要按系统 ANSI 读旧文件时命令里显式 `-Encoding Default` 覆盖默认值。
- committed 长期记忆通过注入的 `MEMORY.md` 快照交付（**逐字节原样**：一条记忆一行 `YYMMDD:正文 (note: <句柄>)`，块里没有 id、没有来源标记，前门不替它做任何再派生，合同见 `runtime-overview.md`「Memory Runtime State」）；`memory_search(keywords, offset)` 是唯一的记忆检索工具：按关键词搜调用方读得到的退场记忆与普通 note，返回记忆正文、note 名与一个命中片段（两个板块各固定 20 条，`offset` 翻页）；`memory_note(ref)` 是按需详细记忆加载器，它同时解析 `memory/notes/` 的普通 note 与 `memory/index/` 的分类 note，参数收的是常驻块里那个句柄或 `memory_search` 返回的 note 名——前缀就是目录（`n` 普通、`c` 分类），裸真名同样解析得到。它在两条车道都属于恒可调用集合（见 `tool-hydration-and-callable-chain.md`「严格纯文本打回与固定内置集合」），用法要求写在工具自己的 `description` 里而不是前门提示词里——provider 边界会剥掉参数级 `description`，只有函数级描述送达模型，所以参数形状与"不要拼造名字"这类要求必须住在 schema，提示词只保留"回答前必须先查 note"这条行为要求；"什么时候必须打开"也写在函数级 description 里（回答长期规则、流程或规格之前先打开它指向的 note：常驻行只是入口，步骤、阈值、接口在正文里），与 `tools/memory_note/resource.yaml`、`tools/memory_note/toolskills/SKILL.md` 同写一份。取用面不设"本轮上下文里列出了该句柄才可打开"这类前置：常驻行里多数不带句柄，这种前置等于让"这行没句柄"读成"这里没有可打开的细节"，恰好在信息量最大的那些行上关掉入口；句柄有无是 `note_ref` 列的派生渲染，不是内容判断。形状那句话要写对：常驻行印的是 ` (note: <句柄>)` 这一整截，描述里说"照块上显示的原样传"就会让模型连标签一起交上来（实盘一个回合里 3/3 次读笔记全失败就是这么造的），所以 schema 明说传**标签后面那一段**、真名不带 `.md`；同时 `load_note` 对 `(note: <句柄>)`、`note:<句柄>`、`<真名>.md` 这三种照抄形状归一——与其赌措辞，不如在读侧容错。管理面 URL 门不做这种宽容，畸形 ref 在那里要响亮失败。节点执行/验收路径不注入额外记忆检索块。
- `memory_update` 是 CEO 唯一的记忆写入口，也是唯一的 queue-submit 记忆工具：`memory_update(content=..., scope=...)` 收自然语言（要记住、要修改、还是要忘记都写在这里）与必填的域参数 `scope`（`global`＝任何会话或任务都能复用、默认共享；`private`＝只有本会话或本任务用得上，分享出去或任务结束后就没有意义，如临时 id、地址、只在当前任务成立的临时方案），只请求记忆运行时稍后批处理，不在当前轮同步改写 committed 记忆，也不传记忆 id——常驻块里根本没有 id 可传。"这次调用只是提交，不能说已经记住/改好/删掉"这条要求住在工具自己的 `description` 里：它是每次调用都在场的形状，而前门提示词只写行为要求。实际改写/删除决策委托给带受限工具面的内部记忆 agent（不属于常规 agent-facing 目录，也不按 surfaced Tool Admin family 排查）；它把描述解析成当前常驻块的**行号**，并可能就实质影响该批次的行报告 `inspired_lines`。行号够不到已退场的记忆（它们已离开常驻块），那些记忆只能由 `memory_search` 按关键词取回，合同见 `runtime-overview.md`「Memory Runtime State」。

状态与显示层：

- 对 CEO/frontdoor，`candidate_tool_names` / `candidate_skill_ids` 属于 internal canonical state；暴露给模型的当前轮显示合同是一份运行时块：`frontdoor_runtime_tool_contract`，同一份里既装回合内常量（待修复条目、附件句柄、临时目录、执行策略），也装每跳重写的活状态（`denied_tools` 点名"带参数表但这一跳调不动"的名字），它排在请求体末位（`RUNTIME_APPENDIX_HEADINGS` 只剩这一个抬头，构建点 `g3ku/runtime/frontdoor/tool_contract.py`）。**候选工具整表与 callable 名单都不进尾块**：模型能发出的名字由 `tools[]` 承载，能不能真执行由它自己上下文里的契约块决定，"本轮真可调"因此不是运行时必须重印的一行（尾块若逐跳抄它，等于每跳重写一段身后全是存活正文的字节）；剩下两行都是"拦得住"的面——`denied_tools` 是带着参数表但无权限，`undeclared_candidates` 是能 load 但参数表还没进本次 `tools[]`。两条车道共用 `render_candidate_tool_line`，差集为空时整行不出现；装配路拿不到本次声明名单时退回渲全量并沿用 `candidate_tools` 标签——省略的前提是"可推导"成立，证明不了就宁可重复不可缺失。工具的说明文字由 provider `tools[]` 的 `function.description` 承载（同一请求里不抄第二份），附件处置文案与待修复信号的处置口径住在稳定提示词（前门 `ceo_frontdoor.md`、节点 `shared_repair_required.md`），工具待修复的排查流程住 skill `repair-tool`，尾块只留条目行。旧轮 candidate/tool/skill catalog 不进入 durable history，后续轮次只继承真实工具调用轨迹与上下文。
- `candidate_tool_names` 是运行时去重、在场判据排除、恢复和 gate 判断用的 canonical name list；`candidate_tool_items`（`{tool_id, description}`）只是它的显示层缓存，用于 contract rebuild / refresh 后保留描述文本。agent 只应看到结构化 `candidate_tools`；`candidate_tool_items` 不是第二份权威候选集——canonical `candidate_tool_names=[]` 时，agent-facing `candidate_tools` 也必须为空，不从旧 contract、旧 items 或旧动态消息把失效候选补回 prompt。
- 对执行/验收节点，canonical `candidate_skill_ids` 落在 runtime frame，`candidate_skill_items` 随 frame 持久化，供 `token_compression` 之后的下一轮 contract 刷新从 frame 恢复。`_enrich_node_messages()` 注入、且已携带 `candidate_skills` / `contract_visible_skill_ids` / `skill_visibility_diagnostics` 的 fresh skill 合同是 first-turn truth source：默认空 bootstrap frame 只负责占位与 phase 跟踪，不能把这些字段覆写成空；同一 turn 内 `_prepare_messages()` 裁掉尾部合同消息后，fresh skill 合同摘要沿 runtime context 继续传给 `react_loop`。
- 字段级排障入口：`contract_visible_skill_ids` 是 `runtime_service._node_context_selection_inputs()` 当轮记下的 contract-visible skill 快照（输入层证据，随 runtime frame 与 `runtime-frame-messages:{node_id}` artifact 落盘）；`skill_visibility_diagnostics.entries` 携带 `registry_skill_ids` 与逐 skill 的 `enabled` / `available` / `allowed_for_actor_role` / `policy_effect` / `included_in_contract_visible`，用于定位是 live `resource_registry`、`allowed_roles` 还是治理策略拦掉了 skill；节点 context selection cache 与 `persisted_frame_router` 都带 live-visibility freshness gate——复用旧 selection 前重新对照当前 `session_key` / `actor_role` / `visible_tool_names` / `contract_visible_skill_ids` / `registry_skill_ids`，一旦漂移就丢弃旧 selection，重新跑 `_node_context_selection_inputs()` 与 `build_node_context_selection(...)`。这挡的是“外部 resource/governance refresh 改了可见性，但节点长期沿用旧 cache / 旧 frame”的回归（尤其“首轮 skill 可见集为空，后续轮次一直空”）。
- 前门候选生成诊断同步在 session snapshot 的 `frontdoor_selection_debug`：`tool_selection` 回答命中项为什么没进最终 `candidate_tool_names`。

### 3.2.1 本会话历史检索（`search_session_history`）

`search_session_history` 是 CEO-only 的普通候选工具（资源 `tools/search_session_history`），数据源是当前会话的 `Session.messages`（与 `sessions/<safe_key>.jsonl` 同源），不是 `content_search` 的行级文件扫描。它按 1–8 个字面关键词做大小写不敏感的子串匹配：`match=all` 要求同一条消息命中全部词，`match=any` 命中其一即可；返回 `message_index` / `turn_id` / `role` / `timestamp` / 命中居中片段 `snippet` / `matched_keywords`，并按 `order=recent|oldest` 分页。`action=open` 用命中里的 `message_index` 取整条消息（正文上限 4000 字符，超出时带 `truncated` / `remaining_chars`）；带 `expected_turn_id` 时下标过期返回 `stale_message_index`。

默认排除 cron 内部提示行、压缩区分线、`follow_up_archive` 归档行与当前回合；`include_internal` / `include_current_turn` 才纳入。它不索引工具入参/出参、附件正文或跨会话内容；匹配是子串而非分词/语义，同义词由调用方换词重试。

每次 search 另返回 `history`，把「此前有没有对话」变成可直接读的状态而不是推断：`state` 取 `available` / `empty` / `cleared` / `unknown`，由「排除当前回合后的对话行数」与 metadata 行的 `reply_seq` 共同判定。`reply_seq` 只随可见 assistant 行推进，用户消息、编辑、删除、压缩与 `Session.clear()` 都不动它，所以「零对话行 + 正 `reply_seq`」表示历史被清空或被删，而不是从未写过；metadata 缺该键时不做断言，报 `unknown`。`prior_conversation_messages` / `conversation_messages` 只数 user/assistant 且非内部、非 UI-only 的行，并且不受 `roles` / `include_internal` / `include_current_turn` 影响——否则调用方一放宽过滤，同一个「此前有没有对话」就会翻转。空历史的 `message` 直接说明没有更早对话，不提示换关键词；`cleared` 单独说明行已被移除。

命中与展开的消息按"只在有意义时出现"的形状多带两键：`silent_reply: true`（该行当时一个字都没送达——静默轮的正文本来就只为上下文留痕，缺了这颗标记，模型会把搜到的一句结论当成"已经告诉过用户"）与 `source`（运行时记录的来路，如 `cron` / `heartbeat` / `runtime_error`）。两键都不带 = 非静默、无记录来路；判"发没发"只认 `silent_reply`，不认句子读起来像不像已交付。

会话键只从工具运行时取，模型不能传 `session_id` 或 `path`，因此没有跨会话读取面。工具级信任判据只服务 owner 会话：第三方会话即使能看见这颗 CEO 工具（`jailed` 档会拿到 CEO 工具面）也会被拒，因为转录可能包含信任降级前的历史。结果走普通工具结果信封；默认 8 条 × 240 字符，避免把上下文撑爆。

### 3.2.2 描述预算（160 字符）

这道预算只打在 **manager 的装载路径**上：资源包的函数级 description（`_load_tool_instance` 取装载后实例的模型可见文本，那份文本由清单供出，见下面第二段）与 skill 的 `resource.yaml` description 各限 160 字符（常量住 `g3ku/resources/description_limits.py`）。**常驻内置工具豁免**：名字在 `CEO_FIXED_BUILTIN_TOOL_NAMES` / `NODE_FIXED_BUILTIN_TOOL_NAMES` 里的资源包不过这道预算（`_load_tool_instance` 按名单跳过），description 按必要内容写全——这两份名单只有系统自带工具能进入，用户新增工具不会出现在里面；候选与第三方安装的工具仍按 160 判。运行时按资源首次出现建立基线：基线内的存量描述原样放行；基线之后新增或改名的资源超限即 `description_too_long`，工具以 `RepairRequiredTool` 进入待修复、skill 在 `load_skill_context` 返回 `skill_repair_required`。

错误正文必须给三样读数：实际字符数与上限、**被量的那份文本住在哪儿**（`<相对 posix 路径>:<属性名>`，由 `description_carrier` 渲染）、以及截到该资源预算长度为止的原文预览（超出加 `...(truncated)`，全文回贴会让这条拒绝自己变成一个新的长块）。载体不能省：一个工具的"描述"在仓库里可能有几份文字，回执只报长度就会让人反复改那份没有参与判定的文本，并把结论收在"运行侧缓存没刷新"上。

模型可见那一句的**唯一权威源是清单**，取用顺序集中在 `g3ku/resources/model_text.resolve_model_description`：`resource.yaml` 显式的 `model_description` metadata → 清单 `description:` → 装载对象自己那句（`Tool.model_description`，没覆盖就转读 `description`）。第三档只服务清单不带文本的场景（第三方安装体、合成常驻工具），不是给包内类覆盖清单用的口子。两条装载包装类（`ManifestBackedTool`、`EmbeddedMCPTool`）的 `model_description` 都只是这一个函数的转发，而预算判据（`_tool_model_description`）、`tools[]` 的字节、待修复态那句投影、以及回执点名的载体，读的都是同一份返回值——所以改 `resource.yaml` 一次就同时改到位，`_tool_model_description_source` 点名的也就是这一份，回执里没有"不是另一份"那种对照从句。包内类自撰一句与清单不同**不改变模型看到的东西**，只在装载时留一条 `description_source_drift` WARNING（点名两份落点），把维护者的"改类里那行为什么没生效"变成一行可读的日志。判据顺序判的是结构与字段，从不比对渲染出来的文本。

这条合同由 `tests/resources/test_description_budget.py` 钉：清单超预算 ⇒ 点名 `resource.yaml:description` 并带原文预览；清单没问题而类里那句超预算 ⇒ 照常可用、`model_description` 取清单值、日志出现漂移警告；清单两处都空 ⇒ 兜底档才量类里那句，属性名跟着这个类真正写的那一层走（覆写 `model_description` 就点名 `model_description`，两条互为对照臂，写死任一来源当场红）；改短被拒那份即在下一次装载放行；再加一道静态扫描，仓库里任何包的类自撰句若与它的清单不一致就红。装载真实包做不了这道扫描（38 包里 18 包的 `build()` 需要 `runtime.services.*`，离线装载只会得到 `RepairRequiredTool`），所以判据走 AST。`skill-installer` 在写入后复核同一上限，超限即删除本次安装目录并返回 `ok:false`，不留下半装资源，报错同样带上它读的 `resource.yaml` / `SKILL.md` 路径。

判据的轴是"这颗名字有没有 `tools/<name>/resource.yaml`"，再叠一层"是不是常驻内置"：有清单的普通候选与第三方安装工具受 160 约束；有清单但名字在 fixed builtin 名单里的（`create_async_task`、`task_summary`、`task_list`、包版 `send_message`、`filesystem_*` 等）豁免，description 按必要内容写全。反过来，`SYNTHETIC_RESIDENT_TOOL_NAMES`（`silent` / `time` / `schedule_wake` / `mention_member`）与节点侧由 `NodeRunner._build_tools` 在登记表之后注入的内部工具（`spawn_child_nodes` / `enter_wait` / `submit_final_result` 等）就地构造实例，从不经过那道检查，所以它们的函数级描述按需要写多长写多长——这几颗没有 toolskill 正文可搬，函数级描述就是唯一的模型可见载体。用例 `test_synthetic_resident_control_tools_sit_outside_the_budget_lane` 钉住这条边界：名单里的名字必须确实没有资源包、必须存在超预算的描述（否则正样本消失）、前门就地装进来的实例必须仍是各自的工具类。把检查挪到统一入口上等于摘掉静默、时钟、派生这几项能力，症状是"名字还在、调不动"。

细节住 toolskill / SKILL.md 正文，普通候选的 description 只写一句话作用；常驻内置的 description 按必要内容写全——模型调用它时不会被强制投递 toolskill，关键约束必须随 schema 在场。而"该写在哪一层"（工具级 vs 字段级；无清单文本的对象里 `model_description` 优先于 `description`，有清单时清单优先——见上面第二段）的合同见 `tool-hydration-and-callable-chain.md`「派发时预置契约」。不受预算约束不等于可以随便写长：管住那批的是分工——判据正文只住提示词，工具级那句只带从别处推不出的出口，这条由 `tests/resources/test_acceptance_gating_contract.py` 断言。

### 3.3 candidate skills

候选 skill 与 candidate tools 类似，但机制更轻：

- skill 不进入 tool callable 集合
- 需要显式 `load_skill_context(skill_id="...")`
- skill 加载是“当前轮立即消费正文”
- 不走契约在场判据（skill 没有 callable 面可摘）
- 对 CEO/frontdoor，skill 的可读入口是头部钉住块的全量名单（`id | name | description`），加上重印点之间新变为可读时落进历史的一次性提示（见本文「Pinned Static Declarations」）；`load_skill_context(skill_id="...")` 按 id 直读正文，避免模型把它们误读成需要先加载才可用的候选工具
- repair-required skill 有更强的门控：它仍可作为“待修复资源”出现在 agent-facing `repair_required_skills` 中，但修复完成前 `load_skill_context(...)` / `load_skill_context_v2(...)` 直接返回 repair-required 错误与修复指引（`skill_repair_required` payload 携带 `warnings` / `errors` / `next_actions`），不返回正文；遇到“模型知道这个 skill 存在却无法 load”，先检查 skill 资源本身的 `available` / warnings / errors，而不是先怀疑 selector 没选中
- 节点运行中的 skill 自愈闭环依赖上面两条语义配合：候选快照在节点派发时定格（persisted frame），中途新装 skill 靠加载门禁的实时治理可见性回退获得真实状态——可加载则返回正文，`available=false`（如 `missing required bins`：`requires.bins` 声明了 `shutil.which` 解析不到的命令）则返回修复指引；节点用 `filesystem_*` 修正 manifest 声明或用 `exec` 补依赖（filesystem mutation 自动触发 `refresh_resource_paths` 重探可用性），再次 load 复核。改 `requires` 的判据只有两条——该项在本机实测已有，或该 skill 正文并不使用该项：可用性正是由这些项逐项算出（`shutil.which` / 环境变量 / 已注册工具），删掉一项等于让 `load_skill_context` 直接返回正文，所以"再 load 一次看有没有正文"这道复核对删声明无效；反删规则同时写在 `ceo_frontdoor.md`「待修复资源」与执行/验收节点共享修复块两处，缺一处就留一条能把真实缺口报成已修复的路径。修复规则文本由 `main/prompts/shared_repair_required.md`（执行/验收节点提示词共享块）、`skills/repair-tool/SKILL.md`（工具待修复信号与处置顺序）、`tools/skill-installer/toolskills/SKILL.md`（安装后四态复核）与 `skills/skill-creator/references/g3ku-resource-spec.md`（创建后四态复核 + `requires` 探测声明规则）承载

### 3.4 契约在场与可调用面

一个工具在这一跳可调用，当且仅当它是常驻内置，或它的 toolskill 契约标记块在这一跳的模型可见请求视图里在场。没有台账、没有提升步骤、没有跨轮状态：在场判据按当次请求视图现算，每跳一次，结果下传给执行准入、契约投递与观测读数三个消费点。块有三条投递道——`load_tool_context(_v2)`、契约不在场时的调用回执、以及派生子节点时由 `spawn_child_nodes.children[].seed_tools` 声明的预置——三条产出同一个块，判据不知道是谁送的。契约、投递、入参暂存与 `reuse_args` 批量执行、派发时预置契约、参数错误、外置结果信封、统一 timeout 与严格纯文本打回的合同见 `tool-hydration-and-callable-chain.md`。

模型面**没有**一行"本轮可调用名单"。这是有意的：契约不在场不拦路，所以那份名单不决定模型能不能发出一次调用，逐跳重印它只会让 `tools[]` 之外的尾部每跳重写。模型可发出的名字由 provider `tools[]` 的声明面承载，真不真执行由它自己上下文里的契约块决定——两条都在它眼前，都不需要运行时再抄一份。

推论两条，排查时按这两条走：

- 某工具的 toolskill 被 `token_compression` 移出上下文 ⇒ 它当跳就不在场，直接调用它拿到的是契约投递（那一跳不执行、入参被暂存），下一跳起照旧可调。这条全程无报错、无通知，也不改动 `tools[]` 的参数表——**它不是缺陷的形状**。想知道"为什么这一跳没执行"，看那一跳请求视图里有没有该工具的 `[TOOL_CONTRACT:…]` 块，或读 `tool_contract_presence` 读数。
- 权限收回与资源下架是**唯一会当场调不动**的成因，也是尾块必须显式点名的那一面：两条车道的活状态块都渲 `denied_tools`，因为这类名字带着参数表却永远不放行，不说的话模型只能靠反复撞拒绝去猜。

### 3.5 `cron` 工具合同

`cron` 工具是“结构化提醒”：`message` = 给未来 agent 的提醒动作；`max_runs` = 成功送达上限，省略默认 1；`at` = 只接受创建时仍在未来的单次触发时间，真正执行 `add_job()` 时该时间已过则拒绝创建，并提示 `任务定时已过期，当前时间为<service-local time>，请立即执行或视情况废弃而不要创建过期任务`；`stop_condition` 是兼容字段，不参与运行时停止判断。

- 定时任务触发的回合（`cron_internal`）里，`cron` 工具照常可用 `add` / `list`（新任务仍只绑定创建它的当前会话），只有 `remove` 被限制为只能删除当前正在触发的任务自身——改传其它 `job_id`、或运行上下文缺失 `cron_job_id` 时一律拒绝，防止提醒回合误拆其它任务。
- **调度类与派发类分开**：`cron` / `schedule_wake` 在受限/沙盒档可用；`create_async_task` / `send_message` / `task_*` 在受限档仍拒。渠道会话的 `cron list` / `remove` 只作用于当前 `payload.session_key` 的任务，跨会话的 id 一律按 not found 拒绝；增删写 `cron` 审计。自动触发受 60 秒主动消息节流，见 `heartbeat-system.md`「Proactive Message Throttle」。
- 使用规范（提醒写成内部指令、调度三选一、投递目标由运行时从当前会话上下文自动推导、模型不传 `delivery.*` / `sessionTarget` / `payload.*`）放在 cron 工具的 toolskill 里，按需 `load_tool_context("cron")` 加载；模型对 cron 用法理解过时时，改 toolskill 而不是改注入逻辑。
- **投递目标的取源 = 这次调用所属会话**：`add` 在真正执行 `add_job()` 时才从按调用注入的 runtime context 读 `channel` / `chat_id`，与同一份 context 里的 `session_key` 同源、同一次装配取出。工具实例是进程内共享缓存对象，会话字段一旦写进实例就会让并发会话互相覆盖——另一条会话的请求装配会把本次 `add` 的目标改成它自己的路由，任务从此把每轮正文投到别人那里（渠道会话的装配点在同一个事件循环里交替，最容易撞上）。context 里没有 `channel`/`chat_id` 时这条守卫直接拒绝：`Error: no session context (channel/chat_id)`；节点道（`main/runtime/node_runner.py::_runtime_context`）不带这两个键，所以节点里建不了提醒。排查“提醒发到了别的会话”：比对 cron store 里该任务的 `payload.to` 与 `payload.session_key` 在注册表里的 `external_key`，不一致即目标来自本次调用之外。`payload.to` 落进出站车道后的寻址（裸 external_key 可能命中多条注册表条目）归 `external-agent-api.md`「出站路由（主动推送）」。
- 排查“为什么没有自动停止”先看 cron store 的 `payload.max_runs` / `state.delivered_runs`（到达上限由 scheduler 删除，提醒回合内手工 `remove` 只是辅助出口）；排查“cron 到点了但没创建/查询任务、只重复谈 cron 自己”，先检查 frontdoor tool exposure 是否被错误缩成 `cron`，而不是先怀疑 scheduler 没触发。
- 前门的 `schedule_wake` 是 cron 的另一个生产者，走同一条一次性 `at` 车道（`max_runs=1` + `delete_after_run`），所以它的耐久存储、到点自愈重臂、at-most-once 投递与重启后的过期抑制都不是新机制；投递正文与到点判读归 `heartbeat-system.md`「Cron Reminder Contract」。它与操作员自己建的提醒之间有一条必须成立的边界：**替换只替换自己那一族**——`name` 以 `self-wake: ` 开头 **且** `schedule.kind == 'at'`，两侧都带会话键且不同才保留（CLI 共享会话没有更可分的键，那一族整批让位）。不这样做的话，一个每 40 分钟推进一次的报时回合会攒出一串闹钟，而"重设一次自己的闹钟"也会撞上同会话同毫秒的重复注册闸门。调度器不在（CLI 起的会话、cron 被关闭）时工具返回 `wake_scheduler_unavailable`，而不是 `armed: true` 却永远不会响。节点道的同一颗工具另有周期档（`every_seconds`/`cron_expr`，`allow_recurring` 只开节点道），落 `task_node_timers` 而非 cron，合同见 `main-task-runtime.md`「节点周期闹钟（wake_timer 周期档）」。

### External event subscription tool

`event_subscription` 是 CEO 与执行节点共用的普通候选工具，用来管理 agent 自己创建的外部唤醒订阅；它不是常驻工具，也不出现在验收角色或受限档默认工具集里。API、凭证、事件状态与目标约束归 `external-agent-api.md`「Agent 外部事件订阅（external event subscription）」。

- 动作：`create` / `list` / `events` / `set_enabled` / `rotate_credential` / `remove`。
- 目标从调用时的 runtime context 派生：CEO 默认当前会话，可点名当前会话任务内的执行节点；执行节点默认当前任务节点，也可绑定任务来源会话。工具调用方不能传任意 session_key 跳到别的会话。
- `create` 接收 `name` / `instruction` / `condition_note` / `target_kind` / `task_id` / `node_id` / `credential_file`。`credential_file` 必须是当前会话工作区或任务临时目录内的绝对路径；工具生成独立 token、原子写凭证文件，返回体只含路径和掩码，不含明文或哈希。
- `instruction` 是留给未来 agent 的可信处理指令；外部事件正文是不可信数据。目标与 instruction 创建后不可编辑，变化时新建订阅。
- `events` 只回最近事件的 id、类型、状态、时间和投递阶段，供模型确认 `injected` / `delivered` / `undeliverable`，不把事件正文重新灌回上下文。
- 配套预置 skill `external-event-subscription` 教模型选择会话/节点目标、写外部轮询程序、生成稳定幂等键、做合成事件验收以及停用/轮换。参考连接器模板在该 skill 的 `assets/polling_connector.py`；平台逻辑与进程生命周期仍由当前任务承担。

### `manage_task_nodes` 节点控制工具

`tools/manage_task_nodes_cn` 提供给 agent 处理错误暂停节点的 callable tool。它调用 `MainRuntimeService.control_nodes(...)`，一次请求可以包含多个同一任务的节点，并按节点返回结果。

- 三种互斥参数形态：单动作批量 `node_ids` + 单一 `action`（无级联时逐节点独立校验，单节点冲突不阻断批次其余节点；`cascade=true` 时同样进入原子路径）；`targets: [{node_id, action, cascade?}]`（每节点独立动作，一次调用可混合 pause/fail/success 等）；以及**任务级形态**——只给 `task_id` + `action`，不给 `node_ids`/`targets`。任务级形态里 `pause` / `resume` 走任务级实现（`pause_task` / `resume_task`：任务旗标、调度排队取消、排队等待唤醒、分发失败态复位），返回 `{scope: task, action, result}`，**不逐个写节点暂停、也不伪造根节点暂停**；`fail` / `success` / `keep_paused` 不是暂停/恢复语义，仍按「任务根节点 + `cascade=true`」应用到整棵树（fail/success 根=终止任务是既有契约）。节点动作（含「根节点 + `cascade=true`」）只做节点，不移动任务。显式空 `targets` 数组按要求打回，不被静默升级为任务级。`cascade` 是三态：未声明时**`pause` 按级联处理**（暂停=停掉以该节点为根的整棵子树，与操作员在树上勾选「同时暂停所有子节点」同效），其余动作保持单节点；`targets` 条目未声明时继承顶层，顶层也没声明就同样按动作决定。显式 `cascade=false` 只停这一颗节点，回执逐节点带 `descendants_still_running` / `descendants_still_running_node_ids` 与 `hint`；级联回执带 `paused_subtree_count` / `paused_subtree_node_ids`，作用域由默认值撑起时 `cascade_defaulted` 为真（见 `main-task-runtime.md`「Node-Level Pause and Recovery」）。子树成员是调用时快照，之后新 spawn 的后代不在集内（暂停的祖先会延迟其分发）。`remark` 是批级共享注记（fail 失败原因 / success 的人工通过说明兼终态摘要 / keep_paused 登记备注 / pause 注记），不支持逐条目独立 remark。
- 任务级暂停时，对任何节点（含根）执行 `resume` 都返回 `task_paused`：节点 resume 不清任务旗标，恢复任务必须用任务级形态。暂停只由显式恢复动作解除——消息投递不会唤醒暂停节点（A5=A），`manage_child_nodes(resume)` 是唯一的消息型恢复车道。任务旗标与节点旗标的归属、以及任务大厅 Paused 徽章的判读归 `main-task-runtime.md`「Node-Level Pause and Recovery」。
- `action` 取 `resume`、`keep_paused`、`fail`、`success`、`pause`。`keep_paused` 必须提供非空 `remark`；该备注写入节点暂停登记，供后续 heartbeat 决策使用。
- `resume` 清除暂停并让运行中的 dispatcher 从持久化 runtime frame 续跑。结果按节点返回，不得把「暂停位清掉」读成成功：`resumed` 只在执行器活着或刚建出时出现；`queued` 表示持久 resume 意图已记录、下一次任务拾取必须消费（不是失败，也不等于已在运行，须用 `task_progress` 的 fresh active 帧或新模型调用核实）；`deferred` 是设计内停靠（`waiting_acceptance` / `waiting_explicit`），原唤醒源继续它，不要反复点 resume；`entry_settled` 表示父节点已把该派生轮读成失败，复活不会被采纳，判据归 `main-task-runtime.md`「Node-Level Pause and Recovery」；`task_paused` / `task_terminal` / `cancel_requested` 是任务级闸门。`fail` 将暂停节点置为终态并释放父节点等待；对验收节点 `fail` 被拒绝（`acceptance_fail_does_not_settle_task`，带 `inspected_node_id` 与出口提示），因为节点级验收失败不会短路任务——应按 `main-task-runtime.md`「验收三档裁决（P4）」选 resume 验收器、fail 被验执行节点或 cancel 任务。单动作形态（`node_ids`）把这条守卫排在「目标必须已暂停」之前：验收节点是否在暂停都不改变「fail 它结不了案」这个事实，先答「没暂停」等于把唯一可用的出口指引藏起来，而模型照那句去做就是去暂停一颗永远不该被 `fail` 的节点、再撞第二次拒绝；该节点回 `conflict` + 同一份 hint，同批其它节点照常处理。整批形态的原子打回判据见下条。`success` 与 `fail` 共用「必须已暂停」前置，把暂停节点收为成功终态：执行节点保留最后有效输出并向父节点发 `child_final`；验收节点按**人工判通过**处理（写握手 `accepted`、最终验收投影为 `passed`、被验执行节点收为成功），并把这笔代签记进节点 `metadata.manual_success`。被验执行节点已失败（`inspected_node_failed`）或仍未成功收口（`inspected_node_not_closed`，非暂停且没有成功提交）时，验收节点的 `success` 被拒绝——代签一份收不了口的通过只会写出自相矛盾的账。`pause` 以 `pause_reason=agent` 登记 agent 发起的暂停，作用域默认是整棵子树（显式 `cascade=false` 才是单颗节点，回执点出仍在跑的存活后代；语义与回执字段归 `main-task-runtime.md`「Node-Level Pause and Recovery」）。
- targets/级联路径是原子两阶段：先整体校验（节点存在、子树重叠、根节点前置条件、级联 `fail`/`success` 要求子树内所有非终态后代已暂停），任何一项不满足整批打回不生效，返回结构化错误码——`subtree_overlap` 携带 `conflicts`（哪些节点被哪些条目的子树覆盖）、`subtree_not_fully_paused` 携带 `blocking_node_ids`，另有 `node_not_found` / `node_terminal` / `node_already_paused` / `node_not_paused` / `entry_settled`（携带 `detail` 指明是哪个轮次、`hint` 给出口）。重叠判定只针对**跨动作**声明（同一节点被两个不同动作覆盖才是无法消解的二义性）；同动作的子树包含关系自动合并——树结构下两棵子树要么不相交要么一方包含另一方，子集条目被覆盖条目吸收、免根校验，响应 `merged` 列表记录吸收关系。通过校验的批次内，后代的状态冲突逐个跳过并在 `items` 报告，不打回整批。收尾一棵子树是两步流程：先级联 `pause`，再级联 `fail`（或 `success`）。条目根节点同时命中验收守卫与"未暂停"前置条件时，整批打回的错误码是 `acceptance_fail_does_not_settle_task`（fail 档）/ `inspected_node_failed` 或 `inspected_node_not_closed`（success 档，带 `inspected_node_id` 与出口提示），不是 `node_not_paused`：后者会指挥模型先去暂停一颗永远不该被终态化的节点，再撞第二次拒绝。原子语义不变——整批仍然不生效，换的只是错误码的可行动性。
- 级联有两处不对称保护：级联 `pause` 容忍已暂停的根节点（跳过根继续级联后代），且跳过已暂停后代不覆写，保留其 `pause_reason=error` 登记与心跳重试计数；级联 `resume` 清除整棵子树的暂停标志，error-pause 登记与心跳重试追踪随之清除。级联 `fail` / `success` 按根先、后代 BFS 后的顺序施加（顺序理由见 `main-task-runtime.md`「Node-Level Pause and Recovery」）；对任务根节点执行 `fail` 或 `success` 会终结整个任务，后者把任务落为成功（验收节点按人工判通过记账）。
- web 模式下只有 `resume` / `fail` / `success` / `pause` 会入队 worker 命令（`resume_node` / `fail_node` / `success_node` / `pause_node`，worker 无 `keep_paused` 命令类型）；`keep_paused` 是 leader 本地操作，不产生任何 worker 命令。`resume` 的命令由 `_apply_resume_node_command` 自己入队：leader 先把 `command_id` 写进持久意图，再入队并等这条命令的结果（有界），所以调用方不得二次入队；leader 也不本地清暂停位。targets/级联路径每条目入队一条命令，payload 携带 leader 已展开的显式 `node_ids` 且 `cascade=false`，worker 不重展开子树（防两次展开漂移），保条目顺序与 remark 保真。`fail` / `success` 的备注随命令下发并作为原因/人工通过说明兜底；命令派发细节与 `queued`/`deferred` 的等待窗口见 `main-task-runtime.md`「Node-Level Pause and Recovery」。
- 工具层只负责参数与结果契约，节点暂停的安全边界、future 等待和恢复语义归 `main-task-runtime.md`「Node-Level Pause and Recovery」；错误暂停事件的投递归 `heartbeat-system.md`「Task Node Error Delivery」。不要通过普通 task 工具或直接改 SQLite 表替代此入口。

## 4. 当前系统为什么这么设计

当前设计针对几个反复出现的问题：

- 治理单位与执行单位不一致，agent 语义与运维读数会各自漂移
- 候选池与真实可调用集边界模糊
- skill 与 tool 的加载模型不一致

因此工具是**唯一单位**，一条链路上只有一个名字：

- `tools/<name>/resource.yaml` 一个目录 = 一个工具 = 一条治理记录 = 一个 `tool_id` = 一个可调用执行器。发现以磁盘 `tools/` 目录扫描为准，与 git 跟踪状态无关：`.gitignore` 排除、只在本机保留的能力包同样会被发现并进入该机工具列表，只是不随仓库分发。
- Tool 管理台一行一个工具；RBAC（`allowed_roles`）、启停（`enabled`）、删除、核心保护全部按这一条判。
- 同一个名字同时是治理记录 id、注册表实例名与模型面调用名，三者不换拼写。
- **记忆工具的可见性分两类**：`memory_update` 与 `memory_search` 是**权限派生**工具——节点道只有同步记忆的根节点可见（`_node_visible_tool_names` 在角色可见集上按 `_node_memory_sync_allowed` 剔除），前门按会话档位/会话工具列表；管理页不展示、`allowed_roles` 不可编辑（`admin_visible=false`、`admin_mode=readonly_system`），启停仍可用。`memory_note` 仍按 RBAC，默认 `allowed_roles=['ceo','execution']`，与节点是否同步记忆无关。前门侧 `memory_search` 另有一道记忆域门：会话的 `MemoryScopeView.readable_managers()` 为空时它既不进曝光名单、也不进 callable 名单。**节点种类门只作用于记忆同步**：`MainRuntimeService._node_memory_sync_allowed`（无 `parent_node_id`、且非验收节点）决定记忆块基座、作用域签名、增量通知与 `memory_update` 的节点可见性。这两个工具在节点道是**固定内置**（`NODE_FIXED_BUILTIN_TOOL_NAMES`），调用不需要契约投递那一跳；`memory_update` 的根节点收口由 `_node_visible_tool_names` 与 `_provider_tool_context` 的节点可见集同口径执行。
- **权限派生工具的角色跟随发现值**：`memory_update` 与 `memory_search` 的角色不是可编辑维度，`_merge_tools` 刷新时忽略持久化角色、直接采用发现的默认值（`ceo` / `execution`），历史安装与操作员旧选择都不会把它锁死；启停仍按持久化 `enabled` 生效。

模型面没有“分组调用”这条路：`load_tool_context` 与 provider `tools[]` 只认工具名。递一个目录名之外的名字（例如历史文本里的 `filesystem`、`task_runtime`、`skill_access`）取不到治理记录，按“当前运行时未将其暴露为可加载工具”拒绝，并在错误里给出本轮候选与 RBAC 可见两份名单；不要靠再加一层别名把族名接回来，那等于把已经取消的第二名字空间偷偷放回模型面。

`filesystem_*` 是这条边界最典型的例子：

- 写、编辑、复制、移动、删除、补丁、测量各是一条记录、一次授权、一个开关。
- `filesystem_write` 的 `allowed_roles` 只管写这一条；`filesystem_stat` 可以单独放行检验角色而不同同时放开写类工具。
- 不存在可调用或可加载的分组入口（没有 `filesystem(action=...)`、`filesystem.search`，也没有 `load_tool_context("filesystem")`）。

## 5. skill 与 tool 的差异

### tool

- 有参数 schema
- 由 `ToolRegistry` 执行
- 可进入 callable tool 集合
- 可能受 watchdog、resource lock、runtime context 影响

### skill

- 本质上是工作流文本/说明文档资源
- 由 `SkillsLoader` / `ResourceManager` 加载
- 不是直接 executable tool
- 是否使用取决于 prompt 约束和 agent 行为

## 6. 维护时最容易踩坑的点

- 把 candidate 当 callable。
- 把 skill 当 tool。
- 忘记"契约不在场那一跳不执行"这条语义。
- 把治理记录名当成分组入口去 load（治理记录 id 就是执行器名，没有分组层）。
- 误以为 `ToolRegistry` 决定了 RBAC；实际上它只负责执行层。
- 把动态 skill/tool 暴露块里的“加载说明”误读成无条件立即执行指令；加载器随时可调，普通工具能否调用只看当轮 callable 名单与契约在场。
- 把节点 `runtime_environment.path_policy` 里的 content 路径约束误读成“content 工具总要传 `path`”；实际上 `artifact:` 必须走 `ref`，只有本地文件才走绝对 `path`。
- `content_*` 从新一轮 callable 列表消失时，先查候选选择与该工具的契约块是否还在请求视图里，而不是 fixed-builtin 暴露。
- 用 transcript 里 loader 调用次数推断工具预算；`load_tool_context` / `load_skill_context` 不产生工具步（成功时只出 live-only pill）。

## 7. 维护高风险区域

- `main/service/runtime_service.py`
  因为 fixed builtin、candidate、governance、契约在场都在这里汇合。

- `g3ku/runtime/context/`
  小改动就会改变候选池和提示词，直接影响 agent 行为。

- `g3ku/agent/tools/registry.py`
  一旦 runtime context、watchdog 或 schema 处理出错，会影响所有工具执行。

## 8. Duplicate Tool Call Guard

Tool visibility and callable status do not guarantee that the runtime will keep executing the exact same call forever. `main/runtime/react_loop.py` guards duplicate ordinary calls at two layers keyed on the same signature: `tool_name` plus the normalized arguments serialized as sorted-key JSON. Control/final tools (`stop_tool_execution`, `submit_final_result`) are exempt from both layers.

- **Same-turn dedupe (before execution).** When one model response contains multiple ordinary calls with an identical signature, only the first occurrence executes. `_execute_tool_calls` drops the extras from the execution batch and gives each of them a tool message in the same reuse contract as message-level dedupe — `status=reused`, `same_as` the first `tool_call_id`, `reason=duplicate_tool_call_in_same_turn`, plus `ref`/`summary` — and live-state status `reused`. This protects non-idempotent tools (such as `spawn_child_nodes`) from duplicated side effects when a model double-fires one call inside a single response. If the first occurrence errors, the duplicates receive the same error result instead of a reuse marker. 两条打回文案（当前任务进度、只读重复）都以这一节点的交付目标收尾（`react_loop._node_goal_anchor_text` 取 `goal`／`prompt` 前 160 字）；节点没有目标文本时不带这一段。
- **Cross-turn soft reject (breaker).** When the model emits the same non-control tool call with the same normalized arguments several turns in a row (three consecutive identical signatures inside one node run), the runtime soft-rejects that turn: it records the repeated assistant tool call, appends an error tool message explaining that the call is duplicated, and lets the next model turn repair itself (reuse the prior result or change arguments) instead of escalating directly to an engine failure. Three identical signatures inside a single response also trip the breaker before execution and reject the whole turn, so same-turn dedupe in practice handles pairs and interleaved duplicates.
- After execution, `_dedupe_tool_messages` dedupes identical tool-result contents at the message-history level (later copies become `reused` with `same_as` the earlier `tool_call_id`); that is a context-bloat guard, independent of the two layers above.
  - 豁免只有 `submit_final_result` 的 error 回执（`_is_no_dedupe_receipt_message`）。理由是可回读性而不是体积：折叠信封的 `ref` 是空串，这份契约文本除了历史里那一拍之外没有第二处可取，而节点逐字重交同一份被拒载荷时，读的就是最新那一行回执——折成 `summary` 残段后，必填项尾段（`answer`/`evidence`/`remaining_work`/`blocking_reason`）正好落在省略号之后。同轮重复调用未执行的那份 reused 合同不受影响，它保护的是副作用不是指引。
- This duplicate-call guard is distinct from the read-only retrieval guard: repeated read-only calls such as `content_describe` / `content_open` / `content_search`, and `task_progress` use their own repair-guidance path with its own repair messaging and escalation semantics.
- **进度中性那一档**（`main/runtime/tool_names.py::PROGRESS_NEUTRAL_TOOL_NAMES`，当前只有 `time`）比"控制/终态豁免"更窄也更必要：核对时钟是同参调用**唯一正当用途**（跑完一次长命令后确认还剩多少预算），按签名拦它等于拦掉模型唯一的取时刻手段。它与普通只读工具的差别在方向上：判据两边都用同一个集合，所以一次读钟既不会被熔断打回，也不会被看门狗算成"这一拍有进展"——只看时钟的节点照样会被 `no_new_events` 判失速。豁免点必须在 `breaker.register(signature)` **之前**判，否则记录本身就把它算成了进展。`schedule_wake` 不在这一档：重设闹钟是副作用，同参连打三次该被打回。
- The filesystem tools do not participate in the read-only retrieval branch: the execution runtime only hydrates the mutation executors themselves; repeated filesystem mutations follow the ordinary duplicate-call soft-reject path, while retrieval-style guards remain reserved for read-only tools such as `content_*`, `task_progress`, and `task_node_detail`.
- If a node loops on one tool, inspect the transcript/tool messages first: a tool message with `status=reused` and `reason=duplicate_tool_call_in_same_turn` means that call was never executed, and its `same_as` points at the call whose result is authoritative; the absence of a fresh tool result may likewise mean the runtime intentionally rejected a duplicate call rather than that the tool executor failed.

`runtime-overview.md`「Repeated Tool Call Guard」一节是指向本节守卫的摘要引用。

## 9. Tool Admin RBAC For Surfaced Tools

There is an explicit maintenance boundary between:

- surfaced tools that appear in Tool Admin (`/api/resources/tools`, Tool management UI), and
- internal fixed tools that never appear there, such as `silent`, `time`, `schedule_wake`（即 `SYNTHETIC_RESIDENT_TOOL_NAMES` 那一族：没有 `tools/<name>/` 目录就不进资源管理器计数，也不被 RBAC 的 `supported` 集合返回——「3.1.1」的恒定注入正是为了绕过这一点）。

For surfaced tools, RBAC is the highest-priority access contract. Internal fixed tools remain outside this contract: they keep their runtime-only visibility rules, their access is not modeled through Tool Admin `allowed_roles`, and behavior questions about runtime control tools such as `silent` / `time` / `schedule_wake` are debugged through the runtime path rather than Tool Admin RBAC.

Current RBAC rules for surfaced tools:

- A tool record's `allowed_roles` is an exact persisted whitelist. An empty list means deny-all for that tool. Refresh, reload, reopen and store readback must preserve an explicit empty list; maintainers should treat `[]` as real state, not as “missing”.
- 启停、删除、核心保护都以工具为单位：`enabled` 只摘这一条工具的能力；`is_core` 由 `memory_runtime` 的 `assembly.core_tools`（写的是工具名）算出。核心工具**允许停用、不提供删除**（`core_tool_delete_forbidden`），并且没有任何自动拉起——运维关掉的核心能力会一直是关掉的，前门/节点会真的缺这项能力，这是放开而不是加护栏。
- 一条工具的权限变化不外溢。`load_skill_context` 与 `load_tool_context` 是两条独立权限记录，角色允许分叉。
- 读取类工具同理各自一条名单：`task_node_detail` 的 `allowed_roles` 对 `ceo` / `execution` / `inspection` 三角色开放，且**按维护者决定不设归属护栏**——任何节点只要报出真实的 `(task_id, node_id)` 就能读到该节点的完整记录，而 task_id 本就明文写在节点自己的引导消息里；这是决定不是待办，测试把它钉成断言，别在别处"顺手修回去"。该工具对 agent 固定返回 `full`（`detail_level` 已从工具 schema 移除，节点不需要为它做一次决策），`summary` 视图只保留给 Web REST 传输层（`main/api/rest.py` 的查询参数不变）。`task_node_detail` 读的是节点轨迹的全量形态——按 `turns[].tools[]` / `tool_steps[]` 关联 `task_node_tool_results` 里逐条留存的 `arguments_text` / `output_ref`；它是排查通道，不是提示词里的回读入口。payload 的 `item.errors` 返回该节点最近 20 条 `kind='failure'` 记录（`seq` / `created_at` / `error_text` / `text_ref`）以及 `error_count` / `errors_truncated`，是错误原文在模型面的读口；`text_ref` 非空时正文被外置，用 `content_open` 读全文。
- If a tool is surfaced, its model visibility follows Tool Admin RBAC exactly. A surfaced fixed-builtin tool may still be listed in frontdoor or execution fixed-builtin sets, but it only becomes actually visible/callable when that tool's own `allowed_roles` allows it. When debugging “the tool still appears after I removed all roles”, inspect the persisted `tools` row and the derived `role_policy_matrix` first; there is no fallback to `ceo` or `execution`.
- If a fresh workspace shows an unexpected default role set, compare resource discovery governance with the first persisted `tools` row before debugging prompt assembly or frontend rendering.
- First-discovery seeding boundary (separate from persisted RBAC): when a tool is discovered for the first time and there is no persisted row for it yet, runtime seeds `allowed_roles` from that tool's discovery governance — either the resource-local `governance.allowed_roles`, or the implicit default mapping in `main/governance/action_mapper.py`（`DEFAULT_TOOL_GOVERNANCE`，按工具名一条）。Implicit-governance tools with no declared roles seed empty, which is why `[]` and “absent” must stay distinguishable. After that first persistence boundary, `tools.payload_json` becomes authoritative; reload/refresh must preserve operator edits, including an explicit persisted `[]`.
- `exec` 的首次发现默认面是三个 actor 全开（`DEFAULT_TOOL_GOVERNANCE['exec'].allowed_roles` = `ceo` / `execution` / `inspection`）：验收节点拿到的共享提示块 `main/prompts/shared_tool_discipline.md` 点名用 `exec` 做目录与环境探查，RBAC 不放行 `inspection` 时那句话在验收车道上兑现不了（可见性判据归上面「RBAC 是最高优先」那条，fixed builtin 名单不额外放行）。文件写类工具与 `cron`、`process_kill` 仍按 `WRITE_ALLOWED_ROLES` = `ceo` + `execution`：裁判只许测量与探查，改产物归选手。已装设备读的是自己那行持久角色，默认表不回写它们。
- One-time legacy repair boundary for older workspaces: before `governance_meta.implicit_tool_role_backfill_v1_applied` is set, refresh may backfill an older persisted empty `allowed_roles=[]` from the newly discovered non-empty default. Once that flag is written, later refreshes stop auto-healing empty lists.
- 分组形状的一次性迁移：治理库里还是旧形状（表 `tool_families`，一行一个分组、角色挂在 action 上）时，`GovernanceStore` 打开即按 `actions[].executor_names` 把它展开成一条一工具，运维编辑过的 `enabled` 与逐条角色随迁，`exec` 的 `metadata.execution_mode` 覆盖值也保住；旧分组行与旧的分组策略行删除，`governance_meta.tool_granularity_migration_v1_applied` 记下迁移条数。策略矩阵本身每次启动都按注册表重建，所以它是派生数据，不是迁移对象。
- 鉴权读法是按列窄查询（`actor_role` + `resource_kind='tool'` + `resource_id=工具名`；工具维度没有动作列，`action_id` 存 NULL）。因此有一个会被静默破坏的不变量：**`role_policy_matrix` 的 `actor_role` 列必须与 payload 的公开形态逐字一致**——写路径必须继续过 `to_public_actor_role`，把 `checker` / `acceptance` 这类别名原样写进列会让窄查询查不到策略而判成 `policy_denied`。这条改法的原因是一条实测：全表形态下几百行意味着每次判定都要 `json.loads` + pydantic 校验几百遍；窄查询后是微秒级。`list_role_policies()` 仍然保留，只给管理端列表与对账用。

前端与 API 侧职责详见 `web-and-admin.md`「Tool Admin RBAC Contract」。

### Skill Policy Role Contract

技能的角色名单与工具的角色名单共用写侧判据，但**空集语义是两条**：

- 写侧：`PUT /api/resources/skills/{skill_id}/policy` 的 `allowed_roles` 走与工具面同一个规范化器（`main/governance/roles.py` 的 `normalize_public_allowed_roles`）——旧别名 `checker` / `acceptance` 折叠成 `inspection`，重复值去重，**认不出的取值在门口 400 并点名该值**，不落治理库。记录模型 `allowed_roles` 是 Literal 列表，而 `model_copy` 不做校验，所以规范化必须发生在进入 `model_copy` 之前。
- 读侧：按行降级。`GovernanceStore._parse` 对每条存储行只保留认得的角色，丢掉的部分就该行发一条 WARNING（点名 `skill_id` 或 `tool_id` 与被丢的值），整张列表照出。一行坏值把 `GET /api/resources/skills` 顶成 500 是必须避免的形态——管理台与候选池都走这条读道，列表 500 之后没人能进去改它；刷新车道也经同一个 `_parse`，所以它既不能是纠错点，也不该是故障点。
- 空集回落：技能行解析后为空时读成 `['ceo', 'execution']`（`to_public_allowed_roles`），与工具面「`[]` 是真状态、按 deny-all 保留」相反。这条分叉是现行契约，不是待办；要统一两面判据得先改契约再改代码。

### Exec Runtime Mode Contract

- `exec` 是当前唯一带额外持久化模式字段的 surfaced 工具：`tools` 记录上的 `metadata.execution_mode`。
- The resource manifest does not declare `settings.execution_mode`; the governance store's tool record (`metadata.execution_mode`) is the only persisted source. Absent any explicit declaration the runtime defaults to `full_access` (`EXECUTION_MODE_DEFAULT` in `main/governance/exec_tool_policy.py`); an operator can still pin an instance back to `governed` from Tool Admin, and unrecognized values fail closed to `governed`. Resource refresh must preserve that record, otherwise Tool Admin would show one mode while runtime execution silently falls back to another.
- `load_tool_context("exec")`、node dynamic contracts 与 frontdoor dynamic contracts 必须给出同一份 `exec_runtime_policy`。不一致时先查那条持久化的工具记录，再查合同注入路径。

### CEO Regulatory Governance Mode

- CEO/frontdoor 的审批档位是**一份全局持久化设置**，不挂在任何一颗 surfaced 工具上，也不按会话存：`ceo_frontdoor_regulatory_mode_enabled`（`conditional` / `all_pass` 两档，开关形状）加一份免审名单 `ceo_frontdoor_tool_review_whitelist`。两者都落 governance sqlite 的 meta 表，读写判据集中在 `main/governance/review_policy.py`——管理台有两个服务实现都读这份 meta（`MainRuntimeService` 与 admin REST 的独立服务），派生默认档的规则各写一份就会让"没存过名单"时的免审集合在两条车道上不同形。
- 入口是会话页输入行上的那颗风险按钮（面板标题「中高风险工具审批」），Tool 管理页头部没有档位开关。档位对**所有会话**生效：改一次，在跑的与之后新建的会话都按最新一份走，前门每一跳重读判据，因此不存在"某个会话还停在旧档位"的状态。
- Its scope is narrower than generic Tool Admin RBAC: RBAC decides whether a surfaced tool is visible or callable at all; the governance mode only decides whether an already-visible CEO tool call must pause for batch human review.
- **免审集合由名单决定，不由风险度决定。** `frontdoor_reviewable_tool_risk_map` 拿当轮 CEO 可见工具集与名单求差：名单里的直接执行，名单外的进 `review_items`（条目仍带各自 `risk_level`，那只是审批卡片上的标注）。操作员从没存过名单时按风险度派生默认档——可见工具里 `low` 免审，其余都要审；存过一次（包括存成空清单）之后名单就是唯一判据，被摘出名单的低风险工具一样要审。`GET /api/resources/tools/governance-mode` 因此同时回 `whitelist_tools`（生效集合）与 `whitelist_customized`（来自名单还是来自派生），界面不许自己再派生一遍。
- `PUT /api/resources/tools/governance-mode` 是两个字段各自可选的部分更新：两颗模式按钮只发 `enabled`，白名单弹窗只发 `whitelist_tools`。响应体一律回整份读模型，界面按服务端读数重画。
- With the mode on: risky CEO tool calls are grouped into one `frontdoor_tool_approval_batch` interrupt; `review_items` enumerate only the calls that require operator review; the resume side must submit one complete `submit_batch_review` payload covering every `review_item` exactly once. Pass-through tool calls in the same original tool batch remain part of the runtime-owned original tool-call ordering — "review items" are not "all tool calls in the round".
- **渠道会话（`ext:` 与 `china:*` 键）那一档没有审批界面**：需要审批的那几条在 `review_tool_calls` 当跳就打回，不落中断、不等人工，免审的那几条照常执行。批次上的 `channel_session` 标记由会话键判出，打回结果与人工拒收共用同一条合成-合并车道，形状见 `runtime-overview.md`「会话侧」。回执正文是给模型看的英文：它教模型把情况讲给用户、请用户在设置里放行这颗工具，而不是自己去改档位。
- Rejected risky calls do not disappear: CEO/frontdoor constructs synthetic rejection tool results and merges them back with approved real tool results in original tool-call order before the next model round.
- Changing the mode or the list affects future approval boundaries immediately, even for already-running CEO sessions, but must not silently rewrite an approval batch that is already paused and waiting for review.
- 同一颗 `exec` 工具另有自己的执行模式与命令白名单（见「Exec Runtime Mode Contract」与 `web-and-admin.md`「Exec Approval And Allowlist Admin Contract」），那条轴管的是单条 shell 命令的形态守卫；本节的档位管的是"这颗工具要不要人放行"。风险面板里那颗「命令行风险拦截设置」只是把 exec 工具详情抽屉打开，不在这条车道上再写一份判据。

### Removal Of `message` / `messaging`

The surfaced `message` executor is absent from the resource/tool contract entirely: resource discovery finds no `tools/message/resource.yaml`, Tool Admin lists no such tool, and CEO/frontdoor fixed builtin exposure and the default `frontdoor_interrupt_tool_names` include no `message`; if it still appears in Tool Admin or in provider-facing web tool schemas, treat that as a contract regression rather than a disabled-by-default state. Browser/web replies travel through the websocket session path (`ceo.reply.final`, inflight snapshots, and related runtime events) and external-channel replies through the External Agent API event stream (`outbound.created`, see `external-agent-api.md`), so channel reply delivery is owned by those paths and independent of this tool-family contract.

### 会话档位与工具面

工具面按会话档位收窄，判据在 `sandbox-execution-plane.md`「受限档（`limited`）」：

- **受限档的第三方与 owner 用同一份按会话白名单**：默认集合见 `LIMITED_DEFAULT_TOOL_NAMES`，
  固定基础项见 `LIMITED_FIXED_TOOL_NAMES`；operator 可以在「允许使用的工具列表」里逐会话增删，
  override 落 `<数据根>/sandbox/session-modes.json` 的 `allowed_tools`。
- **默认允许写文件（限会话工作目录）、`web_fetch`、记忆、`cron` / `schedule_wake`、`mention_member`；
  `exec` / `process_kill` / `create_async_task` / `skill-installer` / `register_stickers` 默认不允许，
  但可显式勾选**。`exec` 勾选后 `exec_requires_governed=True`，命令行风险拦截设置可见并生效。
- **任务派发在受限/沙箱档一律拒**（`create_async_task` / `send_message` / `task_*`）；
  调度类 `cron` / `schedule_wake` 不属于派发族，正常放行。
- **渠道会话的显式授权不走审批打回**：渠道没有审批面，`policy.tool_allowed` 通过的工具
  直接 pass-through（`exec` 由 governed 接管）；未勾选的工具仍按 `trust_policy` 拒绝。
- 收窄发生在**常驻内置并进来之后**——先减后并等于没减；`_frontdoor_callable_tool_names_for_state`
  与 `CeoExposureResolver.resolve_for_actor` 共用同一份名单，让尾块 callable 与执行准入同源。
- 档位不是审批档：信任策略高于全局审批档，`all_pass` 不能把它放开；反过来，
  全局审批档也不能把未授权的受限工具放开。

### Provider Tool Surface

发给 provider 的 `tools[]` 声明清单（`provider_tool_names`）与"本轮真能调用"的 `tool_names` 是两份集合，两条车道都用这份区分做排查：`tool_names` 是当前轮权威 callable 合同；`provider_tool_names` 只决定 `tools[]` 里出现哪些名字与参数表。契约在场判定的变化只改运行时合同尾块，不该每轮都重铺 `tools[]`。运行时合同是插在最新 user 消息之前的 system-role 摘要，不是 provider schema，也不是 durable history；模型若回显它，前门归一化只做一次私有修复，重复回显永不升级为最终输出。

两条车道发的是同一种形状，区别只在重印边界有几条。两侧各自只有一个信号源：前门是内联/手动压缩共用的那枚消耗式标记，节点是帧里带出的 `token_compression` 原因值。判定不读任何时间量，所以"多久没发过"这一档在两侧都不存在读数口径。

- **CEO/frontdoor**：首跳按当轮 RBAC 可见工具全集播种，之后钉住。重印边界 = 两条压缩信号 + 沙箱档位切换：内联压缩（preflight 落地时在同一 session 上挂 `PENDING_PROVIDER_BUNDLE_RECOMMIT_ATTR`，与手动压缩同一枚标记）、手动压缩（车道路挂同一枚标记，读一次即清）是**消耗式**信号；沙箱档位切换是操作员显式动作，按 `tier` 比较，允许当天重印。同一档位内改受限工具白名单、资源增删、RBAC 收回/放行都**不是**边界：`tools[]` 保持冻结，收回与放行由尾部 `denied_tools` / `candidate_tools` 通知，执行准入当跳生效。**空闲时长不是重印边界**：两次重印之间的变化由一次性 `[RUNTIME_NOTICE]` 投递。**进程重启不在这几条里**：续跑第一跳沿用连续性侧车带回的那份钉住声明，借用它的判据只有"上一跳的 actual-request trace 带得起来"，与当轮 visible 集无关（停机期间增删资源都不改成员），恢复细节与读数见 `context-and-cache-troubleshooting.md`「重启后继续，不能退回 transcript/history fallback」。会话级残留的 `frontdoor_history_shrink_reason` 只作取证读数、不参与判据：一次压缩之后它每一轮都还在，当判据等于把"只有重印边界能改名册"稀释成"每个用户轮都能改"。编辑重发/Fork 截断到会话开头不是这些之外的第三个判据（`_frontdoor_bundle_recommit_boundary` 对内部轮 flag 与截断都不认），它走的是"没有可沿用的声明"那一支：空基线载荷把那份钉住声明与水合/可见名单一起撤掉，并调用 `drop_pinned_contract_state` 清掉钉住头部的两份载体（会话属性 + 按 `session_key` 分桶的进程表），于是下一跳按当轮 RBAC 全集重新播种。截断契约见 `web-and-admin.md`「Message Edit-Resend And Session Fork」。**换车道不是边界**：定时内部轮与外部轮共用同一份冻结清单（一次车道切换不该顶掉身后整段正文的缓存），内部轮的工具面收窄由执行准入承担——`_frontdoor_dispatch_tool_names` 的派发面按当轮治理可见集收窄，声明面保持冻结，"看得见但调不动"是内部轮的预期形态。心跳唤醒是普通回合，不落在这条里。
- **执行/验收节点**：同样首跳按角色 RBAC 全集播种后钉住，重印边界只有 `token_compression`（判据在 `ReActToolLoop._node_bundle_recommit_reason`）。空闲时长同样不是边界；两次重印之间的变化由一次性通知纠正。帧里带不出钉住声明（`provider_tool_names` 空）时按当轮全集**重新播种并记 `provider_tool_bundle_seeded=true`**——选择器不拿 `model_visible_tool_names`（当轮 callable 视图，通常只有 5–8 条）顶替清单：顶替会把一次字段缺失变成"整段清单收成 callable 大小"的静默换束（实盘形态是同一条链的清单在 19↔20 之间来回摆，且台账上 `seeded` 看不出异常）。
- 两条车道的钉住都是**完全冻结**：重印边界之前一个名字不增删——节点只在 token 压缩那一跳重取清单（react_loop 压缩段重新播种），前门另加手动压缩（与内联压缩共用同一枚一次性标记）与沙箱档位切换；同一档位内改受限工具白名单、资源增删与 RBAC 收回/放行都不重印，由尾部的 `denied_tools` / `candidate_tools` 通知承担；车道切换两侧都不重印。当轮新增能力**不进清单**：靠尾块 `undeclared_candidates` 点名，调用的参数契约由 `load_tool_context` 返回承载（`parameters_schema` / `parameter_contract_markdown` / `example_arguments`），声明在重印点一次性吸收。声明侧渲染脱离派发字典：判据是"这一跳渲不渲得出参数表"，不是"还在不在授权名单里"——派发字典会因为 RBAC 收回、契约不在场的水合撤销、候选塌缩而少一个名字，那三层都是执行准入的事；清单排在正文最前面，跟着删名等于在重印边界之外换束。名字留在清单里而参数表从哪儿取，见下面「参数表的来源」。

#### 参数表的来源

开关 `G3KU_TOOLS_BUNDLE_SINGLE_SOURCE`（`g3ku/utils/helpers.py`，默认开，写 `0`/`false`/`no`/`off` 是退役通道）决定这一跳的参数表有多少个来源，两条车道读同一个函数——开关各读各的就会让两条道跑出不同形状的清单，而这条合同要买的正是"同一份声明在两条道上同形"。默认开的理由是缓存：改一份 `resource.yaml` 的描述或参数不该在冻结跳改字节，因此不顶掉前缀命中；编辑在下一个重印边界被吸收，而装载侧的可用性与 `[RUNTIME_NOTICE]` 那几行照旧逐跳生效，所以"合规过了立刻就能调用"不依赖边界。

- **开关打开：钉住整表是唯一来源。** 渲染＝按钉住名单的顺序从整表索引取字节，不查活实例、不查删除前快照、不读上一跳原文，**派发字典里的名字也一样**。于是运维在 Tool Admin 里改一颗工具的参数定义，在跑会话与在飞节点都在下一个重印边界才看到新字节；边界那一跳渲染时读实例（`ReActToolLoop._render_provider_tool_schemas(reprint=True)`、前门渲染器的边界/重建分支），编辑在那一刻被吸收并跟着写进新整表。没进派发字典的名字（被收回、本轮不合格）在边界跳仍取整表那份，否则一次无关的增删会顺带把别人的字节换掉。
- **开关关闭：多级回填。** 渲不出的名字按顺序补参数表，一共五档：① 声明面/注册表里现存的实例（RBAC 收回、撤回收窄时实例都还在）；② 实例已消失的（资源被删除）取删除前抄下的进程内快照；③ 帧里的逐名载体 `declaration_schema_backfill`；④ 清单变化那一跳存下的整表引用；⑤ 上一跳真正发出去的那份原文（节点取 `actual_request_ref` 工件的 `actual_tool_schemas`）。④ 排在 ⑤ 前面是因为原文那份会被逐跳剪掉，剪掉的那一刻它就成了空档。
- **整表是什么、落在哪儿。** 存的是**投影后的线上原字节**（渲染结果本身），读回来原样递出去，不重投影、不重排、不补默认值——重投影是"读路径与写回不同源"那一类缺陷的入口。节点侧落 `pinned_tool_schema_bundle` 这份 singleton 工件（同 `(task, node, kind)` 只一份、就地覆盖，且它不在 `task_actual_request` 的按-kind 剪枝集合里，所以逐跳剪枝与进程重启都动不到"当前钉住的那份"；终态清理按 kind 白名单删 artifact，它不在白名单里，会被删掉——那时该节点没有后续跳）。前门侧存会话级 singleton 文件 `.g3ku/web-ceo-tool-bundle/<digest session_key>.json`（与连续性侧车同寿命，会话删除时一起回收），侧车里只带 `pinned_tool_bundle_path` + `pinned_tool_bundle_revision`——整表约 16 KB，而基线载荷每跳都可能重写，所以本体不进侧车（同 `frontdoor_actual_request_path` 的分法）。同一份索引有两处载体：会话对象属性，以及按 `session_key` 分桶的进程表——同一回合内不同装配路拿到的 session 不是同一个实例，只认会话属性的话换一个对象就读不到整表，于是回退去读活实例，单源就在那个装配点破掉。
- **缓存键必须是 `(ref, revision)`。** singleton 就地覆盖复用同一个 ref/artifact_id，只按 ref 做进程内缓存会在重印之后继续供旧字节；revision 取落盘文本的 sha256。revision 为空（存量帧没这个字段）时不写缓存、每次读盘——宁可能一次多读也不供可能过期的内容。恢复只在进程载体为空且载荷真带这两个键时才写回，否则本回合刚重印的那一份会被旧文件抹掉。
- **写点与重建。** 整表只在名单真的变化那一跳重写：节点的写手在 `ReActToolLoop` 的重印分支里（换名单、重渲、写整表、记 revision 同一处完成——写在选择器里永远不触发，因为重印跳帧里带的还是旧名单），前门的写手挂在渲染器的边界分支与重建分支。名单未变而缺名（存量第一份整表还没有后来新增的成员、或整表读不出来）时**就地重建一次**：重建的来源次序按目的分两种——边界/播种先读实例（编辑该被吸收），冻结跳的兼容重建先原样复用整表、只为缺的那个名字读实例。
- **三类结果分开可数**（两条车道同形，节点装在 `model_visible_tool_selection_trace`，前门装在 actual-request 工件）：`bundle_ref` / `bundle_revision` 是这一跳字节源的身份，`bundle_compat_rebuild` 是兼容重建（每个在飞会话/节点最多一次），`bundle_fault` 是整表读不出或写不出，`bundle_placeholder_names` 是这一跳定影成占位的名字。写失败不静默降级、也不退回去读活实例：这一跳照旧按重建出来的字节发，配一条带 ref 与坐标的 WARNING。
- **读不出来的判定。** 满盘写坏过的载体是 0 字节，gzip-minimal 降级同理；这类形态一律判为"读不到"并走上面那次重建，**不得解析成空索引当作"名单为空"**——否则摘名，而摘名从那条的起始字节断一次前缀且每跳重摘直到下个边界。
- **占位。** 重建之后仍拿不到参数表的名字**不离开清单**：渲一份占位参数表（`retired_schemas.placeholder_tool_schema`，两条车道同一个生成器，空 `properties` + 一句"这跳没带出参数表，别猜参数"），并跟着定影进整表，所以下一跳逐字节复用同一份占位。占位与删名的断点位置完全相同，这一档不省缓存，管的是语义：清单成员只在重印边界变。开关打开后占位在发送道上才可达（闸门与渲染器同源之后才有名字落到占位），稳态跳不该有占位样本可找。
- **闸门与渲染器同源。** 前门侧这份名单在渲染之前先过一道可渲染性闸门 `_frontdoor_schema_renderable_tool_names`，判据＝活实例 ∪ 删除前快照 ∪ 整表命中。同源这条是硬的：闸门比渲染器窄一档，那些名字就会在到达渲染器之前被摘掉，整表与占位两档结构上不可达。闸门只放行、不改渲染顺序，所以它的存在不会让名单变宽。
- **前门 `names` 显式含合成控制工具** `silent`：它每次装配现场构造，既不在注册表也不在治理集，所以整表的 `names` 尾序必须写入它——漏掉就是功能回归（模型看不见静默工具），不是缓存事件。它们的字节是类内常量，冻进整表的代价是"改这两颗工具的文案要等下一个重印边界"。
- 两份"抄下来的字节"形状不同，读数时别混：删除前快照存的是未归一的 `to_model_schema()`，而前门的参数表要经 `_provider_tool_schemas` 投影才上线，所以快照那一档在前门可能与线上字节有差；整表存的是**投影之后**的渲染结果，回读时原样递出去，因此它天生与上一跳逐字节相同。开关关闭时凡靠 ③④⑤ 才渲出来的名字同时写回逐名载体，下一跳不必再读盘。

漂移规则：

- 普通跳只有在成员集合真的变化时才重算 `tools[]`；同名不同序保持持久化顺序原样不动，不为零收益轮换 schema。
- 重印点=压缩（`token_compression`），前门另加"手动压缩"一条；空闲与换车道都不是重印点。重印取的是"此刻按当轮 RBAC 重新播种会得到什么"，不是退回上一跳的窄清单。
- 清单滞后不是权限滞后，权限收回也不是删名的理由：两条车道的执行准入都与声明解耦——节点按当轮待派发字典查名，前门 `_frontdoor_dispatch_tool_names` = 钉住清单 ∩ 当轮治理可见（治理可见集取不到时退回当轮 callable pool，宁可窄不可宽），它是**可加载面**；模型可见 `tools[]` 的名字源是 state 里那份钉住清单本身——`_frontdoor_tool_schemas_for_state` 按钉住顺序渲染，参数表的取字节次序见上面「参数表的来源」，所以收回与撤窄都不改名册；准入名单另算（`_frontdoor_executable_tool_names` = 本轮 callable：常驻内置 + 契约在场的水合名；声明名再与当轮治理可见求交，非声明名不受回合初快照误拒，`tool_names` 键缺失的旁路才退回派发名单），声明里没 load 过、且不是常驻内置的名字调用一律被拒并回 `load_tool_context` 指引，mid-turn 注册的工具 load 落账后经执行束放行、参数契约由 load 返回承载，`tools[]` 等重印边界才吸收它的参数表（钉死语义见 `tool-hydration-and-callable-chain.md`「钉住的 `tools[]` 与它的滞后出口」）。RBAC 收回在执行侧当跳即拒，而清单继续带着该名字，直到下一个重印边界才真的退场——两次重印之间由一次性 `[RUNTIME_NOTICE]` 的 `denied_tools` 点名；非声明的水合名收回方向走工具态收尾的实时卫生（当跳摘出 callable 与台账）。`denied_tools` 只装**这一跳真在 `tools[]` 里**的名字，名单源＝钉住声明：开关打开后判据直接落在"钉住清单 ∩ 实时授权"（参数表由整表供出，名单里的每个名字这一跳都带着一份字节，供不出的那份是占位，占位名因此也进这一行）；开关关闭时算点还要先过一道 schema 可渲染性（前门 `_frontdoor_schema_renderable_tool_names`；节点侧 `declared_denied_tool_schemas` 本身按实例或删除前快照取 schema）。**前门那一行只有一个算点**：`_frontdoor_declared_denied_tool_names_for_state` = 可渲染的钉住清单 ∩ 实时授权读（`list_effective_tool_names(actor_role="ceo")`，取不到就不印，不拿回合内快照凑）。它必须生效在发送前用 state 重建契约块的那一处——装配路 `message_builder.py` 建的那份在落请求体前还会被 `_refresh_prompt_cache_state` 与发送预检各重算一次，所以尾块加新字段只写进装配层等于没写。拒绝文案四态分开：候选未水化 ⇒ 先 `load_tool_context`；待修复 ⇒ 说"资源上一次装载把它拒了"并照抄资源记录的那份原因（原因里已经带着被拒的载体与原文，见上面「描述预算（160 字符）」），改名、重试、换角色都不放行它，因为拦它的是资源可用性不是授权；已收回或已下架 ⇒ 重试与改名都不会放行；三者都不沾 ⇒ 未知名字。待修复必须排在"无权限"前面判：`_frontdoor_declared_denied_tool_names_for_state` 是实时授权读，待修复的名字在里面同样缺席，所以它照例进 `denied_tools`——那是 repair 的派生结果，按集合次序先判它就把一次装载失败说成一次权限收回，模型接下来所有动作都是去查角色。判据住 `availability_hint(repair_required_reasons=...)`，前门在拒绝处用 `_frontdoor_repair_required_reasons_for_state(state)` 把 `repair_required_tool_items` 的 `tool_id`/`reason` 供进去，与 `_frontdoor_repair_required_tool_name_set` 同一份 state 键（两处一旦不同源，回执就退回那句猜测）。节点道喂同样两份供数：`runtime_context['declared_tool_names']`（这一跳钉住的 `tools[]` 名单，比 callable 宽，"能按名 load"那一档靠它）与 `runtime_context['repair_required_tool_reasons']`（从同一跳的合同 payload `repair_required_tools` 取 `tool_id`/`reason`），四态文案因此在两条车道同形；待修复的名字凭旧契约块真进了派发面时，实例本身就是 `RepairRequiredTool`，由它自带的 reason/warnings/errors 回执，那是另一条道而不是这句的替代。已收回那一档的文案不许指一份不存在的下文：它在自己那一支早退，可调用名单根本不会出现在回执里，所以写"请改用下面名单里的工具"就是把模型送去读一段没有的东西。
- **删除与收回享受同一条缓存待遇**：实例随资源快照消失，但删除流程在 `rmtree` 之前会把该工具的 `to_model_schema()` 抄进进程内快照（`g3ku/resources/retired_schemas.py`，LRU 有界、重启即清空），两条车道的渲染侧在名字没有活实例时取回它——`tools[]` 与上一跳逐字节相同，可复用前缀不因一次删除而断裂，`actual_tool_schema_hash` 也不变。快照随进程一起没了（重启、或目录被外部删掉没留过快照）时，字节由钉住整表供出（开关打开时它是唯一来源，开关关闭时还要经过逐名载体与上一跳原文两档），全部取不到也只渲占位，**名字不会离开 `tools[]`**（占位的字节代价、断点位置与三档计数见本文「Provider Tool Surface」的「参数表的来源」）。尾块照旧点名：它确实在 `tools[]` 里带着一份参数表（供不出的那份是占位）、这一跳调不动（`denied_tools` 的文案因此写成"无权限或资源已下架"）。名字真正离开清单只发生在重印点。治理侧的"禁用"不在这条通道上：策略 `enabled=false` 只收窄授权，实例还在，`tools[]` 继续带着参数表。删除有一条运营闸门要知道：`_tool_usage_summary` 按"任一在飞任务或前门会话**看得见**该工具"就抛 `tool_in_use`，所以链进行中删不掉它——想验"删除落在链中间"必须走空闲删除 + 重启（进程内快照清空）再恢复那条仍钉着该名的链。
- 曝光收窄（候选塌缩、LRU 淘汰 callable）不得把名字从节点清单里删掉；LRU 只管 callable 层，与清单无关。被淘汰但清单仍带 ⇒ 模型看得见参数表、本轮调不动，需重新 `load_tool_context`。
- 工具曝光漂移改变当轮实际请求，但不因此轮换 caller-side prompt cache family；family 变化只留给稳定前缀重写、车道或模型切换、显式 cache-family revision bump 及其他刻意重置边界。`tool_signature_hash` / `actual_tool_schema_hash` 是观测字段，不是"该有新 family"的证据；缓存侧排查步骤见 `context-and-cache-troubleshooting.md`「跨普通 fresh turn 的 tool schema churn」。

provider-facing schema 刻意保持最小：

- 富文本说明留在尾部运行时合同里，provider `tools[]` 只保留 function calling 所需的最小 schema。repair-required 资源不靠轮换 provider `tools[]` 来表达：那两份清单只是运行时摘要侧的指引，清单稳定性优先于缓存连续性。
- 说明性文本与不支持的 JSON Schema 组合子（`anyOf` / `oneOf` / `allOf`）在传输前被剥平，provider-facing schema 只保留 function calling 需要的最小形状；参数正确性的权威仍在运行时校验侧，不要假设线上那份 schema 还保留了内部合同的每个分支。若缓存缺失与 `actual_tool_schema_hash` 的大幅变化同时出现，先查 provider schema 是否从这份最小/稳定形态回归成了富文本形态。

### Pinned Static Declarations（头部钉住块：skill 名单 / 执行策略 / 会话临时目录 / 表情包预算与清单 / 在挂长期任务 / 在跑后台进程 / 可交流会话）

这些回合内不变的声明在前门只声明一次：渲染成 `## Runtime Contract (pinned)`，并进请求体首条 system 文本的末尾（与 `## Capability Exposure Snapshot` 同一载体，不是新消息项，因此尾部重铺那条剥运行时块的路碰不到它）。尾块的省略判定**逐段**看头部原文里有没有那一段：有才省，缺的那段照旧整段留在尾块。判据取头部原文而不是"本轮算出来了"——前门一个回合内有四条装配路，任何一条没写进头部却照样让尾块省略，声明就在整份上下文里消失，模型看不到候选技能也不会报错。

- **skill 名单是全量可见集，每行 `id | name | description`**："选哪个 skill"的判断在模型侧按描述做；工具面同样按可见集全量给出，没有按 query 的筛选或名额。名单按 id 排序；名单为空时整块不钉，三段声明全留在尾块。
- **表情包一节也钉在头部**：`sticker_max_per_reply: <n>` 行与每个包一行的 `sticker_pack` 清单（`g3ku/stickers/config.py::max_per_reply` + `catalog.render_catalog_lines`）在钉住时点冻结，基础提示词按这一行读「每轮最多几张」。包增删、分类改动与发送预算变化都不进重印判据，分别按 `sticker_pack:<pack>` 与 `sticker_max_per_reply` 分节由同一条 `[RUNTIME_NOTICE]` 投递；头部原文里这两节是台账初值，因此第一跳不会把钉住时已有的值再宣布一遍，下次压缩重印才换成当刻值。撤销与投递走同一个台账：只在通知里宣布过、头部从未有过的包在停用后同样投 `sticker_pack:<pack>: none`（台账键也参与 diff），不会因为头部与当刻目录都没有它就静默保留。**空图库也占一节**：`render_catalog_lines` 对空集合不出清单，空库会话的头部因此只剩 `sticker_max_per_reply` 一行；通知若也不说，模型手里就一个可用包键都没有，只能照记忆或人设里的包名瞎试，而 `show_sticker_category` 的拒绝文案又把它指向「契约头里的包键」（同一个空集合）。所以 `sticker_contract_sections` 在扫不到任何包时交出一节 `sticker_packs_empty`，正文以 `(none installed)` 开头并写明「不要发 `[[sticker:...]]`、不要调 `show_sticker_category`」；它和其它合同分节同样只走 `record_contract_sections` 的 diff：新会话台账为空而当刻非空 ⇒ 首次投一条，装上表情包后同一键被宣布为 `none`，再变空重新投。头部永不写这一节（空库时头部只有预算行），载体始终是通知。通知在每回合装配时算一次，点击启停本身不发消息；已由头部覆盖该状态的会话在重印后没有撤销行。
- **「在挂的长期任务」清单也钉在头部**：`### 在挂的长期任务` 一节只列本会话 `status=in_progress` 且根节点 `metadata.continuous=true` 的任务，每行 `task_id | 目标 | 在挂|暂停`（暂停 = `is_paused` 或 `pause_requested`）。目标取 `TaskRecord.title`（创建时 `task` 前 60 字），**不取 `core_requirement`**——后者是每轮内容，会把长期用途显示成"本轮返修"；基础提示词 §2.1 要求长期任务说明的前 60 字写清长期职责，正是为了让这一列可当用途。清单为空时整节不渲染；超过 8 行时以 `另有 N 条，用 task_list(long_term=true) 查看` 收尾。它不做判重、不改 `create_async_task` 参数，只是让模型看见本会话已挂着哪些长期任务；任务增删不投一次性通知，新建与终止都要到下一次重印才反映。取数只走 `list_task_summaries` + `map_task_root_continuous` 的窄读，失败时整节省略。清单不单独存、也不进 `pinned_contract_revision_key`：它随钉住原文一起冻结，任务增删本身不触发头部重印。
- **「在跑的后台进程」清单也钉在头部**：`### 在跑的后台进程` 一节列 `exec background=true` 起、钉住时仍活着的进程。CEO 道按 `session:<session_key>` 取；节点道按任务 scope 取后只留 `entry.node_id` 等于本节点的条目——同一任务的兄弟节点各看各的，legacy 空 `node_id` 条目不出现在任何节点头部。每行 `pid | 用途 | 启动于 | 日志`：用途取 `exec` 创建时必填的 `purpose`（登记表 `label`），为空（legacy）才回退到保留头尾的压缩命令；启动时间用绝对时刻，不写会随钉住变陈旧的"已运行 N 分钟"；日志路径是压缩后回读输出的入口。空表整节不渲染，最多 8 行，按启动时间倒序，溢出写 `另有 N 条更早的未列出`。取数走 `owned_processes.list_owned`，死条目先被 prune；清单不单独存、不进 `pinned_contract_revision_key`，进程增删本身不触发重印——启动回执与退出提醒是两条 delta。`exec` 的 `purpose` 是参数面变化：存量会话的 `tools[]` 在下一个重印边界吸收；在那之前 `background=true` 缺 `purpose` 的回执会点名这个参数，模型可在当跳补上。
- **「可交流的会话」名册也钉在头部**：`### 可交流的会话` 一节列本会话关联边的对端，每行 `- <短标识> | 标题`（短标识是模型面唯一寻址形，取规范 key 尾段前 8 字符），≤8 行 + 溢出指针 `另有 N 条，用 list_sessions 查看`；空表整节不渲染。取数走 `frontdoor_reachable_session_roster`（关联边窄读 + 标题补全），失败整节省略。名册不进重印判据、不单独存，随钉住原文冻结；关联增删由同一条 `[RUNTIME_NOTICE]` 的会话关联两节（抬头常量 `SESSION_LINKS_ADDED_HEADING` / `SESSION_LINKS_REMOVED_HEADING`）按 `session_link_cursor` 宣布一次，**不产生心跳、不唤醒会话**。渲染器版本 `pinned-contract-v8`。节点道不传 provider，天然无此节。关系/短标识/投递合同见 `session-messaging.md`「头部名册与不唤醒的变化通知」。
- **重印判据 = roster epoch + 沙箱档位**。roster epoch 与 `tools[]` 的重印边界同源（`_frontdoor_bundle_recommit_boundary` 返回 True 时递增：token 压缩、手动压缩）；沙箱档位切换是操作员显式动作，允许同跳重印。可见集、同一档位内的受限工具白名单、执行策略与临时目录都不进判据——两次重印之间它们怎么变，头部都逐字节不动，变化由一次性通知纠正。节点道的 epoch 源是 `_node_bundle_recommit_reason`（只有 `token_compression`），名单块钉在节点 system 首条，渲染函数与会话道同一个。`## Capability Exposure Snapshot` 的 `Exposure revision` 是会话钉住值，资源增删不改它；缓存边界细节见 `context-and-cache-troubleshooting.md`「静态声明钉在请求体头部」与「系统提示词的重读跟着记忆块与曝光的戳走」。
- **漂移的表达是一次性持久提示，不是重印也不是每跳重铺**：重印点之间新变为可读的 skill，由 `g3ku/runtime/skill_roster_notice.py` 渲染成一条 `[RUNTIME_NOTICE]` 消息（每行 `id | 名称 | 一句话描述`，末句给取正文的入口），落在本轮历史末尾、两份运行时块之前。同一条消息还承载真正离开可见集的删除/收回（`Skills removed from this session:`，一行一个 id，末句指向 `load_skill_context` 三态回执；仍可见但 repair-required 的不算删除，由 `repair_required` 节交代），以及长期记忆增量（`### Long-term memory updates` 一节，退场行在 `Deleted memories:` 一节，按 `memory_cursor` 消费记忆修订；头部基座只在压缩边界更新，规则见 `runtime-overview.md`「Memory Runtime State」），各节都空时不投。投递的那条同时写进该车道自己的 durable 载体（前门＝请求体基线，节点＝`message_history`，随逐跳落盘的节点历史一起持久化），因此之后每跳都待在可复用前缀里，不重铺。节点侧只挂发送投影时它靠同回合 append 链带着，历史重建（重启、续跑）后就不在上下文里了，而台账已记"投过" ⇒ 那个名字从此不会出现；头部字节不受影响，因为重印判据里没有可见集。**检测与投递每跳只有一处**：前门在 `_frontdoor_send_preflight_snapshot`，节点在 `ReActToolLoop._apply_node_skill_roster_notice`（同一跳先由 `_apply_node_skill_roster_head` 钉住头部）。其它装配点不读台账——一条回合内多个装配点共用一次消耗式读时，先跑的把差集领走、真正落请求体那处永远拿空。live 取样：前门 `_frontdoor_live_visible_skills`，节点每跳经 `runtime_context['live_skill_roster_supplier']`（supplier 由 `MainRuntimeService._node_skill_roster_supplier` 注入、`NodeRunner._runtime_context` 递进，取数失败才回落帧里的 `visible_skills`）。台账字段 `skill_id / recorded_at / delivered_at / superseded_at` 是"新增是否已宣布"的唯一判据，`skill_visibility_cursor.known_live_skill_ids / known_readable_skill_ids` 是"删除/收回是否已宣布"的唯一判据，都不靠扫渲染文本；作用域分桶为前门 `session:<session_key>`、节点 `node:<task_id>:<node_id>`。首次装配时游标以头部钉住名单为初值，因此钉住时点之后消失的名字补报一次；之后每次装配更新，同一批只报一次；压缩与截断清空游标，下一跳以新头部/实时集重新播种，不重复宣布。头部钉住块里那份名单算"已宣布"，所以第一跳不会重播整份名单，被头部吸收的条目同时从台账摘掉（块不无限涨）。合同分节同一条判据：`pinned_contract_section_values` 从头部原文取出"已覆盖"的每一节当台账初值，因此头部写出的那句与 `_frontdoor_contract_notice_sections` 的当刻值必须逐字相同，差一个词就被判成变化、每个重印边界重投一次；两边都从同一个构造函数取数（档位措辞的状态/事件两档见 `sandbox-execution-plane.md`）。台账落盘：前门写连续性侧车 `skill_roster_notice_context`，节点写 `node.metadata`，因此重启与 pause-resume 后不重复投。恢复方向**只在载荷真带这个键时**才覆盖进程表——手动压缩重写出的基线载荷本来就不带它，无条件覆盖等于抹掉台账，那一跳就没有名字可搬（排查"压缩后没带回名单"时先看侧车里这个键在不在）。手动压缩的搬运点在回合起点：待重印标记被消费之前先把名单补回 durable 基线，这样同一跳的种子就带着它。
- **控制台动作单独成节，归因只在写入点**：控制台对表情包、长期记忆（含 note）、工具、skill、人设、会话档位与受限档工具列表的写操作，在成功落盘后向 governance sqlite 的 `operator_actions` 追加一行（`main/governance/operator_actions.py`，`MainRuntimeService.record_operator_action`）；记录失败只告警，不作为写操作的前置条件。模型自己改 skill 文件或经记忆 agent 提交走状态差车道，不写这张表，所以状态差永远不需要猜来源。下一次装配把游标之后的动作渲染成 `### Operator actions (from the console)`，排在同一条 `[RUNTIME_NOTICE]` 的最前面，一条动作一行（英文，以 `The user (operator)` 开头；最多 20 条；余下留到下一跳）。游标 `operator_action_cursor` 与 skill 台账同住 `skill_roster_notice_context`：首次投递只对齐到最新，不重播会话/节点创建前的动作；压缩与截断不重置游标，已投过的动作不重复；表按 2000 行保留，越过窗口的会话下一次对齐。前门可见全局、本会话、本地记忆与所属群的记忆动作；节点只收工具/skill 的全局动作（节点通知不渲染表情包清单、记忆与人设）。长期记忆的编辑/删除是异步入队，动作行写 `requested`，实际改动仍由 `### Long-term memory updates` / `Deleted memories:` 交代。
- **压缩跳收口**：内联 `token_compression` 采纳处与手动压缩（待重印标记被消费的那一跳）先剥离旧 `[RUNTIME_NOTICE]`，清空 `contract_sections` / `memory_cursor` / `persona_cursor` / `qq_identity_cursor` / `skill_visibility_cursor`；头部按当刻名单重印，下一跳的单生产者以新头部/实时集重新播种，新增不重播、删除/收回不重复宣布。`carry_records_for_compression` / `carried_stages` 仍是台账的兼容搬运原语（同一压缩只搬一份，不可读的写 `superseded_at` 退场），当前压缩收口不走它。这一跳的可复用前缀反正已经断在整段正文重写上，所以不做额外缓存优化。压缩也碰不到它：提示不是摘要块。编辑重发/Fork 截断按 `recorded_at` 撤回晚于截断点的台账条目，与历史同源，否则那个名字从此再也不会出现；截断同时清空 `skill_visibility_cursor`，让下一跳从新头部重新播种。
- 文案是英文（模型可见文案统一英文）：新增抬头固定 `Skills newly readable in this session:`，删除/收回抬头固定 `Skills removed from this session:`；新增行给 `id | 名称 | 一句话描述` 与取正文入口，删除行只列 id 并指向 `load_skill_context` 的三态回执；两节都限定作用域在本会话，不写"我会替你保留"这类运行时承诺。
- 宣布范围是 `available` 为真的那批：`available=False`（repair-required，如 `missing required bins`）既不进头部名单也不进台账，因此不会被宣布成"新增可读"——模型 load 它只会拿到 repair 载荷。这类技能被修好、真的可读时，那一跳照常宣布一次（台账没记过它）。
- 模型整段复读这条提示时按 `strip_skill_roster_notice_echo` 从抬头处截断，与运行时块回显同一处置、同一个 `ECHO_STRIP_ENABLED` 开关。
- 提示只进请求体与 durable 基线，**不进用户可见转录**（转录行由会话持久化），也没有前端显示事件——会话流里不为 skill 名单变化画任何行；技能本身在 Skill 管理页可见，模型侧那份提示是唯一出口。
- **被删/被收回的名字留在头部名单里直到下一次重印**，同时由同一条 `[RUNTIME_NOTICE]` 的 `Skills removed from this session:` 投一次名单；真正离开可见集（删除、停用、RBAC 收回）才进这一节，仍在可见集里的 repair-required 由 `repair_required` 节交代。模型去 `load_skill_context` 时由三态回执告知原因：`skill_deleted`（注册表无记录）/ `skill_not_permitted`（有记录但角色不可见）/ repair 载荷。skill 没有候选闸门——可见性由 v2 的治理实时可见集强制，回合初 stale 快照不会误拒 mid-turn 授权的名字。
- 载体的份数按车道。**会话道三份**：会话对象属性、按 `session_key` 分桶的进程表（LRU 封顶），以及连续性侧车里那份**原文与重印代数**（`pinned_contract_text` / `pinned_contract_revision` / `pinned_contract_skill_ids` / `skill_roster_epoch`，由 `tool_contract.restore_pinned_contract_state` 在恢复时一次写回前两份）。同回合内不同装配路拿到的 session 不是同一实例，而 `state` 里的键会被归一化白名单静默丢掉、不能当载体；读的时候进程内那两份都读，判据键相同就复用同一串原文。**节点道两份**：进程表，加上节点自己的耐久载体 `model_visible_tool_selection_trace['pinned_head']`——写帧时由 `ReActToolLoop._node_pinned_head_carrier` 导出，跳开始时由 `_restore_node_pinned_head_from_frame` 读回；装在 trace 里是刻意的，那份 dict 已整份持久化，而新增帧顶层字段要跟七个归一化写点（与 `declaration_schema_backfill` 同一处置）。耐久那份**只在进程载体为空时**才读回（会话侧还要"载荷真带这些键"才覆盖）：本回合刚跨过重印边界时耐久载体里存的还是旧原文，覆盖回去等于把刚重印的那一遍抹掉。耐久载体管的就是那一刻：进程载体空了（重启或被 LRU 顶掉）的那一跳若没有可复用的原文，只能按当轮可见集重渲——头部是请求里第一条消息，重渲一行（少一行也一样）就顶掉身后全部存活正文。判据键由 roster epoch + 沙箱档位算出（执行策略、临时目录、受限工具白名单不进键），epoch 必须按持久值写回而不是从头计，否则键与存下的原文对不上，恢复等于没恢复。
- 重启会让进程表清空、首跳重算一次，但**重算不等于改字节**：边界没动时渲染出的还是同一串，头部逐字节不变。只有边界真动了才付出那一次头部重写。
- 合头部一律**先摘再拼**，摘的位置是抬头行的**首次**出现（不是末次）：续跑回合的头部来自上一跳请求体种子、本身已带一份块，直接追加会把同一份块叠两遍并永久留在携带正文里（实盘抓到过 11,379→12,960 字符的双块头部，之后每跳都带着）。
- 节点道的 `candidate_skills` 仍留在运行时合同 **payload** 里（`extract_node_dynamic_contract_payload` 把它交回派发侧，是机器状态），但不渲染进尾块正文——渲染面由头部名单 + 注入块承载。删渲染行不动派发行为，不是一次缓存搬家。

## 10. 资源目录代检查与语义目录新鲜度

skill / tool 目录可能被编辑器、git 或外部进程直接改动，注册表不会自己收到通知，所以运行时按节拍做一次"代"比对：

**活资源住数据根，代码树只是种子。** 生产侧资源管理器的 workspace 统一取 `resource_workspace()`（＝`data_root()`，见 `g3ku/deployment/data_root.py`），所以 `skills/`、`tools/` 落在数据根——升级永不触碰（数据根与 `.venv`/`.git` 同属受保护项）。代码树里的 `skills/`、`tools/` 退化为内置种子，由启动播种 `seed_workspace_resources(data_root(), seed_root=<安装根>)` 迁移到数据根：首迁把代码树资源（含用户自建，此刻它们还在代码树里）全量带过去；之后按指纹台账 `<数据根>/.g3ku/resource-seed-ledger.json` 三方判定传播内置更新——目标内容==新种子即最新、目标==上次播下的种子指纹（用户没改）则覆盖为新版、其余（用户改过/首迁即不同）保留用户那份并记冲突日志，**绝不无声覆盖**。容器车道用 `G3KU_RESOURCE_SEED_ROOT` 指只读代码镜像，env 优先于显式种子源。资源管理器的 workspace 抽象不变（单测仍按 tmp workspace 构造），只是生产调用方把它路由到数据根。

重载按指纹重建实例；被替换的实例在丢弃前调用 `close()`，这是工具释放跨调用资源（驱动 / 连接 / 子进程）的唯一挂点。

- 节拍由 `resources.reload.poll_interval_ms`（JSON 侧 `resources.reload.pollIntervalMs`）节流，默认 1000ms；配成 0 表示每个调用点都允许比对。
- 比对面是 `capture_resource_tree_state()` 产出的 `{"skills": {name: 目录树指纹}, "tools": {...}}`，指纹来自 `ResourceRegistry._tree_fingerprint(资源目录)`。注册表缺失或目录为空时快照为空，比对直接返回"无变化"，这不是错误态。
- 指纹覆盖目录树里每个文件的相对路径、`mtime_ns` 与字节数，`__pycache__` / `node_modules` / `.git` / `.venv` / `venv` / `env` / `.pytest_cache` / `.ruff_cache` 这些目录整体不参与；软链接目录不进入递归。也就是说"改了正文一个字节"能被发现，而"原地替换成一个同大小且 mtime 未变的文件"不能。
- 打不开的子树（权限拒绝、路径过长、被占用）不进指纹：扫描对 `os.scandir` 失败只跳过该目录、不抛错——抛错会哑掉整条自动重载车道。代价是那棵子树里的正文改动判不出来，所以失败集合本身必须可见：集合变化时发一条 WARNING 点名根目录与最多 5 个失败路径（并给出总数），全部可读回来时补一条收口，同一失败集合不随每条 `exec` 命令刷屏。排查"改了 skill/tool 正文而运行时毫无反应"时，先在日志里搜 `resource fingerprint:`，有告警就说明差异集里缺一块。
- 这条扫描跑在 worker 的事件循环线程上，且是每条 `exec` 命令都要付的成本，所以它的单价必须按实盘规模看：skills 60 个目录 1659 个文件 + tools 33 个目录 93 个文件，一次全量扫描实测 45–50 ms。指纹吃 `os.scandir` 随目录枚举一并返回的目录项元数据；改成"先收集路径再逐个 `stat()`"实测回到 132–150 ms。
- 没有上一份快照时必须先 reconcile，不能只把当前磁盘状态记成基线：`refresh_changed_resources` 在基线为空时执行一次全量 `reload_now`，`maybe_refresh_external_resource_changes` 在没有基线时走同一条路径。只记不比会把"基线之前落盘的改动"永久吸进基线，之后再无 diff。bootstrap 在 `resource_registry.refresh()` + 角色策略同步完成后立即记一次基线，正常路径因此不会在首个回合多付一次全量重载。
- 三个比对点共用服务侧那一份基线（`_resource_tree_state_cache`）：CEO 前门的节流拍、`exec` 工具每条命令结束（`trigger='tool:exec'`）、管理端显式路径。命令侧不携带自己的快照，所以一条命令只付一次扫描；又因为基线就是"上一次扫描时的树"，命令执行前后之外发生的外部编辑同样会在下一个比对点被抓到，不存在被跳过的变更。
- 指纹变化时才动作：`refresh_changed_resources(trigger='external-resource-generation-check')` 重建受影响资源，随后清空 `_node_context_selection_cache`（节点上下文选择里缓存着旧的候选与在场结论）。差异集里的 skill / tool 名字只随返回值一起报数：`_sync_catalog_targets` 不回写语义目录，`catalog_synced` 恒为 `False`，所以那个字段的意思是"这里没做同步"，不是"按差异同步过了"。
- 管理端保存或编辑资源走的是显式路径（`refresh_resource_paths` / `refresh_paths`，trigger 为 `path-change`），它同步刷新注册表并当场重记基线；各条路径共用同一份基线，所以编辑后的一拍不会因为节流而漏掉变化。
- 管理端 `POST /api/resources/reload` 只在本进程执行 `reload_resources`；在 web 模式下它随后向 worker 下发 `reload_resources` 命令（`task_id=None`，与 `refresh_runtime_config` 同一条 worker 命令车道），响应里带 `worker_reload: {requested, command_id, status}`。worker 执行该命令时调用自身的 `reload_resources`。命令只保证两侧都重载，不改变 web 与 worker 各持一份 generation 与基线的事实。
- 装载失败留下的 `RepairRequiredTool` 实例不跨刷新存活：下一次刷新（`reload_now` 或定向 `refresh_paths`）按目录重建描述符并重跑 import，源文件修好即放行。唯一把坏实例带过刷新的分支是**这一次刷新时该工具仍有在飞引用且指纹已变**——`_locks.is_busy` 那一支把旧 descriptor 与旧实例原样搬进新快照并 `mark_pending_delete`，于是拒因仍指向第一次失败那条文本，直到引用释放后的那一拍才换掉。这条分支留一行读数：`repair_required tool carried across reload: <name> refs=N pending_delete=True reason='…'`。排查"文件已改好还被 repair_required 拒"先搜这行；没有这行说明卡点不在资源装载道，而在准入名单，按 `tool-hydration-and-callable-chain.md`「契约不在场时发生什么」那组成员位读数判。
- web 与 worker 各持一份 `ResourceManager`，各自从 1 开始数 generation，并把状态写进同一份 `resources.state.json` —— 文件里的 generation 与 `available` 只描述"最后一个写它的进程"。判"某一次拒绝时那个进程看到什么"要按进程读日志（`console.log` 是 web，`managed-worker.log` 是 worker，两边的 `resources reloaded via <trigger>` 节拍彼此独立）。
- 维护要点：新增会进入上下文选择的缓存时，必须在这条差异路径上一起失效，否则外部改动的 skill/tool 正文会长期以旧指纹参与候选与描述投影。

## 11. Model Path Anchoring Contract

文件系统族（`filesystem_write|edit|move|copy|delete|propose_patch|stat`）、内容道（`content_open|search|describe`）接受的 `path`，以及 `exec` 的 `working_dir`，有四种形态，落点规则只在本文档说一次：

- 裸文件名（不含目录分隔符）→ 本次调用所属的临时目录，即 `runtime['task_temp_dir']`。节点道是任务临时目录；CEO 前门把会话临时目录注入成同一个字段，所以两条车道共用一条判据。
- 带目录段的相对路径，或 `{workspace}/<相对路径>` → 项目根。
- `{temp}/<相对路径>` → 同第一条。
- 绝对路径 → 逐字节按给定使用，任何一层都不重写、不 re-base。

三个 token 挂三个根：`{workspace}` 是项目根，`{temp}` 是数据根的 `temp/`——任务级 `<数据根>/temp/tasks/<任务>`、会话级 `<数据根>/temp/ceo/<会话>`，`{data}` 是数据根本身。`exec` 给子进程的 `TMP`/`TEMP`/`TMPDIR`/`G3KU_TMP_DIR`/`G3KU_TEMP_DIR` 与写失败正文的 `landing-park` 都跟着 `{temp}` 那一个根，所以模型 spawn 的脚本中间产物也落在数据根一侧。`task_temp_dir` 的准入判据是「在项目根内**或**在 `<数据根>/temp/` 之下」：前者让存量 meta 里仍写着安装根 temp 的任务照旧可用，后者把临时内容放出去；数据根的其余部分（任务库、日志、配置束）不在模型可写面内。该判据与 `restrict_to_workspace` 开关无关，两条车道各自无条件生效，判否的一侧静默回落到规范临时根而不是报错。

判据是「有没有目录段」，不是「像不像临时文件」：裸文件名没有可供推理的锚，模型的意图就是自己的 scratch 目录；而带目录段的形态绝大多数指向仓库内文件，把它默认进临时目录会让一次源码写入在错误位置返回成功。

`{data}` 无条件出现在合同、`path_anchor_tokens` 与 schema 里，包括数据根与项目根重合的安装。两个根重合时它们指向同一个目录，但职责不同：`{workspace}` 是仓库与沙箱锚，`{data}` 是交付与体积数据锚。按两根是否重合增减 token 会让模型在默认安装里根本没有交付锚名，把项目根读成"放哪边都一样"；而操作员第一次设置数据目录时新增那一行会把钉住头部改写一次，每个在跑的会话因此重付一遍前缀。

正式交付物的默认落点是 `{data}/output/`。用户或任务指定了别的位置就按指定的绝对路径写；`output/` 不存在时由写入方创建。这条路径只在本文档与 `PATH_ANCHOR_RULE_TEXT` 里各存一份表述，三条模型可见提示词（`ceo_frontdoor.md`、「执行节点」、「验收节点」）都只指向 `path_anchor_rule`，不抄第二份。

任务临时目录与会话临时目录都不是交付落点，这条判据不依赖任何自动清理动作：任务临时目录随终态回收只在 `G3KU_TERMINAL_TEMP_DIR_CLEANUP_ENABLED` 开启时发生（默认关闭，见 `operations-and-maintenance.md`「关键状态文件与目录」），会话临时目录没有任何清理车道——删会话带走的是连续性快照、请求取证、回合边界与上传目录，不含 `temp/ceo/<会话>`。提示词里印"temp 会被清理"会让模型以为运行时替它收尾，是一句做不到的承诺。

展开只发生在路径参数上：`exec` 的 `command` 正文原样交给 shell，写在里面的 token 不展开。锚点代表一个绝对前缀，整体用作路径开头才有意义——塞进一条绝对路径的中段，展开后得到的仍是无效位置。

四条不变量：

1. 落点闸门判的是解析后的绝对路径，与输入形态无关。legacy `workspace/tmp`、越界使用系统临时目录、`tools/` 注册面、托管产物必须落 temp 这四道闸门对四种形态同样生效；放开相对路径不削弱任何一条守卫，也不依赖「模型给的是绝对路径」这个假设。
2. 工具结果回显的始终是解析后的绝对路径，模型侧、轨道侧和审计面读到的都是落点而不是输入串。
3. 项目根的锚是 `agents.defaults.workspace` 的一次性解析，不随进程当前目录漂移（解析与冻结口径见 `config-and-models.md`「`agents`」；从二级 worktree 起进程时锚即那棵 worktree，见 `operations-and-maintenance.md`「关键状态文件与目录」）。临时根另有自己的锚：`g3ku/deployment/data_root.py` 解析出的数据根，两条车道都调同一个函数取它，不在各自模块里拼路径。
4. 两条车道的合同出自同一个渲染点，不允许各自措辞：`g3ku/utils/helpers.py` 的 `PATH_ANCHOR_RULE_TEXT` 与 `path_anchor_tokens()` 是唯一来源，节点道把它们放进 `runtime_environment.path_policy`（含 `path_anchor_tokens`，三个 token 恒定列出），CEO 前门把它们放进合同块的 `path_anchor` / `path_anchor_rule` 两行（静态句随钉住块进头部，头部没带时照旧落尾块）。`ceo_frontdoor.md` 不复述落点规则，只指向 `path_anchor_rule`。回归用例钉住"两处渲染的规则句逐字节相同"。

例外：`create_async_task.file_targets[].path` 只接受已存在的绝对路径。派发方携带的是跨任务作用度的用户附件，绑到某一个任务的临时目录会指错目标（同 `web-and-admin.md`「Image Upload Gating」）。

抄错前缀的拦截判据：绝对路径与项目根**只在靠前的某一段分叉**（分叉点不得晚于项目根段数减 4），且分叉之后**仍逐段复刻项目根的后续 ≥3 段**时，判为"整条前缀被重抄、其中一段打错"，写入被拒并在错误里给出按项目根重拼后的目标路径。判据不成立就不拦，所以合法出项目根的交付（桌面、输出目录）与项目内新建目录都不受影响——它们不复刻那条项目尾。这条判据排在其余落点闸门之前，因为"该写哪儿"比"别写系统 temp"更能让下一跳直接修对。写族被拦时正文同样进 `landing-park`（见下），编辑/移动/复制/删除没有新正文，只报错并给出目标。

写/改的落地校验（`write_validation_commands_by_ext` / `edit_validation_commands_by_ext`）不通过时，工具**仍然返回 error**，但被拒的正文不会被删：它先被复制到 `<临时根>/landing-park/park-XXXX/<原名>`，再按 `rollback_on_failure` 回滚目标位置，结果行里给出该绝对路径并提示"在那儿修好再 move 过来，别重写正文"。留痕走同一条 `_record_node_file_change` 路径，所以审计面看得见这笔停车。停车目录就在调用方自己的临时根下面，因此它继承该目录的保留与清理策略（见 `operations-and-maintenance.md`「关键状态文件与目录」的 `temp/tasks/`、`temp/ceo/` 两条），不另设回收器。实盘量级：写失败 119 条里 85 条属于这一类。
