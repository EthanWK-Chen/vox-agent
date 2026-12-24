"""子智能体只接收固定输入和直接前置结果，不持有可写会话。"""

from dataclasses import dataclass
from typing import Mapping, Protocol

from voice_agent.domain.conversation.memory import Analysis, CommunicationState, Intent, Needs, Snapshot


@dataclass(frozen=True, slots=True)
class Result:
    analysis: Analysis
    input_tokens: int | None = None
    output_tokens: int | None = None

    def validate(self, name: str, snapshot: Snapshot) -> None:
        """校验结果归属与来源，避免跨角色写入或部分提交。"""
        if isinstance(self.analysis, Needs):
            if name != "needs":
                raise ValueError("unexpected needs result")
            self.analysis.validate(snapshot)
        elif isinstance(self.analysis, CommunicationState):
            if name != "communication_state":
                raise ValueError("unexpected communication state")
        elif not isinstance(self.analysis, Intent) or name in ("needs", "communication_state"):
            raise ValueError("unexpected analysis")


class Analyzer(Protocol):
    async def __call__(
        self, name: str, snapshot: Snapshot, dependencies: Mapping[str, Analysis]
    ) -> Result: ...
