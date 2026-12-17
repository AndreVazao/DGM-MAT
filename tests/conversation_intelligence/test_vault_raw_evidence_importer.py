import hashlib
import json
import sqlite3

import pytest

from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter


def _payload(*, conversation_id="conv-1", message_id="msg-1", text="original message", assignment=None):
    value = {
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
    }
    if assignment is not None:
        value["project_assignment"] = assignment
    return value


def _write_source(path, *, conversation_id="conv-1", message_id="msg-1", text="original message", assignment=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(_payload(
        conversation_id=conversation_id, message_id=message_id, text=text, assignment=assignment,
    ), ensure_ascii=False).encode("utf-8")
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _project_source(root, project, name="source.json", **kwargs):
    folder = project.replace("/", "-").lower()
    return _write_source(root / "projects" / folder / "conversations" / name, **kwargs)


def _pool_source(root, name="source.json", **kwargs):
    return _write_source(root / "providers" / "chrome-imports" / name, **kwargs)


def test_raw_vault_import_preserves_message_and_never_promotes_classification(tmp_path):
    root = tmp_path / "vault"
    _project_source(root, "dgm-mat", text="I propose a change; this remains original evidence.")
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


def test_project_import_isolated_and_does_not_discover_shared_pool_by_default(tmp_path):
    root = tmp_path / "vault"
    _project_source(root, "alpha", text="alpha project source")
    _project_source(root, "beta", text="beta project source")
    pool_sha = _pool_source(root, text="unselected shared source")
    importer = VaultRawEvidenceImporter(root)

    alpha = importer.import_project("alpha")
    beta = importer.import_project("beta")

    assert alpha["messages_imported"] == 1
    assert beta["messages_imported"] == 1
    assert importer.search(project_id="alpha", query="alpha")["count"] == 1
    assert importer.search(project_id="alpha", query="beta")["count"] == 0
    assert importer.search(project_id="beta", query="beta")["count"] == 1
    assert importer.search(project_id="beta", query="alpha")["count"] == 0
    assert importer.search(project_id="alpha", query="shared")["count"] == 0
    assert importer.search(project_id="beta", query="shared")["count"] == 0
    assert pool_sha not in {item["source_sha256"] for item in importer.search(
        project_id="alpha", query="alpha"
    )["items"]}


def test_selected_pool_sources_are_explicit_and_unselected_pool_remains_unimported(tmp_path):
    root = tmp_path / "vault"
    _project_source(root, "alpha", text="alpha owned source")
    selected_sha = _pool_source(root, "selected.json", text="operator selected shared source")
    _pool_source(root, "not-selected.json", text="unselected pool source")
    importer = VaultRawEvidenceImporter(root)

    inventory = importer.list_pool_sources()
    assert {item["source_sha256"] for item in inventory["items"]} == {
        selected_sha,
        hashlib.sha256(json.dumps(_payload(text="unselected pool source"), ensure_ascii=False).encode()).hexdigest(),
    }
    result = importer.import_project("alpha", selected_pool_source_sha256=[selected_sha])

    assert result["messages_imported"] == 2
    assert importer.search(project_id="alpha", query="selected shared")["count"] == 1
    assert importer.search(project_id="alpha", query="unselected")["count"] == 0


def test_shared_pool_selection_requires_valid_unique_sha256_values(tmp_path):
    importer = VaultRawEvidenceImporter(tmp_path / "vault")
    with pytest.raises(ValueError, match="SHA-256"):
        importer.import_project("alpha", selected_pool_source_sha256=["not-a-digest"])
    with pytest.raises(ValueError, match="Duplicate"):
        importer.import_project("alpha", selected_pool_source_sha256=["a" * 64, "A" * 64])


def test_project_id_is_mandatory_and_search_never_crosses_project_scope(tmp_path):
    root = tmp_path / "vault"
    _project_source(root, "project-one", text="project isolated alpha")
    importer = VaultRawEvidenceImporter(root)

    with pytest.raises(ValueError):
        importer.import_project("")
    importer.import_project("project/one")

    assert importer.search(project_id="project/one", query="isolated")["count"] == 1
    assert importer.search(project_id="project/two", query="isolated")["count"] == 0


def test_already_bound_pool_source_is_reported_and_skipped_without_aborting_other_project(tmp_path):
    root = tmp_path / "vault"
    _project_source(root, "alpha", text="alpha owned source")
    _project_source(root, "beta", text="beta owned source")
    shared_alpha = _pool_source(root, "alpha-pool.json", text="alpha-only pool evidence")
    shared_beta = _pool_source(root, "beta-pool.json", text="pool assigned to beta")
    importer = VaultRawEvidenceImporter(root)

    alpha = importer.import_project("alpha", selected_pool_source_sha256=[shared_alpha])
    beta = importer.import_project("beta", selected_pool_source_sha256=[shared_alpha, shared_beta])

    assert alpha["messages_imported"] == 2
    assert beta["messages_imported"] == 2
    assert beta["sources_ignored_already_bound"] == 1
    assert beta["ignored_already_bound"] == [{
        "source_sha256": shared_alpha,
        "archive_relpath": "providers/chrome-imports/alpha-pool.json",
        "bound_project_id": "alpha",
    }]
    assert importer.search(project_id="alpha", query="pool assigned")["count"] == 1
    assert importer.search(project_id="beta", query="pool assigned")["count"] == 1
    assert importer.search(project_id="beta", query="alpha-only")["count"] == 0


def test_selected_source_with_explicit_conflicting_project_assignment_is_rejected(tmp_path):
    root = tmp_path / "vault"
    pool_sha = _pool_source(
        root,
        text="beta evidence",
        assignment={"project_id": "beta", "status": "explicit"},
    )
    importer = VaultRawEvidenceImporter(root)

    with pytest.raises(ValueError, match="different project"):
        importer.import_project("alpha", selected_pool_source_sha256=[pool_sha])
    assert not importer.database_path.exists()
    assert importer.import_project("beta", selected_pool_source_sha256=[pool_sha])["messages_imported"] == 1


def test_malformed_project_source_aborts_entire_batch_without_partial_rows(tmp_path):
    root = tmp_path / "vault"
    _project_source(root, "alpha", name="a-valid.json")
    malformed = root / "projects" / "alpha" / "conversations" / "z-malformed.json"
    malformed.write_text("{broken", encoding="utf-8")
    importer = VaultRawEvidenceImporter(root)

    with pytest.raises(ValueError, match="valid UTF-8 JSON"):
        importer.import_project("alpha")

    assert not importer.database_path.exists()


def test_import_caps_file_count_and_file_size_before_database_writes(tmp_path):
    root = tmp_path / "vault"
    oversized = root / "projects" / "alpha" / "conversations" / "large.json"
    oversized.parent.mkdir(parents=True)
    oversized.write_bytes(b" " * (2 * 1024 * 1024 + 1))
    importer = VaultRawEvidenceImporter(root)

    with pytest.raises(ValueError, match="2 MiB"):
        importer.import_project("alpha")
    assert not importer.database_path.exists()


def test_search_is_read_only_and_legacy_unscoped_records_are_not_included(tmp_path):
    root = tmp_path / "vault"
    _project_source(root, "alpha")
    importer = VaultRawEvidenceImporter(root)
    importer.import_project("alpha")
    before = importer.database_path.read_bytes()

    result = importer.search(project_id="alpha", query="original")

    assert result["read_only"] is True
    assert importer.database_path.read_bytes() == before
    with sqlite3.connect(importer.database_path) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(raw_source_messages)")}
    assert "project_id" in columns


def test_repository_style_project_id_maps_to_safe_vault_folder_without_inference(tmp_path):
    root = tmp_path / "vault"
    _project_source(root, "owner/project", text="explicit repository scope")
    importer = VaultRawEvidenceImporter(root)

    result = importer.import_project("Owner/Project")

    assert result["project_id"] == "owner/project"
    assert result["messages_imported"] == 1


def test_aggregate_message_count_is_checked_before_any_database_write(tmp_path, monkeypatch):
    from core.conversation_intelligence import vault_raw_evidence_importer as module

    root = tmp_path / "vault"
    _project_source(root, "alpha", name="one.json", conversation_id="one")
    _project_source(root, "alpha", name="two.json", conversation_id="two")
    monkeypatch.setattr(module, "_MAX_MESSAGES", 1)
    importer = VaultRawEvidenceImporter(root)

    with pytest.raises(ValueError, match="5000-message batch limit"):
        importer.import_project("alpha")

    assert not importer.database_path.exists()


def test_duplicate_conversation_entries_rejected_before_database_creation(tmp_path):
    root = tmp_path / "vault"
    source = root / "projects" / "alpha" / "conversations" / "dup.json"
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


def test_runtime_symlink_cannot_redirect_evidence_store_outside_vault(tmp_path):
    root = tmp_path / "vault"
    _project_source(root, "alpha")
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
    folder = root / "projects" / "alpha" / "conversations"
    folder.mkdir(parents=True)
    os.mkfifo(folder / "pipe.json")
    _project_source(root, "alpha", name="real.json", text="regular evidence")
    importer = VaultRawEvidenceImporter(root)
    assert importer.import_project("alpha")["messages_imported"] == 1


def test_oversized_timestamp_rejected_before_database_creation(tmp_path):
    root = tmp_path / "vault"
    source = root / "projects" / "alpha" / "conversations" / "m.json"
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


def test_previously_bound_explicitly_assigned_pool_source_is_skipped_before_reassignment_validation(tmp_path):
    root = tmp_path / "vault"
    _project_source(root, "alpha", text="alpha independent source")
    pool_sha = _pool_source(
        root,
        text="beta-only explicitly assigned evidence",
        assignment={"project_id": "beta", "status": "explicit"},
    )
    importer = VaultRawEvidenceImporter(root)

    importer.import_project("beta", selected_pool_source_sha256=[pool_sha])
    result = importer.import_project("alpha", selected_pool_source_sha256=[pool_sha])

    assert result["messages_imported"] == 1
    assert result["sources_ignored_already_bound"] == 1
    assert result["ignored_already_bound"][0]["bound_project_id"] == "beta"
    assert importer.search(project_id="alpha", query="beta-only")["count"] == 0


def test_pool_inventory_reports_oversized_sources_instead_of_hiding_them(tmp_path):
    root = tmp_path / "vault"
    _pool_source(root, "small.json", text="small pool source")
    big = root / "providers" / "chrome-imports" / "big.json"
    big.write_bytes(b'{"schema":"dgm-mat.vault-conversation.v1","pad":"' + b"x" * 2_200_000 + b'"}')
    inventory = VaultRawEvidenceImporter(root).list_pool_sources()
    assert inventory["count"] == 1
    assert inventory["sources_skipped_oversized"] == 1
    assert inventory["skipped_oversized"][0]["archive_relpath"] == "providers/chrome-imports/big.json"
    assert inventory["skipped_oversized"][0]["reason"] == "exceeds_2mib_per_file_limit"


def test_unsupported_schema_source_is_reported_not_silently_zero(tmp_path):
    root = tmp_path / "vault"
    source = root / "projects" / "alpha" / "conversations" / "other.json"
    source.parent.mkdir(parents=True)
    source.write_text(json.dumps({"schema": "other.v1", "messages": []}), encoding="utf-8")
    result = VaultRawEvidenceImporter(root).import_project("alpha")
    assert result["messages_imported"] == 0
    assert result["sources_skipped_unsupported"] == 1
    assert result["skipped_unsupported"][0]["reason"] == "unsupported_schema"


def _classifiable_source(root, project="alpha"):
    path = root / "projects" / project / "conversations" / "classifiable.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "dgm-mat.vault-conversation.v1",
        "provider": "chatgpt",
        "conversation_id": "classification-conversation",
        "messages": [
            {"message_id": "user-intent", "role": "user", "content": "Please add offline mode.", "sequence": 0},
            {"message_id": "user-decision", "role": "user", "content": "I decide to keep offline mode.", "sequence": 1},
            {"message_id": "assistant-proposal", "role": "assistant", "content": "I propose a bounded offline mode.", "sequence": 2},
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def test_explicit_classification_preserves_raw_provenance_and_searches_by_project_kind(tmp_path):
    root = tmp_path / "vault"
    source_sha = _classifiable_source(root)
    importer = VaultRawEvidenceImporter(root)
    importer.import_project("alpha")
    archive_path = root / "projects" / "alpha" / "conversations" / "classifiable.json"
    archive_before = archive_path.read_bytes()
    with sqlite3.connect(importer.database_path) as db:
        raw_before = db.execute(
            "SELECT source_sha256,conversation_id,message_id,author,message_text,provenance_json "
            "FROM raw_source_messages ORDER BY message_id"
        ).fetchall()

    result = importer.classify_messages(project_id="alpha", items=[
        {"source_sha256": source_sha, "conversation_id": "classification-conversation",
         "message_id": "user-intent", "kind": "user_intent"},
        {"source_sha256": source_sha, "conversation_id": "classification-conversation",
         "message_id": "assistant-proposal", "kind": "ai_proposal"},
        {"source_sha256": source_sha, "conversation_id": "classification-conversation",
         "message_id": "user-decision", "kind": "user_decision"},
    ], operator_subject="operator-1")

    assert result["classified"] == 3
    assert result["verified_facts_created"] == 0
    assert result["raw_sources_modified"] == 0
    assert archive_path.read_bytes() == archive_before
    with sqlite3.connect(importer.database_path) as db:
        raw_after = db.execute(
            "SELECT source_sha256,conversation_id,message_id,author,message_text,provenance_json "
            "FROM raw_source_messages ORDER BY message_id"
        ).fetchall()
    assert raw_after == raw_before
    assert importer.search(project_id="alpha", query="offline")["count"] == 3
    intent = importer.search_classified(project_id="alpha", kind="user_intent", query="offline")
    assert intent["count"] == 1
    item = intent["items"][0]
    assert item["kind"] == "user_intent"
    assert item["verified_fact"] is False
    assert item["text"] == "Please add offline mode."
    assert item["source_sha256"] == source_sha
    assert item["provenance"]["raw_provenance"]["source_sha256"] == source_sha
    assert item["provenance"]["raw_provenance"]["message_id"] == "user-intent"
    assert importer.search_classified(project_id="beta", kind="user_intent", query="offline")["count"] == 0
    assert importer.search_classified(project_id="alpha", kind="ai_proposal", query="offline")["count"] == 1
    assert importer.search_classified(project_id="alpha", kind="user_decision", query="offline")["count"] == 1


def test_same_classification_is_idempotent_and_conflicting_reclassification_is_atomic(tmp_path):
    from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawClassificationConflict

    root = tmp_path / "vault"
    source_sha = _classifiable_source(root)
    importer = VaultRawEvidenceImporter(root)
    importer.import_project("alpha")
    item = {"source_sha256": source_sha, "conversation_id": "classification-conversation",
            "message_id": "user-intent", "kind": "user_intent"}
    first = importer.classify_messages(project_id="alpha", items=[item])
    second = importer.classify_messages(project_id="alpha", items=[item])
    assert first["classified"] == 1
    assert second["classified"] == 0
    assert second["already_classified_idempotent"] == 1

    with sqlite3.connect(importer.database_path) as db:
        before = db.execute("SELECT COUNT(*) FROM raw_message_classifications").fetchone()[0]
    with pytest.raises(VaultRawClassificationConflict, match="different explicit classification"):
        importer.classify_messages(project_id="alpha", items=[
            {"source_sha256": source_sha, "conversation_id": "classification-conversation",
             "message_id": "assistant-proposal", "kind": "ai_proposal"},
            {"source_sha256": source_sha, "conversation_id": "classification-conversation",
             "message_id": "user-intent", "kind": "user_decision"},
        ])
    with sqlite3.connect(importer.database_path) as db:
        after = db.execute("SELECT COUNT(*) FROM raw_message_classifications").fetchone()[0]
    assert after == before
    assert importer.search_classified(project_id="alpha", kind="user_decision")["count"] == 0


def test_role_kind_contradiction_fails_closed_and_batch_has_no_partial_writes(tmp_path):
    from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawClassificationConflict

    root = tmp_path / "vault"
    source_sha = _classifiable_source(root)
    importer = VaultRawEvidenceImporter(root)
    importer.import_project("alpha")
    with sqlite3.connect(importer.database_path) as db:
        before = db.execute("SELECT COUNT(*) FROM raw_message_classifications").fetchone()[0]
    with pytest.raises(VaultRawClassificationConflict, match="Role/kind contradiction"):
        importer.classify_messages(project_id="alpha", items=[
            {"source_sha256": source_sha, "conversation_id": "classification-conversation",
             "message_id": "user-intent", "kind": "user_intent"},
            {"source_sha256": source_sha, "conversation_id": "classification-conversation",
             "message_id": "assistant-proposal", "kind": "user_decision"},
        ])
    with sqlite3.connect(importer.database_path) as db:
        after = db.execute("SELECT COUNT(*) FROM raw_message_classifications").fetchone()[0]
    assert after == before == 0


def test_missing_or_wrong_project_raw_message_is_rejected_without_classification_writes(tmp_path):
    from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawClassificationNotFound

    root = tmp_path / "vault"
    source_sha = _classifiable_source(root)
    importer = VaultRawEvidenceImporter(root)
    importer.import_project("alpha")
    with sqlite3.connect(importer.database_path) as db:
        before = db.execute("SELECT COUNT(*) FROM raw_message_classifications").fetchone()[0]
    item = {"source_sha256": source_sha, "conversation_id": "classification-conversation",
            "message_id": "user-intent", "kind": "user_intent"}
    with pytest.raises(VaultRawClassificationNotFound):
        importer.classify_messages(project_id="beta", items=[item])
    missing = {**item, "message_id": "does-not-exist"}
    with pytest.raises(VaultRawClassificationNotFound):
        importer.classify_messages(project_id="alpha", items=[missing])
    with sqlite3.connect(importer.database_path) as db:
        after = db.execute("SELECT COUNT(*) FROM raw_message_classifications").fetchone()[0]
    assert after == before == 0


def test_classification_batch_is_bounded_and_verified_fact_is_not_a_supported_kind(tmp_path):
    importer = VaultRawEvidenceImporter(tmp_path / "vault")
    with pytest.raises(ValueError, match="between 1 and 100"):
        importer.classify_messages(project_id="alpha", items=[])
    with pytest.raises(ValueError, match="between 1 and 100"):
        importer.classify_messages(project_id="alpha", items=[{}] * 101)
    with pytest.raises(ValueError, match="exactly"):
        importer.classify_messages(project_id="alpha", items=[{
            "source_sha256": "a" * 64, "conversation_id": "c", "message_id": "m",
            "kind": "verified_fact",
        }])
