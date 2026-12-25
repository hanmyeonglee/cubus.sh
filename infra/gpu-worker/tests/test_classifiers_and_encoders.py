"""Unit tests for choice.cubus.sh classifier helpers and encoder normalization/v4-v5 extraction."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.models.base import InputTooLongError, l2_normalize_batch
from app.models.classifiers import (
    MAX_TOKENS,
    Special,
    _resolve_contradiction_index,
    _resolve_entailment_index,
    _resolve_nli_max_tokens,
    build_classification_item_result,
    build_nli_hypotheses,
    prepare_amber_item,
)
from app.models.encoders import _as_feature_tensor, _from_pretrained_local_first, _from_pretrained_with_dtype


class _FakeTokenizer:
    cls_token_id = 101
    sep_token_id = 102
    mask_token_id = 103
    pad_token_id = 0

    def __call__(self, texts: list[str], *, add_special_tokens: bool = False) -> dict[str, list[list[int]]]:
        assert not add_special_tokens
        return {"input_ids": [[idx + 1] * max(1, len(t.split())) for idx, t in enumerate(texts)]}


def test_prepare_amber_item_exact_layout_and_token_limit() -> None:
    tok = _FakeTokenizer()
    sp = Special.of(tok)
    names, seq = prepare_amber_item(
        tok,
        sp,
        text="hello world",
        labels={"billing": "Invoice questions", "tech": None},
        task="dept",
        prompt="Route ticket",
    )
    assert names == ["billing", "tech"]
    # [CLS, q_ids(2), SEP, s_ids(2), SEP, MASK, opt0(2), MASK, opt1(1), SEP]
    assert seq.ids[0] == sp.cls
    assert seq.ids[-1] == sp.sep
    assert len(seq.markers) == 2
    assert seq.ids[seq.markers[0]] == sp.mask
    assert seq.ids[seq.markers[1]] == sp.mask
    assert seq.spans[0] == (seq.markers[0] + 1, seq.markers[0] + 3)
    assert seq.spans[1] == (seq.markers[1] + 1, seq.markers[1] + 2)

    # Exceeding MAX_TOKENS raises InputTooLongError without silent truncation.
    huge_text = " ".join(["tok"] * MAX_TOKENS)
    with pytest.raises(InputTooLongError):
        prepare_amber_item(tok, sp, text=huge_text, labels=["a", "b"], task="t", prompt=None)


def test_build_nli_hypotheses_and_index_resolution() -> None:
    names, hyps = build_nli_hypotheses({"billing": "Invoices", "tech": ""}, prompt=None)
    assert names == ["billing", "tech"]
    assert hyps == ["This example is billing: Invoices.", "This example is tech."]

    names2, hyps2 = build_nli_hypotheses(["yes", "no"], prompt="The answer is")
    assert names2 == ["yes", "no"]
    assert hyps2 == ["The answer is yes", "The answer is no"]

    cfg_3 = SimpleNamespace(
        id2label={0: "entailment", 1: "neutral", 2: "contradiction"},
        model_type="xlm-roberta",
        max_position_embeddings=8194,
        pad_token_id=1,
    )
    assert _resolve_entailment_index(cfg_3) == 0
    assert _resolve_contradiction_index(cfg_3, 0) == 2
    assert _resolve_nli_max_tokens(cfg_3) == 8192

    cfg_2 = SimpleNamespace(id2label={0: "entailment", 1: "not_entailment"})
    assert _resolve_entailment_index(cfg_2) == 0
    assert _resolve_contradiction_index(cfg_2, 0) == 1


def test_classification_result_tie_order() -> None:
    res = build_classification_item_result(0, {"first": 0.5, "second": 0.5}, prompt_tokens=10)
    assert res["prediction"] == "first"
    assert [p["label"] for p in res["predictions"]] == ["first", "second"]


def test_l2_normalize_and_feature_tensor_v4_v5() -> None:
    vecs = l2_normalize_batch([[3.0, 4.0]], expected_dim=2)
    assert vecs[0][0] == pytest.approx(0.6)
    assert vecs[0][1] == pytest.approx(0.8)

    with pytest.raises(ValueError, match="expected 3"):
        l2_normalize_batch([[1.0, 2.0]], expected_dim=3)
    with pytest.raises(ValueError, match="non-finite"):
        l2_normalize_batch([[1.0, float("nan")]], expected_dim=2)

    raw = [[1.0, 2.0]]
    assert _as_feature_tensor(raw) == raw
    assert _as_feature_tensor(SimpleNamespace(pooler_output="pooled")) == "pooled"
    assert _as_feature_tensor(SimpleNamespace(pooler_output=None, image_embeds="img")) == "img"
    assert _as_feature_tensor(SimpleNamespace(pooler_output=None, audio_embeds="aud")) == "aud"


def test_from_pretrained_local_first_prefers_cache_and_falls_back() -> None:
    calls: list[dict[str, object]] = []

    class _CachedLoader:
        @classmethod
        def from_pretrained(cls, repo_id: str, **kwargs: object) -> str:
            calls.append({"repo_id": repo_id, **kwargs})
            return "cached-ok"

    assert _from_pretrained_local_first(_CachedLoader, "google/siglip2-base-patch16-224", cache_dir="/tmp") == "cached-ok"
    assert calls == [{"repo_id": "google/siglip2-base-patch16-224", "local_files_only": True, "cache_dir": "/tmp"}]

    calls.clear()

    class _CacheMissLoader:
        @classmethod
        def from_pretrained(cls, repo_id: str, **kwargs: object) -> str:
            calls.append({"repo_id": repo_id, **kwargs})
            if kwargs.get("local_files_only"):
                raise OSError("not in local cache")
            return "online-ok"

    assert _from_pretrained_local_first(_CacheMissLoader, "BAAI/bge-m3", cache_dir="/tmp") == "online-ok"
    assert len(calls) == 2
    assert calls[0]["local_files_only"] is True
    assert "local_files_only" not in calls[1]

    calls.clear()

    class _V4Loader:
        @classmethod
        def from_pretrained(
            cls,
            repo_id: str,
            *,
            cache_dir: str | None = None,
            torch_dtype: object = None,
            local_files_only: bool = False,
            use_safetensors: bool | None = None,
        ) -> str:
            calls.append(
                {
                    "repo_id": repo_id,
                    "cache_dir": cache_dir,
                    "torch_dtype": torch_dtype,
                    "local_files_only": local_files_only,
                    "use_safetensors": use_safetensors,
                }
            )
            return "v4-ok"

    assert _from_pretrained_with_dtype(_V4Loader, "laion/clap-htsat-unfused", cache_dir="/tmp", dtype="fp16") == "v4-ok"
    assert calls == [
        {
            "repo_id": "laion/clap-htsat-unfused",
            "cache_dir": "/tmp",
            "torch_dtype": "fp16",
            "local_files_only": True,
            "use_safetensors": None,
        }
    ]

    calls.clear()
    assert (
        _from_pretrained_with_dtype(
            _V4Loader, "google/siglip2-base-patch16-224", cache_dir="/tmp", dtype="fp16", use_safetensors=True
        )
        == "v4-ok"
    )
    assert calls == [
        {
            "repo_id": "google/siglip2-base-patch16-224",
            "cache_dir": "/tmp",
            "torch_dtype": "fp16",
            "local_files_only": True,
            "use_safetensors": True,
        }
    ]

    calls.clear()

    class _ValueErrorMissLoader:
        @classmethod
        def from_pretrained(cls, repo_id: str, **kwargs: object) -> str:
            calls.append({"repo_id": repo_id, **kwargs})
            if kwargs.get("local_files_only"):
                raise ValueError("Unrecognized processing class in partial local cache")
            return "online-after-valueerror"

    assert _from_pretrained_local_first(_ValueErrorMissLoader, "google/siglip2-base-patch16-224") == "online-after-valueerror"
    assert len(calls) == 2
    assert calls[0]["local_files_only"] is True
    assert "local_files_only" not in calls[1]

    import os
    assert os.environ.get("DISABLE_SAFETENSORS_CONVERSION") == "1"
