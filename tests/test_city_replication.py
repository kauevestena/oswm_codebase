"""Offline replication tests with real PBFs and compressed OSM change files."""

from datetime import date, datetime, timedelta, timezone
import gzip
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import osmium
from osmium.replication import OsmosisState, ReplicationServer
import pytest
from shapely.geometry import box, mapping

import city_checkpoint
import city_replication
import prepare_daily_replication
from benchmarks.city_replication_history import replay_history
from boundary_acquisition import BoundaryAcquisitionError
from city_checkpoint import RegionalRefreshRequired, latest_refresh_slot, load_refresh_day, maintain_checkpoint
from city_replication import ReplicationError, audit, buffered_bounds, setup_checkpoint, source_state, write_seed
from pbf_acquisition import checkpoint_checksum
from time_utils import isoformat_utc


FEED = "https://download.geofabrik.de/test/updates"
START = datetime(2026, 12, 6, tzinfo=timezone.utc)
CITY = box(0, 0, .01, .01)


def node(identifier, lon, version=1):
    return f'<node id="{identifier}" lon="{lon}" lat="0.004" version="{version}"/>'


def way(identifier, refs, version=1, highway="footway"):
    members = "".join(f'<nd ref="{ref}"/>' for ref in refs)
    tag = f'<tag k="highway" v="{highway}"/>' if highway else ""
    return f'<way id="{identifier}" version="{version}">{members}{tag}</way>'


def snapshot(tmp_path, sequence, objects, *, feed=FEED):
    xml = tmp_path / f"{sequence}.osm"
    xml.write_text(f'<osm version="0.6">{"".join(objects)}</osm>')
    pbf = tmp_path / f"{sequence}.osm.pbf"
    header = osmium.io.Header()
    header.set("osmosis_replication_base_url", feed)
    header.set("osmosis_replication_sequence_number", str(sequence))
    header.set("osmosis_replication_timestamp", isoformat_utc(START + timedelta(days=sequence - 10)))
    with osmium.SimpleWriter(str(pbf), header=header) as writer:
        for item in osmium.FileProcessor(xml):
            writer.add(item)
    return pbf


class RecordedDiff(ReplicationServer):
    def __init__(self, changes, *, missing=False):
        super().__init__(FEED)
        self.changes = {11: changes} if isinstance(changes, str) else changes
        self.missing = missing

    def get_state_info(self, seq=None, retries=2):
        sequence = max(self.changes) if seq is None else seq
        return OsmosisState(sequence, START + timedelta(days=sequence - 10))

    def get_diff_block(self, seq):
        if self.missing:
            raise OSError("Missing test diff")
        return gzip.compress(f'<osmChange version="0.6">{self.changes[seq]}</osmChange>'.encode())


@pytest.mark.parametrize("hosted", [False, True], ids=["local", "hosted"])
def test_daily_replication_bootstraps_a_bare_node_and_then_uses_diffs(tmp_path, monkeypatch, hosted):
    monkeypatch.chdir(tmp_path)
    boundary = Path("data/boundaries")
    config = SimpleNamespace(
        CITY_NAME="Test City", CITY_SHORTNAME="test_city", METADATA_TIMEZONE="UTC",
        BOUNDING_BOX=(0, 0, 0.01, 0.01), PBF_REGION="test",
        boundaries_folderpath=str(boundary),
        boundaries_geojson_path=str(boundary / "polygon.geojson"),
        boundaries_md_path=str(boundary / "metadata.json"),
        boundaries_path=str(boundary / "polygon.parquet"),
        boundaries_infos_path=str(boundary / "infos.json"),
        updating_infos_path="data/updates/registry.json",
        data_updating_path="data/updates/index.html",
    )
    monkeypatch.setitem(sys.modules, "constants", config)
    source = Path(prepare_daily_replication.__file__).with_name("functions.py")
    spec = importlib.util.spec_from_file_location("bootstrap_fixture_functions", source)
    boundary_functions = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(boundary_functions)
    monkeypatch.setitem(sys.modules, "functions", boundary_functions)

    def resolve(*args, **kwargs):
        if not hosted:
            raise BoundaryAcquisitionError("Unavailable in the local fixture")
        return mapping(CITY), {"osm_id": 123}

    monkeypatch.setattr(boundary_functions, "resolve_boundary", resolve)
    monkeypatch.setenv("OSWM_REPLICATION_CHECKPOINT", str(city_replication.CHECKPOINT))
    monkeypatch.delenv("OSWM_REPLICATION_NODE", raising=False)
    monkeypatch.delenv("OSWM_REPLICATION_SCHEDULE", raising=False)
    if hosted:
        schedule = tmp_path / "schedule.csv"
        schedule.write_text("node_id,day_of_month\ntest_city,11\n")
        monkeypatch.setenv("OSWM_REPLICATION_SCHEDULE", str(schedule))

    first = [node(1, .001), node(2, .003), way(10, (1, 2))]
    regional = snapshot(tmp_path, 10, first)
    changed_way = way(10, (1, 2), version=2, highway="pedestrian")
    monkeypatch.setattr(city_checkpoint, "ReplicationServer",
                        lambda url: RecordedDiff(f"<modify>{changed_way}</modify>"))
    clock = SimpleNamespace(now=lambda zone: START)
    monkeypatch.setattr(prepare_daily_replication, "datetime", clock)

    downloads = []

    def download(bounds, **options):
        assert bounds.covers(CITY)
        assert options["region"] == "test"
        downloads.append(regional)
        return regional, {}

    monkeypatch.setattr(prepare_daily_replication, "regional_snapshot", download)
    assert prepare_daily_replication.main() == 10
    assert (boundary / "polygon.parquet").is_file()
    assert json.loads((boundary / "infos.json").read_text())["name"] == config.CITY_NAME
    metadata = json.loads((boundary / "metadata.json").read_text())
    assert metadata == ({"osm_id": 123} if hosted else {"class": "bounding_box"})

    checkpoint = city_replication.CHECKPOINT
    state = source_state(checkpoint)
    assert state.sequence == 10
    acquisition = Path("data/updates/acquisition.json")
    acquisition.parent.mkdir()
    acquisition.write_text(json.dumps({
        "provider": "geofabrik_city_replication", "source_url": state.url,
        "sequence": state.sequence, "sha256": checkpoint_checksum(checkpoint),
        "snapshot_timestamp": isoformat_utc(state.timestamp),
    }))
    clock.now = lambda zone: START + timedelta(days=1)
    assert prepare_daily_replication.main() == 10
    assert source_state(checkpoint).sequence == 11
    assert downloads == [regional]

    config.CITY_NAME = "Different City"
    with pytest.raises(RuntimeError, match="Boundary data belongs to Test City"):
        prepare_daily_replication.main()


@pytest.mark.parametrize(("metres", "matches"), [(0, False), (250, True)])
def test_buffer_retains_unchanged_references_for_a_retagged_way(tmp_path, metres, matches):
    nodes = [node(1, .001), node(2, .003), node(3, .0108), node(4, .0115)]
    old_way = way(10, (1, 2))
    new_way = way(10, (1, 2, 3, 4), version=2, highway="pedestrian")
    removed = way(11, (1, 2))
    retagged = way(12, (1, 2), version=2, highway="")
    source = snapshot(tmp_path, 10, [*nodes, old_way, removed, way(12, (1, 2))])
    reference = snapshot(tmp_path, 11, [*nodes, new_way, retagged])
    checkpoint = tmp_path / "data/replication/city.osm.pbf"
    write_seed(source, checkpoint, buffered_bounds(CITY, metres))
    diff = f'<modify>{new_way}{retagged}</modify><delete><way id="11" version="2" visible="false"/></delete>'
    with RecordedDiff(diff) as server:
        report = audit(checkpoint, reference, CITY, metres, advance=True, server=server)
    assert report["city"]["matches"] is matches
    assert report["buffered"]["matches"] is matches
    assert report["city"]["expected"]["w"] == 1
    assert source_state(checkpoint).sequence == (11 if matches else 10)
    if not matches:
        assert report["city"]["dangling_references"]["sample"] == [("n", 3), ("n", 4)]


@pytest.mark.parametrize("reseed", [False, True])
def test_node_only_edit_can_pull_an_unknown_way_into_the_city(tmp_path, reseed):
    baseline = [node(1, .001), node(2, .002), node(3, .04), node(4, .05), way(10, (1, 2)), way(20, (3, 4))]
    changed = node(3, .005, version=2)
    source = snapshot(tmp_path, 10, baseline)
    reference = snapshot(tmp_path, 11, [*baseline[:2], changed, *baseline[3:]])
    checkpoint = tmp_path / "data/replication/city.osm.pbf"
    write_seed(source, checkpoint, buffered_bounds(CITY, 1000))
    with RecordedDiff(f"<modify>{changed}</modify>") as server:
        report = audit(checkpoint, reference, CITY, 1000, advance=True,
                       reseed_on_mismatch=reseed, server=server)
    assert report["city"]["missing"]["sample"] == [("n", 3), ("n", 4), ("w", 20)]
    assert report["city"]["dangling_references"]["count"] == 0
    assert report["checkpoint_action"] == ("reseeded" if reseed else "preserved")
    assert source_state(checkpoint).sequence == (11 if reseed else 10)


@pytest.mark.parametrize("disk_index", [False, True])
def test_segment_crossing_and_relation_members_are_kept(tmp_path, monkeypatch, disk_index):
    if disk_index:
        monkeypatch.setattr(city_replication, "IN_MEMORY_INDEX_MAX_PBF_BYTES", 0)
    ring = (
        '<relation id="30" version="1">'
        '<member type="way" ref="21" role="outer"/><member type="way" ref="22" role="outer"/>'
        '<tag k="type" v="multipolygon"/><tag k="highway" v="pedestrian"/></relation>'
    )
    source = snapshot(tmp_path, 10, [
        node(1, -.02), node(2, .02),
        '<node id="3" lon="0.02" lat="0.02"/><node id="4" lon="-0.02" lat="0.02"/>',
        way(10, (1, 2)), way(21, (2, 3, 4), highway=""), way(22, (4, 1, 2), highway=""), ring,
    ])
    checkpoint = tmp_path / "city.osm.pbf"
    write_seed(source, checkpoint, CITY.bounds)
    retained = {(item.type_str(), item.id) for item in osmium.FileProcessor(checkpoint)}
    assert {("n", 3), ("w", 10), ("w", 21), ("w", 22), ("r", 30)} <= retained


def test_missing_diff_and_changed_extent_do_not_replace_a_checkpoint(tmp_path):
    objects = [node(1, .001), node(2, .002), way(10, (1, 2))]
    source = snapshot(tmp_path, 10, objects)
    reference = snapshot(tmp_path, 11, objects)
    checkpoint = tmp_path / "city.osm.pbf"
    write_seed(source, checkpoint, CITY.bounds)
    original = checkpoint.read_bytes()
    with RecordedDiff("", missing=True) as server:
        with pytest.raises(ReplicationError, match="extent"):
            audit(checkpoint, reference, CITY, 250, advance=True, server=server)
        with pytest.raises(ReplicationError, match="Could not retrieve"):
            audit(checkpoint, reference, CITY, 0, advance=True, server=server)
    assert checkpoint.read_bytes() == original


@pytest.mark.parametrize(("maximum", "attempted", "selected"), [
    (8000, [1000, 2000], 2000),
    (1500, [1000, 1500], None),
])
def test_setup_retries_from_the_baseline_after_a_later_mismatch(tmp_path, maximum, attempted, selected):
    baseline = [node(1, .001), node(2, .002), node(3, .025), node(4, .026), way(10, (1, 2)), way(20, (3, 4))]
    first_change = node(1, .0012, version=2)
    second_change = node(3, .005, version=2)
    source = snapshot(tmp_path, 10, baseline)
    first = snapshot(tmp_path, 11, [first_change, *baseline[1:]])
    second = snapshot(tmp_path, 12, [first_change, baseline[1], second_change, *baseline[3:]])
    checkpoint = tmp_path / "data/replication/city.osm.pbf"
    changes = {11: f"<modify>{first_change}</modify>", 12: f"<modify>{second_change}</modify>"}
    with RecordedDiff(changes) as server:
        report = setup_checkpoint(source, [first, second], checkpoint, CITY, max_metres=maximum, server=server)
    assert report["selected_buffer_metres"] == selected
    assert [attempt["buffer_metres"] for attempt in report["attempts"]] == attempted
    assert [[audit_result["sequence"] for audit_result in attempt["audits"]]
            for attempt in report["attempts"]] == [[11, 12], [11, 12]]
    assert not report["attempts"][0]["audits"][-1]["city"]["matches"]
    if selected is not None:
        assert source_state(checkpoint).sequence == 12
        assert city_replication.checkpoint_matches(checkpoint, buffered_bounds(CITY, selected))
        original = checkpoint.read_bytes()
        with pytest.raises(ReplicationError, match="new checkpoint path"):
            setup_checkpoint(source, [first, second], checkpoint, CITY)
        assert checkpoint.read_bytes() == original
    else:
        assert not checkpoint.exists()


def test_setup_rejects_nonconsecutive_references_before_installing(tmp_path):
    objects = [node(1, .001), node(2, .002), way(10, (1, 2))]
    source = snapshot(tmp_path, 10, objects)
    reference = snapshot(tmp_path, 12, objects)
    checkpoint = tmp_path / "city.osm.pbf"
    with pytest.raises(ReplicationError, match="consecutive"):
        setup_checkpoint(source, [reference], checkpoint, CITY)
    assert not checkpoint.exists()


@pytest.mark.parametrize("outside", [.013, .025])
def test_history_audits_endpoint_after_replaying_compacted_checkpoints(tmp_path, outside):
    original = [node(1, .001), node(2, .002), node(3, outside), node(4, outside + .001),
                way(10, (1, 2)), way(20, (3, 4))]
    first_change = node(1, .0012, version=2)
    second_change = node(3, .005, version=2)
    baseline = snapshot(tmp_path, 10, original, feed=FEED.removesuffix("/updates") + "-updates")
    reference = snapshot(tmp_path, 12, [first_change, original[1], second_change, *original[3:]])
    changes = {11: f"<modify>{first_change}</modify>", 12: f"<modify>{second_change}</modify>"}
    with RecordedDiff(changes) as server:
        report = replay_history(baseline, reference, CITY, tmp_path, checkpoint_every=1, server=server)
    assert report["feed"] == FEED
    assert [(r["first_diff"], r["last_diff"]) for r in report["checkpoints"]] == [(11, 11), (12, 12)]
    assert report["city"]["matches"] is (outside == .013)
    assert report["buffered"]["matches"] is (outside == .013)


def test_streaming_snapshot_comparison_reports_differences_and_typed_references(tmp_path):
    reference = snapshot(tmp_path, 10, [node(1, .001), node(2, .002), way(1, (1, 2))])
    candidate = snapshot(tmp_path, 11, [
        node(1, .0015, version=2), node(3, .003), way(1, (1, 2)), way(2, (1, 3)),
    ])
    report = city_replication.compare_snapshots(candidate, reference)
    assert report["expected"] == {"n": 2, "w": 1}
    assert report["actual"] == {"n": 2, "w": 2}
    assert report["missing"] == {"count": 1, "sample": [("n", 2)]}
    assert report["changed"] == {"count": 1, "sample": [("n", 1)]}
    assert report["extra"] == {"count": 2, "sample": [("n", 3), ("w", 2)]}
    assert report["dangling_references"] == {"count": 1, "sample": [("n", 2)]}
    with pytest.raises(ReplicationError, match="missing city references"):
        city_replication.compare_snapshots(reference, candidate)


def test_refresh_schedule_has_distinct_days_and_recognizes_missed_slots(tmp_path):
    table = tmp_path / "refresh.csv"
    table.write_text("node_id,day_of_month\nmilan,15\nparis,23\n")
    milan, paris = (load_refresh_day(table, node) for node in ("milan", "paris"))
    assert latest_refresh_slot(date(2027, 1, 14), milan) == date(2026, 10, 15)
    assert latest_refresh_slot(date(2027, 1, 15), milan) == date(2027, 1, 15)
    assert latest_refresh_slot(date(2027, 1, 15), paris) == date(2026, 10, 23)
    assert latest_refresh_slot(date(2027, 2, 2), paris) == date(2027, 1, 23)
    assert latest_refresh_slot(date(2027, 4, 23), paris) == date(2027, 4, 23)
    table.write_text("node_id,day_of_month\nmilan,15\nparis,15\n")
    with pytest.raises(ValueError, match="unique day"):
        load_refresh_day(table, "milan")


def test_checkpoint_renews_only_once_when_a_node_misses_its_slot(tmp_path):
    objects = [node(1, .001), node(2, .002), way(10, (1, 2))]
    source = snapshot(tmp_path, 10, objects)
    checkpoint = tmp_path / "city.osm.pbf"
    today = date(2026, 12, 6)
    assert maintain_checkpoint(checkpoint, CITY, 15, today, regional=source)["reason"] == "bootstrap"
    receipt = checkpoint.with_suffix(".pbf.refresh.json")
    receipt.write_text(receipt.read_text().replace("2026-12-06", "2026-09-06"))
    with pytest.raises(RegionalRefreshRequired, match="^scheduled$"):
        maintain_checkpoint(checkpoint, CITY, 15, today)
    assert maintain_checkpoint(checkpoint, CITY, 15, today, regional=source)["reason"] == "scheduled"
    with RecordedDiff({10: ""}) as feed:
        assert maintain_checkpoint(checkpoint, CITY, 15, today, server=feed)["action"] == "unchanged"


@pytest.mark.parametrize("missing_diff", [False, True])
def test_checkpoint_preserves_previous_pbf_and_recovers_by_regional_refresh(tmp_path, missing_diff):
    objects = [node(1, .001), node(2, .002), way(10, (1, 2)), way(20, (2, 1), highway="")]
    relation = ('<relation id="30" version="1"><member type="way" ref="10" role="outer"/>'
                '<member type="way" ref="20" role="inner"/><tag k="type" v="multipolygon"/>'
                '<tag k="highway" v="pedestrian"/></relation>')
    baseline = snapshot(tmp_path, 10, objects)
    reference = snapshot(tmp_path, 11, [*objects, relation])
    checkpoint = tmp_path / "city.osm.pbf"
    start, end = date(2026, 12, 6), date(2026, 12, 7)
    maintain_checkpoint(checkpoint, CITY, 15, start, regional=baseline)
    original = checkpoint.read_bytes()
    receipt = checkpoint.with_suffix(".pbf.refresh.json")
    original_receipt = receipt.read_bytes()
    with RecordedDiff(f"<create>{relation}</create>", missing=missing_diff) as server:
        message = "retrieve" if missing_diff else "dangling references"
        with pytest.raises(RegionalRefreshRequired, match=message):
            maintain_checkpoint(checkpoint, CITY, 15, end, server=server)
        with pytest.raises(ReplicationError, match="required cutoff"):
            maintain_checkpoint(checkpoint, CITY, 15, end, regional=baseline, server=server)
        assert checkpoint.read_bytes() == original
        assert receipt.read_bytes() == original_receipt
        result = maintain_checkpoint(checkpoint, CITY, 15, end, regional=reference, server=server)
        assert result["action"] == "rebuilt" and result["sequence"] == 11
        assert maintain_checkpoint(checkpoint, CITY, 15, end, server=server)["action"] == "unchanged"
