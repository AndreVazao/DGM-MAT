import os

import pytest

from core.autonomy.mission_engine import MissionEngine
from core.autonomy.mission_intent_router import classify_mission_intent
from core.autonomy.mission_models import MissionStatus
from core.operations.command_executor import CommandExecutor

# A drive-less "/test-bin/..." is absolute on POSIX but not on Windows, where
# the hardened resolver rightly rejects it. Use a platform-absolute fake bin
# outside both the repo cwd and the tmp allowed root.
_FAKE_BIN = "C:/test-bin" if os.name == "nt" else "/test-bin"


@pytest.mark.parametrize(
    ("goal", "expected_intent"),
    [
        ("show system summary", "system_summary"),
        ("show active AI engines", "engines_inventory"),
        ("check Ollama status", "ollama_status"),
        ("check Claude Code version", "claude_status"),
    ],
)
def test_read_only_diagnostic_intents_are_explicitly_allowlisted(goal, expected_intent):
    decision = classify_mission_intent(goal)

    assert decision.intent == expected_intent
    assert decision.supported is True
    assert decision.requires_approval is False


def test_claude_code_task_request_is_not_misclassified_as_a_version_check():
    decision = classify_mission_intent("I want to use Claude Code for this task")

    assert decision.intent == "unsupported"
    assert decision.supported is False
    assert decision.requires_approval is True


def test_mutating_clause_prevents_read_only_auto_approval():
    decision = classify_mission_intent("check Ollama status and install updates")

    assert decision.intent == "unsupported"
    assert decision.supported is False
    assert decision.requires_approval is True


def _mission_queue_actions(engine, mission):
    return [
        action
        for action in engine.action_queue.list_mission_execution_actions()
        if action.get("payload", {}).get("mission_id") == mission.mission_id
    ]


def _make_test_engine(tmp_path, monkeypatch):
    engine = MissionEngine()
    engine.missions_path = tmp_path
    engine.command_executor.allowed_roots = (tmp_path.resolve(),)
    monkeypatch.setattr(
        engine.command_executor,
        "which",
        lambda name: f"{_FAKE_BIN}/{name}" if name in {"powershell", "pwsh", "ollama", "claude"} else None,
    )
    monkeypatch.setattr(engine, "_sync_state", lambda mission: None)
    monkeypatch.setattr(engine, "_emit_mission_result", lambda mission, result: None)
    monkeypatch.setattr(engine, "_record_execution_observation", lambda mission, result, status: None)
    return engine


def test_system_summary_mission_executes_fixed_command_and_persists_result(tmp_path, monkeypatch):
    engine = _make_test_engine(tmp_path, monkeypatch)
    from core.conversation_intelligence import verified_fact_consumer
    from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
    knowledge_path = tmp_path / "verified-facts.sqlite3"
    monkeypatch.setattr(verified_fact_consumer, "verified_fact_database_path", lambda: knowledge_path)

    calls = []

    def fake_execute(command_id, *, readiness=None):
        calls.append(command_id)
        return {
            "schema": "dgm-mat.command-result.v1",
            "command_id": command_id,
            "risk": "READ",
            "status": "passed",
            "returncode": 0,
            "stdout": '{"OS":"Windows","PowerShell":"7.5","Computer":"TEST-PC"}',
            "stderr": "",
            "duration_ms": 4,
            "elevated": False,
        }

    monkeypatch.setattr(engine.command_executor, "execute", fake_execute)
    mission = engine.create_mission("show system summary", "Read-only end-to-end diagnostic")

    action = engine.action_queue.get_action(mission.metadata["action_id"])
    assert mission.status is MissionStatus.QUEUED
    assert action["status"] == "APPROVED"
    assert action["is_approved"] is True

    result = engine._handle_queue_execution({"mission_id": mission.mission_id})

    assert calls == ["system.summary"]
    assert mission.status is MissionStatus.COMPLETED
    assert result["status"] == "completed"
    assert result["handler"] == "system_summary"
    assert result["command_id"] == "system.summary"
    assert result["read_only"] is True
    assert result["elevated"] is False
    assert "TEST-PC" in result["output"]
    assert mission.metadata["result"]["command_id"] == "system.summary"
    facts = ConversationKnowledgeStore(knowledge_path).list_verified_facts(scope="runtime")
    assert len(facts) == 1
    assert facts[0]["subject"] == f"mission:{mission.mission_id}"



def test_malformed_executor_evidence_envelope_never_finishes_as_completed(tmp_path, monkeypatch):
    engine = _make_test_engine(tmp_path, monkeypatch)

    def fake_execute(command_id, *, readiness=None):
        return {
            "schema": "dgm-mat.command-result.v1",
            "command_id": "claude.status",
            "risk": "WRITE",
            "status": "passed",
            "returncode": 0,
            "stdout": "not a valid system summary",
            "stderr": "",
            "duration_ms": 4,
            "elevated": True,
        }

    monkeypatch.setattr(engine.command_executor, "execute", fake_execute)
    mission = engine.create_mission("show system summary", "Malformed executor envelope test")

    with pytest.raises(RuntimeError, match="Mission execution failed"):
        engine._handle_queue_execution({"mission_id": mission.mission_id})

    assert mission.status is MissionStatus.FAILED
    assert mission.metadata.get("completed_at")
    assert mission.metadata.get("result", {}).get("status") == "failed"


@pytest.mark.parametrize(
    ("command_status", "returncode"),
    [
        ("unavailable", 127),
        ("failed", 1),
        ("timeout", None),
    ],
)
def test_diagnostic_failure_never_finishes_mission_as_completed(
    tmp_path, monkeypatch, command_status, returncode
):
    engine = _make_test_engine(tmp_path, monkeypatch)

    def fake_execute(command_id, *, readiness=None):
        return {
            "schema": "dgm-mat.command-result.v1",
            "command_id": command_id,
            "risk": "READ",
            "status": command_status,
            "returncode": returncode,
            "stdout": "",
            "stderr": "diagnostic unavailable in test",
            "duration_ms": 4,
            "elevated": False,
        }

    monkeypatch.setattr(engine.command_executor, "execute", fake_execute)
    mission = engine.create_mission("check Ollama status", "Failure-path diagnostic test")

    with pytest.raises(RuntimeError, match="Mission execution failed"):
        engine._handle_queue_execution({"mission_id": mission.mission_id})

    assert mission.status is MissionStatus.FAILED
    assert mission.status is not MissionStatus.COMPLETED
    assert mission.metadata.get("completed_at")
    assert mission.metadata.get("result", {}).get("status") == "failed"


def test_diagnostic_readiness_checks_command_without_running_it(tmp_path):
    calls = []
    executor = CommandExecutor(
        allowed_roots=[tmp_path],
        which=lambda name: f"{_FAKE_BIN}/{name}" if name in {"powershell", "pwsh"} else None,
        runner=lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    readiness = executor.readiness("system.summary")

    assert readiness["status"] == "READY"
    assert readiness["allowed_root_available"] is True
    assert readiness["executable"] == "powershell"
    assert calls == []


def test_system_summary_waits_when_power_shell_is_missing(tmp_path, monkeypatch):
    engine = _make_test_engine(tmp_path, monkeypatch)
    monkeypatch.setattr(engine.command_executor, "which", lambda name: None)

    mission = engine.create_mission("show system summary", "PowerShell missing readiness regression")

    assert mission.status is MissionStatus.WAITING_FOR_CAPABILITY
    assert mission.metadata["executor_readiness"]["reason_code"] == "COMMAND_UNAVAILABLE"
    assert "PowerShell" in mission.metadata["executor_readiness"]["reason"]
    assert mission.metadata["approval_blocked"] is True
    assert "action_id" not in mission.metadata
    assert not _mission_queue_actions(engine, mission)


def test_system_summary_waits_when_allowed_root_is_missing(tmp_path, monkeypatch):
    engine = _make_test_engine(tmp_path, monkeypatch)
    engine.command_executor.allowed_roots = ((tmp_path / "not-created").resolve(),)

    mission = engine.create_mission("show system summary", "Allowed root missing readiness regression")

    assert mission.status is MissionStatus.WAITING_FOR_CAPABILITY
    assert mission.metadata["executor_readiness"]["reason_code"] == "ALLOWED_ROOT_UNAVAILABLE"
    assert "No configured allowed root exists" in mission.metadata["executor_readiness"]["reason"]
    assert mission.metadata["approval_blocked"] is True
    assert "action_id" not in mission.metadata
    assert not _mission_queue_actions(engine, mission)


def test_system_summary_is_queued_and_auto_approved_when_prerequisites_exist(tmp_path, monkeypatch):
    engine = _make_test_engine(tmp_path, monkeypatch)

    mission = engine.create_mission("show system summary", "Available executor readiness regression")

    action = engine.action_queue.get_action(mission.metadata["action_id"])
    assert mission.status is MissionStatus.QUEUED
    assert mission.metadata["executor_readiness"]["status"] == "READY"
    assert mission.metadata["executor_readiness"]["command_readiness"]["allowed_root_available"] is True
    assert action["status"] == "APPROVED"
    assert action["is_approved"] is True


@pytest.mark.parametrize(
    ("goal", "missing_executable", "reason_fragment"),
    [
        ("show system summary", "powershell", "PowerShell"),
        ("show active AI engines", "powershell", "PowerShell"),
        ("check Ollama status", "ollama", "ollama"),
        ("check Claude Code version", "claude", "claude"),
    ],
)
def test_each_host_diagnostic_waits_when_its_executable_is_missing(
    tmp_path, monkeypatch, goal, missing_executable, reason_fragment
):
    engine = _make_test_engine(tmp_path, monkeypatch)
    monkeypatch.setattr(
        engine.command_executor,
        "which",
        lambda name: None if name in {missing_executable, "pwsh"} else f"{_FAKE_BIN}/{name}",
    )

    mission = engine.create_mission(goal, "Missing executable readiness matrix")

    assert mission.status is MissionStatus.WAITING_FOR_CAPABILITY
    assert mission.metadata["executor_readiness"]["reason_code"] == "COMMAND_UNAVAILABLE"
    assert reason_fragment in mission.metadata["executor_readiness"]["reason"]
    assert mission.metadata["approval_blocked"] is True
    assert "action_id" not in mission.metadata
    assert not _mission_queue_actions(engine, mission)


@pytest.mark.parametrize(
    "goal",
    [
        "show system summary",
        "show active AI engines",
        "check Ollama status",
        "check Claude Code version",
    ],
)
def test_each_host_diagnostic_waits_when_allowed_root_is_missing(
    tmp_path, monkeypatch, goal
):
    engine = _make_test_engine(tmp_path, monkeypatch)
    engine.command_executor.allowed_roots = ((tmp_path / "not-created").resolve(),)

    mission = engine.create_mission(goal, "Missing allowed root readiness matrix")

    assert mission.status is MissionStatus.WAITING_FOR_CAPABILITY
    assert mission.metadata["executor_readiness"]["reason_code"] == "ALLOWED_ROOT_UNAVAILABLE"
    assert mission.metadata["approval_blocked"] is True
    assert "action_id" not in mission.metadata
    assert not _mission_queue_actions(engine, mission)


@pytest.mark.parametrize(
    "goal",
    [
        "show system summary",
        "show active AI engines",
        "check Ollama status",
        "check Claude Code version",
    ],
)
def test_each_host_diagnostic_is_ready_when_executable_and_root_exist(
    tmp_path, monkeypatch, goal
):
    engine = _make_test_engine(tmp_path, monkeypatch)

    mission = engine.create_mission(goal, "Available host diagnostic readiness matrix")

    action = engine.action_queue.get_action(mission.metadata["action_id"])
    assert mission.status is MissionStatus.QUEUED
    assert mission.metadata["executor_readiness"]["status"] == "READY"
    assert mission.metadata["executor_readiness"]["command_readiness"]["allowed_root_available"] is True
    assert action["status"] == "APPROVED"
    assert action["is_approved"] is True
