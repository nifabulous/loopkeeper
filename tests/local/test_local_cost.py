"""Explicit opt-in pricing for model usage telemetry."""

from __future__ import annotations

import json

import pytest

from loopkeeper.local.credentials import resolve_local_settings
from loopkeeper.cli import main
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import list_runs
from loopkeeper.transport import ModelResponse


def test_local_settings_resolves_explicit_microdollar_pricing(repo, isolated_env, tmp_path):
    config = isolated_env / ".config" / "loopkeeper"
    config.mkdir(parents=True)
    (config / "local.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "input_cost_per_million_usd_micros": 1_500_000,
                "output_cost_per_million_usd_micros": 6_000_000,
            }
        ),
        encoding="utf-8",
    )
    local = resolve_local_settings({}, {}, config / "local.json", repo)
    assert local.pricing.input_micros_per_million == 1_500_000
    assert local.pricing.output_micros_per_million == 6_000_000


@pytest.mark.parametrize("value", [True, 1.5])
def test_pricing_rejects_noninteger_config_values(value):
    from loopkeeper.local.credentials import _resolve_pricing
    from loopkeeper.errors import ConfigError

    with pytest.raises(ConfigError, match="non-negative integer"):
        _resolve_pricing(
            {"input_cost_per_million_usd_micros": value, "output_cost_per_million_usd_micros": 1},
            {},
        )


def test_pricing_maxima_fit_the_persisted_cost_bound():
    from loopkeeper.local.credentials import Pricing

    pricing = Pricing(1_000_000_000_000, 1_000_000_000_000)
    usage = {"input_tokens": 1_000_000_000, "output_tokens": 1_000_000_000, "total_tokens": 2_000_000_000}
    assert pricing.estimate(usage) == 2_000_000_000_000_000


def test_local_review_records_opt_in_cost_estimate(repo, model_env, fake_model, isolated_env, tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    config = isolated_env / ".config" / "loopkeeper"
    config.mkdir(parents=True)
    (config / "local.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "input_cost_per_million_usd_micros": 1_500_000,
                "output_cost_per_million_usd_micros": 6_000_000,
            }
        ),
        encoding="utf-8",
    )
    fake_model.text = 'No issues.\n\n<!-- loopkeeper-verdict: {"schema":2,"verdict":"CLEAN","findings":[]} -->'

    monkeypatch.setattr(
        "loopkeeper.transport.request_model",
        lambda request, config, opener=None: ModelResponse(
            fake_model.text, b"raw", False, "cost-test", {"input_tokens": 12, "output_tokens": 7, "total_tokens": 19}
        ),
    )
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 0
    run = list_runs(state, resolve_repo(repo).repo_id)[0]
    assert run["cost_usd_micros"] == 60
