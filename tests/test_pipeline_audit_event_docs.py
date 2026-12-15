"""Check the pipeline audit event lists in both user manuals."""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(("language", "label"), [("en", "Audit events"), ("tr", "Audit olayları")])
def test_pipeline_audit_events_match_implementation(language: str, label: str) -> None:
    source = ast.parse((ROOT / "forgelm/cli/_pipeline.py").read_text(encoding="utf-8"))
    events = {
        value.value
        for call in ast.walk(source)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "_audit_event"
        and call.args
        for value in ast.walk(call.args[0])
        if isinstance(value, ast.Constant)
        and isinstance(value.value, str)
        and value.value.startswith("pipeline.")
    }
    manual = (ROOT / f"docs/usermanuals/{language}/training/pipelines.md").read_text(encoding="utf-8")
    line = next(line for line in manual.splitlines() if line.startswith(f"- **{label}**:"))
    documented = {part for part in line.split("`")[1::2] if part.startswith("pipeline.")}
    count = int(line.split(": ", 1)[1].split()[0])
    assert documented == events, "documented pipeline events differ from implementation"
    assert count == len(events)
