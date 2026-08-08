"""Every prompt template must render against exactly the variables its phase
passes it.

This is the cheapest test in the suite and it guards the most embarrassing
failure: `Template.substitute` raises on the first unknown `$name`, so a
template referring to a variable the phase does not pass fails *every* run of
that phase, at the point where the worktree is already built and the budget
already checked -- and it fails identically whether the prompt is brilliant or
empty. A one-character typo in a prompt is otherwise indistinguishable from a
broken pipeline.

The expected variable sets below are written out by hand rather than imported.
That is the point: they are a second, independent statement of the contract, so
a change to either side has to be made deliberately on both.
"""

from __future__ import annotations

from pathlib import Path
from string import Template

import pytest

PROMPTS_DIR = Path(__file__).parent.parent / "cairn" / "prompts"

EXPECTED_VARIABLES = {
    "spec.md": {
        "issue_identifier",
        "issue_title",
        "issue_description",
        "issue_url",
        "comments",
        "repo_tree",
        "agents_md",
        "conventions_md",
    },
    "build.md": {
        "spec",
        "agents_md",
        "repo_tree",
        "branch",
        "attempt",
        "max_attempts",
        "mode",
        "rework_block",
    },
    "review.md": {"spec", "agents_md", "diff", "changed_files", "build_summary", "blocked_block"},
}


@pytest.mark.parametrize("name", sorted(EXPECTED_VARIABLES))
def test_template_renders_with_exactly_what_its_phase_passes(name):
    template = Template((PROMPTS_DIR / name).read_text())
    # substitute() raises KeyError on an unknown $name and ValueError on a bare
    # or malformed `$` -- a literal dollar sign in prompt text must be `$$`.
    template.substitute(**{key: "X" for key in EXPECTED_VARIABLES[name]})


@pytest.mark.parametrize("name", sorted(EXPECTED_VARIABLES))
def test_template_is_payload_only(name):
    """Documentation in a template is billed as input tokens on every call and
    read by the model as context. It belongs in prompts/README.md."""
    text = (PROMPTS_DIR / name).read_text()
    assert "<!--" not in text, f"{name} contains an HTML comment; move it to prompts/README.md"


def test_readme_is_not_a_template():
    """It must never be rendered, which is what makes it the safe place for
    notes about the prompts."""
    assert (PROMPTS_DIR / "README.md").is_file()
    assert set(PROMPTS_DIR.glob("*.md")) - {PROMPTS_DIR / "README.md"} == {
        PROMPTS_DIR / name for name in EXPECTED_VARIABLES
    }
