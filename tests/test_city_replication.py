"""Offline replication tests with real PBFs and compressed OSM change files."""

from datetime import datetime, timedelta, timezone
import gzip

import osmium
from osmium.replication import OsmosisState, ReplicationServer
import pytest
from shapely.geometry import box

import city_replication
from city_replication import ReplicationError, audit, buffered_bounds, source_state, write_seed
from time_utils import isoformat_utc


FEED = "https://download.geofabrik.de/test/updates"
START = datetime(2026, 12, 6, tzinfo=timezone.utc)
END = START + timedelta(days=1)
CITY = box(0, 0, .01, .01)


def node(identifier, lon, version=1):
    return f'<node id="{identifier}" lon="{lon}" lat="0.004" version="{version}"/>'


def way(identifier, refs, version=1, highway="footway"):
    members = "".join(f'<nd ref="{ref}"/>' for ref in refs)
    tag = f'<tag k="highway" v="{highway}"/>' if highway else ""
    return f'<way id="{identifier}" version="{version}">{members}{tag}</way>'


def snapshot(tmp_path, sequence, objects):
    xml = tmp_path / f"{sequence}.osm"
    xml.write_text(f'<osm version="0.6">{"".join(objects)}</osm>')
    pbf = tmp_path / f"{sequence}.osm.pbf"
    header = osmium.io.Header()
    header.set("osmosis_replication_base_url", FEED)
    header.set("osmosis_replication_sequence_number", str(sequence))
    header.set("osmosis_replication_timestamp", isoformat_utc(START if sequence == 10 else END))
    with osmium.SimpleWriter(str(pbf), header=header) as writer:
        for item in osmium.FileProcessor(xml):
            writer.add(item)
    return pbf


class RecordedDiff(ReplicationServer):
    def __init__(self, changes, *, missing=False):
        super().__init__(FEED)
        self.payload = gzip.compress(f'<osmChange version="0.6">{changes}</osmChange>'.encode())
        self.missing = missing

    def get_state_info(self, seq=None, retries=2):
        return OsmosisState(11, END)

    def get_diff_block(self, seq):
        if self.missing:
            raise OSError("Missing test diff")
        assert seq == 11
        return self.payload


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
