"""RAG over the operations knowledge base using PostgreSQL full-text search (no extension or embedding service required)."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import KbChunk

KB_DIR = Path(__file__).resolve().parents[2] / "knowledge"


def chunk_markdown(source: str, raw: str) -> list[tuple[str, str]]:
    """Split on level-2 headings; each chunk keeps its section title so citations are meaningful."""
    parts = re.split(r"^## +", raw, flags=re.M)
    title = parts[0].strip().lstrip("# ").strip() or source
    chunks = []
    for part in parts[1:]:
        head, _, body = part.partition("\n")
        if body.strip():
            chunks.append((f"{title} / {head.strip()}", body.strip()))
    return chunks


def ingest(session: Session, directory: Path | None = None) -> dict:
    directory = directory or KB_DIR
    seen: set[tuple[str, str]] = set()
    added = updated = 0
    for path in sorted(directory.glob("*.md")):
        for section, content in chunk_markdown(path.name, path.read_text(encoding="utf-8")):
            seen.add((path.name, section))
            checksum = hashlib.sha256(content.encode()).hexdigest()
            existing = session.scalars(select(KbChunk).where(KbChunk.source == path.name, KbChunk.section == section)).first()
            if existing is None:
                session.add(KbChunk(source=path.name, section=section, content=content, checksum=checksum))
                added += 1
            elif existing.checksum != checksum:
                existing.content, existing.checksum = content, checksum
                updated += 1
    removed = 0
    for c in session.scalars(select(KbChunk)).all():
        if (c.source, c.section) not in seen:
            session.delete(c)
            removed += 1
    session.flush()
    return {"added": added, "updated": updated, "removed": removed, "total": session.scalar(select(func.count()).select_from(KbChunk))}


def search(session: Session, query: str, k: int = 4) -> list[dict]:
    q = re.sub(r"[^\w\s\-]", " ", query)[:300].strip()
    if not q:
        return []
    hits: dict[tuple[str, str], tuple[str, str, str, float]] = {}
    exact = session.execute(text(
        """SELECT source, section, content, ts_rank(tsv, websearch_to_tsquery('english', :q)) AS rank
           FROM kb_chunks WHERE tsv @@ websearch_to_tsquery('english', :q) ORDER BY rank DESC, id LIMIT :k"""), {"q": q, "k": k}).all()
    for r in exact:
        hits[(r.source, r.section)] = (r.source, r.section, r.content, float(r.rank) + 1.0)     # all-terms matches rank first
    if len(hits) < k:                                    # natural questions rarely contain every word: add any-term matches
        terms = " | ".join(dict.fromkeys(w for w in re.findall(r"[A-Za-z_]{3,}", q.lower())[:12]))
        if terms:
            for r in session.execute(text(
                    """SELECT source, section, content, ts_rank(tsv, to_tsquery('english', :t)) AS rank
                       FROM kb_chunks WHERE tsv @@ to_tsquery('english', :t) ORDER BY rank DESC, id LIMIT :k"""), {"t": terms, "k": k * 2}).all():
                hits.setdefault((r.source, r.section), (r.source, r.section, r.content, float(r.rank)))
    rows = sorted(hits.values(), key=lambda x: -x[3])[:k]
    return [{"source": r[0], "section": r[1], "excerpt": r[2][:700], "score": round(r[3], 4)} for r in rows]
