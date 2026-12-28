"""百炼主模型调度适配。"""

from livekit.agents import utils
from livekit.plugins import aliyun


class ScheduledDashScopeLLM(aliyun.LLM):
    """1.9.1 插件接收 temperature 但未将它带入流式请求。"""

    def __init__(self, *, temperature: float, **kwargs) -> None:
        super().__init__(temperature=temperature, **kwargs)
        self._temperature = temperature

    def chat(self, **kwargs):
        supplied = kwargs.get("extra_kwargs", {})
        extra = dict(supplied) if utils.is_given(supplied) else {}
        extra.setdefault("temperature", self._temperature)
        if (kwargs.get("tool_choice") == "auto" and len(kwargs.get("tools") or []) > 1
                and "parallel_tool_calls" not in extra):
            kwargs.setdefault("parallel_tool_calls", True)
        return super().chat(**{**kwargs, "extra_kwargs": extra})
