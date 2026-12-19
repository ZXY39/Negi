# Skill 写作指南（Negi 版）

> 写作手法摘编自 Anthropic 官方 skill-creator；**触发面/结构名词按 Negi 现行实现写**。
> Negi 资源结构（`resource.yaml`、四态复核等）以 `g3ku-resource-spec.md` 为准。

## 先问清四件事（Capture Intent）

1. 这个 skill 要让 agent 能做什么？
2. 什么时候触发？（用户会怎么说、什么情境）
3. 期望输出格式是什么？
4. 要不要建测试用例？**输出可客观验证的**（文件变换、数据提取、代码生成、固定流程）适合建；**主观输出**（写作风格、美术）通常不用——给建议，由用户定。

对话里已经有一个要固化的 workflow 时，先从对话历史提取：用了哪些工具、步骤顺序、用户做过的纠正、见过的输入/输出格式；缺的让用户补，确认后再写。

## description 是 Negi 的触发说明书

- Negi 每轮给模型的候选 skill 名单是**全量可见集**，每行 `` `id` | name | description ``，选哪个由模型按描述判断（没有语义筛选，也没有关键词匹配层——`resource.yaml` 的 `trigger.keywords` 只进管理面展示，不参与运行时选择）。所以「会不会被选中看的就是这句 `description`」。
- `description` 硬上限 **160 字符**，超限会被判待修复（`description_too_long`）。
- 写法：**做什么 + 什么情境下用**，一句说完；把用户真会说的情境词/同义说法点出来（官方叫「稍微 pushy 一点」，对抗该用不用的 undertrigger）：
  - 弱：`整理表格的工具`
  - 强：`把 xlsx 表格按列规则清洗/重排；用户提到表格清洗、合并多份表、去重改列时用`
- `name` 与 `description` 在名单里紧挨着显示，`name` 直接写 `skill_id`。
- SKILL.md 的文件头（H1 标题）会成为 `load_skill_context` 回执里的 Title/Summary，要跟 `description` 一致。

## 渐进加载（Negi 版三层）

1. **候选名单行**（`resource.yaml` 的 `description`，常驻上下文，≤160 字符）
2. **SKILL.md 正文**——`load_skill_context(skill_id=...)` 返回时**整份**进上下文，所以别写太长（目标 < 500 行；超了拆 references 并写清何时读）
3. **`references/` 等资源**——按需用 `content_open` 读；`scripts/` 可以直接 `exec` 跑，不必读进上下文

**要点**：SKILL.md 里引用参考文件时写清「何时读哪份」；>300 行的参考文件加目录；多领域/多框架按变体拆（`references/aws.md`、`gcp.md`），只读相关那份。

## 写作手法

- 指令用祈使句。
- **解释 why，而不是堆 MUST**：满屏大写 ALWAYS/NEVER 是黄灯；讲清原因，模型才做得好。
- 保持通用，不要窄到只对几个例子有效；写完先看一遍，再用「新眼睛」校一遍。
- 输出格式给明确的固定模板；例子用 Input → Output 的示例对。
- **Lack of Surprise**：不得含恶意代码/漏洞利用/危及系统安全的内容；不答应做误导性 skill（未授权访问、数据外泄）。角色扮演类可以。

## 测试用例（初稿阶段）

- 先写 2–3 条**像真用户会说的话**的测试 prompt，问用户合不合适。
- 存 `evals/evals.json`：

```json
{
  "skill_name": "example-skill",
  "evals": [
    {
      "id": 1,
      "prompt": "User's task prompt",
      "expected_output": "Description of expected result",
      "files": []
    }
  ]
}
```

跑法与断言见 `skill-eval-loop.md`。
