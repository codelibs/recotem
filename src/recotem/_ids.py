"""String coercion for user and item ids, shared by training and metadata.

pandas loads an integer column that holds a null as float64, so a plain
``astype(str)`` turns every id into ``"1.0"``.  Only a column that holds a null
is rewritten, since only that can have been widened.  A source that really
stores ``1.0`` and also holds a null cannot be told apart and is rewritten too,
so every rewrite is logged.
"""

from __future__ import annotations

import pandas as pd
import structlog

logger = structlog.get_logger(__name__)

# float64 holds every integer exactly only below this.
_MAX_EXACT_INT = 2**53


def ids_to_str(ids: pd.Series) -> pd.Series:
    """Return *ids* as ``str`` objects, undoing the int-to-float widening.

    Pass the column before its null rows are dropped.

    Numpy object dtype rather than pandas' Arrow strings: irspack passes ids
    through ``numpy.shuffle``, which cannot shuffle an ``ArrowStringArray``.
    """
    out = ids.astype(str).astype(object)
    present = ids.notna()
    if present.all() or pd.api.types.infer_dtype(ids, skipna=True) not in (
        "floating",
        "mixed-integer-float",
    ):
        return out
    values = ids[present].astype("float64")
    if not (values == values.round()).all():
        return out
    if (values.abs() >= _MAX_EXACT_INT).any():
        logger.warning(
            "id_column_precision_lost",
            column=ids.name,
            hint="integer ids this large were already rounded when read as float; "
            "cast the column to a string in the source",
        )
        return out
    out[present] = values.astype("int64").astype(str)
    logger.warning("id_column_rewritten_as_integers", column=ids.name)
    return out
