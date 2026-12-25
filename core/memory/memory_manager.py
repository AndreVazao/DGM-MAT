from typing import Any, Dict, Optional

from core.memory.memory_engine import MemoryEngine
from core.memory.memory_store import MemoryStore


class MemoryManager:
    def __init__(self):
        self.engine = MemoryEngine()
        self.store = MemoryStore()

    def store_memory(self, domain: str, content: Dict[str, Any], importance: float = 0.5, *, project_id: Optional[str] = None):
        return self.engine.store_memory(domain, content, importance, project_id=project_id)

    def search_memory(self, query: str, domain: Optional[str] = None, *, project_id: Optional[str] = None, limit: int = 20) -> Dict[str, Any]:
        return self.engine.search_memory(query, domain, project_id=project_id, limit=limit)

    def consolidate(self):
        return self.engine.consolidate()


memory_manager = MemoryManager()

__all__ = ["MemoryManager", "memory_manager"]
