# Skill 评测与迭代闭环（Negi 版）

> 改编自 Anthropic 官方 skill-creator 的 eval 章节；**机制层按 Negi 现行实现写**。
> 依据（Negi 运行时行为）：候选 skill 名单是**全量可见集**，每行 `` `id` | name | description ``，选哪个由模型按描述判断、没有语义筛选；`resource.yaml` 的 `description` 硬上限 160 字符（超限判待修复 `description_too_long`）；`trigger.keywords` 只进管理面展示、**不参与运行时选择**。

## 官方步骤 → Negi 对应物

| 官方流程用到的 | Negi 里对应什么 |
| --- | --- |
| claude 子代理（带 skill path / 不带） | 子节点：节点内 `spawn_child_nodes` 同批派生；前门 `create_async_task` 起一次性任务（`final_acceptance_prompt` 留空、不设验收节点以省额度，判读由前门/父节点承担） |
| Claude 的 `available_skills` 触发 | 每轮上下文里的 `candidate_skills` 全量名单（`id` \| name \| description）；模型自己决定要不要 `load_skill_context(skill_id=...)`。没有关键词匹配层 |
| `run_loop.py` / `claude -p` 的 description 优化 | 无脚本。人工做：写 should/should-not-trigger 句子 → 让干净子节点报它会 load 谁 → 派单方判读 |
| eval-viewer 网页 + `feedback.json` | 无。结果落报告文件（.md）给用户看，反馈写回 |
| `aggregate_benchmark` 脚本 | 无现成脚本。写小脚本或手算：每条断言 pass/fail → pass_rate |
| grader / analyzer / comparator 子代理 | 子节点读产出判读；盲评纪律见下文 Step 4 |

## 什么时候值得评

- **客观可验的输出**（文件变换、数据提取、代码生成、固定流程）→ 值得建测试用例 + 断言。
- **主观输出**（写作风格、美术）→ 人看一遍定性判断，别硬套断言。

## 步骤

### Step 1｜写 2–3 条测试 prompt

- 像真实用户会说的话；先给用户确认这几条对不对。
- 存 `evals/evals.json`（格式见 `skill-writing-guide.md` 末节）。

### Step 2｜同批派两路子节点（with-skill / baseline）

- **with-skill**：子节点任务写明「先 `load_skill_context(skill_id=\"<id>\")`，按它的 SKILL.md 干活」+ 任务 prompt + 输入文件 + 输出落盘目录（绝对路径）。
- **baseline**：同 prompt、同输入文件，**不提 skill**。新建 skill 的 baseline = 什么都不给；改造已有 skill 的 baseline = 改前快照。
- 派单纪律：
  - 路径一律**绝对路径**；
  - 被测文件先整份拷成快照、记 `sha256`，同批不许别的节点改它；
  - 评测材料放中性目录（文件名不带线索），任务书**不给意图、不给上一轮结论**；
  - 子节点数有额度上限：一次派生整批，别一项一节点。

### Step 3｜断言与判分

- 把「怎样算做对」写成几条可判的断言；能脚本判的写脚本判，别肉眼判。
- 结果表：`assertion | passed | evidence`，每条给证据（文件路径/行/截图名）。

### Step 4｜盲评（可选，推荐）

- 另派一个子节点当评审：只给两份产出（先命名 A/B，**不告诉哪个带 skill**），问「哪个更好、为什么」。
- 派单只给批次名/路径/张数，不给意图和上一轮结论；评审只答被问的，不写改进建议（除非你要它写）。
- 两路互不可见；双路并列按事实/位置对齐、不按措辞对齐。
- 记住：子节点判读是自检，**不是独立复核**。

### Step 5｜汇总、迭代

- 写报告：每条用例 with vs without 的结果、断言通过率、证据位置。
- 读用户反馈 → 改 `SKILL.md` → 从 Step 2 重跑（新一轮开 `iteration-2/`）。
- 停：用户满意 / 全过且无改进点 / 再改没有实质进展。

## description 触发自测（Negi 版）

Negi 的「触发」= 那份描述能不能让模型在候选名单里选中它。做法：

1. 写 **20 条 query**：8–10 条 should-trigger + 8–10 条 should-not-trigger；要像真用户说的话（口语、带背景细节、长短不一）。
   - 负例要 **near-miss**（词面撞车但实际该干别的）；明显无关的负例（如拿「写个斐波那契」测 PDF skill）测不出东西。
2. 派一个干净子节点：给它候选名单原文（`id | name | description` 的若干行），逐条问「用户说这句话，会不会 load 哪个 skill？说不出就写说不出」。
3. 派单方判读：该触发的没选中 / 不该触发的选中 → 改 `resource.yaml` 的 `description`（**160 字符上限**，超了会变待修复 `description_too_long`），重跑。
4. 已知性质：模型只对「自己不容易直接做」的任务去查 skill——一句话就能干完的事即使描述匹配也未必触发，所以 query 要够实质。

## Negi 里没有的东西（别照抄官方命令）

- 没有 `claude` CLI / `claude -p`、没有 `available_skills` / eval-viewer / `feedback.json` / `aggregate_benchmark` 这些原语。
- 官方 `run_loop.py` 的 60/40 train/test 自动优化在 Negi 没有对应物，要就得人工组织循环。
