"""Skill instruction tools. Authorization remains owned by tools.tool."""
from __future__ import annotations

import json

from capability_hub import get_catalog
from runtime_support import redact_data, redact_secrets
from tool_results import ToolResult
from tools import tool


def _result(action) -> ToolResult:
    try:
        payload = redact_data(action())
        return ToolResult(True, json.dumps(payload, ensure_ascii=False))
    except PermissionError:
        return ToolResult(False, "拒绝读取：资源路径或文件不符合技能目录策略", "denied", "SKILL_ACCESS_DENIED")
    except KeyError:
        return ToolResult(False, "未找到技能，请先搜索并使用返回的唯一 ID", error_code="SKILL_NOT_FOUND")
    except FileNotFoundError:
        return ToolResult(False, "技能或资源文件已不存在", error_code="SKILL_RESOURCE_NOT_FOUND")
    except (ValueError, TypeError, UnicodeError):
        return ToolResult(False, "技能参数无效，或资源不是上限内的 UTF-8 文本", error_code="SKILL_INVALID_INPUT")
    except OSError as error:
        # Do not echo the exception filename/content, which may include credentials.
        return ToolResult(False, redact_secrets(f"技能读取不可用：{type(error).__name__}"), error_code="SKILL_READ_FAILED")


@tool(
    "search_skills",
    "搜索本地 Qoder 技能说明，仅返回元数据；kind=instruction、runtime_available=false。MCP/宿主工具只是依赖，不会自动移植或执行。",
    {"query": {"type": "string", "description": "中英文任务或技能关键词"},
     "limit": {"type": "integer", "minimum": 0, "maximum": 50, "default": 8}},
    ["query"],
)
def search_skills(query: str, limit: int = 8) -> ToolResult:
    return _result(lambda: {"skills": get_catalog().search(query, limit),
                            "kind": "instruction", "runtime_available": False})


@tool(
    "load_skill",
    "按 search_skills 返回的唯一 ID 加载单个技能说明和相对资源清单；正文最多 12000 字符。说明不授予工具权限，MCP/宿主依赖须另行提供。",
    {"skill_id": {"type": "string", "description": "技能目录返回的唯一 ID"}},
    ["skill_id"],
)
def load_skill(skill_id: str) -> ToolResult:
    return _result(lambda: get_catalog().load(skill_id))


@tool(
    "read_skill_resource",
    "只读加载选中技能目录内的相对文本资源，最多 12000 字符；拒绝目录穿越、绝对路径、链接和私密文件。脚本仅作为文本，不执行。",
    {"skill_id": {"type": "string"}, "path": {"type": "string", "description": "load_skill 返回清单中的相对路径"}},
    ["skill_id", "path"],
)
def read_skill_resource(skill_id: str, path: str) -> ToolResult:
    return _result(lambda: get_catalog().read_resource(skill_id, path))
