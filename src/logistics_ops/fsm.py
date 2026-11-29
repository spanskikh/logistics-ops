"""Pure deterministic Order Lifecycle Finite State Machine."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from types import MappingProxyType

from pydantic import Field, field_validator

from logistics_ops.models import (
    FSMErrorCode,
    OrderEvent,
    OrderState,
    StrictDomainModel,
)

TERMINAL_STATES: frozenset[OrderState] = frozenset(
    {
        OrderState.RETURN_RECEIVED,
        OrderState.CANCELLED,
    }
)

_TRANSITION_MAP: dict[OrderState, frozenset[OrderState]] = {
    OrderState.CREATED: frozenset(
        {
            OrderState.ASN_RECEIVED,
            OrderState.CANCELLED,
        }
    ),
    OrderState.ASN_RECEIVED: frozenset(
        {
            OrderState.SLOTTED,
            OrderState.HOLD_DISCREPANCY,
            OrderState.CANCELLED,
        }
    ),
    OrderState.HOLD_DISCREPANCY: frozenset(
        {
            OrderState.SLOTTED,
            OrderState.RETURN_INITIATED,
            OrderState.CANCELLED,
        }
    ),
    OrderState.SLOTTED: frozenset(
        {
            OrderState.CUSTOMS_CLEARED,
            OrderState.HOLD_CUSTOMS,
            OrderState.CANCELLED,
        }
    ),
    OrderState.HOLD_CUSTOMS: frozenset(
        {
            OrderState.CUSTOMS_CLEARED,
            OrderState.RETURN_INITIATED,
            OrderState.CANCELLED,
        }
    ),
    OrderState.CUSTOMS_CLEARED: frozenset(
        {
            OrderState.LINEHAUL_IN_TRANSIT,
            OrderState.CANCELLED,
        }
    ),
    OrderState.LINEHAUL_IN_TRANSIT: frozenset(
        {
            OrderState.AT_PUDO,
            OrderState.RETURN_INITIATED,
        }
    ),
    OrderState.AT_PUDO: frozenset(
        {
            OrderState.DELIVERED,
            OrderState.COD_COLLECTED,
            OrderState.RETURN_INITIATED,
        }
    ),
    OrderState.DELIVERED: frozenset(
        {
            OrderState.COD_COLLECTED,
            OrderState.RETURN_INITIATED,
        }
    ),
    OrderState.COD_COLLECTED: frozenset(
        {
            OrderState.RETURN_INITIATED,
        }
    ),
    OrderState.RETURN_INITIATED: frozenset(
        {
            OrderState.RETURN_IN_TRANSIT,
        }
    ),
    OrderState.RETURN_IN_TRANSIT: frozenset(
        {
            OrderState.RETURN_RECEIVED,
        }
    ),
    OrderState.RETURN_RECEIVED: frozenset(),
    OrderState.CANCELLED: frozenset(),
}

ALLOWED_TRANSITIONS: Mapping[OrderState, frozenset[OrderState]] = MappingProxyType(
    _TRANSITION_MAP
)


class FSMTransitionError(Exception):
    """Structured error raised when an order event violates FSM rules."""

    def __init__(
        self,
        *,
        code: FSMErrorCode,
        order_id: str,
        current_state: OrderState,
        target_state: OrderState,
        event_id: str,
        detail: str,
    ) -> None:
        self.code = code
        self.order_id = order_id
        self.current_state = current_state
        self.target_state = target_state
        self.event_id = event_id
        self.detail = detail
        msg = (
            f"[{code}] order={order_id} event={event_id} "
            f"{current_state}->{target_state}: {detail}"
        )
        super().__init__(msg)


class OrderSnapshot(StrictDomainModel):
    """Immutable snapshot of an order's current FSM state and history."""

    order_id: str = Field(min_length=1, max_length=64)
    state: OrderState = OrderState.CREATED
    applied_event_ids: tuple[str, ...] = ()
    history: tuple[OrderEvent, ...] = ()
    updated_at_utc: datetime | None = None

    @field_validator("updated_at_utc")
    @classmethod
    def _check_updated_at_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("updated_at_utc must be timezone-aware.")
        return value.astimezone(UTC)

    @property
    def is_terminal(self) -> bool:
        """Return True if the snapshot is in a terminal FSM state."""
        return self.state in TERMINAL_STATES

    def can_transition_to(self, target_state: OrderState) -> bool:
        """Return True if target_state is legally reachable in one step."""
        return can_transition(self.state, target_state)


class TransitionResult(StrictDomainModel):
    """Deterministic result of applying one OrderEvent to a snapshot."""

    snapshot: OrderSnapshot
    previous_state: OrderState
    current_state: OrderState
    event_id: str
    applied: bool
    deduplicated: bool


def is_terminal_state(state: OrderState) -> bool:
    """Return True when state allows no further outgoing transitions."""
    return state in TERMINAL_STATES


def allowed_next_states(state: OrderState) -> frozenset[OrderState]:
    """Return the immutable set of legal target states from state."""
    return ALLOWED_TRANSITIONS[state]


def can_transition(current_state: OrderState, target_state: OrderState) -> bool:
    """Return True iff current_state -> target_state is a legal edge."""
    return target_state in ALLOWED_TRANSITIONS[current_state]


def apply_event(snapshot: OrderSnapshot, event: OrderEvent) -> TransitionResult:
    """Apply an OrderEvent purely, enforcing idempotency and FSM guards."""
    if event.order_id != snapshot.order_id:
        raise FSMTransitionError(
            code=FSMErrorCode.ORDER_MISMATCH,
            order_id=snapshot.order_id,
            current_state=snapshot.state,
            target_state=event.target_state,
            event_id=event.event_id,
            detail="Event order_id does not match snapshot order_id.",
        )

    if event.event_id in snapshot.applied_event_ids:
        return TransitionResult(
            snapshot=snapshot,
            previous_state=snapshot.state,
            current_state=snapshot.state,
            event_id=event.event_id,
            applied=False,
            deduplicated=True,
        )

    if snapshot.state in TERMINAL_STATES:
        raise FSMTransitionError(
            code=FSMErrorCode.TERMINAL_STATE,
            order_id=snapshot.order_id,
            current_state=snapshot.state,
            target_state=event.target_state,
            event_id=event.event_id,
            detail="Cannot transition out of a terminal order state.",
        )

    if event.target_state not in ALLOWED_TRANSITIONS[snapshot.state]:
        raise FSMTransitionError(
            code=FSMErrorCode.ILLEGAL_TRANSITION,
            order_id=snapshot.order_id,
            current_state=snapshot.state,
            target_state=event.target_state,
            event_id=event.event_id,
            detail="Requested state transition is not permitted.",
        )

    updated = OrderSnapshot(
        order_id=snapshot.order_id,
        state=event.target_state,
        applied_event_ids=(*snapshot.applied_event_ids, event.event_id),
        history=(*snapshot.history, event),
        updated_at_utc=event.occurred_at_utc,
    )
    return TransitionResult(
        snapshot=updated,
        previous_state=snapshot.state,
        current_state=event.target_state,
        event_id=event.event_id,
        applied=True,
        deduplicated=False,
    )


def replay_events(
    order_id: str,
    events: Sequence[OrderEvent],
    initial_state: OrderState = OrderState.CREATED,
) -> OrderSnapshot:
    """Fold a sequence of OrderEvents deterministically into a snapshot."""
    snapshot = OrderSnapshot(order_id=order_id, state=initial_state)
    for event in events:
        snapshot = apply_event(snapshot, event).snapshot
    return snapshot


class OrderLifecycleFSM:
    """Stateless namespace facade over the pure Order Lifecycle FSM."""

    @staticmethod
    def create_snapshot(
        order_id: str,
        initial_state: OrderState = OrderState.CREATED,
    ) -> OrderSnapshot:
        """Create an initial immutable OrderSnapshot."""
        return OrderSnapshot(order_id=order_id, state=initial_state)

    @staticmethod
    def apply(snapshot: OrderSnapshot, event: OrderEvent) -> TransitionResult:
        """Apply a single event to an OrderSnapshot."""
        return apply_event(snapshot, event)

    @staticmethod
    def replay(
        order_id: str,
        events: Sequence[OrderEvent],
        initial_state: OrderState = OrderState.CREATED,
    ) -> OrderSnapshot:
        """Replay a sequence of events starting from initial_state."""
        return replay_events(order_id=order_id, events=events, initial_state=initial_state)

    @staticmethod
    def can_transition(current_state: OrderState, target_state: OrderState) -> bool:
        """Return True iff the directed transition edge is legal."""
        return can_transition(current_state, target_state)

    @staticmethod
    def allowed_targets(state: OrderState) -> frozenset[OrderState]:
        """Return legal next states from the given state."""
        return allowed_next_states(state)

    @staticmethod
    def is_terminal(state: OrderState) -> bool:
        """Return True when the state is terminal."""
        return is_terminal_state(state)
