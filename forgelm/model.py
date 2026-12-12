import inspect
import logging
import os
import re
from typing import Any, Dict, Optional, Tuple

# NOTE: Heavy ML imports (torch, transformers AutoModelForCausalLM/AutoTokenizer/
# BitsAndBytesConfig, peft helpers) are deferred to function bodies so
# `import forgelm.model` is cheap. Eagerly importing torch/peft here costs
# ~3-5s of CLI startup per invocation (peft pulls transformers which pulls
# torch). See closure-plan F-performance-101.

logger = logging.getLogger("forgelm.model")

# MoE expert-count attribute names across architectures: Mixtral / Phi-MoE
# expose ``num_local_experts``; Qwen2/Qwen3-MoE expose ``num_experts``;
# DeepSeek-V3 exposes ``n_routed_experts``. Gating only on ``num_local_experts``
# silently no-ops the entire moe block for Qwen3/DeepSeek (F-P3-FABLE-07).
_MOE_EXPERT_COUNT_ATTRS = ("num_local_experts", "num_experts", "n_routed_experts")


# ---------------------------------------------------------------------------
# Hub revision pinning + provenance recording (Art. 11 / Annex IV, model side)
# ---------------------------------------------------------------------------
#
# The contract this section exists to keep: **never record a commit SHA that
# came from anywhere other than the load that actually happened.**  A missing
# pin is honest; a wrong pin is not.  Every helper below therefore resolves a
# SHA *first*, hands that exact SHA to ``from_pretrained(..., revision=...)``,
# and only registers it as provenance *after* the load returns.  The dataset
# side of the same contract lives in ``forgelm.data`` — see
# ``_RESOLVED_DATASET_REVISIONS`` there.

# Roles a pinned model load can play.  The role is part of the registry key so
# two roles that happen to name the same repo (Llama-Guard as both safety
# classifier and LLM judge) cannot overwrite each other's provenance when only
# one of them was pinned.
#
# These strings are **registry keys and manifest values**: an auditor reading
# a two-year-old manifest matches on them, so they are part of the artefact
# contract and must never be renamed.  All six live here — the judge and the
# GRPO reward roles used to be declared in ``judge.py`` and ``trainer.py``,
# which put three files in the business of defining one registry's key space
# and made "is this role already taken?" a three-file question.
ROLE_BASE_MODEL = "base_model"  # the weights that are fine-tuned
# NOTE: ``ROLE_FIT_CHECK`` is currently declared but unused.  ``fit_check.py``
# forwards ``model.revision`` straight into its ``AutoConfig.from_pretrained``
# probe, so that load *is* pinned — but it never calls
# :func:`prepare_revision_pin` / :func:`record_loaded_revision`, so nothing is
# registered under this role and no ``component_revisions`` entry appears for
# it.  Reserved, not wired; wiring it is a ``fit_check.py`` change.
ROLE_FIT_CHECK = "fit_check"  # AutoConfig probe for the VRAM estimate — no weights loaded
ROLE_SAFETY_CLASSIFIER = "safety_classifier"  # harm classifier behind the auto-revert gate
ROLE_TEACHER_MODEL = "teacher_model"  # local teacher whose generations become training data
ROLE_LLM_JUDGE = "llm_judge"  # local judge whose score feeds the auto-revert gate
ROLE_GRPO_REWARD_MODEL = "grpo_reward_model"  # the objective GRPO optimises against

# Bounded wait for every Hugging Face Hub metadata call this package makes.
#
# ``HfApi().model_info()`` / ``.dataset_info()`` default to ``timeout=None``,
# which is not "the library's sensible default" but *no timeout at all*: a
# black-holed connection (a DROP-ing corporate firewall, a hijacked DNS
# answer) hangs the caller forever.  Revision resolution now runs on every
# online load whether or not a pin is configured, and it runs *before*
# training starts — including in the fully-cached case, where the load itself
# would previously have needed no network at all.  So an unbounded metadata
# call converts a run that used to work offline-by-accident into one that
# never begins.  Every failure here is best-effort and degrades to
# ``unresolved``, so a short ceiling costs at most a provenance record.
HUB_API_TIMEOUT_SECONDS = 10.0

# Provenance for model loads this process pinned *and* completed, keyed by
# ``(role, repo_id)``.  The ONLY sanctioned source for the model-revision keys
# of an Annex IV training manifest.  Entries are written after the load
# returns, never before, so a failed load leaves no claim behind.
_RESOLVED_MODEL_REVISIONS: Dict[Tuple[str, str], Dict[str, Any]] = {}

# Env vars that force HF into offline mode.  Read from the environment rather
# than ``huggingface_hub.constants`` because ``forgelm.cli._config_load`` sets
# them at CLI start-up from ``model.offline``, which can happen after
# ``huggingface_hub`` has already imported and frozen its constants.  Mirrors
# ``forgelm.data._HF_OFFLINE_ENV_VARS`` — and must keep mirroring it.  This
# tuple omitted ``TRANSFORMERS_OFFLINE`` while the data side included it, so
# an operator who air-gapped a box with ``TRANSFORMERS_OFFLINE=1`` alone got
# no dataset lookup (correct) but a full round of model-revision lookups
# (wrong), from a comment that claimed the two were the same list.
_HF_OFFLINE_ENV_VARS = ("HF_HUB_OFFLINE", "HF_DATASETS_OFFLINE", "TRANSFORMERS_OFFLINE")
_FALSEY_ENV_VALUES = frozenset({"", "0", "false", "no", "off"})


def _hf_offline_mode() -> bool:
    """True when the environment forbids outbound Hugging Face Hub traffic."""
    return any(os.environ.get(var, "").strip().lower() not in _FALSEY_ENV_VALUES for var in _HF_OFFLINE_ENV_VARS)


def _offline_load_kwargs(offline: bool = False) -> Dict[str, bool]:
    """Pass cache-only behavior explicitly when HF was imported before CLI setup."""
    return {"local_files_only": True} if offline or _hf_offline_mode() else {}


def _model_cache_kwargs(cache: Dict[str, bool], revision: Optional[str]) -> Dict[str, Any]:
    """Transformers probes adapter_config.json separately using only adapter_kwargs."""
    if not cache:
        return {}
    adapter: Dict[str, Any] = dict(cache)
    if revision is not None:
        adapter["revision"] = revision
    return {**cache, "adapter_kwargs": adapter}


def _cached_adapter_path(path: str, *, offline: bool) -> str:
    return _checkpoint_path(path, None, offline=offline)


def _checkpoint_path(path: str, revision: Optional[str], *, offline: bool) -> str:
    """Resolve a single local snapshot before loaders can build Hub request headers."""
    if not offline:
        return path
    if os.path.isdir(path):
        return os.path.abspath(path)
    from huggingface_hub import snapshot_download

    kwargs = {"revision": revision} if revision is not None else {}
    return snapshot_download(path, local_files_only=True, **kwargs)


def _normalize_model_revision(revision: Optional[str]) -> Optional[str]:
    """Canonicalize full Hub commit IDs while leaving symbolic refs untouched."""
    if revision and len(revision) == 40 and all(char in "0123456789abcdefABCDEF" for char in revision):
        return revision.lower()
    return revision


def prepare_revision_pin(
    repo_id: str,
    *,
    role: str,
    requested: Optional[str] = None,
    offline: bool = False,
) -> Tuple[Optional[str], Dict[str, Any]]:
    """Resolve ``repo_id``'s commit and return what the caller must pin the load to.

    Returns ``(pin, record)``.  **The caller must pass ``pin`` straight into
    the load** as ``from_pretrained(..., revision=pin)``. Callers that write
    provenance must hand ``record`` to :func:`record_loaded_revision` only
    after the load has returned successfully. Resolving here and loading unpinned
    reproduces the exact defect this module was written to remove: a SHA
    obtained by an independent Hub query, written down as though the load had
    used it.

    ``pin`` is the resolved 40-hex commit SHA when one could be confirmed,
    otherwise the requested revision (full commit SHAs use lowercase for Hub
    cache lookup),
    otherwise ``None`` (today's unpinned behaviour, unchanged).

    ``record`` is :func:`forgelm.compliance.resolve_model_revision`'s dict plus
    two keys: ``role``, and ``revision_pinned`` — the exact string handed to
    ``revision=``, which may be a moving ref.  ``revision_resolved`` stays
    what the resolver returned: a confirmed SHA or ``None``, never the
    requested literal echoed back.

    Best-effort throughout; never raises.  A provenance helper that can abort
    a fourteen-hour training run is the worse trade.

    Import-direction note: ``resolve_model_revision`` lives in
    ``compliance`` and is imported lazily inside the function body, so no
    import-time cycle exists and ``import forgelm.model`` stays cheap.  The
    alternative — duplicating ~90 lines of Hub-resolution logic here — would
    put two versions of the honesty rules in the tree, which is the more
    expensive mistake.
    """
    from .compliance import resolve_model_revision

    record = resolve_model_revision(repo_id, requested=requested, offline=offline or _hf_offline_mode())
    record["role"] = role

    resolved = record.get("revision_resolved")
    pin = resolved or _normalize_model_revision(requested)
    record["revision_pinned"] = pin

    source = record.get("resolution_source")
    if resolved:
        logger.info("Pinning %s '%s' to Hub commit %s (%s).", role, repo_id, resolved, source)
    elif requested and source != "local_path":
        logger.warning(
            "%s '%s': no commit SHA could be confirmed for %r (%s).",
            role,
            repo_id,
            requested,
            source,
        )
    elif source != "local_path":
        logger.warning(
            "%s '%s' is loading UNPINNED (%s) — the repo's default branch can move, so this run "
            "is not byte-reproducible from the config alone.  Set the matching revision field to pin it.",
            role,
            repo_id,
            source,
        )
    return pin, record


def record_loaded_revision(record: Dict[str, Any]) -> None:
    """Register a completed, pinned load as provenance.

    Call this **after** the load returns, never before.  Records a load that
    never happened is the same class of lie as recording a SHA the load never
    used.
    """
    repo_id = record.get("repo_id")
    role = record.get("role")
    if not repo_id or not role:
        return
    _RESOLVED_MODEL_REVISIONS[(role, repo_id)] = dict(record)


def get_loaded_model_revision(repo_id: str, role: str = ROLE_BASE_MODEL) -> Optional[Dict[str, Any]]:
    """Return the provenance record for a completed, pinned load in this process.

    ``None`` means no load in this process recorded a revision for that
    ``(role, repo_id)`` — the path is local, resolution was unavailable
    (offline, no ``huggingface_hub``, Hub unreachable), or nothing has been
    loaded yet (``forgelm compliance-only`` writes a manifest without ever
    loading the model).  Callers must treat ``None`` as "unknown" and must
    not substitute any other value for it.
    """
    record = _RESOLVED_MODEL_REVISIONS.get((role, repo_id))
    return dict(record) if record is not None else None


def get_all_loaded_model_revisions() -> "list[Dict[str, Any]]":
    """Every completed pinned load this process recorded, across all roles.

    Backs ``model_lineage.component_revisions`` (see
    :func:`forgelm.compliance._component_revisions_block`).  Until it existed,
    the only reader of the registry was
    :func:`forgelm.compliance._base_model_revision_block`, which asks for
    ``ROLE_BASE_MODEL`` alone — so the safety classifier, the LLM judge, the
    GRPO reward model and the synthetic-data teacher all resolved a revision,
    pinned their load to it, recorded it here, and had it discarded.  That is
    what made :func:`prepare_revision_pin`'s "the manifest will record …"
    warning false for four of the six roles.

    Sorted by ``(role, repo_id)`` so the manifest is byte-stable across runs
    that load the same models in a different order — the artefact is hashed
    and diffed, and dict-insertion order is not a property an auditor should
    have to reason about.  Copies are returned; mutating them cannot corrupt
    the registry.
    """
    return [dict(record) for _key, record in sorted(_RESOLVED_MODEL_REVISIONS.items())]


def _resolve_expert_count(model_config: Any) -> Optional[int]:
    """Return the MoE expert count from whichever attribute the architecture
    exposes, or ``None`` when the model is not a recognised MoE checkpoint."""
    for attr in _MOE_EXPERT_COUNT_ATTRS:
        val = getattr(model_config, attr, None)
        if isinstance(val, int) and val > 0:
            return val
    return None


def _resolve_peft_flags(config: Any) -> "Tuple[bool, bool, str]":
    """Derive ``(use_dora, use_rslora, method)`` from the canonical ``lora.method``
    plus the deprecated boolean shortcuts.

    Single source of truth shared by the transformers and unsloth backends so
    identical YAML trains the same algorithm regardless of ``model.backend`` —
    previously the unsloth path read only the boolean shortcuts and silently
    downgraded ``method: dora``/``rslora`` to plain LoRA (F-P3-FABLE-09).
    """
    peft_method = getattr(config.lora, "method", "lora")
    use_dora = config.lora.use_dora or peft_method == "dora"
    use_rslora = getattr(config.lora, "use_rslora", False) or peft_method == "rslora"
    return use_dora, use_rslora, peft_method


def _resolve_bnb_compute_dtype(dtype_str: str):
    import torch

    if not dtype_str or dtype_str == "auto":
        return torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    normalized = str(dtype_str).lower()
    if normalized in ("bf16", "bfloat16"):
        return torch.bfloat16
    if normalized in ("fp16", "float16"):
        return torch.float16
    if normalized in ("fp32", "float32"):
        return torch.float32
    raise ValueError(f"Unsupported bnb_4bit_compute_dtype: {dtype_str!r}")


def _unsloth_accepts_revision(loader: Any) -> bool:
    """Require named keyword parameters for both the pin and the remap opt-out."""
    try:
        parameters = inspect.signature(loader.from_pretrained).parameters
    except (TypeError, ValueError) as e:  # unsigned C callable / builtin
        logger.debug("Could not introspect FastLanguageModel.from_pretrained: %s", e)
        return False
    keyword_kinds = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    return all(
        name in parameters and parameters[name].kind in keyword_kinds for name in ("revision", "use_exact_model_name")
    )


class _RevisionPinError(RuntimeError):
    """A model load cannot guarantee the requested Hub revision."""


def _require_revision_sha(pin: str) -> str:
    """Reject a moving ref when the caller needs all loads at one immutable commit."""
    if len(pin) != 40 or any(char not in "0123456789abcdefABCDEF" for char in pin):
        raise _RevisionPinError(
            f"Hub revision {pin!r} could not be resolved to a commit SHA. "
            "Use the original 40-hex commit SHA or make the requested ref available in the Hub cache."
        )
    return pin.lower()


def _unsloth_pin_kwargs(loader: Any, pin: Optional[str]) -> Dict[str, Any]:
    """Build kwargs for a verifiable immutable Unsloth load, or fail before loading."""
    if pin is None:
        return {}
    if not _unsloth_accepts_revision(loader):
        raise _RevisionPinError(
            "The installed Unsloth loader cannot pin a base model: it must expose both 'revision' and "
            "'use_exact_model_name'. Upgrade Unsloth or use the transformers backend."
        )
    return {"revision": _require_revision_sha(pin), "use_exact_model_name": True}


def _verify_unsloth_pin(model: Any, repo_id: str, pin: Optional[str]) -> None:
    """Check the loaded model's Transformers metadata before claiming provenance."""
    if pin is None:
        return
    config = getattr(model, "config", None)
    loaded_repo = getattr(config, "name_or_path", None)
    loaded_sha = getattr(config, "_commit_hash", None)
    if (
        not isinstance(loaded_repo, str)
        or loaded_repo.casefold() != repo_id.casefold()
        or not isinstance(loaded_sha, str)
        or loaded_sha.casefold() != pin.casefold()
    ):
        raise _RevisionPinError(
            f"Unsloth did not verify the requested base model {repo_id!r} at {pin!r}: "
            f"the loaded model reports repo {loaded_repo!r}, commit {loaded_sha!r}. "
            "Use the transformers backend if Unsloth remaps this model or does not report its commit."
        )


def _benchmark_base_revision(base_path: str, configured_base: str, revision: Optional[str]) -> Optional[str]:
    """Apply the configured revision only to the same benchmark base."""
    if revision is None or base_path == configured_base:
        return revision
    if os.path.isdir(base_path):
        return None
    if not os.path.isdir(configured_base) and base_path.casefold() == configured_base.casefold():
        return revision
    logger.warning(
        "model.revision applies to %r, not benchmark base %r. "
        "Use a config with model.name_or_path and revision for the benchmark base to pin this load.",
        configured_base,
        base_path,
    )
    return None


def _prepare_explicit_revision(repo_id: str, revision: Optional[str], *, offline: bool = False) -> Optional[str]:
    """Resolve an opt-in post-training Hub revision without querying for unset or local inputs."""
    if revision is None:
        return None
    if os.path.isdir(repo_id):
        if os.path.isfile(os.path.join(repo_id, "adapter_config.json")):
            raise _RevisionPinError(
                "A Hub revision requires the base model ID as the model argument. "
                "Pass the local PEFT checkpoint separately with --adapter (adapter= in Python)."
            )
        return None
    pin, _ = prepare_revision_pin(repo_id, role=ROLE_BASE_MODEL, requested=revision, offline=offline)
    return _require_revision_sha(pin) if pin is not None else None


def _reject_unsloth_unsupported_overrides(config: Any) -> None:
    """Refuse ``training.rope_scaling`` / ``training.sliding_window_attention`` on the unsloth backend.

    Both are edits to the transformers config (see :func:`_build_model_kwargs`), which this backend never builds;
    honouring neither would train with the model's own RoPE / attention window under a YAML that asked for more.
    The CLI calls this when the config loads, so ``--dry-run`` fails too; :func:`_load_unsloth` calls it again for
    library callers.  (It lives here, not in the schema, to keep ``config.py`` within its deferred-split line budget.)
    """
    if getattr(getattr(config, "model", None), "backend", None) != "unsloth":
        return
    ignored = [
        name
        for name in ("rope_scaling", "sliding_window_attention")
        if getattr(getattr(config, "training", None), name, None)
    ]
    if ignored:
        from .config import ConfigError

        raise ConfigError(
            f"training.{' and training.'.join(ignored)} {'is' if len(ignored) == 1 else 'are'} not supported by "
            f"the unsloth backend. Set model.backend: transformers to apply {'it' if len(ignored) == 1 else 'them'}, "
            "or remove the setting."
        )


def _load_unsloth(config: Any) -> Tuple[Any, Any]:
    """Load model, tokenizer and LoRA via Unsloth, verifying any Hub pin before recording it."""
    _reject_unsloth_unsupported_overrides(config)

    try:
        from unsloth import FastLanguageModel
    except ImportError as e:
        raise ImportError(
            "unsloth backend requires the 'unsloth' extra. Install with: pip install 'forgelm[unsloth]'"
        ) from e

    repo_id = config.model.name_or_path
    requested = getattr(config.model, "revision", None)
    pin: Optional[str] = None
    record: Dict[str, Any] = {}
    if not os.path.isdir(repo_id):
        if requested is None:
            # Unsloth may map an unpinned base to a different repository.
            # Leave that default intact and do not claim a pin for those weights.
            logger.warning(
                "Unsloth is loading %r UNPINNED. Set model.revision to pin this load or use the transformers backend.",
                repo_id,
            )
        elif _unsloth_accepts_revision(FastLanguageModel):
            pin, record = prepare_revision_pin(
                repo_id, role=ROLE_BASE_MODEL, requested=requested, offline=getattr(config.model, "offline", False)
            )
        else:
            # Fail before doing a metadata lookup or loading weights.
            pin = requested
    pin_kwargs = _unsloth_pin_kwargs(FastLanguageModel, pin)
    if getattr(config.model, "offline", False) or _hf_offline_mode():
        pin_kwargs["local_files_only"] = True

    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=config.model.name_or_path,
        max_seq_length=config.model.max_length,
        dtype=None,  # Auto detection
        load_in_4bit=config.model.load_in_4bit,
        # Forward the resolved flag so `model.trust_remote_code: true` is honoured
        # on the unsloth path too; the sibling inference._load_unsloth does the
        # same. Omitting it silently loaded with Unsloth's default (False),
        # failing custom-architecture repos that the operator explicitly trusted.
        trust_remote_code=getattr(config.model, "trust_remote_code", False),
        **pin_kwargs,
    )
    _verify_unsloth_pin(model, repo_id, pin)

    use_dora, use_rslora, peft_method = _resolve_peft_flags(config)
    if peft_method == "pissa":
        # Unsloth's get_peft_model has no init_lora_weights="pissa" path; dropping
        # it silently would train plain LoRA under a config that asked for PiSSA.
        from .config import ConfigError

        raise ConfigError(
            "lora.method='pissa' is not supported by the unsloth backend. Use "
            "model.backend='transformers' for PiSSA, or choose another lora.method."
        )
    logger.info(
        "Setting up Unsloth LoRA configuration (method=%s, DoRA=%s, rsLoRA=%s)...",
        peft_method,
        use_dora,
        use_rslora,
    )
    model = FastLanguageModel.get_peft_model(
        model,
        r=config.lora.r,
        target_modules=config.lora.target_modules,
        lora_alpha=config.lora.alpha,
        lora_dropout=config.lora.dropout,
        bias=config.lora.bias,
        use_gradient_checkpointing="unsloth",
        use_rslora=use_rslora,
        use_dora=use_dora,
    )
    if record:
        if not record["revision_resolved"]:
            from .compliance import MODEL_REVISION_LOADED_VERIFIED

            record["revision_resolved"] = pin
            record["resolution_source"] = MODEL_REVISION_LOADED_VERIFIED
        record_loaded_revision(record)
    else:
        # A successful unpinned reload supersedes the previous claim for this model.
        _RESOLVED_MODEL_REVISIONS.pop((ROLE_BASE_MODEL, repo_id), None)
    return model, tokenizer


def _load_tokenizer(config: Any, trust_remote_code: bool, revision: Optional[str] = None) -> Any:
    """Load AutoTokenizer (or AutoProcessor for VLMs) and ensure pad_token is set.

    ``revision`` is the same pin the weights are loaded at.  Pinning the
    weights but not the tokenizer would let a tokenizer from a moved default
    branch diverge from the checkpoint while the manifest reports a pin — a
    config-claimed guarantee that is only three-quarters true, which is worse
    than no claim at all.
    """
    offline_kwargs = _offline_load_kwargs(getattr(config.model, "offline", False) is True)
    mm_cfg = getattr(config.model, "multimodal", None)
    if mm_cfg and mm_cfg.enabled:
        logger.info("Multimodal VLM mode enabled — loading with AutoProcessor.")
        from transformers import AutoProcessor

        tokenizer = AutoProcessor.from_pretrained(
            config.model.name_or_path, trust_remote_code=trust_remote_code, revision=revision, **offline_kwargs
        )
    else:
        from transformers import AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(
            config.model.name_or_path, trust_remote_code=trust_remote_code, revision=revision, **offline_kwargs
        )

    # AutoProcessor (VLM) wraps the text tokenizer under ``.tokenizer`` and does
    # not itself expose pad_token/pad_token_id; operate on the inner tokenizer so
    # the multimodal path doesn't AttributeError (F-P3-FABLE-11).
    pad_target = getattr(tokenizer, "tokenizer", tokenizer)
    if hasattr(pad_target, "pad_token") and pad_target.pad_token is None:
        logger.info("Tokenizer has no pad_token, using eos_token as pad_token.")
        pad_target.pad_token = pad_target.eos_token
    return tokenizer


def _device_map_for(config: Any, is_distributed: bool):
    """Pick a from_pretrained device_map suited to the current environment."""
    import torch

    if is_distributed:
        logger.info("Distributed training detected — skipping device_map.")
        return None
    if config.model.load_in_4bit:
        # 4-bit quantization needs device_map for layer placement
        return "auto"
    if torch.cuda.is_available():
        # Single GPU: place entire model on GPU without device_map="auto"
        # (which can split across CPU/GPU and break gradients)
        return {"": 0}
    return None  # CPU-only


def _load_model_config(
    name_or_path: str, *, trust_remote_code: bool, revision: Optional[str] = None, offline: bool = False
) -> Any:
    """Load the checkpoint's config object (the one every override below edits before the weights are built)."""
    from transformers import AutoConfig

    return AutoConfig.from_pretrained(
        name_or_path, trust_remote_code=trust_remote_code, revision=revision, **_offline_load_kwargs(offline)
    )


def _text_config(model_config: Any) -> Any:
    """The sub-config that holds the decoder's settings: the config itself, or a multimodal model's text config."""
    return model_config.get_text_config() if hasattr(model_config, "get_text_config") else model_config


def _merge_rope_parameters(current: dict, requested: dict) -> dict:
    """Merge the requested RoPE keys over the model's own ``rope_parameters``.

    Most models keep one flat dictionary.  Some (Gemma 3) keep one entry per layer type, ``full_attention`` and
    ``sliding_attention``, each with its own ``rope_type`` / ``rope_theta``; a flat key added next to those entries is
    not read by either layer type, so the scaling would be silently ignored.  Context-length scaling belongs to the
    global-attention layers, so for such a model the requested keys go into the ``full_attention`` entry.  A model
    with per-layer-type entries and no ``full_attention`` one has nowhere to put the request, which is refused
    rather than guessed.
    """
    per_layer_type = {key: value for key, value in current.items() if isinstance(value, dict)}
    if not per_layer_type:
        return {**current, **requested}
    if "full_attention" not in per_layer_type:
        from .config import ConfigError

        raise ConfigError(
            "training.rope_scaling cannot be applied: this model keeps its RoPE settings per layer type "
            f"({', '.join(sorted(per_layer_type))}) and has no 'full_attention' entry to scale."
        )
    return {**current, "full_attention": {**per_layer_type["full_attention"], **requested}}


def _validate_longrope_dimension(text: Any, requested: dict) -> None:
    """Match Transformers' rotary frequency count before allocating checkpoint weights."""
    from .config import ConfigError

    current = getattr(text, "rope_parameters", None) or {}
    current = current.get("full_attention", current)
    partial = requested.get(
        "partial_rotary_factor", current.get("partial_rotary_factor", getattr(text, "partial_rotary_factor", 1.0))
    )
    head_dim = getattr(text, "head_dim", None) or text.hidden_size // text.num_attention_heads
    rotary_dim = int(head_dim * partial)
    expected = len(range(0, rotary_dim, 2))
    for name in ("short_factor", "long_factor"):
        actual = len(requested[name])
        if actual != expected:
            raise ConfigError(
                f"training.rope_scaling.{name} requires {expected} factors for rotary dimension {rotary_dim}, got {actual}."
            )


def _config_with_rope_scaling(
    name_or_path: str,
    rope_scaling: dict,
    *,
    trust_remote_code: bool,
    revision: Optional[str] = None,
    offline: bool = False,
) -> Any:
    """Load the model's config and apply ``training.rope_scaling`` to it.

    transformers 5 keeps the RoPE settings in ``config.rope_parameters`` (which also carries ``rope_theta``) and
    expects the key ``rope_type``.  Passing ``rope_scaling=`` to ``from_pretrained`` no longer works: the documented
    ``{type: linear, factor: 4}`` raises ``KeyError: 'rope_type'`` while the model is built, and
    ``{rope_type: ..., factor: ...}`` replaces the whole dict so ``rope_theta`` is lost (``TypeError`` in the
    frequency computation).  So the requested keys are merged *over* the model's own ``rope_parameters`` (see
    :func:`_merge_rope_parameters` for models with one entry per layer type), the legacy key ``type`` is read as
    ``rope_type``, and the finished config object is what gets loaded.

    For a multimodal checkpoint the RoPE settings live in the text sub-config, which is where they are applied.
    A transformers without ``rope_parameters`` gets the legacy ``rope_scaling`` attribute instead.
    """
    model_config = _load_model_config(
        name_or_path, trust_remote_code=trust_remote_code, revision=revision, offline=offline
    )
    target = _text_config(model_config)
    requested = dict(rope_scaling)
    if "type" in requested:
        requested.setdefault("rope_type", requested.pop("type"))
    if requested.get("rope_type") == "longrope":
        _validate_longrope_dimension(target, requested)
    if hasattr(target, "rope_parameters"):
        target.rope_parameters = _merge_rope_parameters(dict(getattr(target, "rope_parameters", None) or {}), requested)
    else:
        target.rope_scaling = requested
    return model_config


def _with_sliding_window(model_config: Any, window: int) -> Any:
    """Apply ``training.sliding_window_attention`` to the text config and return the config to load.

    The override has to reach the *text* config: a multimodal model (Qwen2-VL) keeps ``sliding_window`` there, not on
    the outer config, so the former ``from_pretrained(sliding_window=...)`` keyword did not reach it.  Models such as
    Qwen2 also derive a per-layer ``layer_types`` list from ``use_sliding_window``, ``sliding_window`` and
    ``max_window_layers`` when the config is built, so setting the attribute afterwards leaves every layer on full
    attention.  For those the text config is rebuilt from its own dictionary with the flag on and ``layer_types``
    cleared, which makes the config derive the list again; a ``layer_types`` that differs from what the config would
    derive itself is a pattern the checkpoint supplied, and is kept.  Models without ``use_sliding_window`` (Mistral,
    Gemma 3) keep their layer pattern and only get the new window size.
    """
    text = _text_config(model_config)
    if not hasattr(text, "use_sliding_window"):
        text.sliding_window = window
        return model_config

    updates: Dict[str, Any] = {"sliding_window": window, "use_sliding_window": True}
    original = text.to_dict()
    if getattr(text, "layer_types", None) is not None:
        derived = type(text).from_dict({**original, "layer_types": None}).layer_types
        if list(text.layer_types) == list(derived):
            updates["layer_types"] = None  # the config computed this list itself: compute it again for the new window
    rebuilt = type(text).from_dict({**original, **updates})
    if "sliding_attention" not in (getattr(rebuilt, "layer_types", None) or ["sliding_attention"]):
        logger.warning(
            "training.sliding_window_attention=%d has no effect on this model: no layer is a sliding-attention layer "
            "(layer_types=%s). Models of this family switch layers to sliding attention from max_window_layers upwards.",
            window,
            list(rebuilt.layer_types),
        )
    if text is model_config:
        return rebuilt
    for name in getattr(model_config, "sub_configs", {}):
        if getattr(model_config, name, None) is text:
            setattr(model_config, name, rebuilt)
            return model_config
    for key in updates:  # a nested config the outer one does not declare: edit it in place, with the derived list
        setattr(text, key, getattr(rebuilt, key))
    return model_config


def _build_model_kwargs(config: Any, trust_remote_code: bool, revision: Optional[str] = None) -> dict:
    """Assemble from_pretrained kwargs (device_map, BnB, RoPE, sliding window, revision).

    ``revision`` covers both weight-loading call sites (``AutoModelForCausalLM``
    and the VLM ``AutoModelForImageTextToText``) in one place, so neither can
    drift out of sync with the tokenizer pin.
    """
    import torch

    dist_cfg = getattr(config, "distributed", None)
    is_distributed = bool(dist_cfg and dist_cfg.strategy)

    offline = getattr(config.model, "offline", False) is True
    kwargs: dict = {
        "trust_remote_code": trust_remote_code,
        "revision": revision,
        **_model_cache_kwargs(_offline_load_kwargs(offline), revision),
    }
    device_map = _device_map_for(config, is_distributed)
    if device_map is not None:
        kwargs["device_map"] = device_map

    if torch.cuda.is_available() and config.model.load_in_4bit:
        from transformers import BitsAndBytesConfig

        logger.info("Using 4-bit QLoRA quantization...")
        compute_dtype = _resolve_bnb_compute_dtype(config.model.bnb_4bit_compute_dtype)
        kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_use_double_quant=config.model.bnb_4bit_use_double_quant,
            bnb_4bit_quant_type=config.model.bnb_4bit_quant_type,
            bnb_4bit_compute_dtype=compute_dtype,
        )
    elif config.model.load_in_4bit:
        # CUDA unavailable: bitsandbytes 4-bit needs a CUDA device, so the model
        # loads in full precision. Make the silent skip loud — otherwise the run
        # is full-precision while compliance artefacts (which read
        # config.load_in_4bit) still claim "4-bit NF4" (F-P3-FABLE-10).
        logger.warning(
            "model.load_in_4bit=true but CUDA is unavailable — loading in full "
            "precision (bitsandbytes 4-bit requires a CUDA device). This run is NOT "
            "quantized; compliance artefacts and the model card that read "
            "load_in_4bit will overstate the quantization."
        )

    rope_scaling = config.training.rope_scaling
    sliding_window = config.training.sliding_window_attention
    if rope_scaling or sliding_window:
        # Both overrides are edits to the model's config.  Once ``config=`` is a finished object, ``from_pretrained``
        # hands unrecognised keyword arguments to the model constructor, so neither can travel as a keyword.
        if rope_scaling:
            logger.info("RoPE scaling enabled: %s", rope_scaling)
            model_config = _config_with_rope_scaling(
                config.model.name_or_path,
                rope_scaling,
                trust_remote_code=trust_remote_code,
                revision=revision,
                offline=offline,
            )
        else:
            model_config = _load_model_config(
                config.model.name_or_path, trust_remote_code=trust_remote_code, revision=revision, offline=offline
            )
        if sliding_window:
            logger.info("Sliding window attention override: %d tokens", sliding_window)
            model_config = _with_sliding_window(model_config, sliding_window)
        kwargs["config"] = model_config

    return kwargs


def _detect_moe_experts(model: Any, config: Any) -> Optional[int]:
    """Resolve the MoE expert count (pre-PEFT), or None for a non-MoE model.

    Detection only — the actual expert selection + quantization run AFTER
    ``get_peft_model`` (see :func:`_apply_moe_post_peft`), because PEFT freezes
    every base parameter during adapter injection: freezing base expert weights
    beforehand is a no-op (F-P3-FABLE-02) and the quantization sweep finds
    nothing frozen yet (F-P3-FABLE-08).
    """
    moe_cfg = getattr(config.model, "moe", None)
    if not moe_cfg:
        return None
    num_experts = _resolve_expert_count(model.config)
    if num_experts is None:
        logger.warning(
            "model.moe is configured but the loaded model exposes no recognised MoE "
            "expert-count attribute (%s) — the moe block (quantize_experts / "
            "experts_to_train) is ignored. Is this actually a MoE checkpoint?",
            ", ".join(_MOE_EXPERT_COUNT_ATTRS),
        )
        return None
    logger.info("MoE model detected: %d experts", num_experts)
    return num_experts


def _apply_moe_post_peft(model: Any, config: Any, num_experts: int) -> None:
    """Apply MoE expert selection + optional quantization AFTER ``get_peft_model``.

    Order matters: PEFT has already frozen every base parameter and injected the
    trainable LoRA adapters, so here we (1) constrain the trainable set that
    actually matters — the adapters of unselected experts — and (2) recast the
    now-frozen base expert weights for VRAM savings.
    """
    moe_cfg = config.model.moe
    if moe_cfg.experts_to_train != "all":
        _freeze_unselected_experts(model, moe_cfg.experts_to_train, num_experts)
    if moe_cfg.quantize_experts:
        _apply_moe_expert_quantization(model)


def _build_lora_config(config: Any) -> "LoraConfig":  # noqa: F821 — peft import is lazy
    """Resolve PEFT method (lora / dora / rslora / pissa) and build LoraConfig."""
    from peft import LoraConfig

    use_dora, use_rslora, peft_method = _resolve_peft_flags(config)

    logger.info(
        "Setting up PEFT configuration (method=%s, DoRA=%s, rsLoRA=%s)...",
        peft_method,
        use_dora,
        use_rslora,
    )

    lora_kwargs = {
        "r": config.lora.r,
        "lora_alpha": config.lora.alpha,
        "lora_dropout": config.lora.dropout,
        "bias": config.lora.bias,
        "task_type": config.lora.task_type,
        "target_modules": config.lora.target_modules,
        "use_dora": use_dora,
        "use_rslora": use_rslora,
    }
    if peft_method == "pissa":
        lora_kwargs["init_lora_weights"] = "pissa"
        logger.info("Using PiSSA initialization (principal component adapter init).")
    return LoraConfig(**lora_kwargs)


def get_model_and_tokenizer(config: Any) -> Tuple[Any, Any]:
    """Loads the base model, tokenizer, and configures LoRA."""
    import torch
    from peft import get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM

    logger.info("Loading Base Model: %s with backend: %s", config.model.name_or_path, config.model.backend)

    trust_remote_code = getattr(config.model, "trust_remote_code", False)
    if trust_remote_code:
        logger.warning(
            "trust_remote_code is ENABLED. This allows execution of arbitrary code "
            "from the model repository. Only use this with models you trust."
        )

    if config.model.backend.lower() == "unsloth":
        return _load_unsloth(config)

    # Resolve first, pin the loads to what was resolved, record only after they
    # succeed.  All three loads below (tokenizer/processor + weights) share one
    # pin so the manifest cannot claim a pin that only part of the model got.
    pin, revision_record = prepare_revision_pin(
        config.model.name_or_path,
        role=ROLE_BASE_MODEL,
        requested=getattr(config.model, "revision", None),
        offline=getattr(config.model, "offline", False),
    )

    path = _checkpoint_path(config.model.name_or_path, pin, offline=bool(_offline_load_kwargs(config.model.offline)))
    if path != config.model.name_or_path:
        # Keep the caller's Hub identity for provenance and portable PEFT exports.
        config = config.model_copy(update={"model": config.model.model_copy(update={"name_or_path": path})})
    tokenizer = _load_tokenizer(config, trust_remote_code, revision=pin)
    model_kwargs = _build_model_kwargs(config, trust_remote_code, revision=pin)

    # Most VLM architectures are registered under AutoModelForImageTextToText,
    # not AutoModelForCausalLM — loading them via the causal-LM class fails with
    # "Unrecognized configuration class" (F-P3-FABLE-11).
    mm_cfg = getattr(config.model, "multimodal", None)
    if mm_cfg and mm_cfg.enabled:
        from transformers import AutoModelForImageTextToText

        model = AutoModelForImageTextToText.from_pretrained(config.model.name_or_path, **model_kwargs)
    else:
        model = AutoModelForCausalLM.from_pretrained(config.model.name_or_path, **model_kwargs)

    # Both the tokenizer and the weights are now loaded at ``pin``; only now is
    # the revision a fact about this run rather than an intention.
    record_loaded_revision(revision_record)

    # Sync pad_token_id to model config to suppress generation warnings. A VLM
    # AutoProcessor exposes pad_token_id only on its inner ``.tokenizer``.
    pad_source = getattr(tokenizer, "tokenizer", tokenizer)
    pad_token_id = getattr(pad_source, "pad_token_id", None)
    if pad_token_id is not None and model.config.pad_token_id is None:
        model.config.pad_token_id = pad_token_id

    # enable_input_require_grads is needed for gradient checkpointing with LoRA
    if hasattr(model, "enable_input_require_grads"):
        model.enable_input_require_grads()

    if torch.cuda.is_available() and config.model.load_in_4bit:
        model = prepare_model_for_kbit_training(model)

    # MoE detection reads model.config (pre-PEFT); the actual expert selection +
    # quantization must run AFTER get_peft_model so they constrain the injected
    # adapters / operate on the now-frozen base (F-P3-FABLE-02/08).
    moe_num_experts = _detect_moe_experts(model, config)
    model = get_peft_model(model, _build_lora_config(config))
    if moe_num_experts is not None:
        _apply_moe_post_peft(model, config, moe_num_experts)
    model.print_trainable_parameters()

    return model, tokenizer


def _is_frozen_expert_weight(name: str, module) -> bool:
    """True if *module* is a frozen expert weight tensor that's safe to recast."""
    if "expert" not in name.lower() or not hasattr(module, "weight"):
        return False
    return not module.weight.requires_grad


def _recast_expert_weight(name: str, module, target_dtype) -> bool:
    """Recast a single expert weight in-place; return True if a change was made."""
    import torch

    if module.weight.dtype == target_dtype:
        return False
    # bitsandbytes Linear4bit stores packed quantised weights as uint8 (and
    # 8-bit as int8). Casting that packed storage to a float dtype destroys the
    # data↔quant_state invariant — the forward dequantise then reads garbage or
    # crashes. Never recast packed quant storage (F-P3-FABLE-08).
    if module.weight.dtype in (torch.uint8, torch.int8):
        return False
    try:
        module.weight.data = module.weight.data.to(target_dtype)
    except Exception as e:  # noqa: BLE001 — best-effort: per-expert weight recast runs across hundreds of MoE expert tensors; surface includes RuntimeError (dtype unsupported on device), AttributeError (frozen / shared parameter), and torch internal errors on edge architectures.  Returning False keeps the per-expert loop running so a single recast failure cannot abort the whole sweep.  # NOSONAR
        logger.debug("Could not optimize %s: %s", name, e)
        return False
    return True


def _apply_moe_expert_quantization(model) -> None:
    """Reduce MoE expert memory by freezing and converting to half precision.

    Converts frozen expert weights to float16/bfloat16 for VRAM savings.
    Note: True int8 quantization requires bitsandbytes Linear8bitLt —
    raw dtype casting to int8 destroys weight values and is NOT used here.
    """
    import torch

    # A 4-bit-loaded model's expert weights are already bitsandbytes Params4bit
    # (packed uint8); recasting them to a float dtype corrupts the quant state.
    # The model is already quantised — there is nothing for this half-precision
    # pass to save (F-P3-FABLE-08).
    is_4bit = getattr(model, "is_loaded_in_4bit", False) or getattr(
        getattr(model, "base_model", None), "is_loaded_in_4bit", False
    )
    if is_4bit:
        logger.info(
            "MoE expert quantization skipped: model is already loaded in 4-bit "
            "(recasting packed Params4bit storage would corrupt the weights)."
        )
        return

    target_dtype = torch.float16
    if torch.cuda.is_available() and torch.cuda.is_bf16_supported():
        target_dtype = torch.bfloat16

    optimized_count = 0
    failed_count = 0
    for name, module in model.named_modules():
        if not _is_frozen_expert_weight(name, module):
            continue
        if module.weight.dtype == target_dtype or module.weight.dtype in (torch.uint8, torch.int8):
            continue
        if _recast_expert_weight(name, module, target_dtype):
            optimized_count += 1
        else:
            failed_count += 1

    if failed_count:
        logger.warning(
            "MoE expert optimization: %d expert weight tensor(s) failed to recast to %s "
            "(see DEBUG logs); they remain at their original dtype.",
            failed_count,
            target_dtype,
        )
    if optimized_count > 0:
        logger.info(
            "MoE expert optimization: %d expert weight tensors converted to %s for VRAM savings.",
            optimized_count,
            target_dtype,
        )
    else:
        logger.info("MoE expert optimization: no eligible frozen expert weights found.")


def _parse_selected_experts(experts_to_train: str, num_experts: int) -> Optional[set]:
    """Parse the comma-separated index list and drop out-of-range indices.

    Returns ``None`` when the input is malformed (caller should bail early).
    """
    try:
        selected = {int(idx.strip()) for idx in experts_to_train.split(",")}
    except ValueError:
        logger.warning(
            "Invalid experts_to_train value: '%s'. Expected comma-separated integers. Training all experts.",
            experts_to_train,
        )
        return None
    invalid = selected - set(range(num_experts))
    if invalid:
        logger.warning("Expert indices %s exceed num_experts=%d. Ignoring invalid indices.", invalid, num_experts)
        selected -= invalid
    return selected


# Tracks parameter names already logged as unrecognized so repeated calls on
# the same checkpoint don't produce a log line per-parameter.
# Per-process state; deduplication scope is the running process only — under
# DDP / DeepSpeed each rank holds its own copy and may emit the warning once.
_LOGGED_UNKNOWN_EXPERT_NAMES: set = set()

# Per-architecture regex registry for resolving the expert index inside an
# MoE state-dict parameter name. ASCII-bound \d so we can't match exotic
# Unicode digits, anchored on a literal trailing dot/underscore so we don't
# accidentally match neighbouring fields like ``experts.norm``. Patterns
# verified against the published state-dict listings of:
#   * Mixtral 8x7B / 8x22B  -> ``model.layers.{L}.block_sparse_moe.experts.{E}.w1.weight``
#   * Qwen 3 MoE            -> ``model.layers.{L}.mlp.experts.{E}.up_proj.weight``
#   * DeepSeek-V3           -> ``model.layers.{L}.mlp.experts.{E}.gate_proj.weight``
#   * Phi-MoE / GShard      -> ``model.layers.{L}.mlp.expert_{E}.gate_proj.weight``
#   * Nested / experimental -> ``...experts.expert_{E}.weight``
# Add new architectures by appending one regex; the resolver below short-
# circuits on the first match and returns the captured index.
_EXPERT_NAME_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|\.)experts\.(\d+)\.", re.ASCII),  # Mixtral / Qwen 3 / DeepSeek-V3
    re.compile(r"(?:^|\.)experts\.expert_(\d+)\.", re.ASCII),  # nested expert_{i} under experts/
    re.compile(r"(?:^|\.)expert_(\d+)\.", re.ASCII),  # Phi-MoE / GShard-style flat
)


def _expert_index_in_name(name: str, num_experts: int) -> Optional[int]:
    """Return the expert index appearing in *name*, or None if not an expert param.

    Resolves the index via :data:`_EXPERT_NAME_PATTERNS` so adding support
    for a new MoE architecture is a one-line registry change rather than a
    behaviour edit on the freezing logic. If the name looks like an expert
    param (``"expert"`` substring) but doesn't match any registered
    pattern, log a single INFO line so an unfamiliar checkpoint surfaces
    in operator logs instead of silently making every expert trainable.
    """
    for pattern in _EXPERT_NAME_PATTERNS:
        match = pattern.search(name)
        if match:
            idx = int(match.group(1))
            if 0 <= idx < num_experts:
                return idx
            # Index outside the configured expert range — caller's
            # num_experts is wrong, or the regex caught a non-expert
            # field whose number happens to exceed the count.  Surface a
            # single warning per (num_experts) so an operator with a
            # mis-configured count notices instead of silently ending up
            # with every expert trainable.
            sentinel = f"_OUT_OF_RANGE_{num_experts}_"
            if sentinel not in _LOGGED_UNKNOWN_EXPERT_NAMES:
                _LOGGED_UNKNOWN_EXPERT_NAMES.add(sentinel)
                logger.warning(
                    "Expert index %d in %r exceeds configured num_experts=%d. "
                    "Either the model's expert count was misread or this is a "
                    "non-expert field whose suffix happens to be numeric.",
                    idx,
                    name,
                    num_experts,
                )
            return None
    if "expert" in name.lower() and "_UNKNOWN_EXPERT_LAYOUT_" not in _LOGGED_UNKNOWN_EXPERT_NAMES:
        _LOGGED_UNKNOWN_EXPERT_NAMES.add("_UNKNOWN_EXPERT_LAYOUT_")
        logger.info(
            "Unrecognized MoE expert parameter naming: %r — falling back to "
            "trainable. Add a regex to forgelm.model._EXPERT_NAME_PATTERNS "
            "to teach the resolver about this architecture.",
            name,
        )
    return None


def _freeze_unselected_experts(model, experts_to_train: str, num_experts: int) -> None:
    """Freeze the LoRA adapters of unselected experts. Run AFTER ``get_peft_model``.

    PEFT freezes every base parameter during adapter injection, so the trainable
    set is the injected ``lora_*`` adapters. Freezing those that resolve to an
    unselected expert is what actually constrains training to
    ``experts_to_train`` — the pre-PEFT base-weight freeze this replaces left the
    trainable set identical whether the field was set or not (F-P3-FABLE-02).

    Args:
        model: The PEFT-wrapped model with MoE architecture.
        experts_to_train: Comma-separated expert indices (e.g., "0,1,2").
        num_experts: Total number of experts in the model.
    """
    selected = _parse_selected_experts(experts_to_train, num_experts)
    if selected is None:
        return

    expert_adapter_params = 0
    frozen_count = 0
    for name, param in model.named_parameters():
        if "lora_" not in name:
            continue
        idx = _expert_index_in_name(name, num_experts)
        if idx is None:
            continue
        expert_adapter_params += 1
        if idx not in selected:
            param.requires_grad = False
            frozen_count += 1

    if expert_adapter_params == 0:
        # PEFT keys ``peft_config`` by adapter name (a dict, multi-adapter
        # design), so a plain ``getattr(..., "target_modules")`` returns "?".
        # Resolve the first adapter's config before reading the field.
        peft_config = getattr(model, "peft_config", None)
        if isinstance(peft_config, dict):
            peft_config = next(iter(peft_config.values()), None)
        target_modules = getattr(peft_config, "target_modules", "?")
        logger.warning(
            "experts_to_train=%r selected experts %s, but NO LoRA adapters were injected "
            "into any expert — lora.target_modules (%s) does not cover expert projections "
            "(e.g. gate_proj/up_proj/down_proj), so expert selection has no effect. Widen "
            "target_modules to train specific experts.",
            experts_to_train,
            sorted(selected),
            target_modules,
        )
        return

    logger.info(
        "MoE expert selection: training experts %s, froze %d of %d expert adapter parameter(s) "
        "from unselected experts.",
        sorted(selected),
        frozen_count,
        expert_adapter_params,
    )
