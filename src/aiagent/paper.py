"""Local-only paper exchange for deterministic position lifecycle simulations."""

from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import sqlite3
from typing import Iterator

from .lifecycle import (
    CloseError,
    CloseFailureCode,
    CloseResult,
    Position,
    Side,
)


_SCHEMA_VERSION = "1"


@dataclass(frozen=True)
class PaperFill:
    position_id: str
    symbol: str
    side: Side
    closed_quantity: Decimal
    remaining_quantity: Decimal


class PaperExchange:
    """A SQLite-backed fake exchange; it never connects to a network."""

    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        self._next_close_fill: Decimal | None = None
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO paper_meta (key, value) VALUES (?, ?)",
                ("schema_version", _SCHEMA_VERSION),
            )
            version = connection.execute(
                "SELECT value FROM paper_meta WHERE key = ?",
                ("schema_version",),
            ).fetchone()
            if version is None or version["value"] != _SCHEMA_VERSION:
                raise RuntimeError("unsupported paper exchange database version")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_positions (
                    position_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    stop_price TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_fills (
                    fill_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    position_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    closed_quantity TEXT NOT NULL,
                    remaining_quantity TEXT NOT NULL
                )
                """
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self._database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def add_position(self, position: Position) -> None:
        if not isinstance(position, Position):
            raise TypeError("position must be a Position")
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO paper_positions
                    (position_id, symbol, side, quantity, stop_price)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    position.position_id,
                    position.symbol,
                    position.side.value,
                    str(position.quantity),
                    str(position.stop_price),
                ),
            )

    def open_positions(self) -> tuple[Position, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT position_id, symbol, side, quantity, stop_price
                FROM paper_positions
                ORDER BY position_id
                """
            ).fetchall()
        return tuple(self._position_from_row(row) for row in rows)

    def set_next_close_fill(self, quantity: Decimal) -> None:
        if not isinstance(quantity, Decimal):
            raise TypeError("quantity must be a Decimal")
        if not quantity.is_finite() or quantity <= 0:
            raise ValueError("quantity must be finite and positive")
        self._next_close_fill = quantity

    def close_position(self, position: Position) -> CloseResult:
        if not isinstance(position, Position):
            raise TypeError("position must be a Position")
        fill_quantity = self._next_close_fill
        self._next_close_fill = None
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT position_id, symbol, side, quantity, stop_price
                FROM paper_positions
                WHERE position_id = ?
                """,
                (position.position_id,),
            ).fetchone()
            if row is None:
                return CloseResult(Decimal("0"))

            current = self._position_from_row(row)
            if (
                current.symbol != position.symbol
                or current.side is not position.side
                or current.stop_price != position.stop_price
            ):
                raise CloseError(CloseFailureCode.REJECTED)
            closed_quantity = (
                current.quantity if fill_quantity is None else fill_quantity
            )
            if closed_quantity > current.quantity:
                raise ValueError("simulated fill exceeds the open position quantity")
            remaining_quantity = current.quantity - closed_quantity
            if remaining_quantity == 0:
                connection.execute(
                    "DELETE FROM paper_positions WHERE position_id = ?",
                    (current.position_id,),
                )
            else:
                connection.execute(
                    """
                    UPDATE paper_positions
                    SET quantity = ?
                    WHERE position_id = ?
                    """,
                    (str(remaining_quantity), current.position_id),
                )
            connection.execute(
                """
                INSERT INTO paper_fills (
                    position_id, symbol, side, closed_quantity, remaining_quantity
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    current.position_id,
                    current.symbol,
                    current.side.value,
                    str(closed_quantity),
                    str(remaining_quantity),
                ),
            )
        return CloseResult(remaining_quantity)

    def fill_history(self) -> tuple[PaperFill, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT position_id, symbol, side, closed_quantity, remaining_quantity
                FROM paper_fills
                ORDER BY fill_id
                """
            ).fetchall()
        return tuple(
            PaperFill(
                position_id=row["position_id"],
                symbol=row["symbol"],
                side=Side(row["side"]),
                closed_quantity=Decimal(row["closed_quantity"]),
                remaining_quantity=Decimal(row["remaining_quantity"]),
            )
            for row in rows
        )

    @staticmethod
    def _position_from_row(row: sqlite3.Row) -> Position:
        return Position(
            position_id=row["position_id"],
            symbol=row["symbol"],
            side=Side(row["side"]),
            quantity=Decimal(row["quantity"]),
            stop_price=Decimal(row["stop_price"]),
        )
