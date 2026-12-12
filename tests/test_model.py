"""Tests for forgelm.model — loading core, no GPU, no network (F-P8-C-02).

Before this package model.py had near-zero behavioural coverage: every test
that named it either asserted the export symbol (test_library_api.py), replaced
the whole module with a fake (the pipeline tests), or patched the function to
assert it is NOT called (test_no_train_modes.py). The real bodies of
``_resolve_bnb_compute_dtype`` (and its ``ValueError`` raise),
``_device_map_for``, ``_build_model_kwargs``, ``_load_tokenizer``, and
``_build_lora_config`` never executed, so a regression in dtype resolution,
device-map selection, quantization-kwargs gating, pad-token handling, or LoRA
target resolution would ship green.

These tests exercise those bodies directly. ``torch`` is the real (CPU)
import; ``torch.cuda.is_available`` is mocked so the GPU branches are reachable
on a laptop. transformers/peft entry points are mocked per the testing
standard (mock at the network/heavy-import boundary, use real config objects).
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from forgelm import model as model_mod
from forgelm.config import ForgeConfig
from tests._helpers.factories import minimal_config


def _cfg(**overrides) -> ForgeConfig:
    return ForgeConfig(**minimal_config(**overrides))


class TestResolveBnbComputeDtype:
    """``_resolve_bnb_compute_dtype`` maps the YAML string to a torch dtype."""

    @pytest.mark.parametrize(
        "dtype_str,attr",
        [
            ("bf16", "bfloat16"),
            ("bfloat16", "bfloat16"),
            ("fp16", "float16"),
            ("float16", "float16"),
            ("fp32", "float32"),
            ("float32", "float32"),
        ],
    )
    def test_known_dtype_strings_resolve(self, dtype_str, attr):
        import torch

        assert model_mod._resolve_bnb_compute_dtype(dtype_str) is getattr(torch, attr)

    def test_raises_on_unsupported_dtype(self):
        with pytest.raises(ValueError, match="Unsupported bnb_4bit"):
            model_mod._resolve_bnb_compute_dtype("int4")

    def test_auto_resolves_without_raising(self):
        # 'auto' picks bf16/fp16 from cuda support — both are valid torch
        # dtypes; we only assert it does not raise (the cuda-support check is
        # mocked so the bf16 branch is deterministic on a CPU runner).
        import torch

        with patch("torch.cuda.is_bf16_supported", return_value=False):
            assert model_mod._resolve_bnb_compute_dtype("auto") is torch.float16


class TestDeviceMap:
    """``_device_map_for`` picks a device_map suited to the environment."""

    def test_distributed_returns_none(self):
        cfg = _cfg()
        assert model_mod._device_map_for(cfg, is_distributed=True) is None

    def test_four_bit_returns_auto(self):
        cfg = _cfg(model={"name_or_path": "org/model", "load_in_4bit": True})
        assert model_mod._device_map_for(cfg, is_distributed=False) == "auto"

    def test_single_gpu_pins_device_zero(self):
        cfg = _cfg(model={"name_or_path": "org/model", "load_in_4bit": False})
        with patch("torch.cuda.is_available", return_value=True):
            assert model_mod._device_map_for(cfg, is_distributed=False) == {"": 0}

    def test_cpu_only_returns_none(self):
        cfg = _cfg(model={"name_or_path": "org/model", "load_in_4bit": False})
        with patch("torch.cuda.is_available", return_value=False):
            assert model_mod._device_map_for(cfg, is_distributed=False) is None


class TestBuildModelKwargs:
    """``_build_model_kwargs`` gates the quantization config on CUDA presence."""

    def test_quantization_keys_gated_off_without_cuda(self):
        # load_in_4bit=True but CUDA unavailable → no quantization_config key,
        # and the model loads full precision (the loud-skip path).
        cfg = _cfg(model={"name_or_path": "org/model", "load_in_4bit": True})
        with patch("torch.cuda.is_available", return_value=False):
            kwargs = model_mod._build_model_kwargs(cfg, trust_remote_code=False)
        assert "quantization_config" not in kwargs

    def test_quantization_config_added_with_cuda(self):
        # Explicit bf16 dtype so ``_resolve_bnb_compute_dtype`` does not take
        # the 'auto' branch (which calls torch.cuda.is_bf16_supported and
        # asserts on CUDA-less builds).
        cfg = _cfg(model={"name_or_path": "org/model", "load_in_4bit": True, "bnb_4bit_compute_dtype": "bf16"})
        fake_bnb = MagicMock(name="BitsAndBytesConfig")
        with (
            patch("torch.cuda.is_available", return_value=True),
            patch.dict(
                "sys.modules",
                {"transformers": MagicMock(BitsAndBytesConfig=fake_bnb)},
            ),
        ):
            kwargs = model_mod._build_model_kwargs(cfg, trust_remote_code=False)
        assert "quantization_config" in kwargs
        fake_bnb.assert_called_once()

    def test_sliding_window_alone_travels_in_a_config_object_not_a_keyword(self):
        # With ``config=`` set, from_pretrained forwards unknown keywords to the model constructor, so the override
        # is an edit to the (text) config, never ``sliding_window=...``.
        model_config = SimpleNamespace(sliding_window=None)
        fake_transformers = MagicMock()
        fake_transformers.AutoConfig.from_pretrained.return_value = model_config
        cfg = _cfg(
            model={"name_or_path": "org/model", "load_in_4bit": False},
            training={"sliding_window_attention": 4096},
        )
        with (
            patch("torch.cuda.is_available", return_value=False),
            patch.dict("sys.modules", {"transformers": fake_transformers}),
        ):
            kwargs = model_mod._build_model_kwargs(cfg, trust_remote_code=False)
        assert "sliding_window" not in kwargs and "rope_scaling" not in kwargs
        assert kwargs["config"] is model_config and model_config.sliding_window == 4096

    def test_rope_scaling_and_sliding_window_travel_in_one_config_object(self):
        # transformers 5 no longer accepts `rope_scaling=` on from_pretrained (#103): the settings go into the
        # config, together with the sliding-window override, which would otherwise reach the model constructor.
        model_config = SimpleNamespace(rope_parameters={"rope_theta": 10000.0, "rope_type": "default"})
        fake_transformers = MagicMock()
        fake_transformers.AutoConfig.from_pretrained.return_value = model_config
        cfg = _cfg(
            model={"name_or_path": "org/model", "load_in_4bit": False},
            training={"rope_scaling": {"type": "linear", "factor": 2.0}, "sliding_window_attention": 4096},
        )
        with (
            patch("torch.cuda.is_available", return_value=False),
            patch.dict("sys.modules", {"transformers": fake_transformers}),
        ):
            kwargs = model_mod._build_model_kwargs(cfg, trust_remote_code=False, revision="abc123")
        assert "rope_scaling" not in kwargs and "sliding_window" not in kwargs
        assert kwargs["config"] is model_config
        assert model_config.rope_parameters == {"rope_theta": 10000.0, "rope_type": "linear", "factor": 2.0}
        assert model_config.sliding_window == 4096
        fake_transformers.AutoConfig.from_pretrained.assert_called_once_with(
            "org/model", trust_remote_code=False, revision="abc123"
        )

    def test_no_overrides_leave_the_config_to_from_pretrained(self):
        cfg = _cfg(model={"name_or_path": "org/model", "load_in_4bit": False})
        with patch("torch.cuda.is_available", return_value=False):
            kwargs = model_mod._build_model_kwargs(cfg, trust_remote_code=False)
        assert "config" not in kwargs and "sliding_window" not in kwargs


class TestConfigWithRopeScaling:
    """Against a real (tiny, local, CPU) Llama config: the merged settings must build and run a model (#103)."""

    @staticmethod
    def _tiny_model_dir(tmp_path):
        from transformers import LlamaConfig

        LlamaConfig(
            vocab_size=64,
            hidden_size=32,
            intermediate_size=64,
            num_hidden_layers=1,
            num_attention_heads=2,
            num_key_value_heads=2,
            max_position_embeddings=128,
        ).save_pretrained(tmp_path)
        return str(tmp_path)

    @pytest.mark.parametrize(
        "requested, expected_type",
        [
            ({"type": "linear", "factor": 4.0}, "linear"),  # the key every documented example and the wizard use
            ({"rope_type": "linear", "factor": 4.0}, "linear"),
            ({"type": "dynamic", "factor": 2.0}, "dynamic"),
            ({"rope_type": "yarn", "factor": 2.0, "original_max_position_embeddings": 128}, "yarn"),
        ],
    )
    def test_the_merged_config_builds_a_model_that_runs(self, tmp_path, requested, expected_type):
        import torch
        from transformers import AutoModelForCausalLM

        path = self._tiny_model_dir(tmp_path)
        model_config = model_mod._config_with_rope_scaling(path, requested, trust_remote_code=False)
        assert model_config.rope_parameters["rope_type"] == expected_type
        assert model_config.rope_parameters["rope_theta"] == 10000.0  # kept from the model, not lost
        assert "type" not in model_config.rope_parameters
        logits = AutoModelForCausalLM.from_config(model_config)(input_ids=torch.tensor([[1, 2, 3, 4]])).logits
        assert tuple(logits.shape) == (1, 4, 64)

    def test_requested_rope_theta_overrides_the_models(self, tmp_path):
        path = self._tiny_model_dir(tmp_path)
        model_config = model_mod._config_with_rope_scaling(
            path, {"type": "linear", "factor": 2.0, "rope_theta": 500000.0}, trust_remote_code=False
        )
        assert model_config.rope_parameters["rope_theta"] == 500000.0

    def test_a_transformers_without_rope_parameters_gets_the_legacy_attribute(self):
        legacy = SimpleNamespace()
        fake_transformers = MagicMock()
        fake_transformers.AutoConfig.from_pretrained.return_value = legacy
        with patch.dict("sys.modules", {"transformers": fake_transformers}):
            out = model_mod._config_with_rope_scaling(
                "org/model", {"type": "linear", "factor": 2.0}, trust_remote_code=False
            )
        assert out is legacy and legacy.rope_scaling == {"rope_type": "linear", "factor": 2.0}

    def test_multimodal_settings_land_in_the_text_config(self):
        text = SimpleNamespace(rope_parameters={"rope_theta": 1.0, "rope_type": "default"})
        outer = SimpleNamespace(get_text_config=lambda: text)
        fake_transformers = MagicMock()
        fake_transformers.AutoConfig.from_pretrained.return_value = outer
        with patch.dict("sys.modules", {"transformers": fake_transformers}):
            out = model_mod._config_with_rope_scaling(
                "org/vlm", {"type": "linear", "factor": 2.0}, trust_remote_code=False
            )
        assert out is outer and text.rope_parameters["rope_type"] == "linear"

    def test_nested_per_layer_type_parameters_scale_the_full_attention_entry(self):
        # Gemma 3 keeps one rope_parameters entry per layer type; a flat key next to them is read by neither.
        text = SimpleNamespace(
            rope_parameters={
                "full_attention": {"rope_type": "default", "rope_theta": 1000000.0},
                "sliding_attention": {"rope_type": "default", "rope_theta": 10000.0},
            }
        )
        outer = SimpleNamespace(get_text_config=lambda: text)
        fake_transformers = MagicMock()
        fake_transformers.AutoConfig.from_pretrained.return_value = outer
        with patch.dict("sys.modules", {"transformers": fake_transformers}):
            model_mod._config_with_rope_scaling("org/gemma", {"type": "linear", "factor": 8.0}, trust_remote_code=False)
        assert text.rope_parameters["full_attention"] == {"rope_type": "linear", "rope_theta": 1000000.0, "factor": 8.0}
        assert text.rope_parameters["sliding_attention"] == {"rope_type": "default", "rope_theta": 10000.0}
        assert "factor" not in text.rope_parameters and "rope_type" not in text.rope_parameters

    def test_per_layer_type_parameters_without_full_attention_are_refused(self):
        from forgelm.config import ConfigError

        text = SimpleNamespace(rope_parameters={"sliding_attention": {"rope_type": "default", "rope_theta": 10000.0}})
        fake_transformers = MagicMock()
        fake_transformers.AutoConfig.from_pretrained.return_value = text
        with patch.dict("sys.modules", {"transformers": fake_transformers}):
            with pytest.raises(ConfigError, match="full_attention"):
                model_mod._config_with_rope_scaling(
                    "org/odd", {"type": "linear", "factor": 2.0}, trust_remote_code=False
                )

    def test_a_real_gemma3_text_config_is_scaled_on_global_layers_only(self):
        from transformers import Gemma3TextConfig

        config = Gemma3TextConfig(num_hidden_layers=6, hidden_size=32, intermediate_size=64, num_attention_heads=2)
        sliding_before = dict(config.rope_parameters["sliding_attention"])
        fake_transformers = MagicMock()
        fake_transformers.AutoConfig.from_pretrained.return_value = config
        with patch.dict("sys.modules", {"transformers": fake_transformers}):
            out = model_mod._config_with_rope_scaling(
                "org/gemma3", {"type": "linear", "factor": 8.0}, trust_remote_code=False
            )
        assert out.rope_parameters["full_attention"]["rope_type"] == "linear"
        assert out.rope_parameters["full_attention"]["factor"] == 8.0
        assert out.rope_parameters["sliding_attention"] == sliding_before


class TestWithSlidingWindow:
    """``_with_sliding_window`` edits the text config and keeps the derived per-layer pattern consistent."""

    @staticmethod
    def _qwen2():
        from transformers import Qwen2Config

        return Qwen2Config(
            vocab_size=64,
            hidden_size=32,
            intermediate_size=64,
            num_hidden_layers=4,
            num_attention_heads=2,
            num_key_value_heads=2,
            max_window_layers=2,
        )

    @pytest.mark.parametrize(
        "scaling",
        [
            {"type": "linear", "factor": 4.0},
            {"rope_type": "dynamic", "factor": 2.0},
            {"type": "yarn", "factor": 2.0, "original_max_position_embeddings": 128},
            {"type": "longrope", "short_factor": [1.0] * 8, "long_factor": [2.0] * 8, "factor": 2.0},
        ],
    )
    def test_qwen2_loads_local_weights_with_documented_scaling(self, tmp_path, scaling):
        import torch
        from transformers import AutoModelForCausalLM
        from transformers.models.auto import auto_factory

        with torch.random.fork_rng(devices=[]):
            torch.manual_seed(123)
            original = self._qwen2()
            AutoModelForCausalLM.from_config(original).save_pretrained(tmp_path)
            cfg = _cfg(
                model={"name_or_path": str(tmp_path), "load_in_4bit": False, "offline": True},
                training={"rope_scaling": scaling, "sliding_window_attention": 16},
            )
            with patch("torch.cuda.is_available", return_value=False):
                kwargs = model_mod._build_model_kwargs(cfg, trust_remote_code=False)
            assert "device_map" not in kwargs
            assert kwargs["local_files_only"] is True
            with patch.object(
                auto_factory, "find_adapter_config_file", wraps=auto_factory.find_adapter_config_file
            ) as probe:
                model = AutoModelForCausalLM.from_pretrained(tmp_path, **kwargs)
            assert probe.call_args.kwargs["local_files_only"] is True
            params = model.config.rope_parameters
            assert params["rope_type"] == scaling.get("type", scaling.get("rope_type"))
            assert params["rope_theta"] == original.rope_parameters["rope_theta"]
            assert model.config.sliding_window == 16
            with torch.no_grad():
                logits = model(input_ids=torch.tensor([[1, 2, 3, 4]])).logits
            assert tuple(logits.shape) == (1, 4, 64)
            assert torch.isfinite(logits).all()

    def test_qwen2_layer_types_are_rederived_so_the_window_takes_effect(self):
        config = self._qwen2()
        assert set(config.layer_types) == {"full_attention"}
        out = model_mod._with_sliding_window(config, 16)
        assert out.sliding_window == 16 and out.use_sliding_window is True
        assert out.layer_types == ["full_attention", "full_attention", "sliding_attention", "sliding_attention"]

    def test_qwen2_window_changes_what_the_model_computes(self):
        # Same weights, same input: only attention over the last positions may differ, and only if the window is live.
        import torch
        from transformers import AutoModelForCausalLM

        torch.manual_seed(0)
        full = AutoModelForCausalLM.from_config(self._qwen2()).eval()
        windowed_config = model_mod._with_sliding_window(self._qwen2(), 4)
        assert windowed_config.sliding_window == 4
        assert windowed_config.layer_types == [
            "full_attention",
            "full_attention",
            "sliding_attention",
            "sliding_attention",
        ]
        windowed = AutoModelForCausalLM.from_config(windowed_config).eval()
        windowed.load_state_dict(full.state_dict())
        input_ids = torch.arange(1, 13).unsqueeze(0)
        with torch.no_grad():
            full_logits, windowed_logits = full(input_ids=input_ids).logits, windowed(input_ids=input_ids).logits
        assert tuple(windowed_logits.shape) == (1, 12, 64)
        assert torch.allclose(full_logits[:, :4], windowed_logits[:, :4], atol=1e-5)  # inside the window: identical
        assert not torch.allclose(full_logits[:, 11], windowed_logits[:, 11], atol=1e-5)  # beyond it: attention differs

    def test_rebuilding_for_the_window_keeps_the_rope_scaling_applied_before_it(self):
        config = self._qwen2()
        config.rope_parameters = {"rope_theta": 10000.0, "rope_type": "linear", "factor": 4.0}
        out = model_mod._with_sliding_window(config, 16)
        assert out.rope_parameters == {"rope_theta": 10000.0, "rope_type": "linear", "factor": 4.0}
        assert out.sliding_window == 16 and out.use_sliding_window is True
        assert out.layer_types == ["full_attention", "full_attention", "sliding_attention", "sliding_attention"]

    def test_a_nested_text_config_the_outer_one_does_not_declare_is_edited_in_place_with_derived_layer_types(self):
        text = self._qwen2()
        outer = SimpleNamespace(get_text_config=lambda: text)  # no ``sub_configs`` to swap the rebuilt config into
        out = model_mod._with_sliding_window(outer, 16)
        assert out is outer
        assert text.sliding_window == 16 and text.use_sliding_window is True
        assert text.layer_types == ["full_attention", "full_attention", "sliding_attention", "sliding_attention"]

    def test_a_layer_pattern_the_checkpoint_supplied_is_kept(self):
        from transformers import Qwen2Config

        custom = ["full_attention", "sliding_attention", "full_attention", "sliding_attention"]
        config = Qwen2Config(
            vocab_size=64,
            hidden_size=32,
            intermediate_size=64,
            num_hidden_layers=4,
            num_attention_heads=2,
            num_key_value_heads=2,
            max_window_layers=2,
            layer_types=custom,
        )
        assert list(config.layer_types) == custom  # differs from the derived ["full", "full", "sliding", "sliding"]
        out = model_mod._with_sliding_window(config, 16)
        assert out.sliding_window == 16 and out.use_sliding_window is True
        assert list(out.layer_types) == custom

    def test_a_window_that_leaves_every_layer_on_full_attention_warns(self, caplog):
        config = self._qwen2()
        config.max_window_layers = 4  # sliding attention starts at layer 4 of 4: none
        with caplog.at_level("WARNING", logger="forgelm.model"):
            out = model_mod._with_sliding_window(config, 16)
        assert "sliding_attention" not in out.layer_types
        assert "has no effect" in caplog.text

    def test_multimodal_window_lands_in_the_text_config(self):
        from transformers import Qwen2VLConfig

        outer = Qwen2VLConfig(
            text_config={
                "vocab_size": 64,
                "hidden_size": 32,
                "intermediate_size": 64,
                "num_hidden_layers": 4,
                "num_attention_heads": 2,
                "num_key_value_heads": 2,
                "max_window_layers": 2,
            }
        )
        out = model_mod._with_sliding_window(outer, 16)
        assert out is outer
        text = out.get_text_config()
        assert text.sliding_window == 16 and text.use_sliding_window is True
        assert "sliding_attention" in text.layer_types
        assert out.text_config is text

    def test_mistral_only_gets_the_window_size(self):
        from transformers import MistralConfig

        config = MistralConfig(
            vocab_size=64, hidden_size=32, intermediate_size=64, num_hidden_layers=2, num_attention_heads=2
        )
        out = model_mod._with_sliding_window(config, 16)
        assert out is config and out.sliding_window == 16

    def test_gemma3_keeps_its_explicit_layer_pattern(self):
        from transformers import Gemma3TextConfig

        config = Gemma3TextConfig(num_hidden_layers=6, hidden_size=32, intermediate_size=64, num_attention_heads=2)
        pattern = list(config.layer_types)
        out = model_mod._with_sliding_window(config, 256)
        assert out.sliding_window == 256 and list(out.layer_types) == pattern


class TestLoadTokenizer:
    """``_load_tokenizer`` ensures a pad_token and routes VLMs to AutoProcessor."""

    def test_offline_forces_cache_only_for_tokenizer_and_config(self):
        cfg = _cfg(
            model={"name_or_path": "org/model", "offline": True, "load_in_4bit": False},
            training={"rope_scaling": {"type": "linear", "rope_type": "linear", "factor": 2.0}},
        )
        hf = MagicMock()
        hf.AutoConfig.from_pretrained.return_value = SimpleNamespace(rope_parameters={"rope_theta": 10000.0})
        with patch.dict("sys.modules", {"transformers": hf}):
            model_mod._load_tokenizer(cfg, trust_remote_code=False)
            kwargs = model_mod._build_model_kwargs(cfg, trust_remote_code=False)
        assert hf.AutoTokenizer.from_pretrained.call_args.kwargs["local_files_only"] is True
        assert hf.AutoConfig.from_pretrained.call_args.kwargs["local_files_only"] is True
        assert kwargs["config"].rope_parameters == {"rope_theta": 10000.0, "rope_type": "linear", "factor": 2.0}

    def test_pad_token_falls_back_to_eos(self):
        # SimpleNamespace (not MagicMock) so the ``getattr(tok, "tokenizer",
        # tok)`` inner-tokenizer probe falls back to ``tok`` itself rather than
        # auto-vivifying a ``.tokenizer`` child mock.
        fake_tok = SimpleNamespace(pad_token=None, eos_token="</s>")
        fake_transformers = MagicMock()
        fake_transformers.AutoTokenizer.from_pretrained.return_value = fake_tok
        cfg = _cfg()
        with patch.dict("sys.modules", {"transformers": fake_transformers}):
            out = model_mod._load_tokenizer(cfg, trust_remote_code=False)
        assert out is fake_tok
        assert fake_tok.pad_token == "</s>"

    def test_existing_pad_token_preserved(self):
        fake_tok = SimpleNamespace(pad_token="[PAD]", eos_token="</s>")
        fake_transformers = MagicMock()
        fake_transformers.AutoTokenizer.from_pretrained.return_value = fake_tok
        cfg = _cfg()
        with patch.dict("sys.modules", {"transformers": fake_transformers}):
            model_mod._load_tokenizer(cfg, trust_remote_code=False)
        assert fake_tok.pad_token == "[PAD]"


class TestChatTemplateNameCannotEscapeTheSaveDirectory:
    """CVE-2026-9856: a ``chat_template`` name from a Hub repo was used as a file name by ``save_pretrained``.

    ForgeLM loads a tokenizer from a Hub repo and saves it again to ``final_model/`` (trainer, GGUF export, merge), so
    a crafted ``tokenizer_config.json`` could write a file outside the output directory. Fixed in transformers
    5.10.0 (yanked) and 5.10.1, which is why the declared floor is ``>=5.10.1``. This uses the installed transformers
    and a tiny local tokenizer, so it also fails on a floor install that predates the fix.
    """

    def _crafted_tokenizer_dir(self, root):
        import json

        from tokenizers import Tokenizer, models, pre_tokenizers
        from transformers import PreTrainedTokenizerFast

        tok = Tokenizer(models.WordLevel({"[UNK]": 0, "hello": 1, "</s>": 2}, unk_token="[UNK]"))
        tok.pre_tokenizer = pre_tokenizers.Whitespace()
        source = root / "hub_repo"
        PreTrainedTokenizerFast(tokenizer_object=tok, unk_token="[UNK]", eos_token="</s>").save_pretrained(source)
        config_file = source / "tokenizer_config.json"
        config = json.loads(config_file.read_text(encoding="utf-8"))
        config["chat_template"] = [
            {"name": "../../../ESCAPED_BY_CHAT_TEMPLATE", "template": "{{ messages }}"},
            {"name": "default", "template": "{{ messages }}"},
        ]
        config_file.write_text(json.dumps(config), encoding="utf-8")
        return source

    def test_a_traversal_name_is_refused_and_nothing_is_written_outside(self, tmp_path):
        source = self._crafted_tokenizer_dir(tmp_path)
        out = tmp_path / "run" / "final_model"
        cfg = _cfg(model={"name_or_path": str(source)})

        with pytest.raises(ValueError, match="Invalid chat template name"):
            tokenizer = model_mod._load_tokenizer(cfg, trust_remote_code=False)
            tokenizer.save_pretrained(out)

        escaped = [p for p in tmp_path.rglob("*") if p.is_file() and "ESCAPED" in p.name]
        assert escaped == [], f"a chat_template name wrote outside the save directory: {escaped}"


class TestBuildLoraConfig:
    """``_build_lora_config`` resolves the PEFT method and target modules."""

    def test_lora_target_modules_reach_peft(self):
        captured = {}

        def _fake_lora_config(**kwargs):
            captured.update(kwargs)
            return MagicMock(name="LoraConfig")

        cfg = _cfg(lora={"target_modules": ["q_proj", "k_proj"], "r": 8})
        with patch.dict("sys.modules", {"peft": MagicMock(LoraConfig=_fake_lora_config)}):
            model_mod._build_lora_config(cfg)
        assert captured["target_modules"] == ["q_proj", "k_proj"]
        assert captured["r"] == 8
        # default method 'lora' → no PiSSA init key
        assert "init_lora_weights" not in captured

    def test_pissa_sets_init_weights(self):
        captured = {}

        def _fake_lora_config(**kwargs):
            captured.update(kwargs)
            return MagicMock(name="LoraConfig")

        cfg = _cfg(lora={"method": "pissa"})
        with patch.dict("sys.modules", {"peft": MagicMock(LoraConfig=_fake_lora_config)}):
            model_mod._build_lora_config(cfg)
        assert captured["init_lora_weights"] == "pissa"


class TestResolvePeftFlags:
    """``_resolve_peft_flags`` is the single source of (use_dora, use_rslora, method)."""

    def test_method_dora_enables_use_dora(self):
        cfg = _cfg(lora={"method": "dora"})
        use_dora, use_rslora, method = model_mod._resolve_peft_flags(cfg)
        assert use_dora is True
        assert method == "dora"

    def test_method_rslora_enables_use_rslora(self):
        cfg = _cfg(lora={"method": "rslora"})
        use_dora, use_rslora, method = model_mod._resolve_peft_flags(cfg)
        assert use_rslora is True
        assert method == "rslora"


# ---------------------------------------------------------------------------
# Hub revision pinning + provenance recording
# ---------------------------------------------------------------------------
#
# The invariant these tests exist to protect: a commit SHA recorded as
# provenance must have come from the load that actually happened.  Several of
# them assert a *negative* (no independent ``HfApi`` query, no requested-ref
# echoed into ``revision_resolved``) because the defect they guard against is
# invisible in a passing happy path.

SHA_A = "0" * 39 + "a"
SHA_B = "1" * 39 + "b"


@pytest.fixture(autouse=True)
def _clear_revision_registry():
    """Keep the process-wide resolved-revision registry from leaking across tests."""
    model_mod._RESOLVED_MODEL_REVISIONS.clear()
    yield
    model_mod._RESOLVED_MODEL_REVISIONS.clear()


def _stub_resolver(monkeypatch, **record_overrides):
    """Replace ``compliance.resolve_model_revision`` with a canned record."""
    from forgelm import compliance as compliance_mod

    seen = {}

    def _fake(repo_id, *, requested=None, offline=False):
        seen["repo_id"] = repo_id
        seen["requested"] = requested
        seen["offline"] = offline
        record = {
            "repo_id": repo_id,
            "revision_requested": requested,
            "revision_resolved": None,
            "resolution_source": "unresolved",
        }
        record.update(record_overrides)
        return record

    monkeypatch.setattr(compliance_mod, "resolve_model_revision", _fake)
    return seen


class TestPrepareRevisionPin:
    """``prepare_revision_pin`` resolves first and hands the caller what to pin to."""

    def test_resolved_sha_is_the_pin(self, monkeypatch):
        _stub_resolver(monkeypatch, revision_resolved=SHA_A, resolution_source="resolved")
        pin, record = model_mod.prepare_revision_pin("org/model", role=model_mod.ROLE_BASE_MODEL)
        assert pin == SHA_A
        assert record["revision_resolved"] == SHA_A
        assert record["revision_pinned"] == SHA_A
        assert record["role"] == model_mod.ROLE_BASE_MODEL

    def test_unconfirmed_pin_loads_the_requested_ref_but_records_no_sha(self, monkeypatch):
        # The load must still honour the operator's pin; the *record* must not
        # claim a SHA nobody confirmed.  Echoing ``requested`` into
        # ``revision_resolved`` here is the fabricated-SHA defect.
        _stub_resolver(monkeypatch, resolution_source="pinned_unverified")
        pin, record = model_mod.prepare_revision_pin("org/model", role=model_mod.ROLE_BASE_MODEL, requested="my-branch")
        assert pin == "my-branch"
        assert record["revision_resolved"] is None
        assert record["revision_pinned"] == "my-branch"

    def test_unresolved_and_unpinned_yields_no_pin(self, monkeypatch):
        _stub_resolver(monkeypatch, resolution_source="unresolved")
        pin, record = model_mod.prepare_revision_pin("org/model", role=model_mod.ROLE_BASE_MODEL)
        assert pin is None
        assert record["revision_resolved"] is None
        assert record["revision_pinned"] is None

    def test_local_path_resolves_to_no_pin(self, monkeypatch):
        _stub_resolver(monkeypatch, resolution_source="local_path")
        pin, record = model_mod.prepare_revision_pin("/models/local", role=model_mod.ROLE_BASE_MODEL)
        assert pin is None
        assert record["resolution_source"] == "local_path"

    def test_offline_flag_reaches_the_resolver(self, monkeypatch):
        seen = _stub_resolver(monkeypatch, resolution_source="unresolved")
        model_mod.prepare_revision_pin("org/model", role=model_mod.ROLE_BASE_MODEL, offline=True)
        assert seen["offline"] is True

    def test_offline_env_var_forces_offline_resolution(self, monkeypatch):
        seen = _stub_resolver(monkeypatch, resolution_source="unresolved")
        monkeypatch.setenv("HF_HUB_OFFLINE", "1")
        model_mod.prepare_revision_pin("org/model", role=model_mod.ROLE_BASE_MODEL, offline=False)
        assert seen["offline"] is True

    def test_unpinned_hub_repo_is_warned_by_name(self, monkeypatch, caplog):
        _stub_resolver(monkeypatch, resolution_source="unresolved")
        with caplog.at_level("WARNING", logger="forgelm.model"):
            model_mod.prepare_revision_pin("org/model", role=model_mod.ROLE_BASE_MODEL)
        assert "org/model" in caplog.text
        assert "UNPINNED" in caplog.text

    def test_local_path_is_not_warned_as_unpinned(self, monkeypatch, caplog):
        # A directory on disk has no Hub commit; warning about it is noise that
        # trains operators to ignore the warning that matters.
        _stub_resolver(monkeypatch, resolution_source="local_path")
        with caplog.at_level("WARNING", logger="forgelm.model"):
            model_mod.prepare_revision_pin("/models/local", role=model_mod.ROLE_BASE_MODEL)
        assert "UNPINNED" not in caplog.text


class TestRevisionRegistry:
    """The registry is the only sanctioned source of recorded model provenance."""

    def test_record_then_read_round_trips(self):
        record = {
            "repo_id": "org/model",
            "role": model_mod.ROLE_BASE_MODEL,
            "revision_resolved": SHA_A,
            "revision_requested": None,
            "resolution_source": "resolved",
            "revision_pinned": SHA_A,
        }
        model_mod.record_loaded_revision(record)
        assert model_mod.get_loaded_model_revision("org/model")["revision_resolved"] == SHA_A

    def test_unrecorded_repo_reads_as_unknown(self):
        assert model_mod.get_loaded_model_revision("org/never-loaded") is None

    def test_roles_do_not_overwrite_each_other(self):
        # Llama-Guard can be both safety classifier and judge; only one of them
        # may be pinned, and neither may inherit the other's provenance.
        model_mod.record_loaded_revision(
            {"repo_id": "meta/guard", "role": model_mod.ROLE_BASE_MODEL, "revision_resolved": SHA_A}
        )
        model_mod.record_loaded_revision(
            {"repo_id": "meta/guard", "role": model_mod.ROLE_SAFETY_CLASSIFIER, "revision_resolved": SHA_B}
        )
        assert model_mod.get_loaded_model_revision("meta/guard")["revision_resolved"] == SHA_A
        assert (
            model_mod.get_loaded_model_revision("meta/guard", model_mod.ROLE_SAFETY_CLASSIFIER)["revision_resolved"]
            == SHA_B
        )

    def test_returned_record_is_a_copy(self):
        model_mod.record_loaded_revision(
            {"repo_id": "org/model", "role": model_mod.ROLE_BASE_MODEL, "revision_resolved": SHA_A}
        )
        model_mod.get_loaded_model_revision("org/model")["revision_resolved"] = "tampered"
        assert model_mod.get_loaded_model_revision("org/model")["revision_resolved"] == SHA_A

    def test_record_without_repo_or_role_is_dropped(self):
        model_mod.record_loaded_revision({"role": model_mod.ROLE_BASE_MODEL})
        model_mod.record_loaded_revision({"repo_id": "org/model"})
        assert model_mod._RESOLVED_MODEL_REVISIONS == {}


class TestRevisionReachesEveryLoadSite:
    """All base-model load sites take the *same* pin, or none of them do.

    Missing one leaves the tokenizer free to drift from the weights while the
    manifest still reports a pin — a config-claimed guarantee that is only
    partly true, which is worse than no claim.
    """

    def test_build_model_kwargs_carries_revision(self):
        cfg = _cfg()
        with patch("torch.cuda.is_available", return_value=False):
            kwargs = model_mod._build_model_kwargs(cfg, trust_remote_code=False, revision=SHA_A)
        assert kwargs["revision"] == SHA_A

    def test_build_model_kwargs_defaults_revision_to_none(self):
        cfg = _cfg()
        with patch("torch.cuda.is_available", return_value=False):
            kwargs = model_mod._build_model_kwargs(cfg, trust_remote_code=False)
        assert kwargs["revision"] is None

    def test_tokenizer_receives_revision(self):
        captured = {}

        def _from_pretrained(path, **kwargs):
            captured.update(kwargs)
            tok = MagicMock()
            tok.pad_token = "<pad>"
            return tok

        cfg = _cfg()
        fake = MagicMock()
        fake.AutoTokenizer.from_pretrained = _from_pretrained
        with patch.dict("sys.modules", {"transformers": fake}):
            model_mod._load_tokenizer(cfg, trust_remote_code=False, revision=SHA_A)
        assert captured["revision"] == SHA_A

    def test_processor_receives_revision(self):
        captured = {}

        def _from_pretrained(path, **kwargs):
            captured.update(kwargs)
            proc = MagicMock()
            proc.tokenizer.pad_token = "<pad>"
            return proc

        cfg = _cfg(model={"name_or_path": "org/model", "multimodal": {"enabled": True}})
        fake = MagicMock()
        fake.AutoProcessor.from_pretrained = _from_pretrained
        with patch.dict("sys.modules", {"transformers": fake}):
            model_mod._load_tokenizer(cfg, trust_remote_code=False, revision=SHA_A)
        assert captured["revision"] == SHA_A


class TestUnslothRevisionSupport:
    """unsloth is an optional extra: whether it honours ``revision`` is decided
    against the installed package, never assumed."""

    def test_named_revision_and_exact_repo_parameters_count_as_support(self):
        class _Loader:
            @staticmethod
            def from_pretrained(model_name, revision=None, *, use_exact_model_name=False):
                return None, None

        assert model_mod._unsloth_accepts_revision(_Loader) is True

    def test_bare_kwargs_does_not_count_as_support(self):
        # A kwarg that is accepted and silently dropped is indistinguishable
        # from one that is honoured — exactly the false-pin this rejects.
        class _Loader:
            @staticmethod
            def from_pretrained(model_name, **kwargs):
                return None, None

        assert model_mod._unsloth_accepts_revision(_Loader) is False

    def test_uninspectable_loader_does_not_count_as_support(self):
        class _Loader:
            from_pretrained = object()

        assert model_mod._unsloth_accepts_revision(_Loader) is False

    @pytest.mark.parametrize(
        "training, named",
        [
            ({"rope_scaling": {"type": "linear", "factor": 2.0}}, "training.rope_scaling is"),
            ({"sliding_window_attention": 4096}, "training.sliding_window_attention is"),
            (
                {"rope_scaling": {"type": "linear", "factor": 2.0}, "sliding_window_attention": 4096},
                "training.rope_scaling and training.sliding_window_attention are",
            ),
        ],
    )
    def test_config_overrides_the_backend_cannot_apply_are_refused_before_any_load(self, training, named):
        from forgelm.config import ConfigError

        cfg = _cfg(model={"name_or_path": "org/model", "backend": "unsloth"}, training=training)
        loader = MagicMock()
        with patch.dict("sys.modules", {"unsloth": MagicMock(FastLanguageModel=loader)}):
            with pytest.raises(ConfigError, match=f"{named} not supported by the unsloth backend"):
                model_mod._load_unsloth(cfg)
        loader.from_pretrained.assert_not_called()

    def test_pin_on_unsupported_unsloth_fails_closed(self, monkeypatch):
        _stub_resolver(monkeypatch, revision_resolved=SHA_A, resolution_source="pinned_resolved")

        class _Loader:
            @staticmethod
            def from_pretrained(model_name, **kwargs):
                raise AssertionError("load must not run when the pin cannot be honoured")

        cfg = _cfg(model={"name_or_path": "org/model", "backend": "unsloth", "revision": SHA_A})
        with patch.dict("sys.modules", {"unsloth": MagicMock(FastLanguageModel=_Loader)}):
            with pytest.raises(RuntimeError, match="must expose both"):
                model_mod._load_unsloth(cfg)
        assert model_mod.get_loaded_model_revision("org/model") is None

    def test_unpinned_unsloth_load_proceeds_and_records_nothing(self, monkeypatch, caplog):
        class _Loader:
            @staticmethod
            def from_pretrained(model_name, **kwargs):
                return MagicMock(), MagicMock()

            @staticmethod
            def get_peft_model(model, **kwargs):
                return model

        cfg = _cfg(model={"name_or_path": "org/model", "backend": "unsloth"})
        with patch.dict("sys.modules", {"unsloth": MagicMock(FastLanguageModel=_Loader)}):
            with caplog.at_level("WARNING", logger="forgelm.model"):
                model_mod._load_unsloth(cfg)
        assert "UNPINNED" in caplog.text
        assert model_mod.get_loaded_model_revision("org/model") is None

    def test_unset_revision_preserves_unsloth_default_mapping(self, monkeypatch, caplog):
        query = MagicMock(return_value=SHA_A)
        monkeypatch.setattr("forgelm.compliance._query_hub_model_revision", query)
        captured = {}

        class _Loader:
            @staticmethod
            def from_pretrained(model_name, revision=None, use_exact_model_name=False, **kwargs):
                captured.update(revision=revision, use_exact_model_name=use_exact_model_name)
                return SimpleNamespace(
                    config=SimpleNamespace(name_or_path="org/mirror", _commit_hash=SHA_A)
                ), MagicMock()

            get_peft_model = MagicMock(side_effect=lambda model, **kwargs: model)

        cfg = _cfg(model={"name_or_path": "org/model", "backend": "unsloth"})
        monkeypatch.setitem(sys.modules, "unsloth", MagicMock(FastLanguageModel=_Loader))
        model_mod._load_unsloth(cfg)

        query.assert_not_called()
        assert captured == {"revision": None, "use_exact_model_name": False}
        assert model_mod.get_loaded_model_revision("org/model") is None
        assert "UNPINNED" in caplog.text

    @pytest.mark.parametrize(
        "loaded_repo,loaded_sha,verified",
        [
            ("org/model", SHA_A, True),
            ("org/mirror", SHA_A, False),
            ("org/model", "b" * 40, False),
            ("org/model", None, False),
        ],
    )
    def test_supported_unsloth_records_only_verified_pin(self, monkeypatch, loaded_repo, loaded_sha, verified):
        _stub_resolver(monkeypatch, revision_resolved=SHA_A, resolution_source="pinned_resolved")
        captured = {}

        class _Loader:
            @staticmethod
            def from_pretrained(model_name, revision=None, use_exact_model_name=False, **kwargs):
                captured.update(revision=revision, use_exact_model_name=use_exact_model_name)
                config = SimpleNamespace(name_or_path=loaded_repo, _commit_hash=loaded_sha)
                return SimpleNamespace(config=config), MagicMock()

            get_peft_model = MagicMock(side_effect=lambda model, **kwargs: model)

        cfg = _cfg(model={"name_or_path": "org/model", "backend": "unsloth", "revision": SHA_A})
        with patch.dict("sys.modules", {"unsloth": MagicMock(FastLanguageModel=_Loader)}):
            if verified:
                model_mod._load_unsloth(cfg)
                assert model_mod.get_loaded_model_revision("org/model")["revision_resolved"] == SHA_A
                _Loader.get_peft_model.assert_called_once()
            else:
                with pytest.raises(RuntimeError, match="did not verify the requested base model"):
                    model_mod._load_unsloth(cfg)
                assert model_mod.get_loaded_model_revision("org/model") is None
                _Loader.get_peft_model.assert_not_called()
        assert captured == {"revision": SHA_A, "use_exact_model_name": True}

    def test_unpinned_reload_replaces_stale_evidence_in_manifest_and_model_card(self, monkeypatch):
        from forgelm.compliance import generate_training_manifest
        from forgelm.model_card import _base_model_revision_arg

        _stub_resolver(monkeypatch, revision_resolved=SHA_A, resolution_source="pinned_resolved")
        repo = "org/model"
        payload = {"name_or_path": repo, "backend": "unsloth"}
        pinned = _cfg(model={**payload, "revision": SHA_A})
        unpinned = _cfg(model=payload)

        class _Loader:
            @staticmethod
            def from_pretrained(model_name, revision=None, use_exact_model_name=False, **kwargs):
                config = SimpleNamespace(name_or_path=repo if revision else "org/mirror", _commit_hash=revision)
                return SimpleNamespace(config=config), MagicMock()

            get_peft_model = staticmethod(lambda model, **kwargs: model)

        other_role = model_mod.ROLE_SAFETY_CLASSIFIER
        model_mod.record_loaded_revision({"role": other_role, "repo_id": repo, "revision_resolved": SHA_A})
        monkeypatch.setitem(sys.modules, "unsloth", MagicMock(FastLanguageModel=_Loader))
        model_mod.get_model_and_tokenizer(pinned)
        assert (
            generate_training_manifest(pinned, {})["model_lineage"]["base_model_revision"]["revision_resolved"] == SHA_A
        )
        assert _base_model_revision_arg(pinned) == f', revision="{SHA_A}"'
        model_mod.get_model_and_tokenizer(unpinned)

        lineage = generate_training_manifest(unpinned, {})["model_lineage"]
        assert lineage["base_model_revision"]["revision_resolved"] is None
        assert [entry["role"] for entry in lineage["component_revisions"]] == [other_role]
        assert _base_model_revision_arg(unpinned) == ""

    def test_loaded_unsloth_metadata_can_verify_pin_after_lookup_misses(self, monkeypatch):
        from forgelm.compliance import generate_training_manifest
        from forgelm.model_card import _base_model_revision_arg

        monkeypatch.setattr("forgelm.compliance._query_hub_model_revision", lambda *args: None)
        monkeypatch.setattr("forgelm.compliance._cached_snapshot_revision", lambda *args: None)
        repo = "org/model"
        sha = "ab" * 20

        class _Loader:
            @staticmethod
            def from_pretrained(model_name, revision=None, use_exact_model_name=False, **kwargs):
                assert (model_name, revision, use_exact_model_name) == (repo, sha, True)
                config = SimpleNamespace(name_or_path=repo, _commit_hash=sha)
                return SimpleNamespace(config=config), MagicMock()

            get_peft_model = staticmethod(lambda model, **kwargs: model)

        cfg = _cfg(model={"name_or_path": repo, "backend": "unsloth", "revision": sha.upper()})
        monkeypatch.setitem(sys.modules, "unsloth", MagicMock(FastLanguageModel=_Loader))
        model_mod.get_model_and_tokenizer(cfg)

        record = generate_training_manifest(cfg, {})["model_lineage"]["base_model_revision"]
        assert record == {
            "repo_id": repo,
            "revision_requested": sha.upper(),
            "revision_pinned": sha,
            "revision_resolved": sha,
            "resolution_source": "loaded_verified",
        }
        assert _base_model_revision_arg(cfg) == f', revision="{sha}"'

    def test_unresolved_unsloth_ref_fails_before_loading(self, monkeypatch):
        _stub_resolver(monkeypatch, resolution_source="pinned_unverified")

        class _Loader:
            @staticmethod
            def from_pretrained(model_name, revision=None, use_exact_model_name=False, **kwargs):
                pytest.fail("Unsloth cannot prove a symbolic ref is immutable")

        cfg = _cfg(model={"name_or_path": "org/model", "backend": "unsloth", "revision": "moving-tag"})
        monkeypatch.setitem(sys.modules, "unsloth", MagicMock(FastLanguageModel=_Loader))
        with pytest.raises(RuntimeError, match="could not be resolved to a commit SHA"):
            model_mod._load_unsloth(cfg)
        assert model_mod.get_loaded_model_revision("org/model") is None


class TestGetModelAndTokenizerPinsEverything:
    """End-to-end: one resolve, one pin, every load site, recorded only after.

    This is the test that would catch wiring ``revision`` into
    ``_build_model_kwargs`` alone and letting the tokenizer regress silently.
    """

    def _fake_transformers(self, captured):
        def _tok(path, **kwargs):
            captured["tokenizer"] = kwargs.get("revision")
            tok = MagicMock()
            tok.pad_token = "<pad>"
            tok.pad_token_id = 0
            return tok

        def _model(path, **kwargs):
            captured["model"] = kwargs.get("revision")
            m = MagicMock()
            m.config.pad_token_id = None
            return m

        fake = MagicMock()
        fake.AutoTokenizer.from_pretrained = _tok
        fake.AutoModelForCausalLM.from_pretrained = _model
        return fake

    def _fake_peft(self):
        fake = MagicMock()
        fake.get_peft_model = lambda model, cfg: model
        fake.prepare_model_for_kbit_training = lambda model: model
        return fake

    def test_tokenizer_and_weights_share_one_resolved_pin(self, monkeypatch):
        _stub_resolver(monkeypatch, revision_resolved=SHA_A, resolution_source="resolved")
        captured = {}
        cfg = _cfg()
        with patch("torch.cuda.is_available", return_value=False):
            with patch.dict(
                "sys.modules",
                {"transformers": self._fake_transformers(captured), "peft": self._fake_peft()},
            ):
                model_mod.get_model_and_tokenizer(cfg)
        assert captured["tokenizer"] == SHA_A
        assert captured["model"] == SHA_A
        assert model_mod.get_loaded_model_revision("org/model")["revision_resolved"] == SHA_A

    def test_nothing_is_recorded_when_the_weight_load_fails(self, monkeypatch):
        # Provenance for a load that never completed is the same class of
        # falsehood as a SHA the load never used.
        _stub_resolver(monkeypatch, revision_resolved=SHA_A, resolution_source="resolved")
        captured = {}
        fake_tf = self._fake_transformers(captured)

        def _boom(path, **kwargs):
            raise OSError("hub down")

        fake_tf.AutoModelForCausalLM.from_pretrained = _boom
        cfg = _cfg()
        with patch("torch.cuda.is_available", return_value=False):
            with patch.dict("sys.modules", {"transformers": fake_tf, "peft": self._fake_peft()}):
                with pytest.raises(OSError):
                    model_mod.get_model_and_tokenizer(cfg)
        assert model_mod.get_loaded_model_revision("org/model") is None

    def test_unresolvable_repo_loads_unpinned_and_records_nothing(self, monkeypatch):
        _stub_resolver(monkeypatch, resolution_source="unresolved")
        captured = {}
        cfg = _cfg()
        with patch("torch.cuda.is_available", return_value=False):
            with patch.dict(
                "sys.modules",
                {"transformers": self._fake_transformers(captured), "peft": self._fake_peft()},
            ):
                model_mod.get_model_and_tokenizer(cfg)
        assert captured["tokenizer"] is None
        assert captured["model"] is None
        rec = model_mod.get_loaded_model_revision("org/model")
        assert rec is not None and rec["revision_resolved"] is None


class TestModelCardRevisionSnippet:
    """The generated card's usage snippet reproduces the pin, or says nothing.

    A card inside an Annex IV bundle that tells a downstream reader
    ``from_pretrained("org/model")`` with no revision hands them the repo's
    default branch — the exact property the surrounding bundle claims to
    establish.  Lives here because the snippet's only input is
    ``forgelm.model``'s resolved-revision registry.
    """

    def test_kwarg_emitted_when_the_base_sha_is_known(self):
        from forgelm import model_card as card_mod

        model_mod.record_loaded_revision(
            {"repo_id": "org/model", "role": model_mod.ROLE_BASE_MODEL, "revision_resolved": SHA_A}
        )
        cfg = _cfg()
        assert card_mod._base_model_revision_arg(cfg) == f', revision="{SHA_A}"'

    def test_kwarg_omitted_when_unknown(self):
        # Never ``revision="None"``: a broken snippet teaches nothing and a
        # fabricated one teaches something false.
        from forgelm import model_card as card_mod

        assert card_mod._base_model_revision_arg(_cfg()) == ""

    def test_unverified_pin_emits_no_kwarg(self):
        # revision_resolved is None here — the operator's ref was never
        # confirmed, so the card must not present it as a commit.
        from forgelm import model_card as card_mod

        model_mod.record_loaded_revision(
            {
                "repo_id": "org/model",
                "role": model_mod.ROLE_BASE_MODEL,
                "revision_resolved": None,
                "revision_pinned": "my-branch",
            }
        )
        assert card_mod._base_model_revision_arg(_cfg()) == ""

    def test_rendered_card_contains_the_revision(self, tmp_path):
        from forgelm import model_card as card_mod

        model_mod.record_loaded_revision(
            {"repo_id": "org/model", "role": model_mod.ROLE_BASE_MODEL, "revision_resolved": SHA_A}
        )
        path = card_mod.generate_model_card(_cfg(), {}, str(tmp_path))
        body = open(path, encoding="utf-8").read()
        assert f'from_pretrained("org/model", revision="{SHA_A}")' in body

    def test_rendered_card_is_valid_python_when_unpinned(self, tmp_path):
        from forgelm import model_card as card_mod

        path = card_mod.generate_model_card(_cfg(), {}, str(tmp_path))
        body = open(path, encoding="utf-8").read()
        assert 'from_pretrained("org/model")' in body
        assert "revision=" not in body


@pytest.mark.parametrize("count", [1, 2, 7, 9])
def test_longrope_factors_must_match_checkpoint(tmp_path, count):
    from forgelm.config import ConfigError

    TestWithSlidingWindow._qwen2().save_pretrained(tmp_path)
    cfg = _cfg(
        model={"name_or_path": str(tmp_path), "load_in_4bit": False},
        training={
            "rope_scaling": {
                "type": "longrope",
                "short_factor": [1.0] * count,
                "long_factor": [2.0] * count,
                "factor": 2.0,
            }
        },
    )
    with pytest.raises(ConfigError, match="requires 8 factors for rotary dimension 16"):
        model_mod._build_model_kwargs(cfg, False)


def test_manual_mistral_window_changes_attention():
    from pathlib import Path

    import torch
    import yaml
    from transformers import MistralConfig, MistralForCausalLM

    for lang in ("en", "tr"):
        page = (Path(__file__).parents[1] / "docs" / "usermanuals" / lang / "training" / "long-context.md").read_text(
            encoding="utf-8"
        )
        example = yaml.safe_load(page.split("```yaml\n", 1)[1].split("```", 1)[0])
        assert example["model"]["name_or_path"] == "mistralai/Mistral-7B-Instruct-v0.1"
        assert example["training"]["sliding_window_attention"] == 2048
    cfg = MistralConfig(
        vocab_size=64,
        hidden_size=32,
        num_hidden_layers=1,
        num_attention_heads=2,
        num_key_value_heads=1,
        intermediate_size=64,
        sliding_window=4096,
    )
    with torch.random.fork_rng(devices=[]), torch.no_grad():
        torch.manual_seed(55)
        full = MistralForCausalLM(cfg).eval()
        windowed = MistralForCausalLM(model_mod._with_sliding_window(MistralConfig.from_dict(cfg.to_dict()), 4)).eval()
        windowed.load_state_dict(full.state_dict())
        ids = torch.arange(1, 12).unsqueeze(0)
        assert not torch.allclose(full(input_ids=ids).logits[:, -1], windowed(input_ids=ids).logits[:, -1])
