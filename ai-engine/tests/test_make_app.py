import shutil
import subprocess
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).parents[2] / "launcher"


@pytest.mark.parametrize("venvs, used", [([".venv"], ".venv"), (["venv", ".venv"], "venv")])
def test_app_builds_and_launches_with_the_venv_that_exists(tmp_path, venvs, used):
    (tmp_path / "launcher").mkdir()
    script = shutil.copy(LAUNCHER / "make_app.sh", tmp_path / "launcher")
    for venv in venvs:
        python = tmp_path / "ai-engine" / venv / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\necho "{venv}: $*"\n')
        python.chmod(0o755)

    build = subprocess.run(["bash", script], capture_output=True, text=True, timeout=12)
    assert build.returncode == 0 and f"{used}: -m pip install rumps" in build.stdout
    app = tmp_path / "AI GM.app" / "Contents" / "MacOS" / "AI GM"
    launched = subprocess.run([str(app)], capture_output=True, text=True, timeout=12)
    assert launched.stdout.startswith(f"{used}: ") and launched.stdout.strip().endswith("launcher/app.py")
