"""Control characters must not reach the operator's terminal from recipe or header data.

``recotem._log_safe.escape_control_chars`` existed but was wired only to the
serving-side request path.  Three other values reach a terminal unescaped, and
the mutation matrix that found them could not have: deleting each call site left
the whole suite green because nothing asserted on the bytes.

The recipe-path case needs no key of any kind -- authoring a recipe is enough --
which is why it is pinned here rather than left to the serving tests.
"""

from __future__ import annotations

import pytest

from recotem._log_safe import escape_control_chars
from recotem.datasource.base import DataSourceError
from recotem.datasource.csv import _log_safe_path, _probe_fsspec_path

# ESC + a colour SGR, an OSC window-title sequence, and a BEL terminator: the
# shapes that repaint or retitle a terminal rather than merely look odd.
_HOSTILE = "./ev\x1b[31mIL\x1b[0m\x07\x1b]0;TITLE\x07.csv"


def test_recipe_path_reaches_logs_and_errors_without_control_characters() -> None:
    out = _log_safe_path(_HOSTILE)
    assert "\x1b" not in out, (
        f"raw ESC survived into an operator-facing string: {out!r}"
    )
    assert "\x07" not in out, (
        f"raw BEL survived into an operator-facing string: {out!r}"
    )
    # Escaped, not dropped: the operator still gets to see what was in the recipe.
    assert "\\x1b" in out and "\\x07" in out


def test_a_benign_path_is_returned_unchanged() -> None:
    """Negative control, so the test above cannot pass by mangling everything."""
    assert _log_safe_path("./data/interactions.csv") == "./data/interactions.csv"
    assert _log_safe_path("s3://bucket/key.csv") == "s3://bucket/key.csv"


def test_credential_removal_still_happens_alongside_the_escaping() -> None:
    """The composition must not have dropped the redaction half."""
    out = _log_safe_path("https://u:p@host/a.csv")
    assert "u:p@" not in out
    assert out == "https://host/a.csv"


def test_escape_control_chars_leaves_ordinary_text_alone() -> None:
    """Pins the escape as targeted at control characters, not at 'unusual' text."""
    assert escape_control_chars("ふつうの日本語 text") == "ふつうの日本語 text"
    assert escape_control_chars("") == ""


def test_probe_of_a_missing_file_escapes_the_recipe_path(tmp_path) -> None:
    """``recotem validate`` prints this message verbatim."""
    with pytest.raises(DataSourceError, match="file not found") as exc_info:
        _probe_fsspec_path(str(tmp_path / _HOSTILE), kind="CSV")
    message = str(exc_info.value)
    assert "\x1b" not in message and "\x07" not in message
    assert "\\x1b" in message


@pytest.mark.parametrize("failing", ["resolve", "exists"])
def test_probe_failure_escapes_the_path_and_the_backend_text(
    monkeypatch, failing: str
) -> None:
    """An fsspec backend quotes the path back, unescaped, in its own error."""
    import fsspec

    def _boom(path, *args, **kwargs):
        raise OSError(f"backend refused {_HOSTILE}")

    class _FS:
        exists = staticmethod(_boom)

    monkeypatch.setattr(
        fsspec.core,
        "url_to_fs",
        _boom if failing == "resolve" else lambda path, **kw: (_FS(), path),
    )
    with pytest.raises(DataSourceError) as exc_info:
        _probe_fsspec_path(_HOSTILE, kind="CSV")
    message = str(exc_info.value)
    assert "\x1b" not in message and "\x07" not in message
    assert "backend refused" in message


def test_probe_refusal_of_a_url_escapes_the_recipe_path(monkeypatch) -> None:
    """The SSRF guard quotes the URL back in its refusal."""
    monkeypatch.setenv("RECOTEM_HTTP_ALLOW_PRIVATE", "0")
    with pytest.raises(DataSourceError, match="HTTP probe refused") as exc_info:
        _probe_fsspec_path("http://127.0.0.1/a\x1b\x07.csv", kind="CSV")
    message = str(exc_info.value)
    assert "\x1b" not in message and "\x07" not in message
