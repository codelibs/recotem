"""Spelling of NUMERIC / BIGNUMERIC / FLOAT64 ids from the BigQuery source.

The rows go through the real ``google-cloud-bigquery`` ``RowIterator``, once over
its REST path and once over its Storage Read API path, so the dtypes are the ones
the library produces.  Only the transport underneath is faked.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pyarrow as pa
import pytest
import structlog.testing
from google.cloud import bigquery
from google.cloud.bigquery.table import RowIterator

from recotem.datasource.base import FetchContext
from recotem.datasource.bigquery import BigQueryConfig, BigQuerySource

_ARROW_TYPES = {
    "NUMERIC": pa.decimal128(38, 9),
    "BIGNUMERIC": pa.decimal256(76, 38),
    "FLOAT64": pa.float64(),
    "INT64": pa.int64(),
    "STRING": pa.string(),
}

_TRANSPORTS = ["rest", "storage"]


def _rest_rows(columns: dict[str, tuple[str, list]]) -> RowIterator:
    """A ``RowIterator`` that pages the columns out of a fake ``tabledata.list``."""
    values = [values for _type, values in columns.values()]
    rows = [
        {"f": [{"v": None if v is None else str(v)} for v in row]}
        for row in zip(*values, strict=True)
    ]

    def api_request(**_kwargs):
        return {"rows": rows, "totalRows": str(len(rows))}

    schema = [bigquery.SchemaField(name, t) for name, (t, _) in columns.items()]
    return RowIterator(MagicMock(), api_request, "/rows", schema)


def _storage_rows(
    columns: dict[str, tuple[str, list]], arrow_types: dict | None = None
) -> RowIterator:
    """A ``RowIterator`` that reads one Arrow batch from a fake read session."""
    types = {name: _ARROW_TYPES[t] for name, (t, _) in columns.items()}
    types.update(arrow_types or {})
    arrays = []
    for name, (bq_type, values) in columns.items():
        if pa.types.is_decimal(types[name]):
            values = [None if v is None else Decimal(str(v)) for v in values]
        elif bq_type == "FLOAT64":
            values = [None if v is None else float(v) for v in values]
        arrays.append(pa.array(values, type=types[name]))
    batch = pa.RecordBatch.from_arrays(arrays, names=list(columns))

    storage = MagicMock()
    storage.create_read_session.return_value = SimpleNamespace(
        name="session", streams=[SimpleNamespace(name="stream")]
    )
    storage.read_rows.return_value.rows.return_value = SimpleNamespace(
        pages=[SimpleNamespace(to_arrow=lambda: batch)]
    )
    client = MagicMock()
    client._ensure_bqstorage_client.return_value = storage
    schema = [bigquery.SchemaField(name, t) for name, (t, _) in columns.items()]
    return RowIterator(
        client,
        MagicMock(side_effect=AssertionError("REST used on the Storage path")),
        "/rows",
        schema,
        table=bigquery.TableReference.from_string("p.d.t"),
    )


@pytest.fixture
def fetch(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("RECOTEM_BQ_REQUIRE_STORAGE_API", raising=False)

    def _fetch(rows: RowIterator, **extra: str) -> pd.DataFrame:
        client = MagicMock()
        client.query.return_value.result.return_value = rows
        monkeypatch.setattr(bigquery, "Client", lambda **_kw: client)
        source = BigQuerySource(BigQueryConfig(query="SELECT 1"))
        return source.fetch(FetchContext("bq_ids", "run", extra=extra))

    return _fetch


def _rows(transport: str, columns: dict[str, tuple[str, list]]) -> RowIterator:
    return (_rest_rows if transport == "rest" else _storage_rows)(columns)


def _ids(series: pd.Series) -> list[str | None]:
    return [None if pd.isna(v) else v for v in series]


_INTERACTION = {"user_column": "user_id", "item_column": "item_id"}


@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("bq_type", ["NUMERIC", "BIGNUMERIC", "FLOAT64"])
def test_integral_ids_are_spelled_as_integers(fetch, transport, bq_type) -> None:
    values = [507, 533, 0, -7, None]
    rows = _rows(
        transport, {"user_id": (bq_type, values), "item_id": (bq_type, values)}
    )

    df = fetch(rows, **_INTERACTION)

    expected = ["507", "533", "0", "-7", None]
    assert _ids(df["user_id"]) == expected
    assert _ids(df["item_id"]) == expected


@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("bq_type", ["NUMERIC", "BIGNUMERIC", "FLOAT64"])
def test_non_integral_ids_keep_their_fraction(fetch, transport, bq_type) -> None:
    rows = _rows(transport, {"item_id": (bq_type, ["1.5", "507", "-0.25"])})

    df = fetch(rows, item_column="item_id")

    assert _ids(df["item_id"]) == ["1.5", "507", "-0.25"]


def test_parametrized_numeric_is_spelled_like_the_unparametrized_one(fetch) -> None:
    """The Storage Read API sends NUMERIC(10, 2) with its own scale."""
    rows = _storage_rows(
        {"item_id": ("NUMERIC", ["507", "1.5"])},
        arrow_types={"item_id": pa.decimal128(10, 2)},
    )

    df = fetch(rows, item_column="item_id")

    assert _ids(df["item_id"]) == ["507", "1.5"]


@pytest.mark.parametrize("transport", _TRANSPORTS)
def test_large_decimal_ids_are_not_rounded(fetch, transport) -> None:
    big = "12345678901234567890123456789012345"
    rows = _rows(transport, {"item_id": ("BIGNUMERIC", [big])})

    df = fetch(rows, item_column="item_id")

    assert _ids(df["item_id"]) == [big]


@pytest.mark.parametrize("transport", _TRANSPORTS)
def test_floats_too_large_to_be_exact_are_left_and_reported(fetch, transport) -> None:
    rows = _rows(transport, {"item_id": ("FLOAT64", [float(2**53), 507.0])})

    with structlog.testing.capture_logs() as logs:
        df = fetch(rows, item_column="item_id")

    assert _ids(df["item_id"]) == ["9007199254740992.0", "507"]
    assert [e["column"] for e in logs if e["event"] == "id_column_precision_lost"] == [
        "item_id"
    ]


@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("bq_type", ["NUMERIC", "FLOAT64"])
def test_feature_table_id_column_is_respelled(fetch, transport, bq_type) -> None:
    rows = _rows(
        transport,
        {"sku": (bq_type, [507, 533]), "price": ("FLOAT64", [10.0, 2.5])},
    )

    df = fetch(rows, id_column="sku")

    assert _ids(df["sku"]) == ["507", "533"]
    assert df["price"].tolist() == [10.0, 2.5]


@pytest.mark.parametrize("transport", _TRANSPORTS)
def test_columns_that_are_not_ids_are_left_alone(fetch, transport) -> None:
    rows = _rows(
        transport,
        {
            "user_id": ("STRING", ["007", None]),
            "item_id": ("INT64", [507, 533]),
            "weight": ("NUMERIC", [2, 3]),
            "score": ("FLOAT64", [1.0, 2.0]),
        },
    )

    df = fetch(rows, **_INTERACTION, weight_column="weight")

    assert _ids(df["user_id"]) == ["007", None]
    assert df["item_id"].tolist() == [507, 533]
    assert df["weight"].tolist() == [Decimal("2"), Decimal("3")]
    assert df["score"].dtype == "float64"
    assert df["score"].tolist() == [1.0, 2.0]
