"""Tests for the prepare_input data cleaner."""

import gzip

import pytest

from dm_bip.cleaners.prepare_input import (
    clean_dbgap_content,
    filter_to_consent,
    get_consent_code,
    get_required_phts,
    main,
)


class TestGetRequiredPhts:
    """Tests for get_required_phts function."""

    def test_extracts_pht_ids_from_yaml_files(self, tmp_path):
        """Extracts pht IDs from YAML files in a directory."""
        yaml1 = tmp_path / "mapping1.yaml"
        yaml1.write_text("source_table: pht001234\nother_key: value\n")

        yaml2 = tmp_path / "mapping2.yaml"
        yaml2.write_text("tables:\n  - pht005678\n  - pht009999\n")

        result = get_required_phts(tmp_path)

        assert result == {"pht001234", "pht005678", "pht009999"}

    def test_returns_empty_set_for_no_pht_ids(self, tmp_path):
        """Returns empty set when YAML files contain no pht IDs."""
        yaml1 = tmp_path / "mapping.yaml"
        yaml1.write_text("key: value\nother: stuff\n")

        result = get_required_phts(tmp_path)

        assert result == set()

    def test_returns_none_for_nonexistent_directory(self):
        """Returns None when mapping directory doesn't exist."""
        result = get_required_phts("/nonexistent/path")

        assert result is None

    def test_returns_none_for_file_instead_of_directory(self, tmp_path):
        """Returns None when path is a file, not a directory."""
        file_path = tmp_path / "file.yaml"
        file_path.write_text("pht001234")

        result = get_required_phts(file_path)

        assert result is None

    def test_ignores_non_yaml_files(self, tmp_path):
        """Only processes .yaml files, ignores others."""
        yaml_file = tmp_path / "mapping.yaml"
        yaml_file.write_text("table: pht001234\n")

        txt_file = tmp_path / "notes.txt"
        txt_file.write_text("pht999999\n")

        result = get_required_phts(tmp_path)

        assert result == {"pht001234"}
        assert "pht999999" not in result

    def test_handles_duplicate_pht_ids(self, tmp_path):
        """Returns unique set when same pht ID appears multiple times."""
        yaml1 = tmp_path / "mapping1.yaml"
        yaml1.write_text("table: pht001234\nbackup: pht001234\n")

        yaml2 = tmp_path / "mapping2.yaml"
        yaml2.write_text("source: pht001234\n")

        result = get_required_phts(tmp_path)

        assert result == {"pht001234"}


class TestCleanDbgapContent:
    """Tests for clean_dbgap_content function."""

    def test_transforms_header_line(self):
        """Converts ## header line to proper TSV header."""
        lines = ["## dbGaP_Subject_ID\tcol1\tcol2\n"]

        result = list(clean_dbgap_content(iter(lines)))

        assert result == ["dbGaP_Subject_ID\tcol1\tcol2\n"]

    def test_cleans_phv_accessions_in_header(self):
        """Strips version info from phv accessions in header."""
        lines = ["## dbGaP_Subject_ID\tphv00123456.v1.p1.c1\tphv00789012.v2\n"]

        result = list(clean_dbgap_content(iter(lines)))

        assert result == ["dbGaP_Subject_ID\tphv00123456\tphv00789012\n"]

    def test_skips_comment_lines(self):
        """Skips lines starting with # (except ## header)."""
        lines = [
            "# This is a comment\n",
            "# Another comment\n",
            "## dbGaP_Subject_ID\tcol1\n",
            "# More comments after header\n",
            "123\tvalue1\n",
        ]

        result = list(clean_dbgap_content(iter(lines)))

        assert result == ["dbGaP_Subject_ID\tcol1\n", "123\tvalue1\n"]

    def test_skips_duplicate_header_line(self):
        """Skips the names line that follows the ## line."""
        lines = [
            "## dbGaP_Subject_ID\tcol1\n",
            "dbGaP_Subject_ID\tcol1\n",  # Duplicate header to skip
            "123\tvalue1\n",
        ]

        result = list(clean_dbgap_content(iter(lines)))

        assert result == ["dbGaP_Subject_ID\tcol1\n", "123\tvalue1\n"]

    def test_skips_intentionally_blank_lines(self):
        """Skips lines containing 'Intentionally Blank'."""
        lines = [
            "## dbGaP_Subject_ID\tcol1\n",
            "123\tvalue1\n",
            "456\tIntentionally Blank\n",
            "789\tvalue3\n",
        ]

        result = list(clean_dbgap_content(iter(lines)))

        assert result == [
            "dbGaP_Subject_ID\tcol1\n",
            "123\tvalue1\n",
            "789\tvalue3\n",
        ]

    def test_skips_empty_lines(self):
        """Skips empty or whitespace-only lines."""
        lines = [
            "## dbGaP_Subject_ID\tcol1\n",
            "123\tvalue1\n",
            "\n",
            "   \n",
            "456\tvalue2\n",
        ]

        result = list(clean_dbgap_content(iter(lines)))

        assert result == [
            "dbGaP_Subject_ID\tcol1\n",
            "123\tvalue1\n",
            "456\tvalue2\n",
        ]

    def test_passes_through_data_rows(self):
        """Data rows are yielded unchanged."""
        lines = [
            "## dbGaP_Subject_ID\tcol1\tcol2\n",
            "123\tfoo\tbar\n",
            "456\tbaz\tqux\n",
        ]

        result = list(clean_dbgap_content(iter(lines)))

        assert result == [
            "dbGaP_Subject_ID\tcol1\tcol2\n",
            "123\tfoo\tbar\n",
            "456\tbaz\tqux\n",
        ]

    def test_handles_file_with_no_header(self):
        """Handles edge case of file with no ## header line."""
        lines = [
            "# comment only\n",
            "123\tvalue\n",
        ]

        result = list(clean_dbgap_content(iter(lines)))

        assert result == ["123\tvalue\n"]


SUBJECT_MULTI = (
    "# Study accession: phs000280.v8.p2\n"
    "##\tphv00098579.v6.p2\tphv00098580.v6.p2\n"
    "dbGaP_Subject_ID\tSUBJECT_ID\tCONSENT\n"
    "1\tA\t0\n"
    "2\tB\t1\n"
    "3\tC\t2\n"
    "4\tD\t1\n"
)
PER_CONSENT = "##\tphv00000001.v1.p1\ndbGaP_Subject_ID\tX\n2\t5\n"


def _write_gz(path, text):
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(text)


def _consent_dir(tmp_path, consent="c1", multi_pht="pht001440"):
    source = tmp_path / "source"
    source.mkdir()
    _write_gz(source / f"phs000280.v8.{multi_pht}.v6.p2.ARIC_Subject.MULTI.txt.gz", SUBJECT_MULTI)
    _write_gz(source / f"phs000280.v8.pht004063.v2.p1.{consent}.DERIVE13.HMB-IRB.txt.gz", PER_CONSENT)
    mapping = tmp_path / "specs"
    mapping.mkdir()
    (mapping / "participant.yaml").write_text(f"populated_from: {multi_pht}\n")
    return source, mapping


class TestMultiConsentFilter:
    """All-consent (.MULTI.) tables are cut down to the consent group being run."""

    def test_required_phts_ignore_commented_lines(self, tmp_path):
        """A pht named only in a commented-out line is not required."""
        (tmp_path / "a.yaml").write_text("populated_from: pht000001\n#   populated_from: pht000002\n")

        assert get_required_phts(tmp_path) == {"pht000001"}

    def test_consent_code_from_file_names(self, tmp_path):
        """The consent code comes from the per-consent file names."""
        source, _ = _consent_dir(tmp_path, consent="c2")

        assert get_consent_code(source) == "2"

    def test_consent_code_needs_per_consent_files(self, tmp_path):
        """A directory with no per-consent file has no consent code."""
        _write_gz(tmp_path / "phs000280.v8.pht001440.v6.p2.ARIC_Subject.MULTI.txt.gz", SUBJECT_MULTI)

        with pytest.raises(ValueError, match="found: none"):
            get_consent_code(tmp_path)

    def test_consent_code_rejects_mixed_directory(self, tmp_path):
        """A directory mixing consent groups is rejected."""
        source, _ = _consent_dir(tmp_path, consent="c1")
        _write_gz(source / "phs000280.v8.pht004064.v2.p1.c2.OTHER.HMB-IRB.txt.gz", PER_CONSENT)

        with pytest.raises(ValueError, match="found: 1, 2"):
            get_consent_code(source)

    def test_filter_keeps_only_the_consent_group(self):
        """Rows of other consent groups, and consent 0, are dropped."""
        cleaned = clean_dbgap_content(SUBJECT_MULTI.splitlines(keepends=True))

        rows = list(filter_to_consent(cleaned, "phv00098580", "1"))

        assert rows == ["dbGaP_Subject_ID\tphv00098579\tphv00098580\n", "2\tB\t1\n", "4\tD\t1\n"]

    def test_filter_fails_without_the_consent_column(self):
        """A table missing its consent column is an error."""
        cleaned = clean_dbgap_content(SUBJECT_MULTI.splitlines(keepends=True))

        with pytest.raises(ValueError, match="phv99999999 not in header"):
            list(filter_to_consent(cleaned, "phv99999999", "1"))

    def test_multi_table_is_cut_to_the_run_consent_group(self, tmp_path):
        """A c2 run keeps only the c2 rows of the subject table."""
        source, mapping = _consent_dir(tmp_path, consent="c2")
        output = tmp_path / "out"

        main(source=source, mapping=mapping, output=output)

        lines = (output / "pht001440.tsv").read_text().splitlines()
        assert lines[1:] == ["3\tC\t2"]

    def test_unknown_multi_table_fails_the_run(self, tmp_path):
        """An all-consent table the specs use, with no known consent column, fails the run."""
        source, mapping = _consent_dir(tmp_path, multi_pht="pht009999")

        with pytest.raises(SystemExit, match="Failed to process 1 file"):
            main(source=source, mapping=mapping, output=tmp_path / "out")

    def test_unused_multi_table_is_skipped(self, tmp_path):
        """An all-consent table the specs do not use is left out as before."""
        source, mapping = _consent_dir(tmp_path, multi_pht="pht009999")
        (mapping / "participant.yaml").write_text("populated_from: pht004063\n")
        output = tmp_path / "out"

        main(source=source, mapping=mapping, output=output)

        assert not (output / "pht009999.tsv").exists()
        assert (output / "pht004063.tsv").exists()
