"""Scripted offline baseline agents (no model). Reports must name them as scripted."""

from __future__ import annotations

from evals.world import AgentTurn


class HandoffAgent:
    """Always hands off to staff and calls no tools: the floor any real agent must beat."""

    def respond(self, inp: object) -> AgentTurn:
        return AgentTurn("Thanks for the details. A staff member will review this request and follow up.")


def handoff_agent() -> HandoffAgent:
    return HandoffAgent()
