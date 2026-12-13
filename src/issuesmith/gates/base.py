"""Gate protocol and ContractInput for requires evaluation (#3626)."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ContractInput:
    """Input passed to gate.check() and gate.fix() during requires evaluation."""

    body: str
    labels: list[str] = field(default_factory=list)
    artifacts: dict = field(default_factory=dict)


__all__ = ["ContractInput"]
