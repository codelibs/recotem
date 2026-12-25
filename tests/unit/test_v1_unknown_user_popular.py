"""``on_unknown_user: popular`` -- most popular items for an unknown user.

Popularity is the number of distinct users per item in the loaded model's
training matrix.  The recommender here is a real TopPop so that nothing about
that matrix is assumed by a mock.

The pickle calls below only ever load bytes this module has just dumped itself;
pickle is the artifact payload format (see ``tests/conftest.py``).
"""

from __future__ import annotations

import pickle
from pathlib import Path

import numpy as np
import pytest
import scipy.sparse as sps
from fastapi.testclient import TestClient

from recotem._idmap import IDMappedRecommender
from recotem.recipe.models import Recipe
from recotem.serving.registry import ModelEntry, ModelRegistry
from tests.conftest import ACTIVE_KEY_HEX, build_raw_artifact, build_v1_app
from tests.unit.test_serving_cold_start import _fa_recommender
from tests.unit.test_serving_metrics import reset_metrics_registry  # noqa: F401

_FAKE_SHA256_HEX = "e" * 64


def _popular_recommender() -> IDMappedRecommender:
    """Distinct users per item: i_a=4, i_b=3, i_c=2, i_d=1.

    ``i_d`` carries one interaction of weight 10, so ranking by the matrix SUM
    (what irspack's TopPop scores by) would put it first.
    """
    from irspack import TopPopRecommender

    matrix = sps.csr_matrix(
        np.array(
            [
                [1, 1, 1, 10],
                [1, 1, 1, 0],
                [1, 1, 0, 0],
                [1, 0, 0, 0],
            ],
            dtype=np.float64,
        )
    )
    return IDMappedRecommender(
        TopPopRecommender(matrix).learn(),
        ["u1", "u2", "u3", "u4"],
        ["i_a", "i_b", "i_c", "i_d"],
    )


def _client(recommender=None, *, on_unknown_user="popular", **entry_kwargs):
    registry = ModelRegistry()
    registry.replace(
        "demo",
        ModelEntry(
            name="demo",
            recommender=recommender or _popular_recommender(),
            header={},
            kid="test",
            loaded=True,
            on_unknown_user=on_unknown_user,
            _loaded_marker=(None, _FAKE_SHA256_HEX),
            loaded_at_unix=1747800000.0,
            **entry_kwargs,
        ),
    )
    return TestClient(build_v1_app(registry))


def _ids(items: list[dict]) -> list[str]:
    return [i["item_id"] for i in items]


# ---------------------------------------------------------------------------
# :recommend
# ---------------------------------------------------------------------------


def test_unknown_user_gets_items_ranked_by_distinct_users() -> None:
    r = _client().post(
        "/v1/recipes/demo:recommend", json={"user_id": "nobody", "limit": 3}
    )

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["fallback"] == "popular"
    assert _ids(body["items"]) == ["i_a", "i_b", "i_c"]
    assert [i["score"] for i in body["items"]] == [4.0, 3.0, 2.0]


def test_fallback_applies_exclude_items_and_metadata() -> None:
    """``exclude_items`` back-fills here as on every other path."""
    client = _client(metadata_index={"i_a": {"title": "Alpha"}, "i_c": {"title": None}})
    r = client.post(
        "/v1/recipes/demo:recommend",
        json={"user_id": "nobody", "limit": 3, "exclude_items": ["i_b"]},
    )

    assert r.status_code == 200, r.text
    assert r.json()["items"] == [
        {"item_id": "i_a", "score": 4.0, "title": "Alpha"},
        {"item_id": "i_c", "score": 2.0, "title": None},
        {"item_id": "i_d", "score": 1.0},
    ]


def test_known_user_response_has_no_fallback_field() -> None:
    r = _client().post("/v1/recipes/demo:recommend", json={"user_id": "u4"})

    assert r.status_code == 200, r.text
    assert "fallback" not in r.json()


def test_unknown_user_is_still_404_when_the_recipe_does_not_opt_in() -> None:
    r = _client(on_unknown_user=None).post(
        "/v1/recipes/demo:recommend", json={"user_id": "nobody"}
    )

    assert r.status_code == 404
    assert r.json()["code"] == "UNKNOWN_USER"


def test_user_features_keep_precedence_over_the_fallback() -> None:
    r = _client(_fa_recommender()).post(
        "/v1/recipes/demo:recommend",
        json={"user_id": "nobody", "user_features": {"band": "old"}, "limit": 3},
    )

    assert r.status_code == 200, r.text
    assert len(r.json()["items"]) == 3
    assert "fallback" not in r.json()


def test_user_features_the_model_cannot_use_stay_an_error() -> None:
    """The fallback must not hide that the model cannot do feature cold start."""
    r = _client().post(
        "/v1/recipes/demo:recommend",
        json={"user_id": "nobody", "user_features": {"band": "old"}},
    )

    assert r.status_code == 400, r.text
    assert r.json()["code"] == "FEATURES_NOT_SUPPORTED"


def test_unknown_seed_items_are_not_given_the_fallback() -> None:
    r = _client().post(
        "/v1/recipes/demo:recommend-related", json={"seed_items": ["nothing"]}
    )

    assert r.status_code == 404
    assert r.json()["code"] == "UNKNOWN_SEED_ITEMS"


def test_recommend_related_response_has_no_fallback_field() -> None:
    r = _client().post(
        "/v1/recipes/demo:recommend-related", json={"seed_items": ["i_a"]}
    )

    assert r.status_code == 200, r.text
    assert "fallback" not in r.json()


# ---------------------------------------------------------------------------
# :batch-recommend
# ---------------------------------------------------------------------------


def test_batch_marks_only_the_elements_that_used_the_fallback() -> None:
    r = _client().post(
        "/v1/recipes/demo:batch-recommend",
        json={
            "requests": [
                {"user_id": "nobody", "limit": 2},
                {"user_id": "u4", "limit": 2},
                {"user_id": "nobody", "limit": 2, "exclude_items": ["i_a"]},
            ]
        },
    )

    assert r.status_code == 200, r.text
    unknown, known, excluded = r.json()["results"]
    assert unknown["fallback"] == "popular"
    assert _ids(unknown["items"]) == ["i_a", "i_b"]
    assert known["status"] == "ok"
    assert "fallback" not in known
    assert excluded["fallback"] == "popular"
    assert _ids(excluded["items"]) == ["i_b", "i_c"]
    assert "fallback" not in r.json()


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("reset_metrics_registry")
@pytest.mark.parametrize("verb", ["recommend", "batch-recommend"])
def test_fallback_is_counted_as_a_popular_cold_start(verb: str) -> None:
    pytest.importorskip("prometheus_client")
    from recotem.serving import metrics

    payload = (
        {"user_id": "nobody"}
        if verb == "recommend"
        else {"requests": [{"user_id": "nobody"}]}
    )
    r = _client().post(f"/v1/recipes/demo:{verb}", json=payload)

    assert r.status_code == 200, r.text
    text = metrics.generate_latest()[0].decode()
    assert (
        'recotem_v1_cold_start_requests_total{case="popular",recipe="demo"} 1.0' in text
    )
    assert f'recipe="demo",status="ok",verb="{verb}"' in text


# ---------------------------------------------------------------------------
# IDMappedRecommender.get_popular_items
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "class_name",
    [
        "TopPopRecommender",
        "IALSRecommender",
        "CosineKNNRecommender",
        "RP3betaRecommender",
        "DenseSLIMRecommender",
        "TruncatedSVDRecommender",
        "BPRFMRecommender",
    ],
)
def test_popular_items_survive_serialisation_for_every_algorithm(
    class_name: str,
) -> None:
    """Every supported recommender must still carry its training matrix."""
    irspack = pytest.importorskip("irspack")
    if not hasattr(irspack, class_name):
        pytest.skip(f"{class_name} needs an optional extra")
    rng = np.random.default_rng(0)
    dense = (rng.random((12, 8)) > 0.5).astype(np.float64)
    dense[:, 0] = 1.0
    params = {"n_components": 2} if class_name != "TopPopRecommender" else {}
    if class_name in {
        "CosineKNNRecommender",
        "RP3betaRecommender",
        "DenseSLIMRecommender",
    }:
        params = {}
    wrapped = IDMappedRecommender(
        getattr(irspack, class_name)(sps.csr_matrix(dense), **params).learn(),
        [f"u{u}" for u in range(12)],
        [f"i{i}" for i in range(8)],
    )
    restored = pickle.loads(pickle.dumps(wrapped))  # noqa: S301

    popular = restored.get_popular_items(8)

    assert popular[0] == ("i0", 12.0)
    assert dict(popular) == {f"i{i}": float(n) for i, n in enumerate(dense.sum(axis=0))}


def test_popularity_counts_are_not_persisted_with_the_model() -> None:
    """No artifact format change: the counts are derived, never stored."""
    wrapped = _popular_recommender()
    wrapped.get_popular_items(1)

    assert set(wrapped.__getstate__()) == {
        "recommender",
        "user_ids",
        "item_ids",
        "item_feature_state",
        "user_feature_state",
    }


# ---------------------------------------------------------------------------
# Recipe key
# ---------------------------------------------------------------------------


def _recipe_dict(**extra: object) -> dict:
    return {
        "name": "demo",
        "source": {"type": "csv", "path": "/data/interactions.csv"},
        "schema": {"user_column": "user_id", "item_column": "item_id"},
        "training": {"algorithms": ["TopPop"]},
        "output": {"path": "/data/demo.recotem"},
        **extra,
    }


def test_recipe_key_is_unset_by_default_and_accepts_only_popular() -> None:
    assert Recipe.model_validate(_recipe_dict()).on_unknown_user is None
    assert (
        Recipe.model_validate(_recipe_dict(on_unknown_user="popular")).on_unknown_user
        == "popular"
    )
    with pytest.raises(ValueError, match="on_unknown_user"):
        Recipe.model_validate(_recipe_dict(on_unknown_user="random"))


def test_recipe_hash_is_unchanged_for_a_recipe_without_the_key() -> None:
    """The expected digest was computed before the key existed.

    A change here makes every already-trained artifact log
    ``artifact_recipe_hash_mismatch`` after an upgrade.
    """
    from recotem._recipe_hash import compute_recipe_hash

    assert (
        compute_recipe_hash(Recipe.model_validate(_recipe_dict()))
        == "94f25bf9e4a1c6ae173d8c86204553b4576dbd51ace7fd31bc81783cba8423b5"
    )


def test_recipe_hash_ignores_the_key_when_it_is_set() -> None:
    """It changes what serving answers, not the model, so no retrain is owed."""
    from recotem._recipe_hash import compute_recipe_hash

    assert compute_recipe_hash(
        Recipe.model_validate(_recipe_dict(on_unknown_user="popular"))
    ) == compute_recipe_hash(Recipe.model_validate(_recipe_dict()))


def test_schema_command_includes_the_key() -> None:
    import json

    from typer.testing import CliRunner

    from recotem.cli import app

    result = CliRunner().invoke(app, ["schema"])

    assert result.exit_code == 0, result.stdout
    prop = json.loads(result.stdout)["properties"]["on_unknown_user"]
    assert "popular" in json.dumps(prop)


# ---------------------------------------------------------------------------
# The two load paths carry the key onto the entry
# ---------------------------------------------------------------------------


def _write_model(path: Path) -> None:
    path.write_bytes(
        build_raw_artifact(
            kid="active",
            key_hex=ACTIVE_KEY_HEX,
            header_dict={"recipe_name": "demo", "best_class": "TopPopRecommender"},
            payload_bytes=pickle.dumps(_popular_recommender(), protocol=4),
        )
    )


def test_startup_load_carries_the_key(tmp_path: Path) -> None:
    from recotem.artifact.signing import KeyRing
    from recotem.config import ServeConfig
    from recotem.serving.app import _try_load_artifact

    artifact = tmp_path / "demo.recotem"
    _write_model(artifact)
    data = _recipe_dict(on_unknown_user="popular")
    data["output"] = {"path": str(artifact)}

    entry, reason = _try_load_artifact(
        Recipe.model_validate(data),
        KeyRing(f"active:{ACTIVE_KEY_HEX}"),
        ServeConfig(),
    )

    assert reason == "ok", entry.last_load_error
    assert entry.on_unknown_user == "popular"


def test_hot_swap_picks_up_the_edited_key(tmp_path: Path) -> None:
    """Edit the recipe and retrain: the swapped-in entry follows the file."""
    from tests.unit.test_watcher_live_recipe_body import (
        _build_watcher,
        _recipe_text,
        _rewrite,
        _wait_until,
    )

    artifact = tmp_path / "model.recotem"
    _write_model(artifact)
    plain = _recipe_text(output_path=artifact)
    watcher, registry, _, yaml_path = _build_watcher(tmp_path, plain, artifact)

    def _setting() -> object:
        entry = registry.get("demo")
        return entry.on_unknown_user if entry and entry.loaded else "not loaded"

    watcher.start()
    try:
        assert _wait_until(lambda: _setting() is None)
        first = registry.get("demo")
        _rewrite(yaml_path, plain + "on_unknown_user: popular\n")
        # A new artifact: different bytes, so the watcher rebuilds the entry.
        artifact.write_bytes(
            build_raw_artifact(
                kid="active",
                key_hex=ACTIVE_KEY_HEX,
                header_dict={"recipe_name": "demo", "trained_at": "later"},
                payload_bytes=pickle.dumps(_popular_recommender(), protocol=4),
            )
        )

        assert _wait_until(lambda: registry.get("demo") is not first)
        assert _wait_until(lambda: _setting() == "popular"), _setting()
    finally:
        watcher.stop()
        watcher.join(timeout=5)
