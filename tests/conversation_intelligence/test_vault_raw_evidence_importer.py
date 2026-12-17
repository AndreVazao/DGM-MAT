import json
import sqlite3

import pytest

from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter


def _write_source(path, *, conversation_id="conv-1", message_id="msg-1", text="original message"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema": "dgm-mat.vault-conversation.v1",
        "provider": "chatgpt",
        "conversation_id": conversation_id,
        "title": "DGM-MAT is merely source metadata",
        "messages": [{
            "message_id": message_id,
            "role": "assistant",
            "content": text,
            "sequence": 0,
            "timestamp": "2026-12-17T00:00:00Z",
        }],
    }, ensure_ascii=False), encoding="utf-8")


def test_raw_vault_import_preserves_message_and_never_promotes_classification(tmp_path):
    root = tmp_path / "vault"
    source = root / "projects" / "dgm-mat" / "conversations" / "source.json"
    _write_source(source, text="I propose a change; this remains original evidence.")
    importer = VaultRawEvidenceImporter(root)

    first = importer.import_project("DGM-MAT")
    second = importer.import_project("dgm-mat")
    result = importer.search(project_id="dgm-mat", query="propose change")

    assert first["messages_imported"] == 1
    assert first["promoted_to_intent_proposal_decision"] == 0
    assert first["verified_facts_created"] == 0
    assert second["messages_imported"] == 0
    assert second["sources_duplicate"] == 1
    item = result["items"][0]
    assert item["text"] == "I propose a change; this remains original evidence."
    assert item["author"] == "assistant"
    assert item["classification"] == "unclassified"
    assert item["verified_fact"] is False
    assert item["provenance"]["source_sha256"] == item["source_sha256"]
    assert item["provenance"]["archive_relpath"] == "projects/dgm-mat/conversations/source.json"


def test_project_id_is_mandatory_and_search_never_crosses_project_scope(tmp_path):
    root = tmp_path / "vault"
    _write_source(root / "providers" / "chrome-imports" / "source.json", text="project isolated alpha")
    importer = VaultRawEvidenceImporter(root)

    with pytest.raises(ValueError):
        importer.import_project("")
    importer.import_project("project/one")

    assert importer.search(project_id="project/one", query="isolated")["count"] == 1
    assert importer.search(project_id="project/two", query="isolated")["count"] == 0


def test_same_source_cannot_be_rebound_to_another_project(tmp_path):
    root = tmp_path / "vault"
    _write_source(root / "providers" / "chrome-imports" / "source.json")
    importer = VaultRawEvidenceImporter(root)
    importer.import_project("project/one")

    with pytest.raises(ValueError, match="another project"):
        importer.import_project("project/two")

    result = importer.search(project_id="project/one", query="original")
    assert result["count"] == 1
    assert importer.search(project_id="project/two", query="original")["count"] == 0


def test_malformed_source_aborts_entire_batch_without_partial_rows(tmp_path):
    root = tmp_path / "vault"
    _write_source(root / "providers" / "chrome-imports" / "a-valid.json")
    malformed = root / "providers" / "chrome-imports" / "z-malformed.json"
    malformed.write_text("{broken", encoding="utf-8")
    importer = VaultRawEvidenceImporter(root)

    with pytest.raises(ValueError, match="valid UTF-8 JSON"):
        importer.import_project("project/one")

    assert not importer.database_path.exists()


def test_import_caps_file_count_and_file_size_before_database_writes(tmp_path):
    root = tmp_path / "vault"
    oversized = root / "providers" / "chrome-imports" / "large.json"
    oversized.parent.mkdir(parents=True)
    oversized.write_bytes(b" " * (2 * 1024 * 1024 + 1))
    importer = VaultRawEvidenceImporter(root)

    with pytest.raises(ValueError, match="2 MiB"):
        importer.import_project("project/one")
    assert not importer.database_path.exists()


def test_search_is_read_only_and_legacy_unscoped_records_are_not_included(tmp_path):
    root = tmp_path / "vault"
    _write_source(root / "providers" / "chrome-imports" / "source.json")
    importer = VaultRawEvidenceImporter(root)
    importer.import_project("project/one")
    before = importer.database_path.read_bytes()

    result = importer.search(project_id="project/one", query="original")

    assert result["read_only"] is True
    assert importer.database_path.read_bytes() == before
    with sqlite3.connect(importer.database_path) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(raw_source_messages)")}
    assert "project_id" in columns


def test_identical_source_copies_in_multiple_vault_folders_are_collapsed(tmp_path):
    root = tmp_path / "vault"
    first = root / "providers" / "chrome-imports" / "source.json"
    second = root / "providers" / "browser-captures" / "chatgpt" / "source.json"
    _write_source(first, text="one immutable original")
    second.parent.mkdir(parents=True)
    second.write_bytes(first.read_bytes())
    importer = VaultRawEvidenceImporter(root)

    result = importer.import_project("project/one")

    assert result["sources_seen"] == 1
    assert result["sources_imported"] == 1
    assert result["messages_imported"] == 1


def test_repository_style_project_id_maps_to_safe_vault_folder_without_inference(tmp_path):
    root = tmp_path / "vault"
    source = root / "projects" / "owner-project" / "conversations" / "source.json"
    _write_source(source, text="explicit repository scope")
    importer = VaultRawEvidenceImporter(root)

    result = importer.import_project("Owner/Project")

    assert result["project_id"] == "owner/project"
    assert result["messages_imported"] == 1


def test_aggregate_message_count_is_checked_before_any_database_write(tmp_path, monkeypatch):
    from core.conversation_intelligence import vault_raw_evidence_importer as module

    root = tmp_path / "vault"
    folder = root / "providers" / "chrome-imports"
    _write_source(folder / "one.json", conversation_id="one")
    _write_source(folder / "two.json", conversation_id="two")
    monkeypatch.setattr(module, "_MAX_MESSAGES", 1)
    importer = VaultRawEvidenceImporter(root)

    with pytest.raises(ValueError, match="5000-message batch limit"):
        importer.import_project("project/one")

    assert not importer.database_path.exists()


def test_duplicate_conversation_entries_rejected_before_database_creation(tmp_path):
    root = tmp_path / "vault"
    source = root / "providers" / "chrome-imports" / "dup.json"
    source.parent.mkdir(parents=True)
    source.write_text(json.dumps({
        "schema": "dgm-mat.chrome-conversation-capture.v1", "provider": "chatgpt",
        "conversations": [
            {"conversation_id": "c1", "messages": [{"message_id": "m1", "author": "user", "content": "one"}]},
            {"conversation_id": "c1", "messages": [{"message_id": "m1", "author": "user", "content": "two"}]},
        ],
    }), encoding="utf-8")
    importer = VaultRawEvidenceImporter(root)
    with pytest.raises(ValueError, match="duplicate message ids"):
        importer.import_project("alpha")
    assert not importer.database_path.exists()


def test_explicit_assignment_to_other_project_is_never_contradicted(tmp_path):
    root = tmp_path / "vault"
    source = root / "providers" / "browser-captures" / "chatgpt" / "cap.json"
    source.parent.mkdir(parents=True)
    source.write_text(json.dumps({
        "schema": "dgm-mat.vault-conversation.v1", "provider": "chatgpt",
        "conversation_id": "c1",
        "project_assignment": {"project_id": "beta", "status": "explicit"},
        "messages": [{"message_id": "m1", "role": "user", "content": "beta evidence"}],
    }), encoding="utf-8")
    importer = VaultRawEvidenceImporter(root)
    with pytest.raises(ValueError, match="different project"):
        importer.import_project("alpha")
    assert not importer.database_path.exists()
    assert importer.import_project("beta")["messages_imported"] == 1


def test_runtime_symlink_cannot_redirect_evidence_store_outside_vault(tmp_path):
    root = tmp_path / "vault"
    _write_source(root / "projects" / "alpha" / "conversations" / "a.json")
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "runtime").symlink_to(outside, target_is_directory=True)
    importer = VaultRawEvidenceImporter(root)
    with pytest.raises(ValueError, match="symlink"):
        importer.import_project("alpha")
    assert not (outside / "raw_evidence.sqlite3").exists()


def test_non_regular_candidate_files_are_ignored(tmp_path):
    import os
    if not hasattr(os, "mkfifo"):
        pytest.skip("mkfifo unavailable")
    root = tmp_path / "vault"
    folder = root / "providers" / "chrome-imports"
    folder.mkdir(parents=True)
    os.mkfifo(folder / "pipe.json")
    _write_source(folder / "real.json", text="regular evidence")
    importer = VaultRawEvidenceImporter(root)
    assert importer.import_project("alpha")["messages_imported"] == 1


def test_oversized_timestamp_rejected_before_database_creation(tmp_path):
    root = tmp_path / "vault"
    source = root / "providers" / "chrome-imports" / "m.json"
    source.parent.mkdir(parents=True)
    source.write_text(json.dumps({
        "schema": "dgm-mat.chrome-conversation-capture.v1", "provider": "chatgpt",
        "conversations": [{"conversation_id": "c1", "messages": [
            {"message_id": "m1", "author": "user", "content": "hi", "timestamp": "T" * 1000}]}],
    }), encoding="utf-8")
    importer = VaultRawEvidenceImporter(root)
    with pytest.raises(ValueError, match="timestamp"):
        importer.import_project("alpha")
    assert not importer.database_path.exists()
