# 会话切换同步延迟：把请求工件用量扫描挪出首帧路径

## 症状与根因

切换会话后「最新消息迟迟不出现」。切换 = 关旧 WS → 新开 `/ws/ceo?session_id=…`；握手期依次跑
目录构建 → 整份转录加载 → **整份快照投影**，跑完才开始发 `hello` / 目录 / `snapshot.ceo`
（`g3ku/runtime/api/websocket_ceo.py:2144`）。投影内部会调
`read_session_turn_token_usage`（`websocket_ceo.py:1197`）：只要转录里存在「有 turn_id 但没有
transcript 级 usage」的旧 assistant 行，就要 glob 并逐个 `json.loads` 该会话的请求工件目录。

实测读数（2026-12-07，本机真实数据）：

| 项 | 读数 |
|---|---|
| 最大会话工件目录 | 831 MB / 320 个文件（单文件均 ~2.6 MB） |
| 投影首次（进程内无索引） | 6.26 s，其中扫描约 5.6 s |
| 线上日志全量重算 | 3–17 s（12-07 09:09:52 = 10.6 s；12-05 16:26 = 15.8 s） |
| 投影热态（索引命中） | 0.6 s（4158 行 / 2960 项） |
| 目录构建 | 每次切换 175–730 ms |

两个放大器：

1. 索引按 `(size, mtime_ns)` 对账，**任何文件被删/被改就整体作废、全量重解析**
   （`g3ku/runtime/web_ceo_sessions.py:1591`）。工件每 25 次落盘剪一次、只留 300 份
   （`web_ceo_sessions.py:1331`），剪一次作废一次。日志因果链：12-07 09:29:22 剪枝 →
   09:31:31 全量重算 7.2 s；12-06 17:45:59 剪枝 → 18:14:58 全量重算 7.7 s。
2. 这些活全挤在单线程执行器上（`g3ku/runtime/ceo_catalog_offload.py:38`），一个大会话会把
   其它会话的切换一起排队拖住。

「先发尾窗 80 条」这条快路径是假的：`tail_messages = persisted_messages[-80:]`
（`websocket_ceo.py:1619`）是从**完整投影**里切的，一步都没省。此前针对会话记录显示/内容同步的
提交压的是载荷体积与渲染滚动，没有把这笔扫描挪出首帧路径。

## 目标与判据

**在剪枝发生之后切到大会话，首帧不再等待扫描**；历史行的用量读数允许晚到，但不阻塞内容。

## 阶段 0：先立基线（必须先红）

- 新增握手车道用例（进 `tests/resources/test_websocket_ceo_lane_hardening.py` 这条入口）：把
  `read_session_turn_token_usage` 换成阻塞桩，断言在它返回之前 socket 已经收到 `snapshot.ceo`。
  在当前代码上必须失败。
- 记录基线读数：进程重启后首次切到 `ext:qq-official-1903529517:f8a8001865631301` 的首帧耗时。

## 阶段 1：把扫描挪出首帧路径

1. **服务端参数化**（`websocket_ceo.py:1197`）：`_build_ceo_snapshot` 增加跳过工件扫描的开关，
   跳过时 `usage_by_turn = {}`，其余投影逻辑不动。
2. **握手首帧不带工件用量**：`_compose_ceo_snapshot` 走跳过分支，尾窗帧与完整帧照原顺序发出。
3. **后台补算 + 新帧 `ceo.snapshot.usage`**：
   - 握手后起后台任务跑 `read_session_turn_token_usage`，算完按 turn_id 推一帧
     `{usage: {turn_id: {...}}}`，只带本次快照里真正缺 usage 的 assistant 行用到的 turn_id；
     全空则不发帧。
   - **不要**用 `run_off_event_loop`（单线程执行器会把下一次切换的目录/转录工作一起排队），
     改用 `asyncio.to_thread`：这条路径只读工件目录与它自己的索引锁，不碰 `SessionManager`。
   - **不要**用补发的完整 `snapshot.ceo` 交付用量：延迟到达的快照会带着过期的 inflight 状态
     覆盖正在跑的回合。参照 `ceo.edit_fork.gates` 那种「只装饰已缓存行」的既有形态。
   - socket 关闭时取消该任务（握手已有 `closed` 事件与收尾块）。
4. **前端接帧**：在 `g3ku/web/frontend/ceo/ws-router.js` 注册 handler，在
   `g3ku/web/frontend/ceo/session-store.js` 里按 turn_id 给缓存行**只补缺失的** usage，再让 feed
   按签名重绘受影响的行。实施时先确认 `g3ku/web/frontend/ceo/feed-model.js:82` 那个签名确实只
   重建变更行，否则退化为整段重绘并复核滚动归位。
5. 混合部署安全：前端 dispatcher 对未知帧类型直接忽略（`if (handler)`），后端先发新帧、旧页面
   只是不显示用量，不会崩。

## 阶段 2：让索引扛住剪枝

1. **索引形状改为按文件记贡献**（`web_ceo_sessions.py:1565`）：`{name: (turn_id, usage) | None}`，
   读取时按存活文件重新求和。`None` 要显式记，标记「解析过但无贡献」，否则每次都会重读。
2. **对账三分支**：新增文件 → 解析（现状不变）；**删除 → 只丢那份贡献，不读盘**；同名改写
   （size/mtime 变）→ 丢旧贡献 + 只重解析那一份；换目录 → 仍全量。
3. **改契约**：现有用例 `tests/test_ceo_turn_usage_index.py:95` 断言的「删除后全量重算」改成
   「删除后不重读存活文件」，并补同名改写用例。`test_indexed_result_matches_a_cold_aggregation`
   （warm == cold）必须保持绿，它是这个改法的安全网。
4. **保持求和语义**：`call_count`、`thinking_tokens` 的「缺键 vs 0」区分、`_visible_turn_usage`
   的全零过滤原样保留；续跑轮认领（`g3ku/runtime/session_agent.py:1617`）读同一份聚合值，
   形状不能变。
5. **回写守卫要跟着重做**：现在按文件集比较决定是否回写（`web_ceo_sessions.py:1627`），索引形状
   变了之后并发解析期间的这条判据必须同步调整，漏了就是重复计数。
6. 复核缓存边界用例 `tests/resources/test_turn_usage_cache_bound.py`：每会话条目从约 67–187 条
   turn 聚合变成约 300 条按文件记录，`_USAGE_INDEX_CAP = 64` 不变。

## 阶段 3（可选，独立提交）

把 `hello` / `ceo.sessions.snapshot` / `ceo.state` 提到重投影之前发（`websocket_ceo.py:2144`），
让侧栏和状态立刻刷新。它不解决「最新消息」这条，但顺手省掉约 175–730 ms 的目录构建等待；改的是
帧序，风险单独可控。

## 验证与读数

- 四个场景各测一次、只报实测数：进程重启后首次切换、剪枝后首次切换、稳态切换、无旧行的会话
  （不应发新帧）。
- `python -m ruff check .` + 相关 pytest（握手车道、turn usage 索引、前端 ceo 系列 JS 用例）。
- 架构文档：按 `negi-architecture-maintenance` 判定，更新 `docs/architecture/web-and-admin.md`
  的快照/帧类型段（新增 `ceo.snapshot.usage` 契约与「首帧不含工件用量」这条不变量）。

## 风险与回滚

- 阶段 1 的风险在「延迟帧覆盖实时状态」——已用专用帧规避；新帧契约对旧前端是静默降级。
- 阶段 2 的风险是**静默错账**（不崩，只偏读数），靠 warm == cold 与新增删除/改写用例钉住。
- 两个阶段各自独立提交，任一阶段出问题可单独回滚。

## 收尾

改动验证通过后直接提交并推送 `main`；提交消息全英文、只按本轮改动路径落刀。
