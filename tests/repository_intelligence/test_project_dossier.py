from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from core.repository_intelligence.project_dossier import ProjectDossierError, build_project_dossier
from core.repository_intelligence.static_audit import audit_project
from core.vault.catalog import VaultCatalog


def _vault(tmp_path: Path):
    root = tmp_path / "vault"
    vault = VaultCatalog(vault_root=root)
    repo = tmp_path / "sample-repo"
    repo.mkdir()
    (repo / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    vault.register_project("sample", "Sample Project", repo, aliases=["Sample"])
    return vault, repo


def test_project_dossier_returns_only_bounded_metadata_not_transcript_body(tmp_path: Path):
    vault, repo = _vault(tmp_path)
    vault.archive_conversation(
        provider="chatgpt",
        conversation_id="conversation-1",
        title="Project planning",
        messages=[{"id": "message-1", "role": "user", "content": "private transcript body"}],
        content="private transcript body",
        completeness="complete",
        project_id="sample",
        assignment_evidence=["operator_mapping"],
    )

    dossier = build_project_dossier(vault=vault, project_id="sample")

    assert dossier["schema"] == "dgm-mat.project-dossier.v1"
    assert dossier["project"]["project_id"] == "sample"
    assert dossier["coverage"]["vault_conversations_total"] == 1
    assert dossier["coverage"]["by_provider"] == {"chatgpt": 1}
    assert dossier["conversations"][0]["evidence_ref"] == "chatgpt:conversation-1"
    assert dossier["conversations"][0]["assignment_status"]
    assert "private transcript body" not in str(dossier)
    assert dossier["status"]["operator_decisions"] == "not_inferred_from_conversation_text"
    assert dossier["read_only"] is True


def test_project_dossier_includes_latest_snapshot_and_static_audit(tmp_path: Path):
    vault, repo = _vault(tmp_path)
    snapshot = vault.snapshot_repository("sample", repo)
    audit = audit_project(vault=vault, project_id="sample")

    dossier = build_project_dossier(vault=vault, project_id="sample")

    assert dossier["repository"]["snapshots"][0]["snapshot_id"] == snapshot["snapshot_id"]
    assert dossier["repository"]["snapshots"][0]["tree_fingerprint"] == snapshot["fingerprint"]
    assert dossier["static_audit"]["audit_fingerprint"] == audit["audit_fingerprint"]
    assert dossier["static_audit"]["summary"]["python_files"] == 1
    assert dossier["status"]["classification"] == "evidence_partial"


def test_project_dossier_rejects_unknown_project_and_unbounded_limits(tmp_path: Path):
    vault, _ = _vault(tmp_path)
    with pytest.raises(ProjectDossierError, match="Unknown Vault project"):
        build_project_dossier(vault=vault, project_id="missing")
    with pytest.raises(ProjectDossierError, match="bounds"):
        build_project_dossier(vault=vault, project_id="sample", conversation_limit=10000)


def test_project_dossier_reports_unknown_provider_completeness_instead_of_claiming_full_coverage(tmp_path: Path):
    vault, _ = _vault(tmp_path)
    dossier = build_project_dossier(vault=vault, project_id="sample")
    assert dossier["coverage"]["provider_archive_completeness"] == "unknown"
    assert dossier["coverage"]["vault_conversations_total"] == 0
    assert dossier["status"]["classification"] == "no_evidence"


def test_project_dossier_api_uses_configured_vault_and_returns_read_only_projection(tmp_path: Path, monkeypatch):
    from core.api import repository_learning_api

    vault, repo = _vault(tmp_path)
    monkeypatch.setattr(VaultCatalog, "default_root", staticmethod(lambda: vault.root))
    monkeypatch.setattr(
        repository_learning_api.repository_learning_service,
        "list_repositories",
        lambda limit: [{
            "path": str(repo),
            "name": "sample-repo",
            "branch": "main",
            "head_sha": "e" * 40,
            "dirty": False,
            "scan_status": "complete",
            "scan_error": None,
            "last_seen_at": "2026-11-13T08:00:00+00:00",
            "scan_count": 1,
            "tree_path": None,
            "tree_sha256": None,
            "tree_entries": None,
            "tree_truncated": False,
            "tree_generated_at": None,
            "tree_error": None,
        }],
    )
    result = repository_learning_api.project_dossier(
        project_id="sample",
        query=None,
        conversation_limit=100,
        snapshot_limit=20,
        finding_limit=50,
    )
    assert result["schema"] == "dgm-mat.project-dossier.v1"
    assert result["read_only"] is True
    assert result["limitations"]
    assert result["repository"]["local_inventory"]["match_status"] == "exact_path_match"
    assert result["repository"]["local_inventory"]["repositories"][0]["head_sha"] == "e" * 40


def test_project_dossier_links_github_references_and_code_candidates_to_source_conversations(tmp_path: Path):
    vault, _ = _vault(tmp_path)
    vault.archive_conversation(
        provider="chatgpt",
        conversation_id="conversation-with-repo",
        title="Repository implementation",
        messages=[{
            "id": "message-42",
            "role": "assistant",
            "content": "Repository: https://github.com/example-org/example-project",
        }],
        content="Repository implementation details",
        completeness="complete",
        project_id="sample",
        artifacts=[{
            "artifact_id": "artifact-1",
            "language": "python",
            "code": "print('candidate')",
            "fingerprint": "candidate-fingerprint",
        }],
    )

    dossier = build_project_dossier(vault=vault, project_id="sample")

    refs = dossier["repository"]["conversation_linked_references"]
    assert len(refs) == 1
    assert refs[0]["url"] == "https://github.com/example-org/example-project"
    assert refs[0]["verification_status"] == "pending_verification"
    assert refs[0]["source"]["message_id"] == "message-42"

    artifacts = dossier["repository"]["conversation_linked_code_candidates"]
    assert len(artifacts) == 1
    assert artifacts[0]["artifact_id"] == "artifact-1"
    assert artifacts[0]["verification_status"] == "candidate_not_repository_verified"


def test_project_dossier_links_local_git_metadata_only_by_exact_repository_path(tmp_path: Path):
    vault, repo = _vault(tmp_path)
    inventory = [
        {
            "path": str(repo),
            "name": "sample-repo",
            "branch": "feature/recovery",
            "head_sha": "a" * 40,
            "dirty": True,
            "scan_status": "complete",
            "scan_error": None,
            "last_seen_at": "2026-11-13T08:00:00+00:00",
            "scan_count": 4,
            "tree_path": "/vault/trees/sample.tree.txt",
            "tree_sha256": "b" * 64,
            "tree_entries": 12,
            "tree_truncated": False,
            "tree_generated_at": "2026-11-13T08:00:00+00:00",
            "tree_error": None,
        },
        {
            "path": str(tmp_path / "another" / "sample-repo"),
            "name": "sample-repo",
            "branch": "wrong-match",
            "head_sha": "c" * 40,
            "dirty": False,
            "scan_status": "complete",
        },
    ]

    dossier = build_project_dossier(
        vault=vault,
        project_id="sample",
        repository_inventory=inventory,
    )

    local = dossier["repository"]["local_inventory"]
    assert local["match_status"] == "exact_path_match"
    assert len(local["repositories"]) == 1
    assert local["repositories"][0]["branch"] == "feature/recovery"
    assert local["repositories"][0]["head_sha"] == "a" * 40
    assert local["repositories"][0]["working_tree_dirty"] is True
    assert "not a live Git probe" in local["note"]


def test_project_dossier_does_not_infer_local_repository_from_similar_name(tmp_path: Path):
    vault, _repo = _vault(tmp_path)
    dossier = build_project_dossier(
        vault=vault,
        project_id="sample",
        repository_inventory=[{
            "path": str(tmp_path / "different" / "sample"),
            "name": "sample-repo",
            "branch": "main",
            "head_sha": "d" * 40,
            "dirty": False,
            "scan_status": "complete",
        }],
    )
    local = dossier["repository"]["local_inventory"]
    assert local["match_status"] == "no_exact_path_match"
    assert local["repositories"] == []


def test_natural_language_project_resolver_requires_whole_alias_matches(tmp_path: Path):
    from core.api.repository_learning_api import _resolve_project_query

    vault, _ = _vault(tmp_path)
    result = _resolve_project_query("Please show SAMPLE project status", vault.list_projects())
    assert result["status"] == "resolved"
    assert result["project"]["project_id"] == "sample"
    assert _resolve_project_query("samples are useful", vault.list_projects())["status"] == "not_found"


def test_natural_language_project_resolver_reports_multiple_projects_as_ambiguous(tmp_path: Path):
    from core.api.repository_learning_api import _resolve_project_query

    vault, _ = _vault(tmp_path)
    other_repo = tmp_path / "other-repo"
    other_repo.mkdir()
    vault.register_project("other", "Other Project", other_repo, aliases=["Other"])
    result = _resolve_project_query(
        "Compare Sample Project with Other",
        vault.list_projects(),
    )
    assert result["status"] == "ambiguous"
    assert {item["project_id"] for item in result["candidates"]} == {"sample", "other"}


def test_natural_language_dossier_api_returns_dossier_for_unique_project_alias(tmp_path: Path, monkeypatch):
    from core.api import repository_learning_api

    vault, _ = _vault(tmp_path)
    monkeypatch.setattr(VaultCatalog, "default_root", staticmethod(lambda: vault.root))
    monkeypatch.setattr(repository_learning_api.repository_learning_service, "list_repositories", lambda limit: [])
    result = repository_learning_api.project_dossier(
        project_id=None,
        query="What is the status of Sample Project?",
        conversation_limit=100,
        snapshot_limit=20,
        finding_limit=50,
    )
    assert result["resolution"]["status"] == "resolved"
    assert result["project"]["project_id"] == "sample"


def test_natural_language_dossier_api_returns_ambiguity_without_guessing(tmp_path: Path, monkeypatch):
    from core.api import repository_learning_api

    vault, _ = _vault(tmp_path)
    other_repo = tmp_path / "other-repo"
    other_repo.mkdir()
    vault.register_project("other", "Other Project", other_repo, aliases=["Other"])
    monkeypatch.setattr(VaultCatalog, "default_root", staticmethod(lambda: vault.root))
    result = repository_learning_api.project_dossier(
        project_id=None,
        query="Compare Sample Project with Other",
        conversation_limit=100,
        snapshot_limit=20,
        finding_limit=50,
    )
    assert result["status"] == "ambiguous"
    assert len(result["candidates"]) == 2


def test_project_dossier_api_requires_exactly_one_project_selector(tmp_path: Path, monkeypatch):
    from core.api import repository_learning_api

    vault, _ = _vault(tmp_path)
    monkeypatch.setattr(VaultCatalog, "default_root", staticmethod(lambda: vault.root))
    with pytest.raises(HTTPException) as exc:
        repository_learning_api.project_dossier(
            project_id=None,
            query=None,
            conversation_limit=100,
            snapshot_limit=20,
            finding_limit=50,
        )
    assert exc.value.status_code == 400



def test_project_dossier_exposes_per_source_evidence_timestamps_without_claiming_currentness(
    tmp_path: Path, monkeypatch
):
    from core.repository_intelligence import project_dossier as dossier_module

    vault, repo = _vault(tmp_path)
    vault.archive_conversation(
        provider="chatgpt",
        conversation_id="freshness-conversation",
        title="Freshness evidence",
        messages=[{"id": "m1", "role": "user", "content": "private"}],
        content="private",
        completeness="partial",
        project_id="sample",
    )
    snapshot = vault.snapshot_repository("sample", repo)
    audit = audit_project(vault=vault, project_id="sample")

    monkeypatch.setattr(
        dossier_module,
        "fetch_github_live_evidence",
        lambda origin, sha=None: {
            "status": "available",
            "observed_at": "2026-11-16T10:00:00+00:00",
            "commit_checks": {"commit_sha": sha},
        },
    )
    inventory = [{
        "path": str(repo),
        "name": "sample-repo",
        "origin": "https://github.com/example/sample-repo",
        "branch": "main",
        "head_sha": "a" * 40,
        "dirty": False,
        "scan_status": "complete",
        "last_seen_at": "2026-11-16T09:55:00+00:00",
        "tree_generated_at": "2026-11-16T09:54:00+00:00",
    }]

    dossier = build_project_dossier(
        vault=vault,
        project_id="sample",
        repository_inventory=inventory,
    )

    generated_at = dossier["generated_at"]
    assert datetime.fromisoformat(generated_at).tzinfo is not None
    freshness = dossier["evidence_freshness"]
    assert freshness["dossier_generated_at"] == generated_at
    assert freshness["latest_conversation_capture_at"] == dossier["status"]["latest_conversation_capture_at"]
    assert freshness["latest_vault_snapshot_at"] == dossier["repository"]["latest_snapshot_at"]
    assert freshness["latest_vault_snapshot_at"] is not None
    assert freshness["latest_static_audit_at"] == audit["generated_at"]
    assert freshness["repositories"] == [{
        "path": str(repo),
        "inventory_last_seen_at": "2026-11-16T09:55:00+00:00",
        "inventory_scan_status": "complete",
        "tree_generated_at": "2026-11-16T09:54:00+00:00",
        "github_observed_at": "2026-11-16T10:00:00+00:00",
        "github_status": "available",
        "github_commit_sha": "a" * 40,
    }]
    assert "No age threshold" in freshness["policy"]
    assert "current" in freshness["policy"]

def test_project_dossier_exposes_bounded_metadata_only_source_catalog_from_vault_snapshot(tmp_path: Path):
    vault, repo = _vault(tmp_path)
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_sample.py").write_text("def test_sample():\n    assert True\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='sample'\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=must-not-appear\n", encoding="utf-8")
    snapshot = vault.snapshot_repository("sample", repo)

    dossier = build_project_dossier(vault=vault, project_id="sample")
    catalog = dossier["repository"]["source_catalog"]
    by_path = {item["path"]: item for item in catalog["entries"]}

    assert catalog["status"] == "available"
    assert catalog["snapshot_id"] == snapshot["snapshot_id"]
    assert catalog["tree_fingerprint"] == snapshot["fingerprint"]
    assert by_path["main.py"]["role"] == "source"
    assert by_path["tests/test_sample.py"]["role"] == "test"
    assert by_path["pyproject.toml"]["role"] == "manifest"
    assert by_path["main.py"]["snapshot_sha256"]
    assert ".env" not in by_path
    assert "SECRET=must-not-appear" not in str(catalog)
    assert catalog["returned"] == len(catalog["entries"])
    assert catalog["truncated"] is False

def test_project_dossier_source_catalog_excludes_common_secret_paths_and_names(tmp_path: Path):
    vault, repo = _vault(tmp_path)
    (repo / "secret.py").write_text("SECRET = 'do-not-return'\n", encoding="utf-8")
    (repo / "credentials-prod.py").write_text("CREDENTIAL = 'do-not-return'\n", encoding="utf-8")
    (repo / "token.json").write_text('{"token": "do-not-return"}\n', encoding="utf-8")
    (repo / "service-account.json").write_text('{"private_key": "do-not-return"}\n', encoding="utf-8")
    private_dir = repo / "private"
    private_dir.mkdir()
    (private_dir / "loader.py").write_text("PRIVATE = True\n", encoding="utf-8")
    aws_dir = repo / ".aws"
    aws_dir.mkdir()
    (aws_dir / "loader.py").write_text("AWS_PRIVATE = True\n", encoding="utf-8")
    (repo / "tokenizer.py").write_text("def tokenize(value): return value\n", encoding="utf-8")
    (repo / "my_secret.py").write_text("SECRET = 123\n", encoding="utf-8")
    (repo / "token_prod.py").write_text("TOKEN = 123\n", encoding="utf-8")
    (repo / "api_key.py").write_text("API_KEY = 123\n", encoding="utf-8")
    vault.snapshot_repository("sample", repo)

    dossier = build_project_dossier(vault=vault, project_id="sample")
    paths = {item["path"] for item in dossier["repository"]["source_catalog"]["entries"]}

    assert "secret.py" not in paths
    assert "credentials-prod.py" not in paths
    assert "my_secret.py" not in paths
    assert "token_prod.py" not in paths
    assert "api_key.py" not in paths
    assert "token.json" not in paths
    assert "service-account.json" not in paths
    assert "private/loader.py" not in paths
    assert ".aws/loader.py" not in paths
    assert "tokenizer.py" in paths

def test_project_dossier_source_catalog_rejects_noncanonical_snapshot_paths(tmp_path: Path):
    vault, repo = _vault(tmp_path)
    nested = repo / "nested"
    nested.mkdir()
    (nested / "main.py").write_text("def main(): return 1\n", encoding="utf-8")
    snapshot = vault.snapshot_repository("sample", repo)
    snapshot_path = Path(snapshot["snapshot_path"])
    payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    payload["entries"].extend([
        {"path": r"..\outside.py", "kind": "file", "language": "Python", "size": 1, "sha256": "a" * 64},
        {"path": r"nested\main.py", "kind": "file", "language": "Python", "size": 1, "sha256": "b" * 64},
        {"path": r"C:\workspace\main.py", "kind": "file", "language": "Python", "size": 1, "sha256": "c" * 64},
    ])
    snapshot_path.write_text(json.dumps(payload), encoding="utf-8")

    dossier = build_project_dossier(vault=vault, project_id="sample")
    paths = [item["path"] for item in dossier["repository"]["source_catalog"]["entries"]]

    assert "main.py" in paths
    assert r"..\outside.py" not in paths
    assert r"nested\main.py" not in paths
    assert r"C:\workspace\main.py" not in paths
    assert "../outside.py" not in paths
    assert paths.count("nested/main.py") == 1
    assert "C:/workspace/main.py" not in paths


@pytest.mark.parametrize("invalid_payload", ["[]", "null"])
def test_project_dossier_source_catalog_returns_unavailable_for_non_object_snapshot(
    tmp_path: Path, invalid_payload: str
):
    vault, repo = _vault(tmp_path)
    snapshot = vault.snapshot_repository("sample", repo)
    Path(snapshot["snapshot_path"]).write_text(invalid_payload, encoding="utf-8")

    dossier = build_project_dossier(vault=vault, project_id="sample")
    catalog = dossier["repository"]["source_catalog"]

    assert catalog["status"] == "unavailable"
    assert catalog["entries"] == []
    assert catalog["returned"] == 0



@pytest.mark.parametrize("invalid_entries", ["{}", "not-a-list"])
def test_project_dossier_source_catalog_returns_unavailable_for_non_list_entries(
    tmp_path: Path, invalid_entries: str
):
    vault, repo = _vault(tmp_path)
    snapshot = vault.snapshot_repository("sample", repo)
    snapshot_path = Path(snapshot["snapshot_path"])
    payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    payload["entries"] = json.loads(invalid_entries) if invalid_entries == "{}" else invalid_entries
    snapshot_path.write_text(json.dumps(payload), encoding="utf-8")

    dossier = build_project_dossier(vault=vault, project_id="sample")
    catalog = dossier["repository"]["source_catalog"]

    assert catalog["status"] == "unavailable"
    assert catalog["entries"] == []
    assert catalog["returned"] == 0
