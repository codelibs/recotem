"""Item metadata loader for Recotem.

Loads a CSV or Parquet file via fsspec/pandas, validates that all requested
fields are present (or fills missing ones with nulls depending on
``on_field_missing``), coerces the item-id column to ``str``, drops rows
where the item-id is null, and returns a ``pandas.DataFrame`` indexed by the
(string-coerced) item-id column.

The returned DataFrame contains exactly the columns listed in *fields* (in
order); it does not include the item-id column as a data column — only as the
index.

For HTTP/HTTPS paths, the same controls applied to ``source.path`` are
enforced here too: sha256 byte-content verification, ``RECOTEM_MAX_DOWNLOAD_BYTES``
cap, ``RECOTEM_HTTP_TIMEOUT_SECONDS`` timeout, capped redirect loop with a
scheme allow-list, and userinfo redaction in logs. See
``https://recotem.org/2.2/docs/security.html`` for the threat model.

``build_metadata_index`` converts a loaded DataFrame into a
``dict[str, dict[str, Any]]`` keyed by item_id for O(1) per-item lookups
during ``/v1/recipes/{name}:recommend`` and ``:recommend-related`` — NaN
values are converted to ``None`` for JSON safety and deny-listed fields are
stripped once at build time.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from io import BytesIO
from typing import Any, Literal
from urllib.parse import urlparse

import pandas as pd
import structlog

from recotem._http_fetch import (
    NETWORK_SCHEMES,
    HttpFetchError,
    fetch_http_bytes,
    redact_url_userinfo,
    verify_sha256,
)
from recotem._ids import ids_to_str
from recotem._size_cap import SizeCapExceededError, SizeCapProbeError, check_size_cap
from recotem.config import get_http_timeout_seconds, get_max_download_bytes

logger = structlog.get_logger(__name__)

OnFieldMissing = Literal["error", "null"]


class MetadataError(ValueError):
    """Raised when item metadata cannot be loaded or parsed.

    Inherits from :class:`ValueError` so callers that catch ``ValueError``
    (legacy compatibility) keep working while new callers can branch on
    :attr:`cause` to distinguish failure origins.

    Attributes
    ----------
    cause:
        Short category string describing the failure origin.  Defined values:

        ``"http_fetch"``
            An HTTP/HTTPS fetch failed (SSRF guard, byte-cap, redirect, sha256
            mismatch, etc.).  ``__cause__`` will be the original
            :class:`~recotem.._http_fetch.HttpFetchError`.
        ``"integrity"``
            A ``sha256`` pin did not match on a **non-network** path (bare
            local, ``file://``, ``s3://``, ``gs://``, ...).  ``__cause__`` is
            deliberately **not** the ``HttpFetchError`` that
            :func:`~recotem._http_fetch.verify_sha256` signals with: nothing
            was fetched over HTTP, and chaining it would make
            ``_map_exception_to_exit`` report exit 7 for a permanent content
            mismatch that ``https://recotem.org/2.2/docs/operations.html`` and ``https://recotem.org/2.2/docs/deployment/kubernetes.html``
            tell operators to retry as a transient network failure.
        ``"parse"``
            The file could not be parsed as the declared type (CSV/Parquet).
        ``"field_missing"``
            A required field is absent from the file and
            ``on_field_missing="error"``.
        ``"io"``
            A local or object-store read failed.
        ``"unknown"``
            Catch-all for unexpected failures.
    """

    def __init__(self, message: str, *, cause: str = "unknown") -> None:
        super().__init__(message)
        self.cause = cause


def load_item_metadata(
    config: object,
    fields: list[str],
    *,
    on_field_missing: OnFieldMissing = "error",
    recipe_name: str | None = None,
) -> pd.DataFrame:
    """Load item metadata from a CSV or Parquet file.

    Parameters
    ----------
    config:
        An object with at least the following attributes:

        ``type`` : ``str``
            ``"csv"`` or ``"parquet"``.
        ``path`` : ``str``
            File path (local, ``s3://``, ``gs://``, etc.).
        ``item_id_column`` : ``str``
            Name of the column that holds item identifiers.

        and optionally ``sha256`` and ``encoding`` (CSV text encoding,
        ``utf-8`` when unset).

    fields:
        Non-empty list of column names to retain.  The item-id column is
        always read but is not included in *fields* — it becomes the index.
    on_field_missing:
        ``"error"`` (default): raise ``ValueError`` if any column in *fields*
        is absent from the file.
        ``"null"``: fill the missing column with ``pd.NA`` (all-null column).
    recipe_name:
        Optional recipe name threaded into the HTTP fetcher's ``log_context``
        so that redirect / byte-cap log events are correlated with the recipe
        that triggered this load.  Has no effect for local or object-store paths.

    Returns
    -------
    pd.DataFrame
        DataFrame indexed by the string-coerced item-id column.  Index name
        matches the original ``config.item_id_column`` value.  Columns are
        exactly *fields* (in the given order).  Rows with null item-id are
        dropped (with a logged warning per dropped row count).

    Raises
    ------
    MetadataError
        If an HTTP/HTTPS fetch fails (``cause="http_fetch"``), wrapping the
        original :class:`~recotem._http_fetch.HttpFetchError` as ``__cause__``.
    ValueError
        If any of the following hold:
        - *fields* is empty.
        - ``config.type`` is not ``"csv"`` or ``"parquet"``.
        - ``config.item_id_column`` is not present in the file.
        - A column in *fields* is missing and ``on_field_missing="error"``.
    """
    if not fields:
        raise ValueError("fields must be a non-empty list")

    file_type: str = getattr(config, "type", "")
    path: str = getattr(config, "path", "")
    item_id_col: str = config.item_id_column
    sha256: str | None = getattr(config, "sha256", None)
    encoding: str = getattr(config, "encoding", None) or "utf-8"

    # -----------------------------------------------------------------------
    # Read file
    # -----------------------------------------------------------------------
    df = _read_file(
        file_type, path, sha256=sha256, recipe_name=recipe_name, encoding=encoding
    )

    # -----------------------------------------------------------------------
    # Validate item-id column exists
    # -----------------------------------------------------------------------
    if item_id_col not in df.columns:
        raise ValueError(
            f"item_id_column {item_id_col!r} not found in file {path!r}; "
            f"available columns: {list(df.columns)}"
        )

    # -----------------------------------------------------------------------
    # Drop rows with null/empty item-id — detect BEFORE str coercion so that
    # items literally named the string "nan" are preserved as real ids.
    #
    # CSV reads use keep_default_na=False so empty cells arrive as empty
    # strings (not NaN).  Parquet / HTTP reads may still produce genuine NaN.
    # We treat both as "no item id".
    # -----------------------------------------------------------------------
    null_mask = df[item_id_col].isna() | (df[item_id_col].astype(str).str.strip() == "")
    # Before the null rows go, which is what ``ids_to_str`` reads.
    item_ids = ids_to_str(df[item_id_col])
    null_count = int(null_mask.sum())
    if null_count > 0:
        logger.warning(
            "metadata_null_item_ids_dropped",
            path=path,
            drop_count=null_count,
        )
        df = df[~null_mask]

    # -----------------------------------------------------------------------
    # Coerce item-id to str (after null removal — preserves literal "nan")
    # -----------------------------------------------------------------------
    df[item_id_col] = item_ids[~null_mask]

    # -----------------------------------------------------------------------
    # Validate / fill requested fields
    # -----------------------------------------------------------------------
    missing_fields = [f for f in fields if f not in df.columns]
    if missing_fields:
        if on_field_missing == "error":
            raise ValueError(
                f"fields {missing_fields} not found in file {path!r}; "
                f"available columns: {list(df.columns)}"
            )
        # null mode: add missing columns filled with pd.NA
        for col in missing_fields:
            df[col] = pd.NA
            logger.warning(
                "metadata_field_missing_filled_null",
                path=path,
                field=col,
            )

    # -----------------------------------------------------------------------
    # Select and reorder to exactly *fields*, then set index
    # -----------------------------------------------------------------------
    df = df[[item_id_col, *fields]].copy()
    # Drop duplicate item-ids before set_index — a non-unique index turns
    # df.loc[item_id] from a Series into a DataFrame slice, which would
    # silently corrupt the metadata index built later by build_metadata_index.
    dup_count = int(df[item_id_col].duplicated().sum())
    if dup_count > 0:
        logger.warning(
            "metadata_duplicate_item_ids_dropped",
            path=path,
            drop_count=dup_count,
        )
        df = df.drop_duplicates(subset=[item_id_col], keep="first")
    df = df.set_index(item_id_col)
    df.index.name = item_id_col

    logger.info(
        "metadata_loaded",
        path=path,
        n_items=len(df),
        fields=fields,
        item_id_column=item_id_col,
    )
    return df


def build_metadata_index(
    df: pd.DataFrame,
    deny_set: frozenset[str] | None = None,
    on_row_error: Callable[[], None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Convert a metadata DataFrame into a pre-flattened dict for O(1) lookups.

    This function is called once at model-load time (in the watcher's
    ``_build_entry``) so that ``/v1/recipes/{name}:recommend`` and
    ``:recommend-related`` can perform an O(1) dict ``.get()`` per recommended
    item rather than an O(n) DataFrame index lookup followed by row
    serialisation.

    Parameters
    ----------
    df:
        DataFrame returned by :func:`load_item_metadata` — indexed by
        string item_id, columns are the metadata fields.
    deny_set:
        Optional set of **lowercase** field names to strip from every
        per-item dict.  Filtering is applied here once rather than on
        every request.  Pass ``frozenset(s.lower() for s in deny_list)``
        (the same normalisation used in :func:`~recotem.serving.routes.make_router`).
    on_row_error:
        Optional zero-argument callback invoked once per row that raises
        an unexpected exception during flattening (e.g. ``AttributeError``
        from a non-unique index returning a DataFrame slice instead of a
        Series, or ``TypeError`` from a non-string column name that
        bypasses the ``isinstance`` guard).  Callers pass this to increment
        a Prometheus counter without coupling this module to the serving
        layer directly.  The row is skipped and processing continues.

    Returns
    -------
    dict[str, dict[str, Any]]
        ``{item_id: {field: value, ...}, ...}`` where:

        - ``item_id`` is the string index value (already str-coerced by
          :func:`load_item_metadata`).
        - Duplicate item_ids are not possible here because
          :func:`load_item_metadata` already drops them (first-wins).
        - ``float NaN`` values are replaced by ``None`` so the dict is
          safe to pass directly to ``json.dumps`` or Pydantic's
          ``model_construct``.
        - Fields whose lowercased name appears in *deny_set* are omitted.
        - Non-string column names are omitted defensively.
    """
    _deny: frozenset[str] = deny_set or frozenset()

    # Build the raw dict at C-level speed (~100× faster than iterrows for
    # large catalogues — iterrows creates a pandas Series per row; to_dict
    # with orient="index" materialises all rows in one vectorised pass).
    raw: dict[Any, dict[str, Any]] = df.to_dict(orient="index")

    index: dict[str, dict[str, Any]] = {}
    for item_id, row in raw.items():
        try:
            item_dict: dict[str, Any] = {}
            for col, val in row.items():
                if not isinstance(col, str):
                    continue
                if col.lower() in _deny:
                    continue
                # Convert float NaN to None for JSON-safety.  Pandas uses float
                # NaN for missing values even in object-typed columns; standard
                # json.dumps raises on NaN by default (or silently emits 'NaN'
                # which is not valid JSON).
                if isinstance(val, float) and math.isnan(val):
                    val = None
                item_dict[col] = val
            index[str(item_id)] = item_dict
        except (MemoryError, RecursionError):
            raise
        except Exception as exc:
            # Unexpected per-row error (e.g. AttributeError from a non-unique
            # index, TypeError from a non-string column name).  Skip the row
            # and invoke the caller's counter callback so the issue is
            # observable in metrics without coupling this module to serving.
            if on_row_error is not None:
                on_row_error()
            logger.warning(
                "metadata_index_row_error",
                item_id=str(item_id),
                exc_type=type(exc).__name__,
                error=str(exc)[:200],
            )

    logger.debug(
        "metadata_index_built",
        n_items=len(index),
        deny_fields=len(_deny),
    )
    return index


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _read_file(
    file_type: str,
    path: str,
    *,
    sha256: str | None = None,
    recipe_name: str | None = None,
    encoding: str = "utf-8",
) -> pd.DataFrame:
    """Read a CSV or Parquet file via fsspec/pandas.

    For HTTP/HTTPS paths and for any path with a ``sha256`` pin, the bytes
    are read fully into memory and content-verified before parsing — this is
    the only place where the documented integrity / byte-cap / redirect
    controls apply to item metadata.

    Parameters
    ----------
    recipe_name:
        Optional recipe name forwarded to the HTTP fetcher's ``log_context``
        so that redirect/cap log events are correlated with the loading recipe.
    """
    if file_type not in {"parquet", "csv"}:
        raise ValueError(
            f"unsupported metadata file type {file_type!r}; expected 'csv' or 'parquet'"
        )

    scheme = urlparse(path).scheme.lower()
    safe_path = redact_url_userinfo(path)

    if scheme in NETWORK_SCHEMES:
        _log_ctx: dict[str, str] = {}
        if recipe_name is not None:
            _log_ctx["recipe"] = recipe_name
        try:
            data = fetch_http_bytes(
                path,
                timeout=get_http_timeout_seconds(),
                max_bytes=get_max_download_bytes(),
                log_event="metadata_source",
                log_context=_log_ctx if _log_ctx else None,
            )
        except HttpFetchError as exc:
            raise MetadataError(
                f"failed to fetch metadata file {safe_path!r}: {exc}",
                cause="http_fetch",
            ) from exc
        if sha256 is not None:
            try:
                verify_sha256(data, sha256)
            except HttpFetchError as exc:
                raise MetadataError(
                    f"metadata sha256 verification failed for {safe_path!r}: {exc}",
                    cause="http_fetch",
                ) from exc
        return _parse_bytes(file_type, data, safe_path, encoding)

    # Enforce RECOTEM_MAX_DOWNLOAD_BYTES on local and object-store paths before
    # reading any bytes.  HTTP/HTTPS paths are already capped during streaming
    # fetch above; check_size_cap skips them automatically.
    try:
        check_size_cap(path, cap=get_max_download_bytes(), label=file_type.upper())
    except SizeCapExceededError as exc:
        raise MetadataError(str(exc), cause="io") from exc
    except SizeCapProbeError as exc:
        raise MetadataError(f"size probe failed: {exc}", cause="io") from exc

    if sha256 is not None:
        cap = get_max_download_bytes()
        try:
            import fsspec

            with fsspec.open(path, "rb") as fh:
                data = fh.read(cap + 1)
        except (MemoryError, RecursionError):
            raise
        except Exception as exc:
            raise MetadataError(
                f"failed to read metadata file {safe_path!r}: {exc}",
                cause="io",
            ) from exc
        if len(data) > cap:
            raise MetadataError(
                f"item metadata file '{safe_path}' exceeds RECOTEM_MAX_DOWNLOAD_BYTES "
                f"({cap}) — increase the cap or split the file.",
                cause="io",
            )
        try:
            verify_sha256(data, sha256)
        except HttpFetchError as exc:
            # ``from None`` is deliberate, and mirrors ``datasource/csv.py``'s
            # ``_verify_sha256(..., network=False)``.  ``verify_sha256`` is
            # shared with the HTTP fetcher and signals with an
            # ``HttpFetchError``, but this branch is the *non-network* path --
            # nothing spoke HTTP and none of the ``RECOTEM_HTTP_*`` knobs
            # apply.  ``_map_exception_to_exit`` walks ``__cause__`` for
            # ``HttpFetchError``, so chaining would report exit 7 for a
            # permanent content mismatch on a local / object-store file, while
            # the identical mismatch on ``source.sha256`` reports 3.  Exit 7 is
            # the code ``https://recotem.org/2.2/docs/deployment/kubernetes.html`` marks "Retry", so a CronJob
            # would retry a file whose bytes will never match.
            raise MetadataError(
                f"metadata sha256 verification failed for {safe_path!r}: {exc}",
                cause="integrity",
            ) from None
        return _parse_bytes(file_type, data, safe_path, encoding)

    # Non-sha256 non-network path: read fully into memory via fh.read(cap+1) so
    # the byte cap is enforced as a second line of defence after check_size_cap.
    # This prevents OOM when the stat-based probe is unavailable (e.g. s3://
    # with HeadObject denied but GetObject permitted).
    cap = get_max_download_bytes()
    try:
        import fsspec  # noqa: PLC0415

        with fsspec.open(path, "rb") as fh:
            raw_bytes = fh.read(cap + 1)
    except (MemoryError, RecursionError):
        raise
    except Exception as exc:
        raise MetadataError(
            f"failed to read {file_type} file {safe_path!r}: {exc}",
            cause="io",
        ) from exc
    if len(raw_bytes) > cap:
        raise MetadataError(
            f"item metadata file '{safe_path}' exceeds RECOTEM_MAX_DOWNLOAD_BYTES "
            f"({cap}) — increase the cap or split the file.",
            cause="io",
        )
    return _parse_bytes(file_type, raw_bytes, safe_path, encoding)


def _parse_bytes(
    file_type: str, data: bytes, safe_path: str, encoding: str
) -> pd.DataFrame:
    """Parse already-fetched bytes as CSV or Parquet."""
    if file_type == "parquet":
        try:
            return pd.read_parquet(BytesIO(data))
        except (MemoryError, RecursionError):
            raise
        except Exception as exc:
            raise MetadataError(
                f"failed to parse parquet file {safe_path!r}: {exc}",
                cause="parse",
            ) from exc
    try:
        # keep_default_na=False: see comment in _read_file above.
        return pd.read_csv(
            BytesIO(data), dtype=str, keep_default_na=False, encoding=encoding
        )
    except (MemoryError, RecursionError):
        raise
    except Exception as exc:
        raise MetadataError(
            f"failed to parse csv file {safe_path!r}: {exc}",
            cause="parse",
        ) from exc
