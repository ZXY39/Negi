"""Lifecycle shell for one official QQ bot account.

One AppID is one account: it owns a bridge id (``qq-official-<appId>``), an
auto-provisioned ``externalApi.tokens`` credential, one botpy connection task
and one coarse status. The botpy-bound network runtime lives in ``bridge.py``
and is only imported when a start actually happens, so the shell (and the web
runtime that holds it) has no hard dependency on ``qq-botpy``.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from typing import Any

from loguru import logger

from g3ku.config.loader import load_config, save_config
from g3ku.config.schema import ExternalApiTokenConfig, QqBotAccountConfig
from g3ku.qq_official.messages import bridge_id_for_app_id

# bridge 意外崩溃（如 botpy 登录瞬时失败抛 Robot(None) 的 AttributeError）后的
# 自动重连退避，节奏对齐 bridge.py 的 pump 重连（1s→60s 封顶）。崩溃前健康运行
# 超过阈值则把退避重置回起始值，避免长期健康后的一次崩溃被永久放大。
_BRIDGE_RETRY_INITIAL_BACKOFF_SECONDS = 1.0
_BRIDGE_RETRY_MAX_BACKOFF_SECONDS = 60.0
_BRIDGE_RETRY_HEALTHY_RUN_SECONDS = 60.0
# 同一异常连续重发时，每这么多次才再落一份完整 traceback。实盘两条桥按 60s 封顶
# 重连，一晚 445 次崩溃 × 约 40 行带变量表的栈，全打在 console.log 上。
_BRIDGE_RETRY_TRACEBACK_EVERY = 20


class QqOfficialService:
    """Per-account bridge lifecycle. The registry that owns instances of this
    class lives in ``g3ku/shells/web.py`` and reconciles it against config."""

    def __init__(self, *, app_id: str, base_url: str | None = None):
        self._app_id = str(app_id or "").strip()
        self._bridge_id = bridge_id_for_app_id(self._app_id)
        self._base_url = str(base_url or "").rstrip("/")
        self._task: asyncio.Task | None = None
        self._state = "stopped"
        self._detail = ""
        self._config_signature = ""
        self._config_parts: dict[str, str] = {}

    @property
    def app_id(self) -> str:
        return self._app_id

    @property
    def bridge_id(self) -> str:
        return self._bridge_id

    def status(self) -> dict[str, Any]:
        return {"state": self._state, "detail": self._detail}

    def _effective_base_url(self, cfg: Any) -> str:
        """入站消息要提交到的回环地址。

        端口走 `loopback_web_port()` 而不是直接读 `config.web.port`：本实例用
        `--port` 起来、配置里还写着默认端口时（同机并存两个 checkout 的常态），
        读配置会把消息提交到另一台实例上，被 401 拒掉，QQ 侧表现为「发了没反应」。
        """
        if self._base_url:
            return self._base_url
        try:
            from g3ku.web.launcher import loopback_web_port

            fallback = int(getattr(cfg.web, "port", 0) or 0)
            port = loopback_web_port(fallback=fallback)
        except Exception:
            try:
                port = int(getattr(cfg.web, "port", 18790) or 18790)
            except Exception:
                port = 18790
        return f"http://127.0.0.1:{port}/api/v1"

    @staticmethod
    def _signature_parts(
        app_id: str,
        account: QqBotAccountConfig | None,
        *,
        global_enabled: bool,
        group_settings: Any = None,
    ) -> dict[str, str]:
        """影响连接与凭证的字段，按名分项以便重启归因。

        owner 列表刻意不入签名：它只影响群历史的 ``is_master`` 标注，由按号共享的
        运行时视图刷新（见 ``sync_from_config``）。让它成为重启理由会使注册刷新在
        HTTP 响应返回前停桥，取消正在等响应的入站任务，绑定回执永远发不出去
        （2026-11-23 实盘）。
        """
        if account is None:
            return {}
        # 密钥摘要必须进签名：签名相等时 sync 直接返回，改过 AppSecret 的号
        # 会永远停在旧凭证的重试循环里。摘要只取前 12 位十六进制，密钥原文不进日志与状态。
        secret_digest = hashlib.sha256(str(account.app_secret or "").encode("utf-8")).hexdigest()[:12]
        parts = {
            "enabled": str(bool(global_enabled and account.enabled)),
            "app_id": str(app_id).strip(),
            "sandbox": str(bool(account.sandbox)),
            "secret": secret_digest,
        }
        if group_settings is not None:
            parts["group_scan"] = (
                f"{float(getattr(group_settings, 'group_scan_min_minutes', 2.0) or 0.0):.3f}"
                f"|{float(getattr(group_settings, 'group_scan_max_minutes', 5.0) or 0.0):.3f}"
                f"|{int(getattr(group_settings, 'group_history_retention_days', 30) or 30)}"
                f"|{int(getattr(group_settings, 'group_consumed_retention_days', 7) or 7)}"
                f"|{float(getattr(group_settings, 'group_history_max_gb', 2.0) or 2.0):.3f}"
            )
        return parts

    @staticmethod
    def _signature(
        app_id: str,
        account: QqBotAccountConfig | None,
        *,
        global_enabled: bool,
        group_settings: Any = None,
    ) -> str:
        parts = QqOfficialService._signature_parts(
            app_id, account, global_enabled=global_enabled, group_settings=group_settings
        )
        return "|".join(parts.values())

    def _set(self, state: str, detail: str = "") -> None:
        self._state = state
        self._detail = str(detail or "").strip()

    async def sync_from_config(self, *, account: QqBotAccountConfig | None, global_enabled: bool) -> None:
        cfg = load_config()
        if account is None or not str(self._app_id or "").strip():
            self._set("not_configured")
            await self.stop()
            return
        if not global_enabled or not account.enabled:
            # 状态要区分"总开关关"和"这一号被停用"，否则管理面上一号停用会把整列
            # 报成未启用，看不出别的号其实配好了。
            self._set("enabled_off" if not global_enabled else "account_disabled")
            await self.stop()
            return
        if not str(account.app_secret or "").strip():
            self._set("not_configured", "缺少 AppSecret（屏蔽后需先解锁）")
            await self.stop()
            return

        # owner 只影响群历史 is_master 标注，不影响连接/凭证：先无条件刷新按号共享
        # 的 owner 视图（同一事件循环内 clear+update，无 await、无竞态），再比签名。
        # 签名不含 owner，注册那次 sync 签名不变会走下面的早退——刷新必须落在早退
        # 之前，否则 owner 变更永不生效。
        from g3ku.qq_official.bridge import bridge_delivery_state

        owner_view = bridge_delivery_state(self._bridge_id).owner_ids
        owner_view.clear()
        owner_view.update(
            str(item or "").strip().lower()
            for item in (getattr(account, "owner_openids", None) or [])
            if str(item or "").strip()
        )

        parts = self._signature_parts(
            self._app_id, account, global_enabled=global_enabled, group_settings=cfg.qq_bot
        )
        signature = "|".join(parts.values())
        if signature == self._config_signature and self._task is not None and not self._task.done():
            return  # config unchanged and still running

        if self._task is not None and not self._task.done():
            changed = [name for name, value in parts.items() if self._config_parts.get(name) != value]
            changed += [name for name in self._config_parts if name not in parts]
            logger.info(
                "qq-official bridge restart app={} changed={}",
                self._app_id, ",".join(changed) or "config",
            )
        self._config_signature = signature
        self._config_parts = parts
        self._base_url = self._effective_base_url(cfg)
        await self._restart(account, group_settings=cfg.qq_bot)

    async def _restart(self, account: QqBotAccountConfig, *, group_settings: Any = None) -> None:
        await self.stop()
        token = self._ensure_bridge_token()
        self._set("connecting")
        self._task = asyncio.create_task(
            self._run(account, token, group_settings=group_settings),
            name=f"qq-official-bridge:{self._bridge_id}",
        )

    async def _run(
        self, account: QqBotAccountConfig, token: str, *, group_settings: Any = None
    ) -> None:
        from g3ku.qq_official.bridge import QqGatewaySessionEndedError, run_qq_official_bridge

        backoff = _BRIDGE_RETRY_INITIAL_BACKOFF_SECONDS
        last_failure_signature: str | None = None
        repeat_failures = 0
        while True:
            started = time.monotonic()
            try:
                await run_qq_official_bridge(
                    app_id=self._app_id,
                    app_secret=str(account.app_secret or "").strip(),
                    sandbox=bool(account.sandbox),
                    token=token,
                    base_url=self._base_url,
                    on_state=self._set,
                    history_max_bytes=int(
                        max(
                            0.1,
                            float(getattr(group_settings, "group_history_max_gb", 2.0) or 2.0),
                        )
                        * 1024**3
                    ),
                    scan_min_minutes=max(
                        0.0, float(getattr(group_settings, "group_scan_min_minutes", 2.0) or 0.0)
                    ),
                    scan_max_minutes=max(
                        0.0, float(getattr(group_settings, "group_scan_max_minutes", 5.0) or 0.0)
                    ),
                    history_retention_days=max(
                        1, int(getattr(group_settings, "group_history_retention_days", 30) or 30)
                    ),
                    consumed_retention_days=max(
                        1, int(getattr(group_settings, "group_consumed_retention_days", 7) or 7)
                    ),
                    owner_openids=list(getattr(account, "owner_openids", None) or []),
                )
                # bridge 干净返回是它自己报过的环境类终态（如 botpy 缺失），不重试。
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the service must survive bridge crashes
                elapsed_seconds = time.monotonic() - started
                if (
                    isinstance(exc, QqGatewaySessionEndedError)
                    and elapsed_seconds >= _BRIDGE_RETRY_HEALTHY_RUN_SECONDS
                ):
                    # 跑满一个健康窗口之后才排空会话列表 = 网关按小时判 wss 会话过期
                    # （close 4009），重登是计划内动作：一行 WARNING、不带栈、状态回
                    # connecting。没跑满就排空说明登录/网关自己有问题，仍按下面的崩溃
                    # 账记，别把真故障降级成噪音。
                    logger.warning(
                        "qq-official bridge {} gateway session ended after {:.0f}s; re-login in {:.0f}s",
                        self._bridge_id, elapsed_seconds, backoff,
                    )
                    self._set("connecting", f"QQ 网关会话到期，将在 {backoff:.0f}s 后重新登录")
                    backoff = _BRIDGE_RETRY_INITIAL_BACKOFF_SECONDS
                    last_failure_signature = None
                    repeat_failures = 0
                    await asyncio.sleep(backoff)
                    continue
                if elapsed_seconds >= _BRIDGE_RETRY_HEALTHY_RUN_SECONDS:
                    backoff = _BRIDGE_RETRY_INITIAL_BACKOFF_SECONDS
                    # 够久的一次健康运行就是一段新的事故，折叠状态作废：下一次崩溃重新给全栈。
                    last_failure_signature = None
                    repeat_failures = 0
                signature = f"{type(exc).__name__}: {exc}"[:300]
                if signature == last_failure_signature:
                    repeat_failures += 1
                else:
                    last_failure_signature = signature
                    repeat_failures = 0
                # 每条崩溃都留一行（退避节律仍可 grep），同签名只在首见和每
                # ``_BRIDGE_RETRY_TRACEBACK_EVERY`` 次重复时带完整栈。
                if repeat_failures % _BRIDGE_RETRY_TRACEBACK_EVERY == 0:
                    logger.opt(exception=exc).error(
                        "qq-official bridge {} crashed; retrying in {:.0f}s (相同异常第 {} 次)",
                        self._bridge_id, backoff, repeat_failures + 1,
                    )
                else:
                    logger.error(
                        "qq-official bridge {} crashed; retrying in {:.0f}s "
                        "(相同异常第 {} 次，traceback 已折叠，每 {} 次重复给一份)",
                        self._bridge_id, backoff, repeat_failures + 1, _BRIDGE_RETRY_TRACEBACK_EVERY,
                    )
                self._set("error", f"{exc}（将在 {backoff:.0f}s 后重试）")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, _BRIDGE_RETRY_MAX_BACKOFF_SECONDS)

    async def stop(self) -> None:
        """Cancel the bridge task. 绝不清 ``_config_signature``：``_restart`` 先写
        签名再 ``await stop()``，此处清空会让下一次 sync 永远把健康的桥判成"配置变了"
        （实盘表现为每条入站消息都把自家 pump 建 0.3s 后取消，回复从此无人消费）。
        重启/复活由 ``_task is None`` 与 ``_task.done()`` 判定，不依赖签名被抹掉。"""
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def _ensure_bridge_token(self) -> str:
        cfg = load_config()
        tokens = cfg.external_api.tokens or {}
        entry = tokens.get(self._bridge_id)
        existing = str(getattr(entry, "token", "") or "").strip()
        if existing:
            if entry.enabled is False:
                # 被整表替换判成孤儿而停用的凭证，账号加回来时必须恢复启用：停用态
                # 在 /api/v1 鉴权里直接跳过匹配，桥拿着这条 token 会一直 401。
                entry.enabled = True
                save_config(cfg)
            return existing
        token = secrets.token_urlsafe(32)
        cfg.external_api.tokens[self._bridge_id] = ExternalApiTokenConfig(
            token=token,
            label=f"官方 QQ 机器人 {self._app_id}",
            enabled=True,
        )
        save_config(cfg)
        return token
