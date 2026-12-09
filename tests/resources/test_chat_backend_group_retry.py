"""Group-level retry budget: one group call counts once, not once per member."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import main.runtime.chat_backend as chat_backend_module
from g3ku.providers.base import LLMResponse
from g3ku.providers.provider_factory import ProviderTarget
from main.runtime.model_route import (
    ModelRoutePlan,
    ResolvedLoadBalanceGroup,
    ResolvedModelRoute,
    RouteMemberView,
)

RATE_LIMIT_TEXT = (
    "RateLimitError: Error code: 429 - {'error': {'message': 'inference exceeds tpm/rpm limit'}} "
    "status=429 body={'message': 'inference exceeds tpm/rpm limit'}"
)


class _RateLimitedProvider:
    def __init__(self, model_key: str, calls: list[str]) -> None:
        self.model_key = model_key
        self.calls = calls

    async def chat(self, **kwargs):
        _ = kwargs
        self.calls.append(self.model_key)
        return LLMResponse(
            content=RATE_LIMIT_TEXT,
            error_text=RATE_LIMIT_TEXT,
            finish_reason="error",
            error_status=429,
            error_kind="RateLimitError",
        )


class _FakeLease:
    route_lease = None
    route_index = 0
    group_key = "flash"
    initial_model_permit = None


class _FakeController:
    def __init__(self, members: list[str]) -> None:
        self.members = list(members)

    def rebind_turn(
        self,
        lease,
        *,
        route_index=None,
        filters=None,
        excluded_model_keys=frozenset(),
        rebind_reason="",
    ):
        _ = lease, route_index, filters, rebind_reason
        for key in self.members:
            if key not in excluded_model_keys:
                return SimpleNamespace(model_key=key)
        return None

    def record_route_outcome(self, lease, *, status_code=None, error_text="") -> None:
        _ = lease, status_code, error_text

    def release_route_lease(self, lease, *, outcome=None, error="") -> None:
        _ = lease, outcome, error

    def __getattr__(self, name):
        # Any other controller hook the backend may call is a no-op in this test.
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args, **kwargs: None


def _group_plan(members: list[str], max_retry_rounds: int) -> ModelRoutePlan:
    group = ResolvedLoadBalanceGroup(
        group_key="flash",
        enabled=True,
        max_retry_rounds=max_retry_rounds,
        members=[RouteMemberView(model_key=member) for member in members],
    )
    route = ResolvedModelRoute(
        index=0,
        kind="load_balance",
        group_key="flash",
        group=group,
        candidates=tuple(members),
    )
    return ModelRoutePlan(routes=[route])


def _provider_builder(providers: dict[str, _RateLimitedProvider]):
    def _builder(config, model_key, *, api_key_index=None):
        _ = config, api_key_index
        return ProviderTarget(
            provider_ref=str(model_key),
            provider_id="custom",
            model_id=f"{model_key}-model",
            provider=providers[str(model_key)],
            retry_on=["network", "429"],
            retry_count=2,
            api_key_count=1,
        )

    return _builder


def test_group_retry_budget_counts_once_per_group_call() -> None:
    """A group configured with 2 retry rounds makes 2 provider calls in total,
    not 2 calls for every member of the group."""

    calls: list[str] = []
    members = ["m0", "m1", "m2", "m3"]
    providers = {member: _RateLimitedProvider(member, calls) for member in members}

    original_builder = chat_backend_module.build_provider_from_model_key
    original_backoff = chat_backend_module.model_retry_backoff_seconds
    chat_backend_module.build_provider_from_model_key = _provider_builder(providers)
    chat_backend_module.model_retry_backoff_seconds = lambda attempt: 0.0
    try:
        backend = chat_backend_module.ConfigChatBackend(config=SimpleNamespace())
        response = asyncio.run(
            backend.chat(
                messages=[{"role": "user", "content": "demo"}],
                tools=None,
                model_refs=list(members),
                model_routes=_group_plan(members, 2),
                node_turn_controller=_FakeController(members),
                node_turn_lease=_FakeLease(),
            )
        )
    finally:
        chat_backend_module.build_provider_from_model_key = original_builder
        chat_backend_module.model_retry_backoff_seconds = original_backoff

    assert response.finish_reason == "error"
    assert len(calls) == 2, f"expected 2 group calls, got {len(calls)}: {calls}"


class _RotatingController(_FakeController):
    """Simulates the balancer picking the next least-loaded member each time."""

    def __init__(self, members: list[str]) -> None:
        super().__init__(members)
        self._rotation = 0

    def rebind_turn(
        self,
        lease,
        *,
        route_index=None,
        filters=None,
        excluded_model_keys=frozenset(),
        rebind_reason="",
    ):
        _ = lease, route_index, filters, excluded_model_keys, rebind_reason
        member = self.members[self._rotation % len(self.members)]
        self._rotation += 1
        return SimpleNamespace(model_key=member)


def test_group_retry_reselects_member_on_each_attempt() -> None:
    """Each retry inside a group must ask the balancer for a member again
    instead of replaying the same member until its own budget is exhausted."""

    calls: list[str] = []
    members = ["m0", "m1", "m2", "m3"]
    providers = {member: _RateLimitedProvider(member, calls) for member in members}

    original_builder = chat_backend_module.build_provider_from_model_key
    original_backoff = chat_backend_module.model_retry_backoff_seconds
    chat_backend_module.build_provider_from_model_key = _provider_builder(providers)
    chat_backend_module.model_retry_backoff_seconds = lambda attempt: 0.0
    try:
        backend = chat_backend_module.ConfigChatBackend(config=SimpleNamespace())
        response = asyncio.run(
            backend.chat(
                messages=[{"role": "user", "content": "demo"}],
                tools=None,
                model_refs=list(members),
                model_routes=_group_plan(members, 2),
                node_turn_controller=_RotatingController(members),
                node_turn_lease=_FakeLease(),
            )
        )
    finally:
        chat_backend_module.build_provider_from_model_key = original_builder
        chat_backend_module.model_retry_backoff_seconds = original_backoff

    assert response.finish_reason == "error"
    assert calls == ["m0", "m1"], f"expected a reselect between attempts, got {calls}"


def test_group_retry_budget_one_makes_single_attempt() -> None:
    """A group configured with one retry round makes exactly one call."""

    calls: list[str] = []
    members = ["m0", "m1", "m2", "m3"]
    providers = {member: _RateLimitedProvider(member, calls) for member in members}

    original_builder = chat_backend_module.build_provider_from_model_key
    original_backoff = chat_backend_module.model_retry_backoff_seconds
    chat_backend_module.build_provider_from_model_key = _provider_builder(providers)
    chat_backend_module.model_retry_backoff_seconds = lambda attempt: 0.0
    try:
        backend = chat_backend_module.ConfigChatBackend(config=SimpleNamespace())
        response = asyncio.run(
            backend.chat(
                messages=[{"role": "user", "content": "demo"}],
                tools=None,
                model_refs=list(members),
                model_routes=_group_plan(members, 1),
                node_turn_controller=_FakeController(members),
                node_turn_lease=_FakeLease(),
            )
        )
    finally:
        chat_backend_module.build_provider_from_model_key = original_builder
        chat_backend_module.model_retry_backoff_seconds = original_backoff

    assert response.finish_reason == "error"
    assert len(calls) == 1, f"expected 1 group call, got {len(calls)}: {calls}"


def _multi_slot_plan() -> ModelRoutePlan:
    flash = ResolvedLoadBalanceGroup(
        group_key="flash",
        enabled=True,
        max_retry_rounds=2,
        members=[RouteMemberView(model_key=m) for m in ("m0", "m1", "m2", "m3")],
    )
    flash_rpm = ResolvedLoadBalanceGroup(
        group_key="flash rpm",
        enabled=True,
        max_retry_rounds=1,
        members=[RouteMemberView(model_key=m) for m in ("m2", "m3")],
    )
    flash_tpm = ResolvedLoadBalanceGroup(
        group_key="flash tpm",
        enabled=True,
        max_retry_rounds=1,
        members=[RouteMemberView(model_key=m) for m in ("m0", "m1")],
    )
    return ModelRoutePlan(
        routes=[
            ResolvedModelRoute(index=0, kind="load_balance", group_key="flash",
                               group=flash, candidates=("m0", "m1", "m2", "m3")),
            ResolvedModelRoute(index=1, kind="load_balance", group_key="flash rpm",
                               group=flash_rpm, candidates=("m2", "m3")),
            ResolvedModelRoute(index=2, kind="load_balance", group_key="flash tpm",
                               group=flash_tpm, candidates=("m0", "m1")),
            ResolvedModelRoute(index=3, kind="model", model_key="m3"),
            ResolvedModelRoute(index=4, kind="model", model_key="m0"),
        ]
    )


def test_route_slots_after_the_first_group_are_still_attempted() -> None:
    """Members tried in one group must not make later route slots disappear."""

    calls: list[str] = []
    members = ["m0", "m1", "m2", "m3"]
    providers = {member: _RateLimitedProvider(member, calls) for member in members}

    original_builder = chat_backend_module.build_provider_from_model_key
    original_backoff = chat_backend_module.model_retry_backoff_seconds
    chat_backend_module.build_provider_from_model_key = _provider_builder(providers)
    chat_backend_module.model_retry_backoff_seconds = lambda attempt: 0.0
    try:
        backend = chat_backend_module.ConfigChatBackend(config=SimpleNamespace())
        response = asyncio.run(
            backend.chat(
                messages=[{"role": "user", "content": "demo"}],
                tools=None,
                model_refs=list(members),
                model_routes=_multi_slot_plan(),
                node_turn_controller=_RotatingController(members),
                node_turn_lease=_FakeLease(),
            )
        )
    finally:
        chat_backend_module.build_provider_from_model_key = original_builder
        chat_backend_module.model_retry_backoff_seconds = original_backoff

    assert response.finish_reason == "error"
    # 2 (flash) + 1 (flash rpm) + 1 (flash tpm) + 2 (direct m3) + 2 (direct m0)
    assert len(calls) == 8, f"expected every route slot to be attempted, got {calls}"


class _SuccessProvider:
    def __init__(self, model_key: str, calls: list[str]) -> None:
        self.model_key = model_key
        self.calls = calls

    async def chat(self, **kwargs):
        _ = kwargs
        self.calls.append(self.model_key)
        return LLMResponse(content="ok", finish_reason="stop")


def test_direct_chain_still_falls_back_after_retries() -> None:
    """A chain without load-balance groups keeps the old retry-then-fallback flow."""

    calls: list[str] = []
    providers = {
        "primary": _RateLimitedProvider("primary", calls),
        "secondary": _SuccessProvider("secondary", calls),
    }

    original_builder = chat_backend_module.build_provider_from_model_key
    original_backoff = chat_backend_module.model_retry_backoff_seconds
    chat_backend_module.build_provider_from_model_key = _provider_builder(providers)
    chat_backend_module.model_retry_backoff_seconds = lambda attempt: 0.0
    try:
        backend = chat_backend_module.ConfigChatBackend(config=SimpleNamespace())
        response = asyncio.run(
            backend.chat(
                messages=[{"role": "user", "content": "demo"}],
                tools=None,
                model_refs=["primary", "secondary"],
            )
        )
    finally:
        chat_backend_module.build_provider_from_model_key = original_builder
        chat_backend_module.model_retry_backoff_seconds = original_backoff

    assert response.content == "ok"
    assert calls == ["primary", "primary", "secondary"]


def test_group_retry_backoff_restarts_per_member() -> None:
    """Switching to a member that has not failed yet must start its backoff at 1s,
    instead of inheriting the previous member's growing delay."""

    calls: list[str] = []
    backoff_attempts: list[int] = []
    members = ["m0", "m1", "m2", "m3"]
    providers = {member: _RateLimitedProvider(member, calls) for member in members}

    original_builder = chat_backend_module.build_provider_from_model_key
    original_backoff = chat_backend_module.model_retry_backoff_seconds
    chat_backend_module.build_provider_from_model_key = _provider_builder(providers)
    chat_backend_module.model_retry_backoff_seconds = (
        lambda attempt: (backoff_attempts.append(attempt), 0.0)[1]
    )
    try:
        backend = chat_backend_module.ConfigChatBackend(config=SimpleNamespace())
        response = asyncio.run(
            backend.chat(
                messages=[{"role": "user", "content": "demo"}],
                tools=None,
                model_refs=list(members),
                model_routes=_group_plan(members, 4),
                node_turn_controller=_RotatingController(members),
                node_turn_lease=_FakeLease(),
            )
        )
    finally:
        chat_backend_module.build_provider_from_model_key = original_builder
        chat_backend_module.model_retry_backoff_seconds = original_backoff

    assert response.finish_reason == "error"
    assert backoff_attempts == [1, 1, 1], (
        f"expected each newly selected member to start at 1s, got {backoff_attempts}"
    )


def test_group_retry_backoff_grows_for_same_member() -> None:
    """Repeated failures of the same member still grow 1s, 2s, 3s."""

    calls: list[str] = []
    backoff_attempts: list[int] = []
    members = ["m0"]
    providers = {member: _RateLimitedProvider(member, calls) for member in members}

    original_builder = chat_backend_module.build_provider_from_model_key
    original_backoff = chat_backend_module.model_retry_backoff_seconds
    chat_backend_module.build_provider_from_model_key = _provider_builder(providers)
    chat_backend_module.model_retry_backoff_seconds = (
        lambda attempt: (backoff_attempts.append(attempt), 0.0)[1]
    )
    try:
        backend = chat_backend_module.ConfigChatBackend(config=SimpleNamespace())
        response = asyncio.run(
            backend.chat(
                messages=[{"role": "user", "content": "demo"}],
                tools=None,
                model_refs=list(members),
                model_routes=_group_plan(members, 4),
                node_turn_controller=_RotatingController(members),
                node_turn_lease=_FakeLease(),
            )
        )
    finally:
        chat_backend_module.build_provider_from_model_key = original_builder
        chat_backend_module.model_retry_backoff_seconds = original_backoff

    assert response.finish_reason == "error"
    assert backoff_attempts == [1, 2, 3], (
        f"expected same-member backoff to grow, got {backoff_attempts}"
    )


if __name__ == "__main__":
    test_group_retry_budget_counts_once_per_group_call()
    test_group_retry_reselects_member_on_each_attempt()
    test_group_retry_budget_one_makes_single_attempt()
    test_route_slots_after_the_first_group_are_still_attempted()
    test_direct_chain_still_falls_back_after_retries()
    test_group_retry_backoff_restarts_per_member()
    test_group_retry_backoff_grows_for_same_member()
    print("ok")
