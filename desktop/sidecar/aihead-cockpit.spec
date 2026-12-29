# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the single-file AiHead Cockpit sidecar executable.

Build from the repository root (Windows example):
    uv run --with pyinstaller pyinstaller --noconfirm --clean \
        --distpath desktop/sidecar/dist \
        --workpath desktop/sidecar/build \
        desktop/sidecar/aihead-cockpit.spec
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parents[1]
SRC_DIR = REPO_ROOT / "src"
COCKPIT_DIR = SRC_DIR / "herdr_master" / "cockpit"

datas = [
    # Cockpit web UI assets (index.html, app.js, styles.css, vendor/xterm.*, icons, etc.)
    (str(COCKPIT_DIR / "static"), "herdr_master/cockpit/static"),
    # Built-in persona prompt templates
    (str(COCKPIT_DIR / "personas"), "herdr_master/cockpit/personas"),
    # AgentChat host reader source synced to local/remote hosts
    (str(COCKPIT_DIR / "agent_chat_host.py"), "herdr_master/cockpit"),
]

# Bundle canonical skills matching pyproject.toml wheel force-include mappings.
_SKILL_FILES = (
    ("skills/aihead/SKILL.md", "herdr_master/_skills/aihead"),
    ("skills/aihead/harnesses/agy.md", "herdr_master/_skills/aihead/harnesses"),
    ("skills/aihead/harnesses/claude.md", "herdr_master/_skills/aihead/harnesses"),
    ("skills/aihead/harnesses/codex.md", "herdr_master/_skills/aihead/harnesses"),
    ("skills/aihead/harnesses/gemini.md", "herdr_master/_skills/aihead/harnesses"),
    ("skills/aihead/harnesses/hermes.md", "herdr_master/_skills/aihead/harnesses"),
    ("skills/aihead/harnesses/kilo.md", "herdr_master/_skills/aihead/harnesses"),
    ("skills/aihead/harnesses/opencode.md", "herdr_master/_skills/aihead/harnesses"),
    ("skills/aihead/harnesses/pi.md", "herdr_master/_skills/aihead/harnesses"),
    ("skills/council/SKILL.md", "herdr_master/_skills/council"),
    ("skills/council/backends/core.md", "herdr_master/_skills/council/backends"),
    ("skills/ergo/SKILL.md", "herdr_master/_skills/ergo"),
    ("skills/ergo/backends/core.md", "herdr_master/_skills/ergo/backends"),
    ("skills/expertcreator/SKILL.md", "herdr_master/_skills/expertcreator"),
    ("skills/crons/SKILL.md", "herdr_master/_skills/crons"),
    ("skills/orchestration/SKILL.md", "herdr_master/_skills/orchestration"),
    ("skills/orchestration/backends/core.md", "herdr_master/_skills/orchestration/backends"),
    ("skills/orchestration/harnesses/agy.md", "herdr_master/_skills/orchestration/harnesses"),
    ("scripts/herdr-ask.sh", "herdr_master/_scripts"),
)
for rel_src, dest_dir in _SKILL_FILES:
    src_path = REPO_ROOT / rel_src
    if src_path.is_file():
        datas.append((str(src_path), dest_dir))

hiddenimports = sorted(
    set(
        collect_submodules("herdr_master.cockpit")
        + [
            "herdr_master.cli.setup_catalog",
            "herdr_master.core.skill_resources",
            "herdr_master.herdr.core_client",
            "herdr_master.herdr.framed_client",
        ]
    )
)

a = Analysis(
    [str(SPEC_DIR / "aihead_cockpit_sidecar.py")],
    pathex=[str(SRC_DIR)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "matplotlib",
        "numpy",
        "scipy",
        "pytest",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="aihead-cockpit",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    # Keep console subsystem so stdout READY handshake works when invoked manually;
    # the Tauri host launches the sidecar with CREATE_NO_WINDOW on Windows.
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
