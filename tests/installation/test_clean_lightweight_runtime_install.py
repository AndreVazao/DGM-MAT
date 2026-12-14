from __future__ import annotations

import importlib
from importlib.util import find_spec
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def _installed_module_origin(module_name: str) -> Path:
    spec = find_spec(module_name)
    assert spec is not None, f"{module_name} is not installed"
    assert spec.origin, f"{module_name} has no concrete package origin"
    origin = Path(spec.origin).resolve()
    assert origin.is_relative_to(Path(sys.prefix).resolve()), (
        f"{module_name} resolved outside the clean environment: {origin}"
    )
    return origin


def test_clean_lightweight_install_imports_runtime_and_serves_loopback_health(tmp_path: Path):
    # Prove that all three satellite packages come from the installed environment,
    # not from a developer checkout or a DGM_*_PATH fallback.
    for variable in ("DGM_AGENTS_PATH", "DGM_CONNECTORS_PATH"):
        os.environ.pop(variable, None)

    for package in ("dgm_contracts", "dgm_mat_agents", "dgm_mat_connectors"):
        _installed_module_origin(package)
        importlib.import_module(package)

    importlib.import_module("core.runtime.runtime")
    importlib.import_module("core.api.api_server")

    # The runtime-agents composition boundary must use the installed
    # dgm_mat_agents package, not demand a sibling developer checkout.
    from core.agents.boundary import create_runtime_agents

    agents = create_runtime_agents()
    assert set(agents) == {"repo", "provider", "autonomy"}
    assert all(
        agent.__class__.__module__.startswith("dgm_mat_agents")
        for agent in agents.values()
    )

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(repo_root),
            "DGM_BASE_PATH": str(tmp_path),
            "DGM_STORAGE_PATH": str(tmp_path / "runtime"),
            "DGM_VAULT_PATH": str(tmp_path / "vault"),
            "DGM_VAULT_BOOTSTRAP_ENABLED": "0",
            "DGM_REPOSITORY_LEARNING_ENABLED": "0",
            "DGM_RENDEZVOUS_ENABLED": "0",
            "DGM_TEST_MODE": "1",
        }
    )
    env.pop("DGM_AGENTS_PATH", None)
    env.pop("DGM_CONNECTORS_PATH", None)
    (tmp_path / "runtime").mkdir()
    (tmp_path / "vault").mkdir()

    # Keep this acceptance probe offline and side-effect bounded: do not start
    # optional USB monitoring or the background public-reference verifier.
    server_code = (
        "import core.vault.github_reference_verifier as verifier; "
        "verifier.GitHubReferenceVerifierWorker.start = lambda self: None; "
        "import core.operator.usb_recovery as usb; "
        "usb.start_usb_recovery_monitor = lambda: None; "
        "from core.api.api_server import app; "
        "import uvicorn; "
        f"uvicorn.run(app, host='127.0.0.1', port={port}, log_level='error')"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", server_code],
        cwd=repo_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 25
        response_data = None
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output = process.stdout.read() if process.stdout else ""
                raise AssertionError(
                    f"API process exited with {process.returncode} before /health:\n{output}"
                )
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/health", timeout=1
                ) as response:
                    assert response.status == 200
                    response_data = json.loads(response.read().decode("utf-8"))
                    break
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                time.sleep(0.25)

        assert response_data is not None, f"/health did not return HTTP 200: {last_error}"
        assert response_data == {"status": "healthy", "service": "dgm-mat"}
    finally:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        if process.stdout:
            process.stdout.close()
