"""``recotem validate`` reports what each BigQuery dry run says it would read."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from google.cloud import bigquery
from typer.testing import CliRunner

from recotem.cli import app

runner = CliRunner()


@pytest.fixture
def dry_run(monkeypatch: pytest.MonkeyPatch):
    """Fake the client; return it, answering each query with its estimate."""
    monkeypatch.delenv("RECOTEM_BQ_REQUIRE_STORAGE_API", raising=False)

    def _install(estimates: dict[str, int | None]) -> MagicMock:
        client = MagicMock()
        client.query.side_effect = lambda query, **_kw: SimpleNamespace(
            total_bytes_processed=estimates[query]
        )
        monkeypatch.setattr(bigquery, "Client", lambda **_kw: client)
        return client

    return _install


def _recipe(tmp_path: Path, source_extra: str = "", features: str = "") -> Path:
    path = tmp_path / "recipe.yaml"
    path.write_text(
        f"""\
name: estimate
source:
  type: bigquery
  query: SELECT interactions
{source_extra}schema:
  user_column: user_id
  item_column: item_id
{features}training:
  algorithms: [IALS]
output:
  path: {tmp_path / "out.recotem"}
"""
    )
    return path


def _validate(recipe: Path):
    result = runner.invoke(app, ["validate", str(recipe)])
    assert result.exit_code == 0, result.output
    assert "Validation passed." in result.stdout
    return result.stdout


@pytest.mark.parametrize(
    ("estimate", "shown"),
    [
        (0, "0 bytes"),
        (1023, "1023 bytes"),
        (1536, "1.5 KiB (1536 bytes)"),
        (13_207_024_435, "12.3 GiB (13207024435 bytes)"),
        (3 * 1024**5, "3072.0 TiB (3377699720527872 bytes)"),
    ],
)
def test_validate_shows_the_estimate(tmp_path, dry_run, estimate, shown) -> None:
    dry_run({"SELECT interactions": estimate})

    out = _validate(_recipe(tmp_path))

    assert f"Estimated bytes processed: {shown} [source]\n" in out
    assert "WARNING" not in out


@pytest.mark.parametrize(("estimate", "warned"), [(1000, False), (1001, True)])
def test_validate_warns_when_the_estimate_is_over_the_limit(
    tmp_path, dry_run, estimate, warned
) -> None:
    client = dry_run({"SELECT interactions": estimate})

    out = _validate(_recipe(tmp_path, "  maximum_bytes_billed: 1000\n"))

    warning = (
        "WARNING: the estimate is over source.maximum_bytes_billed "
        "(1000 bytes); BigQuery is likely to refuse this query during "
        "`recotem train` [source]\n"
    )
    assert (warning in out) is warned
    # The comparison is ours: the dry run itself carries no limit.
    job_config = client.query.call_args.kwargs["job_config"]
    assert job_config.dry_run is True
    assert job_config.maximum_bytes_billed is None


def test_validate_reports_each_feature_source_against_its_own_limit(
    tmp_path, dry_run
) -> None:
    dry_run(
        {"SELECT interactions": 100, "SELECT items": 5000, "SELECT users": 200},
    )
    features = """\
features:
  item:
    source:
      type: bigquery
      query: SELECT items
      maximum_bytes_billed: 2048
    id_column: item_id
    columns:
      - {name: genre, encoding: categorical}
  user:
    source:
      type: bigquery
      query: SELECT users
    id_column: user_id
    columns:
      - {name: plan, encoding: categorical}
"""

    out = _validate(_recipe(tmp_path, features=features))

    assert "Estimated bytes processed: 100 bytes [source]" in out
    assert (
        "Estimated bytes processed: 4.9 KiB (5000 bytes) [features.item.source]" in out
    )
    assert "Estimated bytes processed: 200 bytes [features.user.source]" in out
    assert out.count("WARNING") == 1
    assert (
        "over features.item.source.maximum_bytes_billed (2.0 KiB (2048 bytes))" in out
    )


def test_validate_says_so_when_no_estimate_comes_back(tmp_path, dry_run) -> None:
    dry_run({"SELECT interactions": None})

    out = _validate(_recipe(tmp_path, "  maximum_bytes_billed: 1000\n"))

    assert "Estimated bytes processed: not reported by BigQuery [source]" in out
    assert "WARNING" not in out


def test_a_failing_probe_report_is_a_datasource_error(
    tmp_path, dry_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source's report hook fails like its probe: exit 3, not an unmapped 1."""
    from recotem.datasource.bigquery import BigQuerySource

    def _boom(self, where: str) -> list[str]:
        raise RuntimeError("report failed")

    monkeypatch.setattr(BigQuerySource, "probe_report", _boom)
    dry_run({"SELECT interactions": 1})

    result = runner.invoke(app, ["validate", str(_recipe(tmp_path))])

    assert result.exit_code == 3, result.output
