---
title: Group Relative Policy Optimization (GRPO)
description: Reinforcement learning for reasoning — train against a reward function with built-in shaping.
---

# Group Relative Policy Optimization (GRPO)

GRPO is the reinforcement-learning trainer in ForgeLM. The model generates several responses to each prompt, your reward function scores them, and GRPO updates the policy to favour higher-reward outputs. It's the right choice for tasks with verifiable correctness (math, code) or programmatic quality signals.

ForgeLM counts the full prompt including the chat generation prefix. `model.max_length` caps the prompt alone. When the model declares a context window, ForgeLM also reserves `grpo_max_completion_length` within that window. Rows exceeding either limit are dropped intact. The training manifest records `grpo_prompts_excluded`. The governance report lists retained training rows in `splits.train` and records input counts, exclusions and unused validation rows under `grpo`.

## When to use GRPO

| Use GRPO when... | Use DPO/SimPO when... |
|---|---|
| You can write a reward function (math grader, test runner). | Your quality signal is human preferences only. |
| Tasks have a verifiable correct answer. | Tasks are open-ended ("write a marketing email"). |
| You want format-shaping rewards in addition to correctness. | You need stable, well-understood training dynamics. |
| You're building a reasoning model. | You're building a chat assistant. |

```mermaid
flowchart LR
    A[Prompt] --> B[Sample N responses]
    B --> C[Score each<br/>with reward fn]
    C --> D[Compute group-relative<br/>advantage]
    D --> E[Update policy]
    E --> A
    classDef step fill:#1c2030,stroke:#f97316,color:#e6e7ec
    classDef io fill:#161a24,stroke:#0ea5e9,color:#e6e7ec
    class A,E io
    class B,C,D step
```

## Quick example

```yaml
model:
  name_or_path: "./checkpoints/sft-base"
  load_in_4bit: false
  max_length: 512

lora:
  r: 16
  alpha: 32
  target_modules: ["q_proj", "k_proj", "v_proj", "o_proj"]

data:
  dataset_name_or_path: "data/math-prompts.jsonl"

training:
  trainer_type: "grpo"
  max_steps: 1
  per_device_train_batch_size: 1
  gradient_accumulation_steps: 4
  learning_rate: 1.0e-6
  grpo_num_generations: 4
  grpo_max_completion_length: 32
  report_to: "none"
  output_dir: "./checkpoints/grpo"
```

Use a full local SFT checkpoint with the listed LoRA targets. This single-device example runs one step. A generation batch of four with four completions per prompt needs at least one retained training row. In general, divide TRL's effective generation batch size by `grpo_num_generations` to find the minimum row count. Incomplete groups alone cannot start training. A zero-step run cannot publish a candidate.

Put one object per line in `data/math-prompts.jsonl`. Use one prompt format throughout the dataset.

```json
{"prompt": "What is 2+2? End with Answer: <number>", "gold_answer": "4"}
{"prompt": "What is 3+5? End with Answer: <number>", "gold_answer": "8"}
```

## Built-in format shaping

For chat completions all rewards score the last assistant message, joining its text blocks in order. The default reward gives 80% weight to ending with `Answer: <value>` and 20% to character count, capped at 200 characters. A usable `gold_answer` adds a correctness reward. Setting `grpo_reward_model` instead selects a sequence classifier loaded from a local path or Hub ID. Python callables are unsupported.

## Configuration parameters

GRPO knobs are flat fields under `training:` (no nested `training.grpo:` block — see `forgelm/config.py` `TrainingConfig`):

| Parameter | Type | Default | Description |
|---|---|---|---|
| `training.grpo_num_generations` | int | `4` | Responses sampled per prompt. Higher = more stable advantage estimates, more compute. |
| `training.grpo_max_completion_length` | int | `512` | Cap on generated response length (legacy alias `grpo_max_new_tokens` accepted). |
| `training.grpo_reward_model` | `Optional[str]` | `null` | Sequence classifier path or Hub ID. Leave unset for built-in rewards. |
| `training.trainer_type` | string | `"sft"` | Set to `"grpo"` to enable the GRPO training path. |

ForgeLM does **not** expose `group_size` (it's `grpo_num_generations`), `beta`, `reward_function`, `format_reward`, `answer_pattern`, or `temperature` as configurable GRPO fields. KL `beta` and sampling `temperature` are governed by TRL's defaults; surfacing them is on the Phase 28+ backlog.

## Compute and memory

GRPO is the heaviest trainer:

- Generates `grpo_num_generations` responses per prompt (default 4) — that's 4× the inference cost of DPO.
- Keeps a reference model in memory.
- Reward computation may load additional models (judge LLM, reward model).

| Model | LoRA | `grpo_num_generations` | Approx VRAM (QLoRA) |
|---|---|---|---|
| 7B | yes | 8 | 18 GB |
| 13B | yes | 8 | 28 GB (needs 40 GB) |
| 7B | no | 8 | needs ZeRO-3 |

## Common pitfalls

:::warn
**Reward function with wrong scale.** Rewards in `[0, 1]` (or `[-1, 1]`) work best. Unbounded rewards (e.g. `correct ? 1000 : 0`) cause gradient explosions. Normalise to a sensible bounded range.
:::

:::warn
**`grpo_num_generations` too small.** With `grpo_num_generations=2`, GRPO's group-relative advantage estimate has no statistical power. Use 4 minimum, 8+ for stability.
:::

:::warn
**No SFT first.** GRPO from a base model rarely produces useful results — the model can't even output the right format, so almost every sample gets the minimum reward. SFT for format first, GRPO for correctness second.
:::

:::danger
**Reward hacking.** The model will exploit any unintended pattern in your reward function. Common cases:
- Rewarding chain-of-thought length → model writes infinitely.
- Rewarding the exact-string match of a final answer → model outputs nothing else.
- Rewarding "no errors in syntax" → model outputs trivial code that doesn't solve the problem.

Test your reward function against adversarial outputs *before* training. The format shaper helps but isn't a complete defence.
:::

## See also

- [Choosing a Trainer](#/concepts/choosing-trainer) — when GRPO beats DPO.
- [Auto-Revert](#/evaluation/auto-revert) — catch reward-hacking regressions.
- [Configuration Reference](#/reference/configuration) — full parameter list.
