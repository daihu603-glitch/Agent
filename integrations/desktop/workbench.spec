from pathlib import Path
root = Path(SPECPATH).resolve().parents[1]
staging = root / 'dist' / 'core'
hidden = [path.stem for path in staging.glob('*.py') if path.stem not in {'selftest', 'workbench_entry'}]
a = Analysis([str(root / 'workbench_entry.py')], pathex=[str(root)], binaries=[], datas=[(str(staging), '.')],
             hiddenimports=hidden, hookspath=[str(root / 'integrations/desktop/hooks')], hooksconfig={}, runtime_hooks=[],
             excludes=['numpy', 'scipy', 'pandas', 'matplotlib', 'torch', 'pytest', 'IPython', 'PyQt5', 'PySide6'], noarchive=False)
pyz = PYZ(a.pure)
runtime = EXE(pyz, a.scripts, [], exclude_binaries=True, name='AgentRuntime', debug=False, icon=str(root / 'integrations/desktop/assets/agent.ico'),
              bootloader_ignore_signals=False, strip=False, upx=False, console=True)
desktop = EXE(pyz, a.scripts, [], exclude_binaries=True, name='AgentWorkbench', debug=False, icon=str(root / 'integrations/desktop/assets/agent.ico'),
              bootloader_ignore_signals=False, strip=False, upx=False, console=False)
coll = COLLECT(runtime, desktop, a.binaries, a.datas, strip=False, upx=False, name='AgentWorkbench-0.3.0')
