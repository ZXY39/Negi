from g3ku.agent.tools.memory_search import MemorySearchTool


def build(runtime):
    manager = getattr(runtime.services, "memory_manager", None)
    if manager is None:
        return None
    return MemorySearchTool(manager=manager)
