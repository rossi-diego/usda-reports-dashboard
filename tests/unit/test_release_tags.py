"""Release/tag contract helpers and the dataset registry guard (plan §7)."""

from __future__ import annotations

from datetime import date

from usda_reports.publish.catalogue import (
    ALL_DATASETS,
    LEGACY_ALIASES,
    WASDE_DATASETS,
    WASDE_VALUES_COLUMNS,
    WASDE_VALUES_ORDER,
)
from usda_reports.publish.contract import (
    DATA_TAG_RE,
    WEEKLY_TAG_RE,
    datasets_changed,
    is_release_tag,
    pending_assets,
    release_contract_problems,
    weekly_tag,
)


def test_weekly_tags_are_dated_and_never_reused():
    d = date(2026, 11, 12)
    assert weekly_tag(d, set()) == "weekly-2026-11-12"
    assert weekly_tag(d, {"weekly-2026-11-12"}) == "weekly-2026-11-12.2"
    assert weekly_tag(d, {"weekly-2026-11-12", "weekly-2026-11-12.2"}) == "weekly-2026-11-12.3"
    assert WEEKLY_TAG_RE.match("weekly-2026-11-12.2") and not DATA_TAG_RE.match("weekly-2026-11-12")
    assert is_release_tag("data-2026-11") and is_release_tag("weekly-2026-11-12")
    assert not is_release_tag("bronze-store") and not is_release_tag("v2.0.0")


def test_a_weekly_tag_can_never_satisfy_the_latest_contract():
    meta = {"data_release_tag": "weekly-2026-11-12"}
    problems = release_contract_problems("weekly-2026-11-12", meta, ["wasde_full.parquet"])
    assert any("not a data-YYYY-MM tag" in p for p in problems)


def test_datasets_yaml_keeps_the_legacy_values_dataset_byte_stable():
    values = next(d for d in WASDE_DATASETS if d.stem == "wasde__values__v1")
    cols = ", ".join(c.strip() for c in WASDE_VALUES_COLUMNS.split(","))
    assert values.query == f"select {cols} from fct_wasde order by {WASDE_VALUES_ORDER}"
    assert values.csv_gzip and values.model == "fct_wasde"
    assert LEGACY_ALIASES == {
        "wasde__values__v1.parquet": "wasde_full.parquet",
        "wasde__values__v1.csv.gz": "wasde_full.csv.gz",
    }


def test_catalogue_names_follow_the_convention():
    stems = [d.stem for d in ALL_DATASETS]
    assert len(stems) == len(set(stems))
    assert {
        "export_sales__weekly__v1",
        "export_sales__by_country__v1",
        "cross__export_pace__v1",
    } <= set(stems)
    for d in ALL_DATASETS:
        assert d.stem == f"{d.report_id}__{d.dataset}__v{d.major}"
        assert d.coverage and d.release_column


def test_datasets_changed_detects_bytes_new_and_removed_files():
    """A rebuild on top of an immutable weekly-* release cuts a new tag when any hash moved."""
    old = [{"file": "a.parquet", "sha256": "1"}, {"file": "b.csv.gz", "sha256": "2"}]
    assert datasets_changed(old, [dict(e) for e in old]) == []
    assert datasets_changed(old, [old[0], {"file": "b.csv.gz", "sha256": "3"}]) == ["b.csv.gz"]
    assert datasets_changed(old, [*old, {"file": "c.parquet", "sha256": "4"}]) == ["c.parquet"]
    assert datasets_changed(old, old[:1]) == ["b.csv.gz"]


def test_pending_assets_compares_bytes_and_ignores_extra_assets():
    """2026-12-12: a GitHub 500 during `gh release upload --clobber` left data-2026-12 without
    three files. Publishing now uploads only what the release lacks or holds with other bytes,
    and checks the result the same way."""
    local = {"a.parquet": "aa", "b.csv.gz": "bb", "c.json": "cc", "d.csv": "dd", "e.csv": "ee"}
    assets = [
        {"name": "a.parquet", "digest": "sha256:aa", "state": "uploaded"},  # current
        {"name": "b.csv.gz", "digest": "sha256:00", "state": "uploaded"},  # other bytes
        {"name": "d.csv", "digest": None, "state": "uploaded"},  # stored before digests
        {"name": "e.csv", "digest": "sha256:ee", "state": "starter"},  # upload broke off
        {"name": "old.csv", "digest": "sha256:ff", "state": "uploaded"},  # not in this build
    ]
    assert pending_assets(local, assets) == ["b.csv.gz", "c.json", "d.csv", "e.csv"]
    assert pending_assets(local, []) == sorted(local)
    current = [{"name": n, "digest": f"sha256:{h}", "state": "uploaded"} for n, h in local.items()]
    assert pending_assets(local, current) == []


def test_release_pending_cli_prints_only_the_paths_to_upload(tmp_path):
    """The workflow uploads exactly what stdout lists (logs go to stderr). JSON Lines (gh api
    --paginate) and a JSON array are both accepted; no assets means every file is pending."""
    import json
    import subprocess
    import sys

    from usda_reports.publish.catalogue import sha256_file

    def pending(listing, *files):
        cmd = [sys.executable, "-c", "from usda_reports.cli import app; app()", "release-pending"]
        res = subprocess.run(
            [*cmd, str(listing), *map(str, files)], capture_output=True, text=True, check=False
        )
        return res.returncode, res.stdout.splitlines()

    same, changed = tmp_path / "same.parquet", tmp_path / "changed.csv"
    same.write_bytes(b"unchanged")
    changed.write_bytes(b"new bytes")
    assets = [
        {"name": "same.parquet", "digest": f"sha256:{sha256_file(same)}", "state": "uploaded"},
        {"name": "changed.csv", "digest": "sha256:0", "state": "uploaded"},
    ]
    lines, array, empty = tmp_path / "a.jsonl", tmp_path / "a.json", tmp_path / "empty.jsonl"
    lines.write_text("\n".join(json.dumps(a) for a in assets) + "\n", encoding="utf-8")
    array.write_text(json.dumps(assets), encoding="utf-8")
    empty.write_text("", encoding="utf-8")
    assert pending(lines, same, changed) == (0, [str(changed)])
    assert pending(array, same, changed) == (0, [str(changed)])
    assert pending(empty, same, changed) == (0, [str(changed), str(same)])
    dup = tmp_path / "sub"
    dup.mkdir()
    (dup / "same.parquet").write_bytes(b"x")
    assert pending(array, same, dup / "same.parquet")[0] != 0


def test_catalogue_csv_timestamps_are_utc_on_any_machine(tmp_path):
    """*_ts_utc columns print in UTC whatever the machine's zone (byte-reproducible CSVs)."""
    import duckdb

    from usda_reports.publish.catalogue import utc_session

    con = duckdb.connect()
    con.execute("set TimeZone = 'America/Sao_Paulo'")
    con.execute("create table t as select timestamptz '2015-10-01 19:00:00+00' as release_ts_utc")
    out = tmp_path / "t.csv"
    with utc_session(con):
        con.execute(f"copy t to '{out.as_posix()}' (header)")
    text = out.read_text(encoding="utf-8")
    assert "2015-10-01 19:00:00+00" in text and "-03" not in text
    row = con.execute("select current_setting('TimeZone')").fetchone()
    assert row is not None and row[0] == "America/Sao_Paulo"
