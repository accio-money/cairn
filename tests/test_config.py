"""Tests for cairn.config's pricing rules, and a smoke test that the shipped
config.example.toml still loads.

Focused on the guard that makes codex spend visible: a config where a codex
worker could run an unpriced model must fail at load, because the alternative
is discovering it after the money is gone.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from cairn import config as config_module

EXAMPLE_CONFIG = Path(__file__).parent.parent / "config.example.toml"

_BASE = """
[linear]
api_key = "k"
bot_user_id = "b"
team_key = "ENG"

[budget]
monthly_usd = 100.0
per_issue_usd = 10.0
max_review_iterations = 3

[workers.spec]
cmd = "claude"
model = "model-a"

[workers.build]
cmd = "{build_cmd}"
model = "model-a"

[workers.review]
cmd = "claude"
model = "model-a"

[models]
allowlist = ["model-a", "model-b"]

[gates]
max_diff_lines = 800
check_timeout_s = 900

[repos.ENG]
path = "/tmp/repo"
base_branch = "main"
check_cmd = "make check"

[states]
todo = "Todo"
human_review = "Spec Review"
review = "Review"
ready_to_merge = "Ready to Merge"
development = "Ready to Develop"
blocked = "Blocked"
post_pr = "In Review (PR)"
"""

_PRICING = """
[models.pricing.model-a]
input_per_mtok_usd = 1.0
cached_input_per_mtok_usd = 0.1
output_per_mtok_usd = 10.0

[models.pricing.model-b]
input_per_mtok_usd = 2.0
cached_input_per_mtok_usd = 0.2
output_per_mtok_usd = 20.0
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def test_example_config_loads(tmp_path):
    """The file users are told to copy must actually be valid."""
    cfg = config_module.load(EXAMPLE_CONFIG)
    assert set(cfg.models_pricing) == set(cfg.models_allowlist)
    assert all(repo.check_cmd for repo in cfg.repos.values())


def test_repo_without_check_cmd_is_rejected(tmp_path):
    """A repo with no deterministic checks would put the review model back to
    doing a compiler's job, so omission is not an available option."""
    text = _BASE.format(build_cmd="claude").replace('check_cmd = "make check"\n', "")
    with pytest.raises(config_module.ConfigError, match="check_cmd"):
        config_module.load(_write(tmp_path, text))


@pytest.mark.parametrize("bad", ["max_diff_lines = 0", 'check_timeout_s = "soon"'])
def test_invalid_gates_values_are_rejected(tmp_path, bad):
    key = bad.split()[0]
    text = _BASE.format(build_cmd="claude")
    text = re.sub(rf"^{key} = .*$", bad, text, flags=re.MULTILINE)
    with pytest.raises(config_module.ConfigError, match=f"gates.{key}"):
        config_module.load(_write(tmp_path, text))


def test_codex_worker_without_pricing_is_rejected(tmp_path):
    path = _write(tmp_path, _BASE.format(build_cmd="codex"))
    with pytest.raises(config_module.ConfigError, match="models.pricing is missing"):
        config_module.load(path)


def test_codex_worker_needs_pricing_for_every_allowlisted_model_not_just_its_own(tmp_path):
    """A per-issue ```cairn override can point build at any allowlisted model, so
    a gap anywhere in the allowlist is a gap that can actually be hit."""
    partial = """
[models.pricing.model-a]
input_per_mtok_usd = 1.0
cached_input_per_mtok_usd = 0.1
output_per_mtok_usd = 10.0
"""
    path = _write(tmp_path, _BASE.format(build_cmd="codex") + partial)
    with pytest.raises(config_module.ConfigError, match="model-b"):
        config_module.load(path)


def test_codex_worker_with_full_pricing_loads(tmp_path):
    path = _write(tmp_path, _BASE.format(build_cmd="codex") + _PRICING)
    cfg = config_module.load(path)
    assert cfg.models_pricing["model-a"].output_per_mtok_usd == 10.0


def test_claude_only_config_needs_no_pricing(tmp_path):
    """claude -p reports its own total_cost_usd, so nothing needs a rate table."""
    cfg = config_module.load(_write(tmp_path, _BASE.format(build_cmd="claude")))
    assert cfg.models_pricing == {}


_THIRD_PARTY_BUILD_ENV = """
[workers.build.env]
ANTHROPIC_BASE_URL = "https://api.moonshot.ai/anthropic"
ANTHROPIC_AUTH_TOKEN = "sk-xxxx"
"""


def test_third_party_claude_worker_without_pricing_is_rejected(tmp_path):
    """A `claude` worker pointed at a third-party ANTHROPIC_BASE_URL cannot
    report its own cost either -- run.py's _self_reports_cost draws this same
    line -- so it needs the same load-time pricing check codex gets."""
    path = _write(tmp_path, _BASE.format(build_cmd="claude") + _THIRD_PARTY_BUILD_ENV)
    with pytest.raises(config_module.ConfigError, match="models.pricing is missing"):
        config_module.load(path)


def test_third_party_claude_worker_with_full_pricing_loads(tmp_path):
    path = _write(tmp_path, _BASE.format(build_cmd="claude") + _THIRD_PARTY_BUILD_ENV + _PRICING)
    cfg = config_module.load(path)
    assert cfg.models_pricing["model-a"].output_per_mtok_usd == 10.0


def test_malformed_pricing_entry_is_rejected(tmp_path):
    bad = """
[models.pricing.model-a]
input_per_mtok_usd = "cheap"
cached_input_per_mtok_usd = 0.1
output_per_mtok_usd = 10.0
"""
    path = _write(tmp_path, _BASE.format(build_cmd="claude") + bad)
    with pytest.raises(config_module.ConfigError, match="must be a number"):
        config_module.load(path)


def test_negative_price_is_rejected(tmp_path):
    bad = """
[models.pricing.model-a]
input_per_mtok_usd = -1.0
cached_input_per_mtok_usd = 0.1
output_per_mtok_usd = 10.0
"""
    path = _write(tmp_path, _BASE.format(build_cmd="claude") + bad)
    with pytest.raises(config_module.ConfigError, match="must not be negative"):
        config_module.load(path)


def test_unknown_key_inside_a_pricing_entry_is_rejected(tmp_path):
    bad = """
[models.pricing.model-a]
input_per_mtok_usd = 1.0
cached_input_per_mtok_usd = 0.1
output_per_mtok_usd = 10.0
discount = 0.5
"""
    path = _write(tmp_path, _BASE.format(build_cmd="claude") + bad)
    with pytest.raises(config_module.ConfigError, match="discount"):
        config_module.load(path)
