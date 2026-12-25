"""Numeric ids are spelled like integers, whatever source they come from.

A float or decimal id column (a null widening int64, a SQL or BigQuery NUMERIC)
would otherwise be stored as ``"1.0"`` or ``"507.000000000"``: training succeeds
and no id a client sends matches.  Interactions, feature tables and item
metadata share one function so that they keep matching each other.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import structlog.testing

from recotem._ids import ids_to_str
from recotem.metadata.loader import load_item_metadata
from recotem.recipe.models import FeatureSideConfig
from recotem.training.features import _fetch_side
from recotem.training.pipeline import _cleanse


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (pd.Series([1.0, 2.0]), ["1", "2"]),
        (pd.Series([-7.0, -0.0]), ["-7", "0"]),
        (pd.Series([Decimal("507.000000000"), None]), ["507", None]),
        (pd.Series([Decimal("1.500000000"), Decimal("100")]), ["1.5", "100"]),
        (
            pd.Series([Decimal("1234567890123456789012345678901.000000000")]),
            ["1234567890123456789012345678901"],
        ),
        (pd.Series([1.0, None]), ["1", None]),
        (pd.Series([1.0, 2, None], dtype=object), ["1", "2", None]),
        (pd.Series([1.5, 2.0, None]), ["1.5", "2", None]),
        (pd.Series([1, 2]), ["1", "2"]),
        (pd.Series(["1.0", "007"]), ["1.0", "007"]),
        (pd.Series([], dtype="float64"), []),
    ],
)
def test_ids_to_str(values: pd.Series, expected: list[str]) -> None:
    result = ids_to_str(values).tolist()

    # pandas 3 keeps a missing value missing through ``astype(str)``.
    assert [v if isinstance(v, str) else None for v in result] == expected


def test_a_rewrite_is_logged_and_an_untouched_column_is_not() -> None:
    with structlog.testing.capture_logs() as logs:
        ids_to_str(pd.Series([1.0, None], name="user_id"))
        ids_to_str(pd.Series([1.5, 2.5], name="item_id"))
        ids_to_str(pd.Series([1, 2], name="int_id"))
        ids_to_str(pd.Series(["1.0"], name="text_id"))

    assert [(e["event"], e["column"]) for e in logs] == [
        ("id_column_rewritten_as_integers", "user_id")
    ]


def test_cleanse_keeps_integer_ids_when_a_null_row_is_dropped() -> None:
    df = pd.DataFrame({"user_id": [1, 2, None], "item_id": [10, None, 30]})
    recipe = SimpleNamespace(
        cleansing=SimpleNamespace(
            drop_null_ids=True,
            dedup="keep_last",
            min_rows=None,
            min_users=None,
            min_items=None,
        ),
        schema_=SimpleNamespace(
            user_column="user_id",
            item_column="item_id",
            time_column=None,
            weight_column=None,
        ),
    )

    cleansed, _dropped = _cleanse(df, recipe)

    assert cleansed["user_id"].tolist() == ["1"]
    assert cleansed["item_id"].tolist() == ["10"]


def test_parquet_item_metadata_with_a_null_id_keys_on_integers(
    tmp_path: Path,
) -> None:
    path = tmp_path / "items.parquet"
    pd.DataFrame({"item_id": [10, None], "title": ["a", "b"]}).to_parquet(path)
    config = SimpleNamespace(
        type="parquet", path=str(path), item_id_column="item_id", sha256=None
    )

    df = load_item_metadata(config, ["title"])

    assert df.index.tolist() == ["10"]


def test_feature_table_with_a_null_id_keys_on_integers(tmp_path: Path) -> None:
    path = tmp_path / "features.parquet"
    pd.DataFrame({"item_id": [10, 20, None], "genre": ["a", "b", "c"]}).to_parquet(path)
    side = FeatureSideConfig.model_validate(
        {
            "source": {"type": "parquet", "path": str(path)},
            "id_column": "item_id",
            "columns": [{"name": "genre", "encoding": "categorical"}],
        }
    )

    _state, frame = _fetch_side(side, which="item", recipe_name="r", run_id="t")

    assert frame.index.tolist() == ["10", "20"]


def test_floats_too_large_to_be_exact_are_left_and_reported() -> None:
    """Per value, so one id's spelling never depends on the other rows."""
    with structlog.testing.capture_logs() as logs:
        result = ids_to_str(pd.Series([float(2**53), 507.0], name="item_id"))

    assert result.tolist() == ["9007199254740992.0", "507"]
    assert [e["event"] for e in logs] == [
        "id_column_precision_lost",
        "id_column_rewritten_as_integers",
    ]


@pytest.mark.parametrize(
    "values",
    [[10.0, 20.0], [Decimal("10.000000000"), Decimal("20.000000000")]],
    ids=["float", "decimal"],
)
def test_parquet_side_tables_key_on_integers(tmp_path: Path, values: list) -> None:
    path = tmp_path / "side.parquet"
    pd.DataFrame({"item_id": values, "genre": ["a", "b"]}).to_parquet(path)
    config = SimpleNamespace(
        type="parquet", path=str(path), item_id_column="item_id", sha256=None
    )
    side = FeatureSideConfig.model_validate(
        {
            "source": {"type": "parquet", "path": str(path)},
            "id_column": "item_id",
            "columns": [{"name": "genre", "encoding": "categorical"}],
        }
    )

    metadata = load_item_metadata(config, ["genre"])
    _state, frame = _fetch_side(side, which="item", recipe_name="r", run_id="t")

    assert metadata.index.tolist() == ["10", "20"]
    assert frame.index.tolist() == ["10", "20"]
