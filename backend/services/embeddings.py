"""Text embeddings behind a small provider-independent interface.

Default provider: a local Sentence Transformers model.

Safety and privacy rules:
* The model is downloaded ONCE, explicitly, with
  ``python -m backend.manage download-embedding-model``. Only safetensors
  weights, configs and tokenizer files are fetched; pickle-based weight
  files (``*.bin``, ``*.pt``, ``*.pkl``) are never downloaded or loaded.
* At runtime the model is loaded from the local folder only
  (``local_files_only=True``), never from the network, and with
  ``trust_remote_code=False``.
* The model is loaded lazily on first use, never during API startup.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Protocol

import numpy as np
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")

DEFAULT_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
DEFAULT_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
DEFAULT_DIMENSION = 384
DEFAULT_PROVIDER = "local"
ONNX_MAX_SEQ_LENGTH = 256
ONNX_BATCH_SIZE = 32
REMOTE_BATCH_SIZE = 32
DEFAULT_REMOTE_TIMEOUT_SECONDS = 10.0
MAX_REMOTE_RESPONSE_BYTES = 2 * 1024 * 1024
HF_ROUTER_BASE_URL = "https://router.huggingface.co/hf-inference/models"

ALLOWED_MODEL_FILES = [
    "model.safetensors",
    "config.json",
    "config_sentence_transformers.json",
    "sentence_bert_config.json",
    "modules.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "vocab.txt",
    "1_Pooling/config.json",
]

FORBIDDEN_SUFFIXES = (".bin", ".pt", ".pth", ".pkl", ".pickle", ".ckpt", ".h5")


class EmbeddingError(RuntimeError):
    """Raised when embeddings cannot be produced."""


class Embedder(Protocol):
    model_name: str
    revision: str
    dimension: int

    def embed(self, texts: list[str]) -> np.ndarray:
        """Return float32 array (n, dimension), L2-normalized rows."""


def embedding_settings() -> dict[str, str | Path]:
    cache_dir = Path(os.getenv("EMBEDDING_CACHE_DIR", ".models"))
    if not cache_dir.is_absolute():
        cache_dir = PROJECT_ROOT / cache_dir

    return {
        "provider": os.getenv("EMBEDDING_PROVIDER", DEFAULT_PROVIDER).strip().lower() or DEFAULT_PROVIDER,
        "model_name": os.getenv("EMBEDDING_MODEL", DEFAULT_MODEL),
        "revision": os.getenv("EMBEDDING_MODEL_REVISION", DEFAULT_REVISION),
        "cache_dir": cache_dir,
    }


def _check_no_pickle_files(model_dir: Path) -> None:
    unsafe = [
        p.name for p in model_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in FORBIDDEN_SUFFIXES
    ]
    if unsafe:
        raise EmbeddingError(
            f"Refusing to load model: pickle-based files present {unsafe}"
        )
    if not (model_dir / "model.safetensors").is_file():
        raise EmbeddingError("Refusing to load model: model.safetensors missing")


def download_model() -> Path:
    """One-time download of the pinned model revision (network)."""

    from huggingface_hub import snapshot_download

    settings = embedding_settings()
    path = Path(snapshot_download(
        repo_id=settings["model_name"],
        revision=settings["revision"],
        cache_dir=str(settings["cache_dir"]),
        allow_patterns=ALLOWED_MODEL_FILES,
    ))
    _check_no_pickle_files(path)
    return path


def local_model_path() -> Path:
    """Locate the downloaded model without any network access."""

    from huggingface_hub import snapshot_download

    settings = embedding_settings()
    try:
        path = Path(snapshot_download(
            repo_id=settings["model_name"],
            revision=settings["revision"],
            cache_dir=str(settings["cache_dir"]),
            allow_patterns=ALLOWED_MODEL_FILES,
            local_files_only=True,
        ))
    except Exception as exc:
        raise EmbeddingError(
            "Embedding model is not downloaded. Run "
            "`python -m backend.manage download-embedding-model` once."
        ) from exc

    _check_no_pickle_files(path)
    return path


class SentenceTransformerEmbedder:
    """Local Sentence Transformers model on CPU."""

    def __init__(self) -> None:
        settings = embedding_settings()
        self.model_name = str(settings["model_name"])
        self.revision = str(settings["revision"])
        # Find the model files BEFORE importing sentence-transformers: that import loads PyTorch (several
        # hundred MB), which would exhaust a small server (e.g. 512 MB) just to report a missing model.
        model_path = local_model_path()

        from sentence_transformers import SentenceTransformer

        self._model = SentenceTransformer(
            str(model_path),
            device="cpu",
            local_files_only=True,
            trust_remote_code=False,
        )
        get_dimension = getattr(
            self._model, "get_embedding_dimension", None
        ) or self._model.get_sentence_embedding_dimension
        dimension = get_dimension()
        if not dimension:
            raise EmbeddingError("Could not determine embedding dimension")
        self.dimension = int(dimension)

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dimension), dtype="float32")

        vectors = self._model.encode(
            texts,
            batch_size=32,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return np.ascontiguousarray(vectors, dtype="float32")


def local_onnx_path(
    model_name: str | None = None,
    revision: str | None = None,
    model_dir: str | Path | None = None,
) -> Path:
    """Locate the local ONNX model directory without any network access."""
    if model_dir is not None:
        path = Path(model_dir)
    elif os.getenv("ONNX_MODEL_DIR", "").strip():
        configured = Path(os.getenv("ONNX_MODEL_DIR", "").strip())
        path = configured if configured.is_absolute() else PROJECT_ROOT / configured
    else:
        settings = embedding_settings()
        name = str(model_name or settings["model_name"]).replace("/", "--")
        rev = str(revision or settings["revision"])
        path = Path(settings["cache_dir"]) / "onnx" / f"{name}--{rev}"

    if not path.is_dir():
        raise EmbeddingError(
            "ONNX embedding model directory is missing. Export or place model.onnx and tokenizer.json first."
        )
    unsafe = [
        p.name for p in path.rglob("*")
        if p.is_file() and p.suffix.lower() in FORBIDDEN_SUFFIXES
    ]
    if unsafe:
        raise EmbeddingError(
            f"Refusing to load ONNX model: unsafe files present {unsafe}"
        )
    if not (path / "model.onnx").is_file() or not (path / "tokenizer.json").is_file():
        raise EmbeddingError(
            "ONNX embedding model files (model.onnx, tokenizer.json) are missing."
        )
    return path


def _default_onnx_dir(model_name: str, revision: str) -> Path:
    if os.getenv("ONNX_MODEL_DIR", "").strip():
        configured = Path(os.getenv("ONNX_MODEL_DIR", "").strip())
        return configured if configured.is_absolute() else PROJECT_ROOT / configured
    settings = embedding_settings()
    name = model_name.replace("/", "--")
    return Path(settings["cache_dir"]) / "onnx" / f"{name}--{revision}"


def prepare_onnx_model(
    source_dir: str | Path | None = None,
    target_dir: str | Path | None = None,
    model_name: str | None = None,
    revision: str | None = None,
) -> Path:
    """Export the pinned local safetensors model to ONNX and validate it with OnnxEmbedder."""
    settings = embedding_settings()
    resolved_name = str(model_name or settings["model_name"])
    resolved_revision = str(revision or settings["revision"])

    src = Path(source_dir) if source_dir is not None else local_model_path()
    _check_no_pickle_files(src)
    tokenizer_src = src / "tokenizer.json"
    if not tokenizer_src.is_file():
        raise EmbeddingError("tokenizer.json is missing from the source model directory.")

    dst = Path(target_dir) if target_dir is not None else _default_onnx_dir(resolved_name, resolved_revision)
    dst.mkdir(parents=True, exist_ok=True)
    onnx_dst = dst / "model.onnx"
    onnx_tmp = dst / ".model.onnx.tmp"
    tokenizer_dst = dst / "tokenizer.json"

    import torch
    from sentence_transformers import SentenceTransformer

    st_model = SentenceTransformer(
        str(src),
        device="cpu",
        local_files_only=True,
        trust_remote_code=False,
    )
    get_dimension = getattr(st_model, "get_embedding_dimension", None) or st_model.get_sentence_embedding_dimension
    dim = get_dimension()
    if int(dim or 0) != DEFAULT_DIMENSION:
        raise EmbeddingError(
            f"Expected {DEFAULT_DIMENSION}-dimensional model, got {dim}."
        )

    class _TransformerExportWrapper(torch.nn.Module):
        def __init__(self, module):
            super().__init__()
            self.module = module

        def forward(self, input_ids, attention_mask, token_type_ids):
            return self.module(
                input_ids=input_ids,
                attention_mask=attention_mask,
                token_type_ids=token_type_ids,
                return_dict=False,
            )[0]

    wrapper = _TransformerExportWrapper(st_model[0].auto_model.eval())
    dummy_ids = torch.ones((1, 16), dtype=torch.long)
    dummy_mask = torch.ones((1, 16), dtype=torch.long)
    dummy_types = torch.zeros((1, 16), dtype=torch.long)

    try:
        with torch.no_grad():
            torch.onnx.export(
                wrapper,
                (dummy_ids, dummy_mask, dummy_types),
                str(onnx_tmp),
                input_names=["input_ids", "attention_mask", "token_type_ids"],
                output_names=["last_hidden_state"],
                dynamic_axes={
                    "input_ids": {0: "batch", 1: "seq"},
                    "attention_mask": {0: "batch", 1: "seq"},
                    "token_type_ids": {0: "batch", 1: "seq"},
                    "last_hidden_state": {0: "batch", 1: "seq"},
                },
                opset_version=14,
                do_constant_folding=True,
                dynamo=False,
            )
        if not onnx_tmp.is_file() or onnx_tmp.stat().st_size == 0:
            raise EmbeddingError("ONNX export produced an empty model.onnx file.")
        os.replace(onnx_tmp, onnx_dst)
    finally:
        onnx_tmp.unlink(missing_ok=True)

    shutil.copy2(tokenizer_src, tokenizer_dst)

    embedder = OnnxEmbedder(
        model_dir=dst,
        model_name=resolved_name,
        revision=resolved_revision,
        dimension=DEFAULT_DIMENSION,
    )
    check = embedder.embed(["health check"])
    if check.shape != (1, DEFAULT_DIMENSION) or check.dtype != np.float32 or not np.isfinite(check).all():
        raise EmbeddingError("Exported ONNX model failed output validation.")
    return dst


class OnnxEmbedder:
    """Local ONNX Runtime embedder (no PyTorch or sentence-transformers imports)."""

    def __init__(
        self,
        model_dir: str | Path | None = None,
        model_name: str | None = None,
        revision: str | None = None,
        dimension: int = DEFAULT_DIMENSION,
    ) -> None:
        settings = embedding_settings()
        self.model_name = str(model_name or settings["model_name"])
        self.revision = str(revision or settings["revision"])
        self.dimension = int(dimension)

        # Validate ONNX files BEFORE importing onnxruntime/tokenizers.
        resolved_dir = local_onnx_path(self.model_name, self.revision, model_dir=model_dir)

        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer

            tokenizer = Tokenizer.from_file(str(resolved_dir / "tokenizer.json"))
            tokenizer.enable_truncation(max_length=ONNX_MAX_SEQ_LENGTH)
            tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")

            session_options = ort.SessionOptions()
            session_options.intra_op_num_threads = 1
            session_options.inter_op_num_threads = 1

            session = ort.InferenceSession(
                str(resolved_dir / "model.onnx"),
                sess_options=session_options,
                providers=["CPUExecutionProvider"],
            )
        except EmbeddingError:
            raise
        except Exception as exc:
            raise EmbeddingError(
                f"The ONNX embedding model could not be loaded ({type(exc).__name__})."
            ) from None

        self._tokenizer = tokenizer
        self._session = session
        self._input_names = {inp.name for inp in session.get_inputs()}

    def __repr__(self) -> str:
        return f"OnnxEmbedder(model_name={self.model_name!r}, dimension={self.dimension})"

    def _embed_batch(self, batch: list[str]) -> np.ndarray:
        encodings = self._tokenizer.encode_batch(batch)
        input_ids = np.array([enc.ids for enc in encodings], dtype=np.int64)
        attention_mask = np.array([enc.attention_mask for enc in encodings], dtype=np.int64)
        token_type_ids = np.array([enc.type_ids for enc in encodings], dtype=np.int64)

        feeds = {
            name: value
            for name, value in (
                ("input_ids", input_ids),
                ("attention_mask", attention_mask),
                ("token_type_ids", token_type_ids),
            )
            if name in self._input_names
        }
        if not feeds:
            raise EmbeddingError("ONNX embedding model has unexpected input names.")

        try:
            outputs = self._session.run(None, feeds)
        except Exception as exc:
            raise EmbeddingError(
                f"ONNX embedding inference failed ({type(exc).__name__})."
            ) from None

        if not outputs:
            raise EmbeddingError("ONNX embedding model returned no outputs.")

        token_embeddings = np.asarray(outputs[0], dtype=np.float32)
        if (
            token_embeddings.ndim != 3
            or token_embeddings.shape[0] != len(batch)
            or token_embeddings.shape[2] != self.dimension
            or not np.isfinite(token_embeddings).all()
        ):
            raise EmbeddingError("ONNX embedding model returned an unexpected output shape.")

        mask = attention_mask[..., None].astype(np.float32)
        summed = (token_embeddings * mask).sum(axis=1)
        counts = np.clip(mask.sum(axis=1), a_min=1e-9, a_max=None)
        pooled = np.asarray(summed / counts, dtype=np.float32)
        if not np.isfinite(pooled).all():
            raise EmbeddingError("ONNX embedding pooling produced non-finite values.")
        return _l2_normalize(pooled)

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dimension), dtype="float32")

        batches = [
            self._embed_batch(texts[i : i + ONNX_BATCH_SIZE])
            for i in range(0, len(texts), ONNX_BATCH_SIZE)
        ]
        if len(batches) == 1:
            return batches[0]
        return np.ascontiguousarray(np.vstack(batches), dtype="float32")


def _l2_normalize(vectors: np.ndarray) -> np.ndarray:
    """L2-normalize a 2D float32 array row-wise, rejecting zero vectors."""
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    if np.any(norms == 0):
        raise EmbeddingError("Remote embedding service returned a zero vector.")
    return np.ascontiguousarray(vectors / norms, dtype="float32")


def _parse_remote_vectors(payload: object, expected_rows: int, dimension: int) -> np.ndarray:
    """Validate and convert a JSON feature-extraction response into L2-normalized float32 vectors."""
    if not isinstance(payload, list) or len(payload) != expected_rows:
        raise EmbeddingError("Remote embedding response had an unexpected shape.")

    for row in payload:
        if not isinstance(row, list) or len(row) != dimension:
            raise EmbeddingError("Remote embedding response vector had an unexpected dimension.")
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in row):
            raise EmbeddingError("Remote embedding response contained non-numeric values.")

    vectors = np.asarray(payload, dtype="float32")
    if vectors.shape != (expected_rows, dimension) or not np.isfinite(vectors).all():
        raise EmbeddingError("Remote embedding response contained invalid or non-finite values.")
    return _l2_normalize(vectors)


class HuggingFaceInferenceEmbedder:
    """Remote Hugging Face Inference Providers embedder (zero local ML RAM)."""

    def __init__(
        self,
        api_token: str | None = None,
        model_name: str | None = None,
        revision: str | None = None,
        timeout: float | None = None,
        dimension: int = DEFAULT_DIMENSION,
        opener=None,
    ) -> None:
        settings = embedding_settings()
        token = (api_token if api_token is not None else os.getenv("HF_TOKEN", "")).strip()
        if not token:
            raise EmbeddingError(
                "Hugging Face embedding token is not configured (set HF_TOKEN)."
            )
        if timeout is None:
            raw_timeout = os.getenv("EMBEDDING_TIMEOUT_SECONDS", str(DEFAULT_REMOTE_TIMEOUT_SECONDS))
            try:
                timeout = float(raw_timeout)
            except ValueError as exc:
                raise EmbeddingError("EMBEDDING_TIMEOUT_SECONDS must be a number.") from exc
        if timeout <= 0:
            raise EmbeddingError("Embedding request timeout must be positive.")

        self._api_token = token
        self.model_name = str(model_name or settings["model_name"])
        self.revision = str(revision or settings["revision"])
        self.dimension = int(dimension)
        self.timeout = float(timeout)
        self._url = f"{HF_ROUTER_BASE_URL}/{self.model_name}/pipeline/feature-extraction"
        self._opener = opener or urllib.request.urlopen

    def __repr__(self) -> str:
        return f"HuggingFaceInferenceEmbedder(model_name={self.model_name!r}, dimension={self.dimension})"

    def _embed_batch(self, batch: list[str]) -> np.ndarray:
        body = json.dumps({
            "inputs": batch,
            "options": {"wait_for_model": True},
        }).encode("utf-8")

        request = urllib.request.Request(
            self._url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self._api_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )

        try:
            with self._opener(request, timeout=self.timeout) as response:
                raw = response.read(MAX_REMOTE_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise EmbeddingError("Remote embedding service rate limit reached (HTTP 429).") from None
            if exc.code == 503:
                raise EmbeddingError("Remote embedding service is temporarily unavailable (HTTP 503).") from None
            raise EmbeddingError(f"Remote embedding service returned HTTP {exc.code}.") from None
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError):
            raise EmbeddingError("Remote embedding service could not be reached.") from None

        if len(raw) > MAX_REMOTE_RESPONSE_BYTES:
            raise EmbeddingError("Remote embedding response exceeded the maximum allowed size.")

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise EmbeddingError("Remote embedding response was not valid JSON.") from None

        return _parse_remote_vectors(payload, len(batch), self.dimension)

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dimension), dtype="float32")

        batches = [
            self._embed_batch(texts[i : i + REMOTE_BATCH_SIZE])
            for i in range(0, len(texts), REMOTE_BATCH_SIZE)
        ]
        if len(batches) == 1:
            return batches[0]
        return np.ascontiguousarray(np.vstack(batches), dtype="float32")


# ------------------------------------------------------------------
# Process-wide provider (lazy, thread-safe)
# ------------------------------------------------------------------

_embedder: Embedder | None = None
_load_error: EmbeddingError | None = None
_embedder_lock = threading.Lock()


def get_embedder() -> Embedder:
    """The process-wide embedder.

    Local loading failures (missing files, blocked native torch DLLs) are cached in ``_load_error``
    because torch cannot be imported twice in one process. Remote provider selection is controlled
    explicitly via ``EMBEDDING_PROVIDER=huggingface``; transient remote API errors happen per-call
    in ``embed()`` and never poison the singleton.
    """
    global _embedder, _load_error
    if _embedder is None:
        with _embedder_lock:
            if _embedder is None:
                provider = str(embedding_settings()["provider"])
                if provider == "huggingface":
                    _embedder = HuggingFaceInferenceEmbedder()
                    return _embedder
                if provider not in ("local", "onnx"):
                    raise EmbeddingError(f"Unknown embedding provider {provider!r}.")
                if _load_error is not None:
                    raise _load_error
                try:
                    _embedder = OnnxEmbedder() if provider == "onnx" else SentenceTransformerEmbedder()
                except EmbeddingError as exc:
                    _load_error = exc
                    raise
                except Exception as exc:
                    _load_error = EmbeddingError(
                        f"The embedding model could not be loaded ({type(exc).__name__}); "
                        "semantic features are unavailable until the server is restarted."
                    )
                    raise _load_error from None
    return _embedder


def set_embedder(embedder: Embedder | None) -> None:
    """Replace the provider (used by tests and future providers); clears a remembered load failure."""
    global _embedder, _load_error
    with _embedder_lock:
        _embedder = embedder
        _load_error = None
