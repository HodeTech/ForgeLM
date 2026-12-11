"""Tokenization shared by the safety and judge target-model evaluators."""

from typing import Any, List, Optional


def _tokenize_eval_prompts(tokenizer: Any, prompts: List[str], *, padding: Optional[str] = None) -> Any:
    """Render a user turn when the evaluated tokenizer has a chat template."""
    options: dict[str, Any] = {"return_tensors": "pt", "truncation": True, "max_length": 1024}
    template = getattr(tokenizer, "chat_template", None)
    if isinstance(template, (str, dict)) and template:
        from jinja2 import TemplateError

        try:
            prompts = [
                tokenizer.apply_chat_template(
                    [{"role": "user", "content": prompt}], tokenize=False, add_generation_prompt=True
                )
                for prompt in prompts
            ]
        except TemplateError as exc:
            raise ValueError("The target model's chat template could not format a user turn.") from exc
        # The rendered template already contains the model's control tokens.
        options["add_special_tokens"] = False
    if padding is not None:
        return tokenizer(prompts, padding=padding, **options)
    return tokenizer(prompts[0], **options)
