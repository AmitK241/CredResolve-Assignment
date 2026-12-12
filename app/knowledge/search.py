"""Keyword retrieval (BM25) over business knowledge docs and past PRDs.

Why BM25 and not a vector database (see decision log D-007):
- The corpus is small (tens to hundreds of documents) and full of exact identifiers that
  matter: config keys (call_window_end), table names, error codes, "TRAI", "IST". Lexical
  matching finds those reliably; embeddings blur them.
- No embedding model, no extra service, no index to keep in sync: the index is rebuilt
  from the source of truth on every query in milliseconds.
- Results are explainable: we can show which terms matched, which matters for audit.
The trade-off is weaker recall on paraphrases ("can't ring clients late" vs "calling hours");
the agent compensates by issuing several queries with different wording.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from rank_bm25 import BM25Okapi
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import PROJECT_ROOT

KNOWLEDGE_DIR = PROJECT_ROOT / "docs" / "knowledge"

STOPWORDS = frozenset(
    "a an and are as at be but by can could did do does for from had has have how i if in into is it its "
    "me my of on or our please should so than that the their them then there these they this to was we "
    "were what when where which who why will with would you your not no yes any all about".split()
)
_TOKEN = re.compile(r"[a-z0-9]+")


def tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in STOPWORDS and len(t) > 1]


@dataclass(frozen=True)
class KnowledgeDoc:
    doc_id: str
    source: str
    title: str
    text: str


def _split_markdown(path: Path, root: Path) -> list[KnowledgeDoc]:
    rel = path.relative_to(root).as_posix()
    sections: list[KnowledgeDoc] = []
    title, buf = path.stem, []
    doc_title = path.stem

    def flush():
        body = "\n".join(buf).strip()
        if body:
            sections.append(KnowledgeDoc(f"doc:{rel}#{len(sections)}", f"docs/knowledge/{rel}", title, body))

    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^(#{1,3})\s+(.*)", line)
        if m:
            flush()
            buf = []
            if len(m.group(1)) == 1:
                doc_title = m.group(2).strip()
                title = doc_title
            else:
                title = f"{doc_title} > {m.group(2).strip()}"
        else:
            buf.append(line)
    flush()
    return sections


def load_docs(root: Path = KNOWLEDGE_DIR) -> list[KnowledgeDoc]:
    if not root.exists():
        return []
    docs: list[KnowledgeDoc] = []
    for path in sorted(root.rglob("*.md")):
        docs.extend(_split_markdown(path, root))
    return docs


def prd_docs(session: Session) -> list[KnowledgeDoc]:
    from app.db.models import PRD, PRDVersion

    out = []
    for prd in session.scalars(select(PRD)):
        latest = session.scalars(
            select(PRDVersion).where(PRDVersion.prd_id == prd.id).order_by(PRDVersion.version.desc())
        ).first()
        if latest:
            out.append(KnowledgeDoc(f"prd:{prd.id}:v{latest.version}", f"prd:{prd.id}", prd.title, latest.content_md))
    return out


def search(
    session: Session | None,
    query: str,
    k: int = 5,
    root: Path = KNOWLEDGE_DIR,
    extra: list[KnowledgeDoc] | None = None,
) -> list[dict]:
    corpus = load_docs(root) + (prd_docs(session) if session is not None else []) + list(extra or [])
    q = tokenize(query)
    if not corpus or not q:
        return []
    bm25 = BM25Okapi([tokenize(f"{d.title} {d.text}") for d in corpus])
    scores = bm25.get_scores(q)
    ranked = sorted(zip(corpus, scores), key=lambda p: p[1], reverse=True)
    results = []
    for doc, score in ranked[:k]:
        if score <= 0:
            continue
        doc_terms = set(tokenize(f"{doc.title} {doc.text}"))
        results.append({
            "doc_id": doc.doc_id,
            "source": doc.source,
            "title": doc.title,
            "score": round(float(score), 3),
            "matched_terms": sorted(set(q) & doc_terms),
            "snippet": doc.text[:600],
        })
    return results
