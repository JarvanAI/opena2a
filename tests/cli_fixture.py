"""Launch Python CLI fixtures through the native subprocess entry point."""

import os
from pathlib import Path
import sys


def python_cli(script: Path, *, directory: Path) -> str:
    if os.name != 'nt':
        return str(script)

    launcher = directory / (script.stem + '.cmd')
    launcher.write_text(
        f'@"{sys.executable}" -X utf8 "{script}" %*\n@exit /b %errorlevel%\n',
        encoding='utf-8',
    )
    return str(launcher)
