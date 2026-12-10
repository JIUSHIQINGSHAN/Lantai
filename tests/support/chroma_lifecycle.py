"""Ownership boundary for real Chroma clients created by one test."""

import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from functools import wraps

import pytest
from chromadb.api.client import Client


@contextmanager
def owned_chroma_clients() -> Iterator[None]:
    owned: list[Client] = []
    original_init = Client.__init__
    vector_module = sys.modules.get("lantai.storage.vector_store")
    previous_store = getattr(vector_module, "_store", None)

    @wraps(original_init)
    def tracked_init(client, *args, **kwargs):
        original_init(client, *args, **kwargs)
        owned.append(client)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Client, "__init__", tracked_init)
            yield
    finally:
        vector_module = sys.modules.get("lantai.storage.vector_store")
        current = getattr(vector_module, "_store", None)
        if any(getattr(current, "_client", None) is client for client in owned):
            vector_module._store = previous_store
        # ExitStack still closes the remaining clients when one close fails.
        with ExitStack() as cleanup:
            for client in owned:
                cleanup.callback(client.close)
