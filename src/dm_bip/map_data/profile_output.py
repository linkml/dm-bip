"""
Profile mapped output into an aggregate-only summary that is safe to review for release.

The mapped output is participant-level data and stays where it was produced. What a
downstream consumer usually needs is its *shape*: which concepts each entity carries,
how many participants have them, how often each slot is filled, and how its values are
distributed. This module writes that shape as a single JSON document.

The profile is generic. It walks every entity file, groups records by the entity's
concept slot, and profiles every slot it finds, so a new entity or slot is covered
without a code change. Lists of nested objects (the ``observations`` of a
``MeasurementObservationSet``) are profiled as their own entity, and visit attributes
are joined onto every record that references a visit so ages are available everywhere.

Disclosure control is applied to everything written:

- No value is emitted unless at least ``min_cell`` distinct participants share it.
  Rarer values are folded into an ``other`` share, which is itself never left smaller
  than ``min_cell`` participants.
- A concept group, or a whole entity, with fewer than ``min_cell`` participants gets
  no statistics of its own.
- Small groups and rare values are still *named* when they are coded (a CURIE or an
  enum value), so a consumer can represent them instead of losing them. Naming one
  says that between one and ``min_cell - 1`` participants have it, and nothing more.
  Small groups are also described together when their pooled size allows it.
- Counts are rounded to the nearest ``round_to``.
- Numeric slots report mean, standard deviation and quantiles — never a minimum or a
  maximum — and a quantile only when ``min_cell`` participants sit beyond it.
- Identifiers and references report a fill rate and nothing else.

These rules reduce the risk of disclosure; they are not a formal guarantee. A profile
should still be reviewed under the release policy of the environment it was made in.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from dm_bip.map_data.validate_output import load_records

PROFILE_VERSION = 1

# Separator linkml-map uses when it flattens a nested slot into a TSV column.
SEP = "__"

# The slot that says what a record is about. Records are grouped on the first one present.
GROUP_SLOTS = ("observation_type", "condition_concept", "procedure_concept", "drug_concept")

# Entities grouped on something other than a concept. Visits are grouped by name so
# attendance and age are known per visit rather than blurred across all of them.
ENTITY_GROUP_SLOTS = {"Visit": "name"}

# Visit attributes joined onto every record that references a visit.
VISIT_SLOTS = ("name", "visit_category", "age_at_visit_start")

FORMATS = ("tsv", "jsonl", "yaml", "yml", "json")
QUANTILES = (0.05, 0.25, 0.5, 0.75, 0.95)

# A numeric slot with this few distinct values is reported as categories instead.
MAX_NUMERIC_CATEGORIES = 12
MAX_CATEGORIES = 50
NUMERIC_SHARE = 0.95
REFERENCE_SHARE = 0.9
REFERENCE_NAMES = {"id", "identity"}

ALL_RECORDS = "_all"
MISSING_GROUP = "_missing"
PID = "_pid"

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)

# A CURIE (`MONDO:0005148`) or an enum-style value (`STUDY_SITE_VISIT`). Only values
# of this form are ever named without a count: free text and anything that could be
# an identifier are not.
_CODED_RE = re.compile(r"^(?:[A-Za-z][\w.]*:[\w.\-/]+|[A-Z][A-Z_\-]+)$")

# A slot with more rare coded values than this is more likely carrying identifiers
# than a vocabulary, so none of them are named.
MAX_RARE = 500
BELOW_MIN_CELL = "<min_cell"


def _is_missing(value: Any) -> bool:
    """Return True for null scalars and empty lists."""
    if isinstance(value, (list, tuple, dict)):
        return len(value) == 0
    return bool(pd.isna(value))


def _parse_cell(value: Any) -> Any:
    """Turn a stringified list or dict from a TSV cell back into a Python object."""
    if not isinstance(value, str) or not value.startswith(("[", "{")):
        return value
    try:
        return json.loads(value)
    except ValueError:
        pass
    try:
        return ast.literal_eval(value)
    except (ValueError, SyntaxError):
        return value


def _is_coded(value: str) -> bool:
    """Return True for a CURIE or an enum-style value, which name a concept rather than a person."""
    return bool(_CODED_RE.match(value))


def _sig(value: float) -> float:
    """Round to four significant figures."""
    return float(f"{value:.4g}")


def _round_count(count: int, round_to: int) -> int:
    """Round a count to the nearest ``round_to``."""
    if round_to <= 1:
        return int(count)
    return int(round(count / round_to) * round_to)


def find_entity_files(
    mapped_dirs: list[Path], fmt: str | None = None, prefix: str = "", postfix: str = ""
) -> tuple[str, dict[str, list[Path]]]:
    """
    Locate mapped entity files, one list per entity across all directories.

    Args:
        mapped_dirs: Directories holding mapped output, e.g. one per consent group.
        fmt: Format suffix to read. When omitted, the first of :data:`FORMATS` that
            any directory contains is used.
        prefix: Filename prefix the map step put before the entity name, if any.
        postfix: Filename postfix the map step put after the entity name, if any.

    Returns:
        The format read, and a mapping of entity name to its files.

    """
    for candidate in [fmt] if fmt else FORMATS:
        found: dict[str, list[Path]] = {}
        for mapped_dir in mapped_dirs:
            for path in sorted(mapped_dir.glob(f"*.{candidate}")):
                entity = path.stem
                if prefix:
                    entity = entity.removeprefix(f"{prefix}-")
                if postfix:
                    entity = entity.removesuffix(f"-{postfix}")
                found.setdefault(entity, []).append(path)
        if found:
            return candidate, found
    return fmt or FORMATS[0], {}


def load_entity(paths: list[Path]) -> pd.DataFrame:
    """
    Read one entity's files into a single flat frame.

    Nested slots become ``parent__child`` columns, matching the TSV layout, so every
    format is profiled through the same code. Lists are left as Python lists.

    Args:
        paths: Files for one entity, typically one per consent group.

    Returns:
        A frame with one row per record.

    """
    frames = []
    for path in paths:
        if path.suffix == ".tsv":
            frame = pd.read_csv(path, sep="\t", dtype=str)
            for column in frame.columns:
                if frame[column].dropna().str.startswith(("[", "{")).any():
                    frame[column] = frame[column].map(_parse_cell)
        else:
            frame = pd.json_normalize(load_records(path), sep=SEP)
        frames.append(frame)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def add_participant_key(frame: pd.DataFrame) -> pd.DataFrame:
    """
    Add the key used to count distinct participants.

    Args:
        frame: An entity frame.

    Returns:
        The frame with a :data:`PID` column: the participant reference when there is
        one, otherwise the record's own id, otherwise its row number.

    """
    if PID in frame.columns:
        return frame
    frame = frame.copy()
    for column in ("associated_participant", "id"):
        if column in frame.columns:
            frame[PID] = frame[column].where(frame[column].notna(), frame.index.astype(str))
            return frame
    frame[PID] = frame.index.astype(str)
    return frame


def group_slot(entity: str, frame: pd.DataFrame) -> str | None:
    """
    Choose the slot an entity's records are grouped on.

    Args:
        entity: Entity name.
        frame: The entity's records.

    Returns:
        The entity's own grouping slot if it has one, otherwise the first concept slot
        present, otherwise ``None``.

    """
    override = ENTITY_GROUP_SLOTS.get(entity)
    if override in frame.columns:
        return override
    return next((slot for slot in GROUP_SLOTS if slot in frame.columns), None)


def split_children(entity: str, frame: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
    """
    Pull lists of nested objects out into their own frames.

    Args:
        entity: Name of the entity the frame holds.
        frame: An entity frame carrying a :data:`PID` column.

    Returns:
        The frame with each such column replaced by the number of objects it held, and
        the nested objects keyed by ``Entity.slot``. Nested objects inherit the parent's
        participant key and, when they have none of their own, its visit.

    """
    children: dict[str, pd.DataFrame] = {}
    for column in [c for c in frame.columns if c != PID and frame[c].dtype == object]:
        values = frame[column]
        nested = values.map(lambda v: isinstance(v, list) and any(isinstance(item, dict) for item in v))
        if not nested.any():
            continue
        inherited = [PID] + (["associated_visit"] if "associated_visit" in frame.columns else [])
        records = []
        for items, *parent in zip(values[nested], *(frame.loc[nested, c] for c in inherited), strict=True):
            for item in items:
                if isinstance(item, dict):
                    record = dict(zip(inherited, parent, strict=True))
                    record.update({k: v for k, v in item.items() if not (k in record and v is None)})
                    records.append(record)
        frame = frame.copy()
        frame[column] = values.map(lambda v: len(v) if isinstance(v, list) else None)
        child = pd.json_normalize(records, sep=SEP)
        children[f"{entity}.{column}"] = child
        # Which kinds of object travel together (systolic with diastolic) is lost once
        # they are profiled separately, so record each list's combination on the parent.
        slot = group_slot(f"{entity}.{column}", child)
        if slot:
            frame[f"{column}{SEP}groups"] = values.map(
                lambda v, slot=slot: (
                    "|".join(sorted(str(item.get(slot)) for item in v if isinstance(item, dict)))
                    if isinstance(v, list)
                    else None
                )
            )
    return frame, children


def join_visits(frame: pd.DataFrame, visits: pd.DataFrame | None) -> pd.DataFrame:
    """
    Add the referenced visit's attributes to each record.

    Args:
        frame: An entity frame.
        visits: The Visit entity frame, if the output has one.

    Returns:
        The frame with ``associated_visit__<slot>`` columns for each of
        :data:`VISIT_SLOTS` the visits carry.

    """
    if visits is None or "associated_visit" not in frame.columns or "id" not in visits.columns:
        return frame
    lookup = visits.drop_duplicates("id").set_index("id")
    frame = frame.copy()
    for slot in VISIT_SLOTS:
        if slot in lookup.columns:
            frame[f"associated_visit{SEP}{slot}"] = frame["associated_visit"].map(lookup[slot])
    return frame


def _numeric_profile(numbers: pd.Series, pids: pd.Series, min_cell: int) -> dict[str, Any]:
    """Summarise a numeric slot without exposing its extremes."""
    n_participants = pids.nunique()
    profile: dict[str, Any] = {
        "kind": "numeric",
        "integer": bool((numbers == numbers.round()).all()),
        "mean": _sig(numbers.mean()),
        "sd": _sig(numbers.std()) if len(numbers) > 1 else 0.0,
        "quantiles": {},
    }
    for q in QUANTILES:
        if n_participants * min(q, 1 - q) >= min_cell:
            profile["quantiles"][f"p{round(q * 100)}"] = _sig(numbers.quantile(q))
    return profile


def _categorical_profile(values: pd.Series, pids: pd.Series, min_cell: int) -> dict[str, Any]:
    """Report the share of each value that enough participants hold, and the rest as ``other``."""
    table = pd.DataFrame({"value": values.astype(str), "pid": pids})
    stats = table.groupby("value")["pid"].agg(records="size", participants="nunique")
    stats = stats.sort_values("records", ascending=False)
    kept = list(stats.index[stats["participants"] >= min_cell][:MAX_CATEGORIES])

    def other_participants() -> int:
        return table.loc[~table["value"].isin(kept), "pid"].nunique()

    # A small `other` share could be subtracted back out to reveal a rare value, so
    # grow it with the least common kept values until it is no longer small.
    while kept and 0 < other_participants() < min_cell:
        kept.pop()

    total = len(table)
    shares = {value: round(int(stats.loc[value, "records"]) / total, 4) for value in kept}
    other = total - int(stats.loc[kept, "records"].sum())
    profile = {"kind": "categorical", "values": shares, "other": round(other / total, 4)}

    # Name the coded values behind `other` so a consumer can still represent them.
    rare = sorted(value for value in stats.index if value not in kept and _is_coded(value))
    if 0 < len(rare) <= MAX_RARE:
        profile["rare"] = rare
    return profile


def profile_slot(name: str, values: pd.Series, pids: pd.Series, min_cell: int) -> dict[str, Any]:
    """
    Profile one slot within a group of records.

    Args:
        name: Slot name, used to recognise identifiers.
        values: The slot's values, one per record; multivalued slots hold lists.
        pids: Participant key for each record, aligned with ``values``.
        min_cell: Fewest participants that may share a reported value.

    Returns:
        The fill rate, and a numeric or categorical summary unless the slot is empty
        or holds identifiers.

    """
    filled = ~values.map(_is_missing)
    profile: dict[str, Any] = {"fill": round(float(filled.mean()), 4) if len(values) else 0.0}
    if not filled.any():
        return profile

    table = pd.DataFrame({"value": values[filled], "pid": pids[filled]}).explode("value").dropna(subset=["value"])
    if table.empty:
        return profile
    if values[filled].map(lambda v: isinstance(v, list)).any():
        profile["multivalued"] = True

    as_text = table["value"].astype(str)
    if name.split(SEP)[-1] in REFERENCE_NAMES or as_text.str.match(_UUID_RE).mean() >= REFERENCE_SHARE:
        profile["kind"] = "reference"
        return profile

    numbers = pd.to_numeric(table["value"], errors="coerce")
    numeric = numbers.notna()
    if numeric.mean() >= NUMERIC_SHARE and numbers[numeric].nunique() > MAX_NUMERIC_CATEGORIES:
        profile.update(_numeric_profile(numbers[numeric].astype(float), table.loc[numeric, "pid"], min_cell))
        if not numeric.all():
            profile["non_numeric"] = round(float(1 - numeric.mean()), 4)
        return profile

    profile.update(_categorical_profile(table["value"], table["pid"], min_cell))
    return profile


def profile_group(frame: pd.DataFrame, n_study_participants: int, min_cell: int, round_to: int) -> dict[str, Any]:
    """
    Profile one group of records: its size and every slot it carries.

    Args:
        frame: Records of the group, with a :data:`PID` column.
        n_study_participants: Participants in the whole study, for the group's coverage.
        min_cell: Fewest participants that may share a reported value.
        round_to: Counts are rounded to the nearest multiple of this.

    Returns:
        Rounded counts, the share of the study's participants in the group, the
        distribution of records per participant, and a profile of each slot.

    """
    pids = frame[PID]
    n_participants = pids.nunique()
    per_participant = pids.value_counts()
    slots = {}
    for column in frame.columns:
        if column != PID and not frame[column].map(_is_missing).all():
            slots[column] = profile_slot(column, frame[column], pids, min_cell)
    return {
        "n_records": _round_count(len(frame), round_to),
        "n_participants": _round_count(n_participants, round_to),
        "participant_fraction": round(n_participants / n_study_participants, 4) if n_study_participants else None,
        "records_per_participant": profile_slot(
            "records_per_participant", per_participant, per_participant.index.to_series(), min_cell
        ),
        "slots": slots,
    }


def profile_entity(
    frame: pd.DataFrame, n_study_participants: int, min_cell: int, round_to: int, group_by: str | None = None
) -> dict[str, Any]:
    """
    Profile an entity, grouped by its concept slot when it has one.

    Args:
        frame: The entity's records, with a :data:`PID` column.
        group_by: Slot to group records on; ``None`` profiles them as one group.
        n_study_participants: Participants in the whole study.
        min_cell: Fewest participants a reported group or value may have.
        round_to: Counts are rounded to the nearest multiple of this.

    Returns:
        Rounded entity counts, the slot records were grouped on, a profile per group,
        and how many groups were too small to report.

    """
    n_participants = frame[PID].nunique()
    profile: dict[str, Any] = {
        "n_records": _round_count(len(frame), round_to),
        "n_participants": _round_count(n_participants, round_to),
        "group_by": group_by,
        "groups_suppressed": 0,
        "groups": {},
    }
    if n_participants < min_cell:
        # Too small to describe, but not dropped: say it exists and which slots it has.
        present = [c for c in frame.columns if c != PID and not frame[c].map(_is_missing).all()]
        profile.update(
            {"n_records": None, "n_participants": BELOW_MIN_CELL, "suppressed": True, "slots_present": present}
        )
        return profile

    if profile["group_by"] is None:
        profile["groups"][ALL_RECORDS] = profile_group(frame, n_study_participants, min_cell, round_to)
        return profile

    keys = frame[profile["group_by"]].map(lambda v: MISSING_GROUP if _is_missing(v) else str(v))
    rare_keys, rare_frames = [], []
    for key, group in frame.groupby(keys, sort=True):
        if group[PID].nunique() < min_cell:
            profile["groups_suppressed"] += 1
            if _is_coded(key):
                rare_keys.append(key)
                rare_frames.append(group)
            continue
        profile["groups"][key] = profile_group(
            group.drop(columns=profile["group_by"]), n_study_participants, min_cell, round_to
        )

    # Groups too small to describe on their own are named, and described together
    # when together they are large enough, so they can be represented rather than lost.
    if rare_keys:
        pooled = pd.concat(rare_frames).drop(columns=profile["group_by"])
        profile["rare_groups"] = {
            "keys": rare_keys,
            "pooled": (
                profile_group(pooled, n_study_participants, min_cell, round_to)
                if pooled[PID].nunique() >= min_cell
                else None
            ),
        }
    return profile


def build_profile(
    mapped_dirs: list[Path],
    study: str,
    fmt: str | None = None,
    min_cell: int = 10,
    round_to: int = 10,
    prefix: str = "",
    postfix: str = "",
) -> dict[str, Any]:
    """
    Profile every entity found in the mapped output.

    Args:
        mapped_dirs: Directories holding mapped output; records are pooled across them.
        study: Name recorded in the profile.
        fmt: Format suffix to read; detected when omitted.
        min_cell: Fewest participants a reported group or value may have.
        round_to: Counts are rounded to the nearest multiple of this.
        prefix: Filename prefix before the entity name, if any.
        postfix: Filename postfix after the entity name, if any.

    Returns:
        The profile document.

    """
    fmt, files = find_entity_files(mapped_dirs, fmt, prefix, postfix)
    frames: dict[str, pd.DataFrame] = {}
    for entity, paths in files.items():
        frame = add_participant_key(load_entity(paths))
        if frame.empty:
            continue
        frame, children = split_children(entity, frame)
        frames[entity] = frame
        frames.update(children)

    visits = frames.get("Visit")
    counted = frames.get("Participant")
    n_study_participants = (
        counted[PID].nunique() if counted is not None else max((f[PID].nunique() for f in frames.values()), default=0)
    )

    return {
        "profile_version": PROFILE_VERSION,
        "study": study,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_format": fmt,
        "disclosure": {"min_cell": min_cell, "round_to": round_to},
        "n_participants": _round_count(n_study_participants, round_to),
        "entities": {
            entity: profile_entity(
                join_visits(frame, visits), n_study_participants, min_cell, round_to, group_slot(entity, frame)
            )
            for entity, frame in sorted(frames.items())
        },
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        prog="profile_output",
        description="Write an aggregate-only, disclosure-controlled profile of mapped output.",
    )
    parser.add_argument(
        "--mapped-dir", required=True, type=Path, nargs="+", help="Directory holding mapped output (repeatable)"
    )
    parser.add_argument("--study", required=True, help="Study name recorded in the profile")
    parser.add_argument("--output", required=True, type=Path, help="Profile JSON to write")
    parser.add_argument("--format", choices=FORMATS, help="Mapped output format (default: detect)")
    parser.add_argument("--prefix", default="", help="Mapped output filename prefix")
    parser.add_argument("--postfix", default="", help="Mapped output filename postfix")
    parser.add_argument("--min-cell", type=int, default=10, help="Fewest participants behind any reported value")
    parser.add_argument("--round-to", type=int, default=10, help="Round counts to the nearest multiple of this")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    profile = build_profile(
        args.mapped_dir, args.study, args.format, args.min_cell, args.round_to, args.prefix, args.postfix
    )
    if not profile["entities"]:
        print(f"No mapped entity files found in: {', '.join(str(d) for d in args.mapped_dir)}", file=sys.stderr)
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(profile, indent=2) + "\n")

    for entity, entry in profile["entities"].items():
        print(f"  {entity:<40} {len(entry['groups']):>5} groups  {entry['groups_suppressed']:>5} suppressed")
    print(f"Profile written to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
