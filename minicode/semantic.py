"""Semantic code search (RAG over the codebase).

Finds code by *meaning* ("where are passwords hashed?") instead of by name.

  chunks   : one per function / method / class from the CodeIndex
  embedder : Gemini embeddings (gemini-embedding-2, truncated to 768 dims - Matryoshka),
             cached in <project>/.minicode/embeddings.json so only new/changed code is embedded
  ranking  : hybrid = 0.75 * cosine(embedding) + 0.25 * BM25 (keyword, identifier-aware);
             falls back to BM25 only when no embedding API is available (offline / no quota)
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter
from dataclasses import dataclass

from .index import CodeIndex, Symbol
from .llm import LLMError, _post

EMBED_DIM = 768
MAX_CHUNK_CHARS = 1800
W_EMBED, W_BM25 = 0.75, 0.25

STOP = set("the a an of to in on for and or is are be by with this that it as at from def class self return "
           "if else elif not none true false import none".split())


def tokenize(text: str) -> list[str]:
    """Identifier-aware: splits snake_case and camelCase, lowercases, drops stop words."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    words = re.findall(r"[A-Za-z][A-Za-z0-9]*", text.replace("_", " "))
    out = []
    for w in words:
        w = w.lower()
        if w in STOP or len(w) < 2:
            continue
        out.append(w)
        if len(w) > 4 and w.endswith("s"):  # crude stemming: users -> user
            out.append(w[:-1])
    return out


@dataclass
class Chunk:
    sym: Symbol
    text: str

    @property
    def key(self) -> str:
        return hashlib.sha1(self.text.encode()).hexdigest()


def build_chunks(index: CodeIndex) -> list[Chunk]:
    index.refresh()
    files: dict[str, list[str]] = {}
    chunks = []
    for s in index.symbols:
        if s.path not in files:
            with open(os.path.join(index.root, s.path), encoding="utf-8", errors="replace") as fh:
                files[s.path] = fh.read().splitlines()
        lines = files[s.path][s.start - 1:s.end]
        if s.kind == "class":  # class header + docstring + method signatures, not the whole body
            body = [l for i, l in enumerate(lines) if i < 6 or l.strip().startswith(("def ", "async def "))]
        else:
            body = lines
        text = f"# {s.path} :: {s.kind} {s.qualname}\n" + "\n".join(body)
        chunks.append(Chunk(s, text[:MAX_CHUNK_CHARS]))
    return chunks


# ------------------------------------------------------------------ embedders
class GeminiEmbedder:
    name = "gemini-embedding-2"

    def __init__(self, model: str = "gemini-embedding-2", api_key: str | None = None):
        self.model = model
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY") or \
            (os.environ.get("GEMINI_API_KEYS", "").split(",")[0].strip() or None)
        if not self.api_key:
            raise LLMError("no GEMINI_API_KEY for embeddings")
        self.name = model

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        B = 20  # small batches: free tier counts every text towards the per-minute limit
        for i in range(0, len(texts), B):
            d = _post("https://generativelanguage.googleapis.com/v1beta/openai/embeddings",
                      {"model": self.model, "input": texts[i:i + B]},
                      {"Authorization": f"Bearer {self.api_key}"}, retries=6)
            data = d.get("data") or []
            if len(data) != len(texts[i:i + B]):
                raise LLMError(f"embedding API returned {len(data)} vectors for {len(texts[i:i + B])} texts")
            data = sorted(data, key=lambda x: x.get("index", 0)) if all("index" in x for x in data) else data
            for item in data:
                out.append(_normalize(item["embedding"][:EMBED_DIM]))
        return out


def _normalize(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [round(x / n, 5) for x in v]


def _cos(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


class BM25:
    def __init__(self, docs: list[list[str]], k1: float = 1.4, b: float = 0.75):
        self.docs, self.k1, self.b = [Counter(d) for d in docs], k1, b
        self.lens = [len(d) for d in docs]
        self.avg = (sum(self.lens) / len(docs)) if docs else 1
        df = Counter(t for d in self.docs for t in d)
        n = len(docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: list[str]) -> list[float]:
        out = []
        for d, ln in zip(self.docs, self.lens):
            s = 0.0
            for t in set(query):
                if t in d:
                    tf = d[t]
                    s += self.idf[t] * tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * ln / self.avg))
            out.append(s)
        return out


# ------------------------------------------------------------------ search engine
class SemanticSearch:
    def __init__(self, index: CodeIndex, embedder="auto"):
        self.index = index
        self.cache_path = os.path.join(index.root, ".minicode", "embeddings.json")
        self.cache: dict[str, list[float]] = {}
        self._query_cache: dict[str, list[float]] = {}
        self.embedder = None
        self.status = "bm25 only"
        if embedder == "auto" or embedder == "gemini":
            try:
                self.embedder = GeminiEmbedder()
            except LLMError:
                self.embedder = None
        elif embedder not in (None, "none", "bm25"):
            self.embedder = embedder
        if os.path.isfile(self.cache_path):
            try:
                with open(self.cache_path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if data.get("model") == getattr(self.embedder, "name", None):
                    self.cache = data["vectors"]
            except (OSError, ValueError, KeyError):
                self.cache = {}

    def _ensure_vectors(self, chunks: list[Chunk]) -> bool:
        if not self.embedder:
            return False
        missing = [c for c in chunks if c.key not in self.cache]
        if missing:
            try:
                vecs = self.embedder.embed([c.text for c in missing])
            except LLMError as e:
                self.status = f"bm25 only (embedding failed: {str(e)[:80]})"
                return False
            for c, v in zip(missing, vecs):
                self.cache[c.key] = v
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            live = {c.key for c in chunks}
            with open(self.cache_path, "w", encoding="utf-8") as fh:
                json.dump({"model": self.embedder.name,
                           "vectors": {k: v for k, v in self.cache.items() if k in live}}, fh)
        self.status = f"hybrid ({self.embedder.name} + bm25)"
        return True

    def search(self, query: str, top_k: int = 5, mode: str = "hybrid") -> list[tuple[float, Chunk]]:
        """mode: hybrid | embedding | bm25"""
        chunks = build_chunks(self.index)
        if not chunks:
            return []
        bm = BM25([tokenize(c.text) for c in chunks]).scores(tokenize(query))
        mx = max(bm) or 1.0
        bm = [s / mx for s in bm]
        use_emb = mode != "bm25" and self._ensure_vectors(chunks)
        if use_emb:
            try:
                if query not in self._query_cache:
                    self._query_cache[query] = self.embedder.embed([query])[0]
                q = self._query_cache[query]
            except LLMError:
                use_emb = False
        if use_emb:
            cos = [_cos(q, self.cache[c.key]) for c in chunks]
            lo, hi = min(cos), max(cos)
            cos = [(x - lo) / ((hi - lo) or 1) for x in cos]
            scores = cos if mode == "embedding" else [W_EMBED * e + W_BM25 * b for e, b in zip(cos, bm)]
        else:
            scores = bm
        ranked = sorted(zip(scores, chunks), key=lambda x: -x[0])
        return ranked[:top_k]

    def format(self, query: str, top_k: int = 5) -> str:
        hits = self.search(query, top_k)
        if not hits:
            return "No code indexed."
        out = [f"Top {len(hits)} matches for '{query}' [{self.status}]:"]
        for score, c in hits:
            s = c.sym
            src = self.index.source(s).splitlines()
            preview = "\n".join(src[:25]) + (f"\n      ... ({len(src) - 25} more lines)" if len(src) > 25 else "")
            out.append(f"\n### {score:.2f}  {s.kind} {s.qualname}  ({s.path}:{s.start}-{s.end})\n{preview}")
        return "\n".join(out)
