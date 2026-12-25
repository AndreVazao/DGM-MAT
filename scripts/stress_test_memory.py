import argparse
import time

from core.memory.memory_engine import MemoryEngine
from core.memory.consolidation_engine import MemoryConsolidationEngine
from core.observability.logger import dgm_logger


def run_stress_test(project_id: str, count: int = 1000):
    if not project_id or not project_id.strip():
        raise ValueError("An explicit project_id is required for the memory stress test")
    engine = MemoryEngine()
    consolidator = MemoryConsolidationEngine()

    dgm_logger.info(f"STRESS TEST: Creating {count} memories in project {project_id}...")
    for i in range(count):
        engine.store_memory(
            "semantic", {"concept": f"concept_{i % 100}", "value": i},
            importance=0.1, project_id=project_id,
        )

    dgm_logger.info("STRESS TEST: Running the separate consolidation engine...")
    start = time.time()
    consolidator.consolidate()
    end = time.time()
    dgm_logger.info(f"STRESS TEST: Consolidation took {end - start:.2f}s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Project-scoped DGM-MAT memory stress test")
    parser.add_argument("--project-id", required=True, help="Explicit project/repository identifier")
    parser.add_argument("--count", type=int, default=1000)
    args = parser.parse_args()
    run_stress_test(args.project_id, args.count)
