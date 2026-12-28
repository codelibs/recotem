"""Main training pipeline.

Public entry point: ``run_training(recipe, *, key_ring, signing_key,
write_artifact_fn=None) -> TrainResult``

Orchestrates:
  fetch -> cleanse -> split -> search -> train-final -> artifact-write

All domain errors are subclasses of ``TrainingError`` (exit 4), except for
``MinDataViolation`` which carries ``code="min_data_violation"``.
"""

from __future__ import annotations

import copy
import re
import urllib.parse
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

# NOTE: importing the recotem.training package applies the IPython stub
# required by irspack's transitive fastprogress dep, so importing irspack
# below is safe in stub-less environments.
import numpy as np
import pandas as pd
import structlog
from irspack import __version__ as irspack_version
from irspack.utils import df_to_sparse

from recotem._exit_codes import _map_exception_to_exit  # shared with cli.py
from recotem._features import FEATURE_STATE_VERSION, state_descriptor
from recotem._ids import ids_to_str
from recotem._recipe_hash import (
    compute_recipe_hash,
    json_default_for_hash,
    normalize_paths_for_hash,
)
from recotem.recipe.errors import RecipeError
from recotem.recipe.models import Recipe
from recotem.training._compat import IDMappedRecommender, suppress_progress_bars
from recotem.training.algorithms import (
    WEIGHT_IGNORING_CLASS_NAMES,
    get_recommender_cls,
    is_feature_capable,
    resolve_algorithm_name,
)
from recotem.training.errors import (
    MinDataViolation,
    TrainingError,
)
from recotem.training.evaluate import build_evaluator
from recotem.training.features import (
    FeatureTables,
    encode_for_axis,
    load_feature_tables,
)
from recotem.training.progress import ProgressReporter
from recotem.training.search import (
    SearchResult,
    _construct,
    is_feature_ridge_failure,
    run_search,
)
from recotem.training.split import split_interactions
from recotem.version import __version__ as recotem_version

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Public result type
# ---------------------------------------------------------------------------


class TrainResult:
    """Outcome of a successful ``run_training`` call."""

    __slots__ = (
        "recipe_name",
        "run_id",
        "artifact_path",
        "best_class",
        "best_params",
        "best_score",
        "metric",
        "cutoff",
        "trained_at",
        "header",
        "kid",
        "trials",
    )

    def __init__(
        self,
        *,
        recipe_name: str,
        run_id: str,
        artifact_path: str,
        best_class: str,
        best_params: dict[str, Any],
        best_score: float,
        metric: str,
        cutoff: int,
        trained_at: str,
        header: dict[str, Any],
        kid: str,
        trials: int,
    ) -> None:
        self.recipe_name = recipe_name
        self.run_id = run_id
        self.artifact_path = artifact_path
        self.best_class = best_class
        self.best_params = best_params
        self.best_score = best_score
        self.metric = metric
        self.cutoff = cutoff
        self.trained_at = trained_at
        self.header = header
        self.kid = kid
        self.trials = trials


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def run_training(
    recipe: Recipe,
    *,
    key_ring: Any | None = None,
    signing_key: str | None = None,
    write_artifact_fn: Callable | None = None,
    quiet: bool = False,
    verbose: bool = False,
    run_id: str | None = None,
    no_lock: bool = False,
    fail_on_busy: bool = False,
    lock_timeout: float = 0.0,
    dev_allow_unsigned: bool = False,
) -> TrainResult | None:
    """Orchestrate the full training pipeline for *recipe*.

    Parameters
    ----------
    recipe:
        Validated ``Recipe`` object (from ``recotem.recipe``).
    key_ring:
        ``recotem.artifact.signing.KeyRing`` instance used for artifact
        signing.  When ``None`` and ``dev_allow_unsigned=False``, the function
        constructs one from ``RECOTEM_SIGNING_KEYS``.  When
        ``dev_allow_unsigned=True``, an in-memory deterministic key is used.
    signing_key:
        The active signing key identifier (first key in ``key_ring``).
        When ``None``, defaults to ``key_ring.active_kid``.
    write_artifact_fn:
        Callable with signature
        ``(payload_obj, header_dict, key_ring, fs_path, *, versioning) -> str``.
        Defaults to ``recotem.artifact.io.write_artifact``.
    quiet, verbose:
        Progress reporting flags passed through to ``ProgressReporter``.
    run_id:
        Opaque run identifier; auto-generated if not provided.
    no_lock:
        Skip per-recipe file lock acquisition (matches ``--no-lock``).
    fail_on_busy:
        Raise ``LockContestedError`` when the lock is held instead of
        gracefully returning ``None``.  Ignored when ``no_lock=True``.
    lock_timeout:
        Seconds to wait for the per-recipe lock before failing.  ``0.0``
        (default) = non-blocking immediate failure.  ``-1`` = wait
        indefinitely.  Positive values poll until the deadline, then raise
        ``LockTimeoutError`` (a subclass of ``LockContestedError``).
        Ignored when ``no_lock=True``.
    dev_allow_unsigned:
        Build artifacts using an in-memory dev signing key when no signing
        key is configured.  Spec-mandated guardrails are enforced by the
        CLI before this is reached.

    Returns
    -------
    TrainResult on success.
    ``None`` when the recipe lock is held by another process and
    ``fail_on_busy`` is False (gracefully skipped).

    Raises
    ------
    TrainingError (and subclasses):
        Any training-time failure.  The CLI maps these to exit 4.
    """
    if run_id is None:
        run_id = uuid.uuid4().hex[:12]

    # irspack's early-stopping recommenders draw a fastprogress bar straight
    # onto stdout, and fastprogress's own TTY guard is broken (see
    # ``suppress_progress_bars``), so a redirected run captures nothing but
    # bar frames.  Applied at the single public entry point rather than in
    # the CLI so library callers of run_training() get the same behaviour.
    suppress_progress_bars(quiet=quiet)

    # Hoist resolved kid into outer scope so the except block can include it
    # in the train_error event even when the failure happens inside the lock.
    _resolved_kid: str | None = signing_key  # may stay None if key_ring fails

    # Shared metrics holder.  ``_run_training_locked`` writes
    # ``recipe_hash`` / ``n_rows`` / ``n_users`` / ``n_items`` here as soon
    # as they are known so the outer ``except`` can surface them in
    # ``train_error`` even when the failure happens mid-pipeline (SIEM
    # rules can correlate a partial-failure event to the recipe version
    # that produced it without joining against the artifact header).
    _train_metrics: dict[str, Any] = {}

    try:
        # Resolve KeyRing if the caller didn't pass one.
        if key_ring is None:
            from recotem.artifact.signing import KeyRing  # noqa: PLC0415

            if dev_allow_unsigned:
                key_ring = KeyRing("dev:" + ("0" * 64))
            else:
                import os  # noqa: PLC0415

                raw = os.environ.get("RECOTEM_SIGNING_KEYS", "").strip()
                if not raw:
                    raise TrainingError(
                        "RECOTEM_SIGNING_KEYS is not set.  Run "
                        "`recotem keygen --type signing` to generate one, or "
                        "pass --dev-allow-unsigned for local development.",
                        code="signing_key_missing",
                    )
                key_ring = KeyRing(raw)
        if signing_key is None:
            signing_key = key_ring.active_kid
        _resolved_kid = signing_key

        # Acquire the per-recipe lock unless suppressed.
        if no_lock:
            return _run_training_locked(
                recipe=recipe,
                key_ring=key_ring,
                signing_key=signing_key,
                write_artifact_fn=write_artifact_fn,
                quiet=quiet,
                verbose=verbose,
                run_id=run_id,
                metrics_holder=_train_metrics,
            )
        from recotem.training.lock import recipe_lock  # noqa: PLC0415

        with recipe_lock(
            recipe.output.path,
            fail_on_busy=fail_on_busy,
            timeout=lock_timeout,
        ) as acquired:
            if not acquired:
                logger.info(
                    "recipe_lock_contended_skipping",
                    recipe=recipe.name,
                    run_id=run_id,
                )
                return None
            return _run_training_locked(
                recipe=recipe,
                key_ring=key_ring,
                signing_key=signing_key,
                write_artifact_fn=write_artifact_fn,
                quiet=quiet,
                verbose=verbose,
                run_id=run_id,
                metrics_holder=_train_metrics,
            )
    except Exception as exc:
        # Canonical end-of-train marker for failure path.  Library callers
        # of run_training() get this event regardless of whether they wrap
        # the call themselves; pairs with the train_done event emitted
        # inside _run_training_locked on success.
        # For domain errors (TrainingError subclasses), use the declared code.
        # For unexpected non-domain errors (KeyError, AttributeError, etc.),
        # emit code="internal_error" so operators can distinguish bugs from
        # expected failure modes when alerting on the code field.
        # ``code`` is read only when a recotem class declares it — see
        # _recotem_error_code for why the attribute cannot simply be
        # ``getattr``-ed off any exception.
        declared_code = _recotem_error_code(exc)
        if declared_code:
            error_code = declared_code
        elif isinstance(exc, TrainingError):
            error_code = "training_error"
        else:
            error_code = "internal_error"

        exit_code = _map_exception_to_exit(exc)

        # Build extra diagnostic fields for specific error types.
        extra: dict[str, Any] = {}
        if isinstance(exc, MinDataViolation):
            for attr in (
                "n_rows",
                "n_users",
                "n_items",
                "min_rows",
                "min_users",
                "min_items",
            ):
                val = getattr(exc, attr, None)
                if val is not None:
                    extra[attr] = val

        # Include kid if it was resolved before the failure; omit if unknown
        # (e.g. signing_key_missing error fires before KeyRing is built).
        if _resolved_kid is not None:
            extra["kid"] = _resolved_kid

        # Include any partial metrics gathered before the failure.  The keys
        # are populated incrementally by ``_run_training_locked`` so a failure
        # in (say) the search step still yields recipe_hash / n_rows for
        # downstream alerting.
        for metric_key in ("recipe_hash", "n_rows", "n_users", "n_items"):
            if metric_key in _train_metrics:
                extra.setdefault(metric_key, _train_metrics[metric_key])

        # For unexpected non-domain errors attach the stacktrace via
        # ``exc_info=True`` so Sentry / DataDog can group on the underlying
        # exception type.  For declared domain errors the user-facing
        # message in the ``error`` field is sufficient — the stacktrace
        # would be noise.  Using ``logger.error(exc_info=...)`` keeps the
        # event on the same logger method so structured-log captures and
        # spy_logger.error.call_args_list-style tests continue to find it.
        logger.error(
            "train_error",
            name=recipe.name,
            run_id=run_id,
            error=str(exc),
            code=error_code,
            exit_code=exit_code,
            trained_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            exc_info=(error_code == "internal_error"),
            **extra,
        )
        raise


def _run_training_locked(
    *,
    recipe: Recipe,
    key_ring: Any,
    signing_key: str,
    write_artifact_fn: Callable | None,
    quiet: bool,
    verbose: bool,
    run_id: str,
    metrics_holder: dict[str, Any] | None = None,
) -> TrainResult:
    """Inner pipeline body — runs while the per-recipe lock is held.

    ``metrics_holder`` is an optional mutable dict that the function fills
    in as soon as values become available (``recipe_hash`` after step 1,
    ``n_rows`` / ``n_users`` / ``n_items`` after step 3).  Used by the
    outer ``run_training`` to surface partial context in ``train_error``.
    """
    bound_logger = logger.bind(recipe=recipe.name, run_id=run_id)
    bound_logger.info("training_started")

    if write_artifact_fn is None:
        from recotem.artifact.io import write_artifact  # noqa: PLC0415

        write_artifact_fn = write_artifact

    # ------------------------------------------------------------------
    # 1. Compute recipe hash (SHA-256 of canonical YAML reserialization).
    #    We do this before any data fetch so the hash reflects config only.
    # ------------------------------------------------------------------
    recipe_hash = _compute_recipe_hash(recipe)
    if metrics_holder is not None:
        metrics_holder["recipe_hash"] = recipe_hash

    # ------------------------------------------------------------------
    # 2. Fetch data via DataSource.
    # ------------------------------------------------------------------
    bound_logger.info("fetching_data")
    df: pd.DataFrame = _fetch_data(recipe, run_id=run_id)
    bound_logger.info("data_fetched", n_rows=len(df))

    # ------------------------------------------------------------------
    # 2.5. Fetch feature tables (feature-aware iALS), if configured.
    #
    #      The fetch + encoder-state build is phase-independent and happens
    #      once here; ``feature_tables`` is then re-encoded onto each
    #      phase's OWN axis labels (search vs. final refit) further down,
    #      because those two phases use different, non-interchangeable
    #      item/user orderings (see encode_for_axis's docstring).
    # ------------------------------------------------------------------
    feature_tables: FeatureTables = load_feature_tables(
        recipe.features, recipe_name=recipe.name, run_id=run_id
    )

    # ------------------------------------------------------------------
    # 3. Cleanse.
    # ------------------------------------------------------------------
    df, drop_count = _cleanse(df, recipe)
    bound_logger.info(
        "data_cleansed",
        n_rows=len(df),
        drop_count=drop_count,
    )

    user_col = recipe.schema_.user_column
    item_col = recipe.schema_.item_column
    time_col = recipe.schema_.time_column
    weight_col = recipe.schema_.weight_column

    n_users = df[user_col].nunique()
    n_items = df[item_col].nunique()
    n_rows = len(df)
    dedup_policy = recipe.cleansing.dedup

    data_stats: dict[str, Any] = {
        "n_rows": n_rows,
        "n_users": n_users,
        "n_items": n_items,
        "drop_count": drop_count,
        "dedup_policy": dedup_policy,
    }

    if metrics_holder is not None:
        metrics_holder["n_rows"] = n_rows
        metrics_holder["n_users"] = n_users
        metrics_holder["n_items"] = n_items

    # ------------------------------------------------------------------
    # 4. Split.
    # ------------------------------------------------------------------
    bound_logger.info("splitting_data")
    # `time_col` is forwarded regardless of split scheme: the column is parsed
    # and validated for every recipe that declares one. `split_interactions`
    # ignores it under `scheme: random` so that stays a uniform-random holdout.
    split_result = split_interactions(
        df,
        user_column=user_col,
        item_column=item_col,
        time_column=time_col,
        split_config=recipe.training.split,
        weight_column=weight_col,
    )
    X_train_full = split_result.X_train_full
    X_val_test = split_result.X_val_test
    val_offset = split_result.val_offset

    # The search metric is computed over exactly these interactions, so their
    # count is what decides whether the winning algorithm was chosen on signal
    # or on noise.  It is recorded rather than thresholded: the shipped
    # examples hold out 12, 60 and 803 interactions, so any cutoff that flags a
    # genuinely unreliable search also flags the tutorials.  See
    # https://recotem.org/2.2/docs/operations.html#choosing-a-model-on-a-small-dataset for how to read it.
    n_heldout_interactions = int(X_val_test.nnz)
    n_heldout_users = int(X_val_test.shape[0])
    data_stats["n_heldout_interactions"] = n_heldout_interactions
    data_stats["n_heldout_users"] = n_heldout_users
    bound_logger.info(
        "split_done",
        val_offset=val_offset,
        n_heldout_interactions=n_heldout_interactions,
        n_heldout_users=n_heldout_users,
    )

    # Encode features onto the SEARCH phase's own axis labels. This matrix
    # must never be reused by the final refit: the final refit's users are in
    # df_to_sparse's sorted order, while here train-only users come before
    # validation users -- a different permutation of the same users. irspack
    # accepts a misordered feature matrix SILENTLY (no shape or value error),
    # so re-encoding per phase is not an optional optimization to skip.
    search_feature_kwargs = encode_for_axis(
        feature_tables,
        item_order=split_result.item_ids,
        user_order=split_result.row_user_ids,
    )

    # ------------------------------------------------------------------
    # 5. Build evaluator.
    # ------------------------------------------------------------------
    evaluator = build_evaluator(
        X_val_test,
        offset=val_offset,
        metric=recipe.training.metric,
        cutoff=recipe.training.cutoff,
    )

    # ------------------------------------------------------------------
    # 6. Search.
    # ------------------------------------------------------------------
    # Resolve all algorithm aliases upfront.
    resolved_algos: list[str] = [
        resolve_algorithm_name(a) for a in recipe.training.algorithms
    ]
    random_seed = recipe.training.split.seed

    unweighted = [a for a in resolved_algos if a in WEIGHT_IGNORING_CLASS_NAMES]
    if weight_col is not None and unweighted:
        bound_logger.warning(
            "weight_column_ignored_by_algorithm",
            weight_column=weight_col,
            algorithms=unweighted,
            hint="these train as if every weight were 1; if one of them wins "
            "the search, the shipped model does not use the weights",
        )

    bound_logger.info(
        "search_started", algorithms=resolved_algos, n_trials=recipe.training.n_trials
    )

    with ProgressReporter(
        n_trials=recipe.training.n_trials,
        recipe_name=recipe.name,
        run_id=run_id,
        quiet=quiet,
        verbose=verbose,
    ) as reporter:
        search_result: SearchResult = run_search(
            algorithms=resolved_algos,
            X_tv_train=X_train_full,
            evaluator=evaluator,
            n_trials=recipe.training.n_trials,
            per_algorithm_trials=recipe.training.per_algorithm_trials,
            per_trial_timeout_seconds=recipe.training.per_trial_timeout_seconds,
            timeout_seconds=recipe.training.timeout_seconds,
            parallelism=recipe.training.parallelism,
            storage_path=recipe.training.storage_path,
            random_seed=random_seed,
            reporter=reporter,
            recipe_name=recipe.name,
            run_id=run_id,
            metric=recipe.training.metric,
            feature_kwargs=search_feature_kwargs,
        )

    bound_logger.info(
        "search_done",
        best_class=search_result.best_class_name,
        best_score=search_result.best_score,
        n_completed=search_result.n_completed,
    )

    # ------------------------------------------------------------------
    # 7. Build full-data sparse matrix and train final model.
    # ------------------------------------------------------------------
    bound_logger.info("training_final_model", recommender=search_result.best_class_name)
    trained_recommender = _train_final(
        df=df,
        user_column=user_col,
        item_column=item_col,
        class_name=search_result.best_class_name,
        best_params=search_result.best_params,
        feature_tables=feature_tables,
        weight_column=weight_col,
    )
    bound_logger.info("final_model_trained")

    # ------------------------------------------------------------------
    # 8. Build artifact header and write.
    # ------------------------------------------------------------------
    trained_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    header_dict: dict[str, Any] = {
        "recipe_name": recipe.name,
        "recipe_hash": recipe_hash,
        "recotem_version": recotem_version,
        "irspack_version": irspack_version,
        "trained_at": trained_at,
        "best_class": search_result.best_class_name,
        "best_params": copy.deepcopy(search_result.best_params),
        "best_score": search_result.best_score,
        "metric": recipe.training.metric,
        "cutoff": recipe.training.cutoff,
        "tuning": {
            "tried_algorithms": search_result.tried_algorithms,
            "n_trials": search_result.n_trials,
            "n_completed": search_result.n_completed,
            "n_orphaned": search_result.orphaned_count,
            "best_trial_number": search_result.best_trial_number,
            "search_seed": search_result.search_seed,
        },
        "data_stats": data_stats,
    }

    # Omit the "features" key entirely when features are off, so a
    # non-feature artifact's header stays byte-identical to today's.
    if feature_tables.enabled:
        # `active` records whether the search WINNER can consume the encoder
        # state the payload carries. A features: recipe only requires that ONE
        # listed algorithm be feature-capable (Recipe._validate_features_
        # algorithms), so `algorithms: [IALS, TopPop]` may legitimately be won
        # by TopPop -- a valid, non-feature artifact whose header would
        # otherwise advertise `features` for what is really plain iALS, the
        # exact outcome training/features.py's zero-overlap and
        # whole-block-dead guards refuse a recipe to avoid.
        #
        # The flag is recorded rather than the descriptor omitted, deliberately.
        # Omitting would desynchronise the header from the payload, which
        # persists the encoder state unconditionally (see _train_final's
        # closing comment) -- and a header with no `features` key is a header
        # with no version gate, so a shape change in a state the payload still
        # carries would go unchecked. Keeping the descriptor and adding one
        # boolean also only GROWS the key set, so an existing reader of
        # `recotem inspect` output never loses a field it reads today.
        features_header: dict[str, Any] = {
            "version": FEATURE_STATE_VERSION,
            "active": is_feature_capable(search_result.best_class_name),
        }
        item_desc = state_descriptor(feature_tables.item_state)
        if item_desc is not None:
            features_header["item"] = item_desc
        user_desc = state_descriptor(feature_tables.user_state)
        if user_desc is not None:
            features_header["user"] = user_desc
        header_dict["features"] = features_header

    try:
        artifact_path: str = write_artifact_fn(
            trained_recommender,
            header_dict,
            key_ring,
            recipe.output.path,
            versioning=recipe.output.versioning,
        )
    except Exception as exc:
        # The model is trained and about to be discarded, so the failure must
        # name its own cause rather than arriving as an unmapped exit 1 under
        # a stack of object-store SDK frames.
        driver_error = _artifact_write_driver_error(exc, recipe.output.path)
        if driver_error is not None:
            raise driver_error from exc
        credentials_error = _artifact_write_credentials_error(exc, recipe.output.path)
        if credentials_error is not None:
            raise credentials_error from exc
        destination_error = _local_write_destination_error(exc, recipe.output.path)
        if destination_error is not None:
            raise destination_error from exc
        raise

    # Canonical end-of-train marker.
    # Schema: name, run_id, exit_code, artifact, best_class, best_score,
    # trials, n_orphaned, trained_at, kid, recipe_hash, n_rows, n_users,
    # n_items.  recipe_hash + data_stats fields are included so SIEM rules
    # can correlate "which recipe version produced this artifact" and "how
    # large was the training set" without joining against the artifact
    # header.  All non-sensitive.  Use the unbound logger so the event
    # keys do not duplicate bound context fields.
    logger.info(
        "train_done",
        name=recipe.name,
        run_id=run_id,
        exit_code=0,
        artifact=artifact_path,
        best_class=search_result.best_class_name,
        best_score=search_result.best_score,
        trials=search_result.n_completed,
        n_orphaned=search_result.orphaned_count,
        trained_at=trained_at,
        kid=signing_key,
        recipe_hash=recipe_hash,
        n_rows=n_rows,
        n_users=n_users,
        n_items=n_items,
    )

    return TrainResult(
        recipe_name=recipe.name,
        run_id=run_id,
        artifact_path=artifact_path,
        best_class=search_result.best_class_name,
        best_params=copy.deepcopy(search_result.best_params),
        best_score=search_result.best_score,
        metric=recipe.training.metric,
        cutoff=recipe.training.cutoff,
        trained_at=trained_at,
        header=header_dict,
        kid=signing_key,
        trials=search_result.n_completed,
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _recotem_error_code(exc: BaseException) -> str | None:
    """Return ``exc.code`` when a recotem class declares it, else ``None``.

    ``code`` is a recotem convention, but it is declared on five independent
    roots — ``TrainingError``, ``DataSourceError``, ``LockContestedError``,
    ``LockPermissionError`` and ``KeyRingConfigError`` — with no common base
    class to ``isinstance`` against.  Enumerating them here is exactly what a
    maintainer adding a sixth would silently break (the failure mode is a
    domain error suddenly logged as ``internal_error`` with a traceback), so
    the check asks the structural question instead: which class in the MRO
    actually *declares* ``code``, and is that class one of ours?

    A plain ``getattr(exc, "code", None)`` cannot be used because third-party
    exceptions use the same attribute name for unrelated things.  SQLAlchemy
    stores its documentation-shortlink slug there, so an unreachable
    ``training.storage_path`` reported ``code="e3q8"`` — and, because the
    ``exc_info`` gate keys off ``internal_error``, that foreign code
    suppressed the traceback of an unexpected failure as well.
    """
    for klass in type(exc).__mro__:
        if "code" not in vars(klass):
            continue
        module = klass.__module__
        if module != "recotem" and not module.startswith("recotem."):
            return None
        code = getattr(exc, "code", None)
        return code if isinstance(code, str) and code else None
    return None


# Credential-resolution failures raised by the object-store SDKs that fsspec
# drives for a remote ``output.path``.  They are matched by class name because
# every one of those SDKs is an optional dependency of recotem — importing them
# for an isinstance check would either fail or, worse, pull boto3 / google-auth
# into every train run.  The names are long-lived public API in each SDK's
# exceptions module.
_CREDENTIAL_ERROR_NAMES: frozenset[str] = frozenset(
    {
        "NoCredentialsError",  # botocore — s3://
        "PartialCredentialsError",  # botocore — s3://
        "CredentialRetrievalError",  # botocore — s3://
        "DefaultCredentialsError",  # google.auth — gs://
        "RefreshError",  # google.auth — gs://
        "ClientAuthenticationError",  # azure.core — az:// / abfs://
    }
)

# gcsfs asks for the bucket's type over gRPC first, and from 2026.12.0 raises what
# that call fails with.  A token request that google.auth could not complete
# arrives there as a 503 that quotes it, so only the quoted text tells a refused
# credential from a token source that is failing or unreachable: the OAuth 2.0
# error code (RFC 6749 section 5.2) for a key, the HTTP status for the GKE / GCE
# metadata server.
_REFUSED_TOKEN_OVER_GRPC = re.compile(
    r"Getting metadata from plugin failed with error: \(['\"]"
    r"(?:(?:invalid_grant|invalid_client|unauthorized_client|invalid_scope)\b"
    r"|Failed to retrieve \S+ from the Google Compute Engine metadata service\. "
    r"Status: (?:401|403|404)\b)"
)

# Destination failures: the bucket/container is absent, or the credentials
# resolved fine and were then refused.  Matched the same way and for the same
# reason as ``_CREDENTIAL_ERROR_NAMES``; the stdlib ``FileNotFoundError`` /
# ``PermissionError`` that fsspec raises for the same conditions are matched by
# ``isinstance`` at the call site rather than listed here.
_DESTINATION_ERROR_NAMES: frozenset[str] = frozenset(
    {
        "NoSuchBucket",  # botocore — s3://
        "ResourceNotFoundError",  # azure.core — az:// / abfs://
        "AccessDenied",  # botocore — s3://
        "Forbidden",  # google.api_core / azure.core
    }
)

# HTTP statuses that mean the write will never succeed as configured: the
# destination is absent (404), or the request was refused because the caller is
# unauthenticated (401) or authenticated-but-not-permitted (403).
#
# Class-name and ``isinstance`` matching alone miss these.  Measured against the
# real services, ``gs://`` and ``az://`` surface auth failures as generic
# transport exceptions that carry the status as an attribute and nothing else
# distinguishing: ``gcsfs.retry.HttpError`` (``.code``) for a 401 and
# ``azure.core.exceptions.HttpResponseError`` (``.status_code``) for the 403 an
# AAD identity gets when it holds the control-plane role but not a data-plane
# one.  Neither is a ``FileNotFoundError`` / ``PermissionError`` — ``HttpError``
# does not even subclass ``OSError`` — so both used to reach exit 1.
#
# 5xx and 429 are deliberately excluded: those are transient and must keep
# falling through so a retry still looks like a retry.
_WRITE_CONFIG_HTTP_STATUSES: frozenset[int] = frozenset({401, 403, 404})


def _http_status_of(exc: BaseException) -> int | None:
    """Return the HTTP status an object-store SDK exception carries, if any.

    The SDKs spell it differently — ``status_code`` (azure.core, requests),
    ``code`` (gcsfs) — and are optional dependencies, so the attribute is read
    structurally rather than by importing anything.  The range check keeps an
    unrelated integer ``code`` (SQLAlchemy stores a string there, but a
    third-party class could use an int) from being read as a status.
    """
    for attr in ("status_code", "code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and 100 <= value <= 599:
            return value
    return None


# Upper bound on the object-store SDK text quoted inside an artifact-write
# error.  Long enough for the sentence the SDK actually leads with and short
# enough that a multi-line error document cannot push recotem's own remedy off
# the end of the message.
#
# The Azure blob SDK's ``__str__`` is eleven lines: the human sentence, then a
# RequestId, a timestamp, an ErrorCode, and the whole XML error document
# repeating all four.  Interpolated raw, recotem's "Training succeeded but the
# model was not persisted — ..." landed on a line beginning ``</Error>.``.
# ``datasource/sql.py`` already collapses and caps SQLAlchemy's text for the
# same reason (``_MAX_SA_DETAIL``); this is that rule for the write path.
_MAX_WRITE_DETAIL = 200


def _write_error_detail(exc: BaseException) -> str:
    """Return *exc*'s message as one whitespace-collapsed, length-capped line."""
    detail = " ".join(str(exc).split())
    if len(detail) > _MAX_WRITE_DETAIL:
        detail = detail[:_MAX_WRITE_DETAIL] + "…"
    return detail


def _is_gcs_forbidden_oserror(exc: BaseException) -> bool:
    """True for gcsfs's bare ``OSError('Forbidden: ...')`` — a 403 with no status.

    ``gcsfs.retry.validate_response`` maps 404 to ``FileNotFoundError`` but 403
    to a *plain* ``OSError`` carrying no status attribute at all, so the single
    most ordinary GCS deployment mistake — a service account that authenticates
    but lacks ``storage.objects.create`` — is indistinguishable by class from a
    transient I/O error.  The message prefix is the only signal gcsfs leaves.

    The type is compared exactly rather than with ``isinstance`` so that the
    ``OSError`` subclasses which *are* transient (``ConnectionError``,
    ``TimeoutError``) keep falling through to their existing classification.
    """
    return type(exc) is OSError and str(exc).startswith("Forbidden:")


# The recotem extra that installs the fsspec backend for each remote
# ``output.path`` scheme.  The recipe path validator admits exactly these
# remote schemes for ``output.path`` (plus the two local forms), so the map is
# total over what can reach the write.
_OUTPUT_SCHEME_EXTRAS: dict[str, str] = {
    "s3": "s3",
    "gs": "gcs",
    "gcs": "gcs",
    "az": "azure",
    "abfs": "azure",
    "abfss": "azure",
}


def _artifact_write_driver_error(
    exc: BaseException, output_path: str
) -> TrainingError | None:
    """Return a config-coded ``TrainingError`` when the fsspec backend is absent.

    ``write_artifact`` resolves ``output.path`` through
    ``fsspec.core.url_to_fs``, and fsspec answers an unregistered protocol by
    importing the backend and re-raising the failure as ``ImportError`` --
    "Please install gcsfs to access Google Storage" and its s3fs / adlfs
    equivalents.  That is a configuration mistake no retry will fix, and it is
    the *first* thing the write does, yet it used to be the one remote-write
    failure that stayed an unmapped exit 1: the credential and destination
    classifiers below both answer ``None`` for it, because an ``ImportError``
    is neither.

    It is also the most expensive one to learn late.  The whole Optuna search
    has run by the time the write is attempted, and for a ``bigquery`` source
    the scan has already been billed -- so the operator pays for the run twice
    to discover that an extra was missing from `pip install`.

    Exit 8 rather than 3: the exit code follows the layer, not the exception
    type.  The same ``ImportError`` raised while *reading* ``source.path`` is a
    ``DataSourceError`` (exit 3) because it happens inside the CSV source;
    ``output.path`` is not a data source, and every other way this write fails
    for a configuration reason -- absent credentials, a missing bucket, an
    unwritable local directory, a destination that is a directory -- already
    reports 8 from this same handler.

    Scoped to remote outputs by ``_is_remote_output``: a local write resolves
    to the built-in ``LocalFileSystem`` and cannot raise ``ImportError`` here,
    so a local surprise keeps its current classification.
    """
    if not _is_remote_output(output_path):
        return None
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ImportError):
            scheme = urllib.parse.urlparse(str(output_path)).scheme.lower()
            extra = _OUTPUT_SCHEME_EXTRAS.get(scheme)
            remedy = (
                f'install it with `pip install "recotem[{extra}]"`'
                if extra is not None
                else f"install the fsspec backend for '{scheme}://'"
            )
            return TrainingError(
                f"could not write the artifact to {output_path!r}: the fsspec "
                f"backend for '{scheme}://' is not installed ({cur}).  "
                f"Training succeeded but the model was not persisted — "
                f"{remedy} and re-run.",
                code="artifact_write_driver",
            )
        cur = cur.__cause__ or cur.__context__
    return None


def _artifact_write_credentials_error(
    exc: BaseException, output_path: str
) -> TrainingError | None:
    """Return a config-coded ``TrainingError`` if *exc* is a credential failure.

    A local ``output.path`` the process cannot write to already fails as a
    configuration error (exit 8) — the per-recipe lock is taken next to the
    artifact and ``LockPermissionError`` is a ``ConfigError``.  A remote
    ``output.path`` has no such lock (remote outputs lock in a host-local
    directory), so an unauthenticated bucket used to surface as the raw SDK
    exception: an unmapped exit 1 carrying the SDK's frames, for a deployment
    mistake that no amount of retrying will fix.  This restores the local
    path's answer for the remote one.

    ``code="artifact_write_credentials"`` puts the failure on the same
    ``TrainingError``-with-a-config-code route as ``signing_key_missing``, so
    ``_map_exception_to_exit`` reports exit 8 and the ``train_error`` event
    carries a recotem code instead of ``internal_error``.

    Credentials that are *absent* are only half the problem.  Measured against
    real object-store endpoints, the writes an operator is far more likely to
    get wrong land elsewhere:

    | remote write failure | exception the SDK raises |
    |---|---|
    | bucket does not exist (s3) | ``FileNotFoundError`` <- ``NoSuchBucket`` |
    | bucket does not exist (gs) | ``FileNotFoundError`` |
    | container does not exist (az) | ``RuntimeError`` <- ``ResourceNotFoundError`` |
    | key rejected / no PutObject (s3) | ``PermissionError`` |
    | no credentials resolve (gs) | ``gcsfs.retry.HttpError`` (``.code`` 401) |
    | authenticated, no permission (gs) | plain ``OSError('Forbidden: ...')`` |
    | wrong shared key (az) | ``RuntimeError`` <- ``ClientAuthenticationError`` |
    | AAD identity, no data-plane role (az) | ``RuntimeError`` <- ``HttpResponseError`` (``.status_code`` 403) |

    None of those is a credential-*resolution* failure, so all four used to
    fall through to exit 1 with the SDK's own message — for a rotated key or a
    bucket name typo, the two most ordinary deployment mistakes there are, and
    after the model was already trained.  They are classified here too, under
    ``artifact_write_destination``, which routes to the same exit 8.  A local
    ``output.path`` keeps its existing answer: it is unreachable here because
    ``_write_atomic`` creates missing parents and the lock already refused an
    unwritable directory, and the classification is scoped to remote paths so a
    local surprise is not silently relabelled.

    Returns ``None`` for every other write failure, which keeps its current
    classification — a transient object-store error is not a config error.
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    remote = _is_remote_output(output_path)
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if type(cur).__name__ in _CREDENTIAL_ERROR_NAMES or (
            remote and _REFUSED_TOKEN_OVER_GRPC.search(str(cur))
        ):
            return TrainingError(
                f"could not authenticate to write the artifact to "
                f"{output_path!r}: {type(cur).__name__}: "
                f"{_write_error_detail(cur)}.  Training "
                "succeeded but the model was not persisted — configure "
                "credentials for the destination and re-run.",
                code="artifact_write_credentials",
            )
        status = _http_status_of(cur)
        if remote and status == 401:
            return TrainingError(
                f"could not authenticate to write the artifact to "
                f"{output_path!r}: {type(cur).__name__}: "
                f"{_write_error_detail(cur)}.  Training "
                "succeeded but the model was not persisted — configure "
                "credentials for the destination and re-run.",
                code="artifact_write_credentials",
            )
        if remote and (
            isinstance(cur, FileNotFoundError | PermissionError)
            or type(cur).__name__ in _DESTINATION_ERROR_NAMES
            or status in _WRITE_CONFIG_HTTP_STATUSES
            or _is_gcs_forbidden_oserror(cur)
        ):
            return TrainingError(
                f"could not write the artifact to {output_path!r}: "
                f"{type(cur).__name__}: {_write_error_detail(cur)}.  "
                "Training succeeded but the "
                "model was not persisted — check that the bucket or container "
                "exists and that the credentials may write to it, then re-run.",
                code="artifact_write_destination",
            )
        cur = cur.__cause__ or cur.__context__
    return None


def _is_remote_output(output_path: str) -> bool:
    """Return True when *output_path* names an object store rather than disk.

    ``""`` and ``file`` are the two local forms the recipe path validator
    admits; a single-letter scheme is a Windows drive letter, not a protocol.
    """
    scheme = urllib.parse.urlparse(str(output_path)).scheme.lower()
    return len(scheme) > 1 and scheme != "file"


def _local_write_destination_error(
    exc: BaseException, output_path: str
) -> TrainingError | None:
    """Return a config-coded ``TrainingError`` when ``output.path`` is a directory.

    ``_artifact_write_credentials_error`` above states that a local
    ``output.path`` cannot reach the write handler at all, "because
    ``_write_atomic`` creates missing parents and the lock already refused an
    unwritable directory".  One local shape defeats both halves of that: a
    path that names an **existing directory**.  ``_write_atomic`` has no
    parent to create, and the per-recipe lock is taken at
    ``<output_path>.lock`` -- a *sibling* of the destination, not the
    destination -- so ``isdir.recotem.lock`` is created happily and says
    nothing about whether the artifact itself can be written.  The search then
    runs to completion and ``os.replace`` raises ``IsADirectoryError``.

    Measured on ``08b1672``: exit 1 (``_EXIT_UNKNOWN``, "unhandled / unmapped
    exception") with ``code="internal_error"``, after fetch, cleansing, split
    and the whole Optuna search -- so on a BigQuery- or SQL-backed recipe the
    scan is billed before a recipe-content mistake that no retry can fix is
    reported as a crash of recotem itself.  A read-only directory, the
    neighbouring case, has always reported exit 8 via ``LockPermissionError``,
    because there the lock's own sibling path is unwritable too.

    Classified by asking the filesystem what is wrong rather than by matching
    an errno, so the shape is named precisely and every *other* write failure
    keeps its current classification.  A full disk, an I/O error or a stalled
    mount is not a configuration error and must stay retryable -- the same
    boundary ``_artifact_write_credentials_error``'s closing paragraph draws
    for the remote side.  Scoped to local paths, mirroring that function's
    scope to remote ones, so neither can silently relabel the other's
    failures.  ``_local_output_path`` is what enforces that scope: it returns
    ``None`` for every scheme ``_is_remote_output`` calls remote, and for a
    Windows drive letter as well, so no second scheme test is needed here --
    one was written and removed, because no mutation of it could change a
    single answer.

    Deliberately NOT widened to the adjacent case where an *ancestor* of
    ``output.path`` is a regular file.  That one never reaches here: it raises
    ``FileExistsError`` from ``lock.py``'s ``lock_path.parent.mkdir`` before
    any data is fetched, and that call site already has an explicit errno
    allow-list whose comment classes ``ENOTDIR``-shaped failures as "a genuine
    system problem [that] keeps propagating".  Reclassifying it is a decision
    for that boundary's owner, and it costs the operator seconds rather than a
    billed scan.

    Not checked in ``recotem validate``: it deliberately does not probe write
    targets, so a lint job on one host can vet a recipe that trains on another
    (see #321, where a filesystem pre-flight was tried and the existing suite
    rejected it -- ``test_usable_storage_path_is_accepted`` asserts a
    production path absent from CI is accepted).  The answer belongs at the
    train-time mapping, which is where the house already puts the read-only
    directory's exit 8.
    """
    if not isinstance(exc, OSError):
        return None

    from recotem.recipe.loader import _local_output_path  # noqa: PLC0415

    local = _local_output_path(str(output_path))
    if local is None:
        return None

    # Deciding the classification costs one ``stat`` of ``output.path`` -- and
    # that ``stat`` can fail for the same reason the write did.  ``Path.is_dir``
    # swallows only ``ENOENT``/``ENOTDIR``/``EBADF``/``ELOOP`` and re-raises
    # everything else, so on a network filesystem it raises rather than answers:
    # measured on a ``ReadWriteMany`` NFS mount whose export changed identity,
    # where it raised ``OSError [Errno 116] Stale file handle`` from inside the
    # artifact write's ``except`` block and replaced the write's own exception
    # ("During handling of the above exception, another exception occurred").
    # The remote classifier above had already declined the path, so nothing else
    # was left to run.
    #
    # An unanswerable question is not a "names a directory" answer.  Fall
    # through and let the original write failure propagate unchanged, which is
    # what this function does for every other unclassifiable case.
    try:
        names_a_directory = local.is_dir()
    except OSError:
        return None
    if not names_a_directory:
        return None

    return TrainingError(
        f"output.path {str(output_path)!r} names an existing directory, so "
        "the artifact cannot be written there. The per-recipe lock is taken "
        "at '<output.path>.lock', a sibling of the destination, so it was "
        f"created successfully and did not catch this: {type(exc).__name__}: "
        f"{exc}.  Training succeeded but the model was not persisted — point "
        "output.path at a file path and re-run.",
        code="artifact_write_destination",
    )


# Moved to recotem._recipe_hash so serving/ can compare the header's
# recipe_hash against the recipe it is about to serve under without importing
# training/ (see CLAUDE.md). Re-exported here under the original private
# spellings so existing importers keep working.
_normalize_paths_for_hash = normalize_paths_for_hash
_json_default_for_hash = json_default_for_hash
_compute_recipe_hash = compute_recipe_hash


def _assert_rows_present(df: pd.DataFrame, recipe: Recipe, type_name: str) -> None:
    """Raise :class:`DataSourceError` if the source returned zero rows.

    A query that matches nothing is a data-source problem (exit 3), not a
    training problem.  Left unchecked, an empty frame travels all the way into
    irspack's splitter and comes back as ``irspack split failed: division by
    zero`` at exit 4 with ``n_rows=0 / n_users=0 / n_items=0`` — a message that
    points the operator at the trainer instead of at their query.
    ``cleansing.min_rows`` recovers a clear message, but it is optional and the
    default recipe does not set it.

    Checked *before* :func:`_assert_schema_columns_present` deliberately: an
    empty result can arrive with no columns at all (``pandas.read_sql`` on a
    driver that reports no description), and reporting that as "schema
    column(s) [...] not found" would name the wrong cause.
    """
    from recotem.datasource.base import DataSourceError  # noqa: PLC0415

    if len(df) > 0:
        return
    raise DataSourceError(
        f"source {type_name!r} returned no rows for recipe {recipe.name!r}; "
        "the query or file matched no data. Check the query predicates "
        "(date range, filters, table name) or the source path before "
        "re-running."
    )


def _assert_schema_columns_present(df: pd.DataFrame, recipe: Recipe) -> None:
    """Raise :class:`DataSourceError` if a ``schema:`` column is absent from *df*.

    A column named in the recipe but missing from the fetched data is a
    data-source problem (exit 3), not an internal error.  Left unchecked it
    surfaces as a raw pandas ``KeyError`` from ``_cleanse`` — either from
    ``dropna(subset=...)`` (``cleansing.drop_null_ids: true``) or from the
    ``astype(str)`` id coercion (``drop_null_ids: false``) — which the CLI maps
    to exit 1.
    """
    from recotem.datasource.base import DataSourceError  # noqa: PLC0415

    required = [recipe.schema_.user_column, recipe.schema_.item_column]
    if recipe.schema_.time_column is not None:
        required.append(recipe.schema_.time_column)
    if recipe.schema_.weight_column is not None:
        required.append(recipe.schema_.weight_column)

    present = set(df.columns)
    missing = [col for col in required if col not in present]
    if missing:
        available = sorted(str(c) for c in df.columns)[:10]
        raise DataSourceError(
            f"schema column(s) {missing} not found in the fetched data for "
            f"recipe {recipe.name!r}; available columns: {available}"
        )


def _fetch_data(recipe: Recipe, run_id: str) -> pd.DataFrame:
    """Fetch data using the recipe's datasource (per spec section 13 contract)."""
    from recotem.datasource.base import DataSourceError, FetchContext  # noqa: PLC0415
    from recotem.datasource.registry import get_source_class  # noqa: PLC0415

    source_config = recipe.source
    # `recipe.source` is the validated typed Config (CSVConfig / BigQueryConfig / ...).
    # Each source's `type` field discriminator names the source class.
    type_name = getattr(source_config, "type", None) or (
        source_config.get("type") if isinstance(source_config, dict) else None
    )
    if not type_name:
        raise RecipeError(
            "Recipe source has no discriminator 'type' field.",
            category="schema",
        )

    try:
        source_cls = get_source_class(str(type_name))
        source_instance = source_cls(source_config)
        # Hand the source the schema column names so it can reject a recipe
        # that names a column the data does not have with a DataSourceError
        # (exit 3) instead of letting a raw pandas KeyError escape from
        # ``_cleanse`` as an unmapped exit 1.
        #
        # ONLY the interaction source gets this context.  Feature tables
        # (``features.item`` / ``features.user``) legitimately do not carry the
        # interaction columns, so ``training/features.py`` deliberately passes
        # only its own ``id_column``.
        ctx = FetchContext(
            recipe_name=recipe.name,
            run_id=run_id,
            extra={
                "user_column": recipe.schema_.user_column,
                "item_column": recipe.schema_.item_column,
                "time_column": recipe.schema_.time_column,
                "weight_column": recipe.schema_.weight_column,
            },
        )
        df = source_instance.fetch(ctx)
        # An empty result is a data-source outcome, not a training failure.
        # Enforced here rather than per source so every source — the two
        # query-shaped builtins (bigquery / sql), the file-shaped ones, and
        # third-party plugins that cannot be reached from this repo — gets the
        # same exit-3 answer without each having to re-implement the check.
        _assert_rows_present(df, recipe, str(type_name))
        # Query-shaped sources (bigquery / sql) and third-party plugins build
        # their own column set and cannot honour ``ctx.extra``, so repeat the
        # check here.  Without it a schema/query mismatch still reaches
        # ``_cleanse`` as a bare pandas KeyError (exit 1).
        _assert_schema_columns_present(df, recipe)
    except DataSourceError:
        raise
    except TrainingError:
        raise
    except RecipeError:
        raise
    except Exception as exc:
        # Unexpected exceptions from the datasource path map to DataSourceError
        # (exit 3), not TrainingError (exit 4), per the documented exit-code
        # contract in https://recotem.org/2.2/docs/operations.html.
        logger.error(
            "datasource_unexpected_error",
            recipe=recipe.name,
            run_id=run_id,
            exc_class=type(exc).__name__,
            error=str(exc),
        )
        raise DataSourceError(f"Data fetch failed: {exc}") from exc

    return df


def _cleanse(
    df: pd.DataFrame,
    recipe: Recipe,
) -> tuple[pd.DataFrame, int]:
    """Apply cleansing rules from *recipe.cleansing*.

    Returns
    -------
    (cleansed_df, drop_count)
    """
    cfg = recipe.cleansing
    user_col = recipe.schema_.user_column
    item_col = recipe.schema_.item_column
    time_col = recipe.schema_.time_column
    weight_col = recipe.schema_.weight_column

    drop_count = 0

    # 1. String-coerce ids.
    df = df.copy()
    df[user_col] = ids_to_str(df[user_col])
    df[item_col] = ids_to_str(df[item_col])

    # 2. Drop null user_id / item_id.
    if cfg.drop_null_ids:
        before = len(df)
        df = df.dropna(subset=[user_col, item_col])
        drop_count += before - len(df)

    df = df.copy()

    # Before dedup, so that keep_first / keep_last cannot hide a bad value.
    if weight_col is not None:
        df[weight_col] = _parse_weights(df[weight_col])

    # 3. Parse time column if present.
    if time_col is not None and time_col in df.columns:
        try:
            col_dtype = df[time_col].dtype
            if pd.api.types.is_numeric_dtype(col_dtype):
                # Numeric columns require an explicit time_unit to avoid
                # silent ns-interpretation that maps Unix epoch seconds to
                # dates near 1970-01-01 00:00:00 rather than their intended
                # values.  See https://recotem.org/2.2/docs/recipe-reference.html.
                time_unit = recipe.schema_.time_unit
                if time_unit is None:
                    raise TrainingError(
                        f"time_column {time_col!r} contains numeric values but "
                        "schema.time_unit is not set.  Specify time_unit ('s', "
                        "'ms', 'us', or 'ns') to avoid silent nanosecond "
                        "interpretation of Unix timestamps.",
                        code="time_unit_required",
                    )
                df[time_col] = pd.to_datetime(df[time_col], unit=time_unit, utc=True)
            else:
                df[time_col] = pd.to_datetime(df[time_col], utc=True)
        except TrainingError:
            raise
        except (MemoryError, RecursionError):
            raise
        except Exception as exc:
            raise TrainingError(
                f"Failed to parse time_column {time_col!r}: {exc}",
                code="time_column_parse_error",
            ) from exc

    # 4. Dedup.
    dedup = cfg.dedup
    if dedup == "keep_first":
        before = len(df)
        df = df.drop_duplicates(subset=[user_col, item_col], keep="first")
        drop_count += before - len(df)
    elif dedup == "keep_last":
        before = len(df)
        df = df.drop_duplicates(subset=[user_col, item_col], keep="last")
        drop_count += before - len(df)

    # 5. Min-data preconditions.
    n_rows = len(df)
    n_users = df[user_col].nunique()
    n_items = df[item_col].nunique()

    violations: list[str] = []
    if cfg.min_rows is not None and n_rows < cfg.min_rows:
        violations.append(f"n_rows={n_rows} < min_rows={cfg.min_rows}")
    if cfg.min_users is not None and n_users < cfg.min_users:
        violations.append(f"n_users={n_users} < min_users={cfg.min_users}")
    if cfg.min_items is not None and n_items < cfg.min_items:
        violations.append(f"n_items={n_items} < min_items={cfg.min_items}")

    if violations:
        raise MinDataViolation(
            "Dataset below minimum thresholds after cleansing: "
            + "; ".join(violations),
            n_rows=n_rows,
            n_users=n_users,
            n_items=n_items,
            min_rows=cfg.min_rows,
            min_users=cfg.min_users,
            min_items=cfg.min_items,
        )

    return df, drop_count


# ``pd.to_numeric`` turns each of these into numbers without complaint.
_NON_NUMERIC_WEIGHT_KINDS: frozenset[str] = frozenset(
    {"boolean", "date", "datetime", "datetime64", "timedelta", "timedelta64"}
)


def _parse_weights(column: pd.Series) -> pd.Series:
    """Return *column* as float64, or raise if any value cannot be a weight.

    A null is rejected rather than filled or dropped: "1", "0" and "no such
    interaction" are all plausible readings, and picking one would change the
    model without saying so.  The source can filter or fill it explicitly.
    """
    kind = pd.api.types.infer_dtype(column, skipna=True)
    if kind in _NON_NUMERIC_WEIGHT_KINDS:
        raise TrainingError(
            f"weight_column {column.name!r} holds {kind} values, not numbers.",
            code="weight_column_invalid",
        )
    weights = pd.to_numeric(column, errors="coerce").astype("float64")
    invalid = ~(np.isfinite(weights) & (weights > 0))
    if invalid.any():
        examples = ", ".join(repr(v)[:40] for v in column[invalid].head(3))
        raise TrainingError(
            f"weight_column {column.name!r} has {int(invalid.sum())} invalid "
            f"value(s), e.g. {examples}. Every weight must be a finite number "
            "greater than 0; filter or fill such rows in the source.",
            code="weight_column_invalid",
        )
    return weights


def _build_final_matrix(
    df: pd.DataFrame,
    user_column: str,
    item_column: str,
    weight_column: str | None = None,
) -> tuple[Any, Any, Any]:
    """Build the final-refit matrix, holding the values the search scored.

    With *weight_column* each entry is the pair's weight, summed over the rows
    that survived dedup; ``split_interactions`` puts the same sums into the
    search matrix.  Without it the matrix is binary, for the reason below.

    ``df_to_sparse`` builds ``csr_matrix((ones, (row, col)))``, and scipy SUMS
    duplicate coordinates -- so a frame that still holds repeat ``(user, item)``
    pairs yields confidence weights, while the search phase's
    ``split_dataframe_partial_user_holdout`` binarises and always scored a 0/1
    matrix.  With ``cleansing.dedup: none`` the two therefore disagreed:
    hyperparameters were chosen against 0/1 and the shipped model refit on
    counts, while ``best_score`` -- computed during the search -- described a
    model that was never built.  Measured on a repeat-heavy frame, search gave
    ``max=1.0 mean=1.000`` and the refit ``max=7.0 mean=1.485``, with
    ``best_score`` identical to 16 digits either way, so nothing surfaced it.

    Binarising is the conservative repair: it makes the artifact the model the
    search actually selected.  Weighting is opted into through
    ``schema.weight_column``, which applies to the search too.  ``dedup`` stays
    a cleansing control, which is what ``recipe-reference.md`` documents it as.

    A ``keep_first`` / ``keep_last`` frame carries no duplicate pairs, so every
    entry is already 1 and this is a no-op on the default path.
    """
    if weight_column is not None:
        return df_to_sparse(df, user_column, item_column, rating_column=weight_column)
    X_full, uids, iids = df_to_sparse(df, user_column, item_column)
    if X_full.nnz and X_full.data.max() != 1:
        X_full = X_full.copy()
        X_full.data[:] = 1
    return X_full, uids, iids


def _train_final(
    df: pd.DataFrame,
    user_column: str,
    item_column: str,
    class_name: str,
    best_params: dict[str, Any],
    feature_tables: FeatureTables | None = None,
    weight_column: str | None = None,
) -> IDMappedRecommender:
    """Train the final model on the full dataset using best hyperparameters.

    ``best_params`` may carry keys outside the recommender's ``__init__``
    signature (TPESampler-injected names, ``user_attrs.learnt_config``
    overlays, etc.).  Forwarding those to ``rec_cls(X_full, **best_params)``
    raises ``TypeError`` after a successful 100% search — the artifact never
    gets written.  Filter to ``__init__``-accepted keys before constructing,
    and log any dropped names so operators can investigate plugin/version
    drift.

    ``feature_tables``, when given and enabled, is re-encoded HERE against
    THIS function's own ``iids_str`` / ``uids_str`` (derived from
    ``df_to_sparse``'s sorted ``pd.Categorical`` ordering).  It must never
    reuse a matrix built for the search phase's ordering
    (see ``encode_for_axis``'s docstring) -- irspack accepts a misordered
    feature matrix silently, so that would train a silently-wrong model
    rather than raise.  Defaults to ``None`` so existing callers that never
    touch features are unaffected.

    The re-encoded kwargs are only built when ``class_name`` actually accepts
    them (``is_feature_capable``), mirroring ``search.py``'s per-trial gate
    (``trial_features``).  A recipe's ``features:`` block only requires that
    *at least one* listed algorithm be feature-capable (see
    ``Recipe._validate_features_algorithms``); a multi-algorithm search may
    still pick a non-feature-capable winner (e.g. TopPop), and that is a
    perfectly valid, non-feature artifact -- not an error.  Splatting
    ``item_features``/``user_features`` into a constructor that does not
    declare them (e.g. ``TopPopRecommender.__init__(self, X_train)``) raises
    ``TypeError`` unconditionally, so this gate must run BEFORE construction.
    """
    import inspect as _inspect

    X_full, uids, iids = _build_final_matrix(
        df, user_column, item_column, weight_column
    )
    uids_str = [str(u) for u in uids]
    iids_str = [str(i) for i in iids]

    # Re-encode against THIS phase's own axes -- see the docstring above.
    # Gated on is_feature_capable(class_name): a features: recipe only
    # requires ONE listed algorithm to be feature-capable, so the search
    # winner may legitimately be a non-feature-capable class (e.g. TopPop).
    # Splatting item_features/user_features into such a constructor raises
    # TypeError unconditionally -- this mirrors search.py's per-trial gate.
    final_feature_kwargs: dict[str, Any] = {}
    if (
        feature_tables is not None
        and feature_tables.enabled
        and is_feature_capable(class_name)
    ):
        final_feature_kwargs = encode_for_axis(
            feature_tables,
            item_order=iids_str,
            user_order=uids_str,
        )

    rec_cls = get_recommender_cls(class_name)

    try:
        sig = _inspect.signature(rec_cls.__init__)
        accepted = {
            name
            for name, p in sig.parameters.items()
            if p.kind
            in (
                _inspect.Parameter.POSITIONAL_OR_KEYWORD,
                _inspect.Parameter.KEYWORD_ONLY,
            )
        }
        # Any **kwargs sink means the constructor accepts everything.
        accepts_var_kw = any(
            p.kind is _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        # ``inspect.signature`` can fail on C-extension classes; fall back to
        # forwarding every key and let the construction surface the error.
        accepted = set(best_params)
        accepts_var_kw = True

    if accepts_var_kw:
        filtered = best_params
    else:
        dropped = sorted(k for k in best_params if k not in accepted)
        filtered = {k: v for k, v in best_params.items() if k in accepted}
        if dropped:
            logger.warning(
                "final_training_dropped_params",
                class_name=class_name,
                dropped=dropped,
            )

    try:
        recommender = _construct(
            rec_cls, X_full, filtered, final_feature_kwargs
        ).learn()
    except TypeError as exc:
        raise TrainingError(
            f"Final training of {class_name} failed with params {filtered}: {exc}",
            code="final_training_error",
        ) from exc
    except ValueError as exc:
        # Invalid hyperparameter combinations (e.g. n_components > n_users)
        # surface as ValueError from irspack — also map to TrainingError so
        # the operator-visible exit code is 4 (training) rather than 1.
        raise TrainingError(
            f"Final training of {class_name} rejected params {filtered}: {exc}",
            code="final_training_error",
        ) from exc
    except RuntimeError as exc:
        # Rank-deficient features make the feature ridge unsolvable. This CAN
        # happen even when every search trial succeeded, because the final
        # refit's matrix differs from every trial's matrix (full dataset vs.
        # train+val split). Do not tell the user to drop a column: recotem's
        # own always-on bias column is deliberately collinear with the
        # categorical one-hots (see recotem._features's module docstring) and
        # is the most likely structural cause, and it cannot be removed from
        # the recipe.
        #
        # Unlike a search trial there is no sibling to fall back to, so this
        # is fatal rather than pruned -- the completed search is lost and no
        # artifact is written. `is_feature_ridge_failure` (not a bare
        # substring test) is what makes the two untyped upstream variants land
        # here as exit 4 instead of an unmapped exit 1; see its docstring.
        if is_feature_ridge_failure(exc):
            raise TrainingError(
                f"Feature ridge solve failed during final training: {exc} "
                "The feature matrix for the full dataset is rank deficient "
                "at the selected lambda. This can happen even when every "
                "search trial succeeded, because the final matrix differs "
                "from every trial's matrix. Raising min_frequency on "
                "high-cardinality feature columns usually resolves it; see "
                "https://recotem.org/2.2/docs/operations.html.",
                code="feature_cholesky_error",
            ) from exc
        raise

    # Deliberately unconditional -- do NOT gate this on is_feature_capable
    # the way final_feature_kwargs is gated above. The artifact header's
    # "features" key is written whenever feature_tables.enabled (see the
    # header-assembly block above, keyed off feature_tables.enabled, not
    # is_feature_capable), regardless of which class the search actually
    # picked. `recotem inspect` promises the header describes the payload
    # without deserializing it, so item_feature_state/user_feature_state
    # must be persisted here whenever the header says features are present
    # -- even for a non-feature-capable winner (e.g. TopPop) that never
    # reads them at serve time. Symmetrizing this return with the
    # is_feature_capable gate above would make such an artifact's header
    # claim features that the payload does not carry, silently breaking
    # header/payload parity -- which `check_artifact_feature_state` now
    # refuses at load time rather than serving. The winner's inability to USE
    # the state is recorded as `features.active: false` in the header instead.
    return IDMappedRecommender(
        recommender,
        uids_str,
        iids_str,
        item_feature_state=feature_tables.item_state if feature_tables else None,
        user_feature_state=feature_tables.user_state if feature_tables else None,
    )
