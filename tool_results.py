"""One structured execution outcome, with a compatibility adapter for text tools."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

_FAILURE = re.compile(r"错误|失败|未通过|已拒绝|未授权|(?:^|[\s_:：])(?:FAIL(?:ED|URE)?|BLOCKED|ABORTED|DENIED|ERROR)(?:$|[\s_:：(])", re.I)
_TEST_TOOLS = {"run_serial_test", "run_stress_test", "run_build_test", "device_driver_test"}


@dataclass(frozen=True)
class ToolResult:
    success: bool
    content: str
    status: str = "completed"
    error_code: str = ""
    artifacts: list[str] = field(default_factory=list)

    def __post_init__(self):
        if not self.success and self.status == "completed":
            object.__setattr__(self, "status", "failed")

    def as_dict(self) -> dict:
        return asdict(self)


class ToolOutput(str):
    """Retains legacy string APIs while carrying an explicit execution outcome."""
    def __new__(cls, result: ToolResult):
        output = str.__new__(cls, result.content)
        output.outcome = result
        return output


def normalize_result(name: str, value) -> ToolResult:
    if isinstance(value, ToolResult):
        return value
    if isinstance(value, ToolOutput):
        return value.outcome
    content = str(value) if value is not None else ""
    first_line = next((line.strip() for line in content.splitlines() if line.strip()), "")
    failed = bool(_FAILURE.search(content if name in _TEST_TOOLS else first_line))
    return ToolResult(not failed, content, "failed" if failed else "completed", "TOOL_FAILED" if failed else "")
