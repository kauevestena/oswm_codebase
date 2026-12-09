"""Experimental buffered Geofabrik replication with a same-sequence audit."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from itertools import chain
import fcntl
import json
import math
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import osmium
from osmium.replication import ReplicationServer, get_replication_header
from pyproj import CRS, Transformer
import requests
from shapely import transform
from shapely.geometry import shape

from time_utils import isoformat_utc


CHECKPOINT = Path("data/replication/city.osm.pbf")
POLYGON = Path("data/boundaries/polygon.geojson")
DEFAULT_BUFFER_METRES = 1000
DEFAULT_SETUP_MAX_BUFFER_METRES = 8000
FEATURE_KEYS = {"barrier", "crossing", "foot", "footway", "highway", "kerb", "sidewalk"}
MAX_DIFF_KIB = 64 * 1024
IN_MEMORY_INDEX_MAX_PBF_BYTES = 32 * 1024 * 1024
MAX_SEQUENCES = 14


class ReplicationError(RuntimeError):
    """The candidate could not be validated."""


def source_state(path, *, require_regional=False):
    state = get_replication_header(str(path))
    if not state or state.timestamp is None or state.sequence is None or state.sequence < 0:
        raise ReplicationError(f"Missing replication sequence or timestamp in {path}")
    url = urlsplit(state.url or "")
    if (url.scheme, url.netloc) != ("https", "download.geofabrik.de") or url.query or url.fragment:
        raise ReplicationError(f"Unsupported Geofabrik replication URL in {path}")
    with osmium.io.Reader(str(path)) as reader:
        header = reader.header()
        if header.has_multiple_object_versions:
            raise ReplicationError(f"Expected a current snapshot, obtained history in {path}")
        if require_regional and header.get("generator") == "oswm-city-replication":
            raise ReplicationError(f"Expected an independent regional PBF, obtained a city checkpoint in {path}")
    return state


def replication_feed_url(url):
    """Match Geofabrik's legacy regional directory to its current URL."""
    path = urlsplit(url)
    directory = path.path.rstrip("/")
    if directory.endswith("-updates"):
        directory = directory.removesuffix("-updates") + "/updates"
    return path._replace(path=directory).geturl()


def load_polygon(path):
    value = json.loads(path.read_text())
    if value["type"] == "FeatureCollection":
        features = value["features"]
        if len(features) != 1:
            raise ReplicationError("Supply one Polygon or MultiPolygon")
        value = features[0]
    if value["type"] == "Feature":
        value = value["geometry"]
    polygon = shape(value)
    if polygon.is_empty:
        raise ReplicationError("Supply a nonempty city polygon")
    west, south, east, north = polygon.bounds
    if (polygon.geom_type not in {"Polygon", "MultiPolygon"} or not polygon.is_valid
            or not (-180 <= west < east <= 180 and -90 < south < north < 90)
            or east - west > 180):
        raise ReplicationError("Supply a valid WGS84 city polygon away from the antimeridian")
    return polygon


def buffered_bounds(polygon, metres):
    if not math.isfinite(metres) or metres < 0:
        raise ReplicationError("Buffer must be a finite nonnegative distance in metres")
    if metres == 0:
        return polygon.bounds
    centroid = polygon.centroid
    local = CRS.from_proj4(
        f"+proj=aeqd +lat_0={centroid.y} +lon_0={centroid.x} +datum=WGS84 +units=m"
    )
    project = Transformer.from_crs("EPSG:4326", local, always_xy=True)
    unproject = Transformer.from_crs(local, "EPSG:4326", always_xy=True)
    # Buffer in metres and keep the enclosing rectangle as a conservative seed extent.
    projected = transform(polygon, project.transform, interleaved=False)
    buffered = transform(projected.buffer(metres), unproject.transform, interleaved=False)
    west, south, east, north = buffered.bounds
    if east - west > 180 or not all(math.isfinite(value) for value in buffered.bounds):
        raise ReplicationError("The buffered extent crosses the antimeridian or exceeds WGS84")
    return buffered.bounds


def intersects(left, right):
    return (left is not None and left[0] <= right[2] and left[2] >= right[0]
            and left[1] <= right[3] and left[3] >= right[1])


def coordinate_bounds(locations):
    coords = [(location.lon, location.lat) for location in locations if location.valid()]
    if not coords:
        return None
    xs, ys = zip(*coords)
    return min(xs), min(ys), max(xs), max(ys)


def available_locations(index, ids):
    for identifier in ids:
        try:
            yield index.get(identifier)
        except KeyError:
            continue


def feature_tagged(item):
    return any(tag.k in FEATURE_KEYS for tag in item.tags)


def member_sets(source):
    """Follow nested members of relations that could enter an OSWM layer."""
    members, roots = {}, []
    for item in osmium.FileProcessor(source, entities=osmium.osm.RELATION):
        members[item.id] = tuple((member.type, member.ref) for member in item.members)
        if item.tags.get("type") in {"multipolygon", "boundary"} and feature_tagged(item):
            roots.append(item.id)

    trees = {}
    for root in roots:
        descendants, pending = set(), [root]
        nodes, ways = set(), set()
        while pending:
            identifier = pending.pop()
            if identifier in descendants:
                continue
            descendants.add(identifier)
            for member_type, ref in members.get(identifier, ()):
                if member_type == "w":
                    ways.add(ref)
                elif member_type == "n":
                    nodes.add(ref)
                else:
                    pending.append(ref)
        trees[root] = (nodes, ways, descendants)
    return trees


def select_crop_objects(source, bounds, keep_support_nodes, index_type):
    selected = osmium.IdTracker()
    relation_members = member_sets(source)
    member_way_ids = set(chain.from_iterable(ways for _, ways, _ in relation_members.values()))
    member_way_bounds = {}
    unknown_ways = 0
    processor = osmium.FileProcessor(
        source, entities=osmium.osm.NODE | osmium.osm.WAY
    ).with_locations(index_type)
    for item in processor:
        if item.is_node():
            x, y = item.lon, item.lat
            if bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]:
                if keep_support_nodes or feature_tagged(item):
                    selected.add_node(item.id)
            continue

        is_member = item.id in member_way_ids
        tagged = feature_tagged(item)
        if not is_member and not tagged:
            continue
        envelope = coordinate_bounds(node.location for node in item.nodes)
        if is_member and envelope is not None:
            member_way_bounds[item.id] = envelope
        if tagged and intersects(envelope, bounds):
            unknown_ways += int(any(not node.location.valid() for node in item.nodes))
            selected.add_way(item.id)

    locations = processor.node_location_storage
    for nodes, ways, relations in relation_members.values():
        node_bounds = coordinate_bounds(available_locations(locations, nodes))
        boxes = [member_way_bounds[way] for way in ways if way in member_way_bounds]
        if node_bounds is not None:
            boxes.append(node_bounds)
        if not boxes:
            continue
        envelope = (min(box[0] for box in boxes), min(box[1] for box in boxes),
                    max(box[2] for box in boxes), max(box[3] for box in boxes))
        if intersects(envelope, bounds):
            for identifier in relations:
                selected.add_relation(identifier)
            for identifier in ways:
                selected.add_way(identifier)
            for identifier in nodes:
                selected.add_node(identifier)

    return selected, unknown_ways


def crop_snapshot(source, destination, bounds, *, keep_support_nodes=True):
    """Keep whole intersecting way envelopes, relations, and their raw references."""
    state = source_state(source)
    if source.stat().st_size <= IN_MEMORY_INDEX_MAX_PBF_BYTES:
        selected, unknown_ways = select_crop_objects(source, bounds, keep_support_nodes, "flex_mem")
    else:
        with TemporaryDirectory(dir=destination.parent, prefix=".oswm-locations-") as temporary:
            location_store = Path(temporary) / "nodes.idx"
            selected, unknown_ways = select_crop_objects(
                source, bounds, keep_support_nodes, f"sparse_file_array,{location_store}",
            )
    selected.complete_backward_references(source, relation_depth=0)
    header = osmium.io.Header()
    header.set("generator", "oswm-city-replication")
    header.set("osmosis_replication_base_url", state.url)
    header.set("osmosis_replication_sequence_number", str(state.sequence))
    header.set("osmosis_replication_timestamp", isoformat_utc(state.timestamp))
    header.add_box(osmium.osm.Box(*bounds))
    with osmium.SimpleWriter(str(destination), header=header) as writer:
        for item in osmium.FileProcessor(source).with_filter(selected.id_filter()):
            writer.add(item)

    return {"unlocated_intersecting_ways": unknown_ways}


def snapshot_record(item):
    if item.is_node():
        geometry = (item.location.x, item.location.y)
    elif item.is_way():
        geometry = tuple(node.ref for node in item.nodes)
    else:
        geometry = tuple((member.type, member.ref, member.role) for member in item.members)
    return item.version, item.timestamp, tuple(sorted((tag.k, tag.v) for tag in item.tags)), geometry


def snapshot_inventory(path):
    """Collect OSM identity, version, tags, coordinates and ordered references."""
    records, refs = {}, set()
    for item in osmium.FileProcessor(path):
        kind = item.type_str()
        record = snapshot_record(item)
        if item.is_way():
            refs.update(("n", node) for node in record[-1])
        elif item.is_relation():
            refs.update((member_type, ref) for member_type, ref, _ in record[-1])
        records[kind, item.id] = record
    return records, refs.difference(records)


def check_reference(objects, missing, path):
    if missing or not objects:
        raise ReplicationError(f"{path} has {len(missing)} missing city references or an empty extent")


def missing_references(path, present):
    missing = set()
    entities = osmium.osm.WAY | osmium.osm.RELATION
    for item in osmium.FileProcessor(path, entities=entities):
        if item.is_way():
            missing.update(("n", node.ref) for node in item.nodes if node.ref not in present["n"])
        else:
            missing.update((member.type, member.ref) for member in item.members
                           if member.ref not in present[member.type])
    return missing


def compare_snapshots(candidate, reference):
    """Compare the sorted streams and retain IDs for the separate reference check."""
    actual = {kind: set() for kind in "nwr"}
    expected = {kind: set() for kind in "nwr"}
    differences = {kind: {"count": 0, "sample": []} for kind in ("missing", "extra", "changed")}
    pairs = osmium.zip_processors(osmium.FileProcessor(candidate), osmium.FileProcessor(reference))
    for left, right in pairs:
        if left is not None:
            actual[left.type_str()].add(left.id)
        if right is not None:
            expected[right.type_str()].add(right.id)
        if left is None:
            difference, key = "missing", (right.type_str(), right.id)
        elif right is None:
            difference, key = "extra", (left.type_str(), left.id)
        elif snapshot_record(left) != snapshot_record(right):
            difference, key = "changed", (left.type_str(), left.id)
        else:
            continue
        details = differences[difference]
        details["count"] += 1
        details["sample"] = sorted([*details["sample"], key])[:8]

    expected_counts = {kind: len(ids) for kind, ids in expected.items() if ids}
    check_reference(expected_counts, missing_references(reference, expected), reference)
    del expected
    missing = missing_references(candidate, actual)
    differences["dangling_references"] = {"count": len(missing), "sample": sorted(missing)[:8]}
    return {
        "matches": not any(item["count"] for item in differences.values()),
        "expected": expected_counts,
        "actual": {kind: len(ids) for kind, ids in actual.items() if ids},
        **differences,
    }


def apply_replication(seed, candidate, target, server):
    start = source_state(seed)
    if (replication_feed_url(start.url) != replication_feed_url(target.url) or target.timestamp <= start.timestamp
            or not 0 < target.sequence - start.sequence <= MAX_SEQUENCES):
        raise ReplicationError("Reference must be a newer extract on the same feed, within 14 sequences")
    try:
        result = server.apply_diffs_to_file(
            str(seed), str(candidate), start.sequence + 1, end_id=target.sequence, max_size=MAX_DIFF_KIB,
        )
    except (OSError, requests.RequestException) as error:
        raise ReplicationError(f"Could not retrieve replication through sequence {target.sequence}: {error}") from error
    if not result or result[0] != target.sequence:
        raise ReplicationError(f"Replication did not reach sequence {target.sequence}")
    end = source_state(candidate)
    if end.sequence != target.sequence or end.timestamp != target.timestamp:
        raise ReplicationError("Replication cutoff differs from the independent reference")


def write_seed(source, checkpoint, bounds):
    source_state(source, require_regional=True)
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=checkpoint.parent, prefix=".city-seed-") as temporary:
        candidate = Path(temporary) / "city.osm.pbf"
        crop_snapshot(source, candidate, bounds)
        check_reference(*snapshot_inventory(candidate), source)
        os.link(candidate, checkpoint)


def checkpoint_matches(path, bounds):
    with osmium.io.Reader(str(path)) as reader:
        box = reader.header().box()
    return box.valid() and all(
        math.isclose(actual, expected, abs_tol=1e-7, rel_tol=0)
        for actual, expected in zip((box.bottom_left.lon, box.bottom_left.lat,
                                     box.top_right.lon, box.top_right.lat), bounds)
    )


def audit(seed, reference, polygon, metres, *, advance=False, reseed_on_mismatch=False, server=None):
    """Audit both the future seed and the feature inventory inside the city extent."""
    if reseed_on_mismatch and not advance:
        raise ReplicationError("Reseeding on mismatch requires advance")
    target = source_state(reference, require_regional=True)
    initial = seed.stat()
    bounds = buffered_bounds(polygon, metres)
    if not checkpoint_matches(seed, bounds):
        raise ReplicationError("Checkpoint extent disagrees with the requested polygon and buffer")
    with TemporaryDirectory(dir=seed.parent, prefix=".city-audit-") as temporary:
        folder = Path(temporary)
        replayed = folder / "replayed.osm.pbf"
        if server is None:
            with ReplicationServer(replication_feed_url(target.url)) as connection:
                connection.set_request_parameter("timeout", 30)
                apply_replication(seed, replayed, target, connection)
        else:
            apply_replication(seed, replayed, target, server)

        report = {"sequence": target.sequence, "source_timestamp": isoformat_utc(target.timestamp),
                  "buffer_metres": metres, "checkpoint_bytes": seed.stat().st_size}
        buffered_actual = folder / "buffered-actual.osm.pbf"
        buffered_expected = folder / "buffered-expected.osm.pbf"
        diagnostics = crop_snapshot(replayed, buffered_actual, bounds)
        crop_snapshot(reference, buffered_expected, bounds)
        report["buffered"] = compare_snapshots(buffered_actual, buffered_expected)
        report["buffered"].update(diagnostics)

        city_actual = folder / "city-actual.osm.pbf"
        city_expected = folder / "city-expected.osm.pbf"
        diagnostics = crop_snapshot(buffered_actual, city_actual, polygon.bounds, keep_support_nodes=False)
        crop_snapshot(buffered_expected, city_expected, polygon.bounds, keep_support_nodes=False)
        report["city"] = compare_snapshots(city_actual, city_expected)
        report["city"].update(diagnostics)
        matches = report["city"]["matches"] and report["buffered"]["matches"]
        report["checkpoint_action"] = "preserved"
        if advance and (matches or reseed_on_mismatch):
            directory = os.open(seed.parent, os.O_RDONLY)
            try:
                fcntl.flock(directory, fcntl.LOCK_EX)
                current = seed.stat()
                if (current.st_ino, current.st_mtime_ns) != (initial.st_ino, initial.st_mtime_ns):
                    raise ReplicationError("Another process changed the checkpoint during this audit")
                os.replace(buffered_actual if matches else buffered_expected, seed)
                report["checkpoint_action"] = "advanced" if matches else "reseeded"
            finally:
                os.close(directory)
    return report


def setup_checkpoint(source, references, checkpoint, polygon, metres=DEFAULT_BUFFER_METRES,
                     max_metres=DEFAULT_SETUP_MAX_BUFFER_METRES, *, server=None):
    """Install a new checkpoint after all consecutive audits pass at one buffer size."""
    if checkpoint.exists():
        raise ReplicationError("Setup requires a new checkpoint path")
    if not DEFAULT_BUFFER_METRES <= metres <= max_metres or not math.isfinite(max_metres):
        raise ReplicationError("Setup requires a buffer of at least 1000 m and a finite maximum at least as large")
    if not references:
        raise ReplicationError("Setup needs at least one independent daily reference")

    baseline = source_state(source, require_regional=True)
    previous = baseline
    for reference in references:
        target = source_state(reference, require_regional=True)
        if (replication_feed_url(target.url) != replication_feed_url(baseline.url)
                or target.sequence != previous.sequence + 1
                or target.timestamp <= previous.timestamp):
            raise ReplicationError("Setup requires consecutive, newer references from the baseline feed")
        previous = target

    report = {"selected_buffer_metres": None, "attempts": []}
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    connection = ReplicationServer(replication_feed_url(baseline.url)) if server is None else nullcontext(server)
    with TemporaryDirectory(dir=checkpoint.parent, prefix=".city-setup-") as temporary, connection as feed:
        if server is None:
            feed.set_request_parameter("timeout", 30)
        staged = Path(temporary) / "city.osm.pbf"
        while True:
            print(f"Testing a {metres:g} m city buffer", file=sys.stderr, flush=True)
            write_seed(source, staged, buffered_bounds(polygon, metres))
            attempt = {"buffer_metres": metres, "audits": []}
            report["attempts"].append(attempt)
            for reference in references:
                result = audit(staged, reference, polygon, metres, advance=True, server=feed)
                attempt["audits"].append(result)
                if result["checkpoint_action"] != "advanced":
                    break
            else:
                os.link(staged, checkpoint)
                report.update(selected_buffer_metres=metres, sequence=previous.sequence,
                              checkpoint_bytes=staged.stat().st_size)
                return report
            if metres == max_metres:
                return report
            staged.unlink()
            metres = min(metres * 2, max_metres)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("setup", "seed", "audit"))
    parser.add_argument("regional_snapshot", type=Path, help="Full dated Geofabrik input PBF")
    parser.add_argument("--polygon", type=Path, default=POLYGON)
    parser.add_argument("--checkpoint", type=Path, default=CHECKPOINT)
    parser.add_argument("--buffer-metres", type=float, default=DEFAULT_BUFFER_METRES)
    parser.add_argument("--reference", type=Path, action="append", default=[],
                        help="Independent daily reference for setup, repeat in sequence order")
    parser.add_argument("--max-buffer-metres", type=float,
                        help="Maximum buffer to try in setup (default: 8000 m)")
    parser.add_argument("--advance", action="store_true", help="Replace seed after both audit comparisons pass")
    parser.add_argument("--reseed-on-mismatch", action="store_true",
                        help="With --advance, rebuild from the reference when parity fails")
    args = parser.parse_args()

    try:
        polygon = load_polygon(args.polygon)
        if args.command == "setup":
            if args.advance or args.reseed_on_mismatch:
                raise ReplicationError("Setup advances its staged checkpoint after each successful audit")
            maximum = args.max_buffer_metres if args.max_buffer_metres is not None else DEFAULT_SETUP_MAX_BUFFER_METRES
            report = setup_checkpoint(args.regional_snapshot, args.reference, args.checkpoint,
                                      polygon, args.buffer_metres, maximum)
            print(json.dumps(report, indent=2))
            return 0 if report["selected_buffer_metres"] is not None else 1
        if args.reference or args.max_buffer_metres is not None:
            raise ReplicationError("--reference and --max-buffer-metres are setup options")
        if args.command == "seed":
            if args.advance or args.reseed_on_mismatch or args.checkpoint.exists():
                raise ReplicationError("Seed requires a new checkpoint path")
            write_seed(args.regional_snapshot, args.checkpoint, buffered_bounds(polygon, args.buffer_metres))
            return 0

        report = audit(args.checkpoint, args.regional_snapshot, polygon, args.buffer_metres,
                       advance=args.advance, reseed_on_mismatch=args.reseed_on_mismatch)
        print(json.dumps(report, indent=2))
        return 0 if report["city"]["matches"] and report["buffered"]["matches"] else 1
    except (RuntimeError, OSError, ValueError, KeyError, requests.RequestException) as error:
        parser.exit(2, f"City replication: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
