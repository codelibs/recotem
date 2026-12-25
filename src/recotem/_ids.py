"""String coercion for user and item ids, shared by training and metadata.

A plain ``astype(str)`` spells numeric ids in ways no client sends: a float
column (pandas loads an integer column holding a null as float64) gives
``"1.0"``, and a decimal column (BigQuery or Parquet NUMERIC) gives
``"507.000000000"``.  Integral floats and decimals are spelled as integers.

Interactions, feature tables and item metadata all come through here, so ids
keep matching each other whichever source each one was read from.  Every value
is spelled on its own: one row never changes how another is written.
"""

from __future__ import annotations

from decimal import Decimal

import pandas as pd
import structlog

logger = structlog.get_logger(__name__)

# float64 holds every integer exactly only below this.
_MAX_EXACT_INT = 2**53


def ids_to_str(ids: pd.Series) -> pd.Series:
    """Return *ids* as ``str`` objects, spelling whole numbers as integers.

    Missing values stay missing.

    Numpy object dtype rather than pandas' Arrow strings: irspack passes ids
    through ``numpy.shuffle``, which cannot shuffle an ``ArrowStringArray``.
    """
    out = ids.astype(str).astype(object)
    if pd.api.types.infer_dtype(ids, skipna=True) not in (
        "floating",
        "mixed-integer-float",
        "decimal",
    ):
        return out

    rewritten = too_large = False
    spelled = []
    for value, text in zip(ids[ids.notna()], out[ids.notna()], strict=True):
        if isinstance(value, Decimal):
            # Not ``normalize()``: it rounds to the context's 28 digits.
            new = format(value, "f")
            if "." in new:
                new = new.rstrip("0").rstrip(".")
            rewritten |= new != text
        elif not float(value).is_integer():
            new = text
        elif abs(value) >= _MAX_EXACT_INT:
            new, too_large = text, True
        else:
            new = str(int(value))
            rewritten |= new != text
        spelled.append(new)

    if too_large:
        logger.warning(
            "id_column_precision_lost",
            column=ids.name,
            hint="integer ids this large are rounded when read as floating "
            "point; make the column a string in the source data",
        )
    if rewritten:
        out[ids.notna()] = spelled
        logger.warning("id_column_rewritten_as_integers", column=ids.name)
    return out
