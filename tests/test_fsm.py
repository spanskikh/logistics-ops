"""Exhaustive DAG and Hypothesis stateful tests for Order Lifecycle FSM."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from pydantic import ValidationError

from logistics_ops.fsm import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    FSMTransitionError,
    OrderLifecycleFSM,
    OrderSnapshot,
    allowed_next_states,
    apply_event,
    can_transition,
    is_terminal_state,
    replay_events,
)
from logistics_ops.models import FSMErrorCode, OrderEvent, OrderState

BASE_UTC = datetime(2026, 8, 1, 9, 0, 0, tzinfo=UTC)
ALL_STATES: tuple[OrderState, ...] = tuple(OrderState)


def _make_event(
    *,
    event_id: str,
    target_state: OrderState,
    order_id: str = "ORD-FSM-1",
    offset_seconds: int = 0,
    source: str = "partner_webhook",
    reason: str = "",
) -> OrderEvent:
    return OrderEvent(
        event_id=event_id,
        order_id=order_id,
        target_state=target_state,
        occurred_at_utc=BASE_UTC + timedelta(seconds=offset_seconds),
        source=source,
        reason=reason,
    )


def test_transition_table_covers_all_states_and_is_acyclic_dag() -> None:
    assert set(ALLOWED_TRANSITIONS.keys()) == set(ALL_STATES)
    assert TERMINAL_STATES == frozenset(
        {OrderState.RETURN_RECEIVED, OrderState.CANCELLED}
    )

    for state in TERMINAL_STATES:
        assert is_terminal_state(state) is True
        assert OrderLifecycleFSM.is_terminal(state) is True
        assert allowed_next_states(state) == frozenset()
        assert OrderLifecycleFSM.allowed_targets(state) == frozenset()

    for state in set(ALL_STATES) - TERMINAL_STATES:
        assert is_terminal_state(state) is False
        assert len(allowed_next_states(state)) >= 1

    # Verify strict DAG (zero directed cycles) via three-color DFS
    visiting: set[OrderState] = set()
    visited: set[OrderState] = set()

    def dfs(node: OrderState) -> None:
        assert node not in visiting, f"Cycle detected at {node}"
        if node in visited:
            return
        visiting.add(node)
        for nxt in ALLOWED_TRANSITIONS[node]:
            dfs(nxt)
        visiting.remove(node)
        visited.add(node)

    for state in ALL_STATES:
        dfs(state)
    assert visited == set(ALL_STATES)

    with pytest.raises(TypeError):
        ALLOWED_TRANSITIONS[OrderState.CREATED] = frozenset()  # type: ignore[index]


@pytest.mark.parametrize("source_state", ALL_STATES)
@pytest.mark.parametrize("target_state", ALL_STATES)
def test_exhaustive_transition_matrix(
    source_state: OrderState,
    target_state: OrderState,
) -> None:
    snap = OrderLifecycleFSM.create_snapshot(
        order_id="ORD-MAT-1",
        initial_state=source_state,
    )
    event = _make_event(
        event_id=f"EVT-{source_state}-{target_state}",
        target_state=target_state,
        order_id="ORD-MAT-1",
        offset_seconds=5,
    )
    expected_legal = target_state in ALLOWED_TRANSITIONS[source_state]
    assert can_transition(source_state, target_state) is expected_legal
    assert OrderLifecycleFSM.can_transition(source_state, target_state) is expected_legal
    assert snap.can_transition_to(target_state) is expected_legal

    if expected_legal:
        res = OrderLifecycleFSM.apply(snap, event)
        assert res.applied is True
        assert res.deduplicated is False
        assert res.previous_state == source_state
        assert res.current_state == target_state
        assert res.event_id == event.event_id
        assert res.snapshot.state == target_state
        assert res.snapshot.applied_event_ids == (event.event_id,)
        assert res.snapshot.history == (event,)
        assert res.snapshot.updated_at_utc == event.occurred_at_utc
        # Original snapshot stays untouched
        assert snap.state == source_state
        assert snap.history == ()
    else:
        expected_code = (
            FSMErrorCode.TERMINAL_STATE
            if source_state in TERMINAL_STATES
            else FSMErrorCode.ILLEGAL_TRANSITION
        )
        with pytest.raises(FSMTransitionError) as exc_info:
            apply_event(snap, event)
        err = exc_info.value
        assert err.code == expected_code
        assert err.order_id == "ORD-MAT-1"
        assert err.current_state == source_state
        assert err.target_state == target_state
        assert err.event_id == event.event_id


@pytest.mark.parametrize(
    ("flow_name", "states"),
    [
        (
            "forward_standard_cod",
            (
                OrderState.ASN_RECEIVED,
                OrderState.SLOTTED,
                OrderState.CUSTOMS_CLEARED,
                OrderState.LINEHAUL_IN_TRANSIT,
                OrderState.AT_PUDO,
                OrderState.DELIVERED,
                OrderState.COD_COLLECTED,
            ),
        ),
        (
            "forward_atomic_pudo_cod",
            (
                OrderState.ASN_RECEIVED,
                OrderState.SLOTTED,
                OrderState.CUSTOMS_CLEARED,
                OrderState.LINEHAUL_IN_TRANSIT,
                OrderState.AT_PUDO,
                OrderState.COD_COLLECTED,
            ),
        ),
        (
            "exception_holds_recovery",
            (
                OrderState.ASN_RECEIVED,
                OrderState.HOLD_DISCREPANCY,
                OrderState.SLOTTED,
                OrderState.HOLD_CUSTOMS,
                OrderState.CUSTOMS_CLEARED,
                OrderState.LINEHAUL_IN_TRANSIT,
                OrderState.AT_PUDO,
                OrderState.DELIVERED,
            ),
        ),
        (
            "hold_discrepancy_return",
            (
                OrderState.ASN_RECEIVED,
                OrderState.HOLD_DISCREPANCY,
                OrderState.RETURN_INITIATED,
                OrderState.RETURN_IN_TRANSIT,
                OrderState.RETURN_RECEIVED,
            ),
        ),
        (
            "hold_customs_return",
            (
                OrderState.ASN_RECEIVED,
                OrderState.SLOTTED,
                OrderState.HOLD_CUSTOMS,
                OrderState.RETURN_INITIATED,
                OrderState.RETURN_IN_TRANSIT,
                OrderState.RETURN_RECEIVED,
            ),
        ),
        (
            "post_cod_reverse_return",
            (
                OrderState.ASN_RECEIVED,
                OrderState.SLOTTED,
                OrderState.CUSTOMS_CLEARED,
                OrderState.LINEHAUL_IN_TRANSIT,
                OrderState.AT_PUDO,
                OrderState.DELIVERED,
                OrderState.COD_COLLECTED,
                OrderState.RETURN_INITIATED,
                OrderState.RETURN_IN_TRANSIT,
                OrderState.RETURN_RECEIVED,
            ),
        ),
        (
            "cancel_from_created",
            (OrderState.CANCELLED,),
        ),
        (
            "cancel_from_customs_cleared",
            (
                OrderState.ASN_RECEIVED,
                OrderState.SLOTTED,
                OrderState.CUSTOMS_CLEARED,
                OrderState.CANCELLED,
            ),
        ),
    ],
)
def test_named_end_to_end_lifecycle_flows(
    flow_name: str,
    states: tuple[OrderState, ...],
) -> None:
    order_id = f"ORD-{flow_name}"
    events = [
        _make_event(
            event_id=f"EVT-{idx}",
            target_state=st_target,
            order_id=order_id,
            offset_seconds=idx * 10,
        )
        for idx, st_target in enumerate(states, start=1)
    ]
    final_snap = OrderLifecycleFSM.replay(order_id=order_id, events=events)
    assert final_snap.state == states[-1]
    assert len(final_snap.history) == len(states)
    assert final_snap.applied_event_ids == tuple(e.event_id for e in events)
    assert final_snap.is_terminal is (states[-1] in TERMINAL_STATES)


def test_cancellation_forbidden_after_linehaul_dispatch() -> None:
    post_dispatch = (
        OrderState.LINEHAUL_IN_TRANSIT,
        OrderState.AT_PUDO,
        OrderState.DELIVERED,
        OrderState.COD_COLLECTED,
        OrderState.RETURN_INITIATED,
        OrderState.RETURN_IN_TRANSIT,
    )
    for state in post_dispatch:
        snap = OrderSnapshot(order_id="ORD-1", state=state)
        cancel_evt = _make_event(
            event_id=f"EVT-CANCEL-{state}",
            target_state=OrderState.CANCELLED,
            order_id="ORD-1",
        )
        with pytest.raises(FSMTransitionError) as exc_info:
            apply_event(snap, cancel_evt)
        assert exc_info.value.code == FSMErrorCode.ILLEGAL_TRANSITION


def test_idempotent_duplicate_event_id_replay_and_guard_precedence() -> None:
    snap0 = OrderSnapshot(order_id="ORD-DUP-1")
    e1 = _make_event(
        event_id="EVT-1",
        target_state=OrderState.ASN_RECEIVED,
        order_id="ORD-DUP-1",
        offset_seconds=1,
    )
    res1 = apply_event(snap0, e1)
    assert res1.applied is True
    assert res1.deduplicated is False

    # Replaying same event_id immediately is a pure no-op
    dup_res = apply_event(res1.snapshot, e1)
    assert dup_res.applied is False
    assert dup_res.deduplicated is True
    assert dup_res.snapshot == res1.snapshot
    assert dup_res.previous_state == OrderState.ASN_RECEIVED
    assert dup_res.current_state == OrderState.ASN_RECEIVED

    # Transition to terminal CANCELLED
    e2 = _make_event(
        event_id="EVT-2",
        target_state=OrderState.CANCELLED,
        order_id="ORD-DUP-1",
        offset_seconds=2,
    )
    res2 = apply_event(res1.snapshot, e2)
    assert res2.snapshot.is_terminal is True

    # Duplicate event_id in terminal state still deduplicates cleanly
    dup_in_terminal = apply_event(res2.snapshot, e2)
    assert dup_in_terminal.applied is False
    assert dup_in_terminal.deduplicated is True
    assert dup_in_terminal.snapshot == res2.snapshot

    # New event_id in terminal state raises TERMINAL_STATE
    e3 = _make_event(
        event_id="EVT-3",
        target_state=OrderState.SLOTTED,
        order_id="ORD-DUP-1",
        offset_seconds=3,
    )
    with pytest.raises(FSMTransitionError) as term_exc:
        apply_event(res2.snapshot, e3)
    assert term_exc.value.code == FSMErrorCode.TERMINAL_STATE

    # ORDER_MISMATCH takes precedence even if event_id already seen
    wrong_order_evt = _make_event(
        event_id="EVT-1",
        target_state=OrderState.SLOTTED,
        order_id="ORD-OTHER-99",
        offset_seconds=4,
    )
    with pytest.raises(FSMTransitionError) as mismatch_exc:
        apply_event(res2.snapshot, wrong_order_evt)
    assert mismatch_exc.value.code == FSMErrorCode.ORDER_MISMATCH
    assert mismatch_exc.value.order_id == "ORD-DUP-1"


def test_out_of_order_webhooks_rejected_deterministically() -> None:
    snap = OrderSnapshot(order_id="ORD-OOO-1", state=OrderState.SLOTTED)
    early_delivery = _make_event(
        event_id="EVT-DELIV",
        target_state=OrderState.DELIVERED,
        order_id="ORD-OOO-1",
    )
    with pytest.raises(FSMTransitionError) as exc1:
        apply_event(snap, early_delivery)
    assert exc1.value.code == FSMErrorCode.ILLEGAL_TRANSITION

    early_return_rx = _make_event(
        event_id="EVT-RET-RX",
        target_state=OrderState.RETURN_RECEIVED,
        order_id="ORD-OOO-1",
    )
    with pytest.raises(FSMTransitionError) as exc2:
        apply_event(snap, early_return_rx)
    assert exc2.value.code == FSMErrorCode.ILLEGAL_TRANSITION


def test_order_snapshot_timestamp_normalization_and_validation() -> None:
    plus_three = timezone(timedelta(hours=3))
    snap = OrderSnapshot(
        order_id="ORD-TS-1",
        updated_at_utc=datetime(2026, 8, 1, 15, 0, 0, tzinfo=plus_three),
    )
    assert snap.updated_at_utc == datetime(2026, 8, 1, 12, 0, 0, tzinfo=UTC)

    with pytest.raises(ValidationError):
        OrderSnapshot(
            order_id="ORD-TS-2",
            updated_at_utc=datetime(2026, 8, 1, 12, 0, 0),
        )


@seed(20260202)
@settings(max_examples=200, deadline=None)
@given(
    steps=st.lists(
        st.tuples(
            st.sampled_from(ALL_STATES),
            st.integers(min_value=0, max_value=12),
            st.booleans(),
        ),
        min_size=1,
        max_size=40,
    )
)
def test_hypothesis_random_event_sequences_preserve_invariants(
    steps: list[tuple[OrderState, int, bool]],
) -> None:
    order_id = "ORD-PROP-1"
    snap = OrderSnapshot(order_id=order_id)
    terminal_locked_state: OrderState | None = None

    for idx, (target, event_slot, same_order) in enumerate(steps, start=1):
        evt = _make_event(
            event_id=f"EVT-{event_slot}",
            target_state=target,
            order_id=order_id if same_order else "ORD-WRONG",
            offset_seconds=idx,
        )
        prev_state = snap.state
        prev_len = len(snap.history)

        if not same_order:
            with pytest.raises(FSMTransitionError) as mismatch_err:
                apply_event(snap, evt)
            assert mismatch_err.value.code == FSMErrorCode.ORDER_MISMATCH
        elif evt.event_id in snap.applied_event_ids:
            res = apply_event(snap, evt)
            assert res.applied is False
            assert res.deduplicated is True
            assert res.snapshot == snap
        elif snap.is_terminal:
            with pytest.raises(FSMTransitionError) as term_err:
                apply_event(snap, evt)
            assert term_err.value.code == FSMErrorCode.TERMINAL_STATE
        elif can_transition(snap.state, target):
            res = apply_event(snap, evt)
            assert res.applied is True
            assert res.deduplicated is False
            assert res.previous_state == prev_state
            assert res.current_state == target
            assert len(res.snapshot.history) == prev_len + 1
            snap = res.snapshot
        else:
            with pytest.raises(FSMTransitionError) as illegal_err:
                apply_event(snap, evt)
            assert illegal_err.value.code == FSMErrorCode.ILLEGAL_TRANSITION

        if terminal_locked_state is not None:
            assert snap.state == terminal_locked_state
        elif snap.is_terminal:
            terminal_locked_state = snap.state

        assert tuple(e.event_id for e in snap.history) == snap.applied_event_ids
        assert len(set(snap.applied_event_ids)) == len(snap.applied_event_ids)

    replayed = replay_events(order_id=order_id, events=snap.history)
    assert replayed == snap


class _OrderFSMStateMachine(RuleBasedStateMachine):
    """Stateful Hypothesis model verifying FSM terminal lock and history."""

    def __init__(self) -> None:
        super().__init__()
        self.order_id = "ORD-STATEFUL-1"
        self.snapshot = OrderSnapshot(order_id=self.order_id)
        self.event_counter = 0
        self.terminal_reached: OrderState | None = None

    @rule(target_state=st.sampled_from(ALL_STATES))
    def send_new_event(self, target_state: OrderState) -> None:
        self.event_counter += 1
        evt = _make_event(
            event_id=f"EVT-NEW-{self.event_counter}",
            target_state=target_state,
            order_id=self.order_id,
            offset_seconds=self.event_counter,
        )
        if self.snapshot.is_terminal:
            with pytest.raises(FSMTransitionError) as exc:
                apply_event(self.snapshot, evt)
            assert exc.value.code == FSMErrorCode.TERMINAL_STATE
            return

        if can_transition(self.snapshot.state, target_state):
            res = apply_event(self.snapshot, evt)
            assert res.applied is True
            assert res.deduplicated is False
            self.snapshot = res.snapshot
            if self.snapshot.is_terminal:
                self.terminal_reached = self.snapshot.state
        else:
            with pytest.raises(FSMTransitionError) as exc:
                apply_event(self.snapshot, evt)
            assert exc.value.code == FSMErrorCode.ILLEGAL_TRANSITION

    @rule(target_state=st.sampled_from(ALL_STATES))
    def replay_existing_event(self, target_state: OrderState) -> None:
        if not self.snapshot.applied_event_ids:
            return
        seen_id = self.snapshot.applied_event_ids[0]
        evt = _make_event(
            event_id=seen_id,
            target_state=target_state,
            order_id=self.order_id,
            offset_seconds=self.event_counter + 1,
        )
        res = apply_event(self.snapshot, evt)
        assert res.applied is False
        assert res.deduplicated is True
        assert res.snapshot == self.snapshot

    @invariant()
    def terminal_never_exits_and_history_matches_replay(self) -> None:
        if self.terminal_reached is not None:
            assert self.snapshot.state == self.terminal_reached
            assert self.snapshot.is_terminal is True

        assert tuple(e.event_id for e in self.snapshot.history) == (
            self.snapshot.applied_event_ids
        )
        assert replay_events(self.order_id, self.snapshot.history) == self.snapshot


TestOrderFSMStateful = _OrderFSMStateMachine.TestCase
TestOrderFSMStateful.settings = settings(
    max_examples=200,
    stateful_step_count=25,
    deadline=None,
    derandomize=True,
)
