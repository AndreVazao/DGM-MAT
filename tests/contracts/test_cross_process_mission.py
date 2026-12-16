import os
import subprocess
import sys
from core.autonomy.mission_engine import MissionEngine
from core.storage.database import SessionLocal
from core.storage.models import ActionRecord


def test_mission_created_in_one_process_is_executed_in_another():
    engine = MissionEngine()
    # Use a platform-independent registered read-only executor: the
    # system_summary diagnostic requires PowerShell, which is unavailable
    # on Linux CI, so it cannot prove durable cross-process execution there.
    mission = engine.create_mission(
        "show architecture summary",
        "Cross-process contract lifecycle through the registered read-only executor",
    )
    assert mission.metadata["executor_readiness"]["status"] == "READY"
    assert mission.metadata["executor_readiness"]["handler"] == "architecture_summary"
    action_id = mission.metadata["action_id"]
    child_code = r'''
import os, sys, time
sys.path.insert(0, os.environ["DGM_ROOT"])
sys.path.insert(0, os.environ["DGM_CONTRACTS"])
from core.autonomy.mission_engine import MissionEngine
from core.storage.database import SessionLocal
from core.storage.models import ActionRecord
engine = MissionEngine()
mission_id = os.environ["MISSION_ID"]
assert mission_id in engine.active_missions
queue = engine.action_queue
queue.approve(int(os.environ["ACTION_ID"]), operator="cross_process_test")
queue.start_consumer()
try:
    deadline = time.time() + 15
    while time.time() < deadline:
        with SessionLocal() as session:
            action = session.get(ActionRecord, int(os.environ["ACTION_ID"]))
            if action and action.status == "COMPLETED":
                break
        time.sleep(0.25)
    else:
        raise AssertionError("durable action was not completed")
finally:
    queue.stop_consumer()
'''
    env = os.environ.copy()
    env["DGM_ROOT"] = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    # The command executor defaults to Windows-only roots; this cross-process
    # integration test runs on Linux and must explicitly authorize its temp checkout.
    env["DGM_COMMAND_ALLOWED_ROOTS"] = env["DGM_ROOT"]
    env["DGM_CONTRACTS"] = os.path.join(os.path.dirname(env["DGM_ROOT"]), "DGM-Contracts", "src")
    env["MISSION_ID"] = mission.mission_id
    env["ACTION_ID"] = str(action_id)
    completed = subprocess.run([sys.executable, "-c", child_code], env=env, capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stdout + "\n" + completed.stderr
    with SessionLocal() as session:
        action = session.get(ActionRecord, action_id)
        assert action.status == "COMPLETED"


def test_mission_without_registered_executor_fails_closed_with_reason():
    engine = MissionEngine()
    mission = engine.create_mission(
        "recover conversations from the AI assistants",
        "Cross-process contract: no conversation-recovery executor is registered",
    )

    assert mission.status.value == "WAITING_FOR_CAPABILITY"
    assert mission.metadata["executor_readiness"]["status"] == "WAITING_FOR_CAPABILITY"
    assert mission.metadata["executor_readiness"]["reason_code"] == "NO_REGISTERED_EXECUTOR"
    assert "No executable handler is registered" in mission.metadata["executor_readiness"]["reason"]
    assert mission.metadata["approval_blocked"] is True
    assert "action_id" not in mission.metadata
    assert not any(
        action.get("payload", {}).get("mission_id") == mission.mission_id
        for action in engine.action_queue.list_mission_execution_actions()
    )
