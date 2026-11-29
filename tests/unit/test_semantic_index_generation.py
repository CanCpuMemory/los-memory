"""Index generation identity: every input that changes a vector changes the generation.

The 2026-11-29 build at 256 and 512 tokens produced the *same* generation because
`compute_generation` omitted the tokenizer truncation. Two indexes with different
vectors were therefore indistinguishable by the only field a consumer checks.
"""
from __future__ import annotations

from memory_tool.semantic.index import compute_generation


def _generation(**overrides) -> str:
    base = {
        "model": "onnx:model_quantized.onnx",
        "model_sha256": "f" * 64,
        "dim": 384,
        "text_mode": "title_repeat_1200",
        "entries": [("a", "d1"), ("b", "d2")],
        "max_tokens": 256,
    }
    base.update(overrides)
    return compute_generation(**base)


def test_truncation_is_part_of_the_generation() -> None:
    assert _generation(max_tokens=256) != _generation(max_tokens=512)


def test_same_inputs_are_deterministic() -> None:
    assert _generation() == _generation()


def test_model_dimension_text_mode_and_entries_all_change_it() -> None:
    baseline = _generation()
    assert _generation(model="other") != baseline
    assert _generation(model_sha256="0" * 64) != baseline
    assert _generation(dim=768) != baseline
    assert _generation(text_mode="title_body") != baseline
    assert _generation(entries=[("a", "d1")]) != baseline
    assert _generation(entries=[("a", "changed")]) != baseline
