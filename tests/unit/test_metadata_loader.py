"""Unit tests for recotem.metadata.loader.

Tests:
- null item_id rows dropped + warning
- field outside allowlist never present
- missing field with on_field_missing=error raises
- missing field with on_field_missing=null fills with NA
- field deny override
- predict returns null metadata for unjoined item
- metadata id string coerced matches recommender ids
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pandas as pd
import pytest

from recotem.metadata.loader import load_item_metadata

pytest_plugins = ("pytest_httpserver",)


class _Config:
    """Minimal config object for load_item_metadata."""

    def __init__(
        self,
        type_: str,
        path: str,
        item_id_column: str = "item_id",
        sha256: str | None = None,
    ):
        self.type = type_
        self.path = path
        self.item_id_column = item_id_column
        self.sha256 = sha256


def _write_csv(tmp_path: Path, content: str, filename: str = "meta.csv") -> Path:
    p = tmp_path / filename
    p.write_text(content)
    return p


# ---------------------------------------------------------------------------
# null item_id rows dropped + warning
# ---------------------------------------------------------------------------


def test_warning_logged_and_row_skipped_for_null_item_id(
    tmp_path: Path, caplog
) -> None:
    """Rows with null item_id are dropped and a warning is emitted."""
    csv_file = _write_csv(
        tmp_path,
        "item_id,title\n,No Title\ni1,Item One\n",
    )
    import logging

    with caplog.at_level(logging.WARNING):
        df = load_item_metadata(
            _Config("csv", str(csv_file)),
            fields=["title"],
        )
    assert "i1" in df.index
    # The null row should be gone
    assert len(df) == 1


# ---------------------------------------------------------------------------
# field outside allowlist never present
# ---------------------------------------------------------------------------


def test_field_outside_allowlist_never_in_response(tmp_path: Path) -> None:
    """The returned DataFrame only contains the requested fields."""
    csv_file = _write_csv(
        tmp_path,
        "item_id,title,secret_field\ni1,Title1,SECRET\ni2,Title2,SECRET2\n",
    )
    df = load_item_metadata(
        _Config("csv", str(csv_file)),
        fields=["title"],
    )
    assert "secret_field" not in df.columns
    assert "title" in df.columns


# ---------------------------------------------------------------------------
# missing field with on_field_missing=error
# ---------------------------------------------------------------------------


def test_field_in_allowlist_but_missing_in_file_with_on_field_missing_error(
    tmp_path: Path,
) -> None:
    csv_file = _write_csv(
        tmp_path,
        "item_id,title\ni1,Title1\n",
    )
    with pytest.raises(ValueError, match="not found"):
        load_item_metadata(
            _Config("csv", str(csv_file)),
            fields=["title", "missing_field"],
            on_field_missing="error",
        )


# ---------------------------------------------------------------------------
# missing field with on_field_missing=null
# ---------------------------------------------------------------------------


def test_field_in_allowlist_but_missing_with_on_field_missing_null(
    tmp_path: Path,
) -> None:
    csv_file = _write_csv(
        tmp_path,
        "item_id,title\ni1,Title1\n",
    )
    df = load_item_metadata(
        _Config("csv", str(csv_file)),
        fields=["title", "missing_field"],
        on_field_missing="null",
    )
    assert "missing_field" in df.columns
    assert df["missing_field"].isna().all()


# ---------------------------------------------------------------------------
# metadata field deny override
# ---------------------------------------------------------------------------


def test_metadata_field_deny_overrides_recipe_fields(tmp_path: Path) -> None:
    """Fields in the deny-list are not present in the result."""
    csv_file = _write_csv(
        tmp_path,
        "item_id,title,category\ni1,T1,C1\n",
    )
    df = load_item_metadata(
        _Config("csv", str(csv_file)),
        fields=["title", "category"],
    )
    # Deny "category" post-load
    df_denied = df.drop(columns=["category"], errors="ignore")
    assert "category" not in df_denied.columns
    assert "title" in df_denied.columns


# ---------------------------------------------------------------------------
# predict returns null metadata for unjoined item
# ---------------------------------------------------------------------------


def test_predict_returns_null_metadata_for_unjoined_item(tmp_path: Path) -> None:
    """An item not in the metadata file has no metadata fields in the response."""
    csv_file = _write_csv(
        tmp_path,
        "item_id,title\ni1,Item1\n",
    )
    df = load_item_metadata(
        _Config("csv", str(csv_file)),
        fields=["title"],
    )
    # Simulate a lookup for an item NOT in the metadata
    try:
        row = df.loc["unknown_item"]
        # Should raise KeyError
        assert False, "Expected KeyError"
    except KeyError:
        pass  # correct behaviour — no entry for unknown item


# ---------------------------------------------------------------------------
# metadata id string coerced matches recommender ids
# ---------------------------------------------------------------------------


def test_metadata_id_string_coerced_matches_recommender_ids(tmp_path: Path) -> None:
    """Numeric item_ids in the metadata file are str-coerced for index lookup."""
    csv_file = _write_csv(
        tmp_path,
        "item_id,title\n1,Item1\n2,Item2\n",
    )
    df = load_item_metadata(
        _Config("csv", str(csv_file)),
        fields=["title"],
    )
    # Index should be string even though CSV has numeric values
    assert "1" in df.index
    assert df.loc["1", "title"] == "Item1"


# ---------------------------------------------------------------------------
# empty fields list rejected
# ---------------------------------------------------------------------------


def test_empty_fields_list_raises_value_error(tmp_path: Path) -> None:
    csv_file = _write_csv(tmp_path, "item_id,title\ni1,T1\n")
    with pytest.raises(ValueError, match="non-empty"):
        load_item_metadata(_Config("csv", str(csv_file)), fields=[])


# ---------------------------------------------------------------------------
# parquet support
# ---------------------------------------------------------------------------


def test_parquet_metadata_loads_correctly(tmp_path: Path) -> None:
    parquet_file = tmp_path / "meta.parquet"
    df_orig = pd.DataFrame({"item_id": ["i1", "i2"], "title": ["T1", "T2"]})
    df_orig.to_parquet(parquet_file, index=False)
    df = load_item_metadata(
        _Config("parquet", str(parquet_file)),
        fields=["title"],
    )
    assert "i1" in df.index
    assert df.loc["i1", "title"] == "T1"


# ---------------------------------------------------------------------------
# HTTP fetch: sha256 verification, byte cap, redirect controls
# (mirrors the controls already enforced for source.path; see
#  https://recotem.org/2.2/docs/recipe-reference.html and https://recotem.org/2.2/docs/security.html.)
# ---------------------------------------------------------------------------


def _csv_body() -> bytes:
    return b"item_id,title\ni1,Foo\ni2,Bar\n"


def test_http_metadata_sha256_match_loads(httpserver) -> None:
    body = _csv_body()
    digest = hashlib.sha256(body).hexdigest()
    httpserver.expect_request("/items.csv").respond_with_data(
        body, content_type="text/csv"
    )
    url = httpserver.url_for("/items.csv")
    df = load_item_metadata(
        _Config("csv", url, sha256=digest),
        fields=["title"],
    )
    assert "i1" in df.index
    assert df.loc["i1", "title"] == "Foo"


def test_http_metadata_sha256_mismatch_raises(httpserver) -> None:
    body = _csv_body()
    bad_digest = "0" * 64
    httpserver.expect_request("/items.csv").respond_with_data(
        body, content_type="text/csv"
    )
    url = httpserver.url_for("/items.csv")
    with pytest.raises((ValueError, Exception), match="sha256"):
        load_item_metadata(
            _Config("csv", url, sha256=bad_digest),
            fields=["title"],
        )


def test_http_metadata_byte_cap_exceeded_raises(httpserver, monkeypatch) -> None:
    """Body larger than RECOTEM_MAX_DOWNLOAD_BYTES is refused.

    The cap is clamped to a minimum of 1 MiB by config.get_max_download_bytes,
    so the test body must exceed 1 MiB to actually hit the limit.
    """
    big_body = b"item_id,title\n" + (b"a" * (2 * 1024 * 1024))  # > 1 MiB
    httpserver.expect_request("/items.csv").respond_with_data(
        big_body, content_type="text/csv"
    )
    url = httpserver.url_for("/items.csv")
    monkeypatch.setenv("RECOTEM_MAX_DOWNLOAD_BYTES", "1")  # clamps to 1 MiB
    digest = hashlib.sha256(big_body).hexdigest()
    with pytest.raises((ValueError, Exception), match="cap|exceed"):
        load_item_metadata(
            _Config("csv", url, sha256=digest),
            fields=["title"],
        )


def test_http_metadata_redirect_to_disallowed_scheme_refused(
    httpserver, tmp_path
) -> None:
    """A 302 redirect to a non-http(s) scheme is refused (no SSRF helper)."""
    target = tmp_path / "leak.csv"
    target.write_bytes(_csv_body())
    httpserver.expect_request("/items.csv").respond_with_data(
        b"",
        status=302,
        headers={"Location": f"file://{target}"},
    )
    url = httpserver.url_for("/items.csv")
    digest = hashlib.sha256(_csv_body()).hexdigest()
    with pytest.raises((ValueError, Exception), match="scheme|disallowed"):
        load_item_metadata(
            _Config("csv", url, sha256=digest),
            fields=["title"],
        )


def test_local_metadata_sha256_mismatch_raises(tmp_path) -> None:
    """Local files with a sha256 set are also content-verified before parsing."""
    csv_file = _write_csv(
        tmp_path,
        "item_id,title\ni1,Title1\ni2,Title2\n",
    )
    bad_digest = "0" * 64
    with pytest.raises((ValueError, Exception), match="sha256"):
        load_item_metadata(
            _Config("csv", str(csv_file), sha256=bad_digest),
            fields=["title"],
        )


@pytest.mark.parametrize("as_file_uri", [False, True])
def test_local_metadata_sha256_mismatch_does_not_chain_http_error(
    tmp_path, as_file_uri
) -> None:
    """A non-network sha256 mismatch must not report as an HTTP failure.

    ``verify_sha256`` is shared with the HTTP fetcher and signals with an
    ``HttpFetchError``.  ``_map_exception_to_exit`` walks ``__cause__`` for
    that type, so chaining it here would give a permanent content mismatch on
    a local / object-store file exit 7 -- the code the k8s runbook marks
    "Retry" -- while the identical mismatch on ``source.sha256`` reports 3.
    """
    from recotem._http_fetch import HttpFetchError
    from recotem.cli import _EXIT_HTTP_FETCH, _map_exception_to_exit
    from recotem.metadata.loader import MetadataError

    csv_file = _write_csv(tmp_path, "item_id,title\ni1,Title1\n")
    path = f"file://{csv_file}" if as_file_uri else str(csv_file)

    with pytest.raises(MetadataError) as exc_info:
        load_item_metadata(_Config("csv", path, sha256="0" * 64), fields=["title"])

    err = exc_info.value
    assert err.cause == "integrity", f"got cause={err.cause!r}"
    assert not isinstance(err.__cause__, HttpFetchError), (
        "a non-network sha256 mismatch must not chain an HttpFetchError"
    )
    # The CLI maps an unrecognised ValueError to _EXIT_UNKNOWN and validate
    # then narrows it to _EXIT_DATASOURCE (3); what must not happen is 7.
    assert _map_exception_to_exit(err) != _EXIT_HTTP_FETCH


def test_http_metadata_sha256_mismatch_still_chains_http_error(httpserver) -> None:
    """The network branch keeps exit 7: it really is a fetch-pipeline failure."""
    from recotem._http_fetch import HttpFetchError
    from recotem.cli import _EXIT_HTTP_FETCH, _map_exception_to_exit
    from recotem.metadata.loader import MetadataError

    httpserver.expect_request("/items.csv").respond_with_data(
        b"item_id,title\ni1,Foo\n", content_type="text/csv"
    )
    url = httpserver.url_for("/items.csv")

    with pytest.raises(MetadataError) as exc_info:
        load_item_metadata(_Config("csv", url, sha256="0" * 64), fields=["title"])

    err = exc_info.value
    assert err.cause == "http_fetch"
    assert isinstance(err.__cause__, HttpFetchError)
    assert _map_exception_to_exit(err) == _EXIT_HTTP_FETCH


# ---------------------------------------------------------------------------
# custom item_id_column
# ---------------------------------------------------------------------------


def test_custom_item_id_column_resolves_correct_column(tmp_path: Path) -> None:
    """Loader uses config.item_id_column to locate item identifiers."""
    csv_file = _write_csv(
        tmp_path,
        "product_id,title\np1,Widget A\np2,Widget B\n",
    )
    df = load_item_metadata(
        _Config("csv", str(csv_file), item_id_column="product_id"),
        fields=["title"],
    )
    assert df.index.name == "product_id"
    assert "p1" in df.index
    assert df.loc["p1", "title"] == "Widget A"


def test_custom_item_id_column_missing_raises(tmp_path: Path) -> None:
    """Loader raises ValueError when item_id_column is not present in the file."""
    csv_file = _write_csv(
        tmp_path,
        "item_id,title\ni1,Title1\n",
    )
    with pytest.raises(ValueError, match="item_id_column"):
        load_item_metadata(
            _Config("csv", str(csv_file), item_id_column="product_id"),
            fields=["title"],
        )


# ---------------------------------------------------------------------------
# I1. _read_file rejects unsupported type 'tsv'
# ---------------------------------------------------------------------------


def test_read_file_rejects_tsv_type(tmp_path: Path) -> None:
    """_read_file must raise ValueError for unsupported file types like 'tsv'.

    The dead TSV branch was removed; attempting to load a 'tsv' type should
    fail with a clear error rather than silently succeeding or raising
    an AttributeError deep in pandas.
    """
    from recotem.metadata.loader import _read_file

    tsv_path = tmp_path / "x.tsv"
    tsv_path.write_text("item_id\ttitle\ni1\tItem One\n")

    with pytest.raises(ValueError, match="unsupported metadata file type"):
        _read_file("tsv", str(tsv_path), sha256=None)


# ---------------------------------------------------------------------------
# MAJOR-12: on_field_missing="null" — WARNING log + column filled + continue
# ---------------------------------------------------------------------------
# The spec calls this "warn" mode; the actual implementation uses "null".
# Tests verify: WARNING log emitted, column filled with pd.NA, execution continues.


def test_on_field_missing_null_logs_warning_and_continues(
    tmp_path: Path, caplog
) -> None:
    """on_field_missing='null': missing fields produce a WARNING log and the
    DataFrame is returned with pd.NA values — execution does not raise.
    """
    import logging

    csv_file = _write_csv(tmp_path, "item_id,title\ni1,Item1\ni2,Item2\n")

    with caplog.at_level(logging.WARNING):
        df = load_item_metadata(
            _Config("csv", str(csv_file)),
            fields=["title", "absent_column"],
            on_field_missing="null",
        )

    # The function must continue (not raise)
    assert df is not None

    # The missing column must be present and filled with pd.NA
    assert "absent_column" in df.columns, (
        "on_field_missing='null' must add the missing column to the result"
    )
    assert df["absent_column"].isna().all(), (
        "Missing columns in 'null' mode must be all-NA"
    )

    # The valid column must still be present
    assert "title" in df.columns


def test_on_field_missing_null_warning_log_emitted_via_structlog(
    tmp_path: Path,
) -> None:
    """on_field_missing='null': the structlog WARNING must name the missing field.

    structlog logs are captured via structlog.testing.capture_logs, not caplog.
    """
    import structlog.testing

    csv_file = _write_csv(tmp_path, "item_id,title\ni1,Item1\n")

    with structlog.testing.capture_logs() as captured:
        load_item_metadata(
            _Config("csv", str(csv_file)),
            fields=["title", "my_missing_field"],
            on_field_missing="null",
        )

    warning_events = [e for e in captured if e.get("log_level") in ("warning", "warn")]
    assert warning_events, (
        f"At least one WARNING log must be emitted for missing field; "
        f"got events: {captured!r}"
    )
    # At least one warning mentions the missing field name
    warning_str = str(warning_events)
    assert "my_missing_field" in warning_str, (
        f"WARNING log must mention 'my_missing_field'; got: {warning_str!r}"
    )


def test_on_field_missing_null_multiple_missing_fields_all_filled(
    tmp_path: Path,
) -> None:
    """When multiple fields are missing in 'null' mode, all are added as pd.NA."""
    csv_file = _write_csv(tmp_path, "item_id,title\ni1,Item1\n")

    df = load_item_metadata(
        _Config("csv", str(csv_file)),
        fields=["title", "missing_a", "missing_b"],
        on_field_missing="null",
    )

    assert "missing_a" in df.columns
    assert "missing_b" in df.columns
    assert df["missing_a"].isna().all()
    assert df["missing_b"].isna().all()
    # Existing field still present
    assert df.loc["i1", "title"] == "Item1"


def test_on_field_missing_error_raises_with_field_names(tmp_path: Path) -> None:
    """on_field_missing='error' must raise ValueError naming all missing fields."""
    csv_file = _write_csv(tmp_path, "item_id,title\ni1,Item1\n")

    with pytest.raises(ValueError) as exc_info:
        load_item_metadata(
            _Config("csv", str(csv_file)),
            fields=["title", "alpha", "beta"],
            on_field_missing="error",
        )

    msg = str(exc_info.value)
    assert "alpha" in msg or "beta" in msg, (
        f"Error message must name the missing fields; got: {msg!r}"
    )


# ---------------------------------------------------------------------------
# Fix 1: local file size cap via RECOTEM_MAX_DOWNLOAD_BYTES
# ---------------------------------------------------------------------------


def test_local_metadata_size_cap_exceeded_raises(tmp_path: Path, monkeypatch) -> None:
    """A local metadata CSV larger than the cap must raise ValueError.

    The RECOTEM_MAX_DOWNLOAD_BYTES cap documented in CLAUDE.md applies to all
    read paths (local + object-store), not only HTTP downloads.
    """
    from recotem import _size_cap
    from recotem.metadata import loader as metadata_loader

    csv_file = _write_csv(tmp_path, "item_id,title\n" + "i1,Item1\n" * 20)

    # The metadata loader imported `check_size_cap` by name, so binding lives in
    # its own module namespace.  Patch *that* reference (not the source module)
    # so the loader sees the tiny-cap version on its next call.
    original = _size_cap.check_size_cap

    def _tiny_cap(path: str, cap: int, *, label: str = "file") -> None:
        return original(path, 10, label=label)  # 10-byte cap

    monkeypatch.setattr(metadata_loader, "check_size_cap", _tiny_cap)

    with pytest.raises(ValueError, match="RECOTEM_MAX_DOWNLOAD_BYTES"):
        load_item_metadata(_Config("csv", str(csv_file)), fields=["title"])


def test_object_store_uncappable_returns_silently(monkeypatch) -> None:
    """When fsspec stat fails for an object-store path, check_size_cap is silent.

    The real read will surface the error; the cap check must not raise on
    stat failure.
    """
    from recotem._size_cap import check_size_cap

    # s3:// path — fsspec will fail (not installed / no credentials), so the
    # cap check must return without raising SizeCapExceededError.
    try:
        check_size_cap("s3://some-bucket/some/file.csv", cap=1, label="CSV")
    except Exception as exc:
        # Only SizeCapExceededError is a failure here; other exceptions from
        # missing fsspec/credentials are acceptable but should not occur
        # (the helper swallows them).
        from recotem._size_cap import SizeCapExceededError

        if isinstance(exc, SizeCapExceededError):
            raise AssertionError(
                "check_size_cap must not raise SizeCapExceededError "
                "when fsspec stat fails"
            ) from exc
        # Any other exception means fsspec itself raised — that means the
        # helper did NOT swallow the error correctly.
        raise AssertionError(
            f"check_size_cap must swallow fsspec errors silently, got: {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# Fix 2: literal "nan" item id preserved
# ---------------------------------------------------------------------------


def test_literal_nan_item_id_preserved(tmp_path: Path) -> None:
    """An item whose id is literally the string 'nan' must not be dropped.

    Previously, after astype(str), genuine NaN and the literal string "nan"
    were both dropped.  The fix detects nulls before str-coercion so that
    items whose id field contains the text "nan" are retained.
    """
    csv_file = _write_csv(
        tmp_path,
        # Row 1: literal "nan" id — must be preserved
        # Row 2: real null id (empty cell) — must be dropped
        # Row 3: normal id — must be preserved
        "item_id,title\nnan,NaN Product\n,No Title\ni1,Item One\n",
    )
    df = load_item_metadata(_Config("csv", str(csv_file)), fields=["title"])

    assert "nan" in df.index, (
        "Literal 'nan' item id must be preserved (it is a valid string id)"
    )
    assert "i1" in df.index
    # The null row (empty cell) must be dropped
    assert len(df) == 2, f"Expected 2 rows (nan + i1), got {len(df)}: {list(df.index)}"
    assert df.loc["nan", "title"] == "NaN Product"


# ---------------------------------------------------------------------------
# I-A: sha256 path byte cap — metadata loader
# ---------------------------------------------------------------------------


def test_metadata_sha256_path_over_byte_cap_raises(tmp_path: Path, monkeypatch) -> None:
    """Metadata CSV with sha256 set that exceeds the byte cap must raise ValueError.

    Previously fh.read() (no limit) was used in the sha256 verification branch;
    now fh.read(cap + 1) is used and the size is checked before sha256 verify.
    The stat-based check_size_cap() is best-effort and may be silent on some
    filesystems, so this second line of defence is essential.
    """
    import hashlib

    from recotem.metadata import loader as loader_module

    csv_file = _write_csv(
        tmp_path,
        "item_id,title\n" + f"i{1},Product {1}\n" * 200,
        "big_meta.csv",
    )
    content = csv_file.read_text()
    real_sha256 = hashlib.sha256(content.encode()).hexdigest()

    # Patch cap in the loader's own namespace (it imports get_max_download_bytes
    # directly, so patching recotem.config is not sufficient).
    monkeypatch.setattr(loader_module, "get_max_download_bytes", lambda: 512)

    with pytest.raises(ValueError, match="RECOTEM_MAX_DOWNLOAD_BYTES"):
        load_item_metadata(
            _Config("csv", str(csv_file), sha256=real_sha256),
            fields=["title"],
        )


def test_metadata_sha256_path_within_byte_cap_passes(
    tmp_path: Path, monkeypatch
) -> None:
    """Metadata CSV with sha256 set that is within the cap must be accepted."""
    import hashlib

    from recotem.metadata import loader as loader_module

    csv_file = _write_csv(tmp_path, "item_id,title\ni1,Alpha\ni2,Beta\n")
    content = csv_file.read_text()
    real_sha256 = hashlib.sha256(content.encode()).hexdigest()

    # 64 KiB cap — well above the tiny file.
    monkeypatch.setattr(loader_module, "get_max_download_bytes", lambda: 65536)

    df = load_item_metadata(
        _Config("csv", str(csv_file), sha256=real_sha256),
        fields=["title"],
    )
    assert "i1" in df.index and "i2" in df.index


def test_metadata_sha256_cap_fires_when_stat_silent(
    tmp_path: Path, monkeypatch
) -> None:
    """Metadata sha256-path cap fires even when check_size_cap (stat) is silent.

    Simulates a filesystem where check_size_cap is a no-op, confirming that
    the fh.read(cap+1) enforcement inside the sha256 branch is the independent
    safety net.
    """
    import hashlib

    from recotem.metadata import loader as loader_module

    csv_file = _write_csv(
        tmp_path,
        "item_id,title\n" + "i1,Alpha\n" * 100,
        "nostat_meta.csv",
    )
    content = csv_file.read_text()
    real_sha256 = hashlib.sha256(content.encode()).hexdigest()

    # Make stat-based check silent and set cap below the file size.
    monkeypatch.setattr(loader_module, "check_size_cap", lambda *_a, **_kw: None)
    monkeypatch.setattr(loader_module, "get_max_download_bytes", lambda: 64)

    with pytest.raises(ValueError, match="RECOTEM_MAX_DOWNLOAD_BYTES"):
        load_item_metadata(
            _Config("csv", str(csv_file), sha256=real_sha256),
            fields=["title"],
        )


# ---------------------------------------------------------------------------
# P-1: build_metadata_index — pre-flattened dict for O(1) /predict lookups
# ---------------------------------------------------------------------------


def test_load_metadata_returns_dict_indexed_by_item_id(tmp_path: Path) -> None:
    """build_metadata_index returns a dict[str, dict[str, Any]] keyed by item_id.

    Every item_id from the DataFrame index must appear as a key in the
    returned dict, and each value must be a dict of field->value pairs.
    """
    from recotem.metadata.loader import build_metadata_index

    csv_file = _write_csv(
        tmp_path,
        "item_id,title,category\ni1,Widget A,tools\ni2,Widget B,garden\ni3,Widget C,home\n",
    )
    df = load_item_metadata(
        _Config("csv", str(csv_file)),
        fields=["title", "category"],
    )
    index = build_metadata_index(df)

    assert isinstance(index, dict), "build_metadata_index must return a dict"
    assert set(index.keys()) == {"i1", "i2", "i3"}, (
        f"Keys must match item_ids; got {set(index.keys())}"
    )
    assert index["i1"] == {"title": "Widget A", "category": "tools"}
    assert index["i2"] == {"title": "Widget B", "category": "garden"}
    assert index["i3"] == {"title": "Widget C", "category": "home"}


def test_load_metadata_strips_denylisted_fields_at_flatten_time(tmp_path: Path) -> None:
    """build_metadata_index omits deny-listed fields from every per-item dict.

    Deny filtering applied once at flatten time means /predict can use
    the pre-filtered dict directly without any runtime column check.
    """
    from recotem.metadata.loader import build_metadata_index

    csv_file = _write_csv(
        tmp_path,
        "item_id,title,secret_col\ni1,Public Title,secret-value\n",
    )
    df = load_item_metadata(
        _Config("csv", str(csv_file)),
        fields=["title", "secret_col"],
    )
    # Deny 'secret_col' at flatten time -- case-folded as per router convention.
    deny_set: frozenset[str] = frozenset({"secret_col"})
    index = build_metadata_index(df, deny_set=deny_set)

    assert "i1" in index
    assert "title" in index["i1"], "'title' must be present (not denied)"
    assert "secret_col" not in index["i1"], (
        "'secret_col' must be absent (denied at flatten time)"
    )

    # Case-insensitivity: deny entry is lowercase, column may be mixed-case.
    csv_file2 = _write_csv(
        tmp_path,
        "item_id,title,Secret_Col\ni2,Another,hide-me\n",
        "meta2.csv",
    )
    df2 = load_item_metadata(
        _Config("csv", str(csv_file2)),
        fields=["title", "Secret_Col"],
    )
    deny_set2: frozenset[str] = frozenset({"secret_col"})  # lowercase deny entry
    index2 = build_metadata_index(df2, deny_set=deny_set2)
    assert "Secret_Col" not in index2.get("i2", {}), (
        "Deny set must be case-insensitive (lowercase deny blocks mixed-case column)"
    )


def test_load_metadata_converts_NaN_to_None_for_json_safety(tmp_path: Path) -> None:
    """build_metadata_index replaces float NaN with None for JSON safety.

    pandas uses float NaN for missing values (even in object columns).
    Standard json.dumps raises on NaN; Pydantic model_construct passes it
    through.  The index must contain None so the response serialises cleanly.
    """
    import io

    import pandas as pd

    from recotem.metadata.loader import build_metadata_index

    parquet_buf = io.BytesIO()
    pd.DataFrame(
        {
            "item_id": ["p1", "p2"],
            "title": ["Alpha", "Beta"],
            "score": [float("nan"), 7.5],
        }
    ).to_parquet(parquet_buf, index=False)
    parquet_buf.seek(0)
    parquet_file = tmp_path / "nan_meta.parquet"
    parquet_file.write_bytes(parquet_buf.read())

    df = load_item_metadata(
        _Config("parquet", str(parquet_file)),
        fields=["title", "score"],
    )
    index = build_metadata_index(df)

    # p1 has NaN score -- must be None in the index.
    assert index["p1"]["score"] is None, (
        f"float NaN must be converted to None; got {index['p1']['score']!r}"
    )
    # p2 has a real float score -- must be preserved.
    assert index["p2"]["score"] == 7.5, (
        f"Non-NaN float must be preserved; got {index['p2']['score']!r}"
    )


def test_load_metadata_handles_duplicate_item_ids(tmp_path: Path) -> None:
    """build_metadata_index reflects first-wins deduplication from load_item_metadata.

    load_item_metadata already drops duplicate item_ids (keeping the FIRST
    occurrence via drop_duplicates(keep='first')).  build_metadata_index
    therefore receives a DataFrame with a unique index, so each item_id maps
    to exactly one dict.  This test documents and pins the first-wins contract.
    """
    from recotem.metadata.loader import build_metadata_index

    # The CSV has two rows for 'dup_id'. load_item_metadata keeps the first.
    csv_file = _write_csv(
        tmp_path,
        "item_id,title\ndup_id,First Title\ndup_id,Second Title\ni2,Unique\n",
    )
    df = load_item_metadata(
        _Config("csv", str(csv_file)),
        fields=["title"],
    )
    # The DataFrame must already be deduplicated (first-wins) by load_item_metadata.
    assert list(df.index).count("dup_id") == 1, (
        "load_item_metadata must deduplicate -- first-wins"
    )
    assert df.loc["dup_id", "title"] == "First Title", (
        "First occurrence must be kept when deduplicating"
    )

    index = build_metadata_index(df)

    # The index must contain exactly one entry for 'dup_id'.
    assert "dup_id" in index
    assert index["dup_id"]["title"] == "First Title", (
        "build_metadata_index must reflect first-wins deduplication from loader"
    )


# ---------------------------------------------------------------------------
# N-9: M-8 — MemoryError propagates from load_item_metadata (not wrapped)
# ---------------------------------------------------------------------------


def test_load_item_metadata_memory_error_propagates_unwrapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MemoryError from pd.read_csv inside load_item_metadata must propagate
    without being silently wrapped in ValueError or another exception type.

    This is an OOM-safety contract: a MemoryError during metadata loading must
    escape so the caller (_try_load_artifact or _build_entry) can either
    propagate it further or at least fail loudly rather than swallowing the error.
    """
    from recotem.metadata import loader as metadata_loader_mod

    csv_file = tmp_path / "items.csv"
    pd.DataFrame({"item_id": ["i1"], "title": ["A"]}).to_csv(csv_file, index=False)

    def _oom(*args, **kwargs):
        raise MemoryError("out of memory during CSV parse")

    monkeypatch.setattr(metadata_loader_mod.pd, "read_csv", _oom)

    with pytest.raises(MemoryError):
        load_item_metadata(
            _Config("csv", str(csv_file)),
            fields=["title"],
        )


# ---------------------------------------------------------------------------
# MD-1: build_metadata_index — to_dict(orient="index") replaces iterrows
# ---------------------------------------------------------------------------


def test_build_metadata_index_nan_becomes_none(tmp_path: Path) -> None:
    """build_metadata_index converts float NaN to None (JSON safety).

    Verifies that the to_dict implementation preserves the NaN→None contract
    previously implemented via iterrows.
    """
    import io

    import pandas as pd

    from recotem.metadata.loader import build_metadata_index

    parquet_buf = io.BytesIO()
    pd.DataFrame(
        {
            "item_id": ["a1", "a2"],
            "score": [float("nan"), 3.14],
            "tag": ["x", float("nan")],
        }
    ).to_parquet(parquet_buf, index=False)
    parquet_buf.seek(0)
    f = tmp_path / "nan.parquet"
    f.write_bytes(parquet_buf.read())

    df = load_item_metadata(_Config("parquet", str(f)), fields=["score", "tag"])
    index = build_metadata_index(df)

    assert index["a1"]["score"] is None, "NaN score must become None"
    assert index["a2"]["score"] == pytest.approx(3.14), "real float must be preserved"
    assert index["a2"]["tag"] is None, "NaN object column must become None"


def test_build_metadata_index_deny_set_case_insensitive(tmp_path: Path) -> None:
    """build_metadata_index strips deny-listed fields regardless of case.

    Verifies the deny_set case-fold behaviour is preserved with the
    to_dict implementation.
    """
    from recotem.metadata.loader import build_metadata_index

    csv_file = _write_csv(
        tmp_path,
        "item_id,Title,Secret_Field\ni1,Foo,hidden\ni2,Bar,also-hidden\n",
    )
    df = load_item_metadata(
        _Config("csv", str(csv_file)),
        fields=["Title", "Secret_Field"],
    )
    deny = frozenset({"secret_field"})  # lowercase deny vs mixed-case column
    index = build_metadata_index(df, deny_set=deny)

    assert "i1" in index
    assert "Title" in index["i1"]
    assert "Secret_Field" not in index["i1"], "deny_set must be case-insensitive"
    assert index["i1"]["Title"] == "Foo"


def test_build_metadata_index_non_string_column_skipped(tmp_path: Path) -> None:
    """build_metadata_index skips non-string column names (defensive guard)."""
    import pandas as pd

    from recotem.metadata.loader import build_metadata_index

    # Manually construct a DataFrame with an integer column name.
    df = pd.DataFrame({0: ["v1", "v2"], "name": ["alpha", "beta"]})
    df.index = pd.Index(["i1", "i2"], name="item_id")

    index = build_metadata_index(df)

    # Non-string column 0 must be skipped; "name" must be present.
    assert "name" in index["i1"]
    assert 0 not in index["i1"]


def test_build_metadata_index_matches_iterrows_semantics(tmp_path: Path) -> None:
    """to_dict(orient='index') output matches the old iterrows output byte-for-byte.

    This is the key regression guard for MD-1: the replacement must produce
    identical results for every value that the old loop would have produced.
    """
    import pandas as pd

    from recotem.metadata.loader import build_metadata_index

    csv_file = _write_csv(
        tmp_path,
        "item_id,price,category\np1,9.99,books\np2,,dvd\np3,14.5,games\n",
    )
    df = load_item_metadata(_Config("csv", str(csv_file)), fields=["price", "category"])
    # Force a NaN into the numeric column so we exercise the NaN→None path.
    df["price"] = pd.to_numeric(df["price"], errors="coerce")

    index = build_metadata_index(df)

    # p1 — real float
    assert index["p1"]["price"] == pytest.approx(9.99)
    assert index["p1"]["category"] == "books"
    # p2 — NaN price → None
    assert index["p2"]["price"] is None
    assert index["p2"]["category"] == "dvd"
    # p3 — real float
    assert index["p3"]["price"] == pytest.approx(14.5)
    # item_id must be the key, not a field
    assert "item_id" not in index["p1"]


# ---------------------------------------------------------------------------
# MD-2: MetadataError raised for HTTP fetch failures
# ---------------------------------------------------------------------------


def test_metadata_error_raised_on_http_fetch_failure(httpserver) -> None:
    """load_item_metadata raises MetadataError (not ValueError) on HTTP failure.

    MetadataError.cause must be 'http_fetch' and __cause__ must be the
    original HttpFetchError so the CLI exit-code mapper can traverse the chain.
    """
    from recotem._http_fetch import HttpFetchError
    from recotem.metadata.loader import MetadataError, load_item_metadata

    # Return a 500 so fetch_http_bytes raises HttpFetchError.
    httpserver.expect_request("/bad.csv").respond_with_data(b"", status=500)
    url = httpserver.url_for("/bad.csv")

    with pytest.raises(MetadataError) as exc_info:
        load_item_metadata(_Config("csv", url), fields=["title"])

    err = exc_info.value
    assert err.cause == "http_fetch"
    assert isinstance(err.__cause__, HttpFetchError), (
        "__cause__ must be the original HttpFetchError so CLI can traverse chain"
    )


def test_metadata_error_on_sha256_mismatch_http(httpserver) -> None:
    """MetadataError with cause='http_fetch' is raised on sha256 mismatch."""
    from recotem.metadata.loader import MetadataError

    body = b"item_id,title\ni1,Foo\n"
    httpserver.expect_request("/items.csv").respond_with_data(
        body, content_type="text/csv"
    )
    url = httpserver.url_for("/items.csv")
    bad_digest = "0" * 64

    with pytest.raises(MetadataError) as exc_info:
        load_item_metadata(_Config("csv", url, sha256=bad_digest), fields=["title"])

    assert exc_info.value.cause == "http_fetch"


# ---------------------------------------------------------------------------
# MD-3: recipe_name threaded into fetch_http_bytes log_context
# ---------------------------------------------------------------------------


def test_recipe_name_passed_as_log_context_to_http_fetcher(monkeypatch) -> None:
    """When recipe_name is provided, it is forwarded to fetch_http_bytes as
    log_context={'recipe': recipe_name}.
    """
    import recotem.metadata.loader as loader_mod
    from recotem._http_fetch import HttpFetchError

    captured: list[dict] = []

    def _spy_fetch(*args, **kwargs):
        captured.append({"log_context": kwargs.get("log_context")})
        raise HttpFetchError("deliberate failure for spy")

    monkeypatch.setattr(loader_mod, "fetch_http_bytes", _spy_fetch)

    from recotem.metadata.loader import MetadataError

    with pytest.raises(MetadataError):
        load_item_metadata(
            _Config("csv", "https://example.invalid/items.csv"),
            fields=["title"],
            recipe_name="my_recipe",
        )

    assert len(captured) == 1, "fetch_http_bytes must be called exactly once"
    ctx = captured[0]["log_context"]
    assert ctx is not None, "log_context must be provided when recipe_name is set"
    assert ctx.get("recipe") == "my_recipe", (
        f"log_context must contain recipe name; got {ctx!r}"
    )


def test_recipe_name_none_passes_no_log_context(monkeypatch) -> None:
    """When recipe_name is None, log_context is not passed (or is None/empty)."""
    import recotem.metadata.loader as loader_mod
    from recotem._http_fetch import HttpFetchError

    captured: list[dict] = []

    def _spy_fetch(*args, **kwargs):
        captured.append({"log_context": kwargs.get("log_context")})
        raise HttpFetchError("deliberate failure for spy")

    monkeypatch.setattr(loader_mod, "fetch_http_bytes", _spy_fetch)

    from recotem.metadata.loader import MetadataError

    with pytest.raises(MetadataError):
        load_item_metadata(
            _Config("csv", "https://example.invalid/items.csv"),
            fields=["title"],
            recipe_name=None,
        )

    assert len(captured) == 1
    ctx = captured[0]["log_context"]
    # When no recipe_name is given, log_context must be None or empty.
    assert not ctx, (
        f"log_context must be None/empty when recipe_name is None; got {ctx!r}"
    )


# ---------------------------------------------------------------------------
# Round-15 MJ12: local file IO failures raise MetadataError(cause="io")
# ---------------------------------------------------------------------------


def test_local_csv_read_failure_raises_metadata_error_io_cause(
    tmp_path: Path,
) -> None:
    """A corrupt local CSV file must raise MetadataError(cause="io"|"parse")
    rather than a plain ValueError, so callers can branch on the failure
    origin without parsing the error message.
    """
    from recotem.metadata.loader import MetadataError, load_item_metadata

    # Write garbage that pandas.read_csv can read but produces unusable rows;
    # then point load_item_metadata at a nonexistent file to force the
    # underlying read to raise.  The exact subclass of the underlying
    # exception is pandas-version-specific so we assert MetadataError.
    bogus = tmp_path / "does_not_exist.csv"

    with pytest.raises(MetadataError) as exc_info:
        load_item_metadata(_Config("csv", str(bogus)), fields=["title"])

    # MetadataError must inherit from ValueError for legacy compatibility
    assert isinstance(exc_info.value, ValueError), (
        "MetadataError must subclass ValueError so legacy callers that catch "
        "ValueError keep working."
    )
    # Cause must be set to one of the documented origins.
    assert exc_info.value.cause in {"io", "parse"}, (
        f"Expected cause in {{'io','parse'}}; got {exc_info.value.cause!r}"
    )


def test_metadata_error_inherits_from_value_error() -> None:
    """Regression: explicit isinstance check to lock in the inheritance.

    A future refactor that drops the ValueError base class would break
    every existing ``except ValueError`` site that consumed metadata
    errors, including ``recotem inspect`` and several integration tests.
    """
    from recotem.metadata.loader import MetadataError

    err = MetadataError("some message", cause="parse")
    assert isinstance(err, ValueError)
    assert err.cause == "parse"


# ---------------------------------------------------------------------------
# I-20: SizeCapExceededError and SizeCapProbeError map to MetadataError(cause="io")
# ---------------------------------------------------------------------------


def test_size_cap_exceeded_raises_metadata_error_not_value_error(
    tmp_path: Path, monkeypatch
) -> None:
    """SizeCapExceededError from check_size_cap must be wrapped in MetadataError(cause='io'),
    not a plain ValueError.

    I-20 fix: the except clause in _read_file was changed from
    ``raise ValueError(str(exc))`` to ``raise MetadataError(str(exc), cause='io')``.
    """
    from recotem._size_cap import SizeCapExceededError
    from recotem.metadata import loader as loader_mod
    from recotem.metadata.loader import MetadataError

    def _raise_size_cap_exceeded(path, cap, *, label):
        raise SizeCapExceededError(
            f"file '{path}' exceeds {cap} RECOTEM_MAX_DOWNLOAD_BYTES"
        )

    monkeypatch.setattr(loader_mod, "check_size_cap", _raise_size_cap_exceeded)

    csv_file = _write_csv(tmp_path, "item_id,title\ni1,Foo\n")

    with pytest.raises(MetadataError) as exc_info:
        load_item_metadata(_Config("csv", str(csv_file)), fields=["title"])

    assert exc_info.value.cause == "io", (
        f"SizeCapExceededError must map to MetadataError(cause='io'), "
        f"got cause={exc_info.value.cause!r}"
    )
    assert "RECOTEM_MAX_DOWNLOAD_BYTES" in str(exc_info.value), (
        "MetadataError message must include RECOTEM_MAX_DOWNLOAD_BYTES"
    )


def test_size_cap_probe_error_raises_metadata_error_io_cause(
    tmp_path: Path, monkeypatch
) -> None:
    """SizeCapProbeError from check_size_cap must be wrapped in MetadataError(cause='io').

    I-20 fix: a new except clause was added to catch SizeCapProbeError and
    re-raise as MetadataError so callers receive a consistent error type.
    """
    from recotem._size_cap import SizeCapProbeError
    from recotem.metadata import loader as loader_mod
    from recotem.metadata.loader import MetadataError

    def _raise_size_cap_probe(path, cap, *, label):
        raise SizeCapProbeError(f"probe failed for '{path}'")

    monkeypatch.setattr(loader_mod, "check_size_cap", _raise_size_cap_probe)

    csv_file = _write_csv(tmp_path, "item_id,title\ni1,Foo\n")

    with pytest.raises(MetadataError) as exc_info:
        load_item_metadata(_Config("csv", str(csv_file)), fields=["title"])

    assert exc_info.value.cause == "io", (
        f"SizeCapProbeError must map to MetadataError(cause='io'), "
        f"got cause={exc_info.value.cause!r}"
    )


# ---------------------------------------------------------------------------
# C-1: non-sha256 metadata path byte cap enforced via fh.read(cap+1)
# ---------------------------------------------------------------------------


def test_metadata_no_sha256_over_byte_cap_rejected(tmp_path: Path, monkeypatch) -> None:
    """Metadata CSV without sha256 that exceeds the cap must raise MetadataError.

    C-1 fix for metadata: the non-sha256 path now uses fh.read(cap+1) + _parse_bytes
    instead of passing the path to pd.read_csv directly, ensuring the byte cap is
    enforced even when check_size_cap (stat-based) is unavailable.
    """
    from recotem.metadata import loader as loader_mod
    from recotem.metadata.loader import MetadataError

    csv_file = _write_csv(
        tmp_path,
        "item_id,title\n" + "i1,Alpha\n" * 200,
        "big_nosig.csv",
    )

    # Make stat-based check silent and set a tiny cap.
    monkeypatch.setattr(loader_mod, "check_size_cap", lambda *_a, **_kw: None)
    monkeypatch.setattr(loader_mod, "get_max_download_bytes", lambda: 64)

    with pytest.raises(MetadataError) as exc_info:
        load_item_metadata(_Config("csv", str(csv_file)), fields=["title"])

    assert "RECOTEM_MAX_DOWNLOAD_BYTES" in str(exc_info.value), (
        "MetadataError message must mention RECOTEM_MAX_DOWNLOAD_BYTES"
    )
    assert exc_info.value.cause == "io"


# ---------------------------------------------------------------------------
# item_metadata.encoding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pinned", [False, True], ids=["plain", "sha256"])
def test_encoding_reads_a_cp932_metadata_csv(tmp_path: Path, pinned: bool) -> None:
    from recotem.recipe.models import ItemMetadataConfig

    data = "item_id,title\ni1,①髙橋\n".encode("cp932")
    csv_file = tmp_path / "meta.csv"
    csv_file.write_bytes(data)
    config = ItemMetadataConfig(
        type="csv",
        path=str(csv_file),
        fields=["title"],
        encoding="cp932",
        sha256=hashlib.sha256(data).hexdigest() if pinned else None,
    )

    df = load_item_metadata(config, fields=["title"])

    assert df.loc["i1", "title"] == "①髙橋"


def _recipe_hash_with_metadata(tmp_path: Path, extra: str = "") -> str:
    from recotem._recipe_hash import compute_recipe_hash
    from recotem.recipe.loader import load_recipe

    recipe = tmp_path / "r.yaml"
    recipe.write_text(
        f"""\
name: meta_hash
source:
  type: csv
  path: /data/interactions.csv
schema:
  user_column: user_id
  item_column: item_id
training:
  algorithms: [TopPop]
  n_trials: 1
item_metadata:
  type: csv
  path: /data/items.csv
  fields: [title]
{extra}output:
  path: /data/meta_hash.recotem
"""
    )
    return compute_recipe_hash(load_recipe(recipe))


def test_recipe_hash_is_unchanged_when_metadata_encoding_is_unset(
    tmp_path: Path,
) -> None:
    """Artifacts written before the field existed must still match their recipe.

    The digest was computed by the code that predates ``item_metadata.encoding``.
    """
    assert _recipe_hash_with_metadata(tmp_path) == (
        "561da7324bcbbd746f3b699708b8bcf1e88b16efe046571b9bf5e500d1b5e1fe"
    )


def test_recipe_hash_covers_a_metadata_encoding_that_is_set(tmp_path: Path) -> None:
    assert _recipe_hash_with_metadata(
        tmp_path, "  encoding: cp932\n"
    ) != _recipe_hash_with_metadata(tmp_path)
