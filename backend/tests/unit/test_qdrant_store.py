"""QdrantStore against qdrant-client's in-process (``:memory:``) mode.

Guards against qdrant-client API removals: ``AsyncQdrantClient.search`` no
longer exists, so the adapter must go through ``query_points``.
"""

from __future__ import annotations

import pytest

qdrant_client = pytest.importorskip("qdrant_client")

from noesis.database.qdrant import QdrantStore, VectorPoint


async def test_upsert_search_scroll_count_delete() -> None:
    store = QdrantStore(qdrant_client.AsyncQdrantClient(location=":memory:"), collection_prefix="t")
    full = await store.ensure_collection("docs", dims=3)
    assert full == "t_docs"

    inserted = await store.upsert_points(
        "docs",
        points=[
            VectorPoint(id="00000000-0000-0000-0000-000000000001", vector=[1.0, 0.0, 0.0], payload={"k": "a"}),
            VectorPoint(id="00000000-0000-0000-0000-000000000002", vector=[0.0, 1.0, 0.0], payload={"k": "b"}),
        ],
    )
    assert inserted == 2
    assert await store.count("docs") == 2

    hits = await store.search("docs", query_vector=[0.9, 0.1, 0.0], top_k=1, with_vectors=True)
    assert [h.payload["k"] for h in hits] == ["a"]
    assert hits[0].score > 0.9
    assert hits[0].vector is not None and len(hits[0].vector) == 3

    filtered = await store.search(
        "docs",
        query_vector=[0.9, 0.1, 0.0],
        filter={"must": [{"key": "k", "match": {"value": "b"}}]},
    )
    assert [h.payload["k"] for h in filtered] == ["b"]

    assert len(await store.scroll("docs")) == 2
    assert await store.delete_points("docs", point_ids=["00000000-0000-0000-0000-000000000001"]) == 1
    assert await store.count("docs") == 1
