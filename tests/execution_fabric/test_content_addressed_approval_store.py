from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import sqlite3
import threading

import pytest

from core.execution_fabric.content_addressed_approval_store import (
    ContentAddressedApprovalStore,
    PatchApprovalAuthorizationError,
    PatchApprovalBindingMismatchError,
    PatchApprovalStateError,
    PatchApprovalStorageError,
)

OPERATOR = {"subject": "andre.operator", "scopes": ["local-client", "operator"]}
OTHER_OPERATOR = {"subject": "other.operator", "scopes": ["operator"]}
READ_ONLY = {"subject": "paired.client", "scopes": ["local-client"]}
PROPOSAL = "a" * 64
BASE = "b" * 64
CONTEXT = "c" * 64
PROJECT = "DGM-MAT"
REPOSITORY = "AndreVazao/DGM-MAT"


@pytest.fixture
def store_and_clock(tmp_path):
    state = {"now": datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)}

    def clock():
        return state["now"]

    store = ContentAddressedApprovalStore(tmp_path / "approvals.sqlite3", clock=clock)
    return store, state


def create(store, **overrides):
    values = {
        "principal": OPERATOR,
        "proposal_sha256": PROPOSAL,
        "base_sha256": BASE,
        "context_sha256": CONTEXT,
        "project_id": PROJECT,
        "repository_identity": REPOSITORY,
        "expires_in_seconds": 300,
    }
    values.update(overrides)
    return store.create(**values)


def consume(store, approval_id, **overrides):
    values = {
        "principal": OPERATOR,
        "proposal_sha256": PROPOSAL,
        "base_sha256": BASE,
        "context_sha256": CONTEXT,
        "project_id": PROJECT,
        "repository_identity": REPOSITORY,
    }
    values.update(overrides)
    return store.consume(approval_id, **values)


def test_create_persists_content_bindings_operator_and_bounded_utc_expiry(store_and_clock):
    store, state = store_and_clock
    approval = create(store)

    assert approval.status == "PENDING"
    assert approval.proposal_sha256 == PROPOSAL
    assert approval.base_sha256 == BASE
    assert approval.context_sha256 == CONTEXT
    assert approval.project_id == PROJECT
    assert approval.repository_identity == REPOSITORY
    assert approval.operator_id == "andre.operator"
    assert approval.created_at_utc.endswith("Z")
    assert approval.expires_at_utc.endswith("Z")
    assert approval.expires_at_utc > approval.created_at_utc
    assert store.list_audit(approval.approval_id, principal=OPERATOR)[0]["event_type"] == "CREATED"


@pytest.mark.parametrize("principal", [None, READ_ONLY, {"scopes": ["operator"]}])
def test_create_requires_authenticated_operator_identity(store_and_clock, principal):
    store, _ = store_and_clock
    with pytest.raises(PatchApprovalAuthorizationError):
        create(store, principal=principal)


@pytest.mark.parametrize("ttl", [0, -1, 901, True, 1.5])
def test_expiry_must_be_an_integer_within_fifteen_minutes(store_and_clock, ttl):
    store, _ = store_and_clock
    with pytest.raises(ValueError):
        create(store, expires_in_seconds=ttl)


def test_consume_is_single_use_and_replay_is_rejected_with_audit(store_and_clock):
    store, _ = store_and_clock
    approval = create(store)

    consumed = consume(store, approval.approval_id)
    assert consumed.status == "CONSUMED"

    with pytest.raises(PatchApprovalStateError):
        consume(store, approval.approval_id)

    events = store.list_audit(approval.approval_id, principal=OPERATOR)
    assert [event["event_type"] for event in events] == [
        "CREATED", "CONSUMED", "CONSUME_REJECTED"
    ]


def test_expired_approval_is_rejected_and_marked_expired(store_and_clock):
    store, state = store_and_clock
    approval = create(store, expires_in_seconds=30)
    state["now"] += timedelta(seconds=31)

    with pytest.raises(PatchApprovalStateError, match="expired"):
        consume(store, approval.approval_id)

    events = store.list_audit(approval.approval_id, principal=OPERATOR)
    assert events[-1]["reason_code"] == "expired"
    with pytest.raises(PatchApprovalStateError):
        consume(store, approval.approval_id)


def test_revocation_prevents_later_consumption(store_and_clock):
    store, _ = store_and_clock
    approval = create(store)

    revoked = store.revoke(approval.approval_id, principal=OPERATOR)
    assert revoked.status == "REVOKED"
    with pytest.raises(PatchApprovalStateError):
        consume(store, approval.approval_id)


def test_only_creating_operator_can_revoke_or_read_audit(store_and_clock):
    store, _ = store_and_clock
    approval = create(store)

    with pytest.raises(PatchApprovalAuthorizationError):
        store.revoke(approval.approval_id, principal=OTHER_OPERATOR)
    with pytest.raises(PatchApprovalAuthorizationError):
        store.list_audit(approval.approval_id, principal=OTHER_OPERATOR)

    assert store.revoke(approval.approval_id, principal=OPERATOR).status == "REVOKED"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("proposal_sha256", "d" * 64),
        ("base_sha256", "e" * 64),
        ("context_sha256", "f" * 64),
        ("project_id", "OTHER-PROJECT"),
        ("repository_identity", "other/repository"),
    ],
)
def test_divergent_binding_is_rejected_without_consuming_approval(store_and_clock, field, value):
    store, _ = store_and_clock
    approval = create(store)

    with pytest.raises(PatchApprovalBindingMismatchError):
        consume(store, approval.approval_id, **{field: value})

    assert consume(store, approval.approval_id).status == "CONSUMED"
    events = store.list_audit(approval.approval_id, principal=OPERATOR)
    assert any(event["event_type"] == "CONSUME_REJECTED" for event in events)


def test_different_operator_cannot_consume_approval(store_and_clock):
    store, _ = store_and_clock
    approval = create(store)

    with pytest.raises(PatchApprovalBindingMismatchError):
        consume(store, approval.approval_id, principal=OTHER_OPERATOR)


def test_concurrent_consumers_have_exactly_one_winner(store_and_clock):
    store, _ = store_and_clock
    approval = create(store)
    barrier = threading.Barrier(2)

    def attempt():
        barrier.wait(timeout=5)
        try:
            return consume(store, approval.approval_id).status
        except PatchApprovalStateError:
            return "REJECTED"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))

    assert sorted(results) == ["CONSUMED", "REJECTED"]


def test_audit_contains_no_diff_or_secret_payload(store_and_clock):
    store, _ = store_and_clock
    approval = create(store)
    consume(store, approval.approval_id)

    with sqlite3.connect(store.database_path) as connection:
        approval_row = connection.execute(
            "SELECT * FROM patch_approvals WHERE approval_id = ?",
            (approval.approval_id,),
        ).fetchone()
        event_rows = connection.execute(
            "SELECT event_type, actor_id, reason_code FROM patch_approval_events WHERE approval_id = ?",
            (approval.approval_id,),
        ).fetchall()

    serialized = repr(approval_row) + repr(event_rows)
    assert "diff" not in serialized.casefold()
    assert "secret" not in serialized.casefold()
    assert "token" not in serialized.casefold()


def test_partial_or_unknown_schema_fails_closed(tmp_path):
    path = tmp_path / "partial.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE patch_approvals (approval_id TEXT PRIMARY KEY)")

    with pytest.raises(PatchApprovalStorageError):
        ContentAddressedApprovalStore(path)


def test_duplicate_unexpired_pending_binding_is_refused(store_and_clock):
    store, state = store_and_clock
    first = create(store)
    with pytest.raises(PatchApprovalStateError, match="already exists"):
        create(store)
    assert consume(store, first.approval_id).status == "CONSUMED"
    # Explicit re-approval after consumption is a new operator decision.
    second = create(store)
    assert second.approval_id != first.approval_id
    state["now"] += timedelta(seconds=301)
    third = create(store)
    assert third.status == "PENDING"
    events = store.list_audit(second.approval_id, principal=OPERATOR)
    assert events[-1]["event_type"] == "EXPIRED"


def test_control_characters_and_credential_repository_identity_are_refused(store_and_clock):
    store, _ = store_and_clock
    with pytest.raises(ValueError):
        create(store, project_id="A\nB")
    with pytest.raises(ValueError):
        create(store, repository_identity="https://user:pass@example/repo")


def test_database_symlink_is_refused(tmp_path):
    target = tmp_path / "target.sqlite3"
    ContentAddressedApprovalStore(target)
    link = tmp_path / "link.sqlite3"
    link.symlink_to(target)
    with pytest.raises(PatchApprovalStorageError, match="symlink"):
        ContentAddressedApprovalStore(link)


def test_altered_schema_trigger_or_missing_index_fails_closed(tmp_path):
    triggered = tmp_path / "triggered.sqlite3"
    ContentAddressedApprovalStore(triggered)
    with sqlite3.connect(triggered) as connection:
        connection.execute(
            "CREATE TRIGGER flip AFTER INSERT ON patch_approvals BEGIN "
            "UPDATE patch_approvals SET status='CONSUMED' WHERE approval_id=NEW.approval_id; END"
        )
    with pytest.raises(PatchApprovalStorageError):
        ContentAddressedApprovalStore(triggered)

    unindexed = tmp_path / "unindexed.sqlite3"
    ContentAddressedApprovalStore(unindexed)
    with sqlite3.connect(unindexed) as connection:
        connection.execute("DROP INDEX idx_patch_approvals_project_status")
    with pytest.raises(PatchApprovalStorageError):
        ContentAddressedApprovalStore(unindexed)
