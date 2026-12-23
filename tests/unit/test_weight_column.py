"""``schema.weight_column``: per-interaction weights from recipe to model.

``recotem.training.pipeline`` is imported at module scope because it installs
the shims that make the later ``irspack`` imports safe.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import structlog.testing
from pydantic import ValidationError
from typer.testing import CliRunner

from recotem._recipe_hash import compute_recipe_hash
from recotem.cli import app
from recotem.datasource.base import DataSourceError
from recotem.datasource.csv import CSVConfig
from recotem.recipe.loader import load_recipe
from recotem.recipe.models import Recipe, SplitConfig
from recotem.training.errors import TrainingError
from recotem.training.pipeline import (
    _build_final_matrix,
    _cleanse,
    run_training,
)
from recotem.training.split import split_interactions

runner = CliRunner()


def _recipe_dict(
    tmp_path: Path,
    *,
    weight_column: str | None = "w",
    algorithms: list[str] | None = None,
    dedup: str = "keep_last",
) -> dict[str, Any]:
    schema: dict[str, Any] = {"user_column": "user_id", "item_column": "item_id"}
    if weight_column is not None:
        schema["weight_column"] = weight_column
    return {
        "name": "weighted",
        "source": {"type": "csv", "path": str(tmp_path / "data.csv")},
        "schema": schema,
        "cleansing": {"dedup": dedup},
        "training": {
            "algorithms": algorithms or ["TopPop"],
            "n_trials": 1,
            "cutoff": 3,
            "split": {"heldout_ratio": 0.5},
        },
        "output": {
            "path": str(tmp_path / "weighted.recotem"),
            "versioning": "always_overwrite",
        },
    }


def _recipe(tmp_path: Path, **kwargs: Any) -> Recipe:
    data = _recipe_dict(tmp_path, **kwargs)
    data["source"] = CSVConfig(**data["source"])
    return Recipe(**data)


def _write_yaml(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "recipe.yaml"
    path.write_text(json.dumps(data))  # JSON is valid YAML
    return path


def _frame(rows: list[tuple[str, str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["user_id", "item_id", "w"])


def _pair_values(X: Any, users: list[str], items: list[str]) -> dict:
    coo = X.tocoo()
    return {
        (str(users[r]), str(items[c])): float(v)
        for r, c, v in zip(coo.row, coo.col, coo.data, strict=True)
    }


# ---------------------------------------------------------------------------
# Recipe model, hash, JSON schema
# ---------------------------------------------------------------------------


def test_weight_column_is_optional(tmp_path: Path) -> None:
    assert _recipe(tmp_path, weight_column=None).schema_.weight_column is None
    assert _recipe(tmp_path).schema_.weight_column == "w"


@pytest.mark.parametrize("column", ["user_id", "item_id", "ts"])
def test_weight_column_must_not_reuse_another_schema_column(
    tmp_path: Path, column: str
) -> None:
    data = _recipe_dict(tmp_path, weight_column=column)
    data["schema"]["time_column"] = "ts"
    with pytest.raises(ValidationError, match="weight_column"):
        Recipe(**data)


def test_weight_column_rejected_when_no_algorithm_can_use_it(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="weight"):
        _recipe(tmp_path, algorithms=["BPRFM"])


def test_weight_column_allows_bprfm_beside_a_weight_aware_algorithm(
    tmp_path: Path,
) -> None:
    _recipe(tmp_path, algorithms=["BPRFM", "TopPop"])
    _recipe(tmp_path, weight_column=None, algorithms=["BPRFM"])


def test_recipe_hash_is_unchanged_without_weight_column(tmp_path: Path) -> None:
    """The expected digest was computed on the commit before this field existed."""
    path = tmp_path / "recipe.yaml"
    path.write_text(
        """\
name: hash_pin
source:
  type: csv
  path: /data/interactions.csv
schema:
  user_column: user_id
  item_column: item_id
  time_column: ts
  time_unit: s
training:
  algorithms: [IALS, TopPop]
output:
  path: /data/model.recotem
"""
    )
    assert compute_recipe_hash(load_recipe(path)) == (
        "2fc23453233407a9f6ced218e4d27c04e429a89414c8b9507ccfe1838b31d6e7"
    )


def test_recipe_hash_changes_with_weight_column(tmp_path: Path) -> None:
    hashes = {
        compute_recipe_hash(_recipe(tmp_path, weight_column=c))
        for c in (None, "w", "other")
    }
    assert len(hashes) == 3


def test_json_schema_includes_weight_column() -> None:
    result = runner.invoke(app, ["schema"])
    assert result.exit_code == 0
    schema = json.loads(result.stdout)
    assert "weight_column" in schema["$defs"]["SchemaConfig"]["properties"]


# ---------------------------------------------------------------------------
# Value validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [None, np.nan, "", "abc", np.inf, -np.inf, 0, -1.5],
    ids=["none", "nan", "empty", "text", "inf", "-inf", "zero", "negative"],
)
def test_invalid_weight_fails_the_train(tmp_path: Path, bad: Any) -> None:
    df = _frame([("u1", "i1", 1.0), ("u2", "i2", bad)])
    with pytest.raises(TrainingError, match="'w'") as err:
        _cleanse(df, _recipe(tmp_path))
    assert err.value.code == "weight_column_invalid"


@pytest.mark.parametrize(
    "values",
    [
        [True, True],
        pd.to_datetime(["2020-01-01", "2020-01-02"]),
        pd.to_timedelta([1, 2], unit="s"),
    ],
    ids=["bool", "datetime", "timedelta"],
)
def test_non_numeric_dtype_is_not_silently_converted(
    tmp_path: Path, values: Any
) -> None:
    df = pd.DataFrame({"user_id": ["u1", "u2"], "item_id": ["i1", "i2"], "w": values})
    with pytest.raises(TrainingError) as err:
        _cleanse(df, _recipe(tmp_path))
    assert err.value.code == "weight_column_invalid"


def test_numeric_text_and_decimal_weights_are_accepted(tmp_path: Path) -> None:
    df = _frame([("u1", "i1", "2.5"), ("u2", "i2", Decimal("3")), ("u3", "i3", 4)])
    out, _ = _cleanse(df, _recipe(tmp_path))
    assert out["w"].tolist() == [2.5, 3.0, 4.0]
    assert out["w"].dtype == np.float64


def test_weight_of_a_dropped_null_id_row_is_not_validated(tmp_path: Path) -> None:
    df = _frame([("u1", "i1", 1.0), (None, "i2", None)])
    out, drop_count = _cleanse(df, _recipe(tmp_path))
    assert len(out) == 1
    assert drop_count == 1


def test_bad_weight_fails_even_when_dedup_would_discard_the_row(
    tmp_path: Path,
) -> None:
    df = _frame([("u1", "i1", -1.0), ("u1", "i1", 1.0)])
    with pytest.raises(TrainingError):
        _cleanse(df, _recipe(tmp_path, dedup="keep_last"))


# ---------------------------------------------------------------------------
# Missing column: same answer as any other schema column
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["validate", "train"])
def test_missing_weight_column_exits_3(
    tmp_path: Path, command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RECOTEM_SIGNING_KEYS", "active:" + "aa" * 32)
    (tmp_path / "data.csv").write_text("user_id,item_id\nu1,i1\n")
    path = _write_yaml(tmp_path, _recipe_dict(tmp_path))

    result = runner.invoke(app, [command, str(path)])

    out = result.stdout + result.stderr
    assert result.exit_code == 3, out
    assert "'w' not found" in out, out


def test_missing_weight_column_from_a_source_without_column_check(
    tmp_path: Path,
) -> None:
    from recotem.training.pipeline import _assert_schema_columns_present

    df = pd.DataFrame({"user_id": ["u1"], "item_id": ["i1"]})
    with pytest.raises(DataSourceError, match="'w'"):
        _assert_schema_columns_present(df, _recipe(tmp_path))


# ---------------------------------------------------------------------------
# dedup policies and the final-refit matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "dedup,expected", [("keep_first", 2.0), ("keep_last", 5.0), ("none", 10.0)]
)
def test_dedup_policy_decides_the_weight(
    tmp_path: Path, dedup: str, expected: float
) -> None:
    df = _frame([("u1", "i1", 2), ("u1", "i1", 3), ("u1", "i1", 5), ("u2", "i2", 7)])
    out, _ = _cleanse(df, _recipe(tmp_path, dedup=dedup))
    X, users, items = _build_final_matrix(out, "user_id", "item_id", "w")
    assert _pair_values(X, users, items) == {("u1", "i1"): expected, ("u2", "i2"): 7.0}


# ---------------------------------------------------------------------------
# Search split
# ---------------------------------------------------------------------------


def _split_frame() -> pd.DataFrame:
    """Every pair has a distinct weight; some pairs repeat at a later time."""
    rows = []
    for u in range(20):
        for i in range(10):
            rows.append((f"u{u}", f"i{i}", float(100 * u + i + 1), i))
        # Repeats after every first occurrence, so they straddle a global cutoff.
        rows.append((f"u{u}", "i0", 0.5, 50))
    df = pd.DataFrame(rows, columns=["user_id", "item_id", "w", "ts"])
    df["ts"] = pd.to_datetime(df["ts"], unit="D", utc=True)
    return df.astype({"user_id": object, "item_id": object})


@pytest.mark.parametrize("scheme", ["random", "time_user", "time_global"])
def test_split_carries_weights_without_changing_the_holdout(scheme: str) -> None:
    df = _split_frame()
    config = SplitConfig(scheme=scheme, heldout_ratio=0.3, test_user_ratio=0.5)
    kwargs: dict[str, Any] = {
        "user_column": "user_id",
        "item_column": "item_id",
        "time_column": "ts",
        "split_config": config,
    }

    plain = split_interactions(df, **kwargs)
    weighted = split_interactions(df, weight_column="w", **kwargs)

    assert weighted.row_user_ids == plain.row_user_ids
    assert weighted.item_ids == plain.item_ids
    assert weighted.val_offset == plain.val_offset
    assert 0 < weighted.val_offset < len(weighted.row_user_ids)
    assert (weighted.X_val_test != plain.X_val_test).nnz == 0

    train_side = df
    if scheme == "time_global":
        # Held-out rows of validation users must not leak into the weights.
        cutoff = df["ts"].quantile(1.0 - config.heldout_ratio)
        val_users = weighted.row_user_ids[weighted.val_offset :]
        train_side = df[~((df["ts"] >= cutoff) & df["user_id"].isin(val_users))]
    totals = train_side.groupby(["user_id", "item_id"])["w"].sum().to_dict()

    got = _pair_values(weighted.X_train_full, weighted.row_user_ids, weighted.item_ids)
    pattern = _pair_values(plain.X_train_full, plain.row_user_ids, plain.item_ids)
    assert got.keys() == pattern.keys()
    assert got == {pair: totals[pair] for pair in pattern}


@pytest.mark.parametrize("scheme", ["random", "time_user"])
def test_search_and_refit_see_the_same_weights(scheme: str) -> None:
    df = _split_frame()
    split = split_interactions(
        df,
        user_column="user_id",
        item_column="item_id",
        time_column="ts",
        split_config=SplitConfig(scheme=scheme, heldout_ratio=0.3),
        weight_column="w",
    )
    X, users, items = _build_final_matrix(df, "user_id", "item_id", "w")
    final = _pair_values(X, list(users), list(items))
    search = _pair_values(split.X_train_full, split.row_user_ids, split.item_ids)
    assert search == {pair: final[pair] for pair in search}


# ---------------------------------------------------------------------------
# Whole pipeline
# ---------------------------------------------------------------------------


def _write_popularity_csv(tmp_path: Path) -> None:
    """``many`` is bought by every user once; ``heavy`` by one in four, a lot."""
    rows = ["user_id,item_id,w"]
    for u in range(40):
        rows.append(f"u{u},many,1")
        rows.append(f"u{u},filler{u % 5},1")
        rows.append(f"u{u},other{u % 3},1")
        if u % 4 == 0:
            rows.append(f"u{u},heavy,50")
    (tmp_path / "data.csv").write_text("\n".join(rows) + "\n")


def _train(recipe: Recipe) -> tuple[Any, dict]:
    captured: dict[str, Any] = {}

    def write(payload: Any, header: dict, key_ring: Any, path: str, **_: Any) -> str:
        captured["model"] = payload
        captured["header"] = header
        return path

    run_training(recipe, write_artifact_fn=write, dev_allow_unsigned=True, quiet=True)
    return captured["model"], captured["header"]


def test_weights_change_what_is_recommended(tmp_path: Path) -> None:
    _write_popularity_csv(tmp_path)

    plain, _ = _train(_recipe(tmp_path, weight_column=None))
    weighted, _ = _train(_recipe(tmp_path))

    # u1 never bought ``heavy``; neither ``many`` nor ``heavy`` is new to the
    # catalogue, only their relative order for a user who has seen neither.
    profile = ["filler0"]
    plain_rank = [i for i, _ in plain.get_recommendation_for_new_user(profile)]
    weighted_rank = [i for i, _ in weighted.get_recommendation_for_new_user(profile)]
    assert plain_rank.index("many") < plain_rank.index("heavy")
    assert weighted_rank.index("heavy") < weighted_rank.index("many")


@pytest.mark.parametrize("algorithm", ["IALS", "BPRFM"])
def test_search_and_final_model_receive_the_weighted_matrix(
    tmp_path: Path, algorithm: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if algorithm == "BPRFM":
        pytest.importorskip("lightfm")
    from recotem.training import pipeline

    _write_popularity_csv(tmp_path)
    seen: dict[str, Any] = {}
    real_search = pipeline.run_search

    def spy(**kwargs: Any) -> Any:
        seen["X"] = kwargs["X_tv_train"]
        return real_search(**kwargs)

    monkeypatch.setattr(pipeline, "run_search", spy)

    with structlog.testing.capture_logs() as logs:
        model, _ = _train(_recipe(tmp_path, algorithms=[algorithm, "TopPop"]))

    assert seen["X"].data.max() == 50
    assert model.recommender.X_train_all.data.max() == 50
    ignored = [e for e in logs if e["event"] == "weight_column_ignored_by_algorithm"]
    if algorithm == "BPRFM":
        assert ignored[0]["algorithms"] == ["BPRFMRecommender"]
        assert ignored[0]["log_level"] == "warning"
    else:
        assert ignored == []


def test_feature_aware_ials_trains_with_weights(tmp_path: Path) -> None:
    rows = ["user_id,item_id,w"]
    for u in range(60):
        cluster = u % 6
        for k in range(12):
            rows.append(f"u{u},i{(cluster * 6 + k) % 40},{1 + k % 5}")
    (tmp_path / "data.csv").write_text("\n".join(rows) + "\n")
    (tmp_path / "items.csv").write_text(
        "item_id,genre\n" + "".join(f"i{i},g{i % 4}\n" for i in range(40))
    )
    data = _recipe_dict(tmp_path, algorithms=["IALS"])
    data["features"] = {
        "item": {
            "source": {"type": "csv", "path": str(tmp_path / "items.csv")},
            "id_column": "item_id",
            "columns": [{"name": "genre", "encoding": "categorical"}],
        }
    }

    model, header = _train(load_recipe(_write_yaml(tmp_path, data)))

    assert header["features"]["active"] is True
    assert model.recommender.X_train_all.data.max() == 5
    assert model.get_recommendation_for_new_user(["i1"], cutoff=3)


@pytest.mark.parametrize("algorithms", [["DenseSLIM"], ["TopPop", "DenseSLIM"]])
def test_weight_column_rejected_with_dense_slim(
    tmp_path: Path, algorithms: list[str]
) -> None:
    """scipy segfaults inverting an ill-conditioned matrix, which weights produce.

    A crash cannot be caught or logged, so the combination is refused up front.
    """
    with pytest.raises(ValidationError, match="DenseSLIM"):
        _recipe(tmp_path, algorithms=algorithms)


def test_dense_slim_without_weights_is_still_accepted(tmp_path: Path) -> None:
    _recipe(tmp_path, weight_column=None, algorithms=["DenseSLIM"])
