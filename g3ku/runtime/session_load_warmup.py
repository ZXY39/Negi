"""会话加载路径的启动期预热。

冷会话首次打开的一次性成本里，有一截是恢复链路的懒加载 import 与首次调用
（`main.runtime.mid_insert`、`g3ku.runtime.image_retention`、frontdoor turns、
durable 剥离 helper）。生产实例长期运行不会重复付；隔离实例或刚重启的实例
会把它算进“冷会话首帧”。这里在启动期（lifespan、端口 bind 之前）把这批模块与
helper 预热一遍，成本从用户第一次点击挪到启动阶段。

本函数只预热模块与纯函数，**不读写任何会话侧车**：任何按数据根扫描/重写
continuity 的迁移都必须由启动装配显式调用，不能藏在 warm helper 里。
"""

from __future__ import annotations

from typing import Any


def warm_session_load_paths() -> dict[str, Any]:
    from main.runtime import mid_insert  # noqa: F401 — 预热 classify/strip 依赖
    from g3ku.runtime import image_retention  # noqa: F401 — 预热附录识别
    from g3ku.runtime.frontdoor import turns  # noqa: F401 — 预热 turn 归一化
    from g3ku.runtime import web_ceo_sessions

    sample = [
        {"role": "user", "content": "session-load-warmup"},
        {"role": "assistant", "content": "ok"},
    ]
    durable = web_ceo_sessions.durable_frontdoor_request_body_messages(sample)
    web_ceo_sessions.restorable_frontdoor_request_body_messages(durable)
    return {
        "durable_messages": len(durable),
    }


__all__ = ["warm_session_load_paths"]
