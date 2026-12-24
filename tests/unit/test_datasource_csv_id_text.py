"""CSV id columns are identifiers: they are read as the text in the file.

Without this pandas parses ``00001`` as the integer 1, so the model knows ``"1"``,
a request for ``"00001"`` is 404 and the item metadata (loaded as text) never
matches.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from recotem.datasource.base import FetchContext
from recotem.datasource.csv import CSVConfig, CSVSource


def _fetch(tmp_path: Path, body: str, extra: dict[str, str], **config):
    path = tmp_path / "i.csv"
    path.write_text(body, encoding="utf-8")
    ctx = FetchContext(recipe_name="t", run_id="r", extra=extra)
    return CSVSource(CSVConfig(path=str(path), **config)).fetch(ctx)


IDS = {"user_column": "user_id", "item_column": "item_id"}


@pytest.mark.parametrize("pin", [False, True])
def test_interaction_ids_keep_their_leading_zeros(tmp_path: Path, pin: bool) -> None:
    body = "user_id,item_id,n\n00001,000005,3\n"
    config = {}
    if pin:
        import hashlib

        config["sha256"] = hashlib.sha256(body.encode()).hexdigest()

    df = _fetch(tmp_path, body, IDS, **config)

    assert df.loc[0, "user_id"] == "00001"
    assert df.loc[0, "item_id"] == "000005"
    assert df["n"].dtype.kind == "i"  # other columns are still inferred


def test_feature_table_id_column_keeps_its_leading_zeros(tmp_path: Path) -> None:
    df = _fetch(tmp_path, "sku,price\n007,10\n", {"id_column": "sku"})

    assert df.loc[0, "sku"] == "007"
    assert df["price"].dtype.kind == "i"


def test_an_explicit_dtype_for_an_id_column_still_wins(tmp_path: Path) -> None:
    df = _fetch(tmp_path, "user_id,item_id\n00001,2\n", IDS, dtype={"user_id": "int64"})

    assert df.loc[0, "user_id"] == 1


def test_padding_around_a_numeric_id_is_still_ignored(tmp_path: Path) -> None:
    """Integer parsing used to strip it; reading as text must not start keeping it."""
    df = _fetch(tmp_path, "user_id,item_id\n 1,2 \n abc ,3\n", IDS)

    assert list(df["user_id"]) == ["1", " abc "]
    assert list(df["item_id"]) == ["2", "3"]


def test_an_empty_id_cell_is_still_a_null(tmp_path: Path) -> None:
    df = _fetch(tmp_path, "user_id,item_id\n,2\n1,3\n", IDS)

    assert df["user_id"].isna().tolist() == [True, False]
