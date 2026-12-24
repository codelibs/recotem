"""IDs from a column pandas widened to float must still read as integers.

One null in an int64 column makes pandas load it as float64, so a plain
``astype(str)`` turns every id into ``"1.0"``: training succeeds and every
known user is then unknown at serving time.
"""

from __future__ import annotations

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
        (pd.Series([1.0, 2.0]), ["1.0", "2.0"]),
        (pd.Series([1.0, None]), ["1", None]),
        (pd.Series([1.0, 2, None], dtype=object), ["1", "2", None]),
        (pd.Series([1.5, 2.0, None]), ["1.5", "2.0", None]),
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
        ids_to_str(pd.Series([1.0, 2.0], name="item_id"))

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
