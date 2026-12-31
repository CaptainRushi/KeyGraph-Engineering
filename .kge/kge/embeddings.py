"""Pluggable embedding backends with pure-Python cosine fallback and secret guards."""

from __future__ import annotations

import json
import math
import operator
import os
from pathlib import Path
import struct
import threading

from . import memory_text

DEFAULT_MODELS = {
    "fastembed": "BAAI/bge-small-en-v1.5",
    "ollama": "nomic-embed-text",
    "openai": "text-embedding-3-small",
}
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_OPENAI_URL = "https://api.openai.com/v1/embeddings"
# Calibrated on clean prose+aliases embeddings against the 30-prompt + 10-negative suite (28/30 pos, 0/10 FP).
DEFAULT_MIN_COSINE = 0.64

_MODEL_CACHE: dict[tuple[str, str], object] = {}
_CACHE_LOCK = threading.Lock()


_MODULE_AVAIL: dict[str, bool] = {}


def _has_module(name: str) -> bool:
    if name not in _MODULE_AVAIL:
        import importlib.util

        _MODULE_AVAIL[name] = importlib.util.find_spec(name) is not None
    return _MODULE_AVAIL[name]


def _read_config(root: Path | None) -> dict:
    if root is None:
        return {}
    path = Path(root) / ".kge" / "config.json"
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("semantic", {}) if isinstance(data, dict) and isinstance(data.get("semantic"), dict) else {}
    except (OSError, ValueError):
        return {}


def configured(root: Path | None = None, *, backend: str | None = None, model: str | None = None) -> tuple[str, str]:
    cfg = _read_config(root)
    raw_backend = (backend or os.environ.get("KGE_SEMANTIC_BACKEND") or cfg.get("backend") or "auto").strip().lower()
    if raw_backend not in ("auto", "fastembed", "ollama", "openai", "none"):
        raise ValueError(f"Unknown semantic backend {raw_backend!r}; expected auto, fastembed, ollama, openai, or none")
    if raw_backend == "auto":
        chosen = "fastembed" if _has_module("fastembed") else "none"
    else:
        chosen = raw_backend
    raw_model = (model or os.environ.get("KGE_EMBED_MODEL") or cfg.get("model") or DEFAULT_MODELS.get(chosen, "")).strip()
    return chosen, raw_model


def configured_min_cosine(root: Path | None = None, *, min_cosine=None) -> float:
    if min_cosine is not None:
        raw = min_cosine
        source = "min_cosine"
    else:
        env_raw = os.environ.get("KGE_MIN_COSINE")
        if env_raw is not None and env_raw.strip() != "":
            raw = env_raw.strip()
            source = "KGE_MIN_COSINE"
        else:
            cfg = _read_config(root)
            if "min_cosine" in cfg and cfg["min_cosine"] is not None:
                raw = cfg["min_cosine"]
                source = "semantic.min_cosine"
            else:
                return DEFAULT_MIN_COSINE
    if isinstance(raw, bool):
        raise ValueError(f"Invalid {source} value {raw!r}: expected a number between 0.0 and 1.0")
    try:
        value = float(raw)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Invalid {source} value {raw!r}: expected a number between 0.0 and 1.0") from error
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise ValueError(f"Invalid {source} value {raw!r}: expected a number between 0.0 and 1.0")
    return value


def is_remote_backend(backend: str) -> bool:
    return backend == "openai"


def check_safe_text(texts: list[str], *, remote: bool) -> None:
    for text in texts:
        if memory_text.SECRET.search(text) or memory_text.PRIVATE_MARKER.search(text) or memory_text.PRIVATE_FIELD.search(text):
            kind = "remote embedding API" if remote else "embedding index"
            raise ValueError(f"Refusing to send secret or private text to {kind}")


def normalize_vector(values) -> list[float]:
    vec = [float(x) for x in values]
    if not all(math.isfinite(x) for x in vec):
        raise ValueError("Embedding vector contains non-finite values")
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0:
        return vec
    return [x / norm for x in vec]


def pack_vector(values) -> bytes:
    vec = normalize_vector(values)
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vector(blob: bytes, dims: int) -> tuple[float, ...]:
    if len(blob) != dims * 4:
        raise ValueError("Corrupted embedding blob length")
    return struct.unpack(f"<{dims}f", blob)


def cosine_normalized(query_vec, doc_vec) -> float:
    return float(sum(map(operator.mul, query_vec, doc_vec)))


def batch_cosine(query_vec, items: list[tuple[str, str, int, bytes]]) -> list[tuple[str, str, float]]:
    """Compute dot products between an L2-normalized query vector and packed float32 blobs."""
    if not items:
        return []
    q_norm = normalize_vector(query_vec)
    dims = len(q_norm)
    valid = [(src, key, blob) for src, key, d, blob in items if d == dims and len(blob) == dims * 4]
    if not valid:
        return []
    if _has_module("numpy"):
        import numpy as np

        q = np.asarray(q_norm, dtype=np.float32)
        matrix = np.frombuffer(b"".join(blob for _, _, blob in valid), dtype=np.float32).reshape(len(valid), dims)
        scores = matrix @ q
        return [(valid[i][0], valid[i][1], float(scores[i])) for i in range(len(valid))]
    return [(src, key, cosine_normalized(q_norm, struct.unpack(f"<{dims}f", blob))) for src, key, blob in valid]


def _fastembed_cache_dirs() -> list[Path]:
    import tempfile

    dirs = []
    if env := os.environ.get("FASTEMBED_CACHE_PATH"):
        dirs.append(Path(env))
    dirs.append(Path(tempfile.gettempdir()) / "fastembed_cache")
    hf = os.environ.get("HF_HOME")
    if hf:
        dirs.append(Path(hf) / "hub")
    dirs.append(Path.home() / ".cache" / "huggingface" / "hub")
    dirs.append(Path.home() / ".cache" / "fastembed")
    return dirs


def is_model_cached(model_id: str) -> bool:
    import re

    if not model_id:
        return False
    # FastEmbed caches under fastembed_cache/models--qdrant--bge-small-en-v1.5-onnx-q or HF hub names.
    short = model_id.split("/")[-1].lower()
    pattern = re.compile(rf"(?:^|--){re.escape(short)}(?:$|-onnx)", re.I)
    for base in _fastembed_cache_dirs():
        if not base.is_dir():
            continue
        try:
            for entry in base.iterdir():
                if entry.is_dir() and pattern.search(entry.name):
                    if any(entry.rglob("*.onnx")):
                        return True
        except OSError:
            continue
    return False


def is_warm(backend: str, model_id: str) -> bool:
    with _CACHE_LOCK:
        return (backend, model_id) in _MODEL_CACHE


class FastEmbedBackend:
    name = "fastembed"
    remote = False

    def __init__(self, model_id: str, *, allow_download: bool = False):
        self.model_id = model_id
        self.allow_download = allow_download
        self._model = self._load()

    def _load(self):
        cache_key = (self.name, self.model_id)
        with _CACHE_LOCK:
            if cache_key in _MODEL_CACHE:
                return _MODEL_CACHE[cache_key]
            from fastembed import TextEmbedding

            kwargs = {"model_name": self.model_id}
            if not self.allow_download:
                kwargs["local_files_only"] = True
            try:
                model = TextEmbedding(**kwargs)
            except TypeError:
                if not self.allow_download and not is_model_cached(self.model_id):
                    raise RuntimeError(f"Model {self.model_id} is not cached locally; run 'kge reindex'")
                model = TextEmbedding(model_name=self.model_id)
            _MODEL_CACHE[cache_key] = model
            return model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        check_safe_text(texts, remote=False)
        fn = getattr(self._model, "passage_embed", None) or self._model.embed
        return [normalize_vector(v) for v in fn(texts)]

    def embed_query(self, text: str) -> list[float]:
        check_safe_text([text], remote=False)
        fn = getattr(self._model, "query_embed", None) or self._model.embed
        return normalize_vector(next(iter(fn([text]))))


def _validate_http_url(url: str, *, require_https_remote: bool) -> str:
    from urllib.parse import urlsplit

    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        raise ValueError(f"Invalid embedding endpoint URL {url!r}: expected http(s) URL")
    if require_https_remote and parsed.scheme != "https":
        if host not in ("localhost", "127.0.0.1", "::1") and os.environ.get("KGE_ALLOW_INSECURE_EMBED_URL") != "1":
            raise ValueError(f"Refusing to send API key over non-HTTPS URL {url!r}")
    return url.rstrip("/")


class OllamaBackend:
    name = "ollama"
    remote = False

    def __init__(self, model_id: str, url: str | None = None):
        self.model_id = model_id
        self.url = _validate_http_url(url or os.environ.get("KGE_OLLAMA_URL") or DEFAULT_OLLAMA_URL, require_https_remote=False)

    def _post(self, path: str, payload: dict) -> dict:
        import urllib.request

        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.url}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        import urllib.error

        if not texts:
            return []
        check_safe_text(texts, remote=False)
        try:
            body = self._post("/api/embed", {"model": self.model_id, "input": texts})
            if isinstance(body.get("embeddings"), list) and len(body["embeddings"]) == len(texts):
                return [normalize_vector(v) for v in body["embeddings"]]
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
        vectors = []
        for item in texts:
            body = self._post("/api/embeddings", {"model": self.model_id, "prompt": item})
            vectors.append(normalize_vector(body["embedding"]))
        return vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed_batch(texts)

    def embed_query(self, text: str) -> list[float]:
        return self._embed_batch([text])[0]


class OpenAICompatBackend:
    name = "openai"
    remote = True

    def __init__(self, model_id: str, url: str | None = None, api_key: str | None = None):
        self.model_id = model_id
        self.url = _validate_http_url((url or os.environ.get("KGE_EMBED_URL") or DEFAULT_OPENAI_URL).strip(), require_https_remote=True)
        self.api_key = (api_key or os.environ.get("KGE_EMBED_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
        if not self.api_key:
            raise ValueError("KGE_EMBED_API_KEY (or OPENAI_API_KEY) is required for openai semantic backend")

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        import urllib.request

        if not texts:
            return []
        # Strict privacy guard: never send unsanitized secrets or private markers off-device.
        check_safe_text(texts, remote=True)
        payload = json.dumps({"model": self.model_id, "input": texts}).encode("utf-8")
        req = urllib.request.Request(
            self.url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list) or len(data) != len(texts):
            raise ValueError("Unexpected embedding response payload length")
        if not all(
            isinstance(item, dict)
            and type(item.get("index")) is int
            and isinstance(item.get("embedding"), list)
            for item in data
        ):
            raise ValueError("Malformed embedding entry in response payload")
        rows = sorted(data, key=lambda item: item["index"])
        vectors = [normalize_vector(row["embedding"]) for row in rows]
        dims = len(vectors[0]) if vectors else 0
        if not dims or any(len(vec) != dims for vec in vectors):
            raise ValueError("Inconsistent embedding dimensions in response")
        return vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed_batch(texts)

    def embed_query(self, text: str) -> list[float]:
        return self._embed_batch([text])[0]


def get_backend(
    root: Path | None = None,
    *,
    backend: str | None = None,
    model: str | None = None,
    allow_download: bool = False,
    allow_load: bool = True,
):
    chosen, model_id = configured(root, backend=backend, model=model)
    if chosen == "none":
        return None
    if not allow_load and not is_warm(chosen, model_id):
        return None
    if chosen == "fastembed":
        if not _has_module("fastembed"):
            raise ValueError("fastembed is not installed: pip install 'keyword-engineering[semantic]'")
        if not allow_download and not is_warm(chosen, model_id) and not is_model_cached(model_id):
            return None
        return FastEmbedBackend(model_id, allow_download=allow_download)
    if chosen == "ollama":
        return OllamaBackend(model_id)
    if chosen == "openai":
        return OpenAICompatBackend(model_id)
    return None
