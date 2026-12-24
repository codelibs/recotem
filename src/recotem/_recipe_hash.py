"""Canonical recipe hashing, in a neutral home both sub-packages can import.

``training/`` writes ``recipe_hash`` into every artifact header and
``serving/`` compares it against the recipe it is about to serve under, so the
function has to be reachable from both. ``training/`` and ``serving/`` never
import each other (see CLAUDE.md), which is why this lives at the top level
alongside ``_idmap``, ``_features``, ``_irspack_compat`` and
``_artifact_identity``.

``training.pipeline`` re-exports the three names under their original private
spellings, so nothing that already imports them from there has to change.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
from typing import Any

from recotem.recipe.models import Recipe


def normalize_paths_for_hash(obj: Any) -> Any:
    """Recursively convert Path-like objects to POSIX strings for stable hashing.

    ``pathlib.Path`` (and its subclasses such as ``PurePosixPath`` and
    ``PureWindowsPath``) serialise via ``str()`` to an OS-dependent
    representation: POSIX gives ``/data/foo`` while Windows gives
    ``\\data\\foo``.  Using ``Path.as_posix()`` normalises to the forward-
    slash form on every platform so the same recipe always produces the same
    hash regardless of where :func:`compute_recipe_hash` is called.
    """
    if isinstance(obj, pathlib.PurePath):
        return obj.as_posix()
    if isinstance(obj, dict):
        return {k: normalize_paths_for_hash(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [normalize_paths_for_hash(v) for v in obj]
    return obj


def json_default_for_hash(obj: Any) -> Any:
    """Custom JSON default serialiser for :func:`compute_recipe_hash`.

    Converts ``pathlib.PurePath`` to a POSIX string before falling back to
    ``str()`` for any other non-serialisable type.  This keeps the same
    safety net as a plain ``default=str`` while guaranteeing that Paths are
    never serialised with an OS-dependent separator.
    """
    if isinstance(obj, pathlib.PurePath):
        return obj.as_posix()
    return str(obj)


def _drop_spending_limits(raw: dict[str, Any]) -> None:
    """Remove BigQuery byte limits from every source in a dumped recipe.

    A limit on what a query may cost cannot change the model it produces, and
    hashing it would flag every artifact trained before the key was set.
    """
    features = raw.get("features") or {}
    sources = [raw.get("source")]
    sources += [side.get("source") for side in features.values() if side]
    for source in sources:
        if isinstance(source, dict) and source.get("type") == "bigquery":
            source.pop("maximum_bytes_billed", None)


def compute_recipe_hash(recipe: Recipe) -> str:
    """Return a SHA-256 hex digest of the recipe's canonical YAML serialization.

    Uses pydantic's ``model_dump`` -> sorted JSON to get a stable canonical
    form.  No secrets are included (recipe YAML should never contain secrets).

    Path normalisation: any ``pathlib.PurePath`` (including ``PureWindowsPath``)
    found in the dump is converted to a POSIX forward-slash string via
    ``as_posix()`` so the hash is identical on POSIX and Windows hosts given
    the same recipe content.
    """
    raw = recipe.model_dump(mode="json", by_alias=False)
    _drop_spending_limits(raw)
    # A serving-only setting: it cannot change the model, so hashing it would
    # ask for a retrain that changes nothing.
    raw.pop("on_unknown_user", None)
    # An unset optional key added after artifacts were already in the field is
    # left out, so that existing recipes keep their hash.
    if raw["schema_"]["weight_column"] is None:
        del raw["schema_"]["weight_column"]
    # ``item_metadata.encoding`` is newer than artifacts already in service:
    # leaving it out while unset keeps their recipe_hash matching.
    metadata = raw.get("item_metadata")
    if metadata and metadata.get("encoding") is None:
        metadata.pop("encoding", None)
    normalised = normalize_paths_for_hash(raw)
    canonical = json.dumps(
        normalised,
        sort_keys=True,
        separators=(",", ":"),
        default=json_default_for_hash,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()
