"""Structured, append-only failure records for backtest runners."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path
from typing import Literal

Layer = Literal["ingest", "ai", "engine", "export"]
Nature = Literal["deterministic_bug", "probabilistic_miss"]


@dataclass(frozen=True, slots=True)
class BacktestFailure:
    layer: Layer
    nature: Nature
    reason: str

    def __post_init__(self) -> None:
        if self.layer not in {"ingest", "ai", "engine", "export"}:
            raise ValueError(f"unknown failure layer: {self.layer!r}")
        if self.nature not in {"deterministic_bug", "probabilistic_miss"}:
            raise ValueError(f"unknown failure nature: {self.nature!r}")
        if not self.reason.strip():
            raise ValueError("failure reason must describe the contract violation or diff")

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, ensure_ascii=False)


def log_failure(path: str | Path, failure: BacktestFailure) -> None:
    """Append exactly one JSON object per failed backtest case."""
    with Path(path).open("a", encoding="utf-8") as output:
        output.write(failure.to_json() + "\n")
