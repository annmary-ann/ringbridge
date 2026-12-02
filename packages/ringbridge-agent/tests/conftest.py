from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from ringbridge_core.spec import AgentSpec

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic" / "agent.yaml"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def spec_factory() -> Callable[..., AgentSpec]:
    """The dental example, optionally with a different `voice` section."""

    def make(voice: dict[str, Any] | None = None) -> AgentSpec:
        data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
        if voice is not None:
            data["spec"]["voice"] = voice
        return AgentSpec.model_validate(data)

    return make
