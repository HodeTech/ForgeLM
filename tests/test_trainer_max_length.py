"""Sequence limits on real TRL configs and on GRPO prompts before rollout."""

import pytest


@pytest.mark.parametrize("trainer_type", ["sft", "dpo", "kto", "orpo", "simpo"])
def test_real_config_passes_max_length(tmp_path, minimal_config, trainer_type):
    from forgelm.config import ForgeConfig
    from forgelm.trainer import ForgeTrainer

    cfg = ForgeConfig.model_validate(
        minimal_config(
            model={"name_or_path": "local", "max_length": 4096},
            training={"trainer_type": trainer_type, "output_dir": str(tmp_path), "report_to": "none"},
        )
    )
    trainer = ForgeTrainer(None, None, cfg, {"train": list(range(10))})
    assert trainer._get_training_args_for_type().max_length == 4096


def test_grpo_filters_whole_rows_at_token_boundary(caplog):
    from forgelm.config import ConfigError
    from forgelm.data import _filter_grpo_prompts

    class Tokenizer:
        def __call__(self, *, text, truncation):
            assert not truncation
            return {"input_ids": [text[0].split()]}

        def apply_chat_template(self, prompt, *, tokenize, add_generation_prompt, return_dict, truncation):
            assert tokenize and add_generation_prompt and return_dict and not truncation
            return {"input_ids": [["user", prompt[0][0]["content"], "assistant"]]}

    rows = [
        {"prompt": "one two three", "gold_answer": "1"},
        {"prompt": [{"role": "user", "content": "Hi"}], "gold_answer": "2"},
        {"prompt": "one two three four", "gold_answer": "3"},
    ]
    assert _filter_grpo_prompts(rows, Tokenizer(), 3) == rows[:2]
    assert "Excluded 1 GRPO prompts" in caplog.text
    with pytest.raises(ConfigError, match="No GRPO training prompts"):
        _filter_grpo_prompts(rows, Tokenizer(), 2)
    with pytest.raises(ConfigError, match="Each GRPO prompt"):
        _filter_grpo_prompts([{"prompt": None}], Tokenizer(), 2)
