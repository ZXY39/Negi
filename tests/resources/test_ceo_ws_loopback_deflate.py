"""D2: 只对回环来源关闭 permessage-deflate，远程来源保持现状。

分两层验证：
- 判定层：loopback（127.0.0.1 / ::1 / localhost）才清空扩展，其它地址不动；
- 真实握手：起一个 uvicorn 实例，回环连接协商结果里没有 permessage-deflate，
  但解析后的消息内容与发送内容逐字相同（只有传输字节变化）。
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
import unittest

import uvicorn
import websockets

from g3ku.web import ws_compression


class _EchoApp:
    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "websocket":
            return
        await receive()
        await send({"type": "websocket.accept"})
        message = await receive()
        if message["type"] == "websocket.receive":
            await send({"type": "websocket.send", "text": message.get("text") or ""})
        await send({"type": "websocket.close"})


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LoopbackDeflatePolicyTests(unittest.TestCase):
    def test_loopback_hosts_are_classified(self) -> None:
        for host in ("127.0.0.1", "127.0.0.2", "::1", "localhost", "LOCALHOST"):
            self.assertTrue(ws_compression.is_loopback_host(host), host)
        for host in ("192.168.1.10", "10.0.0.5", "8.8.8.8", ""):
            self.assertFalse(ws_compression.is_loopback_host(host), host)

    def test_policy_clears_extensions_only_for_loopback(self) -> None:
        loopback = type("P", (), {})()
        loopback.available_extensions = ["deflate"]
        self.assertTrue(ws_compression.apply_loopback_deflate_policy(loopback, ("127.0.0.1", 5000)))
        self.assertEqual(loopback.available_extensions, [])

        remote = type("P", (), {})()
        remote.available_extensions = ["deflate"]
        self.assertFalse(ws_compression.apply_loopback_deflate_policy(remote, ("192.168.1.10", 5000)))
        self.assertEqual(remote.available_extensions, ["deflate"])

    def test_loopback_handshake_does_not_negotiate_deflate_and_content_is_unchanged(self) -> None:
        self.assertTrue(ws_compression.install_loopback_websocket_compression_policy())
        port = _free_port()
        config = uvicorn.Config(
            _EchoApp(),
            host="127.0.0.1",
            port=port,
            log_level="warning",
            ws_per_message_deflate=True,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 10
            while not server.started and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(server.started, "测试用 uvicorn 未启动")

            async def roundtrip() -> tuple[str | None, str]:
                async with websockets.connect(
                    f"ws://127.0.0.1:{port}",
                    max_size=None,
                    open_timeout=10,
                ) as ws:
                    headers = getattr(getattr(ws, "response", None), "headers", None)
                    negotiated = headers.get("Sec-WebSocket-Extensions") if headers is not None else None
                    await ws.send("内容原样往返")
                    return negotiated, await asyncio.wait_for(ws.recv(), timeout=10)

            negotiated, echoed = asyncio.run(roundtrip())
            self.assertFalse(negotiated, f"回环连接仍协商了压缩扩展: {negotiated!r}")
            self.assertEqual(echoed, "内容原样往返")
        finally:
            server.should_exit = True
            thread.join(timeout=10)


if __name__ == "__main__":
    unittest.main()
