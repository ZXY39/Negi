# Dream 组失败隔离与覆盖回填实施计划

锚点 commit：`a1fe1df8`（main）。行号均为该 commit 的 `g3ku/agent/memory_agent_runtime.py` 行号（比事故报告 commit `f4fbc059` 在 L9014 之后 +8）。

## 范围与非目标

修复跨设备评估报告（dream_b53828448582 / dream_732b87d89c27）确认的机制缺陷，按已批准默认：

- A1：组语义失败（rejected / 无变更）不再中止整轮，continue 跑完计划；系统性故障维持硬停。
- A2：显式 `noop_reason` 记为 `skipped` 并 continue（事故真实机制：模型交了 noop 被运行时判致命）。
- A3：`groups_failed` 按 group_results 实数；硬停补记 `not_attempted`；新增 `groups_skipped` / `groups_not_attempted`。
- B1：`memory_dream_plan` 移除 `reviewed_memory_ids` / `reviewed_note_refs` 两参，运行时按活快照回填；漂移记标记不拒绝。
- O1：request artifact 持久化终态 response（assistant text + tool_calls），闭合「成功提交无 artifact」缺口。

非目标（明确不做）：A4 结转/自动补跑；B2 快照 token 拒绝；B3 可复制 id 清单；`deletes='[],'` 参数容错；前端 chip 标签结构（仅 title 明细微调）。

## 决策记录（决定 / 现状锚点 / 理由）

1. 硬停集 = {cancelled, provider_error, window_refusal, agent_fault, capacity_replay, commit 异常, 组调用异常}；rejected + 无变更转 continue。
   - 锚点：L10546（组调用异常）、L10569-10582（discard 分支）、L10584-10593（无变更）、L10594（cancel）、L10601-10611（commit 异常）；子批 discard 来源 L10112/10179/10200/10218/10286/10305/10318。
   - 理由：系统性故障继续无益（同 provider/同库况），语义故障继续可救；组 disjoint 已在 L8325-8330 保证，失败组未提交不污染后续组。
2. 零提交的纯语义失败 → 终态 `partially_applied`（0 commits）走 finalize，不进停车道。
   - 锚点：caller L10900-10905（applied/cancelled/partially_applied 或有 validated_writes 才 finalize）；park 道 L10915+ 把 rejected 归 protocol 类、等成功信号重放。
   - 理由：语义失败是确定性的，停车重放会原样复现；新鲜复审才是正确恢复路径（与 no-replay 契约一致）。硬停零提交仍 status=failed → 停车（保留 test_dream_first_group_provider_failure_parks_normally）。
3. 仅有 skipped 的轮 → `applied`（skipped 计数可见）；有 failed → `partially_applied`。
   - 理由：否决是合法复审结论，不是故障。
4. B1 回填活快照、移除两参；plan dict 增 `base_revision`，漂移时增 `drift={base_revision,current_revision}`；ops 增 `dream_plan_drift`。
   - 锚点：L8241 活快照、L8384-8391 plan dict、L8417 artifact 已带 base_revision、L3435 latest_memory_revision、L7108-7117 ops 透传。
   - 理由：覆盖证据＝运行时保证全量行卡投递（runtime-overview.md:575「不静默退回子集」），不是模型抄写；拒绝循环结构上不可达；漂移标记廉价审计零摩擦。pydantic 默认忽略多余参（L708-721），旧习惯提交不报错。
5. O1 artifact payload 增 `response` 字段（text + tool_calls）。
   - 锚点：L6947 入参已带 response、L6961-6982 payload 当前丢弃它。
   - 理由：终态工具调用结束循环→无下一请求带它进历史→最终提交不可见；response 已在手，+几 KB/artifact 可忽略。影响所有记忆批。
6. 前端 chip title 计入 not_attempted/skipped（label 不变）。
   - 锚点：g3ku/web/frontend/memory/view.js:286-291。
   - 理由：groups_failed 改实数后，硬停 remainder 是 not_attempted，title「N 组未完成」须含它才诚实。

## 文案（逐字）

### review prompt（L8855-8857）替换为

```
"- 调 memory_dream_plan 提交 opened_note_refs、action groups 与 uncertain；"
"覆盖清单由运行时按当前快照自动记录，不需要枚举 memory_id 或 note ref。\n"
"- 没有可落地变更时 groups 留空提交，由运行时记为 noop。\n"
```

### main/prompts/memory_agent_dream.md

Review 步骤 3（L15-20）替换为：

```
3. 调 `memory_dream_plan` 提交：
   - `opened_note_refs`：实际读过正文的 note；
   - `groups`：可独立落地的 action group；
   - `uncertain`：证据不足、保留原文的对象与原因。
   覆盖清单（全部常驻 id 与 note ref）由运行时按当前快照自动记录，不需要手工枚举。
```

L21 替换为：

```
4. 没有可落地变更时 `groups` 留空提交，运行时记为 noop；覆盖不完整不再是拒绝理由。
```

Apply 步骤 5（L41）后新增步骤 6：

```
6. 当前行卡或 note 正文与本组前提矛盾、不应落地时，用一次 `memory_apply_batch` 只交 `noop_reason`（写明否决原因，不带任何变更）；本组记为跳过，运行时继续下一组。
```

### apply prompt（L8963-8964）替换为

```
"用一次 memory_apply_batch 提交本 group 的变更，读预览确认行号、删除对象与 note 变化后，"
"调用一次 memory_apply_confirm。\n"
"当前行卡或 note 正文与本组前提矛盾、不应落地时，用一次 memory_apply_batch 只交 noop_reason"
"（写明否决原因，不带任何变更）；本组记为跳过，运行时继续下一组。\n"
```

### memory_dream_plan docstring（L8589）替换为

```
"""Stage a dream review plan; coverage is recorded automatically from the current snapshot."""
```

## 分阶段改动与验收

### P1 — O1 artifact 终态 response（行为中性、只增登记）

- 改 `_persist_memory_request_artifact` payload（L6961-6982）：增
  `"response": {"text": self._response_text(response), "tool_calls": [{"id","name","arguments"} from self._normalize_tool_calls(response)]}`。
- 验收：新增测试断言 artifact payload 含 response.text 与 response.tool_calls（含终态 plan_staged 那一发）；现有 artifact 测试不回归。
- 回滚：单 commit revert，无数据迁移（旧 artifact 缺字段，读侧容忍）。

### P2 — A1+A2+A3 组失败隔离与计数（同一 apply 循环，互相依赖，合一批）

- `_run_dream_sweep_batch` apply 循环（L10523-10619）：
  - discard 分支（L10569-10582）：硬停集维持 return；`rejected` → group_results append `{group_id,status:"failed",error,changes:0}` + continue。
  - 无变更分支（L10584-10593）：`noop_reason` 非空 → append `{status:"skipped",reason,changes:0}` + continue；validated None → append `{status:"failed",error:"dream action group did not produce a mutation",changes:0}` + continue。
  - 硬停 return 前：为剩余未尝试组补记 `{status:"not_attempted"}`。
  - 循环结束：有 failed → status `partially_applied`、error 汇总失败组 id；仅 skipped/applied → `applied`。零提交纯语义失败也 `partially_applied`（决策 2）。
- summary 两分支（L10460-10470 不完整、L10636-10646 成功）：`groups_failed`/`groups_skipped`/`groups_not_attempted` 一律按 group_results 实数；`groups_applied=len(committed_writes)`。
- 前端 view.js:290 title：`failed+not_attempted+skipped>0` 时给「X 组失败 / Y 组未执行 / Z 组跳过」明细（为 0 的项省略），否则「本轮计划已处理」。
- 验收：
  - 新增测试：rejected 后 continue 执行后续组；noop→skipped 后 continue；硬停补记 not_attempted；groups_failed 实数；零提交纯语义失败→partially_applied 不停车；仅 skipped→applied。
  - 现有 test_dream_sweep_partial_failure_keeps_committed_group / exception / first_group_provider_failure / cancel 原样通过（硬停保留）。
  - 前端测试 test_memory_management_frontend.py:1926-1930 通过（label 不变）。
- 回滚：单 commit revert。

### P3 — B1 覆盖回填 + 漂移标记 + 提示词

- `_stage_dream_plan`（L8229-8405）：签名移除 reviewed 两参；`reviewed_ids=current_ids`、`reviewed_refs=current_notes` 回填；保留 opened⊆notes、groups/uncertain 校验；plan dict 增 base_revision，漂移增 drift。
- `memory_dream_plan` 工具签名（L8582-8598）移除两参 + docstring。
- review prompt（L8855-8857）、dream.md、apply prompt（L8963-8964，A2 指引）按文案改。
- `_run_dream_sweep_batch`：sweep 带 `plan_drift`（来自 plan）；`_append_terminal_history`（L7108-7117）dream_sweep 有 plan_drift 时 payload 增 `dream_plan_drift`。
- 测试更新：test_dream_plan_requires_full_coverage_and_stages_groups → 不传 reviewed 两参、断言回填==scope；test_dream_plan_rejects_missing_coverage_and_overlapping_groups → 删 missing-coverage 子例、保留 overlap、增 opened-not-subset 与 unknown-id 拒绝。
- 验收：新增测试断言无枚举即 staged、漂移记标记不拒绝、opened⊆notes 仍校验；dream 相关测试全绿。
- 回滚：单 commit revert（工具签名变更，旧 prompt 缓存一轮内自愈）。

### P4 — 架构文档同步 + 校验

- runtime-overview.md:575：覆盖语义（B1）、部分失败语义（A1/A2/A3）、summary 新字段。
- operations-and-maintenance.md:871/880：partially_applied 判读（失败组列明、remainder 已尝试、硬停留 not_attempted、纯语义失败不 parking），保留 no-replay。
- web-and-admin.md:93：groups_failed 实数 + title 明细。
- context-and-cache-troubleshooting.md：若拥有 request artifact 持久化合同，补 response 字段一句（先 grep 定位 owning section）。
- 走 negi-architecture-maintenance 规约：就地改写、现在时、不写日期/changelog；README 导航不动（合同归属不变）。
- 验收：`.venv/Scripts/python.exe scripts/check_architecture_docs.py` 0 error（存量无关 WARN 可留）。

### P5 — 实盘验证

- 确认本机 dream 配置与 memory 角色（D:\Project\Negi\config.json / 运行库）。
- 强制一次 dream（`negi memory dream --once` 或等价 CLI），取证：ops 终态行 dream_plan_summary 含新字段、plan artifact 含回填 reviewed ids 与 base_revision、成功提交那发的 request artifact 含 response.tool_calls（memory_dream_plan）。
- 失败 continue 路径由 P2 单测覆盖（实盘难以自然构造失败组）。
- 若本机 web 在跑且 worker 占用记忆队列，先按优雅流程协调，避免锁竞争。

## 效果与代价（三桶 + 缓存两轴 + 不会改善什么）

### 效果（机制 → 模型行为）

- A1/A2：组语义失败/否决不再杀整轮 → 计划跑完，未执行组不再烂尾；模型有正规 noop 出口，不必为过闸硬写错误删除。
- A3：ops 第一次能直接回答「哪几组失败/跳过/没跑」，groups_failed 不再是减法算术。
- B1：320-id 手工枚举消失 → 拒绝循环结构上不可达；复审漂移不再造成不可修复拒绝。
- O1：终态提交在 artifact 可见，「18 次失败无成功」的假矛盾消失。

### 代价三桶

- 常开（不启用也在）：O1 每份 request artifact +response 字节（dream plan 一发约 3-5 KB，相对已含全量行卡的请求 artifact 可忽略）；B1 每次 plan staging 多读一次活快照（已在读，增量≈0）。
- 启用才付：A1 失败组后其余组继续的模型请求（每组通常 1-3 发、上限 48 轮×修复次数，有界）；换计划跑完。
- 一次性：B1 工具签名变更让存量 dream 会话首回合工具面重印一次前缀（dream 每轮新会话，实际≈0）；无数据迁移（plan artifact schema 只增字段）。

### 缓存两轴

- 稳态：B1 缩短对话（少 18 轮重试）→ 前缀更短、缓存读总量下降；tools[] 钉住表少两个参数声明，重印边界吸收。
- 一次性：无钉住块 churn（dream 非常驻会话）。

### 收益口径（估算，P5 实测）

- 事件 B 类全量 noop：请求 24→~6、时长 30.8→~8 分钟、输出 ~169k→~30-50k。输入 885k 高估货币节省——3.5M 是缓存读（0.1-0.25× 输入价），省的主要是输出+往返+缓存读，不是全价输入。

### 不会改善什么

- 不减少真正有变更 dream 的组数/请求数（A1 只在失败时多跑剩余组）。
- 不改变 no-replay 契约（A4 不做），烂尾组仍靠新鲜复审或人工 `negi memory dream --once`。
- 不提高模型复审注意力（B1 只去掉抄写摩擦，投递保证本就在）。
- 不修 `deletes='[],'` 类参数笔误（命中 1，pydantic 原文已回喂）。

## 需停下回报的情形

- 现有硬停测试（provider_error/cancel/exception）出现回归 → 停，核对硬停集判定。
- caller finalize/park 分流（L10900-10905）改动波及非 dream 批 → 停。
- 实盘 dream 触发真实合并改写到本机记忆库且结果异常 → 停，报告 ops 与 changes。
- 共享工作树发现另一会话在改 memory_agent_runtime.py / 同批文档 → 停手报告，只 add 自己的 hunk。

## 当前进度与交接

- [x] P1 O1 artifact response — commit `535dfd9b`
- [x] P2 A1+A2+A3 失败隔离与计数 — commit `0f4d0c81`（含 view.js title、test 1388 组级状态修正 partially_applied→failed）
- [x] P3 B1 回填+漂移+提示词 — commit `8f9eb85d`（631 memory 测试通过）
- [x] P4 文档同步+校验 — commit `31d9e4fc`（check_architecture_docs.py 0 error，2 存量无关 WARN）
- [x] P5 实盘验证 — 优雅重启 web 加载新代码，POST /api/memory/dream 触发。终态行 `dream_be9db3f79957` applied 落 ops（68 行）：summary 含 groups_total 1 / groups_applied 1 / groups_failed 0 / groups_skipped 0 / groups_not_attempted 0；group_results `merge_async_task_dup_17_46` applied changes 2；实际落地 rewrite ZsbnBdpk + delete GVXvzEZO；reviewed 52 全回填、base_revision 83、drift None；8 份 request artifact 全含 response 字段（成功 memory_dream_plan 提交可见）。早期两次触发 ops 未落是重启窗口 worker 被杀 + provider 429 限流所致，干净 worker 下结算正常（临时副本完整 finalize 亦成功）。
- 验收命令：`.venv/Scripts/python.exe -m pytest tests/resources/test_memory_dream_mode.py tests/resources/test_memory_management_frontend.py tests/resources/test_resource_runtime_smoke.py -q`；`.venv/Scripts/python.exe -m ruff check .`；`.venv/Scripts/python.exe scripts/check_architecture_docs.py`。
- 不要动：no-replay 契约、停车道 provider 类重放、前端 chip label 结构、历史 FIX_PLAN 文档。
- 每批 commit 只 add 本批文件；提交前后看 git log/branch（共享工作树）。
- 实现期修正：A3 干净计数要求 test_memory_dream_mode.py:1388 组级状态由轮级 `partially_applied` 改 `failed`（轮级状态断言不变）——这是语义修正，非行为回归；其余硬停测试原样通过。