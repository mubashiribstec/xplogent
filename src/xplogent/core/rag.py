"""RAG over your documents — ingest files/folders, chunk, embed, and hybrid-search.

Text/markdown/code are read natively; PDFs use the optional ``pypdf`` package.
Search fuses semantic similarity (embeddings) with bm25 full-text (FTS5) via
reciprocal-rank fusion, so the agent can answer from the user's own documents and
cite sources. Reuses the same SQLite ``Store`` and ``Embedder`` as memory.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path
from typing import Any

from xplogent.core.logging import get_logger
from xplogent.memory.vector import Embedder, cosine

_log = get_logger("rag")

# Read these as text; everything else is skipped unless it's a PDF.
_TEXT_EXT = {".txt", ".md", ".markdown", ".rst", ".py", ".js", ".ts", ".tsx", ".jsx",
             ".json", ".yaml", ".yml", ".toml", ".html", ".css", ".sh", ".java", ".go",
             ".rs", ".c", ".cpp", ".h", ".rb", ".php", ".sql", ".csv", ".log", ".tex"}


def read_text(path: Path) -> str:
    """Extract text from a file (native for text/code, pypdf for PDF)."""
    if path.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise RuntimeError("PDF support needs pypdf: pip install 'xplogent[rag]'") from None
        reader = PdfReader(str(path))
        return "\n\n".join((page.extract_text() or "") for page in reader.pages)
    return path.read_text(encoding="utf-8", errors="replace")


def chunk_text(text: str, size: int = 3200, overlap: int = 400) -> list[str]:
    """Split text into ~``size``-char chunks (≈800 tokens) on paragraph boundaries."""
    paras = [p.strip() for p in text.replace("\r\n", "\n").split("\n\n") if p.strip()]
    chunks: list[str] = []
    buf = ""
    for p in paras:
        if len(buf) + len(p) + 2 > size and buf:
            chunks.append(buf.strip())
            buf = buf[-overlap:] + "\n\n" + p if overlap else p
        else:
            buf = f"{buf}\n\n{p}" if buf else p
    if buf.strip():
        chunks.append(buf.strip())
    # Hard-split any oversized chunk.
    out: list[str] = []
    for c in chunks:
        if len(c) <= size * 1.5:
            out.append(c)
        else:
            out.extend(c[i:i + size] for i in range(0, len(c), size))
    return out or ([text.strip()] if text.strip() else [])


def join_pieces(pieces: list[str], size: int = 3200, overlap: int = 400) -> str:
    """The text :func:`chunk_text` was given, from its pieces: consecutive pieces share up to
    ``overlap`` characters, which must appear once (documents stored before their text was)."""
    out = pieces[0] if pieces else ""
    for prev, piece in zip(pieces, pieces[1:], strict=False):
        shared = out[-overlap:].lstrip()
        if shared and piece.startswith(shared + "\n\n"):
            out += piece[len(shared):]
        elif len(prev) == size:                   # one very long paragraph, cut to size
            out += piece
        else:
            out += "\n\n" + piece
    return out


def qa_pieces(text: str) -> list[str]:
    """An answer sheet ("Q: …" / "A: …" pairs) as one piece per pair; [] when it isn't one."""
    if not text.lstrip().startswith("Q:"):
        return []
    pairs = [p.strip() for p in re.split(r"(?m)^(?=Q:)", text.replace("\r\n", "\n")) if p.strip()]
    return pairs if all(re.search(r"(?m)^A:", p) for p in pairs) else []


# Never ingest credentials into the searchable knowledge base (they could then be read
# back through search/export, or quoted to a caller by the phone agent).
_SECRET_DIRS = {".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".password-store"}
# Also skipped when walking a folder (noise, not secrets).
_SENSITIVE_DIRS = _SECRET_DIRS | {".git", "node_modules", ".venv", "venv", "__pycache__"}
_SENSITIVE_NAMES = {".env", ".netrc", ".pgpass", ".npmrc", ".pypirc", "secrets.enc",
                    "secret.key", "credentials", "credentials.json", "id_rsa", "id_dsa",
                    "id_ecdsa", "id_ed25519", "known_hosts", "authorized_keys"}
_SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".kdbx", ".keystore", ".jks"}


# Names that say "secrets inside" (credentials.txt, prod.env, .envrc, service-account.json,
# api-keys.csv, a secrets/ folder). Content is checked as well: see secret_in_text().
_SECRET_NAME = re.compile(r"credential|secret|api[_-]?keys?\b|private[_-]?key|service[_-]?account"
                          r"|^\.env(rc)?$|\.env$|^\.env\.", re.I)
# High-confidence credential shapes. A document that contains one is refused, not trimmed.
_SECRET_TEXT = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bgh[pousr]_[A-Za-z0-9]{30,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\bAIza[0-9A-Za-z_-]{35}\b"
    r"|(?im:^\s*(?:export\s+)?[A-Z0-9_]*(?:API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD)[A-Z0-9_]*\s*[:=]\s*"
    r"[\"']?[^\s\"']{8,})")
_SECRET_DIR_NAMES = {"secrets", "secret", ".secrets", "credentials", ".credentials", "private-keys"}
MAX_FILE_BYTES = 25 * 1024 * 1024        # one file (PDFs are bigger than their text)
MAX_TEXT_CHARS = 2_000_000               # text from one file or one paste
MAX_CHUNKS_PER_INGEST = 5_000            # one ingest call, all files together


def secret_in_text(text: str) -> str:
    """What looks like a credential in ``text`` ("" when nothing does)."""
    m = _SECRET_TEXT.search(text or "")
    if not m:
        return ""
    hit = m.group(0)
    if hit.startswith("-----BEGIN"):
        return "a private key"
    return "an API key, token or password"


def is_sensitive(path: Path) -> bool:
    name = path.name.lower()
    if name in _SENSITIVE_NAMES or name.startswith((".env.", "id_rsa", "id_ed25519")):
        return True
    if path.suffix.lower() in _SENSITIVE_SUFFIXES or _SECRET_NAME.search(name):
        return True
    # Folders: exact names only (a parent such as /srv/secret-projects/ must not hide every
    # document under it; the file's own name and content are still checked).
    return any(part.lower() in _SENSITIVE_DIRS or part.lower() in _SECRET_DIR_NAMES
               for part in path.parts[:-1])


def _iter_files(path: Path) -> list[Path]:
    if path.is_file():
        # A single file gets the same rules as a walked one: the extension
        # allowlist applies too (ingesting "/etc/passwd" or a config file by
        # direct path was possible when only the name denylist checked it),
        # and a symlink is never followed (a harmless name, a credential target).
        if path.is_symlink() or is_sensitive(path) or is_sensitive(path.resolve()):
            return []
        if path.suffix.lower() not in _TEXT_EXT and path.suffix.lower() != ".pdf":
            return []
        return [path]
    files: list[Path] = []
    for p in path.rglob("*"):
        # Never follow symlinks: a link's *name* can look harmless while its
        # target is a credential file the guard above exists to keep out.
        if p.is_symlink():
            continue
        if p.is_file() and (p.suffix.lower() in _TEXT_EXT or p.suffix.lower() == ".pdf") \
                and not is_sensitive(p.relative_to(path)) and not is_sensitive(p):
            files.append(p)
            if len(files) >= 500:  # safety bound
                break
    return files


async def ingest_path(store, embedder: Embedder, path: str) -> dict[str, Any]:
    """Ingest a file or folder into the document store. Returns a summary."""
    root = Path(path).expanduser()
    if not root.exists():
        return {"ok": False, "error": f"no such path: {root}"}
    if (root.is_file() and is_sensitive(root)) or any(
            part.lower() in _SECRET_DIRS for part in root.resolve().parts):
        return {"ok": False, "error": f"refusing to ingest credentials/secret files: {root}"}
    ingested, skipped, chunks_total = [], 0, 0
    files = await asyncio.to_thread(_iter_files, root)   # big folders: don't block the loop
    refused: list[str] = []
    for fp in files:
        if chunks_total >= MAX_CHUNKS_PER_INGEST:
            refused.append(f"{fp.name}: this ingest reached {MAX_CHUNKS_PER_INGEST} chunks")
            continue
        try:
            if fp.stat().st_size > MAX_FILE_BYTES:
                refused.append(f"{fp.name}: larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
                continue
            text = await asyncio.to_thread(read_text, fp)
        except Exception as exc:  # noqa: BLE001 - one bad file shouldn't stop the rest
            _log.warning("skip %s: %s", fp, exc)
            skipped += 1
            continue
        if not text.strip():
            skipped += 1
            continue
        if len(text) > MAX_TEXT_CHARS:
            refused.append(f"{fp.name}: more than {MAX_TEXT_CHARS:,} characters of text")
            continue
        if found := secret_in_text(text):
            _log.warning("not ingesting %s: it contains %s", fp, found)
            refused.append(f"{fp.name}: contains {found}")
            continue
        h = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
        if store.doc_exists(h):
            skipped += 1
            continue
        store.delete_stale_documents(str(fp), h)  # an edited file replaces its old version
        doc_id = store.add_document(str(fp), fp.name, h, text)
        pieces = chunk_text(text)
        vecs = await embedder.embed(pieces)
        for i, (piece, vec) in enumerate(zip(pieces, vecs, strict=False)):
            store.add_chunk(doc_id, i, piece, vec)
        ingested.append(fp.name)
        chunks_total += len(pieces)
    return {"ok": True, "ingested": ingested, "skipped": skipped + len(refused), "chunks": chunks_total,
            "refused": refused}


async def ingest_text(store, embedder: Embedder, content: str, title: str = "pasted",
                      source: str = "", pieces: list[str] | None = None) -> dict[str, Any]:
    """Pasted text: the same rules as a file (secret names and content, size). ``source`` says
    where it came from (default: the title); ``pieces`` are ready-made chunks (a Q&A sheet)."""
    if len(content) > MAX_TEXT_CHARS:
        return {"ok": False, "error": f"too long: more than {MAX_TEXT_CHARS:,} characters"}
    if is_sensitive(Path(title or "pasted")):
        return {"ok": False, "error": "the title looks like a credentials file: not added"}
    if found := secret_in_text(content):
        return {"ok": False, "error": f"it contains {found}: not added to the knowledge base"}
    h = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()
    if store.doc_exists(h):
        return {"ok": True, "ingested": [], "skipped": 1, "chunks": 0}
    doc_id = store.add_document(source or title, title, h, content)
    pieces = pieces or qa_pieces(content) or chunk_text(content)
    vecs = await embedder.embed(pieces)
    for i, (piece, vec) in enumerate(zip(pieces, vecs, strict=False)):
        store.add_chunk(doc_id, i, piece, vec)
    return {"ok": True, "ingested": [title], "skipped": 0, "chunks": len(pieces), "doc_id": doc_id}


def check_text(content: str, title: str = "") -> str:
    """Why this text can't go into the knowledge base ("" = it can)."""
    if not content.strip():
        return "the text is empty"
    if len(content) > MAX_TEXT_CHARS:
        return f"too long: more than {MAX_TEXT_CHARS:,} characters"
    if title and is_sensitive(Path(title)):
        return "the title looks like a credentials file"
    if found := secret_in_text(content):
        return f"it contains {found}: not added to the knowledge base"
    return ""


async def replace_text(store, embedder: Embedder, doc_id: int, title: str, content: str) -> dict[str, Any]:
    """An edited document: checked like new text, then re-chunked and re-embedded."""
    if problem := check_text(content, title):
        return {"ok": False, "error": problem}
    pieces = qa_pieces(content) or chunk_text(content)
    vecs = await embedder.embed(pieces)
    digest = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()
    store.replace_document(doc_id, title or "untitled", digest, pieces, vecs, content)
    return {"ok": True, "chunks": len(pieces)}


def doc_kind(source: str, title: str) -> str:
    """Where a document came from, for the Knowledge page."""
    source = source or ""
    if source.startswith("voip-training:"):
        return "training"
    if source.startswith("upload:"):
        return "upload"
    if source.startswith("qa:"):
        return "qa"
    if source == title or not ("/" in source or "\\" in source):
        return "pasted"
    return "file"


async def backfill_embeddings(store, embedder: Embedder, limit: int = 64) -> int:
    """Embed chunks stored without a vector (ingested while embeddings were down).

    Returns how many were filled. Bounded per call so a search never pays for a
    whole re-index at once.
    """
    if not embedder.available:
        return 0
    missing = store.chunks_missing_embeddings(limit)
    if not missing:
        return 0
    vecs = await embedder.embed([c["content"] for c in missing])
    filled = 0
    for c, vec in zip(missing, vecs, strict=False):
        if vec:
            store.set_chunk_embedding(c["id"], vec)
            filled += 1
    return filled


class _ChunkIndex:
    """All chunk vectors of one database, held in memory between searches.

    Every query used to read and JSON-decode every vector in the table, then score
    them one by one in Python. The index is rebuilt only when the store's chunk
    signature changes (ingest, delete, backfill — from any process), and scoring is
    one matrix product when numpy is installed (a cached pure-Python loop otherwise).
    Ranking is identical to the old per-query cosine scan, including vectors of a
    different dimension scoring 0.
    """

    def __init__(self, signature: tuple, chunks: list[dict[str, Any]]) -> None:
        self.signature = signature
        rows = [c for c in chunks if c["embedding"]]
        self.ids = [c["id"] for c in rows]
        self.rows = {c["id"]: {"id": c["id"], "doc_id": c["doc_id"], "content": c["content"]}
                     for c in rows}
        self._vectors = [c["embedding"] for c in rows]
        self._np: Any = None
        try:
            import numpy as np
        except ImportError:
            np = None
        if np is not None:
            self._np = np
            # Normalised matrices per dimension (mixed embedding models can coexist).
            self._by_dim: dict[int, tuple[Any, Any]] = {}
            for dim in {len(v) for v in self._vectors}:
                pos = np.array([i for i, v in enumerate(self._vectors) if len(v) == dim])
                mat = np.array([self._vectors[i] for i in pos], dtype=np.float64)
                norms = np.linalg.norm(mat, axis=1)
                norms[norms == 0] = np.inf  # zero vectors score 0, like cosine()
                self._by_dim[dim] = (pos, mat / norms[:, None])
            self._vectors = []  # the matrices hold them now

    def rank(self, qvec: list[float], limit: int) -> list[int]:
        """Chunk ids ordered by cosine similarity to ``qvec`` (best first)."""
        return [cid for cid, _ in self.rank_scored(qvec, limit)]

    def rank_scored(self, qvec: list[float], limit: int) -> list[tuple[int, float]]:
        """``(chunk id, cosine similarity)`` pairs, best first."""
        if not self.ids:
            return []
        np = self._np
        if np is None:
            scored = [(cid, cosine(qvec, vec)) for cid, vec in zip(self.ids, self._vectors,
                                                                    strict=False)]
            scored.sort(key=lambda t: t[1], reverse=True)
            return scored[:limit]
        scores = np.zeros(len(self.ids))
        entry = self._by_dim.get(len(qvec))
        q = np.asarray(qvec, dtype=np.float64)
        qn = np.linalg.norm(q)
        if entry is not None and qn > 0:
            pos, mat = entry
            scores[pos] = mat @ (q / qn)
        # Stable sort on the negated scores keeps id order for ties (as list.sort did).
        order = np.argsort(-scores, kind="stable")[:limit]
        return [(self.ids[i], float(scores[i])) for i in order]


_INDEXES: dict[str, _ChunkIndex] = {}


def _chunk_index(store) -> _ChunkIndex:
    signature = store.chunks_signature()
    key = str(getattr(store, "path", ""))
    cached = _INDEXES.get(key) if key != ":memory:" else None
    if cached is not None and cached.signature == signature:
        return cached
    index = _ChunkIndex(signature, store.all_chunks())
    if key != ":memory:":
        _INDEXES[key] = index
    return index


async def hybrid_search(store, embedder: Embedder, query: str, k: int = 5) -> list[dict[str, Any]]:
    """Fuse semantic + bm25 results with reciprocal-rank fusion; returns cited chunks."""
    fts = store.search_chunks_fts(query, limit=20)
    fts_rank = {row["id"]: i for i, row in enumerate(fts)}

    sem_rank: dict[int, int] = {}
    sem_sim: dict[int, float] = {}
    qvec = await embedder.embed_one(query)
    if qvec:
        # Embeddings work now: give a batch of earlier vector-less chunks their vectors.
        await backfill_embeddings(store, embedder)
    # A rebuild after ingest reads + decodes every vector: keep it off the event loop.
    index = await asyncio.to_thread(_chunk_index, store)
    if qvec:
        for i, (cid, sim) in enumerate(index.rank_scored(qvec, 20)):
            sem_rank[cid] = i
            sem_sim[cid] = sim

    by_id = dict(index.rows)
    for row in fts:
        by_id.setdefault(row["id"], {"id": row["id"], "doc_id": row["doc_id"], "content": row["content"]})

    fused: dict[int, float] = {}
    for cid in set(fts_rank) | set(sem_rank):
        score = 0.0
        if cid in fts_rank:
            score += 1.0 / (60 + fts_rank[cid])
        if cid in sem_rank:
            score += 1.0 / (60 + sem_rank[cid])
        fused[cid] = score
    top = sorted(fused, key=lambda c: fused[c], reverse=True)[:k]
    out = []
    for cid in top:
        c = by_id.get(cid)
        if not c:
            continue
        # The fused score is rank-based (it never says "unrelated"): ``keyword`` and
        # ``similarity`` let a caller drop hits that only ranked because nothing better existed.
        out.append({"content": c["content"], "source": store.doc_title(c["doc_id"]),
                    "doc_id": c["doc_id"], "score": round(fused[cid], 4),
                    "keyword": cid in fts_rank, "similarity": round(sem_sim.get(cid, 0.0), 4)})
    return out
