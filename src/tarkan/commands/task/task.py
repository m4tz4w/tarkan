"""A task of the dispatcher."""

from dataclasses import dataclass


@dataclass
class Task:
    id: str
    agent: str | None
    actor: str | None
    state: str           # submitted, working, completed, failed, ...
    since: str | None    # when it got into this state
    steps: list[str]     # what the agent did so far
    message: str         # why it is in this state
    results: list[str]

    @classmethod
    def from_a2a(cls, data: dict) -> "Task":
        """From the JSON of the dispatcher, which leaves out empty fields."""
        metadata = data.get("metadata") or {}
        status = data["status"]
        history = data.get("history") or []
        return cls(
            id=data["id"],
            agent=metadata.get("agent"),
            actor=metadata.get("actor"),
            state=status["state"].removeprefix("TASK_STATE_").lower(),
            since=status.get("timestamp"),
            steps=[cls.join_parts(message) for message in history if message.get("role") == "ROLE_AGENT"],
            message=cls.join_parts(status.get("message") or {}),
            results=[cls.join_parts(artifact) for artifact in data.get("artifacts") or []],
        )

    @staticmethod
    def join_parts(message: dict) -> str:
        """The text of a message or an artifact."""
        return "\n".join(part.get("text", "") for part in message.get("parts") or [])

    @property
    def finished(self) -> bool:
        return self.state in ("completed", "failed", "canceled", "rejected")

    def summary(self) -> str:
        """One line for a list of tasks."""
        return f"{self.id}  {self.state:<10} {self.actor}  {self.since}"

    def describe(self) -> str:
        lines = [
            f"task    {self.id}",
            f"agent   {self.agent}",
            f"actor   {self.actor}",
            f"state   {self.state}  (since {self.since})",
        ]
        if self.steps:
            lines.append(f"steps   {len(self.steps)}, the last ones:")
            lines += ["  - " + " ".join(step.split())[:200] for step in self.steps[-8:]]
        if self.message:
            lines += ["message", self.message]
        for result in self.results:
            lines += ["result", result]
        return "\n".join(lines)
