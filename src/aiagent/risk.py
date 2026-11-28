from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path


class RiskStateError(ValueError):
    """Persisted risk state is invalid or cannot be interpreted safely."""


class RiskStateNotFound(RiskStateError):
    """Risk state has not been explicitly initialized."""


@dataclass(frozen=True)
class RiskState:
    baseline_equity: Decimal
    period_key: str
    entries_halted: bool = False
    halt_reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.baseline_equity, Decimal):
            raise TypeError("baseline_equity must be a Decimal")
        if not self.baseline_equity.is_finite() or self.baseline_equity <= 0:
            raise ValueError("baseline_equity must be finite and greater than zero")
        if not isinstance(self.period_key, str) or not self.period_key.strip():
            raise ValueError("period_key must be a non-empty string")
        if not isinstance(self.entries_halted, bool):
            raise TypeError("entries_halted must be a boolean")
        if self.entries_halted:
            if not isinstance(self.halt_reason, str) or not self.halt_reason.strip():
                raise ValueError("a halted state must include a halt_reason")
        elif self.halt_reason is not None:
            raise ValueError("an active state cannot include a halt_reason")

    def halt_new_entries(self, reason: str) -> RiskState:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("halt reason must be a non-empty string")
        if self.entries_halted:
            return self
        return replace(self, entries_halted=True, halt_reason=reason)


class JsonRiskStateStore:
    """Small atomic JSON store for risk baselines and entry-halt latches."""

    _SCHEMA_VERSION = 1
    _FIELDS = {
        "schema_version",
        "baseline_equity",
        "period_key",
        "entries_halted",
        "halt_reason",
    }
    _MAX_STATE_BYTES = 16_384

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> RiskState:
        try:
            with self.path.open("rb") as file:
                raw = file.read(self._MAX_STATE_BYTES + 1)
        except FileNotFoundError as exc:
            raise RiskStateNotFound("risk state is not initialized") from exc

        if len(raw) > self._MAX_STATE_BYTES:
            raise RiskStateError("risk state exceeds the maximum supported size")

        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=self._reject_duplicate_keys)
            if not isinstance(data, dict) or set(data) != self._FIELDS:
                raise RiskStateError("risk state has an unexpected schema")
            if type(data["schema_version"]) is not int or data["schema_version"] != self._SCHEMA_VERSION:
                raise RiskStateError("risk state schema version is unsupported")
            if not isinstance(data["baseline_equity"], str):
                raise RiskStateError("baseline_equity must be stored as a decimal string")
            if not isinstance(data["period_key"], str):
                raise RiskStateError("period_key must be a string")
            if not isinstance(data["entries_halted"], bool):
                raise RiskStateError("entries_halted must be a boolean")
            if data["halt_reason"] is not None and not isinstance(data["halt_reason"], str):
                raise RiskStateError("halt_reason must be a string or null")
            return RiskState(
                baseline_equity=Decimal(data["baseline_equity"]),
                period_key=data["period_key"],
                entries_halted=data["entries_halted"],
                halt_reason=data["halt_reason"],
            )
        except (json.JSONDecodeError, InvalidOperation, KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, RiskStateError):
                raise
            raise RiskStateError("risk state is invalid; refusing to reset it") from exc

    @staticmethod
    def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise RiskStateError("risk state contains a duplicate key")
            result[key] = value
        return result

    def initialize(self, state: RiskState) -> None:
        if not isinstance(state, RiskState):
            raise TypeError("state must be a RiskState")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            self.path,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
        os.close(descriptor)
        self._write_atomic(state)

    def save(self, state: RiskState) -> None:
        if not isinstance(state, RiskState):
            raise TypeError("state must be a RiskState")
        current = self.load()
        if (
            state.baseline_equity != current.baseline_equity
            or state.period_key != current.period_key
        ):
            raise RiskStateError("risk baseline changes require explicit reinitialization")
        if current.entries_halted:
            if not state.entries_halted:
                raise RiskStateError("an entry halt cannot be cleared by save")
            state = current
        self._write_atomic(state)

    def _write_atomic(self, state: RiskState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": self._SCHEMA_VERSION,
            "baseline_equity": str(state.baseline_equity),
            "period_key": state.period_key,
            "entries_halted": state.entries_halted,
            "halt_reason": state.halt_reason,
        }
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=self.path.parent,
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(payload, file, ensure_ascii=True, sort_keys=True)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            if os.name == "posix":
                temporary_path.chmod(0o600)
            os.replace(temporary_path, self.path)
            if os.name == "posix":
                directory_descriptor = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_descriptor)
                finally:
                    os.close(directory_descriptor)
        finally:
            temporary_path.unlink(missing_ok=True)
