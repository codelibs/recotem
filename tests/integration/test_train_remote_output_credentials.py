"""`recotem train` must classify an unauthenticated remote ``output.path``.

A local ``output.path`` the process cannot write to already exits 8: the
per-recipe lock is taken next to the artifact and its permission failure is a
``ConfigError``.  A remote ``output.path`` gets no such lock — remote outputs
lock in a host-local directory — so an unauthenticated bucket used to reach
the end of training and then surface the raw object-store SDK exception: an
unmapped exit 1 with the SDK's frames in the ``train_error`` event, for a
deployment mistake no retry will fix.  The trained model is discarded either
way, so the failure has to name its own cause.

The test drives the real botocore credential-resolution path with every
credential source pointed at nothing, rather than mocking the client, so it
exercises the exception the operator actually sees.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from recotem._exit_codes import _EXIT_CONFIG, _map_exception_to_exit
from recotem.cli import app

pytest.importorskip("s3fs", reason="s3:// output requires the s3fs backend")

_ACTIVE_KEY_HEX = "aa" * 32
_BUCKET_URL = "s3://recotem-integration-test-no-such-bucket/model.recotem"

runner = CliRunner()


def _write_interactions(path: Path) -> None:
    """A dataset large enough to train, so the run really reaches the write."""
    lines = ["user_id,item_id"]
    for user in range(20):
        for item in range(10):
            lines.append(f"u{user:02d},i{(user + item) % 12:02d}")
    path.write_text("\n".join(lines) + "\n")


def _write_recipe(recipe_path: Path, *, data_path: Path) -> None:
    recipe_path.write_text(
        f"""\
name: remote-output-test
source:
  type: csv
  path: {data_path.as_posix()}
schema:
  user_column: user_id
  item_column: item_id
training:
  algorithms: [TopPop]
  n_trials: 1
  cutoff: 3
  split:
    scheme: random
    heldout_ratio: 0.2
    seed: 42
output:
  path: {_BUCKET_URL}
  versioning: always_overwrite
"""
    )


def test_train_to_unauthenticated_bucket_exits_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit 8 with a message naming credentials, not exit 1 with a frame dump."""
    monkeypatch.setenv("RECOTEM_SIGNING_KEYS", f"active:{_ACTIVE_KEY_HEX}")

    data_path = tmp_path / "interactions.csv"
    _write_interactions(data_path)
    recipe_path = tmp_path / "recipe.yaml"
    _write_recipe(recipe_path, data_path=data_path)

    result = runner.invoke(app, ["train", str(recipe_path)])

    assert result.exit_code == _EXIT_CONFIG, (
        f"an unauthenticated remote output.path must exit {_EXIT_CONFIG} like "
        f"its local counterpart; got {result.exit_code}. Output: {result.output}"
    )
    assert "credentials" in result.output.lower(), (
        f"the operator must be told it was a credential failure; got: {result.output}"
    )
    assert '  File "' not in result.output, (
        f"the SDK frame dump must not reach the operator; got: {result.output}"
    )


def test_train_error_event_carries_recotem_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``train_error`` event names the failure instead of ``internal_error``.

    Alerting rules branch on the ``code`` field, and a traceback attached to a
    known deployment mistake is noise, so ``exc_info`` must be off.
    """
    from recotem.recipe.loader import load_recipe
    from recotem.training import pipeline as pipeline_mod

    monkeypatch.setenv("RECOTEM_SIGNING_KEYS", f"active:{_ACTIVE_KEY_HEX}")

    data_path = tmp_path / "interactions.csv"
    _write_interactions(data_path)
    recipe_path = tmp_path / "recipe.yaml"
    _write_recipe(recipe_path, data_path=data_path)
    recipe = load_recipe(recipe_path)

    spy_logger = MagicMock()
    monkeypatch.setattr(pipeline_mod, "logger", spy_logger)

    from recotem.artifact.signing import KeyRing
    from recotem.training.errors import TrainingError

    with pytest.raises(TrainingError) as excinfo:
        pipeline_mod.run_training(
            recipe,
            key_ring=KeyRing(f"active:{_ACTIVE_KEY_HEX}"),
            signing_key="active",
            no_lock=True,
            quiet=True,
        )

    assert excinfo.value.code == "artifact_write_credentials"

    train_error_calls = [
        call
        for call in spy_logger.error.call_args_list
        if call.args and call.args[0] == "train_error"
    ]
    assert train_error_calls, "train_error must be emitted"
    kwargs = train_error_calls[0].kwargs
    assert kwargs.get("code") == "artifact_write_credentials", (
        f"expected a recotem error code; got {kwargs.get('code')!r}"
    )
    assert kwargs.get("exit_code") == _EXIT_CONFIG
    assert kwargs.get("exc_info") is False, (
        "a known deployment mistake must not attach the SDK traceback"
    )


# ---------------------------------------------------------------------------
# R7-P3 — the destination itself, not only the credential resolution
# ---------------------------------------------------------------------------
#
# Measured against MinIO / fake-gcs-server / Azurite, every one of these
# reached the operator as exit 1 with the SDK's own message, after the model
# had already been trained:
#
#   s3 missing bucket      FileNotFoundError <- botocore NoSuchBucket
#   gs missing bucket      FileNotFoundError
#   az missing container   RuntimeError <- azure.core ResourceNotFoundError
#   s3 rejected key        PermissionError


def _classify(exc: BaseException, path: str):
    from recotem.training.pipeline import _artifact_write_credentials_error

    return _artifact_write_credentials_error(exc, path)


@pytest.mark.parametrize(
    ("exc", "label"),
    [
        (FileNotFoundError("The specified bucket does not exist"), "s3 no bucket"),
        (
            FileNotFoundError("https://storage.googleapis.com/upload/..."),
            "gs no bucket",
        ),
        (
            PermissionError("The request signature we calculated does not match"),
            "s3 403",
        ),
    ],
)
def test_remote_write_destination_failure_is_a_config_error(exc, label) -> None:
    """A remote destination that cannot be written to must exit 8, not 1."""
    err = _classify(exc, "s3://some-bucket/out/model.recotem")
    assert err is not None, f"{label} was left unclassified (exit 1)"
    assert err.code == "artifact_write_destination"
    assert _map_exception_to_exit(err) == _EXIT_CONFIG


def test_remote_write_destination_failure_walks_the_cause_chain() -> None:
    """adlfs wraps the Azure error in a bare RuntimeError — follow the cause."""

    class ResourceNotFoundError(Exception):
        pass

    wrapper = RuntimeError("Failed to upload block: The specified container ...")
    wrapper.__cause__ = ResourceNotFoundError("container not found")
    err = _classify(wrapper, "az://some-container/out/model.recotem")
    assert err is not None, "the Azure missing-container write was unclassified"
    assert err.code == "artifact_write_destination"
    assert _map_exception_to_exit(err) == _EXIT_CONFIG


def test_local_write_failures_keep_their_existing_classification() -> None:
    """Scoped to remote paths: a local path must not be relabelled.

    A local ``output.path`` already answers exit 8 through the per-recipe
    lock's ``LockPermissionError``; re-classifying it here would move where
    that answer comes from for no benefit.
    """
    for path in ("/var/lib/recotem/model.recotem", "file:///tmp/model.recotem"):
        assert _classify(FileNotFoundError("no such file"), path) is None, (
            f"a local path ({path}) must keep its existing classification"
        )


def test_credential_resolution_failures_keep_their_own_code() -> None:
    """The pre-existing credential code must not be swallowed by the new one."""

    class NoCredentialsError(Exception):
        pass

    err = _classify(NoCredentialsError("Unable to locate credentials"), "s3://b/m")
    assert err is not None
    assert err.code == "artifact_write_credentials", (
        "a credential-resolution failure must keep its more specific code"
    )


def test_transient_remote_write_errors_are_still_unclassified() -> None:
    """A 5xx / timeout is not a config error and must keep exiting 1."""
    assert _classify(TimeoutError("read timed out"), "s3://b/m") is None
    assert _classify(ConnectionResetError("reset by peer"), "s3://b/m") is None


# ---------------------------------------------------------------------------
# R8-P3 — the shapes the *real* services raise
# ---------------------------------------------------------------------------
#
# The block above was built against MinIO / fake-gcs-server / Azurite.  Run
# against real AWS S3, real Google Cloud Storage and real Azure Blob Storage,
# three more failure shapes appeared that no emulator produced, and all three
# reached the operator as exit 1 after the model had already been trained:
#
#   gs  no credentials resolve      gcsfs.retry.HttpError, .code == 401
#   gs  authenticated, no permission  plain OSError("Forbidden: ...")
#   az  AAD identity, no data-plane role
#                                   RuntimeError <- HttpResponseError, 403
#
# gcsfs.retry.validate_response translates 404 to FileNotFoundError but leaves
# 401 as an HttpError (which does not even subclass OSError) and 403 as a bare
# OSError, so neither the isinstance test nor the class-name lists matched.
# The stand-ins below reproduce the attribute shape rather than importing the
# SDKs, which are optional dependencies.


class _GcsHttpError(Exception):
    """Shape of ``gcsfs.retry.HttpError``: status on ``.code``, plain Exception."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _AzureHttpResponseError(Exception):
    """Shape of ``azure.core.exceptions.HttpResponseError``: ``.status_code``."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def test_gcs_unauthenticated_write_is_a_config_error() -> None:
    """gcsfs raises HttpError(401) when no credentials resolve — exit 8, not 1."""
    exc = _GcsHttpError(
        401,
        "Anonymous caller does not have storage.objects.create access to the "
        "Google Cloud Storage object.",
    )
    err = _classify(exc, "gs://some-bucket/out/model.recotem")
    assert err is not None, "the GCS 401 write was left unclassified (exit 1)"
    assert err.code == "artifact_write_credentials"
    assert _map_exception_to_exit(err) == _EXIT_CONFIG


def test_gcs_forbidden_write_is_a_config_error() -> None:
    """gcsfs raises a *bare* OSError for 403 — the commonest GCS mistake."""
    exc = OSError(
        "Forbidden: https://storage.googleapis.com/upload/storage/v1/b/bucket/o\n"
        "sa@project.iam.gserviceaccount.com does not have "
        "storage.objects.create access to the Google Cloud Storage object."
    )
    err = _classify(exc, "gs://some-bucket/out/model.recotem")
    assert err is not None, "the GCS 403 write was left unclassified (exit 1)"
    assert err.code == "artifact_write_destination"
    assert _map_exception_to_exit(err) == _EXIT_CONFIG


def test_azure_missing_data_plane_role_is_a_config_error() -> None:
    """An AAD identity with the control-plane role but no data-plane one."""
    inner = _AzureHttpResponseError(
        403,
        "This request is not authorized to perform this operation using this "
        "permission.\nErrorCode:AuthorizationPermissionMismatch",
    )
    wrapper = RuntimeError("Failed to upload block: This request is not authorized")
    wrapper.__cause__ = inner
    err = _classify(wrapper, "az://some-container/out/model.recotem")
    assert err is not None, "the Azure 403 write was left unclassified (exit 1)"
    assert err.code == "artifact_write_destination"
    assert _map_exception_to_exit(err) == _EXIT_CONFIG


def test_server_side_and_throttling_errors_still_exit_one() -> None:
    """5xx / 429 are transient: they must NOT be relabelled as config errors."""
    for status in (429, 500, 503):
        assert _classify(_GcsHttpError(status, "try again"), "gs://b/m") is None, (
            f"a {status} must stay unclassified so a retry still looks transient"
        )
        assert (
            _classify(_AzureHttpResponseError(status, "server busy"), "az://c/m")
            is None
        )


def test_transient_oserror_subclasses_are_not_caught_by_the_forbidden_match() -> None:
    """Only a bare OSError whose message starts with 'Forbidden:' is a 403."""
    assert _classify(OSError("Input/output error"), "gs://b/m") is None
    assert _classify(ConnectionError("Forbidden: not really"), "gs://b/m") is None


def test_real_service_http_statuses_are_scoped_to_remote_paths() -> None:
    """A local output.path keeps its existing classification (exit 8 via lock)."""
    assert _classify(_GcsHttpError(403, "forbidden"), "/var/lib/out.recotem") is None
    assert _classify(OSError("Forbidden: x"), "/var/lib/out.recotem") is None


# ---------------------------------------------------------------------------
# The quoted SDK text is one line and bounded
# ---------------------------------------------------------------------------
#
# The Azure blob SDK's ``__str__`` is eleven lines: a human sentence, a
# RequestId, a timestamp, an ErrorCode, then the whole XML error document
# repeating all four.  Interpolated raw, recotem's own remedy ("Training
# succeeded but the model was not persisted — ...") landed after ``</Error>``
# on the twelfth line.  ``datasource/sql.py`` already collapses and caps
# SQLAlchemy's text for exactly this reason.

_AZURE_MULTILINE = """The specified container does not exist.
RequestId:00000000-0000-0000-0000-000000000000
Time:2026-01-01T00:00:00.000Z
ErrorCode:ContainerNotFound
Content: <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Error>
  <Code>ContainerNotFound</Code>
  <Message>The specified container does not exist.
RequestId:00000000-0000-0000-0000-000000000000
Time:2026-01-01T00:00:00.000Z</Message>
</Error>"""


class ClientAuthenticationError(Exception):
    """Stand-in for azure.core's error of the same name.

    The class NAME is what ``_CREDENTIAL_ERROR_NAMES`` matches on, so the
    stand-in must be spelled exactly as the SDK spells it -- a leading
    underscore makes it fall through unclassified.
    """


def _multiline_cases():
    """One multi-line exception per branch of ``_artifact_write_credentials_error``.

    Both credential branches and the destination branch build their own
    message, so a helper applied to only some of them must fail here.
    """
    return [
        # destination branch: stdlib errors fsspec raises
        (FileNotFoundError(_AZURE_MULTILINE), "az://c/out.recotem", "then re-run."),
        (PermissionError(_AZURE_MULTILINE), "s3://b/out.recotem", "then re-run."),
        # destination branch: matched by class name
        (
            _AzureHttpResponseError(403, _AZURE_MULTILINE),
            "az://c/out.recotem",
            "then re-run.",
        ),
        # credential branch: matched by class name
        (
            ClientAuthenticationError(_AZURE_MULTILINE),
            "az://c/out.recotem",
            "and re-run.",
        ),
        # credential branch: matched by HTTP 401
        (_GcsHttpError(401, _AZURE_MULTILINE), "gs://b/out.recotem", "and re-run."),
    ]


@pytest.mark.parametrize(("exc", "path", "tail"), _multiline_cases())
def test_write_error_message_is_a_single_line(exc, path, tail) -> None:
    """A multi-line SDK message must not split recotem's own remedy off."""
    err = _classify(exc, path)
    assert err is not None
    message = str(err)
    assert "\n" not in message, f"message spans lines:\n{message}"
    assert message.endswith(tail), (
        f"recotem's remedy must be the tail of the message, got: {message[-80:]!r}"
    )


def test_write_error_message_is_length_capped() -> None:
    """A pathological SDK message cannot flood the log line.

    The cap keeps the HEAD.  Every SDK measured leads with the human sentence
    ("The specified container does not exist") and follows it with request
    ids, timestamps and an XML document; a cap that kept the tail would drop
    the one clause the operator needs and keep the boilerplate.
    """
    from recotem.training.pipeline import _MAX_WRITE_DETAIL

    lead = "The specified bucket does not exist. "
    err = _classify(FileNotFoundError(lead + "x" * 5000), "s3://b/out.recotem")
    assert err is not None
    message = str(err)
    assert "x" * (_MAX_WRITE_DETAIL + 1) not in message
    assert "…" in message
    assert lead.strip() in message, (
        f"the cap must keep the head of the SDK message, got: {message!r}"
    )
    assert message.endswith("then re-run.")


def test_short_write_error_detail_is_preserved_verbatim() -> None:
    """The cap must not truncate the ordinary one-sentence SDK message."""
    err = _classify(
        FileNotFoundError("The specified bucket does not exist"),
        "s3://b/out.recotem",
    )
    assert err is not None
    assert "The specified bucket does not exist" in str(err)
    assert "…" not in str(err)


# ---------------------------------------------------------------------------
# gcsfs asks for the bucket's type over gRPC before it writes, and from 2026.12.0
# raises what that call fails with.  A token request refused there leaves no
# google.auth ``RefreshError`` in the chain: it arrives as a 503 that quotes it.
# ---------------------------------------------------------------------------


def _grpc_token_failure(reason: str) -> Exception:
    """Shape of ``api_core`` ``RetryError`` <- ``ServiceUnavailable`` from gRPC."""

    class ServiceUnavailable(Exception):
        code = 503

    class RetryError(Exception):
        pass

    detail = f"503 Getting metadata from plugin failed with error: {reason}"
    outer = RetryError(f"Timeout of 60.0s exceeded, last exception: {detail}")
    outer.__cause__ = ServiceUnavailable(detail)
    return outer


@pytest.mark.parametrize(
    "reason",
    [
        "('invalid_grant: Invalid JWT Signature.', {'error': 'invalid_grant'})",
        "('invalid_client: The OAuth client was not found.', "
        "{'error': 'invalid_client'})",
        # an apostrophe in the description makes Python quote with "
        "(\"invalid_grant: The key isn't valid.\", {'error': 'invalid_grant'})",
        # GKE / GCE: the metadata server refuses the token (no Workload Identity
        # binding, or no service account attached)
        '("Failed to retrieve http://metadata.google.internal/computeMetadata/v1/'
        "instance/service-accounts/default/token from the Google Compute Engine "
        "metadata service. Status: 403 Response:\\nb'Permission denied'\", "
        "<google.auth.transport.requests._Response object>)",
    ],
)
def test_gcs_refused_key_over_grpc_is_a_config_error(reason) -> None:
    err = _classify(_grpc_token_failure(reason), "gs://some-bucket/model.recotem")
    assert err is not None, "the refused GCS key was left unclassified (exit 1)"
    assert err.code == "artifact_write_credentials"
    assert _map_exception_to_exit(err) == _EXIT_CONFIG


@pytest.mark.parametrize(
    "reason",
    [
        "Service Unavailable",
        "HTTPConnectionPool(host='oauth2.googleapis.com', port=443): "
        "Max retries exceeded with url: /token",
        "('Failed to retrieve http://metadata.google.internal/computeMetadata/v1/"
        "instance/service-accounts/default/token from the Google Compute Engine "
        "metadata service. Compute Engine Metadata server unavailable. "
        "Response status: 503',)",
    ],
)
def test_gcs_token_endpoint_outage_over_grpc_stays_unclassified(reason) -> None:
    """The same 503 wrapper around an outage must keep exiting 1."""
    assert _classify(_grpc_token_failure(reason), "gs://b/m") is None
