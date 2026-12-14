# Lightweight DGM-MAT runtime installation — 2026-12-14

## Purpose

Provide a clean source/runtime installation that can import the DGM-MAT API and runtime and serve the loopback health endpoint without installing the desktop/build toolchain.

## Supported baseline

- Python 3.12 (the repository's current runtime target).
- Install from the DGM-MAT repository root:

```powershell
py -3.12 -m pip install -r requirements/runtime.txt
```

The profile deliberately excludes PySide6, Playwright, pytest and PyInstaller. Those belong to desktop, browser-test and packaging/development profiles, not the minimum API runtime.

## Immutable satellite inputs

The three packages are public repositories and are installed from immutable Git commit IDs:

| Distribution | Repository | Commit |
|---|---|---|
| `dgm-contracts` | `AndreVazao/DGM-Contracts` | `4d65419e17195d046607cbf68539e7cd556e1da2` |
| `dgm-mat-agents` | `AndreVazao/DGM-MAT-Agents` | `50f98db5cf845b03280df7d978ae1129abe14419` |
| `dgm-mat-connectors` | `AndreVazao/DGM-MAT-Connectors` | `d339de22258e16d808b97360b47339c9b208f457` |

These revisions were already recorded as the frozen Windows runtime inputs in `FROZEN_EXTERNAL_RUNTIME_DEPENDENCIES_2026-11-04.md`. This profile reuses those reviewed revisions rather than tracking moving `main` branches.

The satellite repositories remain independent. DGM-MAT installs their Python distributions; it does not clone them into the workspace, copy their source into Core, or change their ownership boundaries.

## Network and offline behavior

The first installation needs access to public GitHub repositories and the Python package index. No token, private repository access, paid API, or secret is required. Once pip has installed the distributions into the Python environment, normal API/runtime imports use the local installed packages and do not fetch satellite source at startup.

For an offline installation, pre-populate a local wheelhouse/cache on a connected machine using the same pinned requirements and transfer that wheelhouse through the operator's approved process. This PR does not silently download, copy, or install software onto the operator's PC.

## Acceptance proof

`tests/installation/test_clean_lightweight_runtime_install.py` runs in a fresh GitHub Actions Python 3.12 environment after installing only `requirements/runtime.txt` plus pytest. It:
1. Confirms all three satellite packages resolve from the installed environment, not sibling checkouts or `DGM_*_PATH` fallbacks.
2. Imports `core.runtime.runtime` and `core.api.api_server`.
3. Collects all DGM-MAT `tests/contracts` tests successfully (17 tests across eight files, including agent and connector boundary tests).
4. Starts the real FastAPI app bound to `127.0.0.1` on an ephemeral local port.
5. Requires an actual HTTP 200 from `/health` with the expected service payload.
6. Disables optional USB and public-reference background workers for this bounded health probe; it does not claim that those optional workers or the full runtime mission system were E2E validated.

The CI job uses only read permission and public repositories. It does not configure credentials, alter permissions, or access the operator's PC.
