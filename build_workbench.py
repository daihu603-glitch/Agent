"""Build local VSIX and portable source packages without copying user state."""
from __future__ import annotations

import hashlib
import json
import shutil
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent
VERSION = "0.4.0"
CONFIG = """agent:
  provider: deepseek
  model: deepseek-chat
  api_key_env: DEEPSEEK_API_KEY
  max_steps: 30
  context_chars: 120000
  workspace: ./workspace
  project_roots: []
hardware: {}
toolchain: {}
android: {}
ai: {}
opcua:
  demo_endpoint: opc.tcp://127.0.0.1:4840/agent/demo
  allowed_endpoints: []
  writable_nodes: ["ns=2;s=Demo.Setpoint"]
"""


def core_files():
    for path in ROOT.glob("*.py"):
        yield path, path.name
    yield ROOT / "requirements.txt", "requirements.txt"
    yield ROOT / ".gitignore", ".gitignore"
    yield ROOT / "README.md", "README.md"
    yield ROOT / "UPGRADE_0.4.0_VALIDATION.md", "UPGRADE_0.4.0_VALIDATION.md"
    yield ROOT / "自动升级使用说明.md", "自动升级使用说明.md"
    yield ROOT / "源码与本机文件说明.md", "源码与本机文件说明.md"
    yield ROOT / "环境与资源包安装清单.md", "环境与资源包安装清单.md"
    yield ROOT / "Muse与Codex接入说明.md", "Muse与Codex接入说明.md"
    for filename in ("项目说明.md", "环境配置与使用说明.md", "智能产品全流程交付智能体架构.md", "待实现功能与方案.md",
                     "任务清单.md", "Agent 项目的持续维护规则.md", "嵌入式、Android、AI 与 OPC UA 产品全流程开发交付智能体.md",
                     "九项修复与实际运行边界.md", "IMPROVEMENTS_2026-11-10.md"):
        yield ROOT / filename, filename
    for path in ROOT.glob("*.example.yaml"):
        yield path, path.name
    for folder in ("workflows", "knowledge", "integrations/desktop", "integrations/mcp", "integrations/vscode", ".github", "imports/tools"):
        for path in (ROOT / folder).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts and "node_modules" not in path.parts:
                yield path, path.relative_to(ROOT).as_posix()


def build():
    output = ROOT / "dist"
    output.mkdir(exist_ok=True)
    files = list(core_files())
    staging = output / "core"
    staging.mkdir(exist_ok=True)
    for path, name in files:
        target = staging / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    (staging / "config.yaml").write_text(CONFIG, encoding="utf-8")
    for name in ("skills", "plugins"):
        (staging / "imports" / name).mkdir(parents=True, exist_ok=True)
    source_zip = output / f"AgentWorkbench-source-{VERSION}.zip"
    with zipfile.ZipFile(source_zip, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, name in files:
            archive.write(path, "AgentWorkbench/" + name)
        archive.writestr("AgentWorkbench/config.yaml", CONFIG)
        for folder in ("imports/skills", "imports/plugins"):
            archive.writestr("AgentWorkbench/" + folder + "/", "")
    extension = ROOT / "integrations/vscode"
    package = json.loads((extension / "package.json").read_text(encoding="utf-8"))
    version, publisher, name = (escape(package[key]) for key in ("version", "publisher", "name"))
    manifest = f'''<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">
<Metadata><Identity Language="en-US" Id="{name}" Version="{version}" Publisher="{publisher}"/><DisplayName>Agent 工作台</DisplayName><Description xml:space="preserve">本地智能体编程工作台</Description><Tags>ai,agent</Tags><Categories>Other</Categories><Properties><Property Id="Microsoft.VisualStudio.Code.Engine" Value="^1.85.0"/><Property Id="Microsoft.VisualStudio.Code.ExtensionDependencies" Value=""/><Property Id="Microsoft.VisualStudio.Code.ExtensionPack" Value=""/><Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="workspace"/></Properties></Metadata>
<Installation><InstallationTarget Id="Microsoft.VisualStudio.Code"/></Installation><Dependencies/><Assets><Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/></Assets></PackageManifest>'''
    content_types = '''<?xml version="1.0" encoding="utf-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="json" ContentType="application/json"/><Default Extension="js" ContentType="application/javascript"/><Default Extension="css" ContentType="text/css"/><Default Extension="svg" ContentType="image/svg+xml"/><Default Extension="py" ContentType="text/plain"/><Default Extension="yaml" ContentType="text/plain"/><Default Extension="toml" ContentType="text/plain"/><Default Extension="txt" ContentType="text/plain"/><Default Extension="md" ContentType="text/markdown"/><Default Extension="png" ContentType="image/png"/><Default Extension="ico" ContentType="image/x-icon"/><Default Extension="spec" ContentType="text/plain"/><Default Extension="vsixmanifest" ContentType="text/xml"/></Types>'''
    vsix = output / f"agent-workbench-{VERSION}.vsix"
    with zipfile.ZipFile(vsix, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("extension.vsixmanifest", manifest)
        for path in extension.rglob("*"):
            if path.is_file() and path.relative_to(extension).parts[0] in {"src", "media", "package.json"}:
                archive.write(path, "extension/" + path.relative_to(extension).as_posix())
        for path, name in files:
            archive.write(path, "extension/runtime/" + name)
        archive.writestr("extension/runtime/config.yaml", CONFIG)
    artifacts = [{"file": str(path), "size_bytes": path.stat().st_size,
                  "sha256": hashlib.sha256(path.read_bytes()).hexdigest()} for path in (source_zip, vsix)]
    (output / "manifest.json").write_text(json.dumps({"version": VERSION, "artifacts": artifacts}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(artifacts, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    build()
