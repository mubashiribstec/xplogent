"""Documents / RAG."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, UploadFile
from fastapi.responses import JSONResponse

from xplogent.core.config import load_config
from xplogent.interfaces.api import deps
from xplogent.memory.store import Store
from xplogent.memory.vector import Embedder

router = APIRouter()


# ── Documents / RAG ──────────────────────────────────────────────────────


@router.get("/docs")
async def list_docs() -> dict:
    """Everything in the knowledge base: title, where it came from, size and a preview."""
    from xplogent.core.rag import doc_kind

    with Store(load_config().db_path) as store:
        out = store.list_documents()
    for d in out:
        d["kind"] = doc_kind(str(d.get("source") or ""), str(d.get("title") or ""))
        if d["kind"] == "training":
            d["training_id"] = int(str(d["source"]).split(":", 1)[1] or 0)
    return {"documents": out}


@router.get("/docs/{doc_id:int}")
async def get_doc(doc_id: int):
    """One document's full text, for viewing and editing."""
    from xplogent.core.rag import doc_kind, join_pieces

    with Store(load_config().db_path) as store:
        doc = store.get_document(doc_id)
    if doc is None:
        return JSONResponse({"ok": False, "error": "no such document"}, status_code=404)
    pieces = doc.pop("pieces")
    text = doc.pop("content") or join_pieces(pieces)
    doc.pop("hash", None)
    doc["kind"] = doc_kind(str(doc.get("source") or ""), str(doc.get("title") or ""))
    return {"ok": True, "document": doc, "text": text, "pieces": pieces}


@router.put("/docs/{doc_id:int}")
async def put_doc(doc_id: int, body: dict):
    """Edit a document: the new text is checked (no secrets, size) and re-indexed."""
    from xplogent.core.rag import replace_text

    title = " ".join(str(body.get("title") or "").split())[:200]
    content = str(body.get("content") or "").replace("\r\n", "\n")
    cfg = load_config()
    store = Store(cfg.db_path)
    provider = deps.build_provider(cfg.embedding_model)
    try:
        doc = store.get_document(doc_id)
        if doc is None:
            return JSONResponse({"ok": False, "error": "no such document"}, status_code=404)
        res = await replace_text(store, Embedder(provider), doc_id, title or str(doc.get("title") or ""), content)
    finally:
        await provider.aclose()
        store.close()
    if not res["ok"]:
        return JSONResponse(res, status_code=400)
    deps.audit_event("knowledge_edit", target=f"{doc_id}: {title}"[:200])
    return res


@router.post("/docs/upload")
async def upload_docs(file: UploadFile):
    """A file from the browser: text, markdown, CSV (a question/answer sheet becomes one chunk
    per pair) or PDF. The same checks as everything else (names, secrets, size)."""
    import tempfile
    from pathlib import Path

    from xplogent.core.rag import MAX_FILE_BYTES, check_text, ingest_text, is_sensitive, read_text
    from xplogent.voip.training import parse_qa_csv

    name = Path(file.filename or "upload.txt").name[:120]
    ext = Path(name).suffix.lower()
    if ext not in (".txt", ".md", ".markdown", ".csv", ".pdf", ".rst"):
        return JSONResponse({"ok": False, "error": "use a .txt, .md, .csv or .pdf file"}, status_code=400)
    if is_sensitive(Path(name)):
        return JSONResponse({"ok": False, "error": "the file name looks like a credentials file"}, status_code=400)
    data = await file.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        return JSONResponse({"ok": False, "error": f"larger than {MAX_FILE_BYTES // (1024 * 1024)} MB"},
                            status_code=400)
    if ext == ".pdf":
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "upload.pdf"
            path.write_bytes(data)
            try:
                text = await asyncio.to_thread(read_text, path)
            except Exception as exc:  # noqa: BLE001 - shown to the person uploading
                return JSONResponse({"ok": False, "error": f"the PDF could not be read ({exc})"}, status_code=400)
    else:
        text = data.decode("utf-8-sig", errors="replace")
    pieces = None
    if ext == ".csv":
        pairs = parse_qa_csv(text)
        if pairs:
            pieces = [f"Q: {q}\nA: {a}" for q, a in pairs]
            text = "\n\n".join(pieces)
    if problem := check_text(text, name):
        return JSONResponse({"ok": False, "error": problem}, status_code=400)
    cfg = load_config()
    store = Store(cfg.db_path)
    provider = deps.build_provider(cfg.embedding_model)
    try:
        res = await ingest_text(store, Embedder(provider), text, name, source=f"upload:{name}", pieces=pieces)
    finally:
        await provider.aclose()
        store.close()
    deps.audit_event("knowledge_upload", target=name)
    return res


@router.post("/docs/ingest")
async def ingest_docs(body: dict) -> dict:
    from xplogent.core.rag import ingest_path, ingest_text
    cfg = load_config()
    store = Store(cfg.db_path)
    provider = deps.build_provider(cfg.embedding_model)
    mem_embedder = Embedder(provider)
    try:
        if body.get("content"):
            res = await ingest_text(store, mem_embedder, str(body["content"]),
                                    str(body.get("title", "pasted")))
        elif body.get("path"):
            res = await ingest_path(store, mem_embedder, str(body["path"]))
        else:
            res = {"ok": False, "error": "provide 'path' or 'content'"}
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "error": str(exc)}
    finally:
        await provider.aclose()
        store.close()
    return res


@router.get("/docs/search")
async def search_docs(q: str, k: int = 5) -> dict:
    from xplogent.core.rag import hybrid_search
    cfg = load_config()
    store = Store(cfg.db_path)
    provider = deps.build_provider(cfg.embedding_model)
    try:
        hits = await hybrid_search(store, Embedder(provider), q, k=k)
    finally:
        await provider.aclose()
        store.close()
    return {"hits": hits}


@router.delete("/docs/{doc_id}")
async def delete_doc(doc_id: int) -> dict:
    with Store(load_config().db_path) as store:
        store.delete_document(doc_id)
    return {"ok": True}
