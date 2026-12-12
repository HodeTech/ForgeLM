"""Tokenization shared by the safety and judge target-model evaluators."""

from typing import Any, List, Optional

_MAX_EVAL_PROMPT_TOKENS = 1024


class _EvalPromptError(ValueError):
    """A safe-to-report error formatting or fitting an evaluation turn."""


def _tokenize_eval_prompts(tokenizer: Any, prompts: List[str], *, padding: Optional[str] = None) -> Any:
    """Render a user turn when the evaluated tokenizer has a chat template."""
    options: dict[str, Any] = {"return_tensors": "pt"}
    template = getattr(tokenizer, "chat_template", None)
    use_template = isinstance(template, (str, dict)) and bool(template)
    if use_template:
        from jinja2 import TemplateError

        try:
            prompts = [
                tokenizer.apply_chat_template(
                    [{"role": "user", "content": prompt}], tokenize=False, add_generation_prompt=True
                )
                for prompt in prompts
            ]
        except (TemplateError, ValueError, TypeError) as exc:
            raise _EvalPromptError("The target model's chat template could not format a user turn.") from exc
        # Do not strip the assistant turn or duplicate the template's control tokens.
        options.update(truncation=False, add_special_tokens=False)
    else:
        options.update(truncation=True, max_length=_MAX_EVAL_PROMPT_TOKENS)
    if padding is not None:
        options["padding"] = padding
    inputs = tokenizer(prompts if padding is not None else prompts[0], **options)
    if use_template and inputs["input_ids"].shape[-1] > _MAX_EVAL_PROMPT_TOKENS:
        raise _EvalPromptError(f"Rendered evaluation prompt exceeds the {_MAX_EVAL_PROMPT_TOKENS}-token budget.")
    return inputs
