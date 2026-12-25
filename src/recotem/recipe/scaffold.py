"""Build the starter recipe that ``recotem init`` writes from a local CSV.

The recipe has to get through ``recotem train`` unedited, so beyond the column
names this reads the data for what would otherwise stop the first run: the unit
of a numeric timestamp, ``cutoff`` against the number of items, and
``heldout_ratio`` against the depth of the deepest user history.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
import yaml

from recotem.datasource.base import DataSourceError, FetchContext
from recotem.datasource.csv import CSVConfig, CSVSource, infer_compression
from recotem.recipe.errors import RecipeError

# Compared against the column name lower-cased, with punctuation removed.
_COMMON_NAMES: dict[str, frozenset[str]] = {
    "user": frozenset({"userid", "user", "uid", "customerid", "visitorid", "memberid"}),
    "item": frozenset(
        {"itemid", "item", "iid", "productid", "movieid", "contentid", "articleid"}
    ),
    "time": frozenset(
        {
            "timestamp",
            "time",
            "datetime",
            "date",
            "ts",
            "createdat",
            "eventtime",
            "eventtimestamp",
        }
    ),
}

_HEADER = """\
# Starter recipe written by `recotem init`.
# Relative paths are resolved from the directory `recotem train` runs in,
# not from the directory this file is in.
# All fields: https://recotem.org/2.2/docs/recipe-reference.html
"""


@dataclass(frozen=True)
class StarterRecipe:
    """A rendered recipe and what was decided while building it."""

    name: str
    text: str
    user_column: str
    item_column: str
    time_column: str | None
    time_unit: str | None
    notes: list[str]


def build_starter_recipe(
    csv_path: str,
    *,
    user_column: str | None = None,
    item_column: str | None = None,
    time_column: str | None = None,
) -> StarterRecipe:
    """Read the CSV at *csv_path* and render a recipe that trains on it.

    Raises
    ------
    DataSourceError
        If the file cannot be read, a required column cannot be chosen, or the
        data cannot be trained on.
    RecipeError
        If the path or a column name cannot be written in a recipe, or two
        roles name the same column.
    """
    source_path = _recipe_path(csv_path)
    columns = _read_header(source_path)

    given = {"user": user_column, "item": item_column, "time": time_column}
    chosen: dict[str, str] = {}
    for role, column in given.items():
        if column is None:
            continue
        if column not in columns:
            raise DataSourceError(
                f"column {column!r} passed to --{role}-column is not in "
                f"{csv_path!r}; columns found: {columns}"
            )
        if column in chosen.values():
            raise RecipeError(
                f"column {column!r} is passed for more than one of --user-column, "
                "--item-column and --time-column."
            )
        chosen[role] = column

    notes: list[str] = []
    for role, names in _COMMON_NAMES.items():
        if role in chosen:
            continue
        matches = [
            c
            for c in columns
            if re.sub(r"[^a-z0-9]", "", c.lower()) in names and c not in chosen.values()
        ]
        if len(matches) == 1:
            chosen[role] = matches[0]
        elif role != "time":
            problem = f"several look like it: {matches}" if matches else "none match"
            raise DataSourceError(
                f"cannot tell which column of {csv_path!r} holds the {role} ids "
                f"({problem}). Columns found: {columns}. Pass --{role}-column NAME."
            )
        elif matches:
            notes.append(
                f"several columns look like timestamps {matches}; none is used. "
                "Pass --time-column NAME to use one."
            )

    for column in chosen.values():
        _reject_env_reference(column, f"column name {column!r}")

    df = CSVSource(CSVConfig(path=source_path)).fetch(
        FetchContext(
            recipe_name="init",
            run_id="init",
            extra={
                "user_column": chosen["user"],
                "item_column": chosen["item"],
                "time_column": chosen.get("time"),
            },
        )
    )
    df = df.dropna(subset=[chosen["user"], chosen["item"]])
    if df.empty:
        raise DataSourceError(
            f"{csv_path!r} has no row with both a user id and an item id."
        )

    pairs = df.drop_duplicates(subset=[chosen["user"], chosen["item"]])
    deepest = int(pairs.groupby(chosen["user"]).size().max())
    if deepest < 2:
        raise DataSourceError(
            f"no user in {csv_path!r} has two different items, so training has "
            "nothing to hold out for evaluation."
        )

    time_unit = None
    if "time" in chosen:
        try:
            time_unit = _time_unit(df[chosen["time"]])
        except (ValueError, TypeError, OverflowError) as exc:
            column = chosen.pop("time")
            if time_column is not None:
                raise DataSourceError(
                    f"column {column!r} cannot be read as timestamps: {exc}"
                ) from exc
            notes.append(
                f"column {column!r} could not be read as timestamps and is not "
                "used. Pass --time-column NAME to use another."
            )

    name = _recipe_name(csv_path)
    schema = {"user_column": chosen["user"], "item_column": chosen["item"]}
    if "time" in chosen:
        schema["time_column"] = chosen["time"]
        if time_unit is not None:
            schema["time_unit"] = time_unit
    recipe = {
        "name": name,
        "source": {"type": "csv", "path": source_path},
        "schema": schema,
        "training": {
            "algorithms": ["IALS", "CosineKNN", "TopPop"],
            "metric": "ndcg",
            "cutoff": min(20, int(df[chosen["item"]].nunique())),
            "n_trials": 20,
            "split": {
                "scheme": "time_user" if "time" in chosen else "random",
                # irspack holds out floor(n * ratio) items per user.
                "heldout_ratio": 0.2
                if deepest >= 5
                else math.ceil(100 / deepest) / 100,
            },
        },
        "output": {"path": f"./artifacts/{name}.recotem"},
    }
    body = yaml.safe_dump(
        recipe, sort_keys=False, allow_unicode=True, width=float("inf")
    )
    return StarterRecipe(
        name=name,
        text=_HEADER + body,
        user_column=chosen["user"],
        item_column=chosen["item"],
        time_column=chosen.get("time"),
        time_unit=time_unit,
        notes=notes,
    )


def _recipe_path(csv_path: str) -> str:
    """Spell *csv_path* so that a recipe reads it back as this local file."""
    _reject_env_reference(csv_path, f"path {csv_path!r}")
    if "::" in csv_path:
        raise RecipeError(
            f"path {csv_path!r} contains '::', which a recipe does not accept. "
            "Rename the file."
        )
    # The loader takes "a:b.csv" for a URI scheme and fsspec expands a leading
    # "~"; "./" keeps both as plain file names.
    if urlparse(csv_path).scheme or csv_path.startswith("~"):
        return f"./{csv_path}"
    return csv_path


def _reject_env_reference(value: str, what: str) -> None:
    # A recipe has no way to escape "${...}".
    if "${" in value:
        raise RecipeError(
            f"{what} contains '${{', which a recipe reads as an environment "
            "variable. Rename it."
        )


def _read_header(path: str) -> list[str]:
    try:
        header = pd.read_csv(path, nrows=0, compression=infer_compression(path))
    except (MemoryError, RecursionError):
        raise
    except Exception as exc:
        raise DataSourceError(
            f"Failed to read the CSV header from {path!r}: {exc}"
        ) from exc
    return [str(c) for c in header.columns]


def _time_unit(values: pd.Series) -> str | None:
    """Return ``schema.time_unit`` for *values*, checking that they convert.

    ``None`` for text timestamps, which need no unit.
    """
    values = values.dropna()
    if values.empty:
        raise ValueError("the column is empty")
    unit = None
    if pd.api.types.is_numeric_dtype(values):
        # Present-day Unix times are about 1.7e9 s, 1.7e12 ms, 1.7e15 us.
        largest = values.abs().max()
        unit = next(
            (
                u
                for u, limit in (("s", 1e11), ("ms", 1e14), ("us", 1e17))
                if largest < limit
            ),
            "ns",
        )
    pd.to_datetime(values, unit=unit, utc=True)
    return unit


def _recipe_name(csv_path: str) -> str:
    """Make a legal recipe name out of the CSV file name."""
    stem = re.sub(
        r"(\.csv)?(\.(gz|bz2|zip|xz|zst))?$", "", Path(csv_path).name, flags=re.I
    )
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_-")[:64]
    return name or "recommender"
