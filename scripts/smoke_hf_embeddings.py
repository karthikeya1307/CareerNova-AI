"""Safe local smoke test for HuggingFaceInferenceEmbedder.

Reads HF_TOKEN from the environment (never hardcoded or printed), sends one
single-text request and one multi-text batch request, and verifies shape,
384-d float32 dtype, finiteness, and L2 normalization.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.services.embeddings import EmbeddingError, HuggingFaceInferenceEmbedder


def _check_vectors(label: str, vectors: np.ndarray, expected_rows: int) -> None:
    if vectors.shape != (expected_rows, 384):
        raise AssertionError(f"{label}: expected shape ({expected_rows}, 384), got {vectors.shape}")
    if vectors.dtype != np.float32:
        raise AssertionError(f"{label}: expected dtype float32, got {vectors.dtype}")
    if not np.isfinite(vectors).all():
        raise AssertionError(f"{label}: vectors contain non-finite values")
    norms = np.linalg.norm(vectors, axis=1)
    max_norm_err = float(np.max(np.abs(norms - 1.0)))
    if not np.allclose(norms, 1.0, atol=1e-4):
        raise AssertionError(f"{label}: vectors are not L2-normalized (max norm error {max_norm_err:.6f})")
    print(f"[PASS] {label}: shape={vectors.shape}, dtype={vectors.dtype}, max_norm_err={max_norm_err:.2e}")


def main() -> int:
    if not os.getenv("HF_TOKEN", "").strip():
        print("[FAIL] HF_TOKEN is not set in the current environment.")
        return 1

    try:
        embedder = HuggingFaceInferenceEmbedder()

        t0 = time.perf_counter()
        single = embedder.embed(["Python backend developer"])
        dt_single_ms = (time.perf_counter() - t0) * 1000.0
        _check_vectors("single_text", single, expected_rows=1)
        print(f"       elapsed={dt_single_ms:.1f} ms")

        batch_texts = [
            "Python backend developer",
            "Data science and machine learning",
            "Frontend React UI intern",
        ]
        t1 = time.perf_counter()
        batch = embedder.embed(batch_texts)
        dt_batch_ms = (time.perf_counter() - t1) * 1000.0
        _check_vectors("batch_texts", batch, expected_rows=len(batch_texts))
        print(f"       elapsed={dt_batch_ms:.1f} ms")

        print("[PASS] Smoke test succeeded.")
        return 0
    except (EmbeddingError, AssertionError) as exc:
        print(f"[FAIL] {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
