"""Tests for the mapped-output profiler and its disclosure controls."""

import json

import pandas as pd
import pytest
import yaml

from dm_bip.map_data.profile_output import (
    ALL_RECORDS,
    PID,
    build_profile,
    main,
    profile_entity,
    profile_slot,
)

MIN_CELL = 10


def write_yaml(path, records):
    """Write records as the multi-document YAML stream linkml-map emits."""
    path.write_text(yaml.safe_dump_all(records))


@pytest.fixture
def mapped_dir(tmp_path):
    """Write mapped output for 40 participants with one visit each."""
    people = [f"p{i:02d}" for i in range(40)]
    write_yaml(tmp_path / "Participant.yaml", [{"id": p, "identity": [f"SUBJ{p}"]} for p in people])
    write_yaml(
        tmp_path / "Visit.yaml",
        [
            {"id": f"v-{p}", "associated_participant": p, "name": "EXAM 1", "age_at_visit_start": 15000 + 100 * i}
            for i, p in enumerate(people)
        ],
    )
    write_yaml(
        tmp_path / "Condition.yaml",
        [
            {
                "id": f"c-{p}",
                "associated_participant": p,
                "associated_visit": f"v-{p}",
                "condition_concept": "MONDO:0005148",
                "condition_status": "PRESENT" if i < 12 else "ABSENT",
            }
            for i, p in enumerate(people)
        ]
        # A concept only three participants have must not appear in the profile.
        + [{"id": f"r-{p}", "associated_participant": p, "condition_concept": "MONDO:0000001"} for p in people[:3]],
    )
    write_yaml(
        tmp_path / "MeasurementObservationSet.yaml",
        [
            {
                "id": f"s-{p}",
                "associated_participant": p,
                "associated_visit": f"v-{p}",
                "observations": [
                    {
                        "id": f"o-{p}",
                        "observation_type": "OMOP:4152194",
                        "value_quantity": {"unit": "mm[Hg]", "value_decimal": 100 + i},
                    }
                ],
            }
            for i, p in enumerate(people)
        ],
    )
    return tmp_path


def test_rare_group_is_named_but_not_described(mapped_dir):
    """A concept held by fewer participants than the threshold is named and gets no statistics."""
    condition = build_profile([mapped_dir], "TEST")["entities"]["Condition"]
    assert list(condition["groups"]) == ["MONDO:0005148"]
    assert condition["groups_suppressed"] == 1
    assert condition["rare_groups"] == {"keys": ["MONDO:0000001"], "pooled": None}


def test_rare_groups_are_described_together_when_large_enough():
    """Small groups that are jointly large enough share one pooled description."""
    frame = pd.DataFrame(
        {
            PID: [f"p{i}" for i in range(60)],
            "condition_concept": ["MONDO:1"] * 40 + ["MONDO:2"] * 7 + ["MONDO:3"] * 7 + ["free text"] * 6,
            "condition_status": ["PRESENT"] * 60,
        }
    )
    profile = profile_entity(frame, 60, MIN_CELL, 10, "condition_concept")
    assert profile["groups_suppressed"] == 3
    assert profile["rare_groups"]["keys"] == ["MONDO:2", "MONDO:3"]
    assert profile["rare_groups"]["pooled"]["slots"]["condition_status"]["values"] == {"PRESENT": 1.0}


def test_rare_coded_values_are_named_and_free_text_is_not():
    """Rare CURIEs and enum values are listed without a share; anything else stays hidden."""
    values = pd.Series(["OMOP:8527"] * 30 + ["OMOP:8657"] * 4 + ["MORE_THAN_ONE"] * 4 + ["SUBJ0042"] * 4)
    pids = pd.Series([f"p{i}" for i in range(42)])
    profile = profile_slot("race", values, pids, MIN_CELL)
    assert profile["values"] == {"OMOP:8527": round(30 / 42, 4)}
    assert profile["rare"] == ["MORE_THAN_ONE", "OMOP:8657"]


def test_group_reports_fill_shares_and_joined_visit_age(mapped_dir):
    """A group carries slot shares and the age of the visit it references."""
    group = build_profile([mapped_dir], "TEST")["entities"]["Condition"]["groups"]["MONDO:0005148"]
    assert group["n_participants"] == 40
    assert group["participant_fraction"] == 1.0
    assert group["slots"]["condition_status"]["values"] == {"ABSENT": 0.7, "PRESENT": 0.3}
    age = group["slots"]["associated_visit__age_at_visit_start"]
    assert age["kind"] == "numeric"
    assert "min" not in age and "max" not in age


def test_nested_objects_are_profiled_as_their_own_entity(mapped_dir):
    """Observations inside a set are grouped by type and inherit the set's visit."""
    entities = build_profile([mapped_dir], "TEST")["entities"]
    group = entities["MeasurementObservationSet.observations"]["groups"]["OMOP:4152194"]
    assert group["slots"]["value_quantity__unit"]["values"] == {"mm[Hg]": 1.0}
    assert group["slots"]["associated_visit__name"]["values"] == {"EXAM 1": 1.0}
    parent = entities["MeasurementObservationSet"]["groups"][ALL_RECORDS]["slots"]
    assert parent["observations"]["fill"] == 1.0
    assert parent["observations__groups"]["values"] == {"OMOP:4152194": 1.0}


def test_visits_are_grouped_by_name(mapped_dir):
    """Each visit is profiled on its own, so attendance and age are known per visit."""
    visit = build_profile([mapped_dir], "TEST")["entities"]["Visit"]
    assert visit["group_by"] == "name"
    assert visit["groups"]["EXAM 1"]["participant_fraction"] == 1.0
    assert visit["groups"]["EXAM 1"]["slots"]["age_at_visit_start"]["kind"] == "numeric"


def test_identifiers_are_never_emitted(mapped_dir):
    """No participant identifier appears anywhere in the written profile."""
    text = json.dumps(build_profile([mapped_dir], "TEST"))
    assert "SUBJp00" not in text
    assert "c-p00" not in text
    assert '"p00"' not in text


def test_counts_are_rounded(mapped_dir):
    """Counts are rounded to the requested multiple."""
    profile = build_profile([mapped_dir], "TEST", round_to=25)
    assert profile["n_participants"] == 50
    assert profile["entities"]["Condition"]["n_records"] == 50


def test_rare_values_fold_into_other_without_leaving_a_small_remainder():
    """A rare value is hidden, and enough is hidden with it that it cannot be subtracted out."""
    values = pd.Series(["A"] * 30 + ["B"] * 12 + ["C"] * 3)
    pids = pd.Series([f"p{i}" for i in range(45)])
    profile = profile_slot("status", values, pids, MIN_CELL)
    assert profile["values"] == {"A": round(30 / 45, 4)}
    assert profile["other"] == round(15 / 45, 4)


def test_value_repeated_by_one_participant_is_not_reported():
    """The threshold counts participants, not records."""
    values = pd.Series(["RARE"] * 50 + ["COMMON"] * 20)
    pids = pd.Series(["p0"] * 50 + [f"q{i}" for i in range(20)])
    profile = profile_slot("status", values, pids, MIN_CELL)
    assert profile["values"] == {}
    assert profile["other"] == 1.0


def test_quantiles_need_enough_participants_beyond_them():
    """Tail quantiles are withheld when too few participants sit beyond them."""
    values = pd.Series(range(100, 160))
    pids = pd.Series([f"p{i}" for i in range(60)])
    assert set(profile_slot("value", values, pids, MIN_CELL)["quantiles"]) == {"p25", "p50", "p75"}

    values = pd.Series(range(1000, 1400))
    pids = pd.Series([f"p{i}" for i in range(400)])
    assert set(profile_slot("value", values, pids, MIN_CELL)["quantiles"]) == {"p5", "p25", "p50", "p75", "p95"}


def test_multivalued_slot_counts_each_value():
    """Each value of a multivalued slot contributes to the shares."""
    values = pd.Series([["X", "Y"]] * 20 + [["X"]] * 20)
    pids = pd.Series([f"p{i}" for i in range(40)])
    profile = profile_slot("race", values, pids, MIN_CELL)
    assert profile["multivalued"] is True
    assert profile["values"] == {"X": round(40 / 60, 4), "Y": round(20 / 60, 4)}


def test_small_entity_is_suppressed():
    """An entity with too few participants reports only that it exists and which slots it has."""
    frame = pd.DataFrame({PID: ["a", "b", "c"], "condition_concept": ["X", "X", "X"]})
    profile = profile_entity(frame, 100, MIN_CELL, 10, "condition_concept")
    assert profile["suppressed"] is True
    assert profile["groups"] == {}
    assert profile["n_records"] is None
    assert profile["n_participants"] == "<min_cell"
    assert profile["slots_present"] == ["condition_concept"]


def test_tsv_and_yaml_give_the_same_profile(mapped_dir, tmp_path_factory):
    """Flattened TSV columns and stringified lists profile the same as nested YAML."""
    tsv_dir = tmp_path_factory.mktemp("tsv")
    for path in mapped_dir.glob("*.yaml"):
        frame = pd.json_normalize(list(yaml.safe_load_all(path.read_text())), sep="__")
        for column in frame.columns:
            if frame[column].map(lambda v: isinstance(v, list)).any():
                frame[column] = frame[column].map(json.dumps)
        frame.to_csv(tsv_dir / f"{path.stem}.tsv", sep="\t", index=False)

    from_yaml = build_profile([mapped_dir], "TEST")
    from_tsv = build_profile([tsv_dir], "TEST")
    assert from_tsv["source_format"] == "tsv"
    assert from_tsv["entities"] == from_yaml["entities"]


def test_main_writes_profile_and_fails_on_empty_input(mapped_dir, tmp_path_factory):
    """The CLI writes the profile, and reports an input directory with nothing to read."""
    out = tmp_path_factory.mktemp("out") / "profile.json"
    assert main(["--mapped-dir", str(mapped_dir), "--study", "TEST", "--output", str(out)]) == 0
    assert json.loads(out.read_text())["study"] == "TEST"

    empty = tmp_path_factory.mktemp("empty")
    assert main(["--mapped-dir", str(empty), "--study", "TEST", "--output", str(out)]) == 1


def test_prefix_and_postfix_are_stripped_from_entity_names(mapped_dir):
    """Entity names are recovered from files the map step named with a prefix and postfix."""
    for path in list(mapped_dir.glob("*.yaml")):
        path.rename(path.with_name(f"SYNTH-{path.stem}--data.yaml"))
    profile = build_profile([mapped_dir], "TEST", prefix="SYNTH", postfix="-data")
    assert "Condition" in profile["entities"]
    assert profile["entities"]["Visit"]["group_by"] == "name"
