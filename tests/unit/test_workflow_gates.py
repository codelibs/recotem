"""Unit tests for the release gates encoded in .github/workflows/.

GitHub provides no dependency edge between workflows, so a gate that lives in
one workflow protects nothing in another.  These tests pin the edges that keep
an unverified or over-privileged build from reaching a registry, because
nothing else in CI parses the workflow files at all.

Tests:
- The job that publishes the image transitively depends on a job that runs
  pytest, so a red test suite blocks the GHCR push.  test.yml runs concurrently
  with docker.yml and cannot block it.
- No workflow grants `packages` at workflow level, and only the job that logs
  in to GHCR grants it at all.  A workflow-level grant is inherited by every
  job that declares no `permissions:` block of its own, including jobs added
  later — so asserting on the default, not just on today's jobs, is what keeps
  the scope from silently spreading.
- The PyPI publish action is pinned to a commit.  It runs in the only job with
  `id-token: write`, and a PyPI filename can never be reused, so a mutable ref
  there is a permanent-consequence supply-chain hole.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def workflow_paths() -> list[Path]:
    """Every file GitHub Actions will run from `.github/workflows`.

    Both extensions, not just `*.yml`: GitHub's workflow-syntax reference says
    a workflow file "must have either a `.yml` or `.yaml` file extension", and
    it runs both identically.  A `*.yml` glob therefore skips a `.yaml`
    workflow silently -- the gates below would keep passing while an unchecked
    workflow ran in CI.  Measured: a probe workflow granting `packages: write`
    and running `uv sync --frozen` was invisible to every gate as `evil.yaml`
    and failed two of them the moment it was renamed `evil.yml`.
    """
    return sorted(
        path
        for path in WORKFLOWS.iterdir()
        if path.is_file() and path.suffix in {".yml", ".yaml"}
    )


# A job that grants no `permissions:` of its own inherits the workflow-level
# block wholesale; GitHub does not intersect it with what the job uses.
_NO_BLOCK = object()


# ---------------------------------------------------------------------------
# Duplicate-key-detecting YAML loader
#
# yaml.safe_load silently keeps the last of a repeated mapping key, which is
# precisely the mutation these tests must not miss: a second `permissions:` or
# `needs:` on a job would parse clean and quietly replace the gate being
# asserted here.  Mirrors the loader in test_k8s_manifests.py.
# ---------------------------------------------------------------------------
class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys instead of taking the last one."""


def _no_duplicate_keys(
    loader: _StrictLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicate_keys
)


def _load(name: str) -> dict[str, Any]:
    return yaml.load((WORKFLOWS / name).read_text(), Loader=_StrictLoader)


def _needs(job: dict[str, Any]) -> list[str]:
    """`needs:` accepts a bare string or a list; normalise to a list."""
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _transitive_needs(jobs: dict[str, Any], start: str) -> set[str]:
    seen: set[str] = set()
    pending = _needs(jobs[start])
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        pending.extend(_needs(jobs[name]))
    return seen


def _runs_pytest(job: dict[str, Any]) -> bool:
    return any("pytest" in str(step.get("run", "")) for step in job.get("steps", []))


def _effective_permissions(
    workflow: dict[str, Any], job: dict[str, Any]
) -> dict[str, str] | object:
    """What the job actually holds: its own block, else the workflow default."""
    return job.get("permissions", workflow.get("permissions", _NO_BLOCK))


def test_docker_push_waits_on_the_test_suite() -> None:
    """A red pytest must stop the image reaching GHCR.

    docker.yml, test.yml and publish.yml all start at once on a version tag.
    publish.yml protects PyPI with its own `test` job; without the equivalent
    edge here, `build` pushed to GHCR — moving the mutable `latest` tag on
    every push to main — while pytest was still running or had already failed.
    """
    jobs = _load("docker.yml")["jobs"]
    upstream = _transitive_needs(jobs, "build")
    testing = {name for name in upstream if _runs_pytest(jobs[name])}
    assert testing, (
        f"docker.yml's `build` job depends on {sorted(upstream)}, none of "
        "which runs pytest — a failing test suite would not stop the image "
        "being pushed to GHCR"
    )


def test_docker_push_runs_of_one_ref_do_not_overlap() -> None:
    """An older run must not finish last and move `main` / `latest` backwards.

    The group sits on the workflow, not on `build`: a job-level group orders
    jobs by when their gates finish, so an older run with slower gates would
    still push last.  Nothing is cancelled, tag builds included.
    """
    concurrency = _load("docker.yml")["concurrency"]
    assert "github.ref" in concurrency["group"]
    # Pull request runs never push, so they keep running side by side.
    assert "github.run_id" in concurrency["group"]
    assert concurrency.get("cancel-in-progress", False) is False


def test_trivy_skips_pull_requests_without_skipping_build() -> None:
    """A base-image CVE must not turn every open PR red.

    `trivy` is skipped on pull_request, and a skipped `needs` dependency would
    skip `build` too unless `build` has its own `if:`.
    """
    jobs = _load("docker.yml")["jobs"]
    assert jobs["trivy"].get("if") == "github.event_name != 'pull_request'"
    assert "trivy" in _needs(jobs["build"])
    assert "failure()" in str(jobs["build"].get("if", ""))


def test_no_workflow_grants_packages_write_by_default() -> None:
    """A workflow-level grant reaches every job that declares no block.

    docker.yml used to grant `packages: write` here, so `smoke` and `trivy` —
    which only build and execute the image locally — held registry write, and
    so would any job added later.
    """
    paths = workflow_paths()
    assert paths, (
        f"no workflow files found under {WORKFLOWS}; this gate iterates an "
        "empty list and passes without checking anything"
    )
    for path in paths:
        permissions = _load(path.name).get("permissions") or {}
        assert "packages" not in permissions, (
            f"{path.name} grants `packages` at workflow level; every job "
            "without its own `permissions:` block inherits registry write. "
            "Grant it on the job that pushes instead."
        )


def test_only_the_publishing_job_can_write_to_the_registry() -> None:
    """`build` is the only job that logs in to the registry."""
    workflow = _load("docker.yml")
    jobs = workflow["jobs"]
    privileged = {
        name
        for name, job in jobs.items()
        if "packages" in (_effective_permissions(workflow, job) or {})
    }
    assert privileged == {"build"}, (
        f"jobs holding `packages` scope: {sorted(privileged)}; only `build` "
        "logs in to GHCR, so any other entry is scope the job never uses"
    )


@pytest.mark.parametrize("workflow_file", [p.name for p in workflow_paths()])
def test_pypi_publish_action_is_pinned_to_a_commit(workflow_file: str) -> None:
    """`@release/v1` is a branch: its tip decides what runs under OIDC."""
    for line in (WORKFLOWS / workflow_file).read_text().splitlines():
        if "pypa/gh-action-pypi-publish@" not in line:
            continue
        ref = line.split("pypa/gh-action-pypi-publish@", 1)[1].split()[0]
        assert re.fullmatch(r"[0-9a-f]{40}", ref), (
            f"{workflow_file} uses pypa/gh-action-pypi-publish@{ref}; pin it to "
            "a full commit SHA (with the version in a trailing comment) — this "
            "action runs in the job holding `id-token: write` and a PyPI "
            "filename can never be reused"
        )


# ---------------------------------------------------------------------------
# The milestone-landed gate.
#
# A PR can read MERGED on GitHub and still not be in main (a stacked PR whose
# base was squash-merged first lands on an orphan).  Nothing else in the repo
# asks the question: check-release-tag.sh compares file contents and executes
# no git or API call, and no workflow ran `git merge-base`.  These tests pin
# the three things the gate needs in order to work at all — each is silently
# satisfiable-looking and would make the gate pass without checking anything.
# ---------------------------------------------------------------------------

_MILESTONE_SCRIPT = "check-milestone-landed.sh"


def _guard_job() -> dict[str, Any]:
    return _load("publish.yml")["jobs"]["guard"]


def _step_running(job: dict[str, Any], script: str) -> dict[str, Any] | None:
    for step in job.get("steps", []):
        if script in str(step.get("run", "")):
            return step
    return None


def test_release_runs_the_milestone_landed_check() -> None:
    """Removing the step is the obvious way to lose the gate."""
    assert _step_running(_guard_job(), _MILESTONE_SCRIPT) is not None, (
        "publish.yml no longer runs the milestone-landed check, so a PR marked "
        "MERGED but absent from the tree would ship unnoticed again"
    )


def test_the_milestone_check_script_is_executable_and_present() -> None:
    script = REPO_ROOT / ".github" / "scripts" / _MILESTONE_SCRIPT
    assert script.is_file(), f"{_MILESTONE_SCRIPT} is missing"
    text = script.read_text()
    assert "merge-base --is-ancestor" in text, (
        "the ancestry test is the whole check; without it the script reports "
        "success for a question it never asked"
    )


def test_the_guard_job_checks_out_full_history() -> None:
    """A shallow clone cannot answer an ancestry question.

    The script refuses rather than guessing, so losing `fetch-depth: 0` turns
    the gate into a hard failure rather than a silent pass — but it still stops
    releases, so pin it here where the reason is written down.
    """
    checkout = next(
        (s for s in _guard_job()["steps"] if "actions/checkout" in str(s.get("uses"))),
        None,
    )
    assert checkout is not None
    assert (checkout.get("with") or {}).get("fetch-depth") == 0, (
        "the milestone check needs full history; a shallow checkout cannot "
        "resolve merge commits or answer merge-base --is-ancestor"
    )


def test_the_guard_job_can_read_pull_requests() -> None:
    """Reading the milestone needs a scope the workflow default does not grant.

    publish.yml's workflow-level default is `contents: read` only, so without a
    job-level block the gh call 404s and the gate cannot run.
    """
    workflow = _load("publish.yml")
    perms = _effective_permissions(workflow, workflow["jobs"]["guard"])
    assert perms is not _NO_BLOCK, "the guard job declares no permissions block"
    assert perms.get("pull-requests") == "read", (  # type: ignore[union-attr]
        "the guard job cannot read the release milestone's pull requests"
    )
    assert perms.get("contents") == "read", (  # type: ignore[union-attr]
        "the guard job still needs contents: read to check out the repository"
    )


def test_reland_record_rows_are_well_formed() -> None:
    """A malformed row is silently ignored by the script, so pin the shape.

    Each non-comment row must be three tab-separated fields whose first two are
    PR numbers — the script skips anything else, which would quietly turn a
    recorded re-land back into an unexplained absence.
    """
    record = REPO_ROOT / ".github" / "relanded-prs.tsv"
    if not record.is_file():
        pytest.skip("no re-land record in this tree")
    for lineno, line in enumerate(record.read_text().splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = line.split("\t")
        assert len(fields) >= 3, f"{record.name}:{lineno} is not tab-separated"
        assert fields[0].strip().isdigit(), f"{record.name}:{lineno} bad original PR"
        assert fields[1].strip().isdigit(), f"{record.name}:{lineno} bad replacement PR"
        assert fields[2].strip(), f"{record.name}:{lineno} has no reason"


# ---------------------------------------------------------------------------
# The PR trigger must cover the trees the suite reads
#
# Much of this suite resolves REPO_ROOT and asserts against the *real*
# examples/, helm/ and .github/ trees rather than a fixture.  A `paths:` filter
# that omits one of those makes those tests unfalsifiable at PR time for
# precisely the change they exist to police -- the suite is green because it
# never ran, which is indistinguishable from green because it passed.
#
# Measured on PR #214, which changed a single file under the docs/ tree of the
# day: `repos/codelibs/recotem/commits/<head>/check-runs` reports total_count=2,
# both CodeQL.  No pytest, no ruff, no manifests, no e2e.
#
# That is how `ghcr.io/codelibs/recotem:2.0.0` reached docs/upgrading.md and
# made the v2.1.0 tag unreachable through the documented release procedure
# while every check was green.  #385 has since moved that tree out of this
# repository, so docs/ has no row below and no entry in the filter: the table
# names trees a test on main actually reads, and a row for a path that cannot
# exist would pass whatever the filter said.
# ---------------------------------------------------------------------------

# One real path per tree, with a test on main that reads it.  The point is the
# tree, not the file: each entry stands for every test that reaches into it.
_TREES_THE_SUITE_READS = [
    ("examples/k8s/cronjob.yaml", "test_k8s_manifests.py reads examples/k8s/"),
    ("helm/recotem/values.yaml", "test_k8s_manifests.py renders the real chart"),
    (".github/scripts/check-release-tag.sh", "test_check_release_tag.py runs it"),
    (".github/workflows/publish.yml", "test_workflow_gates.py -- this file"),
    (".github/relanded-prs.tsv", "test_reland_record_rows_are_well_formed"),
    ("src/recotem/version.py", "the package under test"),
    ("tests/unit/test_workflow_gates.py", "the suite itself"),
    ("pyproject.toml", "test_packaging_metadata.py"),
    ("uv.lock", "test_lockfile_validation.py"),
]


def _pr_paths(name: str) -> list[str]:
    # YAML 1.1 parses a bare `on:` key as the boolean True, not the string.
    trigger = _load(name)[True]
    return list(trigger["pull_request"].get("paths", []))


def _matches(path: str, pattern: str) -> bool:
    """GitHub path-filter globbing: `**` crosses `/`, a single `*` does not."""
    regex = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    return re.fullmatch(regex, path) is not None


def test_pr_trigger_covers_the_trees_the_suite_reads() -> None:
    """Every tree the suite asserts against must be able to trigger it."""
    paths = _pr_paths("test.yml")
    missing = [
        f"{path}  ({why})"
        for path, why in _TREES_THE_SUITE_READS
        if not any(_matches(path, pattern) for pattern in paths)
    ]
    assert not missing, (
        "test.yml's pull_request paths do not cover trees this suite reads, so "
        "a PR changing only one of them runs no tests at all:\n  "
        + "\n  ".join(missing)
        + f"\n\npaths: {paths}"
    )


def test_the_pr_trigger_is_still_a_filter() -> None:
    """Anti-vacuity control for the test above.

    Replacing the list with a blanket `**` would satisfy every assertion there
    while asserting nothing about coverage.  A path no test reads must still
    fail to match, so the filter is doing real work rather than being a
    tautology.  If a test ever does read LICENSE, add it to the table above
    and pick a different sentinel here -- deliberately, not by widening.
    """
    paths = _pr_paths("test.yml")
    assert paths, "test.yml's pull_request trigger has no paths filter at all"
    assert not any(_matches("LICENSE", pattern) for pattern in paths), (
        "test.yml's pull_request paths match LICENSE, which no test reads — "
        f"the filter has been widened to a tautology: {paths}"
    )
