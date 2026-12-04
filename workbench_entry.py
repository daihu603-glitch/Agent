"""Packaged entry point for the desktop, stdio bridge and MCP server."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def main():
    if "--bridge" in sys.argv:
        sys.argv.remove("--bridge")
        from ide_bridge import main as bridge_main
        return bridge_main()
    if "--mcp" in sys.argv:
        sys.argv.remove("--mcp")
        from integrations.mcp.stdio_server import main as mcp_main
        return mcp_main()
    if "--approval-dialog" in sys.argv:
        from runtime_support import ensure_utf8_stdio
        ensure_utf8_stdio()
        from ide_service import approval_dialog
        return approval_dialog()
    from integrations.desktop.workbench import main as desktop_main
    desktop_main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
