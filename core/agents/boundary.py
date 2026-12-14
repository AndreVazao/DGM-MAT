"""Public Core -> DGM-MAT-Agents composition boundary."""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path


def _agents_src() -> Path:
    configured = os.getenv("DGM_AGENTS_PATH")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[3] / "DGM-MAT-Agents" / "src"


def _ensure_agents_importable() -> None:
    # PyInstaller bundles the standalone package as importable modules. Do not
    # look for the developer checkout beside the frozen executable: that path
    # does not exist on clean user machines and PyInstaller extracts to _MEIPASS.
    if getattr(sys, "frozen", False):
        try:
            import dgm_mat_agents  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "The frozen DGM-MAT build does not contain DGM-MAT-Agents."
            ) from exc
        return

    # A clean lightweight install provides the package in the environment;
    # only fall back to a configured or sibling developer checkout when the
    # installed package is absent, mirroring core.agents._compat and
    # core.connectors.boundary.
    try:
        importlib.import_module("dgm_mat_agents")
        return
    except ModuleNotFoundError:
        pass

    configured = os.environ.get("DGM_AGENTS_PATH")
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured).expanduser().resolve())
    candidates.append(Path(__file__).resolve().parents[3] / "DGM-MAT-Agents" / "src")

    for candidate in candidates:
        if candidate.exists():
            value = str(candidate)
            if value not in sys.path:
                sys.path.insert(0, value)
            try:
                importlib.import_module("dgm_mat_agents")
                return
            except ModuleNotFoundError:
                continue

    raise ModuleNotFoundError(
        "dgm_mat_agents is unavailable; configure DGM_AGENTS_PATH or install DGM-MAT-Agents."
    )


def create_runtime_agents():
    _ensure_agents_importable()
    from dgm_mat_agents import AutonomyAgent, ProviderAgent, RepoAgent
    from core.agents.service_adapters import (
        CoreLoggerAdapter,
        CoreProviderServiceAdapter,
        CoreTaskServiceAdapter,
    )

    logger = CoreLoggerAdapter()
    return {
        "repo": RepoAgent("repo-agent", logger=logger),
        "provider": ProviderAgent(
            "provider-agent",
            logger=logger,
            provider_service=CoreProviderServiceAdapter(),
        ),
        "autonomy": AutonomyAgent(
            "autonomy-agent",
            logger=logger,
            task_service=CoreTaskServiceAdapter(),
        ),
    }
