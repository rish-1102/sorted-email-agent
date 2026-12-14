"""Small local RAG store over email bodies and attachment text.

Embeddings are computed locally and free:
  * fastembed (ONNX, BAAI/bge-small-en-v1.5 by default) - downloads the model once
  * tfidf fallback - pure numpy, no download (used automatically if fastembed is unavailable)
"""
from __future__ import annotations

import json
import logging
import os
import warnings

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")   # harmless Windows cache warning
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
warnings.filterwarnings("ignore", message=".*unauthenticated requests to the HF Hub.*")
import math
import re
from collections import Counter
from dataclasses import dataclass, asdict
from pathlib import Path

import numpy as np
from langchain_text_splitters import RecursiveCharacterTextSplitter

from .config import Settings
from .models import EmailRecord

log = logging.getLogger(__name__)


@dataclass
class Chunk:
    chunk_id: str
    email_id: str
    thread_key: str
    source: str     # "email body" or "attachment: <filename>"
    subject: str
    sender: str
    date: str
    text: str


# ---------------- embedders ----------------

class FastEmbedEmbedder:
    def __init__(self, model_name: str, cache_dir: str | None = None):
        from fastembed import TextEmbedding

        # keep the model in the project folder (not in Temp, which Windows may clean up -> re-download)
        self.model = TextEmbedding(model_name=model_name, cache_dir=cache_dir)

    def fit(self, texts: list[str]) -> None:
        pass

    def embed(self, texts: list[str]) -> np.ndarray:
        vecs = np.array(list(self.model.embed(texts)), dtype=np.float32)
        return vecs / (np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-9)


class TfidfEmbedder:
    _tok = re.compile(r"[a-z0-9]+")

    def __init__(self):
        self.vocab: dict[str, int] = {}
        self.idf: np.ndarray = np.zeros(0)

    def _tokens(self, t: str) -> list[str]:
        return self._tok.findall(t.lower())

    def fit(self, texts: list[str]) -> None:
        df = Counter()
        for t in texts:
            df.update(set(self._tokens(t)))
        self.vocab = {w: i for i, w in enumerate(sorted(df))}
        n = max(1, len(texts))
        self.idf = np.array([math.log((1 + n) / (1 + df[w])) + 1 for w in sorted(df)], dtype=np.float32)

    def embed(self, texts: list[str]) -> np.ndarray:
        m = np.zeros((len(texts), len(self.vocab)), dtype=np.float32)
        for r, t in enumerate(texts):
            for w, c in Counter(self._tokens(t)).items():
                if w in self.vocab:
                    m[r, self.vocab[w]] = c
        m *= self.idf
        return m / (np.linalg.norm(m, axis=1, keepdims=True) + 1e-9)


def make_embedder(settings: Settings):
    if settings.embedding_backend == "fastembed":
        try:
            return FastEmbedEmbedder(settings.embedding_model, settings.model_cache_dir)
        except Exception as e:
            log.warning("fastembed unavailable (%s); falling back to TF-IDF retrieval", e)
    return TfidfEmbedder()


# ---------------- store ----------------

class EmailVectorStore:
    def __init__(self, embedder):
        self.embedder = embedder
        self.chunks: list[Chunk] = []
        self.matrix: np.ndarray | None = None

    @classmethod
    def build(cls, emails: list[EmailRecord], settings: Settings) -> "EmailVectorStore":
        store = cls(make_embedder(settings))
        splitter = RecursiveCharacterTextSplitter(chunk_size=1200, chunk_overlap=150)
        for e in emails:
            sources = [("email body", f"Subject: {e.subject}\n{e.body}")]
            sources += [(f"attachment: {a.filename}", a.text) for a in e.attachments if a.text]
            for source, text in sources:
                for i, piece in enumerate(splitter.split_text(text)):
                    store.chunks.append(Chunk(f"{e.id}::{source}::{i}", e.id, e.thread_key, source,
                                              e.subject, e.from_addr, e.date, piece))
        texts = [c.text for c in store.chunks]
        if texts:
            store.embedder.fit(texts)
            store.matrix = store.embedder.embed(texts)
        log.info("Indexed %d chunks from %d emails", len(store.chunks), len(emails))
        return store

    def search(self, query: str, k: int = 4, exclude_email: str | None = None,
               only_email: str | None = None, min_score: float = 0.15) -> list[tuple[Chunk, float]]:
        if self.matrix is None or not len(self.chunks):
            return []
        q = self.embedder.embed([query])[0]
        scores = self.matrix @ q
        results = []
        for idx in np.argsort(-scores):
            c = self.chunks[idx]
            if exclude_email and c.email_id == exclude_email:
                continue
            if only_email and c.email_id != only_email:
                continue
            if scores[idx] < min_score:
                break
            results.append((c, float(scores[idx])))
            if len(results) >= k:
                break
        return results

    def thread_chunks(self, thread_key: str, exclude_email: str) -> list[Chunk]:
        return [c for c in self.chunks if c.thread_key == thread_key and c.email_id != exclude_email and c.source == "email body"]

    # persistence so `ask` can reuse the index
    def save(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "chunks.json").write_text(json.dumps([asdict(c) for c in self.chunks]), encoding="utf-8")

    @classmethod
    def load(cls, folder: Path, settings: Settings) -> "EmailVectorStore":
        store = cls(make_embedder(settings))
        store.chunks = [Chunk(**c) for c in json.loads((folder / "chunks.json").read_text(encoding="utf-8"))]
        texts = [c.text for c in store.chunks]
        if texts:
            store.embedder.fit(texts)
            store.matrix = store.embedder.embed(texts)
        return store


def format_context(chunks: list[Chunk], max_chars: int = 6000) -> str:
    out, used = [], 0
    for i, c in enumerate(chunks, 1):
        block = f"[C{i}] ({c.source} | from {c.sender} | {c.date} | subject: {c.subject})\n{c.text}\n"
        if used + len(block) > max_chars:
            break
        out.append(block)
        used += len(block)
    return "\n".join(out) if out else "(no related context found)"
