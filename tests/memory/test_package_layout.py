import ast
from pathlib import Path

from dojoagents.memory import interfaces


def test_interfaces_do_not_import_implementations():
    for path in Path(interfaces.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                assert node.level <= 1 and "implementations" not in (node.module or "")
            elif isinstance(node, ast.Import):
                assert all("implementations" not in item.name for item in node.names)


def test_flat_imports_preserve_class_identity():
    from dojoagents.memory import PersonalLayers
    from dojoagents.memory.jobs import ManagedHandoff
    from dojoagents.memory.layers import Evidence
    from dojoagents.memory.store import MemoryStore
    from dojoagents.memory.jobs import ManagedHandoff as Implementation
    from dojoagents.memory.layers import PersonalLayers as Layers

    assert PersonalLayers is Layers
    assert ManagedHandoff is Implementation
    assert Evidence is interfaces.Evidence
    assert MemoryStore is interfaces.MemoryStore
