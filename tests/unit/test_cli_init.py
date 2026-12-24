"""``recotem init``: the starter recipe it writes must validate and train."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from recotem.cli import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def _in_tmp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RECOTEM_SIGNING_KEYS", "test:" + "aa" * 32)
    monkeypatch.delenv("RECOTEM_ARTIFACT_ROOT", raising=False)


def _csv(
    name: str = "interactions.csv",
    header: str = "user_id,item_id",
    times: list[str] | None = None,
    users: int = 12,
    per_user: int = 6,
    items: int = 30,
) -> Path:
    lines = [header]
    for u in range(users):
        for k in range(per_user):
            row = f"u{u},i{(u + k) % items}"
            if times is not None:
                row += f",{times[k]}"
            lines.append(row)
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _recipe(path: str = "recipe.yaml") -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def _assert_validates_and_trains(recipe: str = "recipe.yaml") -> None:
    validated = runner.invoke(app, ["validate", recipe])
    assert validated.exit_code == 0, validated.output
    trained = runner.invoke(app, ["train", recipe, "--quiet"])
    assert trained.exit_code == 0, trained.output
    assert list(Path("artifacts").glob("*.recotem"))


def test_init_writes_a_recipe_that_validates_and_trains() -> None:
    _csv(
        header="user_id,item_id,timestamp",
        times=[str(1_700_000_000 + i) for i in range(6)],
    )

    result = runner.invoke(app, ["init", "interactions.csv"])

    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    recipe = _recipe()
    assert recipe["name"] == "interactions"
    assert recipe["source"] == {"type": "csv", "path": "interactions.csv"}
    assert recipe["schema"] == {
        "user_column": "user_id",
        "item_column": "item_id",
        "time_column": "timestamp",
        "time_unit": "s",
    }
    assert recipe["training"]["split"]["scheme"] == "time_user"
    assert recipe["output"]["path"] == "./artifacts/interactions.recotem"
    for command in (
        "recotem keygen --type signing",
        "recotem validate recipe.yaml",
        "recotem train recipe.yaml",
        "recotem serve --recipes .",
    ):
        assert command in result.stdout
    _assert_validates_and_trains()


def test_init_detects_other_common_names_and_omits_absent_time() -> None:
    _csv(header="userId,movieId")

    result = runner.invoke(app, ["init", "interactions.csv"])

    assert result.exit_code == 0, result.output
    assert _recipe()["schema"] == {"user_column": "userId", "item_column": "movieId"}
    assert _recipe()["training"]["split"]["scheme"] == "random"
    _assert_validates_and_trains()


def test_init_options_override_detection_and_set_output() -> None:
    _csv(
        header="buyer,sku,when", times=[f"2024-01-0{i + 1}T00:00:00" for i in range(6)]
    )
    Path("my recipes").mkdir()

    result = runner.invoke(
        app,
        [
            "init",
            "interactions.csv",
            "--user-column",
            "buyer",
            "--item-column",
            "sku",
            "--time-column",
            "when",
            "--output",
            "my recipes/shop.yaml",
        ],
    )

    assert result.exit_code == 0, result.output
    assert _recipe("my recipes/shop.yaml")["schema"] == {
        "user_column": "buyer",
        "item_column": "sku",
        "time_column": "when",
    }
    assert "recotem train 'my recipes/shop.yaml'" in result.stdout
    assert "recotem serve --recipes 'my recipes'" in result.stdout
    _assert_validates_and_trains("my recipes/shop.yaml")


@pytest.mark.parametrize(
    ("values", "unit"),
    [
        ([str(1_700_000_000_000 + i) for i in range(6)], "ms"),
        ([str(1_700_000_000_000_000 + i) for i in range(6)], "us"),
        ([str(1_700_000_000_000_000_000 + i) for i in range(6)], "ns"),
    ],
)
def test_init_picks_the_unit_of_numeric_timestamps(
    values: list[str], unit: str
) -> None:
    _csv(header="user_id,item_id,timestamp", times=values)

    result = runner.invoke(app, ["init", "interactions.csv"])

    assert result.exit_code == 0, result.output
    assert _recipe()["schema"]["time_unit"] == unit


def test_init_leaves_out_a_detected_time_column_it_cannot_parse() -> None:
    _csv(header="user_id,item_id,date", times=["soon"] * 6)

    result = runner.invoke(app, ["init", "interactions.csv"])

    assert result.exit_code == 0, result.output
    assert "time_column" not in _recipe()["schema"]
    assert "--time-column" in result.output


def test_init_leaves_out_time_when_several_columns_look_like_it() -> None:
    _csv(header="user_id,item_id,date,timestamp", times=["2024-01-01,1"] * 6)

    result = runner.invoke(app, ["init", "interactions.csv"])

    assert result.exit_code == 0, result.output
    assert "time_column" not in _recipe()["schema"]
    assert "--time-column" in result.output


def test_init_exits_3_for_an_unparseable_time_column_given_by_option() -> None:
    _csv(header="user_id,item_id,when", times=["soon"] * 6)

    result = runner.invoke(app, ["init", "interactions.csv", "--time-column", "when"])

    assert result.exit_code == 3, result.output
    assert not Path("recipe.yaml").exists()


@pytest.mark.parametrize(
    ("header", "option"),
    [
        ("buyer,item_id", "--user-column"),
        ("user_id,sku", "--item-column"),
        ("user_id,item_id,user", "--user-column"),
    ],
)
def test_init_exits_3_when_a_required_column_is_not_unambiguous(
    header: str, option: str
) -> None:
    Path("interactions.csv").write_text(f"{header}\n" + "a,b,c\n")

    result = runner.invoke(app, ["init", "interactions.csv"])

    assert result.exit_code == 3, result.output
    assert option in result.output
    for column in header.split(","):
        assert repr(column) in result.output
    assert not Path("recipe.yaml").exists()


def test_init_exits_3_when_an_option_names_an_absent_column() -> None:
    _csv()

    result = runner.invoke(app, ["init", "interactions.csv", "--user-column", "nope"])

    assert result.exit_code == 3, result.output
    assert "'nope'" in result.output
    assert "'user_id'" in result.output


def test_init_exits_2_when_two_roles_name_one_column() -> None:
    _csv()

    result = runner.invoke(
        app,
        ["init", "interactions.csv", "--user-column", "item_id"]
        + ["--item-column", "item_id"],
    )

    assert result.exit_code == 2, result.output
    assert not Path("recipe.yaml").exists()


def test_init_escapes_control_characters_from_the_header() -> None:
    Path("interactions.csv").write_text("bu\x1b[2Jyer,item_id\nu1,i1\n")

    result = runner.invoke(app, ["init", "interactions.csv"])

    assert result.exit_code == 3, result.output
    assert "\x1b" not in result.output
    assert "\\x1b" in result.output


def test_init_refuses_to_overwrite_without_force() -> None:
    _csv()
    Path("recipe.yaml").write_text("mine\n")

    result = runner.invoke(app, ["init", "interactions.csv"])

    assert result.exit_code == 8, result.output
    assert "--force" in result.output
    assert Path("recipe.yaml").read_text() == "mine\n"

    forced = runner.invoke(app, ["init", "interactions.csv", "--force"])
    assert forced.exit_code == 0, forced.output
    assert _recipe()["name"] == "interactions"


def test_init_never_overwrites_its_own_input() -> None:
    path = _csv("data.yaml")
    before = path.read_text()

    result = runner.invoke(
        app, ["init", "data.yaml", "--output", "data.yaml", "--force"]
    )

    assert result.exit_code == 8, result.output
    assert path.read_text() == before


@pytest.mark.parametrize("output", ["recipe.yml", "missing/recipe.yaml"])
def test_init_exits_8_for_an_output_it_cannot_use(output: str) -> None:
    _csv()

    result = runner.invoke(app, ["init", "interactions.csv", "--output", output])

    assert result.exit_code == 8, result.output
    assert not Path(output).exists()


@pytest.mark.parametrize(
    ("csv_name", "recipe_name"),
    [
        ("sales: 2024 #1.csv", "sales_2024_1"),
        ("購買履歴.csv", "recommender"),
        ("~export.csv", "export"),
        ("data dir/[raw] events.v2.csv", "raw_events_v2"),
        ("x" * 80 + ".csv", "x" * 64),
    ],
)
def test_init_handles_awkward_file_names(csv_name: str, recipe_name: str) -> None:
    _csv(csv_name)

    result = runner.invoke(app, ["init", csv_name])

    assert result.exit_code == 0, result.output
    assert _recipe()["name"] == recipe_name
    _assert_validates_and_trains()


def test_init_reads_a_gzipped_csv_by_absolute_path() -> None:
    plain = _csv("plain.csv")
    path = Path("events.csv.gz").resolve()
    path.write_bytes(gzip.compress(plain.read_bytes()))

    result = runner.invoke(app, ["init", str(path)])

    assert result.exit_code == 0, result.output
    assert _recipe()["name"] == "events"
    assert _recipe()["source"]["path"] == str(path)
    _assert_validates_and_trains()


@pytest.mark.parametrize(("per_user", "items"), [(2, 3), (3, 4), (12, 40)])
def test_init_recipe_trains_on_small_data(per_user: int, items: int) -> None:
    _csv(per_user=per_user, items=items)

    result = runner.invoke(app, ["init", "interactions.csv"])

    assert result.exit_code == 0, result.output
    assert _recipe()["training"]["cutoff"] <= items
    _assert_validates_and_trains()


def test_init_exits_3_when_no_user_has_two_items() -> None:
    _csv(per_user=1)

    result = runner.invoke(app, ["init", "interactions.csv"])

    assert result.exit_code == 3, result.output
    assert not Path("recipe.yaml").exists()


@pytest.mark.parametrize("content", ["", "user_id,item_id\n", "user_id,item_id\nu1,\n"])
def test_init_exits_3_for_a_file_without_interactions(content: str) -> None:
    Path("interactions.csv").write_text(content)

    result = runner.invoke(app, ["init", "interactions.csv"])

    assert result.exit_code == 3, result.output
    assert not Path("recipe.yaml").exists()


@pytest.mark.parametrize("csv_name", ["a${HOME}.csv", "a::b.csv"])
def test_init_exits_2_for_a_path_a_recipe_cannot_hold(csv_name: str) -> None:
    _csv(csv_name)

    result = runner.invoke(app, ["init", csv_name])

    assert result.exit_code == 2, result.output
    assert not Path("recipe.yaml").exists()
