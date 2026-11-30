"""Review council: several reviewers judge the same diff independently (no debate), remarks are merged."""

from __future__ import annotations

import asyncio
from typing import Callable, Mapping

from .delegate import DelegateResult
from .plan import PlanTask
from .scheduler import Reviewer, Verdict


def make_council_reviewer(
    members: Mapping[str, Reviewer],
    *,
    on_verdict: Callable[[str, Verdict | None, str], None] | None = None,
) -> Reviewer:
    if not members:
        raise ValueError("council needs at least one member")
    names = list(members)

    async def review(task: PlanTask, result: DelegateResult) -> Verdict:
        async def ask(name: str) -> tuple[str, Verdict | None, str]:
            try:
                verdict = await members[name](task, result)
            except Exception as exc:  # noqa: BLE001 - a failing member never sinks the council
                error = str(exc)
                if on_verdict is not None:
                    on_verdict(name, None, error)
                return name, None, error
            if on_verdict is not None:
                on_verdict(name, verdict, "")
            return name, verdict, ""

        answered = await asyncio.gather(*(ask(name) for name in names))
        verdicts = [(name, verdict) for name, verdict, _ in answered if verdict is not None]
        if not verdicts:
            messages = "; ".join(f"{name}: {error}" for name, _, error in answered)
            raise RuntimeError(f"all council members failed: {messages}")
        rejecting = [(name, verdict) for name, verdict in verdicts if not verdict.approved]
        if not rejecting:
            return Verdict(True)
        remarks = "\n".join(f"[{name}] {verdict.feedback}" for name, verdict in rejecting)
        return Verdict(False, f"{len(rejecting)} of {len(verdicts)} reviewers requested changes:\n{remarks}")

    return review
