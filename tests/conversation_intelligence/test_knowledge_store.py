from __future__ import annotations

import pytest

from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
from core.conversation_intelligence.models import AIProposal, ConversationRelation, UserDecision, UserIntent, VerifiedFact


def test_intents_proposals_decisions_and_relations_survive_reopen(tmp_path):
    database = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(database)
    store.save_intent(UserIntent(
        intent_id="intent-1",
        statement="Recover and classify existing AI conversations first",
        source_conversation_id="conv-1",
        source_message_id="msg-user-1",
        evidence=["conv-1#msg-user-1"],
        confidence=1.0,
    ))
    store.save_proposal(AIProposal(
        proposal_id="proposal-1",
        statement="Use a persistent SQLite ledger",
        source_conversation_id="conv-2",
        source_message_id="msg-ai-4",
    ))
    store.save_decision(UserDecision(
        decision_id="decision-1",
        statement="Do not reread unchanged completed conversations",
        status="confirmed",
        source_conversation_id="conv-3",
        source_message_id="msg-user-9",
        evidence=["conv-3#msg-user-9"],
        confirmed_by_user=True,
    ))
    store.save_relation(ConversationRelation(
        relation_id="relation-1",
        source_conversation_id="conv-1",
        target_conversation_id="conv-3",
        relation_type="continues",
        evidence=["shared project and explicit continuation"],
        confidence=0.95,
    ))

    reopened = ConversationKnowledgeStore(database)
    assert reopened.get_intent("intent-1")["status"] == "unverified"
    assert reopened.get_intent("intent-1")["evidence"] == ["conv-1#msg-user-1"]
    assert reopened.get_decision("decision-1")["confirmed_by_user"] is True
    assert reopened.list_relations("conv-3")[0]["relation_type"] == "continues"
    assert reopened.summary() == {
        "intents": 1, "proposals": 1, "decisions": 1, "relations": 1,
        "review_tasks": 0, "review_tasks_open": 0, "verified_facts": 0,
    }


def test_reviewed_intent_cannot_be_silently_changed(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    confirmed = UserIntent(
        intent_id="intent-reviewed",
        statement="Use incremental imports",
        status="confirmed",
        evidence=["conv-1#msg-2"],
        confidence=1.0,
        reviewed_by_user=True,
    )
    store.save_intent(confirmed)
    store.save_intent(confirmed)  # exact repeat is idempotent

    with pytest.raises(ValueError, match="Reviewed intent is immutable"):
        store.save_intent(UserIntent(
            intent_id="intent-reviewed",
            statement="Reread every conversation every run",
            status="current",
            confidence=0.8,
            reviewed_by_user=False,
        ))
    assert store.get_intent("intent-reviewed")["statement"] == "Use incremental imports"


def test_confirmed_user_decision_cannot_be_silently_replaced(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    decision = UserDecision(
        decision_id="decision-reviewed",
        statement="Stability before features",
        status="confirmed",
        evidence=["conv-4#msg-2"],
        confirmed_by_user=True,
    )
    store.save_decision(decision)
    with pytest.raises(ValueError, match="User-confirmed decision is immutable"):
        store.save_decision(UserDecision(
            decision_id="decision-reviewed",
            statement="Ship features without validation",
            status="unverified",
        ))
    assert store.get_decision("decision-reviewed")["status"] == "confirmed"


def test_ai_proposal_is_not_a_user_decision_and_acceptance_is_preserved(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    store.save_proposal(AIProposal(
        proposal_id="proposal",
        statement="Move all conversations to provider folders",
        source_conversation_id="conv-ai",
    ))
    assert store.summary()["proposals"] == 1
    assert store.summary()["decisions"] == 0
    store.save_proposal(AIProposal(
        proposal_id="proposal",
        statement="Move all conversations to provider folders",
        source_conversation_id="conv-ai",
        accepted=True,
        decision_id="decision-explicit",
    ))
    with pytest.raises(ValueError, match="cannot be silently rewritten"):
        store.save_proposal(AIProposal(
            proposal_id="proposal",
            statement="Move all conversations to provider folders",
            source_conversation_id="conv-ai",
            accepted=False,
        ))
    with pytest.raises(ValueError, match="cannot be silently rewritten"):
        store.save_proposal(AIProposal(
            proposal_id="proposal",
            statement="Silently change the accepted proposal text",
            source_conversation_id="conv-ai",
            accepted=True,
        ))


def test_relation_rejects_self_link_and_preserves_reviewed_relation(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match="cannot be related to itself"):
        store.save_relation(ConversationRelation(
            relation_id="self", source_conversation_id="same", target_conversation_id="same",
            relation_type="continues",
        ))
    reviewed = ConversationRelation(
        relation_id="relation-reviewed", source_conversation_id="conv-a", target_conversation_id="conv-b",
        relation_type="same_project", evidence=["explicit project marker"], confidence=1.0,
        reviewed_by_user=True,
    )
    store.save_relation(reviewed)
    store.save_relation(reviewed)
    with pytest.raises(ValueError, match="Reviewed relation is immutable"):
        store.save_relation(ConversationRelation(
            relation_id="relation-reviewed", source_conversation_id="conv-a", target_conversation_id="conv-c",
            relation_type="continues", confidence=0.7,
        ))


def test_review_task_is_resolved_independently_of_conversation_import(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    task = store.create_review_task(
        task_id="review-1",
        item_type="decision",
        item_id="decision-pending",
        reason="Confirm whether a later request supersedes the earlier one",
        evidence=["conv-7#msg-user-8"],
    )
    assert task["status"] == "open"
    assert store.list_open_review_tasks()[0]["task_id"] == "review-1"
    assert store.resolve_review_task(
        "review-1",
        resolution="Later user message supersedes the earlier technical approach",
        evidence=["conv-7#msg-user-8", "conv-7#msg-user-12"],
    )
    assert not store.resolve_review_task(
        "review-1", resolution="duplicate", evidence=["conv-7#msg-user-12"]
    )
    assert store.list_open_review_tasks() == []
    assert store.summary()["review_tasks_open"] == 0


def test_invalid_confidence_and_missing_evidence_resolution_are_rejected(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match="confidence"):
        store.save_intent(UserIntent(intent_id="bad", statement="x", confidence=1.1))
    with pytest.raises(ValueError, match="resolution and evidence"):
        store.resolve_review_task("missing", resolution="done", evidence=[])



def test_knowledge_changes_keep_temporal_snapshots(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    store.save_intent(UserIntent(
        intent_id="evolving-intent",
        statement="Initial direction",
        evidence=["conv-1#msg-1"],
    ))
    store.save_intent(UserIntent(
        intent_id="evolving-intent",
        statement="Initial direction",
        evidence=["conv-1#msg-1"],
    ))  # identical repeat must not create another history event
    store.save_intent(UserIntent(
        intent_id="evolving-intent",
        statement="Later direction after new user instruction",
        evidence=["conv-2#msg-8"],
    ))

    history = store.history("intent", "evolving-intent")
    assert len(history) == 2
    assert history[0]["payload"]["statement"] == "Initial direction"
    assert history[1]["payload"]["statement"] == "Later direction after new user instruction"


def test_review_task_history_is_incremental_and_does_not_duplicate_creation(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    args = dict(
        task_id="review-evolution",
        item_type="decision",
        item_id="decision-1",
        reason="Confirm which user instruction is current",
        evidence=["conv-4#msg-2"],
    )
    store.create_review_task(**args)
    store.create_review_task(**args)
    assert len(store.history("review_task", "review-evolution")) == 1

    assert store.resolve_review_task(
        "review-evolution",
        resolution="Later instruction supersedes the earlier approach",
        evidence=["conv-4#msg-2", "conv-4#msg-9"],
    )
    history = store.history("review_task", "review-evolution")
    assert [entry["event_type"] for entry in history] == ["created", "resolved"]
    assert history[1]["payload"]["status"] == "resolved"



def test_accepted_proposal_preserves_message_and_decision_provenance(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    accepted = AIProposal(
        proposal_id="proposal-provenance",
        statement="Use the evidence-aware pipeline",
        source_conversation_id="conv-source",
        source_message_id="msg-original",
        accepted=True,
        decision_id="decision-original",
    )
    store.save_proposal(accepted)

    with pytest.raises(ValueError, match="cannot be silently rewritten"):
        store.save_proposal(AIProposal(
            proposal_id="proposal-provenance",
            statement="Use the evidence-aware pipeline",
            source_conversation_id="conv-source",
            source_message_id="msg-substituted",
            accepted=True,
            decision_id="decision-original",
        ))

    with pytest.raises(ValueError, match="cannot be silently rewritten"):
        store.save_proposal(AIProposal(
            proposal_id="proposal-provenance",
            statement="Use the evidence-aware pipeline",
            source_conversation_id="conv-source",
            source_message_id="msg-original",
            accepted=True,
            decision_id="decision-substituted",
        ))

    saved = store.list_proposals(accepted=True)[0]
    assert saved["source_message_id"] == "msg-original"
    assert saved["decision_id"] == "decision-original"


def test_reviewed_knowledge_provenance_and_evidence_cannot_be_silently_rewritten(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    store.save_intent(UserIntent(
        intent_id="intent-provenance-guard", statement="Preserve source provenance",
        status="confirmed", source_conversation_id="conv-original", source_message_id="msg-original",
        evidence=["conv-original#msg-original"], confidence=1.0, reviewed_by_user=True,
    ))
    with pytest.raises(ValueError, match="Reviewed intent is immutable"):
        store.save_intent(UserIntent(
            intent_id="intent-provenance-guard", statement="Preserve source provenance",
            status="confirmed", source_conversation_id="conv-substituted", source_message_id="msg-substituted",
            evidence=["conv-substituted#msg-substituted"], confidence=1.0, reviewed_by_user=True,
        ))
    saved_intent = store.get_intent("intent-provenance-guard")
    assert saved_intent["source_message_id"] == "msg-original"
    assert saved_intent["evidence"] == ["conv-original#msg-original"]

    store.save_decision(UserDecision(
        decision_id="decision-provenance-guard", statement="Do not silently replace confirmed decisions",
        status="confirmed", source_conversation_id="conv-original", source_message_id="msg-original",
        evidence=["conv-original#msg-original"], confirmed_by_user=True,
    ))
    with pytest.raises(ValueError, match="User-confirmed decision is immutable"):
        store.save_decision(UserDecision(
            decision_id="decision-provenance-guard", statement="Do not silently replace confirmed decisions",
            status="confirmed", source_conversation_id="conv-original", source_message_id="msg-substituted",
            evidence=["conv-original#msg-substituted"], confirmed_by_user=True,
        ))
    saved_decision = store.get_decision("decision-provenance-guard")
    assert saved_decision["source_message_id"] == "msg-original"
    assert saved_decision["evidence"] == ["conv-original#msg-original"]

    store.save_relation(ConversationRelation(
        relation_id="relation-evidence-guard", source_conversation_id="conv-a", target_conversation_id="conv-b",
        relation_type="continues", evidence=["explicit continuation"], confidence=1.0, reviewed_by_user=True,
    ))
    with pytest.raises(ValueError, match="Reviewed relation is immutable"):
        store.save_relation(ConversationRelation(
            relation_id="relation-evidence-guard", source_conversation_id="conv-a", target_conversation_id="conv-b",
            relation_type="continues", evidence=["unsupported replacement evidence"], confidence=0.5,
            reviewed_by_user=True,
        ))
    saved_relation = store.list_relations("conv-a")[0]
    assert saved_relation["evidence"] == ["explicit continuation"]
    assert saved_relation["confidence"] == 1.0


def test_confirmed_decision_can_only_be_superseded_explicitly_with_provenance(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    original = UserDecision(
        decision_id="decision-v1",
        statement="Keep imports incremental",
        status="confirmed",
        source_conversation_id="conv-original",
        source_message_id="msg-original",
        evidence=["conv-original#msg-original"],
        confirmed_by_user=True,
    )
    successor = UserDecision(
        decision_id="decision-v2",
        statement="Keep imports incremental and fingerprint each source member",
        status="confirmed",
        source_conversation_id="conv-followup",
        source_message_id="msg-followup",
        supersedes=["decision-v1"],
        evidence=["conv-followup#msg-followup"],
        confirmed_by_user=True,
    )
    store.save_decision(original)
    store.save_decision(successor)

    assert store.supersede_confirmed_decision(
        "decision-v1",
        superseded_by_decision_id="decision-v2",
        evidence=["conv-followup#msg-followup explicitly replaces the prior approach"],
    ) is True
    assert store.supersede_confirmed_decision(
        "decision-v1",
        superseded_by_decision_id="decision-v2",
        evidence=["conv-followup#msg-followup explicitly replaces the prior approach"],
    ) is False  # idempotent; no duplicate transition

    old = store.get_decision("decision-v1")
    assert old["status"] == "superseded"
    assert old["statement"] == original.statement
    assert old["source_conversation_id"] == original.source_conversation_id
    assert old["source_message_id"] == original.source_message_id
    assert old["evidence"] == original.evidence
    assert old["confirmed_by_user"] is True
    history = store.history("decision", "decision-v1")
    assert [item["event_type"] for item in history] == ["saved", "superseded"]
    assert history[-1]["payload"]["superseded_by_decision_id"] == "decision-v2"
    assert history[-1]["payload"]["evidence"]


def test_confirmed_decision_supersession_requires_confirmed_successor_and_evidence(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    store.save_decision(UserDecision(
        decision_id="decision-old", statement="Old confirmed choice", status="confirmed",
        confirmed_by_user=True, evidence=["conv-a#msg-a"],
    ))
    store.save_decision(UserDecision(
        decision_id="decision-pending", statement="Possible future choice", status="unverified",
        confirmed_by_user=False, evidence=["conv-b#msg-b"],
    ))
    with pytest.raises(ValueError, match="user-confirmed decision"):
        store.supersede_confirmed_decision(
            "decision-old", superseded_by_decision_id="decision-pending", evidence=["conv-b#msg-b"]
        )
    with pytest.raises(ValueError, match="non-empty evidence"):
        store.supersede_confirmed_decision(
            "decision-old", superseded_by_decision_id="decision-pending", evidence=[]
        )
    assert store.get_decision("decision-old")["status"] == "confirmed"


def test_verified_fact_is_persisted_with_technical_provenance_and_is_not_a_decision(tmp_path):
    database = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(database)
    fact = VerifiedFact(
        fact_id="fact-ci-1",
        subject="DGM-MAT installer build",
        statement="Windows executable build passed for the recorded commit.",
        scope="ci",
        source_type="workflow_run",
        source_ref="https://github.com/AndreVazao/DGM-MAT/actions/runs/48002322690",
        source_sha="a" * 40,
        observed_at="2026-12-08T06:30:20Z",
        verified_at="2026-12-14T10:00:00Z",
        verified_by="automation:github-actions",
        evidence=["workflow:48002322690", "commit:" + "a" * 40],
        confidence=1.0,
    )
    store.save_verified_fact(fact)
    store.save_verified_fact(fact)  # exact repeat is idempotent

    reopened = ConversationKnowledgeStore(database)
    saved = reopened.get_verified_fact("fact-ci-1")
    assert saved["scope"] == "ci"
    assert saved["source_type"] == "workflow_run"
    assert saved["source_sha"] == "a" * 40
    assert saved["evidence"] == ["workflow:48002322690", "commit:" + "a" * 40]
    assert reopened.list_verified_facts(scope="ci") == [saved]
    assert reopened.verified_fact_history("fact-ci-1")[0]["event_type"] == "recorded"
    assert reopened.summary()["verified_facts"] == 1
    assert reopened.summary()["decisions"] == 0


def test_verified_fact_rejects_conversation_sources_and_missing_technical_digest(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    base = dict(
        fact_id="fact-invalid",
        subject="DGM-MAT",
        statement="A fact without independent technical evidence",
        scope="repository",
        source_type="conversation",
        source_ref="conversation:chatgpt/123",
        observed_at="2026-12-14T10:00:00Z",
        verified_at="2026-12-14T10:01:00Z",
        verified_by="operator",
        evidence=["conversation:chatgpt/123#message:1"],
    )
    with pytest.raises(ValueError, match="technical evidence"):
        store.save_verified_fact(VerifiedFact(**base))

    base["source_type"] = "git_commit"
    with pytest.raises(ValueError, match="full commit or content SHA"):
        store.save_verified_fact(VerifiedFact(**base))


def test_verified_fact_is_immutable_and_new_observation_must_link_prior_fact(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    original = VerifiedFact(
        fact_id="fact-runtime-1",
        subject="DGM-MAT local API",
        statement="The local health endpoint returned healthy.",
        scope="runtime",
        source_type="runtime_probe",
        source_ref="mission:read-only-001",
        observed_at="2026-12-14T10:00:00Z",
        verified_at="2026-12-14T10:00:02Z",
        verified_by="operator",
        evidence=["mission:read-only-001#probe:/health"],
    )
    store.save_verified_fact(original)
    with pytest.raises(ValueError, match="immutable"):
        store.save_verified_fact(VerifiedFact(
            fact_id="fact-runtime-1",
            subject="DGM-MAT local API",
            statement="The local health endpoint failed.",
            scope="runtime",
            source_type="runtime_probe",
            source_ref="mission:read-only-002",
            observed_at="2026-12-14T10:02:00Z",
            verified_at="2026-12-14T10:02:02Z",
            verified_by="operator",
            evidence=["mission:read-only-002#probe:/health"],
        ))
    successor = VerifiedFact(
        fact_id="fact-runtime-2",
        subject="DGM-MAT local API",
        statement="A later read-only probe returned unavailable.",
        scope="runtime",
        source_type="runtime_probe",
        source_ref="mission:read-only-002",
        observed_at="2026-12-14T10:02:00Z",
        verified_at="2026-12-14T10:02:02Z",
        verified_by="operator",
        evidence=["mission:read-only-002#probe:/health"],
        supersedes=["fact-runtime-1"],
    )
    store.save_verified_fact(successor)
    assert store.get_verified_fact("fact-runtime-1")["statement"] == original.statement
    assert store.get_verified_fact("fact-runtime-2")["supersedes"] == ["fact-runtime-1"]
    assert len(store.list_verified_facts(scope="runtime")) == 2


def test_verified_fact_requires_valid_timestamps_evidence_and_bounded_queries(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    invalid = VerifiedFact(
        fact_id="fact-invalid-time",
        subject="Runtime",
        statement="Observed state",
        scope="runtime",
        source_type="runtime_probe",
        source_ref="mission:read-only-invalid",
        observed_at="not-a-date",
        verified_at="2026-12-14T10:00:00Z",
        verified_by="operator",
        evidence=["mission:read-only-invalid#probe:/health"],
    )
    with pytest.raises(ValueError, match="ISO-8601"):
        store.save_verified_fact(invalid)
    with pytest.raises(ValueError, match="between 1 and 500"):
        store.list_verified_facts(limit=0)


def test_verified_fact_scope_must_match_source_type_and_supersession_target(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match="scope must match"):
        store.save_verified_fact(VerifiedFact(
            fact_id="fact-wrong-scope",
            subject="DGM-MAT CI",
            statement="Workflow completed",
            scope="runtime",
            source_type="workflow_run",
            source_ref="https://github.com/AndreVazao/DGM-MAT/actions/runs/123",
            source_sha="b" * 40,
            observed_at="2026-12-14T10:00:00Z",
            verified_at="2026-12-14T10:01:00Z",
            verified_by="automation:github-actions",
            evidence=["workflow:123"],
        ))

    store.save_verified_fact(VerifiedFact(
        fact_id="fact-repository-1",
        subject="DGM-MAT main",
        statement="Main points to the recorded commit.",
        scope="repository",
        source_type="git_commit",
        source_ref="https://github.com/AndreVazao/DGM-MAT/commit/" + "c" * 40,
        source_sha="c" * 40,
        observed_at="2026-12-14T10:00:00Z",
        verified_at="2026-12-14T10:01:00Z",
        verified_by="operator",
        evidence=["commit:" + "c" * 40],
    ))
    with pytest.raises(ValueError, match="same subject and scope"):
        store.save_verified_fact(VerifiedFact(
            fact_id="fact-wrong-successor",
            subject="DGM-MAT runtime",
            statement="Runtime was observed.",
            scope="runtime",
            source_type="runtime_probe",
            source_ref="mission:read-only-003",
            observed_at="2026-12-14T10:02:00Z",
            verified_at="2026-12-14T10:02:02Z",
            verified_by="operator",
            evidence=["mission:read-only-003#probe:/health"],
            supersedes=["fact-repository-1"],
        ))


def test_verified_fact_timestamps_are_normalized_to_utc(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    store.save_verified_fact(VerifiedFact(
        fact_id="fact-offset-time",
        subject="DGM-MAT main",
        statement="Commit evidence was inspected.",
        scope="repository",
        source_type="git_commit",
        source_ref="https://github.com/AndreVazao/DGM-MAT/commit/" + "d" * 40,
        source_sha="d" * 40,
        observed_at="2026-12-14T11:00:00+01:00",
        verified_at="2026-12-14T11:01:00+01:00",
        verified_by="operator",
        evidence=["commit:" + "d" * 40],
    ))
    saved = store.get_verified_fact("fact-offset-time")
    assert saved["observed_at"] == "2026-12-14T10:00:00.000000Z"
    assert saved["verified_at"] == "2026-12-14T10:01:00.000000Z"


def _valid_runtime_fact(**overrides):
    values = dict(fact_id="fact-runtime-valid", subject="DGM-MAT local API",
        statement="A read-only health probe returned HTTP 200.", scope="runtime",
        source_type="runtime_probe", source_ref="mission:read-only-valid-001",
        observed_at="2026-12-14T09:00:00Z", verified_at="2026-12-14T09:00:01Z",
        verified_by="operator", evidence=["mission:read-only-valid-001#probe:/health"])
    values.update(overrides)
    return VerifiedFact(**values)


def test_verified_fact_rejects_provenance_laundering_and_unbound_sources(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    sha = "e" * 40
    with pytest.raises(ValueError, match="source_ref must identify"):
        store.save_verified_fact(VerifiedFact(
            fact_id="fact-laundered-chat", subject="DGM-MAT", statement="Conversation claim",
            scope="repository", source_type="git_commit", source_ref="conversation:chatgpt/123",
            source_sha=sha, observed_at="2026-12-14T09:00:00Z", verified_at="2026-12-14T09:00:01Z",
            verified_by="operator", evidence=["conversation:chatgpt/123#message:1", "commit:" + sha]))
    with pytest.raises(ValueError, match="bind the run"):
        store.save_verified_fact(VerifiedFact(
            fact_id="fact-unbound-run", subject="DGM-MAT CI", statement="Workflow passed",
            scope="ci", source_type="workflow_run",
            source_ref="https://github.com/AndreVazao/DGM-MAT/actions/runs/98765", source_sha=sha,
            observed_at="2026-12-14T09:00:00Z", verified_at="2026-12-14T09:00:01Z",
            verified_by="automation:github-actions", evidence=["workflow:98765"]))


@pytest.mark.parametrize("bad_sha", ["z" * 40, "z" * 64, "a" * 39, "a" * 65, "not-a-sha"])
def test_verified_fact_rejects_invalid_sha_for_runtime_source(tmp_path, bad_sha):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match="source_sha must be a full"):
        store.save_verified_fact(_valid_runtime_fact(source_sha=bad_sha))


@pytest.mark.parametrize("bad_value", ["workflow:123", "", None, ["ok", 3]])
def test_verified_fact_requires_evidence_list_of_nonempty_strings(tmp_path, bad_value):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match=r"evidence must be a non-empty list\[str\]"):
        store.save_verified_fact(_valid_runtime_fact(evidence=bad_value))


@pytest.mark.parametrize("bad_value", [True, False, "0.5", "1", None, float("nan"), float("inf")])
def test_verified_fact_confidence_requires_finite_numeric_not_bool(tmp_path, bad_value):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match="confidence must be"):
        store.save_verified_fact(_valid_runtime_fact(confidence=bad_value))


@pytest.mark.parametrize("bad_limit", [True, False, "10", 1.5, None, 0, 501])
def test_verified_fact_query_limit_requires_integer(tmp_path, bad_limit):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match="limit must be an integer"):
        store.list_verified_facts(limit=bad_limit)


@pytest.mark.parametrize("bad_supersedes", ["fact-runtime-1", ["fact-runtime-1", 3], None])
def test_verified_fact_supersedes_requires_list_of_strings(tmp_path, bad_supersedes):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match=r"supersedes must be a list\[str\]"):
        store.save_verified_fact(_valid_runtime_fact(supersedes=bad_supersedes))


def test_verified_fact_rejects_missing_duplicate_self_and_early_supersession(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    predecessor = _valid_runtime_fact(fact_id="fact-runtime-predecessor",
        observed_at="2026-12-14T08:00:00Z", verified_at="2026-12-14T08:00:01Z")
    store.save_verified_fact(predecessor)
    with pytest.raises(ValueError, match="does not exist"):
        store.save_verified_fact(_valid_runtime_fact(fact_id="fact-missing", supersedes=["missing-fact"]))
    with pytest.raises(ValueError, match="unique prior"):
        store.save_verified_fact(_valid_runtime_fact(fact_id="fact-duplicate",
            supersedes=[predecessor.fact_id, predecessor.fact_id]))
    with pytest.raises(ValueError, match="unique prior"):
        store.save_verified_fact(_valid_runtime_fact(fact_id="fact-self", supersedes=["fact-self"]))
    with pytest.raises(ValueError, match="cannot precede its predecessor"):
        store.save_verified_fact(_valid_runtime_fact(fact_id="fact-early-successor",
            observed_at="2026-12-14T07:59:59Z", verified_at="2026-12-14T08:00:00Z",
            supersedes=[predecessor.fact_id]))


@pytest.mark.parametrize("field,value", [
    ("observed_at", "2026-12-14T09:00:00"),
    ("verified_at", "2026-12-14T09:00:01"),
])
def test_verified_fact_rejects_naive_timestamps(tmp_path, field, value):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match="explicit timezone"):
        store.save_verified_fact(_valid_runtime_fact(**{field: value}))


def test_verified_fact_rejects_future_timestamps(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match="cannot be in the future"):
        store.save_verified_fact(_valid_runtime_fact(
            observed_at="2999-01-01T00:00:00Z", verified_at="2999-01-01T00:00:01Z"))


def test_verified_fact_normalizes_sha_case_and_fixed_timestamp_precision(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    sha = "F" * 40
    fact = VerifiedFact(fact_id="fact-normalized", subject="DGM-MAT", statement="Commit checked",
        scope="repository", source_type="git_commit",
        source_ref="https://github.com/AndreVazao/DGM-MAT/commit/" + sha, source_sha=sha,
        observed_at="2026-12-14T09:00:00Z", verified_at="2026-12-14T09:00:01Z",
        verified_by="operator", evidence=["commit:" + sha.lower()])
    store.save_verified_fact(fact)
    assert store.get_verified_fact(fact.fact_id)["source_sha"] == sha.lower()
    store.save_verified_fact(VerifiedFact(**{**fact.__dict__, "source_sha": sha.lower()}))
    assert len(store.verified_fact_history(fact.fact_id)) == 1
    assert store.get_verified_fact(fact.fact_id)["observed_at"] == "2026-12-14T09:00:00.000000Z"


def test_verified_fact_ordering_is_stable_within_same_second(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    early = _valid_runtime_fact(fact_id="fact-order-early",
        observed_at="2026-12-14T09:00:00.100000Z", verified_at="2026-12-14T09:00:00.200000Z")
    late = _valid_runtime_fact(fact_id="fact-order-late",
        observed_at="2026-12-14T09:00:00.900000Z", verified_at="2026-12-14T09:00:00.950000Z")
    store.save_verified_fact(early)
    store.save_verified_fact(late)
    assert [item["fact_id"] for item in store.list_verified_facts()] == [late.fact_id, early.fact_id]


def test_verified_fact_accepts_file_snapshot_and_test_run_with_bound_evidence(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    sha = "f" * 40
    store.save_verified_fact(VerifiedFact(fact_id="fact-file", subject="config",
        statement="Snapshot recorded", scope="repository", source_type="file_snapshot",
        source_ref="file:config/settings.toml", source_sha=sha,
        observed_at="2026-12-14T09:00:00Z", verified_at="2026-12-14T09:00:01Z",
        verified_by="operator", evidence=["file:config/settings.toml", "sha256:" + sha]))
    store.save_verified_fact(VerifiedFact(fact_id="fact-test", subject="unit suite",
        statement="Test run passed", scope="test", source_type="test_run",
        source_ref="test-run:pytest-20261214-001", source_sha=sha,
        observed_at="2026-12-14T09:00:00Z", verified_at="2026-12-14T09:00:01Z",
        verified_by="automation:pytest", evidence=["test-run:pytest-20261214-001", "commit:" + sha]))
    assert store.get_verified_fact("fact-file") is not None
    assert store.get_verified_fact("fact-test") is not None


def _save_expect_immutable(store, fact):
    try:
        store.save_verified_fact(fact)
    except ValueError as exc:
        assert "immutable" in str(exc)
        return "immutable"
    raise AssertionError("mutation must be rejected")


def test_verified_fact_concurrent_identical_writes_are_idempotent_and_mutations_rejected(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    fact = _valid_runtime_fact(fact_id="fact-concurrent")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(store.save_verified_fact, [fact] * 16))
    assert results == [None] * 16
    assert len(store.verified_fact_history(fact.fact_id)) == 1
    changed = VerifiedFact(**{**fact.__dict__, "statement": "Mutated concurrently"})
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(lambda _: _save_expect_immutable(store, changed), range(4)))
    assert outcomes == ["immutable"] * 4


def test_knowledge_store_upgrades_legacy_schema_and_fails_closed_on_incompatible_table(tmp_path):
    import sqlite3
    database = tmp_path / "legacy.sqlite3"
    legacy = ConversationKnowledgeStore(database)
    legacy.save_intent(UserIntent(intent_id="legacy-intent", statement="Preserve me"))
    with sqlite3.connect(database) as db:
        db.execute("DROP TABLE verified_fact_history")
        db.execute("DROP TABLE verified_facts")
        db.execute("PRAGMA user_version=1")
    upgraded = ConversationKnowledgeStore(database)
    assert upgraded.get_intent("legacy-intent")["statement"] == "Preserve me"
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
    incompatible = tmp_path / "incompatible.sqlite3"
    with sqlite3.connect(incompatible) as db:
        db.execute("CREATE TABLE verified_facts (fact_id TEXT PRIMARY KEY, statement TEXT)")
        db.execute("PRAGMA user_version=1")
    with pytest.raises(RuntimeError, match="incompatible verified_facts schema"):
        ConversationKnowledgeStore(incompatible)


def test_verified_fact_rejects_sha_that_does_not_match_commit_reference(tmp_path):
    store = ConversationKnowledgeStore(tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match="same source_sha"):
        store.save_verified_fact(VerifiedFact(
            fact_id="fact-sha-mismatch", subject="DGM-MAT", statement="Wrong digest",
            scope="repository", source_type="git_commit",
            source_ref="https://github.com/AndreVazao/DGM-MAT/commit/" + "a" * 40,
            source_sha="b" * 40, observed_at="2026-12-14T09:00:00Z",
            verified_at="2026-12-14T09:00:01Z", verified_by="operator",
            evidence=["commit:" + "b" * 40]))
