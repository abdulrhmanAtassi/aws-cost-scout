"""
ai/embeddings.py
----------------
Embedding models: text -> vector. A ready, pre-trained model is used; nothing
is trained here. Every embedder has a `name` (used to name the Chroma
collections, so vectors from different models never mix) and `embed(texts)`.

    get_embedder("local")    all-MiniLM-L6-v2 on this machine (384 dims, free, offline after first download)
    get_embedder("bedrock")  Amazon Titan Text Embeddings v2 via your AWS profile
    get_embedder("hash")     offline test embedder (word hashing, lexical only) - tests and demos without models

"local" uses sentence-transformers when it is installed, otherwise Chroma's
built-in ONNX copy of the same all-MiniLM-L6-v2 model (no PyTorch needed).
"""

from __future__ import annotations

import hashlib
import json
import math
import re

LOCAL_MODEL = "all-MiniLM-L6-v2"
BEDROCK_EMBED_MODEL = "amazon.titan-embed-text-v2:0"


class EmbedderError(RuntimeError):
    """The embedding model could not be loaded or called."""


class HashEmbedder:
    """Deterministic bag-of-words hashing into a fixed vector. No model, no network: for tests."""

    name = "hash"
    description = "hash (offline test embedder, word overlap only)"

    def __init__(self, dims: int = 512):
        self.dims = dims

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * self.dims
            words = re.findall(r"[a-z0-9]+", t.lower())
            grams = words + [a + "_" + b for a, b in zip(words, words[1:])]
            for w in grams:
                h = int(hashlib.md5(w.encode()).hexdigest(), 16)
                v[h % self.dims] += 1.0 if (h >> 64) & 1 else -1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


class LocalEmbedder:
    """all-MiniLM-L6-v2 on this machine: sentence-transformers if installed, else Chroma's ONNX build."""

    name = "minilm"
    description = f"{LOCAL_MODEL} (local)"

    def __init__(self):
        self._fn = None
        try:
            from sentence_transformers import SentenceTransformer  # optional, heavier (PyTorch)
            model = SentenceTransformer(LOCAL_MODEL)
            self._fn = lambda texts: model.encode(texts, normalize_embeddings=True).tolist()
            self.description = f"{LOCAL_MODEL} (sentence-transformers)"
        except ImportError:
            try:
                from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2
                onnx = ONNXMiniLM_L6_V2()
                self._fn = lambda texts: [list(map(float, v)) for v in onnx(texts)]
                self.description = f"{LOCAL_MODEL} (Chroma ONNX)"
            except Exception as exc:                          # no chromadb or model download failed
                raise EmbedderError(
                    "The local embedding model needs 'chromadb' or 'sentence-transformers' "
                    f"(pip install -r requirements.txt). Details: {exc}") from exc

    def embed(self, texts: list[str]) -> list[list[float]]:
        return self._fn(texts) if texts else []


class BedrockEmbedder:
    """Amazon Titan Text Embeddings v2 (uses the AWS profile; no API key)."""

    name = "titan"
    description = f"{BEDROCK_EMBED_MODEL} (Amazon Bedrock)"

    def __init__(self, session=None, region: str = "us-east-1", model_id: str = BEDROCK_EMBED_MODEL):
        if session is None:
            import boto3
            session = boto3.Session()
        self.client = session.client("bedrock-runtime", region_name=region)
        self.model_id = model_id

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:                                       # Titan embeds one text per call
            resp = self.client.invoke_model(modelId=self.model_id, contentType="application/json",
                                            accept="application/json",
                                            body=json.dumps({"inputText": t[:8000], "normalize": True}))
            out.append(json.loads(resp["body"].read())["embedding"])
        return out



EMBEDDERS = ("local", "bedrock", "hash")


def get_embedder(kind: str = "local", session=None, region: str = "us-east-1"):
    kind = (kind or "local").lower()
    if kind == "hash":
        return HashEmbedder()
    if kind == "local":
        return LocalEmbedder()
    if kind == "bedrock":
        return BedrockEmbedder(session=session, region=region)
    raise EmbedderError(f"Unknown embedder {kind!r}. Choose one of: {', '.join(EMBEDDERS)}")
