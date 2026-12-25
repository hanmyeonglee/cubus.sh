"""Pascal GTX 1060 3GB classification models (amber-150m & bge-m3-zeroshot-v2.0).

Preserves exact tokenization, banded/chunked SDPA attention, RoPE inv_freq FP32 restoration,
CPU-first FP16 downcasting, and scoring semantics from choice.cubus.sh.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import logging
import math
import os
from pathlib import Path
import shutil
import tempfile
from threading import Event, Lock, RLock
from typing import Any
from weakref import WeakSet

from app.models.base import (
    InputTooLongError,
    JobCancelledError,
    ModelLoadError,
    release_torch_cuda_cache,
    resolve_torch_device_and_dtype,
)

_logger = logging.getLogger(__name__)

# Amber 150M bounds for GTX 1060 3 GB (sm_61).
MAX_TOKENS = 7999
LONG = 2048
BLOCK = 1024
DEFAULT_TOKEN_BUDGET = 8192
MAX_SDPA_ATTN_ELEMENTS = 4 * 1024 * 1024
BANDED_ATTENTION_NAME = "amber_banded"

# BGE-M3 zero-shot NLI (XLMRobertaForSequenceClassification, 16 heads) bounds for GTX 1060 3 GB.
NLI_MAX_TOKENS = 8192
NLI_MAX_PAIRS_PER_BATCH = 8
NLI_TOKEN_BUDGET = 2048
NLI_MAX_ATTN_ELEMENTS = 2 * 1024 * 1024
NLI_CHUNKED_SDPA_NAME = "choice_chunked_sdpa"
NLI_CHUNKED_SDPA_THRESHOLD = 1024
NLI_SDPA_BLOCK = 256

AMBER_REPO_ID = "MLukauskas/amber-150m"
AMBER_REVISION = "51ee1bba1f9e71aae4bf65bde1d43216260b6aab"
AMBER_ALLOW_PATTERNS: tuple[str, ...] = (
    "uni_config.json",
    "model.safetensors",
    "amber_uni_core.py",
    "amber_uni_engine.py",
    "encoder/config.json",
    "encoder/tokenizer.json",
    "encoder/tokenizer_config.json",
    "README.md",
)

BGE_ZEROSHOT_REPO_ID = "MoritzLaurer/bge-m3-zeroshot-v2.0"
BGE_ZEROSHOT_REVISION = "9abf1c8aaeb82a2447809c20753ed0b106b76652"
BGE_ZEROSHOT_ALLOW_PATTERNS: tuple[str, ...] = (
    "config.json",
    "model.safetensors",
    "tokenizer.json",
    "sentencepiece.bpe.model",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "README.md",
)

_ATTN_REG_LOCK = Lock()
_REGISTERED_TARGETS: WeakSet[Any] = WeakSet()
_CHUNKED_REGISTERED_TARGETS: WeakSet[Any] = WeakSet()


class Band:
    """Sliding-window attention mask marker for unpadded long-sequence passes."""

    def __init__(self, window: int) -> None:
        if window <= 0:
            raise ValueError(f"Sliding window must be positive, got {window}.")
        self.window = int(window)


def banded_attention(
    module: Any,
    query: Any,
    key: Any,
    value: Any,
    attention_mask: Any,
    scaling: float | None = None,
    dropout: float = 0.0,
    **kwargs: Any,
) -> tuple[Any, None]:
    """Run O(L) blocked SDPA on sliding-window layers and standard SDPA on global layers."""
    import torch
    import torch.nn.functional as F

    del module, dropout, kwargs
    if isinstance(attention_mask, Band):
        if query.shape[0] != 1:
            raise ValueError("banded_attention requires an unpadded batch size of 1.")
        w, n = attention_mask.window, query.shape[2]
        pos = torch.arange(n, device=query.device)
        out = torch.empty_like(query)
        for s in range(0, n, BLOCK):
            e = min(n, s + BLOCK)
            a, b = max(0, s - w), min(n, e + w)
            near = (pos[s:e, None] - pos[None, a:b]).abs() <= w
            out[:, :, s:e] = F.scaled_dot_product_attention(
                query[:, :, s:e],
                key[:, :, a:b],
                value[:, :, a:b],
                attn_mask=near,
                scale=scaling,
            )
    else:
        out = F.scaled_dot_product_attention(
            query,
            key,
            value,
            attn_mask=attention_mask,
            scale=scaling,
        )
    return out.transpose(1, 2).contiguous(), None


def _register_banded_attention() -> None:
    from transformers import AttentionInterface

    with _ATTN_REG_LOCK:
        mapping = getattr(AttentionInterface, "_global_mapping", None)
        if isinstance(mapping, dict) and BANDED_ATTENTION_NAME in mapping:
            return
        if AttentionInterface in _REGISTERED_TARGETS and not isinstance(mapping, dict):
            return
        AttentionInterface.register(BANDED_ATTENTION_NAME, banded_attention)
        _REGISTERED_TARGETS.add(AttentionInterface)


def chunked_sdpa_attention(
    module: Any,
    query: Any,
    key: Any,
    value: Any,
    attention_mask: Any,
    scaling: float | None = None,
    dropout: float = 0.0,
    **kwargs: Any,
) -> tuple[Any, None]:
    """Run query-blocked full SDPA to bound O(L^2) attention memory on 3 GB GPUs."""
    import torch
    import torch.nn.functional as F

    del module, dropout, kwargs
    if attention_mask is None and query.shape[0] != 1:
        raise ValueError("chunked_sdpa_attention requires an unpadded batch size of 1 when attention_mask is None.")
    n = query.shape[2]
    if n <= NLI_SDPA_BLOCK:
        out = F.scaled_dot_product_attention(
            query,
            key,
            value,
            attn_mask=attention_mask,
            scale=scaling,
        )
        return out.transpose(1, 2).contiguous(), None

    out = torch.empty_like(query)
    mask_is_4d_full = (
        attention_mask is not None
        and hasattr(attention_mask, "shape")
        and len(attention_mask.shape) == 4
        and attention_mask.shape[2] == n
    )
    for s in range(0, n, NLI_SDPA_BLOCK):
        e = min(n, s + NLI_SDPA_BLOCK)
        block_mask = attention_mask[:, :, s:e, :] if mask_is_4d_full else attention_mask
        out[:, :, s:e] = F.scaled_dot_product_attention(
            query[:, :, s:e],
            key,
            value,
            attn_mask=block_mask,
            scale=scaling,
        )
    return out.transpose(1, 2).contiguous(), None


def _register_chunked_sdpa_attention() -> None:
    from transformers import AttentionInterface

    with _ATTN_REG_LOCK:
        mapping = getattr(AttentionInterface, "_global_mapping", None)
        if isinstance(mapping, dict) and NLI_CHUNKED_SDPA_NAME in mapping:
            return
        if AttentionInterface in _CHUNKED_REGISTERED_TARGETS and not isinstance(mapping, dict):
            return
        AttentionInterface.register(NLI_CHUNKED_SDPA_NAME, chunked_sdpa_attention)
        _CHUNKED_REGISTERED_TARGETS.add(AttentionInterface)


def _select_attention_impl(enc_cfg: Any, auto_model_cls: Any | None = None) -> str:
    if auto_model_cls is None:
        from transformers import AutoModel

        auto_model_cls = AutoModel

    mapping = getattr(auto_model_cls, "_model_mapping", None)
    if mapping is None:
        return "eager"
    try:
        model_cls = mapping[type(enc_cfg)]
    except (KeyError, TypeError):
        return "eager"
    return "sdpa" if getattr(model_cls, "_supports_sdpa", False) else "eager"


@dataclass(frozen=True, slots=True)
class Special:
    """Special token IDs required to assemble Amber uni-layout sequences."""

    cls: int
    sep: int
    mask: int
    pad: int

    @classmethod
    def of(cls, tok: Any) -> Special:
        missing = []
        values: dict[str, int] = {}
        for attr, field_name in (
            ("cls_token_id", "cls"),
            ("sep_token_id", "sep"),
            ("mask_token_id", "mask"),
            ("pad_token_id", "pad"),
        ):
            val = getattr(tok, attr, None)
            if isinstance(val, bool) or not isinstance(val, int):
                missing.append(attr)
            else:
                values[field_name] = val
        if missing:
            raise RuntimeError(f"Tokenizer is missing required special token IDs: {', '.join(missing)}.")
        return cls(**values)


@dataclass(frozen=True, slots=True)
class Seq:
    """Prepared uni-layout token sequence and option span offsets."""

    ids: list[int]
    markers: list[int]
    spans: list[tuple[int, int]]


@dataclass
class Batch:
    """Padded mini-batch tensors for UniModel.logits."""

    input_ids: Any
    attention_mask: Any
    seq: Any
    marker: Any
    start: Any
    end: Any
    question: Any
    slot: Any
    n_questions: int
    max_options: int

    def to(self, device: Any) -> Batch:
        import torch

        moved = {
            k: (v.to(device, non_blocking=True) if torch.is_tensor(v) else v)
            for k, v in self.__dict__.items()
        }
        return Batch(**moved)


def collate(seqs: list[Seq], owners: list[tuple[int, list[int]]], pad: int) -> Batch:
    """Collate variable-length uni sequences into a padded Batch."""
    import torch

    if not seqs:
        raise ValueError("Cannot collate an empty sequence list.")
    length = max(len(s.ids) for s in seqs)
    ids = torch.full((len(seqs), length), pad, dtype=torch.long)
    mask = torch.zeros((len(seqs), length), dtype=torch.long)
    seq_idx: list[int] = []
    marker: list[int] = []
    start: list[int] = []
    end: list[int] = []
    question: list[int] = []
    slot: list[int] = []

    for i, (s, (qi, slots)) in enumerate(zip(seqs, owners, strict=True)):
        ids[i, : len(s.ids)] = torch.tensor(s.ids, dtype=torch.long)
        mask[i, : len(s.ids)] = 1
        for m, (a, b), k in zip(s.markers, s.spans, slots, strict=True):
            seq_idx.append(i)
            marker.append(m)
            start.append(a)
            end.append(b)
            question.append(qi)
            slot.append(k)

    def _long_tensor(values: list[int]) -> Any:
        return torch.tensor(values, dtype=torch.long)

    return Batch(
        input_ids=ids,
        attention_mask=mask,
        seq=_long_tensor(seq_idx),
        marker=_long_tensor(marker),
        start=_long_tensor(start),
        end=_long_tensor(end),
        question=_long_tensor(question),
        slot=_long_tensor(slot),
        n_questions=max(question) + 1,
        max_options=max(slot) + 1,
    )


def _create_uni_model(encoder: Any, hidden: int, width: int | None = None, dropout: float = 0.1) -> Any:
    """Instantiate the Amber UniModel matching the checkpoint's encoder + option head state_dict."""
    import torch
    from torch import nn
    import torch.nn.functional as F

    class UniModel(nn.Module):
        def __init__(self, enc: nn.Module, h: int, w: int | None, drop: float) -> None:
            super().__init__()
            resolved_width = w if w is not None else h
            if h <= 0 or resolved_width <= 0:
                raise ValueError(f"hidden and width must be positive integers (got hidden={h}, width={resolved_width}).")
            self.encoder = enc
            self.head = nn.Sequential(
                nn.Linear(3 * h, resolved_width),
                nn.GELU(),
                nn.Dropout(drop),
                nn.Linear(resolved_width, 1),
            )

        def logits(self, batch: Batch, masks: dict[str, Any] | None = None) -> torch.Tensor:
            outputs = self.encoder(
                input_ids=batch.input_ids,
                attention_mask=batch.attention_mask if masks is None else masks,
            )
            h_out = outputs.last_hidden_state
            cs = F.pad(h_out.float().cumsum(1), (0, 0, 1, 0))
            lengths = (batch.end - batch.start).clamp(min=1).unsqueeze(-1).float()
            mean = (cs[batch.seq, batch.end] - cs[batch.seq, batch.start]) / lengths
            feats = torch.cat(
                [h_out[batch.seq, batch.marker].float(), mean, h_out[batch.seq, 0].float()],
                dim=-1,
            )
            head_dtype = self.head[0].weight.dtype
            score = self.head(feats.to(head_dtype)).squeeze(-1).float()
            out = torch.full((batch.n_questions, batch.max_options), float("-inf"), device=score.device)
            out[batch.question, batch.slot] = score
            return out

    return UniModel(encoder, hidden, width, dropout)


def _snapshot_inv_freq_buffers(model: Any) -> dict[str, Any]:
    import torch

    named_buffers = getattr(model, "named_buffers", None)
    if not callable(named_buffers):
        return {}
    try:
        entries = list(named_buffers(remove_duplicate=False))
    except TypeError:
        entries = list(named_buffers())
    snapshots: dict[str, Any] = {}
    for name, buf in entries:
        if name.endswith("inv_freq") and buf is not None:
            cloned = buf.detach().clone() if hasattr(buf, "detach") else buf
            snapshots[name] = cloned.to(dtype=torch.float32)
    return snapshots


def _restore_inv_freq_buffers(model: Any, snapshots: dict[str, Any], target_device: Any) -> None:
    import torch

    for name, orig_fp32 in snapshots.items():
        if "." in name:
            parent_path, buf_name = name.rsplit(".", 1)
            parent = model.get_submodule(parent_path)
        else:
            parent, buf_name = model, name
        restored = orig_fp32.to(device=target_device, dtype=torch.float32)
        buffers = getattr(parent, "_buffers", None)
        if isinstance(buffers, dict) and buf_name in buffers:
            buffers[buf_name] = restored
        else:
            setattr(parent, buf_name, restored)


def _resolve_entailment_index(config: Any) -> int:
    id2label = getattr(config, "id2label", None)
    if not isinstance(id2label, Mapping) or not id2label:
        raise RuntimeError("Sequence classification model config is missing id2label mapping.")
    matches: list[int] = []
    for raw_idx, raw_label in id2label.items():
        if isinstance(raw_label, str) and raw_label.strip().lower() == "entailment":
            if isinstance(raw_idx, bool):
                continue
            try:
                idx = int(raw_idx)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(f"Invalid id2label index {raw_idx!r}.") from exc
            if idx < 0:
                raise RuntimeError(f"Invalid negative id2label index {idx}.")
            matches.append(idx)
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected exactly one 'entailment' label in model config id2label, found {id2label!r}."
        )
    return matches[0]


def _resolve_contradiction_index(config: Any, entailment_idx: int) -> int | None:
    """Resolve optional contradiction / not_entailment class index for NLI multi-label mode."""
    id2label = getattr(config, "id2label", None)
    if not isinstance(id2label, Mapping):
        return None
    for raw_idx, raw_label in id2label.items():
        if not isinstance(raw_label, str) or isinstance(raw_idx, bool):
            continue
        norm = raw_label.strip().lower().replace("-", "_").replace(" ", "_")
        if norm in ("contradiction", "not_entailment"):
            try:
                idx = int(raw_idx)
            except (TypeError, ValueError):
                continue
            if idx >= 0 and idx != entailment_idx:
                return idx
    # Fallback for 2-label heads where the non-entailment slot is the other index.
    if len(id2label) == 2:
        for raw_idx in id2label:
            if isinstance(raw_idx, bool):
                continue
            try:
                idx = int(raw_idx)
            except (TypeError, ValueError):
                continue
            if idx >= 0 and idx != entailment_idx:
                return idx
    return None


def _resolve_nli_max_tokens(config: Any) -> int:
    raw_max_pos = getattr(config, "max_position_embeddings", None)
    if isinstance(raw_max_pos, int) and not isinstance(raw_max_pos, bool) and raw_max_pos > 0:
        model_type = str(getattr(config, "model_type", "") or "").strip().lower()
        if model_type in {"xlm-roberta", "roberta", "camembert"}:
            raw_pad = getattr(config, "pad_token_id", 1)
            pad_id = raw_pad if (isinstance(raw_pad, int) and not isinstance(raw_pad, bool) and raw_pad >= 0) else 1
            pos_limit = raw_max_pos - pad_id - 1
            if pos_limit > 0:
                return min(NLI_MAX_TOKENS, pos_limit)
        return min(NLI_MAX_TOKENS, raw_max_pos)
    return NLI_MAX_TOKENS


def _ensure_snapshot(
    model_dir: Path,
    *,
    repo_id: str,
    revision: str,
    allow_patterns: Sequence[str],
    required_files: Sequence[str],
    cache_dir: Path | None = None,
) -> Path:
    """Ensure a pinned Hugging Face snapshot exists locally, downloading atomically on first use."""
    if all((model_dir / rel).is_file() for rel in required_files):
        return model_dir

    from huggingface_hub import snapshot_download

    model_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{model_dir.name}.part.", dir=str(model_dir.parent)))
    try:
        _logger.info("Downloading pinned snapshot %s@%s into %s", repo_id, revision, model_dir)
        snapshot_download(
            repo_id=repo_id,
            revision=revision,
            local_dir=str(staging),
            cache_dir=str(cache_dir) if cache_dir else None,
            allow_patterns=list(allow_patterns),
        )
        missing = [rel for rel in required_files if not (staging / rel).is_file()]
        if missing:
            raise ModelLoadError(f"Downloaded snapshot for {repo_id} is missing required files: {missing}")

        if model_dir.exists():
            shutil.rmtree(model_dir)
        os.replace(staging, model_dir)
        return model_dir
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def build_classification_item_result(
    index: int,
    probabilities: Mapping[str, float],
    prompt_tokens: int,
) -> dict[str, Any]:
    """Build a choice.cubus.sh-compatible item result with descending predictions (stable tie order)."""
    if not probabilities:
        raise ValueError("Probabilities mapping must not be empty.")
    validated: list[tuple[str, float]] = []
    for label, score in probabilities.items():
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            raise ValueError("Classification scores must be finite numbers.")
        validated.append((str(label), float(score)))
    ordered = sorted(validated, key=lambda kv: -kv[1])
    top_label, top_score = ordered[0]
    return {
        "index": index,
        "prediction": top_label,
        "score": top_score,
        "probabilities": dict(validated),
        "predictions": [{"label": label, "score": score} for label, score in ordered],
        "prompt_tokens": int(prompt_tokens),
    }


def _softmax_floats(values: Sequence[float]) -> list[float]:
    if not values:
        return []
    m = max(values)
    exps = [math.exp(v - m) for v in values]
    total = sum(exps)
    if total <= 0.0 or not math.isfinite(total):
        raise ValueError("Model returned invalid classification scores.")
    return [e / total for e in exps]


def _sigmoid_float(value: float) -> float:
    if value >= 0.0:
        z = math.exp(-value)
        return 1.0 / (1.0 + z)
    z = math.exp(value)
    return z / (1.0 + z)


def prepare_amber_item(
    tokenizer: Any,
    special: Special,
    text: str,
    labels: list[str] | dict[str, str | None],
    task: str,
    prompt: str | None,
) -> tuple[list[str], Seq]:
    """Prepare uni-layout token sequence matching choice.cubus.sh/app/model.py exactly."""
    if not isinstance(text, str):
        raise ValueError("text must be a string.")
    if not isinstance(task, str) or not task.strip():
        raise ValueError("task must be a non-blank string.")
    if prompt is not None and not isinstance(prompt, str):
        raise ValueError("prompt must be a string or None.")

    if isinstance(labels, Mapping):
        label_names = list(labels.keys())
        option_texts = [
            v.strip() if (isinstance(v, str) and v.strip()) else k
            for k, v in labels.items()
        ]
    elif isinstance(labels, Sequence) and not isinstance(labels, (str, bytes, bytearray)):
        label_names = list(labels)
        option_texts = list(label_names)
    else:
        raise ValueError("labels must be a sequence or mapping of candidate labels.")

    if len(label_names) < 2:
        raise ValueError("At least 2 candidate labels are required.")
    if any(not isinstance(name, str) or not name.strip() for name in label_names):
        raise ValueError("Label names must be non-blank strings.")
    if len(set(label_names)) != len(label_names):
        raise ValueError("Label names must be unique.")

    instructions = (
        prompt.strip()
        if (isinstance(prompt, str) and prompt.strip())
        else f"Classify the text for task '{task.strip()}'."
    )

    encoded = tokenizer([instructions, text, *option_texts], add_special_tokens=False)["input_ids"]
    q_ids = list(encoded[0])
    s_ids = list(encoded[1])
    opt_ids = [list(item_ids) for item_ids in encoded[2:]]

    total_tokens = 4 + len(q_ids) + len(s_ids) + sum(1 + len(o) for o in opt_ids)
    if total_tokens > MAX_TOKENS:
        raise InputTooLongError(
            f"Prepared input length ({total_tokens} tokens) exceeds the {MAX_TOKENS:,}-token limit."
        )

    ids = [special.cls, *q_ids, special.sep, *s_ids, special.sep]
    markers: list[int] = []
    spans: list[tuple[int, int]] = []
    for opt in opt_ids:
        markers.append(len(ids))
        ids.append(special.mask)
        start = len(ids)
        ids.extend(opt)
        spans.append((start, len(ids)))
    ids.append(special.sep)
    return label_names, Seq(ids=ids, markers=markers, spans=spans)


def build_nli_hypotheses(
    labels: list[str] | dict[str, str | None],
    prompt: str | None,
) -> tuple[list[str], list[str]]:
    """Build exact NLI hypotheses matching choice.cubus.sh/app/model.py."""
    if isinstance(labels, Mapping):
        label_names = list(labels.keys())
    elif isinstance(labels, Sequence) and not isinstance(labels, (str, bytes, bytearray)):
        label_names = list(labels)
    else:
        raise ValueError("labels must be a sequence or mapping of candidate labels.")

    if len(label_names) < 2:
        raise ValueError("At least 2 candidate labels are required.")
    if any(not isinstance(name, str) or not name.strip() for name in label_names):
        raise ValueError("Label names must be non-blank strings.")
    if len(set(label_names)) != len(label_names):
        raise ValueError("Label names must be unique.")

    if isinstance(labels, Mapping):
        label_texts = [
            f"{k.strip()}: {v.strip()}" if (isinstance(v, str) and v.strip()) else k.strip()
            for k, v in labels.items()
        ]
    else:
        label_texts = [k.strip() for k in label_names]

    if isinstance(prompt, str) and prompt.strip():
        clean_prompt = prompt.strip()
        hypotheses = [f"{clean_prompt} {lt}" for lt in label_texts]
    else:
        hypotheses = [f"This example is {lt}." for lt in label_texts]
    return label_names, hypotheses


@dataclass(frozen=True, slots=True)
class _NliPair:
    item_idx: int
    label_idx: int
    ids: list[int]


class AmberClassifier:
    """Amber 150M uni-encoder classifier adapted for single-resident 3GB VRAM scheduling."""

    model_id: str = "amber-150m"
    aliases: tuple[str, ...] = (AMBER_REPO_ID,)
    capabilities: tuple[str, ...] = ("classify",)
    dim: int | None = None
    is_subprocess: bool = False

    def __init__(
        self,
        *,
        models_dir: Path,
        cache_dir: Path | None = None,
        precision: str | None = None,
    ) -> None:
        self._model_dir = models_dir / self.model_id
        self._cache_dir = cache_dir
        self._precision = precision
        self._model: Any = None
        self._tokenizer: Any = None
        self._special: Special | None = None
        self._device_obj: Any = None
        self._device: str | None = None
        self._requested_device: str | None = None
        self._banded: bool = False
        self._sliding_window: int = 64
        self._op_lock = RLock()

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def loaded_device(self) -> str | None:
        return self._device

    @property
    def requested_device(self) -> str | None:
        return self._requested_device

    def load(self, device: str) -> None:
        with self._op_lock:
            if self._model is not None and self._requested_device == device:
                return
            if self._model is not None:
                self.unload()

            import torch
            from safetensors.torch import load_file
            from transformers import AutoConfig, AutoModel, AutoTokenizer

            model_dir = _ensure_snapshot(
                self._model_dir,
                repo_id=AMBER_REPO_ID,
                revision=AMBER_REVISION,
                allow_patterns=AMBER_ALLOW_PATTERNS,
                required_files=(
                    "uni_config.json",
                    "model.safetensors",
                    "encoder/config.json",
                    "encoder/tokenizer.json",
                    "encoder/tokenizer_config.json",
                ),
                cache_dir=self._cache_dir,
            )

            torch_device, dtype = resolve_torch_device_and_dtype(device, self._precision)
            _logger.info("Loading %s from %s on %s (dtype=%s)", self.model_id, model_dir, torch_device, dtype)

            cfg = json.loads((model_dir / "uni_config.json").read_text(encoding="utf-8"))
            layout = str(cfg.get("layout", ""))
            if layout != "uni":
                raise ValueError(f"Unsupported Amber layout {layout!r}; expected 'uni'.")
            hidden = int(cfg["hidden"])
            width = int(cfg["width"]) if cfg.get("width") is not None else hidden
            dropout = float(cfg.get("dropout", 0.1))

            encoder_dir = model_dir / "encoder"
            weights_path = model_dir / "model.safetensors"
            model: Any = None
            tok: Any = None
            try:
                enc_cfg = AutoConfig.from_pretrained(str(encoder_dir), local_files_only=True)
                tok = AutoTokenizer.from_pretrained(str(encoder_dir), local_files_only=True)
                sp = Special.of(tok)

                _register_banded_attention()
                attn_impl = _select_attention_impl(enc_cfg, AutoModel)
                encoder = AutoModel.from_config(enc_cfg, attn_implementation=attn_impl)
                model = _create_uni_model(encoder, hidden=hidden, width=width, dropout=dropout)

                # Load weights on CPU first to avoid holding duplicate copies on the 3 GB GPU.
                state_dict = load_file(str(weights_path), device="cpu")
                model.load_state_dict(state_dict, strict=True)
                del state_dict
                inv_freq_snapshots = _snapshot_inv_freq_buffers(model) if dtype == torch.float16 else {}
                if dtype == torch.float16 and torch_device.type != "cpu":
                    model = model.to(dtype=dtype)
                model = model.to(device=torch_device, dtype=dtype).eval()
                if dtype == torch.float16 and inv_freq_snapshots:
                    _restore_inv_freq_buffers(model, inv_freq_snapshots, torch_device)
                    del inv_freq_snapshots
            except BaseException:
                del model
                del tok
                release_torch_cuda_cache()
                raise

            base_attn = getattr(encoder.config, "_attn_implementation", None) or attn_impl
            raw_sliding_window = getattr(enc_cfg, "sliding_window", None)
            if raw_sliding_window is None:
                raw_sliding_window = getattr(enc_cfg, "local_attention", 128) // 2
            sliding_window = int(raw_sliding_window)
            if sliding_window <= 0:
                raise ValueError(f"Encoder sliding_window must be positive, got {sliding_window}.")
            banded = getattr(enc_cfg, "model_type", None) == "modernbert" and base_attn == "sdpa" and layout == "uni"

            self._model = model
            self._tokenizer = tok
            self._special = sp
            self._device_obj = torch_device
            self._device = str(torch_device)
            self._requested_device = device
            self._banded = banded
            self._sliding_window = sliding_window

    def unload(self) -> None:
        with self._op_lock:
            if self._model is None and self._tokenizer is None:
                return
            _logger.info("Unloading %s from %s", self.model_id, self._device)
            self._model = None
            self._tokenizer = None
            self._special = None
            self._device_obj = None
            self._device = None
            self._requested_device = None
            release_torch_cuda_cache()

    def classify_items(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        cancel_event: Event | None = None,
        token_budget: int = DEFAULT_TOKEN_BUDGET,
    ) -> dict[str, Any]:
        if not items:
            return {"model": self.model_id, "results": [], "usage": {"prompt_tokens": 0, "total_tokens": 0}}
        with self._op_lock:
            if self._model is None or self._tokenizer is None or self._special is None:
                raise RuntimeError("amber-150m is not loaded; call load(device) first.")
            import torch

            prepared: dict[int, tuple[list[str], Seq, bool]] = {}
            for idx, item in enumerate(items):
                label_names, seq = prepare_amber_item(
                    self._tokenizer,
                    self._special,
                    item["text"],
                    item["labels"],
                    item.get("task", "decision"),
                    item.get("prompt"),
                )
                prepared[idx] = (label_names, seq, bool(item.get("multi_label", False)))

            order = sorted(prepared, key=lambda idx: len(prepared[idx][1].ids))
            results: list[dict[str, Any] | None] = [None] * len(items)

            def _run_group(group: list[int]) -> None:
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("amber-150m classification cancelled.")
                seqs = [prepared[idx][1] for idx in group]
                owners = [(qi, list(range(len(seqs[qi].markers)))) for qi in range(len(group))]
                batch = collate(seqs, owners, self._special.pad).to(self._device_obj)
                seq_len = int(batch.input_ids.shape[1])

                if self._banded and seq_len > LONG:
                    _register_banded_attention()
                    enc_cfg = self._model.encoder.config
                    prev_attn = enc_cfg._attn_implementation
                    enc_cfg._attn_implementation = BANDED_ATTENTION_NAME
                    try:
                        logits = self._model.logits(
                            batch,
                            masks={
                                "full_attention": None,
                                "sliding_attention": Band(self._sliding_window),
                            },
                        )
                    finally:
                        enc_cfg._attn_implementation = prev_attn
                else:
                    logits = self._model.logits(batch)

                logits_cpu = logits.float().cpu()
                softmax_cpu = torch.softmax(logits_cpu, dim=-1)
                sigmoid_cpu = torch.sigmoid(logits_cpu)
                for qi, item_idx in enumerate(group):
                    label_names, seq, multi_label = prepared[item_idx]
                    n_opts = len(label_names)
                    src = sigmoid_cpu if multi_label else softmax_cpu
                    probs = [float(v) for v in src[qi, :n_opts].tolist()]
                    if len(probs) != n_opts or any(not math.isfinite(v) or not (0.0 <= v <= 1.0) for v in probs):
                        raise RuntimeError("Model returned invalid classification scores.")
                    probabilities = dict(zip(label_names, probs, strict=True))
                    results[item_idx] = build_classification_item_result(item_idx, probabilities, len(seq.ids))

            with torch.inference_mode():
                group: list[int] = []
                longest = 0
                for idx in order:
                    seq_len = len(prepared[idx][1].ids)
                    next_longest = max(longest, seq_len)
                    next_count = len(group) + 1
                    if group and (
                        (self._banded and seq_len > LONG)
                        or next_count * next_longest > token_budget
                        or next_count * next_longest * next_longest > MAX_SDPA_ATTN_ELEMENTS
                    ):
                        _run_group(group)
                        group = []
                        longest = 0
                    group.append(idx)
                    longest = max(longest, seq_len)
                    if self._banded and seq_len > LONG:
                        _run_group(group)
                        group = []
                        longest = 0
                if group:
                    _run_group(group)

            finalized = [r for r in results if r is not None]
            if len(finalized) != len(items):
                raise RuntimeError("amber-150m did not produce results for all items.")
            total_tokens = sum(int(r["prompt_tokens"]) for r in finalized)
            return {
                "model": self.model_id,
                "results": finalized,
                "usage": {"prompt_tokens": total_tokens, "total_tokens": total_tokens},
            }

    def run(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        device: str,
        cancel_event: Event,
    ) -> dict[str, Any]:
        del device
        if operation != "classify":
            raise ValueError(f"Unsupported operation {operation!r} for {self.model_id}.")
        return self.classify_items(payload["items"], cancel_event=cancel_event)


class BgeM3ZeroShotClassifier:
    """BGE-M3 Zero-Shot v2.0 NLI classifier adapted for single-resident 3GB VRAM scheduling."""

    model_id: str = "bge-m3-zeroshot-v2.0"
    aliases: tuple[str, ...] = (BGE_ZEROSHOT_REPO_ID,)
    capabilities: tuple[str, ...] = ("classify",)
    dim: int | None = None
    is_subprocess: bool = False

    def __init__(
        self,
        *,
        models_dir: Path,
        cache_dir: Path | None = None,
        precision: str | None = None,
    ) -> None:
        self._model_dir = models_dir / self.model_id
        self._cache_dir = cache_dir
        self._precision = precision
        self._model: Any = None
        self._tokenizer: Any = None
        self._pad_token_id: int = 1
        self._entailment_idx: int = 0
        self._contradiction_idx: int | None = None
        self._max_tokens: int = NLI_MAX_TOKENS
        self._device_obj: Any = None
        self._device: str | None = None
        self._requested_device: str | None = None
        self._chunked_sdpa: bool = False
        self._op_lock = RLock()

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def loaded_device(self) -> str | None:
        return self._device

    @property
    def requested_device(self) -> str | None:
        return self._requested_device

    def load(self, device: str) -> None:
        with self._op_lock:
            if self._model is not None and self._requested_device == device:
                return
            if self._model is not None:
                self.unload()

            import torch
            from transformers import AutoConfig, AutoModelForSequenceClassification, AutoTokenizer

            model_dir = _ensure_snapshot(
                self._model_dir,
                repo_id=BGE_ZEROSHOT_REPO_ID,
                revision=BGE_ZEROSHOT_REVISION,
                allow_patterns=BGE_ZEROSHOT_ALLOW_PATTERNS,
                required_files=(
                    "config.json",
                    "model.safetensors",
                    "tokenizer.json",
                    "sentencepiece.bpe.model",
                    "tokenizer_config.json",
                ),
                cache_dir=self._cache_dir,
            )

            torch_device, dtype = resolve_torch_device_and_dtype(device, self._precision)
            _logger.info("Loading %s from %s on %s (dtype=%s)", self.model_id, model_dir, torch_device, dtype)

            model: Any = None
            tok: Any = None
            try:
                cfg = AutoConfig.from_pretrained(str(model_dir), local_files_only=True)
                tok = AutoTokenizer.from_pretrained(str(model_dir), use_fast=True, local_files_only=True)
                pad_token_id = getattr(tok, "pad_token_id", None)
                if pad_token_id is None:
                    pad_token_id = getattr(cfg, "pad_token_id", None)
                if isinstance(pad_token_id, bool) or not isinstance(pad_token_id, int) or pad_token_id < 0:
                    raise RuntimeError("NLI tokenizer/config is missing a valid non-negative integer pad_token_id.")

                _register_chunked_sdpa_attention()
                attn_impl = _select_attention_impl(cfg, AutoModelForSequenceClassification)
                try:
                    model = AutoModelForSequenceClassification.from_pretrained(
                        str(model_dir),
                        local_files_only=True,
                        use_safetensors=True,
                        attn_implementation=attn_impl,
                    )
                except TypeError:
                    model = AutoModelForSequenceClassification.from_pretrained(
                        str(model_dir),
                        local_files_only=True,
                        use_safetensors=True,
                    )

                active_cfg = getattr(model, "config", cfg)
                entailment_idx = _resolve_entailment_index(active_cfg)
                contradiction_idx = _resolve_contradiction_index(active_cfg, entailment_idx)
                max_tokens = _resolve_nli_max_tokens(active_cfg)

                inv_freq_snapshots = _snapshot_inv_freq_buffers(model) if dtype == torch.float16 else {}
                # CPU-first FP16 conversion so 250k x 1024 embeddings never allocate FP32 VRAM on a 3 GB GPU.
                if dtype == torch.float16 and torch_device.type != "cpu":
                    model = model.to(dtype=dtype)
                model = model.to(device=torch_device, dtype=dtype).eval()
                if dtype == torch.float16 and inv_freq_snapshots:
                    _restore_inv_freq_buffers(model, inv_freq_snapshots, torch_device)
                    del inv_freq_snapshots
            except BaseException:
                del model
                del tok
                release_torch_cuda_cache()
                raise

            base_attn = getattr(active_cfg, "_attn_implementation", None) or attn_impl
            self._model = model
            self._tokenizer = tok
            self._pad_token_id = pad_token_id
            self._entailment_idx = entailment_idx
            self._contradiction_idx = contradiction_idx
            self._max_tokens = max_tokens
            self._device_obj = torch_device
            self._device = str(torch_device)
            self._requested_device = device
            self._chunked_sdpa = base_attn == "sdpa"

    def unload(self) -> None:
        with self._op_lock:
            if self._model is None and self._tokenizer is None:
                return
            _logger.info("Unloading %s from %s", self.model_id, self._device)
            self._model = None
            self._tokenizer = None
            self._device_obj = None
            self._device = None
            self._requested_device = None
            release_torch_cuda_cache()

    def classify_items(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        cancel_event: Event | None = None,
        token_budget: int = NLI_TOKEN_BUDGET,
        max_pairs_per_batch: int = NLI_MAX_PAIRS_PER_BATCH,
    ) -> dict[str, Any]:
        if not items:
            return {"model": self.model_id, "results": [], "usage": {"prompt_tokens": 0, "total_tokens": 0}}
        with self._op_lock:
            if self._model is None or self._tokenizer is None:
                raise RuntimeError("bge-m3-zeroshot-v2.0 is not loaded; call load(device) first.")
            import torch

            prepared: dict[int, tuple[list[str], list[list[int]], bool]] = {}
            all_pairs: list[_NliPair] = []
            pair_rows: dict[tuple[int, int], list[float]] = {}

            for idx, item in enumerate(items):
                text = item["text"]
                labels = item["labels"]
                prompt = item.get("prompt")
                multi_label = bool(item.get("multi_label", False))
                label_names, hypotheses = build_nli_hypotheses(labels, prompt)
                encoded = self._tokenizer(
                    [text] * len(hypotheses),
                    hypotheses,
                    add_special_tokens=True,
                    truncation=False,
                    padding=False,
                )
                pair_ids = [list(seq_ids) for seq_ids in encoded["input_ids"]]
                if len(pair_ids) != len(label_names):
                    raise ValueError("Tokenizer returned unexpected number of NLI pairs.")
                longest_pair = max((len(ids) for ids in pair_ids), default=0)
                if longest_pair > self._max_tokens:
                    raise InputTooLongError(
                        f"Prepared input length ({longest_pair} tokens) exceeds the {self._max_tokens:,}-token limit."
                    )
                prepared[idx] = (label_names, pair_ids, multi_label)
                for label_idx, ids in enumerate(pair_ids):
                    all_pairs.append(_NliPair(item_idx=idx, label_idx=label_idx, ids=ids))

            all_pairs.sort(key=lambda pair: len(pair.ids))

            def _run_nli_group(group: list[_NliPair]) -> None:
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("bge-m3-zeroshot-v2.0 classification cancelled.")
                max_len = max(len(pair.ids) for pair in group)
                input_ids = torch.full((len(group), max_len), self._pad_token_id, dtype=torch.long)
                attention_mask = torch.zeros((len(group), max_len), dtype=torch.long)
                for row_idx, pair in enumerate(group):
                    n = len(pair.ids)
                    input_ids[row_idx, :n] = torch.tensor(pair.ids, dtype=torch.long)
                    attention_mask[row_idx, :n] = 1
                input_ids = input_ids.to(self._device_obj, non_blocking=True)
                attention_mask = attention_mask.to(self._device_obj, non_blocking=True)

                outputs: Any = None
                logits_tensor: Any = None
                try:
                    if self._chunked_sdpa and max_len > NLI_CHUNKED_SDPA_THRESHOLD:
                        if len(group) != 1:
                            raise RuntimeError("choice_chunked_sdpa requires an unpadded batch size of 1.")
                        _register_chunked_sdpa_attention()
                        cfg = self._model.config
                        prev_attn = cfg._attn_implementation
                        cfg._attn_implementation = NLI_CHUNKED_SDPA_NAME
                        try:
                            outputs = self._model(input_ids=input_ids, attention_mask=attention_mask)
                        finally:
                            cfg._attn_implementation = prev_attn
                    else:
                        outputs = self._model(input_ids=input_ids, attention_mask=attention_mask)

                    logits_tensor = outputs.logits
                    rows = logits_tensor.float().cpu().tolist()
                finally:
                    del input_ids, attention_mask, outputs, logits_tensor

                if len(rows) != len(group):
                    raise RuntimeError("NLI model returned unexpected batch logit count.")
                for row_idx, pair in enumerate(group):
                    row = rows[row_idx]
                    if not isinstance(row, list) or len(row) <= self._entailment_idx:
                        raise RuntimeError("NLI model returned logits missing entailment index.")
                    pair_rows[(pair.item_idx, pair.label_idx)] = [float(v) for v in row]

            with torch.inference_mode():
                group: list[_NliPair] = []
                longest = 0
                for pair in all_pairs:
                    seq_len = len(pair.ids)
                    next_longest = max(longest, seq_len)
                    next_count = len(group) + 1
                    if group and (
                        next_count > max_pairs_per_batch
                        or (self._chunked_sdpa and seq_len > NLI_CHUNKED_SDPA_THRESHOLD)
                        or next_count * next_longest > token_budget
                        or next_count * next_longest * next_longest > NLI_MAX_ATTN_ELEMENTS
                    ):
                        _run_nli_group(group)
                        group = []
                        longest = 0
                    group.append(pair)
                    longest = max(longest, seq_len)
                    if (self._chunked_sdpa and seq_len > NLI_CHUNKED_SDPA_THRESHOLD) or len(group) >= max_pairs_per_batch:
                        _run_nli_group(group)
                        group = []
                        longest = 0
                if group:
                    _run_nli_group(group)

            results: list[dict[str, Any]] = []
            for item_idx in range(len(items)):
                label_names, pair_ids, multi_label = prepared[item_idx]
                rows_for_item = [pair_rows[(item_idx, li)] for li in range(len(label_names))]
                if multi_label:
                    probs: list[float] = []
                    for row in rows_for_item:
                        ent = row[self._entailment_idx]
                        if not math.isfinite(ent):
                            raise RuntimeError("Model returned non-finite entailment score.")
                        if self._contradiction_idx is not None and self._contradiction_idx < len(row):
                            contra = row[self._contradiction_idx]
                            if not math.isfinite(contra):
                                raise RuntimeError("Model returned non-finite contradiction score.")
                            probs.append(_softmax_floats([ent, contra])[0])
                        else:
                            probs.append(_sigmoid_float(ent))
                else:
                    ent_scores = [row[self._entailment_idx] for row in rows_for_item]
                    if any(not math.isfinite(s) for s in ent_scores):
                        raise RuntimeError("Model returned invalid classification scores.")
                    probs = _softmax_floats(ent_scores)

                probabilities = dict(zip(label_names, probs, strict=True))
                total_tokens = sum(len(ids) for ids in pair_ids)
                results.append(build_classification_item_result(item_idx, probabilities, total_tokens))

            grand_total = sum(int(r["prompt_tokens"]) for r in results)
            return {
                "model": self.model_id,
                "results": results,
                "usage": {"prompt_tokens": grand_total, "total_tokens": grand_total},
            }

    def run(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        device: str,
        cancel_event: Event,
    ) -> dict[str, Any]:
        del device
        if operation != "classify":
            raise ValueError(f"Unsupported operation {operation!r} for {self.model_id}.")
        return self.classify_items(payload["items"], cancel_event=cancel_event)
