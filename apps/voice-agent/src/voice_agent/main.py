"""Worker CLI bootstrap for VoxAgent real-time voice agent."""

from __future__ import annotations

import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from livekit import agents
from livekit.agents import cli

from voice_agent.entrypoint import entrypoint, prewarm

DEFAULT_LIVEKIT_WS_URL = "ws://127.0.0.1:7880"


def load_environment(repo_root: Path | None = None) -> None:
    """Load root ``.env`` (and optional module ``.env``) without overriding existing env vars.

    Also bridges ``LIVEKIT_WS_URL`` (used by ``call-control``) to ``LIVEKIT_URL``
    expected by ``livekit-agents``, defaulting to ``ws://127.0.0.1:7880`` for local dev.
    """
    module_dir = Path(__file__).resolve().parents[2]
    resolved_root = repo_root if repo_root is not None else module_dir.parents[1]

    for candidate in (module_dir / ".env", resolved_root / ".env"):
        if candidate.is_file():
            load_dotenv(dotenv_path=candidate, override=False)

    if not os.environ.get("LIVEKIT_URL"):
        ws_url = os.environ.get("LIVEKIT_WS_URL", "").strip() or DEFAULT_LIVEKIT_WS_URL
        os.environ["LIVEKIT_URL"] = ws_url


def build_worker_options() -> agents.WorkerOptions:
    """Build ``WorkerOptions`` bound to the configured LiveKit WebSocket endpoint."""
    ws_url = (
        os.environ.get("LIVEKIT_URL", "").strip()
        or os.environ.get("LIVEKIT_WS_URL", "").strip()
        or DEFAULT_LIVEKIT_WS_URL
    )
    return agents.WorkerOptions(
        entrypoint_fnc=entrypoint,
        prewarm_fnc=prewarm,
        ws_url=ws_url,
        api_key=os.environ.get("LIVEKIT_API_KEY") or None,
        api_secret=os.environ.get("LIVEKIT_API_SECRET") or None,
    )


def run() -> None:
    """CLI entrypoint (`uv run voice-agent dev` / `python -m voice_agent.main dev`)."""
    logging.basicConfig(
        level=os.environ.get("VOICE_AGENT_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
    )
    load_environment()
    cli.run_app(build_worker_options())


if __name__ == "__main__":
    run()
