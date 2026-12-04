"""Minimal async HTTP + SSE client for the local External Agent API.

httpx is already a core dependency, so this client has no extra requirements
and injects an optional transport for tests. It mirrors the qq-onebot bridge's
g3ku_client.py but lives in-process.
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator

import httpx

# SSE 是长连接：服务端每 SSE_HEARTBEAT_INTERVAL_SECONDS(15s) 发一条 `: keep-alive`，
# 读超时必须容得下好几次心跳缺席。用客户端默认的 30s 时，事件循环被大会话转录重写
# 占住几秒就会掐断这条流，泵每轮都重连并甩一条 ReadTimeout 栈（无害但把真故障埋进噪音里）。
SSE_STREAM_READ_TIMEOUT_SECONDS = 90.0


class ExternalApiClient:
    def __init__(self, base_url: str, token: str, *, transport: Any = None):
        self._token = str(token or "")
        self._client = httpx.AsyncClient(
            base_url=str(base_url or "").rstrip("/"),
            transport=transport,
            timeout=httpx.Timeout(30.0, connect=5.0),
        )

    async def close(self) -> None:
        await self._client.aclose()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._token}"}
        if extra:
            headers.update(extra)
        return headers

    async def ensure_session(
        self,
        external_key: str,
        *,
        title: str | None = None,
        chat_type: str | None = None,
    ) -> str:
        payload: dict[str, Any] = {"external_key": external_key, "title": title}
        if chat_type:
            payload["chat_type"] = str(chat_type)
        response = await self._client.post(
            "/sessions",
            json=payload,
            headers=self._headers(),
        )
        response.raise_for_status()
        return str(response.json().get("session_id") or "")

    async def send_message(
        self,
        session_id: str,
        text: str,
        *,
        idempotency_key: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        sender: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        unread_digest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"text": text}
        if attachments:
            payload["attachments"] = list(attachments)
        if sender:
            payload["sender"] = dict(sender)
        if metadata:
            payload["metadata"] = dict(metadata)
        if unread_digest:
            payload["unread_digest"] = dict(unread_digest)
        resolved_key = str(idempotency_key or "").strip()
        extra_headers = {"Idempotency-Key": resolved_key} if resolved_key else None
        response = await self._client.post(
            f"/sessions/{session_id}/messages",
            json=payload,
            headers=self._headers(extra_headers),
        )
        response.raise_for_status()
        return response.json()

    async def report_identity(self, *, bot_id: str = "", nickname: str = "") -> dict[str, Any]:
        response = await self._client.post(
            "/qq-official/identity",
            json={"bot_id": str(bot_id or ""), "nickname": str(nickname or "")},
            headers=self._headers(),
        )
        response.raise_for_status()
        return response.json()

    async def send_digest(
        self,
        session_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        response = await self._client.post(
            f"/sessions/{session_id}/digest",
            json=dict(payload or {}),
            headers=self._headers(),
        )
        response.raise_for_status()
        return response.json()

    async def list_pending_outbox(self) -> list[dict[str, Any]]:
        """Pending durable pushes for this bridge (startup pump warm-up list)."""
        response = await self._client.get("/outbox/pending", headers=self._headers())
        response.raise_for_status()
        payload = response.json()
        items = payload.get("items") if isinstance(payload, dict) else None
        return [item for item in list(items or []) if isinstance(item, dict)]

    async def ack_outbox(
        self,
        session_id: str,
        outbox_id: str,
        *,
        status: str = "delivered",
        kind: str = "",
        detail: str = "",
        shape: str = "",
        passive_window_open: bool | None = None,
        text_preview: str = "",
        attachment_failures: list[dict[str, Any]] | None = None,
    ) -> None:
        """Mark an outbox entry closed after the channel API confirms.

        ``status="undeliverable"`` 是投递预算耗尽时的终态销账：账本已不按年龄
        清理，判毒的条目若不带状态销掉，每次桥重建都会重新拿到一整轮重试。
        ``status="unconfirmed"`` 是「请求已发出、回执未知」的终态销账：这类条目
        不再重发，用户才不会被同一条回答打两遍。
        ``attachment_failures`` 是正文已送达、但附件没投出去的事实：服务端据此
        唤醒会话，让模型决定重发还是告知用户。列表截 10 条、错误原文截 200 字。
        默认值保持与旧调用完全相同的请求体（不带 body）。
        """
        payload: dict[str, object] | None = None if status == "delivered" else {"status": status}
        extras: dict[str, object] = {}
        if kind:
            extras["kind"] = str(kind)
        if detail:
            extras["detail"] = str(detail)[:1000]
        if shape:
            extras["shape"] = str(shape)
        if passive_window_open is not None:
            extras["passive_window_open"] = bool(passive_window_open)
        if text_preview:
            extras["text_preview"] = str(text_preview)[:500]
        trimmed_failures: list[dict[str, Any]] = []
        for item in list(attachment_failures or [])[:10]:
            if not isinstance(item, dict):
                continue
            record = dict(item)
            if "platform_message" in record:
                record["platform_message"] = str(record.get("platform_message") or "")[:200]
            trimmed_failures.append(record)
        if trimmed_failures:
            extras["attachment_failures"] = trimmed_failures
        if extras:
            payload = {**(payload or {}), **extras}
        response = await self._client.post(
            f"/sessions/{session_id}/outbox/{outbox_id}/ack",
            json=payload,
            headers=self._headers(),
        )
        response.raise_for_status()

    async def stream_events(self, session_id: str, *, last_seq: int = 0) -> AsyncIterator[dict[str, Any]]:
        headers = self._headers({"Accept": "text/event-stream"})
        if last_seq > 0:
            headers["Last-Event-ID"] = str(last_seq)
        async with self._client.stream(
            "GET",
            f"/sessions/{session_id}/events",
            headers=headers,
            timeout=httpx.Timeout(SSE_STREAM_READ_TIMEOUT_SECONDS, connect=5.0),
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if not data:
                        continue
                    try:
                        yield json.loads(data)
                    except json.JSONDecodeError:
                        continue
