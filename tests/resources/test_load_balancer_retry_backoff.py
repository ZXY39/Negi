"""Shared retry backoff on the load balancer member state."""

from __future__ import annotations

import threading

from main.runtime.model_load_balancer import ModelLoadBalancer
from main.runtime.model_route import (
    ResolvedLoadBalanceGroup,
    RouteMemberView,
)


class _FakePermits:
    def __init__(self) -> None:
        self.running: dict[str, int] = {}
        self._lock = threading.Lock()

    def acquire_least_loaded(self, *, model_ref: str):
        with self._lock:
            self.running[model_ref] = int(self.running.get(model_ref, 0)) + 1
            return type("_Permit", (), {"model_ref": model_ref, "key_index": 0})()

    def release(self, permit) -> None:
        if permit is None:
            return
        model_ref = str(getattr(permit, "model_ref", "") or "")
        with self._lock:
            self.running[model_ref] = max(0, int(self.running.get(model_ref, 0)) - 1)

    def model_state(self, model_ref: str) -> dict[str, object]:
        return {"running": {0: int(self.running.get(model_ref, 0))}, "waiting": {0: 0}, "key_count": 1}

    def effective_capacity(self, model_ref: str) -> int | None:
        return None


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _group(group_key: str, *keys: str, max_rounds: int = 1) -> ResolvedLoadBalanceGroup:
    return ResolvedLoadBalanceGroup(
        group_key=group_key,
        enabled=True,
        max_retry_rounds=max_rounds,
        members=[RouteMemberView(model_key=key, enabled=True) for key in keys],
    )


def _balancer(
    *groups: ResolvedLoadBalanceGroup,
    clock: _Clock | None = None,
    permits: _FakePermits | None = None,
) -> ModelLoadBalancer:
    clock = clock or _Clock()
    balancer = ModelLoadBalancer(
        permit_source=permits if permits is not None else _FakePermits(),
        monotonic=clock,
        clock=clock,
        resolve_quota_buckets=lambda model_key: [f"key:{model_key}"],
    )
    balancer.configure(groups={group.group_key: group for group in groups}, config_revision=1)
    return balancer


def test_429_sets_retry_backoff() -> None:
    clock = _Clock()
    balancer = _balancer(_group("g", "m0", "m1"), clock=clock)
    lease, reason = balancer.select(node_id="n1", route_index=0, group_key="g")
    assert lease is not None, reason

    balancer.record_outcome(lease, status_code=429, error_text="inference exceeds tpm/rpm limit")

    remaining = balancer.retry_after_seconds(lease.model_key)
    assert remaining > 0.0, f"expected a positive retry delay, got {remaining}"


def test_success_clears_retry_backoff() -> None:
    clock = _Clock()
    balancer = _balancer(_group("g", "m0"), clock=clock)
    lease, reason = balancer.select(node_id="n1", route_index=0, group_key="g")
    assert lease is not None, reason

    balancer.record_outcome(lease, status_code=429, error_text="inference exceeds tpm/rpm limit")
    assert balancer.retry_after_seconds(lease.model_key) > 0.0

    balancer.record_outcome(lease)

    assert balancer.retry_after_seconds(lease.model_key) == 0.0


def test_backoff_member_sorts_after_healthy_member() -> None:
    clock = _Clock()
    permits = _FakePermits()
    balancer = _balancer(_group("g", "m0", "m1"), clock=clock, permits=permits)
    lease0, reason = balancer.select(node_id="n0", route_index=0, group_key="g")
    assert lease0 is not None, reason
    backoff_member = lease0.model_key
    other_member = "m1" if backoff_member == "m0" else "m0"

    balancer.record_outcome(lease0, status_code=429, error_text="inference exceeds tpm/rpm limit")
    # 让另一个成员负载更高，旧算法会按 score 选回退避成员。
    permits.running[other_member] = 5

    lease1, reason = balancer.select(node_id="n1", route_index=0, group_key="g")
    assert lease1 is not None, reason
    assert lease1.model_key == other_member, (
        f"backoff member {backoff_member} should sort last, got {lease1.model_key}"
    )


def test_selection_is_not_sticky() -> None:
    balancer = _balancer(_group("g", "m0", "m1"))
    lease0, reason = balancer.select(node_id="n1", route_index=0, group_key="g")
    assert lease0 is not None, reason

    lease1, reason = balancer.select(node_id="n1", route_index=0, group_key="g")

    assert lease1 is not None, reason
    assert lease1.model_key != lease0.model_key, (
        f"load-balance selection should not stick to {lease0.model_key}"
    )


def test_all_members_in_backoff_still_return_a_member() -> None:
    balancer = _balancer(_group("g", "m0"))
    lease0, reason = balancer.select(node_id="n0", route_index=0, group_key="g")
    assert lease0 is not None, reason

    balancer.record_outcome(lease0, status_code=429, error_text="inference exceeds tpm/rpm limit")

    lease1, reason = balancer.select(node_id="n1", route_index=0, group_key="g")
    assert lease1 is not None, reason


def test_backoff_grows_for_same_member() -> None:
    clock = _Clock()
    balancer = _balancer(_group("g", "m0"), clock=clock)
    lease, reason = balancer.select(node_id="n0", route_index=0, group_key="g")
    assert lease is not None, reason

    balancer.record_outcome(lease, status_code=429, error_text="inference exceeds tpm/rpm limit")
    first = balancer.retry_after_seconds("m0")
    balancer.record_outcome(lease, status_code=429, error_text="inference exceeds tpm/rpm limit")
    second = balancer.retry_after_seconds("m0")

    assert second > first > 0.0


def test_switching_member_starts_fresh() -> None:
    clock = _Clock()
    balancer = _balancer(_group("g", "m0", "m1"), clock=clock)
    lease0, reason = balancer.select(node_id="n0", route_index=0, group_key="g")
    assert lease0 is not None, reason
    balancer.record_outcome(lease0, status_code=429, error_text="inference exceeds tpm/rpm limit")

    other = "m1" if lease0.model_key == "m0" else "m0"
    assert balancer.retry_after_seconds(lease0.model_key) > 0.0
    assert balancer.retry_after_seconds(other) == 0.0


if __name__ == "__main__":
    test_429_sets_retry_backoff()
    test_success_clears_retry_backoff()
    test_backoff_member_sorts_after_healthy_member()
    test_selection_is_not_sticky()
    test_all_members_in_backoff_still_return_a_member()
    test_backoff_grows_for_same_member()
    test_switching_member_starts_fresh()
    print("ok")
