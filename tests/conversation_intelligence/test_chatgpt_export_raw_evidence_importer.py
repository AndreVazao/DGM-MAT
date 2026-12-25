from __future__ import annotations
import hashlib, json, stat, zipfile
import pytest
from core.conversation_intelligence.chatgpt_export_raw_evidence_importer import ChatGPTExportRawEvidenceImporter, ChatGPTExportRawImportConflict
from core.conversation_intelligence.unified_project_memory_search import UnifiedProjectMemorySearch
from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter


def _write_json(root, filename="conversations.json"):
    root.mkdir(parents=True, exist_ok=True)
    path = root / filename
    payload = [{"id": "conversation-α", "title": "Title must not determine project",
        "mapping": {
            "node-user": {"message": {"id": "message-user", "author": {"role": "user"},
                "create_time": 1797510001, "content": {"parts": ["keep original user text"]}}},
            "node-assistant": {"message": {"id": "message-assistant", "author": {"role": "assistant"},
                "create_time": 1797510002, "content": {"parts": ["assistant answer"]}}},
        }}]
    original = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    path.write_bytes(original)
    return path, original


def _importer(tmp_path, monkeypatch, source_root):
    monkeypatch.setenv("DGM_CHATGPT_EXPORT_IMPORT_ROOTS", str(source_root))
    raw = VaultRawEvidenceImporter(vault_root=tmp_path / "vault")
    return ChatGPTExportRawEvidenceImporter(raw_importer=raw), raw


def test_mapping_messages_are_chronological_and_keep_all_branch_messages(tmp_path, monkeypatch):
    root = tmp_path / "selected"
    root.mkdir()
    path = root / "conversations.json"
    payload = [{
        "id": "branched-conversation",
        "mapping": {
            # Deliberately shuffled insertion order: newest assistant first.
            "node-assistant": {"id": "node-assistant", "parent": "node-edited", "children": [],
                "message": {"id": "msg-assistant", "author": {"role": "assistant"},
                    "create_time": 300, "content": {"parts": ["assistant"]}}},
            # Two independent user branches share a timestamp; message_id breaks the tie.
            "node-edited": {"id": "node-edited", "parent": "node-assistant", "children": ["node-branch"],
                "message": {"id": "msg-user-edited", "author": {"role": "user"},
                    "create_time": "200", "content": {"parts": ["edited branch"]}}},
            "node-original": {"id": "node-original", "parent": "node-assistant", "children": [],
                "message": {"id": "msg-user-original", "author": {"role": "user"},
                    "create_time": 100, "content": {"parts": ["original branch"]}}},
            "node-branch": {"id": "node-branch", "parent": "node-edited", "children": [],
                "message": {"id": "msg-branch-a", "author": {"role": "user"},
                    "create_time": 200, "content": {"parts": ["alternate branch"]}}},
            # Invalid and absent timestamps both sort last, then by message ID.
            "node-system": {"id": "node-system", "parent": None, "children": [],
                "message": {"id": "msg-system", "author": {"role": "system"},
                    "create_time": "not-a-timestamp", "content": {"parts": ["system"]}}},
            "node-untimed": {"id": "node-untimed", "parent": None, "children": [],
                "message": {"id": "msg-untimed", "author": {"role": "user"},
                    "content": {"parts": ["untimed"]}}},
        },
    }]
    original = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    path.write_bytes(original)
    importer, raw = _importer(tmp_path, monkeypatch, root)

    result = importer.import_file(
        source_path=str(path), project_id="project-branches", operator_subject="operator"
    )

    with raw._connect(read_only=True) as db:
        rows = db.execute(
            "SELECT message_id, sequence, timestamp FROM raw_source_messages ORDER BY sequence"
        ).fetchall()
    assert result["messages_imported"] == 6
    assert [row["message_id"] for row in rows] == [
        "msg-user-original", "msg-branch-a", "msg-user-edited",
        "msg-assistant", "msg-system", "msg-untimed",
    ]
    assert [row["sequence"] for row in rows] == list(range(6))
    assert [row["timestamp"] for row in rows] == [
        "100", "200", "200", "300", "not-a-timestamp", None,
    ]


def test_json_export_is_preserved_as_raw_and_visible_only_in_own_unified_search(tmp_path, monkeypatch):
    root = tmp_path / "selected"
    path, original = _write_json(root)
    importer, raw = _importer(tmp_path, monkeypatch, root)
    result = importer.import_file(source_path=str(path), project_id="project-alpha", operator_subject="operator-1")
    digest = hashlib.sha256(original).hexdigest()
    assert result["classification"] == "raw_unclassified" and result["kind"] is None
    assert result["verified"] is False and result["provider_contacted"] is False
    assert result["unified_search_only"] is True and result["source_sha256"] == digest
    assert path.read_bytes() == original
    with raw._connect(read_only=True) as db:
        source = db.execute("SELECT * FROM raw_evidence_sources").fetchone()
        rows = db.execute("SELECT * FROM raw_source_messages ORDER BY sequence").fetchall()
        classifications = db.execute("SELECT COUNT(*) FROM raw_message_classifications").fetchone()[0]
    assert source["source_sha256"] == digest and source["project_id"] == "project-alpha"
    assert [row["message_id"] for row in rows] == ["message-user", "message-assistant"]
    assert [row["author"] for row in rows] == ["user", "assistant"]
    assert [row["sequence"] for row in rows] == [0, 1]
    assert [row["timestamp"] for row in rows] == ["1797510001", "1797510002"]
    assert classifications == 0
    provenance = json.loads(rows[0]["provenance_json"])
    assert provenance["source_sha256"] == digest
    assert provenance["conversation_id"] == "conversation-α" and provenance["message_id"] == "message-user"
    search = UnifiedProjectMemorySearch(knowledge_stores=[], raw_importer=raw)
    assert search.search(project_id="project-alpha", query="keep original user text")["count"] == 1
    assert search.search(project_id="project-beta", query="keep original user text")["count"] == 0


def test_same_export_is_idempotent_and_cross_project_conflict_writes_nothing(tmp_path, monkeypatch):
    root = tmp_path / "selected"
    path, _ = _write_json(root)
    importer, raw = _importer(tmp_path, monkeypatch, root)
    first = importer.import_file(source_path=str(path), project_id="project-a", operator_subject="operator")
    second = importer.import_file(source_path=str(path), project_id="project-a", operator_subject="operator")
    assert first["messages_imported"] == 2 and second["messages_imported"] == 0
    assert second["messages_duplicate"] == 2
    with pytest.raises(ChatGPTExportRawImportConflict):
        importer.import_file(source_path=str(path), project_id="project-b", operator_subject="operator")
    with raw._connect(read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM raw_evidence_sources").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM raw_source_messages WHERE project_id='project-b'").fetchone()[0] == 0


def test_malformed_json_rolls_back_before_any_database_write(tmp_path, monkeypatch):
    root = tmp_path / "selected"; root.mkdir()
    path = root / "conversations.json"; path.write_text('[{"id":"broken"}', encoding="utf-8")
    importer, raw = _importer(tmp_path, monkeypatch, root)
    with pytest.raises(ValueError):
        importer.import_file(source_path=str(path), project_id="project-a", operator_subject="operator")
    assert not raw.database_path.exists()


def test_source_path_must_be_allowlisted_and_symlink_free(tmp_path, monkeypatch):
    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    allowed.mkdir(); outside.mkdir()
    path, _ = _write_json(outside)
    importer, raw = _importer(tmp_path, monkeypatch, allowed)
    with pytest.raises(PermissionError, match="outside"):
        importer.import_file(source_path=str(path), project_id="project-a", operator_subject="operator")
    link = allowed / "conversations.json"
    try:
        link.symlink_to(path)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks are unavailable on this test host")
    with pytest.raises(PermissionError, match="symlink"):
        importer.import_file(source_path=str(link), project_id="project-a", operator_subject="operator")
    assert not raw.database_path.exists()


def test_valid_zip_streams_only_unique_conversations_member_and_hashes_original_zip(tmp_path, monkeypatch):
    root = tmp_path / "selected"; root.mkdir()
    path = root / "chatgpt-export.zip"
    payload = json.dumps([{"id": "zip-conversation", "messages": [{
        "id": "zip-message", "author": {"role": "user"}, "create_time": 1797510003,
        "content": {"parts": ["zip evidence"]}}]}]).encode()
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("export/conversations.json", payload)
        archive.writestr("attachments/image.bin", b"not extracted")
    original = path.read_bytes()
    importer, raw = _importer(tmp_path, monkeypatch, root)
    result = importer.import_file(source_path=str(path), project_id="project-zip", operator_subject="operator")
    assert result["source_sha256"] == hashlib.sha256(original).hexdigest()
    assert result["messages_imported"] == 1 and path.read_bytes() == original
    assert raw.search(project_id="project-zip", query="zip evidence")["count"] == 1


@pytest.mark.parametrize("kind", ["traversal", "symlink", "bomb", "too_many"])
def test_zip_security_rejections_leave_raw_database_untouched(tmp_path, monkeypatch, kind):
    root = tmp_path / "selected"; root.mkdir()
    path = root / "chatgpt-export.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("conversations.json", b"[]")
        if kind == "traversal":
            archive.writestr("../outside.txt", b"no")
        elif kind == "symlink":
            info = zipfile.ZipInfo("link"); info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, "target")
        elif kind == "bomb":
            archive.writestr("payload.bin", b"A" * (2 * 1024 * 1024))
        elif kind == "too_many":
            for index in range(256):
                archive.writestr(f"extra-{index}.txt", b"x")
    importer, raw = _importer(tmp_path, monkeypatch, root)
    with pytest.raises(ValueError):
        importer.import_file(source_path=str(path), project_id="project-a", operator_subject="operator")
    assert not raw.database_path.exists()


def test_zip_requires_exactly_one_conversations_json_member(tmp_path, monkeypatch):
    root = tmp_path / "selected"; root.mkdir()
    path = root / "chatgpt-export.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("one/conversations.json", "[]")
        archive.writestr("two/conversations.json", "[]")
    importer, raw = _importer(tmp_path, monkeypatch, root)
    with pytest.raises(ValueError, match="exactly one"):
        importer.import_file(source_path=str(path), project_id="project-a", operator_subject="operator")
    assert not raw.database_path.exists()
