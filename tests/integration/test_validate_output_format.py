"""
Integration tests for which mapped format pipeline.Makefile hands to output validation.

Output validation needs structured records. Seven Bridges runs make tsv the primary
format, so validating the primary format skipped every entity. These dry-run the real
`validate-output` recipe and check the `--format` it would pass.
"""

# ruff: noqa: S603 S607

import subprocess
from pathlib import Path

import pytest

root_dir = Path(__file__).parent.parent.parent


@pytest.mark.parametrize(
    ("output_type", "expected"),
    [
        ("tsv jsonl", "jsonl"),
        ("yaml tsv", "yaml"),
        ("tsv jsonl yaml", "jsonl"),
        ("yaml", "yaml"),
        # No structured format emitted: fall back to the primary so the report says why it skipped.
        ("tsv", "tsv"),
    ],
)
def test_validate_output_uses_first_structured_format(tmp_path, output_type, expected):
    """The recipe validates the first structured format in DM_MAP_OUTPUT_TYPE."""
    target = tmp_path / "target.yaml"
    sentinel = tmp_path / "_mapping_complete"
    result = subprocess.run(
        [
            "make",
            "-n",
            "-f",
            "pipeline.Makefile",
            "validate-output",
            f"DM_OUTPUT_DIR={tmp_path}",
            "DM_SCHEMA_NAME=fixture",
            f"MAP_TARGET_SCHEMA_FILE={target}",
            f"MAPPING_SUCCESS_SENTINEL={sentinel}",
            f"DM_MAP_OUTPUT_TYPE={output_type}",
            # Treat the prereqs as up-to-date so the dry run shows only the recipe under test.
            "-o",
            str(target),
            "-o",
            str(sentinel),
        ],
        cwd=str(root_dir),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert f"--format {expected} " in result.stdout
