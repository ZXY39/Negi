---
name: env_refresh
description: 把操作系统当前的 PATH 重新读进正在运行的进程，免重启让新装的 CLI 立刻可解析。
---

# env_refresh

## 何时使用

- 刚把某个 CLI 装到 `externaltools/<tool>/`（或刚用 `setx` / 系统设置改过 PATH），但当前长驻进程里 `shutil.which` 与 `exec` 仍解析不到它。
- 需要确认「注册表里的 PATH 到底有哪些条目」而不想重启运行时：先 `dry_run=true` 看差异。
- 想把 `C:\NegiData\externaltools\*\node_modules\.bin` 这类目录补进当前进程，而不改动系统 PATH。

不适用：非 Windows 平台（直接返回 `unsupported_platform`）；需要改变其他进程（worker / web 各持一份环境，本工具只作用于调用它的那个进程）。

## 安装

无需独立安装，代码位于本仓库：

- handler：`g3ku/agent/tools/env_refresh.py`
- 注册入口：`tools/env_refresh/main/tool.py`

## 更新

- 修改实现即改 `g3ku/agent/tools/env_refresh.py`；参数契约与说明同步改 `tools/env_refresh/resource.yaml` 与本文件。
- 改完用 `filesystem_write/edit` 写文件会触发定向资源刷新，工具当场重载，不需要重启进程。

## 使用

参数（都可省略）：

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `dry_run` | boolean | 只报告合并结果，不写 `os.environ` |
| `extra_dirs` | string[] | 在注册表条目之后追加的目录，例如 externaltools 下的 `.bin` |
| `probe_bins` | string[] | 刷新后用 `shutil.which` 逐个探测的命令名 |

完整调用示例：

```json
{
  "dry_run": false,
  "extra_dirs": ["C:\\NegiData\\externaltools\\agent-browser\\node_modules\\.bin"],
  "probe_bins": ["agent-browser", "git"]
}
```

返回要点：

- `status`：`refreshed` / `unchanged` / `dry_run` / `unsupported_platform`
- `entries_before` / `entries_after`：合并前后的条目数
- `added`：相对刷新前新增的条目（最多 20 条，超出时带 `added_truncated`）
- `probes`：每个探测命令名对应的可执行文件绝对路径，解析不到为空串

## 行为与边界

- 合并顺序：Machine PATH → User PATH → `extra_dirs` → 当前进程 PATH，按首次出现去重（Windows 下大小写不敏感）。当前进程条目排在最后，运行时注入的 Python / 项目目录顺序不受影响。
- 只写当前进程的 `os.environ`，不写注册表、不改系统设置，因此对已经启动的其他进程（worker）无效。
- 纯内存操作，瞬时完成，无子进程与网络，无强取消需求。
- 非 Windows 返回 `ok=false` 与 `status=unsupported_platform`，不做静默降级。

## 常见失败

- `probes` 里目标仍为空串：该命令确实不在合并后的 PATH 里，检查 `extra_dirs` 是否漏了目录，或用 `dry_run` 对照注册表条目。
- 刷新后 `exec` 里仍找不到命令：exec 每次调用都会重新拼子进程环境（`os.environ.copy()` 后再追加项目目录），正常情况下会继承；若仍失败，先确认调用的是同一个进程侧（web / worker 各持一份环境）。
