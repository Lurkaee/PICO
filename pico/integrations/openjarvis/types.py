"""Zero-dependency OpenJarvis-compatible tool primitives for OJ-PICO-01.

Matches upstream OpenJarvis (commit 89d48f9fbe39d9913c69185a861d2e2207395f95):
- openjarvis.tools._stubs.ToolSpec
- openjarvis.tools._stubs.BaseTool
- openjarvis.core.types.ToolCall
- openjarvis.core.types.ToolResult

Upstream OpenJarvis declares ``requires-python = ">=3.11,<3.14"`` due to
transitive ``datasets``/``pandas``/``numpy`` packaging constraints on Windows
Python 3.14. Keeping these thin structural types in-tree preserves full
duck-typed interoperability with OpenJarvis without breaking PICO's Python
3.12-3.14 Windows support or adding heavy runtime dependencies.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class ToolSpec:
    """Declarative description of a tool's interface and characteristics."""

    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=dict)
    category: str = ""
    cost_estimate: float = 0.0
    latency_estimate: float = 0.0
    requires_confirmation: bool = False
    timeout_seconds: float = 30.0
    required_capabilities: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ToolCall:
    """A single tool invocation request embedded in an assistant message."""

    id: str
    name: str
    arguments: str  # JSON string


@dataclass(slots=True)
class ToolResult:
    """Result returned by a tool invocation."""

    tool_name: str
    content: str
    success: bool = True
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    latency_seconds: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


class BaseTool(ABC):
    """OpenJarvis-compatible base class for all tool implementations."""

    tool_id: str
    is_local: bool = True

    @property
    @abstractmethod
    def spec(self) -> ToolSpec:
        """Return the tool specification."""

    @abstractmethod
    def execute(self, **params: Any) -> ToolResult:
        """Execute the tool with the given parameters."""

    def to_openai_function(self) -> dict[str, Any]:
        """Convert to OpenAI function-calling format."""
        s = self.spec
        return {
            "type": "function",
            "function": {
                "name": s.name,
                "description": s.description,
                "parameters": s.parameters,
            },
        }
