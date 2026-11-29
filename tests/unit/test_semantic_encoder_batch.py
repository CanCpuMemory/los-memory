"""Regression: the ONNX encoder must handle a batch of *different* lengths.

The first production build failed with onnxruntime's "Could not create tensor from
given input list" because `load_onnx_encoder` enabled truncation but not padding:
`encode_batch` returned ragged id lists. The fix is padding + numpy pooling +
32-record chunks. Without a model these tests skip; with
`LOS_MEMORY_SEMANTIC_MODEL_DIR` set they pin the batch contract.
"""
from __future__ import annotations

import os

import pytest

MODEL_DIR = os.environ.get("LOS_MEMORY_SEMANTIC_MODEL_DIR", "")


@pytest.mark.skipif(not MODEL_DIR or not os.path.isdir(MODEL_DIR),
                    reason="set LOS_MEMORY_SEMANTIC_MODEL_DIR to an ONNX model dir")
def test_varying_length_texts_encode_in_one_batch() -> None:
    from memory_tool.semantic import load_onnx_encoder

    encoder = load_onnx_encoder(MODEL_DIR)
    vectors = encoder.encode_passages(["短", "这是一段更长的文本" * 40])
    assert len(vectors) == 2
    assert len(vectors[0]) == len(vectors[1]) == encoder.dim


@pytest.mark.skipif(not MODEL_DIR or not os.path.isdir(MODEL_DIR),
                    reason="set LOS_MEMORY_SEMANTIC_MODEL_DIR to an ONNX model dir")
def test_query_and_passage_share_the_dimension() -> None:
    from memory_tool.semantic import load_onnx_encoder

    encoder = load_onnx_encoder(MODEL_DIR)
    query = encoder.encode_query("混合检索")
    assert len(query) == encoder.dim
    assert abs(sum(value * value for value in query) - 1.0) < 1e-3
