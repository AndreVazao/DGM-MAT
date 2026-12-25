import hashlib
import json
import sqlite3

import pytest

from core.conversation_intelligence.operator_transcript_raw_importer import (
    OperatorTranscriptRawImporter,
    TranscriptProjectConflict,
)
from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter


def _setup(tmp_path, monkeypatch, name="conversation.md"):
    source_root = tmp_path / "transcripts"
    source_root.mkdir()
    monkeypatch.setenv("DGM_TRANSCRIPT_IMPORT_ROOTS", str(source_root))
    vault = VaultRawEvidenceImporter(tmp_path / "vault")
    importer = OperatorTranscriptRawImporter(vault)
    source = source_root / name
    return importer, vault, source


def _rows(vault):
    with sqlite3.connect(vault.database_path) as db:
        return db.execute(
            "SELECT project_id,source_sha256,conversation_id,message_id,sequence,provider,author,"
            "message_text,timestamp,provenance_json FROM raw_source_messages ORDER BY sequence"
        ).fetchall()


def test_markdown_explicit_roles_are_preserved_and_imported_raw(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch)
    original = "# Design discussion\n\nUser: Please compare the options.\n\nAssistant: Here are the trade-offs.\n"
    source.write_text(original, encoding="utf-8")

    result = importer.import_file(
        source_path=str(source), project_id="project/one", provider="claude",
        operator_subject="operator-1",
    )

    rows = _rows(vault)
    assert result["status"] == "completed"
    assert result["source_sha256"] == hashlib.sha256(original.encode()).hexdigest()
    assert result["classification"] == "raw_unclassified"
    assert result["kind"] is None and result["verified"] is False
    assert [row[6] for row in rows] == ["user", "assistant"]
    assert [row[7] for row in rows] == [
        "Please compare the options.", "Here are the trade-offs."
    ]
    assert all(json.loads(row[9])["source_sha256"] == result["source_sha256"] for row in rows)
    assert all(json.loads(row[9])["operator_subject"] == "operator-1" for row in rows)


def test_plain_text_without_speaker_markers_is_one_unknown_message(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch, "notes.txt")
    source.write_text("A speaker is not identified.\nSecond line.", encoding="utf-8")

    result = importer.import_file(
        source_path=str(source), project_id="alpha", provider="grok",
        operator_subject="operator",
    )

    row = _rows(vault)[0]
    assert row[6] == "unknown"
    assert row[7] == "A speaker is not identified.\nSecond line."
    assert row[8] is None
    assert result["conversation_id"] is None
    assert row[2] == "local-source:" + result["source_sha256"]
    assert json.loads(row[9])["conversation_id"] is None


def test_json_preserves_only_explicit_role_timestamp_conversation_and_title(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch, "export.json")
    source.write_text(json.dumps({
        "conversation_id": "explicit-c-17",
        "title": "Explicit title",
        "messages": [
            {"role": "user", "text": "Question", "timestamp": "2026-12-25T10:00:00Z"},
            {"text": "No author or time is declared"},
        ],
    }), encoding="utf-8")

    result = importer.import_file(
        source_path=str(source), project_id="alpha", provider="gemini",
        operator_subject="operator",
    )

    rows = _rows(vault)
    assert result["conversation_id"] == "explicit-c-17"
    assert result["title"] == "Explicit title"
    assert rows[0][6:9] == ("user", "Question", "2026-12-25T10:00:00Z")
    assert rows[1][6:9] == ("unknown", "No author or time is declared", None)


def test_operator_supplied_metadata_overrides_file_metadata(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch, "export.json")
    source.write_text(json.dumps({
        "conversation_id": "file-id", "title": "File title",
        "messages": [{"role": "assistant", "content": "text"}],
    }), encoding="utf-8")
    result = importer.import_file(
        source_path=str(source), project_id="alpha", provider="qwen",
        conversation_id="operator-id", title="Operator title", operator_subject="operator",
    )
    assert result["conversation_id"] == "operator-id"
    assert result["title"] == "Operator title"
    assert _rows(vault)[0][2] == "operator-id"


@pytest.mark.parametrize("body", [
    "{broken",
    '{"messages":[{"role":"user","text":"ok"},]}',
    '{"conversation_id":"x","conversation_id":"y","messages":[{"text":"x"}]}',
    '{"messages":[{"role":"user"}]}',
    "[]",
])
def test_malformed_or_ambiguous_json_has_no_database_writes(tmp_path, monkeypatch, body):
    importer, vault, source = _setup(tmp_path, monkeypatch, "bad.json")
    source.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError):
        importer.import_file(
            source_path=str(source), project_id="alpha", provider="deepseek",
            operator_subject="operator",
        )
    assert not vault.database_path.exists()


def test_cross_project_digest_conflict_writes_nothing(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch, "same.txt")
    source.write_text("same immutable source", encoding="utf-8")
    first = importer.import_file(
        source_path=str(source), project_id="alpha", provider="other",
        operator_subject="operator",
    )
    before = _rows(vault)
    with pytest.raises(TranscriptProjectConflict):
        importer.import_file(
            source_path=str(source), project_id="beta", provider="other",
            operator_subject="operator",
        )
    assert _rows(vault) == before
    assert first["messages_imported"] == 1


def test_same_project_reimport_is_idempotent(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch)
    source.write_text("same transcript", encoding="utf-8")
    first = importer.import_file(
        source_path=str(source), project_id="alpha", provider="claude",
        operator_subject="operator",
    )
    before = _rows(vault)
    second = importer.import_file(
        source_path=str(source), project_id="alpha", provider="claude",
        operator_subject="operator",
    )
    assert second["idempotent"] is True
    assert second["messages_imported"] == 0
    assert _rows(vault) == before
    assert first["source_sha256"] == second["source_sha256"]


def test_unified_raw_search_is_project_scoped(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch)
    source.write_text("distinctive transcript phrase", encoding="utf-8")
    importer.import_file(
        source_path=str(source), project_id="alpha", provider="grok",
        operator_subject="operator",
    )
    assert vault.search(project_id="alpha", query="distinctive")["count"] == 1
    assert vault.search(project_id="beta", query="distinctive")["count"] == 0


def test_path_allowlist_rejects_outside_and_symlink_files(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    with pytest.raises(PermissionError):
        importer.import_file(
            source_path=str(outside), project_id="alpha", provider="grok",
            operator_subject="operator",
        )
    source.symlink_to(outside)
    with pytest.raises(PermissionError):
        importer.import_file(
            source_path=str(source), project_id="alpha", provider="grok",
            operator_subject="operator",
        )
    assert not vault.database_path.exists()


def test_provider_allowlist_and_file_size_limits_fail_before_writes(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch)
    source.write_text("valid", encoding="utf-8")
    with pytest.raises(ValueError, match="provider"):
        importer.import_file(
            source_path=str(source), project_id="alpha", provider="chatgpt",
            operator_subject="operator",
        )
    source.write_bytes(b"x" * (16 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="16 MiB"):
        importer.import_file(
            source_path=str(source), project_id="alpha", provider="grok",
            operator_subject="operator",
        )
    assert not vault.database_path.exists()


def test_message_count_and_character_limits_fail_before_database_writes(tmp_path, monkeypatch):
    from core.conversation_intelligence import operator_transcript_raw_importer as module

    importer, vault, source = _setup(tmp_path, monkeypatch, "bounded.json")
    source.write_text(json.dumps({
        "messages": [{"text": "one"}, {"text": "two"}],
    }), encoding="utf-8")
    monkeypatch.setattr(module, "_MAX_MESSAGES", 1)
    with pytest.raises(ValueError, match="5000-message"):
        importer.import_file(
            source_path=str(source), project_id="alpha", provider="other",
            operator_subject="operator",
        )
    assert not vault.database_path.exists()

    monkeypatch.setattr(module, "_MAX_MESSAGES", 5000)
    monkeypatch.setattr(module, "_MAX_MESSAGE_CHARS", 3)
    source.write_text(json.dumps({"messages": [{"text": "four"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="100,000-character"):
        importer.import_file(
            source_path=str(source), project_id="alpha", provider="other",
            operator_subject="operator",
        )
    assert not vault.database_path.exists()


def test_markers_inside_code_fences_are_body_not_turns(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch)
    source.write_text(
        "User: example\n```\nAssistant: quoted code\n```\nAssistant: real reply\n",
        encoding="utf-8",
    )
    importer.import_file(source_path=str(source), project_id="alpha", provider="claude", operator_subject="op")
    rows = _rows(vault)
    assert [row[6] for row in rows] == ["user", "assistant"]
    assert "Assistant: quoted code" in rows[0][7]
    assert rows[1][7] == "real reply"


def test_later_h1_is_body_and_empty_marked_turn_is_preserved(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch)
    source.write_text("User:\nAssistant: reply\n# Later heading\nmore\n", encoding="utf-8")
    result = importer.import_file(source_path=str(source), project_id="alpha", provider="other", operator_subject="op")
    rows = _rows(vault)
    assert result["title"] is None
    assert [row[6] for row in rows] == ["user", "assistant"]
    assert rows[0][7] == ""
    assert "# Later heading" in rows[1][7]


def test_invalid_json_timestamp_and_all_empty_messages_fail_before_writes(tmp_path, monkeypatch):
    importer, vault, source = _setup(tmp_path, monkeypatch, "bad.json")
    source.write_text(json.dumps({"messages": [{"text": "x", "timestamp": "yesterday"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="ISO-8601"):
        importer.import_file(source_path=str(source), project_id="alpha", provider="other", operator_subject="op")
    source.write_text(json.dumps({"messages": [{"text": ""}, {"text": "  "}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="no importable"):
        importer.import_file(source_path=str(source), project_id="alpha", provider="other", operator_subject="op")
    assert not vault.database_path.exists()
