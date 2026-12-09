"""WebSocket 压缩策略：只对本机回环来源关闭 permessage-deflate。

帧内容（解析后的 JSON）与压缩协商无关，只有线上字节数变化。回环来源没有带宽
压力，压缩反而把握手期数 MB 快照的 deflate 成本压在事件循环上；远程访问保持
现状，不牺牲带宽。

uvicorn 的 `ws_per_message_deflate` 是进程级开关，不能按来源分流；这里在
`WebSocketProtocol.process_request`（握手协商扩展之前）按 `self.client` 地址
清空本连接可用的扩展列表，只影响该连接。
"""

from __future__ import annotations

import ipaddress
import logging
from typing import Any

logger = logging.getLogger("uvicorn.error")

_INSTALL_FLAG = "_g3ku_loopback_deflate_policy"


def is_loopback_host(host: Any) -> bool:
    text = str(host or "").strip().strip("[]")
    if not text:
        return False
    if text.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def apply_loopback_deflate_policy(protocol: Any, client: Any) -> bool:
    """回环来源清空 `available_extensions`，返回是否真的改过（远程不动）。"""
    host = ""
    try:
        if client:
            host = str(client[0] or "")
    except Exception:
        host = ""
    if not is_loopback_host(host):
        return False
    extensions = getattr(protocol, "available_extensions", None)
    if not extensions:
        return False
    protocol.available_extensions = []
    return True


def install_loopback_websocket_compression_policy() -> bool:
    """幂等安装：给 uvicorn 的 WebSocketProtocol 挂一层按来源决策的钩子。

    `handler()` 在连接建立时读取 `available_extensions`（进程级开关），所以在
    `connection_made` 返回前按 `self.client` 清空本连接的扩展列表；只影响回环连接。
    """
    try:
        from uvicorn.protocols.websockets import websockets_impl
    except Exception:
        logger.debug("uvicorn websockets impl unavailable; loopback deflate policy skipped")
        return False
    protocol_cls = websockets_impl.WebSocketProtocol
    if getattr(protocol_cls, _INSTALL_FLAG, False):
        return True
    original_connection_made = protocol_cls.connection_made

    def connection_made(self, transport):
        original_connection_made(self, transport)
        apply_loopback_deflate_policy(self, getattr(self, "client", None))

    protocol_cls.connection_made = connection_made
    setattr(protocol_cls, _INSTALL_FLAG, True)
    return True


__all__ = [
    "is_loopback_host",
    "apply_loopback_deflate_policy",
    "install_loopback_websocket_compression_policy",
]
