from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Mapping, Protocol, Sequence

from .risk import JsonRiskStateStore, RiskState


class Side(str, Enum):
    LONG = "long"
    SHORT = "short"


class CloseStatus(str, Enum):
    MONITORING = "monitoring"
    CLOSED = "closed"
    PARTIALLY_CLOSED = "partially_closed"
    CLOSE_FAILED = "close_failed"


class CloseFailureCode(str, Enum):
    REJECTED = "rejected"
    UNAVAILABLE = "unavailable"
    NOT_CONFIRMED = "not_confirmed"
    UNKNOWN = "unknown"


class CloseError(Exception):
    def __init__(self, code: CloseFailureCode) -> None:
        if not isinstance(code, CloseFailureCode):
            raise TypeError("code must be a CloseFailureCode")
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True)
class CloseResult:
    remaining_quantity: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.remaining_quantity, Decimal):
            raise TypeError("remaining_quantity must be a Decimal")
        if not self.remaining_quantity.is_finite() or self.remaining_quantity < 0:
            raise ValueError("remaining_quantity must be finite and non-negative")


class MarketDataError(ValueError):
    """Market data cannot safely be used for position management."""


class StaleMarketPriceError(MarketDataError):
    """A quote is older than the caller's permitted age."""


@dataclass(frozen=True)
class Position:
    position_id: str
    symbol: str
    side: Side
    quantity: Decimal
    stop_price: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.position_id, str) or not self.position_id.strip():
            raise ValueError("position_id must be a non-empty string")
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        if not isinstance(self.side, Side):
            raise TypeError("side must be a Side")
        if not isinstance(self.quantity, Decimal):
            raise TypeError("quantity must be a Decimal")
        if not self.quantity.is_finite() or self.quantity <= 0:
            raise ValueError("quantity must be finite and greater than zero")
        if not isinstance(self.stop_price, Decimal):
            raise TypeError("stop_price must be a Decimal")
        if not self.stop_price.is_finite() or self.stop_price <= 0:
            raise ValueError("stop_price must be finite and greater than zero")


@dataclass(frozen=True)
class PriceQuote:
    price: Decimal
    observed_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.price, Decimal):
            raise TypeError("quote price must be a Decimal")
        if not self.price.is_finite() or self.price <= 0:
            raise ValueError("quote price must be finite and greater than zero")
        if not isinstance(self.observed_at, datetime):
            raise TypeError("observed_at must be a datetime")
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")


@dataclass(frozen=True)
class EntryGuards:
    boot_complete: bool = False
    kill_switch_active: bool = False
    daily_loss_limit_breached: bool = False

    def __post_init__(self) -> None:
        for value in (
            self.boot_complete,
            self.kill_switch_active,
            self.daily_loss_limit_breached,
        ):
            if not isinstance(value, bool):
                raise TypeError("entry guard values must be booleans")


@dataclass(frozen=True)
class PositionOutcome:
    position: Position
    status: CloseStatus
    failure_code: CloseFailureCode | None = None
    remaining_position: Position | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.position, Position):
            raise TypeError("position must be a Position")
        if not isinstance(self.status, CloseStatus):
            raise TypeError("status must be a CloseStatus")
        if self.failure_code is not None and not isinstance(
            self.failure_code, CloseFailureCode
        ):
            raise TypeError("failure_code must be a CloseFailureCode")
        if self.status is CloseStatus.CLOSE_FAILED:
            if self.failure_code is None:
                raise ValueError("a failed close must include a failure_code")
            if self.remaining_position is not None:
                raise ValueError("a failed close cannot include a partial position")
        elif self.status is CloseStatus.PARTIALLY_CLOSED:
            if self.failure_code is not None:
                raise ValueError("a partial close cannot include a failure_code")
            remaining = self.remaining_position
            if not isinstance(remaining, Position):
                raise ValueError("a partial close must include the remaining position")
            if (
                remaining.position_id != self.position.position_id
                or remaining.symbol != self.position.symbol
                or remaining.side is not self.position.side
                or remaining.stop_price != self.position.stop_price
                or remaining.quantity >= self.position.quantity
            ):
                raise ValueError("remaining position does not match the partial close")
        elif self.failure_code is not None:
            raise ValueError("only a failed close may include a failure_code")
        elif self.remaining_position is not None:
            raise ValueError("only a partial close may include a remaining position")


@dataclass(frozen=True)
class ManagementCycle:
    outcomes: tuple[PositionOutcome, ...]


class PositionCloser(Protocol):
    def close_position(self, position: Position) -> bool | CloseResult:
        """Return True for a full close or a CloseResult for a confirmed fill."""
        ...


class PositionLifecycleController:
    def __init__(self, state_store: JsonRiskStateStore, closer: PositionCloser) -> None:
        self._state_store = state_store
        self._closer = closer

    def can_open_new_position(self, guards: EntryGuards) -> bool:
        if not isinstance(guards, EntryGuards):
            raise TypeError("guards must be an EntryGuards")
        state = self._state_store.load()
        return (
            not state.entries_halted
            and guards.boot_complete
            and not guards.kill_switch_active
            and not guards.daily_loss_limit_breached
        )

    def manage_open_positions(
        self,
        positions: Sequence[Position],
        market_prices: Mapping[str, PriceQuote],
        *,
        now: datetime,
        max_quote_age: timedelta,
    ) -> ManagementCycle:
        if not isinstance(positions, Sequence):
            raise TypeError("positions must be a sequence")
        if not isinstance(market_prices, Mapping):
            raise TypeError("market_prices must be a mapping")
        if not isinstance(now, datetime):
            raise TypeError("now must be a datetime")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        if not isinstance(max_quote_age, timedelta) or max_quote_age <= timedelta(0):
            raise ValueError("max_quote_age must be a positive timedelta")

        prepared: list[tuple[Position, Decimal]] = []
        seen_position_ids: set[str] = set()
        for position in positions:
            if not isinstance(position, Position):
                raise TypeError("all positions must be Position instances")
            if position.position_id in seen_position_ids:
                raise ValueError(f"duplicate position id: {position.position_id}")
            seen_position_ids.add(position.position_id)

            if position.symbol not in market_prices:
                raise ValueError(f"missing market price for symbol {position.symbol}")
            quote = market_prices[position.symbol]
            if not isinstance(quote, PriceQuote):
                raise TypeError("market_prices values must be PriceQuote instances")
            quote_age = now - quote.observed_at
            if quote_age < timedelta(0):
                raise MarketDataError(f"future-dated market price for {position.symbol}")
            if quote_age > max_quote_age:
                raise StaleMarketPriceError(f"stale market price for {position.symbol}")
            prepared.append((position, quote.price))

        state = self._state_store.load()
        outcomes: list[PositionOutcome] = []

        for position, current_price in prepared:
            stop_triggered = (
                current_price <= position.stop_price
                if position.side is Side.LONG
                else current_price >= position.stop_price
            )
            if not stop_triggered:
                outcomes.append(PositionOutcome(position, CloseStatus.MONITORING))
                continue

            try:
                confirmed_closed = self._closer.close_position(position)
            except CloseError as exc:
                failure_code = exc.code
            except Exception:
                failure_code = CloseFailureCode.UNKNOWN
            else:
                if confirmed_closed is True:
                    outcomes.append(PositionOutcome(position, CloseStatus.CLOSED))
                    continue
                if isinstance(confirmed_closed, CloseResult):
                    remaining_quantity = confirmed_closed.remaining_quantity
                    if remaining_quantity == 0:
                        outcomes.append(PositionOutcome(position, CloseStatus.CLOSED))
                        continue
                    if remaining_quantity < position.quantity:
                        remaining_position = replace(
                            position,
                            quantity=remaining_quantity,
                        )
                        state = state.halt_new_entries(
                            f"position_partial_close:{position.position_id}"
                        )
                        self._state_store.save(state)
                        outcomes.append(
                            PositionOutcome(
                                position=position,
                                status=CloseStatus.PARTIALLY_CLOSED,
                                remaining_position=remaining_position,
                            )
                        )
                        continue
                    if remaining_quantity > position.quantity:
                        failure_code = CloseFailureCode.UNKNOWN
                    else:
                        failure_code = CloseFailureCode.NOT_CONFIRMED
                else:
                    failure_code = CloseFailureCode.NOT_CONFIRMED

            state = state.halt_new_entries(
                f"position_close_failed:{position.position_id}:{failure_code.value}"
            )
            self._state_store.save(state)
            outcomes.append(
                PositionOutcome(
                    position=position,
                    status=CloseStatus.CLOSE_FAILED,
                    failure_code=failure_code,
                )
            )

        return ManagementCycle(outcomes=tuple(outcomes))
