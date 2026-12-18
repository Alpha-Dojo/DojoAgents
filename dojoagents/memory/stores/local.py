"""Explicit local composition root. Hosts import only the public protocols."""

from __future__ import annotations

from .current import LocalCurrentItems
from .local_store import LocalMemoryStore


class LocalBackend(LocalMemoryStore):
    def __init__(self, root="~/.dojo/memory/v1", *, indexed=True, authorize=None):
        super().__init__(root, indexed=indexed)
        self.authorize = authorize

    def current_items(self, scope):
        if self.authorize is None:
            raise PermissionError("local knowledge requires explicit authorization")
        return LocalCurrentItems(self, scope, self.authorize)
