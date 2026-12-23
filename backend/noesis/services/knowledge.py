"""Persistent knowledge base: documents → chunks → hybrid retrieval, plus memory.

Storage is the relational database (SQLite on a laptop/Jetson, Postgres in a
server deployment): no vector database is required.  Retrieval fuses

* BM25 over the user's chunks (keyword precision; always available), and
* cosine similarity over chunk embeddings (semantic recall; only when an
  embedding model is configured, e.g. Ollama ``nomic-embed-text``)

with Reciprocal Rank Fusion (:class:`noesis.rag.pipeline.HybridSearch`).  Each
hit carries its citation (document, chunk index, character span).

Long-term memory (``memories`` table) uses the same retrieval and adds an
importance + recency prior, so agents recall what matters and what is fresh.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections import OrderedDict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select

from noesis.database.models import Document as ORMDocument
from noesis.database.models import DocumentChunk as ORMChunk
from noesis.database.models import Memory as ORMMemory
from noesis.database.sql import session_scope
from noesis.logging import get_logger
from noesis.rag.pipeline import Chunker, Citation, Fragment, FragmentStore, HybridSearch, ParsedDocument, ParserRegistry

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.engine import CursorResult

log = get_logger(__name__)

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
EMBED_BATCH = 16
EMBED_TIMEOUT_S = 120.0
QUERY_CACHE_SIZE = 256


def _uuid(raw: str | UUID | None) -> UUID | None:
    if raw is None or raw == "":
        return None
    try:
        return raw if isinstance(raw, UUID) else UUID(str(raw))
    except ValueError:
        return None


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class KnowledgeService:
    """Documents, chunks and memories for one deployment."""

    def __init__(self, *, embedder: Any = None, chunker: Chunker | None = None) -> None:
        self._embedder = embedder
        self._chunker = chunker or Chunker(chars_per_chunk=1000, overlap_chars=150)
        self._parsers = ParserRegistry()
        # Query vectors by (model, text).  One question is embedded by several
        # callers (memory recall, document grounding, the research agent), and
        # on a small board each embedding is a round trip to the model server.
        self._query_vectors: OrderedDict[tuple[str | None, str], list[float]] = OrderedDict()

    # -- embeddings ---------------------------------------------------------

    def set_embedder(self, embedder: Any) -> None:
        self._embedder = embedder
        self._query_vectors.clear()

    async def _embed_query(self, query: str) -> list[float] | None:
        """Vector for a search query, remembered for the most recent ``QUERY_CACHE_SIZE`` queries."""
        key = (self.embedding_model, query)
        hit = self._query_vectors.get(key)
        if hit is not None:
            self._query_vectors.move_to_end(key)
            return hit
        vectors = await self._embed([query])
        if not vectors:
            return None
        self._query_vectors[key] = vectors[0]
        while len(self._query_vectors) > QUERY_CACHE_SIZE:
            self._query_vectors.popitem(last=False)
        return vectors[0]

    @property
    def embedding_model(self) -> str | None:
        return getattr(self._embedder, "model", None) if self._embedder is not None else None

    async def _embed(self, texts: list[str]) -> list[list[float]] | None:
        if self._embedder is None or not texts:
            return None
        out: list[list[float]] = []
        try:
            for i in range(0, len(texts), EMBED_BATCH):
                batch = await asyncio.wait_for(self._embedder.embed(texts[i : i + EMBED_BATCH]), timeout=EMBED_TIMEOUT_S)
                out.extend(list(e.vector) if hasattr(e, "vector") else list(e) for e in batch)
        except Exception as exc:
            log.warning("knowledge.embed_failed", error=str(exc)[:200])
            return None
        return out if len(out) == len(texts) else None

    # -- documents ----------------------------------------------------------

    def parse(self, raw: bytes, *, filename: str | None, mime_type: str | None) -> ParsedDocument:
        parser = self._parsers.pick(mime_type=mime_type, filename=filename)
        return parser.parse(raw, hint_filename=filename)

    async def ingest_bytes(self, *, user_id: str | UUID, raw: bytes, filename: str, mime_type: str | None) -> dict[str, Any]:
        if len(raw) > MAX_UPLOAD_BYTES:
            raise ValueError(f"file too large ({len(raw)} bytes; limit {MAX_UPLOAD_BYTES})")
        parsed = await asyncio.to_thread(self.parse, raw, filename=filename, mime_type=mime_type)
        return await self._store(
            user_id=user_id,
            parsed=parsed,
            title=parsed.title or filename,
            source_uri=f"upload://{filename}",
            mime=parsed.mime_type or mime_type or "application/octet-stream",
            size=len(raw),
        )

    async def ingest_text(self, *, user_id: str | UUID, title: str, text: str, source_uri: str | None = None) -> dict[str, Any]:
        parsed = ParsedDocument(title=title, content=text.replace("\r\n", "\n"), mime_type="text/plain", source_url=source_uri)
        return await self._store(
            user_id=user_id,
            parsed=parsed,
            title=title,
            source_uri=source_uri or "text://inline",
            mime="text/plain",
            size=len(text.encode("utf-8")),
        )

    async def _store(self, *, user_id: str | UUID, parsed: ParsedDocument, title: str, source_uri: str, mime: str, size: int) -> dict[str, Any]:
        doc_id = uuid4()
        parsed.document_id = doc_id
        fragments = self._chunker.chunk(parsed) if parsed.content.strip() else []
        status = "ready" if fragments else "failed"
        vectors = await self._embed([f.text for f in fragments]) if fragments else None
        now = datetime.now(UTC)
        meta = {**parsed.metadata, "embedded": vectors is not None, "embedding_model": self.embedding_model if vectors else None}
        if not fragments:
            meta["error"] = "no extractable text"
        uid = _uuid(user_id)
        async with session_scope() as s:
            s.add(
                ORMDocument(
                    id=doc_id,
                    user_id=uid,
                    title=title[:1000],
                    source_uri=source_uri[:2000],
                    mime_type=mime[:120],
                    byte_size=size,
                    chunk_count=len(fragments),
                    ingestion_status=status,
                    metadata_json=json.dumps(meta, default=str),
                    created_at=now,
                )
            )
            await s.flush()
            for i, frag in enumerate(fragments):
                cit = frag.citation
                s.add(
                    ORMChunk(
                        id=frag.fragment_id,
                        document_id=doc_id,
                        user_id=uid,
                        chunk_index=i,
                        text=frag.text,
                        start_char=cit.start_char if cit else 0,
                        end_char=cit.end_char if cit else 0,
                        embedding_json=json.dumps(vectors[i]) if vectors else None,
                        embedding_model=self.embedding_model if vectors else None,
                        created_at=now,
                    )
                )
        return {
            "id": str(doc_id),
            "user_id": str(uid) if uid else None,
            "title": title,
            "source_uri": source_uri,
            "mime_type": mime,
            "byte_size": size,
            "chunk_count": len(fragments),
            "ingestion_status": status,
            "metadata": meta,
            "created_at": now.isoformat(),
        }

    async def delete_document(self, document_id: UUID) -> bool:
        async with session_scope() as s:
            await s.execute(delete(ORMChunk).where(ORMChunk.document_id == document_id))
            # DML statements always produce a CursorResult (which has rowcount).
            res = cast("CursorResult[Any]", await s.execute(delete(ORMDocument).where(ORMDocument.id == document_id)))
            return bool(res.rowcount)

    async def document_chunks(self, document_id: UUID, *, limit: int = 200) -> list[dict[str, Any]]:
        async with session_scope() as s:
            rows = (
                await s.execute(select(ORMChunk).where(ORMChunk.document_id == document_id).order_by(ORMChunk.chunk_index).limit(limit))
            ).scalars()
            return [
                {
                    "id": str(r.id),
                    "index": r.chunk_index,
                    "text": r.text,
                    "start_char": r.start_char,
                    "end_char": r.end_char,
                    "embedded": r.embedding_json is not None,
                }
                for r in rows
            ]

    async def stats(self, user_id: str | UUID | None) -> dict[str, int]:
        uid = _uuid(user_id)
        async with session_scope() as s:
            docs = (await s.execute(select(func.count()).select_from(ORMDocument).where(ORMDocument.user_id == uid))).scalar_one()
            chunks = (await s.execute(select(func.count()).select_from(ORMChunk).where(ORMChunk.user_id == uid))).scalar_one()
            mems = (await s.execute(select(func.count()).select_from(ORMMemory).where(ORMMemory.user_id == uid))).scalar_one()
        return {"documents": int(docs), "chunks": int(chunks), "memories": int(mems)}

    async def search_documents(
        self, *, user_id: str | UUID | None, query: str, k: int = 5, document_ids: list[UUID] | None = None
    ) -> list[dict[str, Any]]:
        """Hybrid BM25 + vector search over the user's chunks, with citations."""
        query = (query or "").strip()
        if not query:
            return []
        uid = _uuid(user_id)
        async with session_scope() as s:
            stmt = (
                select(ORMChunk, ORMDocument.title)
                .join(ORMDocument, ORMDocument.id == ORMChunk.document_id)
                .where(ORMChunk.user_id == uid)
                .limit(20_000)
            )
            if document_ids:
                stmt = stmt.where(ORMChunk.document_id.in_(document_ids))
            rows = (await s.execute(stmt)).all()
        if not rows:
            return []
        store = FragmentStore()
        by_doc: dict[UUID, list[Fragment]] = {}
        frag_vec: dict[UUID, list[float]] = {}
        for chunk, title in rows:
            frag = Fragment(
                fragment_id=chunk.id,
                text=chunk.text,
                citation=Citation(
                    document_id=chunk.document_id,
                    document_title=title,
                    fragment_index=chunk.chunk_index,
                    start_char=chunk.start_char,
                    end_char=chunk.end_char,
                ),
            )
            by_doc.setdefault(chunk.document_id, []).append(frag)
            if chunk.embedding_json and chunk.embedding_model == self.embedding_model:
                try:
                    frag_vec[chunk.id] = json.loads(chunk.embedding_json)
                except ValueError:
                    pass
        for doc_id, frags in by_doc.items():
            store.add_document(ParsedDocument(document_id=doc_id), frags)
        hybrid = HybridSearch(store)
        if frag_vec:
            qvec = await self._embed_query(query)
            if qvec:
                frags_by_id = {f.fragment_id: f for fs in by_doc.values() for f in fs}

                def vector_search(_q: str, top_k: int) -> list[tuple[Fragment, float]]:
                    scored = sorted(((fid, _cosine(qvec, v)) for fid, v in frag_vec.items()), key=lambda x: x[1], reverse=True)
                    return [(frags_by_id[fid], sc) for fid, sc in scored[:top_k] if sc > 0.0]

                hybrid.set_vector_search(vector_search)
        results = await asyncio.to_thread(hybrid.search, query, top_k=k)
        out = []
        for r in results:
            c = r.fragment.citation
            out.append(
                {
                    "chunk_id": str(r.fragment.fragment_id),
                    "document_id": str(c.document_id) if c else None,
                    "document_title": c.document_title if c else "",
                    "chunk_index": c.fragment_index if c else 0,
                    "start_char": c.start_char if c else 0,
                    "end_char": c.end_char if c else 0,
                    "text": r.fragment.text,
                    "score": round(r.score, 4),
                    "bm25_rank": r.bm25_rank,
                    "vector_rank": r.vector_rank,
                }
            )
        return out

    # -- memory -------------------------------------------------------------

    @staticmethod
    def _memory_dict(m: ORMMemory, score: float | None = None) -> dict[str, Any]:
        meta = {}
        if m.metadata_json:
            try:
                meta = json.loads(m.metadata_json) if isinstance(m.metadata_json, str) else dict(m.metadata_json)
            except ValueError:
                meta = {}
        meta.pop("embedding", None)
        d = {
            "id": str(m.id),
            "user_id": str(m.user_id) if m.user_id else None,
            "memory_type": m.memory_type,
            "content": m.content,
            "summary": m.summary,
            "importance": m.importance,
            "access_count": m.access_count,
            "is_compressed": m.is_compressed,
            "metadata": meta,
            "created_at": m.created_at.isoformat(),
            "last_accessed_at": m.last_accessed_at.isoformat() if m.last_accessed_at else None,
        }
        if score is not None:
            d["score"] = round(score, 4)
        return d

    async def store_memory(
        self,
        *,
        user_id: str | UUID | None,
        content: str,
        memory_type: str = "semantic",
        importance: float = 0.5,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        content = content.strip()
        if not content:
            raise ValueError("memory content is empty")
        vec = await self._embed([content])
        meta = dict(metadata or {})
        if vec:
            meta["embedding"] = vec[0]
            meta["embedding_model"] = self.embedding_model
        now = datetime.now(UTC)
        orm = ORMMemory(
            id=uuid4(),
            user_id=_uuid(user_id),
            memory_type=memory_type[:32],
            content=content[:20_000],
            summary=(summary or content[:200])[:2000],
            importance=max(0.0, min(1.0, float(importance))),
            access_count=0,
            is_compressed=False,
            vector_id=uuid4(),
            metadata_json=json.dumps(meta, default=str),
            created_at=now,
            last_accessed_at=now,
        )
        async with session_scope() as s:
            s.add(orm)
        return self._memory_dict(orm)

    async def list_memories(self, *, user_id: str | UUID | None, memory_type: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        async with session_scope() as s:
            stmt = select(ORMMemory).where(ORMMemory.user_id == _uuid(user_id)).order_by(ORMMemory.created_at.desc()).limit(limit)
            if memory_type:
                stmt = stmt.where(ORMMemory.memory_type == memory_type)
            return [self._memory_dict(m) for m in (await s.execute(stmt)).scalars()]

    async def delete_memory(self, *, user_id: str | UUID | None, memory_id: UUID, any_owner: bool = False) -> bool:
        async with session_scope() as s:
            stmt = delete(ORMMemory).where(ORMMemory.id == memory_id)
            if not any_owner:
                stmt = stmt.where(ORMMemory.user_id == _uuid(user_id))
            res = cast("CursorResult[Any]", await s.execute(stmt))
            return bool(res.rowcount)

    async def search_memory(
        self, *, user_id: str | UUID | None, query: str, k: int = 5, memory_types: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Hybrid retrieval with an importance/recency prior; bumps access counts."""
        query = (query or "").strip()
        uid = _uuid(user_id)
        async with session_scope() as s:
            stmt = select(ORMMemory).where(ORMMemory.user_id == uid).limit(5000)
            if memory_types:
                stmt = stmt.where(ORMMemory.memory_type.in_(memory_types))
            rows = list((await s.execute(stmt)).scalars())
        if not rows or not query:
            return []
        store = FragmentStore()
        frags = [Fragment(fragment_id=m.id, text=f"{m.content}\n{m.summary or ''}") for m in rows]
        store.add_document(ParsedDocument(), frags)
        hybrid = HybridSearch(store)
        vecs: dict[UUID, list[float]] = {}
        for m in rows:
            try:
                meta: dict[str, Any] = json.loads(m.metadata_json) if isinstance(m.metadata_json, str) and m.metadata_json else {}
            except ValueError:
                meta = {}
            if meta.get("embedding") and meta.get("embedding_model") == self.embedding_model:
                vecs[m.id] = meta["embedding"]
        if vecs:
            qvec = await self._embed_query(query)
            if qvec:
                by_id = {f.fragment_id: f for f in frags}

                def vector_search(_q: str, top_k: int) -> list[tuple[Fragment, float]]:
                    scored = sorted(((mid, _cosine(qvec, v)) for mid, v in vecs.items()), key=lambda x: x[1], reverse=True)
                    return [(by_id[mid], sc) for mid, sc in scored[:top_k] if sc > 0.0]

                hybrid.set_vector_search(vector_search)
        hits = await asyncio.to_thread(hybrid.search, query, top_k=max(k * 3, 10))
        by_mem = {m.id: m for m in rows}
        now = datetime.now(UTC)
        ranked: list[tuple[ORMMemory, float]] = []
        for h in hits:
            m = by_mem[h.fragment.fragment_id]
            created = m.created_at if m.created_at.tzinfo else m.created_at.replace(tzinfo=UTC)
            age_days = max(0.0, (now - created).total_seconds() / 86400)
            recency = math.exp(-age_days / 30.0)
            ranked.append((m, 0.7 * h.score + 0.2 * m.importance + 0.1 * recency))
        ranked.sort(key=lambda x: x[1], reverse=True)
        top = ranked[:k]
        if top:
            async with session_scope() as s:
                for m, _ in top:
                    orm = await s.get(ORMMemory, m.id)
                    if orm is not None:
                        orm.access_count += 1
                        orm.last_accessed_at = now
        return [self._memory_dict(m, score) for m, score in top]


__all__ = ["MAX_UPLOAD_BYTES", "KnowledgeService"]
