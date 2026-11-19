# Copyright (c) 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional, Tuple


@dataclass(frozen=True)
class ConditionalBranch:
    """One branch in an ordered preprocessor branch chain."""

    kind: str
    expression: Optional[str] = None

    def __post_init__(self):
        if self.kind not in {"ifdef", "ifndef", "elsif", "else"}:
            raise ValueError(f"Unsupported conditional branch kind: {self.kind!r}")
        if self.kind == "else":
            if self.expression not in (None, ""):
                raise ValueError("An else branch cannot have an expression")
        elif not self.expression:
            raise ValueError(f"A {self.kind} branch requires an expression")


@dataclass(frozen=True)
class ConditionalPathFrame:
    """Selection of one branch from a complete ordered branch chain."""

    branches: Tuple[ConditionalBranch, ...]
    selected: int

    def __post_init__(self):
        if not self.branches:
            raise ValueError("A conditional path frame requires at least one branch")
        if self.selected < 0 or self.selected >= len(self.branches):
            raise ValueError(
                f"Selected branch {self.selected} is outside a {len(self.branches)}-branch chain"
            )
        if self.branches[0].kind not in {"ifdef", "ifndef"}:
            raise ValueError("The first conditional branch must be ifdef or ifndef")
        for branch in self.branches[1:]:
            if branch.kind not in {"elsif", "else"}:
                raise ValueError("Branches after the first must be elsif or else")
        if any(branch.kind == "else" for branch in self.branches[:-1]):
            raise ValueError("An else branch must be last")


ConditionPath = Tuple[ConditionalPathFrame, ...]


def _branch_from_raw(raw: Any) -> ConditionalBranch:
    if isinstance(raw, ConditionalBranch):
        return raw
    if isinstance(raw, dict):
        return ConditionalBranch(
            kind=str(raw["kind"]),
            expression=raw.get("expression"),
        )
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        return ConditionalBranch(kind=str(raw[0]), expression=raw[1])
    raise TypeError(f"Invalid conditional branch: {raw!r}")


def _frame_from_raw(raw: Any) -> ConditionalPathFrame:
    if isinstance(raw, ConditionalPathFrame):
        return raw
    if not isinstance(raw, dict):
        raise TypeError(f"Invalid conditional path frame: {raw!r}")
    return ConditionalPathFrame(
        branches=tuple(_branch_from_raw(branch) for branch in raw.get("branches", ())),
        selected=int(raw["selected"]),
    )


def normalize_condition_path(
    condition: Optional[str] = None,
    condition_path: Optional[Iterable[Any]] = None,
) -> ConditionPath:
    """Normalize legacy scalar guards and structured YAML paths."""

    if condition_path:
        return tuple(_frame_from_raw(frame) for frame in condition_path)
    if not condition:
        return ()
    kind = "ifndef" if condition.startswith("!") else "ifdef"
    expression = condition[1:] if kind == "ifndef" else condition
    return (
        ConditionalPathFrame(
            branches=(ConditionalBranch(kind=kind, expression=expression),),
            selected=0,
        ),
    )


def condition_path_to_data(path: ConditionPath) -> list[dict]:
    """Return the stable YAML/JSON representation of a condition path."""

    return [
        {
            "branches": [
                {
                    "kind": branch.kind,
                    **({"expression": branch.expression} if branch.expression is not None else {}),
                }
                for branch in frame.branches
            ],
            "selected": frame.selected,
        }
        for frame in path
    ]


def legacy_condition(path: ConditionPath) -> Optional[str]:
    """Return the old scalar form when the path is exactly one simple branch."""

    if len(path) != 1:
        return None
    frame = path[0]
    if len(frame.branches) != 1 or frame.selected != 0:
        return None
    branch = frame.branches[0]
    if branch.kind == "ifdef":
        return branch.expression
    if branch.kind == "ifndef":
        return f"!{branch.expression}"
    return None
