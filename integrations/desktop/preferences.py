"""Desktop palettes and host configuration export; never edits host settings."""
import json
from pathlib import Path

THEMES = {
    "明亮": ("#f6f8fc", "#e9eef7", "#17253c", "#52627a", "#245fc7"),
    "昏暗": ("#171c26", "#202735", "#e4eaf3", "#a4b3c9", "#86b7ff"),
    "粉紫治愈": ("#fff7fc", "#f2e6f4", "#422a50", "#795d83", "#9252a6"),
    "暖绿": ("#f6f8ed", "#e5eddb", "#283e31", "#596e50", "#426d43"),
}


def mcp_template(host, core, project, data_dir, python, frozen=False):
    if frozen:
        command = str(Path(python).with_name("AgentRuntime.exe"))
        args = ["--mcp"]
    else:
        command = python
        args = [str(Path(core) / "integrations" / "mcp" / "stdio_server.py")]
    args += ["--project", str(project), "--data-dir", str(data_dir), "--approval-mode", "deny"]
    if host == "Codex":
        return ("[mcp_servers.embedded_agent]\ncommand = " + json.dumps(command, ensure_ascii=False)
                + "\nargs = " + json.dumps(args, ensure_ascii=False) + "\n")
    return json.dumps({"mcpServers": {"embedded_agent": {"command": command, "args": args}}}, ensure_ascii=False, indent=2) + "\n"
