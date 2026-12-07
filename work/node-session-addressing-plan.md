# 节点 ↔ 会话定向寻址 + 去除 hop 唤醒闸

## 0. 靶子与现状（2026-12-07 核到行）

用户诉求（本轮确认版）：

1. **一个会话只有一个短 id**——不是给节点开目录工具。模型面不得出现第二个可用 id。
2. **唤醒预算若有误伤风险则去除，包括现有的**（会话↔会话 hop 上限）。
3. **节点收到其他会话的通知时，通知里额外一句「回复此会话用通知里的会话 id，不能用 frontdoor」**。
4. **节点→会话允许写会话 id 定向发消息**（授权白名单，见 D7）。

### 0.1 会话短 id：一个会话一号在存储层已成立，写地址层有一处违反

- `main/storage/sqlite_store.py:3214` `get_or_create_session_short_id`：命中已有行直接返回已分配的号（`:3224-3227`），分配一次即冻结；`:3202` `_allocate_session_short_id` 撞号时延长 / `-2` 后缀，**只影响后分配者**。`session_aliases.session_key` UNIQUE + `short_id` 部分唯一索引。
- **违反点**：`main/service/runtime_service.py:7840` `resolve_session_address` 的解析顺序是 短 id → `resolve_session_alias`（`s{n}`）→ 前缀 key。`_deliver_frontdoor_target:7537` 先问它，`:7542-7544` 只在 `s\d+` **落空**时给 `session_missing`——所以模型今天写 `s1` 仍然能寻址到同一条会话。
- **两个读侧 legacy 消费者必须保留解析**（不能一刀切删）：
  - `g3ku/heartbeat/session_message_scanner.py:94-109` `_source_short_id`：存量信箱行盖的是 `source_alias=s{n}`，解析回规范 key 再取短 id。
  - `g3ku/runtime/frontdoor/_ceo_runtime_ops.py:5175-5192` 名册台账 `known` 归一（避免换标识那版播一场假「全移除 + 全新增」）。
- 存储层测试钉子：`tests/test_session_link_store.py:71-74`（`resolve_session_alias`）、`:120`、`:191`（`resolve_session_address`）。

### 0.2 hop 闸：量的是链长，且静音的是唯一该知道逃生口的一方

- `main/runtime/session_links.py:11` `SESSION_MESSAGE_HOP_CAP = 8`（**整个模块只有这一个常量**）。
- `main/service/runtime_service.py:231` import；`:7585` docstring；`:7610-7615` hop **只在带 `reply_to` 时 +1**；`:7635` `wakeable = hop < CAP`；`:7650` payload 键；`:7660` `wake` 回执字段；`:7667-7671` 发送侧 notice。
- 唤醒闸消费侧：`g3ku/heartbeat/session_message_scanner.py:17-18`（docstring）、`:146`（透传）；`g3ku/heartbeat/session_service.py:615-618`（docstring）、`:625`、`:643`（`if self._started and wakeable` 才 request wake）；`g3ku/heartbeat/prompt_lane.py:804-808`（收件侧「reached its wake budget」文案）。
- 误伤证据（写进 PR 描述，不改代码注释）：
  1. hop 量的是**链长**，不是重复度也不是速率——一段合法的 9 轮往返协调，第 9 条被静音；
  2. `session_inbox_no_wake` 与 notice 只出现在**发送方**回执，收件方要等别的事唤醒才在 `prompt_lane.py:804` 看到那句；而文档给的续链办法（收件人显式发新消息）恰好交给那个没被叫醒的一方；
  3. 不带 `reply_to` 的消息 hop 恒为 0（`:7633-7635`），模型省略 `reply_to` 即可无限互醒——它没达成宣称的目的。
- 测试钉子：`tests/test_session_link_delivery.py:166` `test_hop_cap_lands_without_wake`（`:154` 断言 `wakeable is True`）；`tests/test_session_message_heartbeat.py:25/39/68/102-107/120-127/157/165`。
- 模型面文档：`tools/send_message/toolskills/SKILL.md:18`（"A chain stops waking the peer after 8 hops"）。

### 0.3 节点→会话：只有 frontdoor，落点写死任务归属会话

- `main/service/runtime_service.py:7146-7164` `_deliver_node_message_from_node` 的 `frontdoor` 分支 → `deliver_frontdoor_message:7290`，落点 `session_id = task.session_id`（`:7314`）；`:7165-7185` `chatbox` 分支；`:7186-7189` **裸 id 一律当 `node:`**。
- `main/runtime/node_relationships.py:88-116` `messageable_target_ids` 只给 parent / 节点 id / `frontdoor` / `chatbox`；`runtime_service.py:7279-7288` `_messageable_targets` 只是包一层。
- 节点工具面 `main/runtime/internal_tools.py:484-547`（`SendMessageTool` description `:503-516`、parameters `:527-547`）没有会话目标。
- 验收节点两侧都不通：`runtime_service.py:7147-7155`（节点→frontdoor）、`:7309-7310`（frontdoor→节点 `acceptance_node_not_messageable`）。

### 0.4 会话→节点的来信不带任何会话标识

- `runtime_service.py:7674-7702` `_deliver_frontdoor_node_target` / `:7704-7734` `_deliver_frontdoor_task_target` 调 `deliver_control_node_message(origin='frontdoor', expects_reply=True)`——**不传任何会话标识**。`_deliver_frontdoor_node_target:7684-7685` 校验 `task.session_id != session_id → not_session_task`；`_deliver_frontdoor_task_target` **不校验归属**（跨会话给任务根节点捎话是现行允许的行为）。
- **坑 1（会静默丢字段）**：`runtime_service.py:331-350` `_WORKER_NODE_MESSAGE_FIELDS` 是 web 角色经 worker 投递时的字段白名单，新字段不加进去会被裁掉。
- payload 构造：`runtime_service.py:6832-6846`（`expects_reply` / `reply_via` / `mirrored_from` / `source_awaits_inspection` / `external_event_id`）；fingerprint `:6706-6708` 只算 kind + `source_node_id` + 正文 + ref（**不要把会话 id 塞进 `source_node_id`**：它参与指纹且读侧当节点 id 用）。
- 渲染：`main/runtime/node_message_text.py:55-58` `_PREFIX_RE` 认 `来自会话，ID是[^，\n]+，内容为：`（header 的 ID 位已有形状，改 ID 位不用改正则；**另起一行会破坏尾块去重与 `strip_node_message_prefix`**）；`:142-170` `render_node_message_text`（尾句 `elif` 链 `:160-169`）；`:117-129` 两个 payload 读数。注入侧**唯一**调用点：`main/runtime/node_runner.py:287-307` `_notification_rendered_text`。
- 镜像：`runtime_service.py:6851-6873` + `_mirror_delivery_to_acceptance:6916-6967`（只传 `mirror_of`，不传 `expects_reply`）；`main/runtime/node_message_kind.py:94-96` `ACCEPTANCE_MIRROR_KINDS` 含 `frontdoor_notice`。
- 提示词漂移：`main/prompts/node_execution.md:83` 写「根节点还可发给 `frontdoor`」，而代码允许任何执行节点（`deliver_frontdoor_message:7298-7303` docstring 明说）。
- 接收侧渲染：`g3ku/heartbeat/prompt_lane.py:698-748` `_frontdoor_node_message_lines`（扫描器 `g3ku/heartbeat/frontdoor_message_scanner.py:43-79` 按**行上的 `session_id`** 入队，payload 逐字段搬）。

## 1. 设计决定（带默认值，用户可否决）

| # | 决定 | 默认 | 理由 / 代价 |
|---|---|---|---|
| D1 | 一个会话一个短 id | **写地址只认 short_id 与 `session:` 前缀规范 key**；`s{n}` 退化为只读（存量信箱行 `source_alias`、钉住头部、名册台账）。读侧 `resolve_session_address` 保持原样，新增写侧 `resolve_session_target`（无 alias 回退） | 读侧两个消费者（§0.1）依赖 legacy 解析；写侧关掉才真正做到「一会话一号」 |
| D2 | hop 闸 | **整体删除，含会话↔会话现有那条**：`wakeable` 恒真、恒请求唤醒 | 误伤证据 §0.2 三条；且它没达成宣称目的 |
| D3 | 替代闸 | **不加任何替代硬闸**（速率 / 预算 / 链长都不加）；`chain_id` / `hop` 继续由运行时盖章，退化为**纯读数**（写进 payload 与回执，不参与任何闸） | 任何硬闸都会误伤突发合法消息；出烧 token 事故再议。`reply_to` 的链语义（必须命中自己信箱、继承 chain、hop+1）不动，改动面最小 |
| D4 | 来信来源会话 | 新增**运行时盖章**的 payload 键 `source_session_key` + `source_session_short_id`；`source_node_id` 保持空；header 的 ID 位填短 id | 模型传不了；正文与 fingerprint 一字不动；header 形状不变所以 `_PREFIX_RE` 不用改 |
| D5 | 跨会话回投尾句 | 新增 payload 键 `reply_session_short_id`，**仅当来源会话 ≠ `task.session_id` 时写**；渲染层每跳重算；优先级 **chatbox > 跨会话 session > frontdoor > mirror**，`source_awaits_inspection` 继续叠加 | 同会话来信必须保持 `FRONTDOOR_REPLY_TAIL` 原样，否则会对着自己的 frontdoor 说「别用 frontdoor」；跨会话那条必须**顶掉** frontdoor 尾句，否则等于没写 |
| D6 | 验收镜像行 | 镜像行**不挂**跨会话回投尾句，保持 `ACCEPTANCE_MIRROR_TAIL` | 验收节点本来就不能发消息（`acceptance_node_not_messageable`），教它回投是噪声 |
| D7 | 节点→会话授权 | **白名单 = 该任务收到过的 frontdoor 来信来源会话 + 任务归属会话**；白名单外一律拒收并回 `legal_targets`。不建关联边、不跑会话侧 ACL | 会话→会话的关联边是 ACL；节点若能凭空给任意会话发消息，等于让第三方档会话借节点闯进操作员会话并唤醒它。白名单天然覆盖「回信」这个真实需求，且不需要给节点开目录工具 |
| D8 | 节点道寻址 | **只认显式 `session:<short_id>`**；裸 id 保持 node 语义 | 前门是 node → task → session 顺序（会遮蔽会话）；节点道照抄会让 8 位十六进制短 id 遮蔽节点 id |
| D9 | 落箱车道 | 复用 `frontdoor_node_messages`，把行的 `session_id` 写成**目标会话**；新增 `deliver_node_session_message`（形状照 `deliver_frontdoor_message:7290`）。**不复用** `deliver_session_message` | `FrontdoorMessageScanner` 本就按行上 `session_id` 入队，扫描器 / 心跳渲染 / 唤醒全现成；`deliver_session_message` 会盖 `source_session_key`、跑关联边 ACL、跑 chain，语义不对 |
| D10 | 节点回信唤醒 | 落箱并唤醒，与 `deliver_frontdoor_message` 现状一致；**不加 hop / 预算闸** | 依 D2 / D3 |
| D11 | 目标合法性 | 节点道**不复用** `session_link_problem(target, self_key=...)` 的 self 判定（节点没有「自身会话」，传 owner 会把 owner 误判成 self）；只判存在性与不可投递档（`internal:` / `china:` / 隐藏 ext） | `g3ku/runtime/session_link_policy.py:38-63` 的 self 分支对节点道不成立 |
| D12 | 节点道发现面 | **不渲染会话名册、不给节点 `list_sessions`**；模型面只出现来信签名里的 short_id 与 `legal_targets` | 维持「节点道不参与目录」，最小权限、零新工具面 |

**超出 4 条诉求的一项建议（可否决）**：节点投给**非归属会话**时，接收会话侧的 `_frontdoor_node_message_lines`（`prompt_lane.py:698-748`）应加一行来源会话说明，否则那个会话可能把别人任务的节点消息当成自己的任务进展/终态。这是需求 2 的镜像面，不做不会报错，但会留下误读。

## 2. 阶段与落点

### P1 写地址只认短 id（D1）

`main/service/runtime_service.py`
- 新增 `resolve_session_target(token)`：短 id（`store.resolve_session_short_id`）→ `session:` 前缀规范 key；**不做** `resolve_session_alias` 回退。
- `_deliver_frontdoor_target:7537` 与 `_deliver_frontdoor_session_target:7557` 改用 `resolve_session_target`。
- `:7542-7544` 的 `s\d+` 分支保留（落空仍 `session_missing`），这样模型写 `s1` 得到的是明确拒收而不是 `target_not_in_task`。
- `resolve_session_address:7840` **不动**（读侧两个消费者依赖它）。
- `legal_targets`（`_frontdoor_legal_targets:7743-7777`）已只列 short_id，无需改。

### P2 删除 hop 闸（D2 / D3）

- 删 `main/runtime/session_links.py` 整个模块 + `runtime_service.py:231` 的 import。
- `runtime_service.py`：`:7585` docstring 去 hop 句；`:7635` `wakeable` 恒真（**保留 `chain_id` / `hop` 写入 payload 与回执**，纯读数）；`:7660` `wake` 恒 `session_inbox`；删 `:7667-7671` notice。
- `g3ku/heartbeat/session_message_scanner.py:17-18` docstring、`:146` 透传键删；`g3ku/heartbeat/session_service.py:615-618` docstring、`:625`、`:643` 唤醒闸删（无条件 request wake）；`g3ku/heartbeat/prompt_lane.py:804-808` 删。
- `tools/send_message/toolskills/SKILL.md:18` 去掉 8 跳那句。
- 存量行兼容：payload 里的 `wakeable` 键可能被旧行带着，读侧删掉后按默认真处理即可，不需要数据迁移。

### P3 来信盖来源会话 + 跨会话回投尾句（D4 / D5 / D6）

`main/service/runtime_service.py`
- `deliver_node_message:6617` 签名新增 `source_session_key: str = ''`（运行时专用，模型传不到）；payload 构造 `:6832-6846` 增加
  `source_session_key` / `source_session_short_id` / `reply_session_short_id` 三个键（后者仅在 `source_session_key` 非空且 ≠ `task.session_id` 时写）。**fingerprint `:6706-6708` 不动**。
- **`_WORKER_NODE_MESSAGE_FIELDS:331-350` 必须加 `source_session_key`**（坑 1，漏了 web 角色投递会静默丢来源）。
- `_deliver_frontdoor_node_target:7674` / `_deliver_frontdoor_task_target:7704` 传 `source_session_key=<发信会话>`（task 目标那一路因此第一次带上来源）。
- `_mirror_delivery_to_acceptance:6944-6953` **不传** `reply_session_short_id`（D6）；镜像行靠 `mirrored_from` 走 `ACCEPTANCE_MIRROR_TAIL`。

`main/runtime/node_message_text.py`
- 新增 `notification_source_session_id(record)` 与 `notification_reply_session_id(record)` 两个 payload 读数（与 `:117-129` 同形，存量行无键读作假）。
- 新增 `SESSION_REPLY_TAIL` 常量；`render_node_message_text:142-170` 新增 `source_session_short_id` / `reply_session_short_id` 形参：header 的 ID 位填来源短 id（形状不变，`_PREFIX_RE:55-58` 不用改）；尾句优先级改为 chatbox → 跨会话 session → frontdoor → mirror（`:160-169`），`source_awaits_inspection` 继续叠加。
- 尾句文案：`This message came from session <short_id>, not from the session that owns this task. Answer it with send_message(to="session:<short_id>", content=...); do not answer with to="frontdoor" — that reaches the task's owning session, not the sender.`

`main/runtime/node_runner.py:287-307` `_notification_rendered_text`：把两个新读数传进渲染器（注入侧唯一调用点）。

### P4 节点→会话定向投递（D7 / D8 / D9 / D10 / D11）

`main/service/runtime_service.py`
- 新增 `deliver_node_session_message(*, task_id, source_node_id, target_session_key, content, ref)`：照 `deliver_frontdoor_message:7290-7346` 写 `FrontdoorNodeMessage`，**`session_id` 写目标会话**；验收节点拒收（`acceptance_node_not_messageable`）；回执形状同族（`target` / `status` / `message_id` / `kind` / `priority` / `wake` / `reason`）。
- 新增 `_node_replyable_session_keys(task_id)`：任务归属会话 + 该任务 `task_node_notifications` 里出现过的 `payload.source_session_key`（P3 之后才有）。读不到一律 fail-closed 到只剩归属会话。
- `_deliver_node_message_from_node:7136-7237` 新增 `session:` 命名空间分支（**裸 id 保持 `node:`，`:7186-7189` 不动**）：解析短 id → 目标 key → 白名单校验（不在白名单给 `session_not_reachable`）→ 存在性 / 不可投递档校验（`internal:` / `china:` / 隐藏 ext 给 `session_not_linkable`，不存在给 `session_missing`）。
- `_messageable_targets:7279-7288` 追加该任务可回投的 `session:<short_id>`（有界 + `legal_targets_truncated`），否则模型只能猜。

`main/storage/sqlite_store.py`
- 新增 `list_task_source_session_keys(task_id, *, limit=500)`（落点紧邻 `list_task_node_notifications:3556`）：按 `created_at DESC` 取该任务的通知行，解析 `payload_json` 收集去重的 `source_session_key`；解析异常 fail-closed 返回空。
- 备注：若单任务通知量增长到读全表吃紧，再考虑独立台账表；现在不预建。

`g3ku/heartbeat/frontdoor_message_scanner.py:62-77` / `g3ku/heartbeat/prompt_lane.py:698-748`（超出诉求的建议项）
- 跨会话落箱时，扫描器把来源会话键搬进事件，渲染加一行说明「这条来自会话 X 的任务，不是本会话发起的任务」。

### P5 工具面与提示词

- `main/runtime/internal_tools.py:503-516`（description）、`:527-547`（parameters）：加 `session:<short_id>`，写明「只用于回复来信签名里的会话 id；裸 id 仍是节点」。
- `main/prompts/node_execution.md:83`：修「根节点还可发给 frontdoor」的漂移（任何执行节点都可），并补一句「来信签名带会话 id 时，用 `session:<id>` 回它，不要用 `frontdoor`——frontdoor 只回到本任务的归属会话」。
- `main/runtime/plain_text_reply.py`：核对其中的 frontdoor 措辞是否需要同步（只核不改则记录）。
- `tools/send_message/` 是**会话侧**资源工具，本轮不改（P2 已改其 SKILL.md 的 hop 句）。

### P6 测试

改：
- `tests/test_session_link_store.py:71-74/120/191`（legacy 读保留 + 写地址拒 `s{n}`）
- `tests/test_session_link_delivery.py:154/166`（删 hop 钉子，改断言恒唤醒 + chain/hop 仍是读数）
- `tests/test_session_message_heartbeat.py:25/39/68/102-107/120-127/157/165`（删 wakeable 闸钉子）
- `tests/test_node_message_text.py`、`tests/test_chatbox_message_lane.py:126-129`、`tests/test_inspection_result_discipline.py:139-152`（新尾句与优先级）
- `tests/test_node_send_message_tool.py`、`tests/test_node_send_message_direction.py`（`session:` 分支、裸 id 仍是节点、验收节点拒收）
- `tests/resources/test_node_sent_message_frontdoor_lane.py`、`tests/resources/test_send_message_target_rule.py`（前门侧行为不变）

新增：
- 一个会话只有一个短 id：写地址拒 `s{n}`、读侧仍解析；`session:<short_id>` 直达。
- 来信来源会话：同会话来信**无**跨会话尾句且仍挂 `FRONTDOOR_REPLY_TAIL`；跨会话来信有来源 id + 跨会话尾句且**不挂** frontdoor 尾句；镜像行只有 mirror 尾句；正文与 fingerprint 不变。
- web 角色经 worker 投递时来源会话不丢（钉 `_WORKER_NODE_MESSAGE_FIELDS`）。
- 节点→会话：白名单内投递落箱且行上 `session_id` 是目标会话；白名单外 `session_not_reachable`；`internal:` / 隐藏 ext / 不存在各有拒收理由；裸短 id 不被当会话；`legal_targets` 含可回投会话。
- 删闸后：长链（>8 跳）仍唤醒；`hop` 仍写进 payload 与回执。

### P7 文档（走 `skills/negi-architecture-maintenance/SKILL.md` 判定）

- `docs/architecture/session-messaging.md`：删「hop 上限 `SESSION_MESSAGE_HOP_CAP=8`」「hop 闸」「到顶不唤醒」三处（寻址与投递 / 唤醒矩阵 / 排障入口）；「节点道不参与…节点头部不渲染会话名册」改为「节点道可回投来信会话，不渲染名册、不给目录工具」；短标识节补「写地址只认短 id，`s{n}` 只读」。
- `docs/architecture/main-task-runtime.md`「节点信箱与唤醒（现行）」：补来源会话标记、跨会话回投车道、节点→会话白名单与 `session:` 前缀、镜像行不挂回投尾句。
- `docs/architecture/README.md`：按 skill 判定是否要动 Topic Ownership / Debugging Entry Points。
- 跑 `python scripts/check_architecture_docs.py`。

### P8 验收

离线：
- `python -m ruff check .`
- `python -m pytest tests/test_session_link_store.py tests/test_session_link_delivery.py tests/test_session_message_heartbeat.py tests/test_node_message_text.py tests/test_chatbox_message_lane.py tests/test_inspection_result_discipline.py tests/test_node_send_message_tool.py tests/test_node_send_message_direction.py -q`
- `python -m pytest tests/resources/test_node_sent_message_frontdoor_lane.py tests/resources/test_send_message_target_rule.py tests/resources/test_resource_runtime_smoke.py -q`
- `python scripts/check_architecture_docs.py`

真机（端口与数据根按记忆 `g3ku-web-app-port-and-restart` / `project-custom-data-root` 取，不在此硬编码）：
1. 会话 A 给会话 B 的任务根节点发消息 → 节点来信 header 带 A 的短 id，尾句是跨会话那条，**没有** frontdoor 尾句。
2. 节点用 `send_message(to="session:<A短id>")` 回信 → 落 A 的信箱并唤醒；用 `to="frontdoor"` 仍落 B（归属会话）。
3. 节点写 A 的短 id 但 A 从没问过这个任务 → `session_not_reachable`，`legal_targets` 给出可回投集合。
4. 节点写裸短 id（不带 `session:`）→ 按节点 id 处理并拒收，不误投会话。
5. 同会话内前门→节点→`frontdoor` 往返行为一字不变（无跨会话尾句）。
6. 两个会话用 `reply_to` 连续互发 10 条 → 每条都唤醒（hop 闸已删），回执仍带 `chain_id` / `hop`。
7. 模型写 `s1` 发消息 → 拒收（写地址已关），读侧存量行仍能解析。
8. 验收节点镜像行只挂 mirror 尾句。
9. 转录 / 请求体取证：header 形如 `来自会话，ID是3f9a1b2c，内容为：`；缓存前缀不因新尾句失效（尾句是每跳重算的注入层文本，不进稳定前缀）。

产物：`work/node-session-addressing-result.json` + 脚本 `work/live_node_session_addressing.py`。

## 3. 风险与残留

- **R1 去掉 hop 闸后没有结构性互醒上限**：两个会话（或节点↔会话）可以无限互醒。剩余防线是每条消息都要一次显式工具调用、pending 行指纹去重、暂停闸、操作员可见的持久信箱。**只加读数不加闸**（D3）；真出烧 token 事故再考虑时间窗限速，但那仍会误伤突发合法消息。
- **R2 节点→会话白名单依赖 P3 的来源标记**：P3 没落地前白名单只剩归属会话。两者必须同批上。
- **R3 白名单读数成本**：`list_task_source_session_keys` 要扫该任务的通知行；长任务通知量大时是 O(行数) 读。已加 limit + fail-closed；不预建台账表。
- **R4 legacy `s{n}`**：存量记忆与钉住头部里的 `s1` 不会改写；模型面新地址不再接受它，但模型仍可能照记忆写——拒收回执要说清「用短 id」。
- **R5 跨会话 node→session 的语义**：节点回信不建关联边、不跑会话侧 ACL。若目标会话已暂停，`FrontdoorMessageScanner` 不入队（行留 pending），这是既有暂停闸行为，不是新缺陷。
- **R6 未做的镜像面**：接收会话侧的来源说明属超出诉求的建议项，若否决，跨会话节点消息在接收会话里仍只有 task/node 签名。

## 4. 交接段（上下文耗尽时按此续跑）

- 分支：先 `git branch --show-current` 确认再落刀（共享工作树）；只 `git add` 本计划涉及的文件，禁止整树 `git add -A`（`work/` 下有大量他人未跟踪文件）。提交信息全英文。
- 每完成一个 P 阶段即 commit。
- 解释器按记忆 `python-interpreter-venv-only`（仓库 `.venv/Scripts/python.exe`）。
- 真机端口 / 数据根按记忆 `g3ku-web-app-port-and-restart`、`project-custom-data-root`；前端文件按磁盘直读、刷新即生效，后端改动要重启才算加载。
- §0 的行号是 2026-12-07 核的；动手前若漂移，以符号名为准重新定位。
- 完成判据：P8 全绿 + P7 文档已更新并在最终小结里点名；改完按默认约定提交并推送 `main`。
