import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest


def test_probe_rejects_listener_but_accepts_time_wait():
    from main import _probe_admin_port

    with socket.socket() as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        address = server.getsockname()
        server.listen()
        with pytest.raises(OSError):
            _probe_admin_port(*address)
        with socket.create_connection(address) as client:
            server.accept()[0].close()
            assert client.recv(1) == b""
    _probe_admin_port(*address)


@pytest.mark.skipif(not shutil.which("lsof"), reason="engine.sh requires lsof")
def test_launcher_pipe_restart_and_early_exit(tmp_path):
    script = shutil.copy(Path(__file__).parents[2] / "engine.sh", tmp_path)
    engine = tmp_path / "ai-engine"
    engine.mkdir()
    (engine / "playwright.py").touch()
    stub = engine / "main.py"
    stub.write_text("""
from http.server import HTTPServer, SimpleHTTPRequestHandler
import os
HTTPServer(("127.0.0.1", int(os.environ["ADMIN_PORT"])), SimpleHTTPRequestHandler).serve_forever()
""")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port != 18080

    def launch(command):
        return subprocess.run(["bash", script, command], capture_output=True, text=True, cwd=engine,
                              env=dict(os.environ, ADMIN_PORT=str(port), PYTHON=sys.executable),
                              timeout=12)

    try:
        assert "engine: running" in launch("start").stdout
        assert "engine: stopped" in launch("restart").stdout
    finally:
        launch("stop")
    stub.write_text("raise SystemExit(7)")
    result = launch("start")
    assert result.returncode == 4 and "status 7" in result.stderr


@pytest.mark.skipif(not shutil.which("lsof"), reason="engine.sh requires lsof")
def test_launcher_finds_the_venv_run_sh_creates_and_checks_it_before_stopping(tmp_path):
    script = shutil.copy(Path(__file__).parents[2] / "engine.sh", tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "PYTHON"}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        env["ADMIN_PORT"] = str(sock.getsockname()[1])

    def restart():
        return subprocess.run(["bash", script, "restart"], capture_output=True, text=True, env=env, timeout=12)

    def fake_python(venv):
        path = tmp_path / "ai-engine" / venv / "bin" / "python"
        path.parent.mkdir(parents=True)
        path.write_text("#!/bin/sh\nexit 1\n")  # runs, but cannot import playwright
        path.chmod(0o755)

    result = restart()
    assert result.returncode == 3 and "run ./run.sh first" in result.stderr
    assert "engine: not running" not in result.stdout  # never reached the stop step
    fake_python(".venv")
    assert "ai-engine/.venv/bin/python has no playwright" in restart().stderr
    fake_python("venv")
    assert "ai-engine/venv/bin/python has no playwright" in restart().stderr
