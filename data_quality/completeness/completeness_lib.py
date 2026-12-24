"""
Completeness analysis library for OSWM.

Hybrid approach:
- Current month: local GeoParquet data + OSMnx roads (fully offline)
- Historical months: OHSOME API at Z15, disaggregated to Z17 offline

Query Z15 once, disaggregate to Z17, aggregate upward to Z12.
"""

import os
import sys
import time
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

import mercantile
import geopandas as gpd
import pandas as pd
import requests
from shapely.geometry import box
from tqdm import tqdm

# Setup path for project imports
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
from functions import get_boundaries_infos, create_folder_if_not_exists, dump_json
from branding import branding_asset_url
from completeness_storage import ARCHIVE_FORMAT, HISTORY_DIR
import constants as node_config
from overpass_acquisition import DEFAULT_OVERPASS_ENDPOINTS, features_from_polygon_with_failover
from pbf_acquisition import PROVENANCE_KEY, features_from_city_checkpoint, pbf_options_from_config
from constants import (
    CITY_NAME,
    boundaries_geojson_path,
    sidewalks_path,
    processed_folderpath,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MIN_ZOOM = 12
MAX_ZOOM = 17
QUERY_ZOOM = 15  # Primary computation zoom

OHSOME_API_BASE = "https://api.ohsome.org/v1"
OHSOME_FILTERS = {
    "roads": (
        "(highway in (motorway, trunk, primary, secondary, tertiary, "
        "residential, unclassified, motorway_link, trunk_link, primary_link, "
        "secondary_link, tertiary_link)) and type:way"
    ),
    "footways": "highway=footway and type:way",
    "sidewalks": "footway=sidewalk and type:way",
}

OHSOME_BATCH_SIZE = 50
MAX_RETRIES = 1
RETRY_DELAY = 2
OHSOME_TIMEOUT = 10

ROADS_CACHE_PATH = os.path.join(processed_folderpath, "roads_for_completeness.parquet")

ROAD_HIGHWAY_TYPES = [
    "motorway", "trunk", "primary", "secondary", "tertiary",
    "residential", "unclassified",
    "motorway_link", "trunk_link", "primary_link",
    "secondary_link", "tertiary_link",
]

ATTRIBUTE_RULES = {
    "surface": ["sidewalks", "main_footways", "informal_footways", "crossings", "stairways"],
    "smoothness": ["sidewalks", "main_footways", "informal_footways", "crossings", "stairways"],
    "width": ["sidewalks", "main_footways", "informal_footways", "crossings", "stairways"],
    "tactile_paving": ["sidewalks", "main_footways", "informal_footways", "crossings", "stairways", "kerbs"],
    "wheelchair": ["sidewalks", "main_footways", "informal_footways", "crossings", "stairways", "kerbs"],
    "kerb": ["kerbs"]
}


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def fetch_or_load_roads(bounds, cache_path=ROADS_CACHE_PATH, silent=False):
    """Load roads from cache or fetch via Overpass, with regional PBF failover."""
    checkpoint = os.environ.get("OSWM_REPLICATION_CHECKPOINT")
    if not checkpoint and os.path.exists(cache_path):
        if not silent:
            print("[completeness] Loading cached road network...")
        return gpd.read_parquet(cache_path)

    if not silent:
        print("[completeness] Fetching road network via OSMnx (one-time download)...")

    import osmnx as ox

    # osmnx v2: bbox = (left, bottom, right, top) = (west, south, east, north)
    tags = {"highway": ROAD_HIGHWAY_TYPES}
    if checkpoint:
        roads = features_from_city_checkpoint(ox, checkpoint, box(*bounds), tags)
    else:
        roads = features_from_polygon_with_failover(
            ox,
            box(*bounds),
            tags,
            endpoints=getattr(node_config, "OVERPASS_ENDPOINTS", DEFAULT_OVERPASS_ENDPOINTS),
            attempts_per_endpoint=getattr(node_config, "OVERPASS_ATTEMPTS_PER_ENDPOINT", 2),
            backoff_seconds=getattr(node_config, "OVERPASS_BACKOFF_SECONDS", 5),
            pbf_options=pbf_options_from_config(node_config),
        )
    acquisition = roads.attrs.get(PROVENANCE_KEY, {})

    # Keep only line geometries
    roads = roads[roads.geometry.geom_type.isin(["LineString", "MultiLineString"])]
    roads = roads[["geometry"]].copy()
    roads = roads.reset_index(drop=True)

    create_folder_if_not_exists(os.path.dirname(cache_path))
    roads.to_parquet(cache_path)
    dump_json(acquisition or {"provider": "overpass"}, f"{cache_path}.source.json")

    if not silent:
        print(f"[completeness] Cached {len(roads)} road features to {cache_path}")

    return roads


def load_pedestrian_layers(silent=False):
    """
    Load pedestrian data layers from local GeoParquet.
    Returns dict containing full layers and geometry-only aggregates for lengths.
    """
    if not silent:
        print("[completeness] Loading pedestrian layers from GeoParquet...")

    res = {}
    
    # Load all required layers for attributes mode
    layer_names = ["sidewalks", "kerbs"]
    for l in layer_names:
        p = os.path.join(processed_folderpath, f"{l}.parquet")
        if os.path.exists(p):
            res[l] = gpd.read_parquet(p)
        else:
            res[l] = gpd.GeoDataFrame()

    other_names = ["main_footways", "informal_footways", "crossings", "stairways"]
    for l in other_names:
        p = os.path.join(processed_folderpath, "other_footways", f"{l}.parquet")
        if os.path.exists(p):
            res[l] = gpd.read_parquet(p)
        else:
            res[l] = gpd.GeoDataFrame()

    # Create footways layer for geometry logic
    sidewalks = res.get("sidewalks", gpd.GeoDataFrame())
    main_fw = res.get("main_footways", gpd.GeoDataFrame())
    
    if not main_fw.empty:
        fw_only = main_fw[main_fw.get("highway") == "footway"]
        if not sidewalks.empty:
            footways = pd.concat(
                [sidewalks[["geometry"]], fw_only[["geometry"]]], ignore_index=True
            )
            footways = gpd.GeoDataFrame(footways, crs=sidewalks.crs)
        else:
            footways = fw_only[["geometry"]].copy()
    else:
        footways = sidewalks[["geometry"]].copy() if not sidewalks.empty else gpd.GeoDataFrame()

    res["footways"] = footways[["geometry"]] if not footways.empty else gpd.GeoDataFrame()
    res["sidewalks_geom"] = sidewalks[["geometry"]] if not sidewalks.empty else gpd.GeoDataFrame()

    if not silent:
        print(f"[completeness]   Sidewalks: {len(sidewalks)} features")
        print(f"[completeness]   Footways:  {len(footways)} features")

    return res


# ---------------------------------------------------------------------------
# Tile grid utilities
# ---------------------------------------------------------------------------

_CITY_BOUNDARY_GEOM = None
def get_city_boundary():
    global _CITY_BOUNDARY_GEOM
    if _CITY_BOUNDARY_GEOM is None:
        gdf = gpd.read_file(boundaries_geojson_path)
        _CITY_BOUNDARY_GEOM = gdf.geometry.unary_union
    return _CITY_BOUNDARY_GEOM

def _build_tile_grid(bounds, zoom):
    """Build a GeoDataFrame of tile polygons at the given zoom level."""
    boundary = get_city_boundary()
    rows = []
    for tile in mercantile.tiles(bounds[0], bounds[1], bounds[2], bounds[3], zooms=zoom):
        tb = mercantile.bounds(tile)
        b_box = box(tb.west, tb.south, tb.east, tb.north)
        if b_box.intersects(boundary):
            rows.append({
                "tile_id": f"{tile.z}/{tile.x}/{tile.y}",
                "geometry": b_box,
            })
    return gpd.GeoDataFrame(rows, crs="EPSG:4326")


def generate_tile_bboxes(bounds, zoom):
    """Dict mapping tile_id -> 'w,s,e,n' string (for OHSOME compat)."""
    boundary = get_city_boundary()
    d = {}
    for tile in mercantile.tiles(bounds[0], bounds[1], bounds[2], bounds[3], zooms=zoom):
        tb = mercantile.bounds(tile)
        if box(tb.west, tb.south, tb.east, tb.north).intersects(boundary):
            d[f"{tile.z}/{tile.x}/{tile.y}"] = f"{tb.west},{tb.south},{tb.east},{tb.north}"
    return d


def _tile_id_parts(tile_id):
    """Parse 'z/x/y' into mercantile.Tile."""
    z, x, y = [int(v) for v in tile_id.split("/")]
    return mercantile.Tile(x, y, z)


def _get_children_at_zoom(tile_id, target_zoom):
    """Get all descendant tile IDs at target_zoom from a parent tile."""
    tile = _tile_id_parts(tile_id)
    current_z = tile.z
    if target_zoom <= current_z:
        return [tile_id]

    boundary = get_city_boundary()
    tiles = [tile]
    for _ in range(target_zoom - current_z):
        next_tiles = []
        for t in tiles:
            for c in mercantile.children(t):
                cb = mercantile.bounds(c)
                if box(cb.west, cb.south, cb.east, cb.north).intersects(boundary):
                    next_tiles.append(c)
        tiles = next_tiles
    return [f"{t.z}/{t.x}/{t.y}" for t in tiles]


# ---------------------------------------------------------------------------
# Local length computation
# ---------------------------------------------------------------------------

def compute_clipped_lengths_z15(gdf, tile_grid_z15, utm_crs, label="", silent=False):
    """
    Compute total length of features within each Z15 tile.
    Uses spatial join + clip for accuracy.
    Returns dict {tile_id: length_meters}.
    """
    if gdf.empty:
        return {row["tile_id"]: 0.0 for _, row in tile_grid_z15.iterrows()}

    results = {}
    gdf_reset = gdf.reset_index(drop=True)

    # Spatial join: find candidate features per tile
    joined = gpd.sjoin(
        gdf_reset,
        tile_grid_z15,
        how="inner",
        predicate="intersects",
    )

    # Build tile_id -> geometry lookup
    tile_geom_lookup = dict(zip(tile_grid_z15["tile_id"], tile_grid_z15["geometry"]))

    grouped = joined.groupby("tile_id")

    for tile_id in tqdm(
        tile_grid_z15["tile_id"], desc=f"  Z15 tiles ({label})", leave=False, disable=silent
    ):
        if tile_id not in grouped.groups:
            results[tile_id] = 0.0
            continue

        feat_indices = joined.loc[grouped.groups[tile_id]].index.unique()
        subset = gdf_reset.loc[feat_indices]
        tile_geom = tile_geom_lookup[tile_id]

        clipped = gpd.clip(subset, tile_geom)
        if clipped.empty:
            results[tile_id] = 0.0
        else:
            results[tile_id] = float(clipped.to_crs(utm_crs).length.sum())

    return results


def disaggregate_z15_to_children(
    gdf, z15_lengths, tile_grid_z15, target_zoom, utm_crs, label="", silent=False
):
    """
    Disaggregate Z15 lengths to finer zoom by clipping features within
    each Z15 parent tile to its child tiles at target_zoom.

    Returns dict {child_tile_id: length_meters} for the target zoom.
    """
    results = {}

    # Pre-join features to Z15 tiles
    if gdf.empty:
        for _, row in tile_grid_z15.iterrows():
            for child_id in _get_children_at_zoom(row["tile_id"], target_zoom):
                results[child_id] = 0.0
        return results

    gdf_reset = gdf.reset_index(drop=True)
    joined = gpd.sjoin(
        gdf_reset,
        tile_grid_z15,
        how="inner",
        predicate="intersects",
    )
    grouped = joined.groupby("tile_id")

    z15_iter = tqdm(
        tile_grid_z15["tile_id"],
        desc=f"  Disaggregate→Z{target_zoom} ({label})",
        leave=False,
        disable=silent,
    )

    for z15_tid in z15_iter:
        child_ids = _get_children_at_zoom(z15_tid, target_zoom)

        # If parent has zero length, all children are zero
        if z15_lengths.get(z15_tid, 0.0) == 0.0:
            for cid in child_ids:
                results[cid] = 0.0
            continue

        # Get features in this Z15 tile
        if z15_tid not in grouped.groups:
            for cid in child_ids:
                results[cid] = 0.0
            continue

        feat_indices = joined.loc[grouped.groups[z15_tid]].index.unique()
        subset = gdf_reset.loc[feat_indices]

        # Clip each child tile
        for cid in child_ids:
            child_tile = _tile_id_parts(cid)
            cb = mercantile.bounds(child_tile)
            child_box = box(cb.west, cb.south, cb.east, cb.north)
            clipped = gpd.clip(subset, child_box)

            if clipped.empty:
                results[cid] = 0.0
            else:
                results[cid] = float(clipped.to_crs(utm_crs).length.sum())

    return results


def aggregate_upward(z_lengths, bounds, source_zoom, target_zoom):
    """
    Aggregate lengths from source_zoom to target_zoom (coarser).
    Returns dict of dicts: {zoom_str: {tile_id: length}}.
    """
    all_lengths = {str(source_zoom): z_lengths}

    for z in range(source_zoom - 1, target_zoom - 1, -1):
        parent_lengths = {}
        bboxes = generate_tile_bboxes(bounds, z)

        for tile_id in bboxes:
            tile = _tile_id_parts(tile_id)
            children = mercantile.children(tile)
            total = 0.0
            child_zoom = str(z + 1)
            for child in children:
                cid = f"{child.z}/{child.x}/{child.y}"
                total += all_lengths.get(child_zoom, {}).get(cid, 0.0)
            parent_lengths[tile_id] = total

        all_lengths[str(z)] = parent_lengths

    return all_lengths


# ---------------------------------------------------------------------------
# OHSOME querying at Z15
# ---------------------------------------------------------------------------

def _batch_bboxes(bboxes_dict, batch_size=OHSOME_BATCH_SIZE):
    items = list(bboxes_dict.items())
    for i in range(0, len(items), batch_size):
        yield dict(items[i : i + batch_size])


def query_ohsome_z15(bboxes_z15, filter_str, timestamp, silent=False):
    """Query OHSOME at Z15 for a single timestamp. Returns {tile_id: length}."""
    results = {}
    url = f"{OHSOME_API_BASE}/elements/length/groupBy/boundary"

    batches = list(_batch_bboxes(bboxes_z15))
    for batch in tqdm(batches, desc="    OHSOME batches", leave=False, disable=silent):
        bboxes_param = "|".join(f"{tid}:{bbox}" for tid, bbox in batch.items())
        params = {
            "bboxes": bboxes_param,
            "filter": filter_str,
            "format": "json",
            "time": timestamp,
        }

        data = None
        for attempt in range(MAX_RETRIES):
            try:
                resp = requests.post(url, data=params, timeout=OHSOME_TIMEOUT)
                resp.raise_for_status()
                data = resp.json()
                break
            except (requests.RequestException, ValueError) as e:
                if hasattr(e, "response") and e.response is not None and e.response.status_code == 404:
                    if not silent:
                        tqdm.write(f"    [ohsome] 404: ts={timestamp} out of bounds")
                    break
                if attempt < MAX_RETRIES - 1:
                    wait = RETRY_DELAY * (2 ** attempt)
                    if not silent:
                        tqdm.write(f"    [ohsome] Retry {attempt+1}/{MAX_RETRIES} after {wait}s: {e}")
                    time.sleep(wait)
                else:
                    if not silent:
                        tqdm.write(f"    [ohsome] Failed after {MAX_RETRIES} attempts: {e}")

        if data is None:
            for tid in batch:
                results[tid] = 0.0
            continue

        for group in data.get("groupByResult", []):
            tid = group.get("groupByObject", "")
            entries = group.get("result", [])
            results[tid] = entries[-1].get("value", 0.0) if entries else 0.0

        time.sleep(0.3)

    # Fill missing
    for tid in bboxes_z15:
        if tid not in results:
            results[tid] = 0.0

    return results


def ohsome_disaggregate_z15_to_z17(z15_lengths, local_z17_lengths, bounds):
    """
    Distribute OHSOME Z15 lengths to Z17 using local geometry proportions.

    For each Z15 tile, the total length is distributed among its Z17 children
    proportionally to the local (current) Z17 lengths. If local lengths are
    all zero, distribute uniformly.
    """
    z15_bboxes = generate_tile_bboxes(bounds, QUERY_ZOOM)
    result = {}

    for z15_tid in z15_bboxes:
        z17_children = _get_children_at_zoom(z15_tid, MAX_ZOOM)
        ohsome_total = z15_lengths.get(z15_tid, 0.0)

        if ohsome_total == 0.0:
            for cid in z17_children:
                result[cid] = 0.0
            continue

        # Get local proportions
        local_vals = [local_z17_lengths.get(cid, 0.0) for cid in z17_children]
        local_total = sum(local_vals)

        if local_total > 0:
            for cid, lv in zip(z17_children, local_vals):
                result[cid] = ohsome_total * (lv / local_total)
        else:
            # Uniform distribution
            share = ohsome_total / len(z17_children)
            for cid in z17_children:
                result[cid] = share

    return result


# ---------------------------------------------------------------------------
# Timestamp generation
# ---------------------------------------------------------------------------

def generate_kickstart_timestamps(n_months=3):
    """Generate N prior month-start timestamps for OHSOME kickstart."""
    now = datetime.now(tz=timezone.utc)
    timestamps = []
    for i in range(n_months, 0, -1):
        dt = now.replace(day=1) - timedelta(days=i * 30)
        first_of_month = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        ts = first_of_month.strftime("%Y-%m-%d")
        if ts not in timestamps:
            timestamps.append(ts)
    return timestamps


def get_next_historical_timestamp(existing_timestamps):
    """Get the month before the earliest existing timestamp."""
    if not existing_timestamps:
        return None
    earliest = min(existing_timestamps)
    dt = datetime.strptime(earliest, "%Y-%m-%d")
    # Go to previous month's 1st
    first_of_prev = (dt.replace(day=1) - timedelta(days=1)).replace(day=1)
    return first_of_prev.strftime("%Y-%m-%d")


def get_current_timestamp():
    """Get today's date as timestamp string."""
    checkpoint = os.environ.get("OSWM_REPLICATION_CHECKPOINT")
    if checkpoint:
        from city_replication import source_state
        return source_state(checkpoint).timestamp.date().isoformat()
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Result structure building
# ---------------------------------------------------------------------------

def _init_results_structure(bounds, timestamps):
    """Initialize the JSON results structure with empty tile grids."""
    results = {
        "metadata": {
            "city": CITY_NAME,
            "generated_at": datetime.now(tz=timezone.utc).isoformat(),
            "bounds": bounds,
            "method": "hybrid_local_ohsome",
        },
        "timestamps": sorted(timestamps),
        "zoom_levels": {},
    }

    for z in range(MIN_ZOOM, MAX_ZOOM + 1):
        bboxes = generate_tile_bboxes(bounds, z)
        zoom_data = {"tiles": {}}
        for tile_id, bbox_str in bboxes.items():
            w, s, e, n = [float(v) for v in bbox_str.split(",")]
            zoom_data["tiles"][tile_id] = {
                "bbox": [w, s, e, n],
                "center": [(w + e) / 2, (s + n) / 2],
                "data": [],
            }
        results["zoom_levels"][str(z)] = zoom_data

    return results


def compute_attribute_counts(ped_layers, bounds, silent=False):
    """Compute tag counts per tile for all tiles from MIN_ZOOM to MAX_ZOOM."""
    grids = []
    for z in range(MIN_ZOOM, MAX_ZOOM + 1):
        grids.append(_build_tile_grid(bounds, z))
    all_grids = pd.concat(grids, ignore_index=True)
    
    results = {tag: {tid: {"total": 0, "tagged": 0} for tid in all_grids["tile_id"]} for tag in ATTRIBUTE_RULES}

    for tag, layer_names in tqdm(ATTRIBUTE_RULES.items(), desc="  Attributes", leave=False, disable=silent):
        for lname in layer_names:
            gdf = ped_layers.get(lname)
            if gdf is None or gdf.empty:
                continue

            gdf_reset = gdf.reset_index(drop=True)
            joined = gpd.sjoin(
                gdf_reset,
                all_grids,
                how="inner",
                predicate="intersects",
            )
            
            if tag in joined.columns:
                # '?' is the pipeline fill value for missing tags — treat as untagged
                has_tag = joined[tag].notna() & (joined[tag] != "") & (joined[tag] != "?")
            else:
                has_tag = pd.Series(False, index=joined.index)

            df_to_agg = pd.DataFrame({
                "tile_id": joined["tile_id"],
                "has_tag": has_tag
            })
            
            agg = df_to_agg.groupby("tile_id").agg(
                total=("has_tag", "count"),
                tagged=("has_tag", "sum")
            )
            
            for tid, row in agg.iterrows():
                results[tag][tid]["total"] += row["total"]
                results[tag][tid]["tagged"] += row["tagged"]
                
    return results


def _add_timestamp_data(results, timestamp, z17_roads, z17_footways, z17_sidewalks, bounds, attr_counts=None):
    """
    Add one timestamp's worth of data to the results structure.
    Computes ratios at Z17, then aggregates upward.
    """
    # Build per-layer aggregation for all zoom levels
    roads_all = aggregate_upward(z17_roads, bounds, MAX_ZOOM, MIN_ZOOM)
    foots_all = aggregate_upward(z17_footways, bounds, MAX_ZOOM, MIN_ZOOM)
    sides_all = aggregate_upward(z17_sidewalks, bounds, MAX_ZOOM, MIN_ZOOM)

    for z in range(MIN_ZOOM, MAX_ZOOM + 1):
        z_str = str(z)
        roads_z = roads_all.get(z_str, {})
        foots_z = foots_all.get(z_str, {})
        sides_z = sides_all.get(z_str, {})

        for tile_id in results["zoom_levels"][z_str]["tiles"]:
            road_len = roads_z.get(tile_id, 0.0)
            foot_len = foots_z.get(tile_id, 0.0)
            side_len = sides_z.get(tile_id, 0.0)

            fr = (foot_len / road_len) if road_len > 0 else None
            sr = (side_len / road_len) if road_len > 0 else None

            entry = {
                "timestamp": timestamp,
                "road_length": round(road_len, 1),
                "footway_length": round(foot_len, 1),
                "sidewalk_length": round(side_len, 1),
                "footway_ratio": round(fr, 4) if fr is not None else None,
                "sidewalk_ratio": round(sr, 4) if sr is not None else None,
            }

            if attr_counts is not None:
                for tag in ATTRIBUTE_RULES:
                    counts = attr_counts.get(tag, {}).get(tile_id, {"total": 0, "tagged": 0})
                    tot = counts["total"]
                    tgd = counts["tagged"]
                    ratio = (tgd / tot) if tot > 0 else None
                    entry[f"{tag}_ratio"] = round(ratio, 4) if ratio is not None else None

            results["zoom_levels"][z_str]["tiles"][tile_id]["data"].append(entry)


# ---------------------------------------------------------------------------
# Main analysis entry points
# ---------------------------------------------------------------------------

def compute_local_snapshot(bounds, silent=False):
    """
    Compute current lengths using local data.
    Returns (z17_roads, z17_footways, z17_sidewalks) dicts.
    """
    ped = load_pedestrian_layers(silent=silent)
    
    if not silent:
        print(f"\n[completeness] Computing attribute counts...")
    attr_counts = compute_attribute_counts(ped, bounds, silent=silent)
    
    roads = fetch_or_load_roads(bounds, silent=silent)
    utm_crs = roads.estimate_utm_crs()

    if not silent:
        print(f"[completeness] UTM CRS: {utm_crs}")

    tile_grid_z15 = _build_tile_grid(bounds, QUERY_ZOOM)
    if not silent:
        print(f"[completeness] Z{QUERY_ZOOM} grid: {len(tile_grid_z15)} tiles")

    # Step 1: Compute at Z15
    if not silent:
        print(f"\n[completeness] Step 1: Computing lengths at Z{QUERY_ZOOM}...")

    layers = {"roads": roads, "footways": ped["footways"], "sidewalks": ped["sidewalks_geom"]}
    z15 = {}
    for name, gdf in layers.items():
        if not silent:
            print(f"[completeness]   Layer: {name} ({len(gdf)} features)")
        z15[name] = compute_clipped_lengths_z15(gdf, tile_grid_z15, utm_crs, label=name, silent=silent)

    # Step 2: Disaggregate Z15 → Z17
    if not silent:
        print(f"\n[completeness] Step 2: Disaggregating Z{QUERY_ZOOM} → Z{MAX_ZOOM}...")

    z17 = {}
    for name, gdf in layers.items():
        z17[name] = disaggregate_z15_to_children(
            gdf, z15[name], tile_grid_z15, MAX_ZOOM, utm_crs, label=name, silent=silent
        )

    return z17["roads"], z17["footways"], z17["sidewalks"], attr_counts


def compute_ohsome_historical(bounds, timestamps, local_z17, silent=False):
    """
    Compute historical lengths using OHSOME at Z15, disaggregated to Z17
    using local geometry proportions.

    local_z17: dict {layer_name: {tile_id: length}} from local snapshot.
    Returns list of (timestamp, z17_roads, z17_footways, z17_sidewalks).
    """
    bboxes_z15 = generate_tile_bboxes(bounds, QUERY_ZOOM)
    layer_names = ["roads", "footways", "sidewalks"]

    results_list = []

    ts_iter = tqdm(timestamps, desc="OHSOME timestamps", leave=False, disable=silent)
    for ts in ts_iter:
        ts_iter.set_postfix({"ts": ts})

        z15_lengths = {}
        layer_iter = tqdm(
            zip(layer_names, [OHSOME_FILTERS[n] for n in layer_names]),
            total=len(layer_names),
            desc="  Layers",
            leave=False,
            disable=silent,
        )
        for lname, filt in layer_iter:
            layer_iter.set_postfix({"layer": lname})
            z15_lengths[lname] = query_ohsome_z15(bboxes_z15, filt, ts, silent=silent)

        # Disaggregate each layer's Z15 → Z17 using local proportions
        z17_ts = {}
        for lname in layer_names:
            z17_ts[lname] = ohsome_disaggregate_z15_to_z17(
                z15_lengths[lname], local_z17[lname], bounds
            )

        results_list.append((ts, z17_ts["roads"], z17_ts["footways"], z17_ts["sidewalks"]))

    return results_list


def run_completeness_analysis(
    bounds,
    existing_data=None,
    silent=False,
    offline=False,
):
    """
    Main entry point for the completeness analysis.

    If existing_data is None (first run):
      - OHSOME kickstart for 3 prior months (unless offline)
      - Local snapshot for current month

    If existing_data is provided (incremental):
      - Local snapshot for current month
      - OHSOME for one more historical month (unless offline)
    """
    current_ts = get_current_timestamp()
    is_offline = offline or bool(os.environ.get("OSWM_OFFLINE"))

    # Step 1: Local snapshot (always)
    if not silent:
        print("=" * 60)
        print("[completeness] Computing local snapshot...")
        print("=" * 60)

    z17_roads, z17_footways, z17_sidewalks, attr_counts = compute_local_snapshot(bounds, silent=silent)
    local_z17 = {"roads": z17_roads, "footways": z17_footways, "sidewalks": z17_sidewalks}

    # Step 2: Determine OHSOME timestamps
    existing_ts = existing_data.get("timestamps", []) if existing_data else []
    
    if is_offline:
        ohsome_timestamps = []
        all_timestamps = list(existing_ts)
        if current_ts not in all_timestamps:
            all_timestamps.append(current_ts)
    elif existing_data is None:
        # First run: kickstart with 3 prior months
        ohsome_timestamps = generate_kickstart_timestamps(n_months=3)
        all_timestamps = ohsome_timestamps + [current_ts]
    else:
        all_timestamps = list(existing_ts)
        if current_ts not in all_timestamps:
            all_timestamps.append(current_ts)
        # Extend one month backwards
        next_hist = get_next_historical_timestamp(existing_ts)
        if next_hist and next_hist not in all_timestamps:
            ohsome_timestamps = [next_hist]
            all_timestamps.append(next_hist)
        else:
            ohsome_timestamps = []

    all_timestamps = sorted(set(all_timestamps))

    if not silent:
        print(f"\n[completeness] All timestamps: {all_timestamps}")
        print(f"[completeness] OHSOME timestamps: {ohsome_timestamps if existing_data is None or ohsome_timestamps else 'kickstart: ' + str(ohsome_timestamps)}")

    # Step 3: Query OHSOME for historical timestamps
    ohsome_results = []
    if ohsome_timestamps:
        if not silent:
            print("\n" + "=" * 60)
            print(f"[completeness] Querying OHSOME for {len(ohsome_timestamps)} historical timestamp(s)...")
            print("=" * 60)
        ohsome_results = compute_ohsome_historical(
            bounds, ohsome_timestamps, local_z17, silent=silent
        )

    # Step 4: Build results structure
    if not silent:
        print("\n[completeness] Building results...")

    results = _init_results_structure(bounds, all_timestamps)

    # Add OHSOME historical data
    for ts, z17_r, z17_f, z17_s in ohsome_results:
        _add_timestamp_data(results, ts, z17_r, z17_f, z17_s, bounds, attr_counts=None)

    # Add local current snapshot
    _add_timestamp_data(results, current_ts, z17_roads, z17_footways, z17_sidewalks, bounds, attr_counts=attr_counts)

    # If merging, carry forward existing data for timestamps we didn't recompute
    if existing_data:
        recomputed_ts = set([current_ts] + ohsome_timestamps)
        for ts in existing_ts:
            if ts not in recomputed_ts:
                # Copy data from existing
                for z_str in results["zoom_levels"]:
                    for tid in results["zoom_levels"][z_str]["tiles"]:
                        old_tile = existing_data["zoom_levels"].get(z_str, {}).get("tiles", {}).get(tid, {})
                        old_entries = old_tile.get("data", [])
                        entry = next((d for d in old_entries if d["timestamp"] == ts), None)
                        if entry:
                            results["zoom_levels"][z_str]["tiles"][tid]["data"].append(entry)

    # Sort all data entries by timestamp
    for z_str in results["zoom_levels"]:
        for tid in results["zoom_levels"][z_str]["tiles"]:
            results["zoom_levels"][z_str]["tiles"][tid]["data"].sort(
                key=lambda d: d["timestamp"]
            )

    return results


# ---------------------------------------------------------------------------
# Map generation
# ---------------------------------------------------------------------------

def generate_completeness_map(data, output_dir, silent=False):
    """
    Generate a MapLibre GL JS choropleth map.

    Outputs index.html at output_dir/index.html.
    """
    create_folder_if_not_exists(output_dir)

    west, south, east, north = data["metadata"]["bounds"]
    city_name = data["metadata"].get("city", "City")

    # Small reports still open directly from disk. Larger reports load the
    # published data once, without duplicating the history in the HTML.
    data_path = Path(output_dir) / "data.json"
    inline_data = "null"
    if data_path.stat().st_size <= 512 * 1024 and not (data_path.parent / HISTORY_DIR).exists():
        inline_data = data_path.read_text(encoding="utf-8").replace("<", r"<")

    with open(boundaries_geojson_path, "r", encoding="utf-8") as f:
        boundary_geojson_str = f.read()

    html = _build_map_html(
        inline_data=inline_data,
        boundary_geojson_str=boundary_geojson_str,
        center_lon=(west + east) / 2,
        center_lat=(south + north) / 2,
        city_name=city_name,
        attribute_rules_js=json.dumps(ATTRIBUTE_RULES),
    )

    outpath = os.path.join(output_dir, "index.html")
    with open(outpath, "w", encoding="utf-8") as f:
        f.write(html)

    if not silent:
        print(f"[completeness] Map written to {outpath}")


def _build_map_html(
    inline_data, boundary_geojson_str, center_lon, center_lat, city_name,
    attribute_rules_js,
):
    """Build the MapLibre GL HTML document."""

    favicon_url = branding_asset_url("favicon", "../../oswm_runtime")
    project_logo_url = branding_asset_url("logos.project", "../../oswm_runtime")

    return f"""<!--
  Generated automatically by oswm_codebase/data_quality/completeness/completeness_lib.py
  Do not edit this file directly.
-->
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OSWM Completeness Analysis — {city_name}</title>
<link rel="icon" type="image/x-icon" href="{favicon_url}">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;500;600;700&display=swap" rel="stylesheet">
<script src="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.js"></script>
<link href="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.css" rel="stylesheet">
<script src="https://unpkg.com/pmtiles@3.0.6/dist/pmtiles.js"></script>
<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
<script src="https://unpkg.com/@sgratzl/chartjs-chart-boxplot@4.3.1/build/index.umd.min.js"></script>
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ font-family: 'Outfit', sans-serif; background: #0f172a; color: #f8fafc; }}
  #map {{ position: absolute; top: 0; left: 0; width: 100%; height: 100%; }}

  .top-bar {{
    position: absolute; top: 0; left: 0; width: 100%; z-index: 20;
    background: rgba(15, 23, 42, 0.88); backdrop-filter: blur(12px);
    border-bottom: 1px solid rgba(255,255,255,0.1);
    padding: 10px 200px 10px 20px; display: flex; align-items: center; justify-content: flex-start;
    flex-wrap: wrap; gap: 10px;
    box-shadow: 0 4px 15px rgba(0,0,0,0.2);
  }}
  .top-bar .header-left {{
    display: flex; align-items: center; gap: 16px; flex: 1 1 auto; overflow: hidden;
  }}
  .top-bar a.back-btn {{
    background: rgba(255,255,255,0.05); border: 1px solid rgba(0,242,254,0.3);
    color: #00f2fe; padding: 6px 12px; border-radius: 6px; text-decoration: none;
    font-size: 0.9rem; font-weight: 500; transition: 0.2s; white-space: nowrap;
  }}
  .top-bar a.back-btn:hover {{
    background: rgba(0,242,254,0.15);
  }}
  .top-bar h3 {{
    color: #f8fafc; font-size: 1.15rem; font-weight: 600; letter-spacing: 0.5px;
    text-shadow: 0 2px 4px rgba(0,0,0,0.3); display: flex; align-items: center;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }}
  .top-bar h3 img {{ height: 1.5em; vertical-align: middle; margin-right: 10px; }}

  .mode-switch {{
    position: absolute; right: 20px; top: 10px;
    display: flex; background: rgba(15, 23, 42, 0.92); border: 1px solid rgba(255,255,255,0.15);
    border-radius: 8px; overflow: hidden; box-shadow: 0 4px 15px rgba(0,0,0,0.2);
    flex-shrink: 0;
  }}
  .mode-switch button {{
    padding: 6px 16px; font-family: 'Outfit', sans-serif; font-size: 0.85rem; font-weight: 500;
    cursor: pointer; transition: all 0.2s ease; border: none; outline: none;
    background: transparent; color: #cbd5e1;
  }}
  .mode-switch button.active {{
    background: rgba(0, 242, 254, 0.15); color: #00f2fe; font-weight: 600;
  }}
  .mode-switch button:hover:not(.active) {{
    color: #f8fafc; background: rgba(255, 255, 255, 0.05);
  }}

  .controls {{
    position: absolute; top: 64px; right: 12px; z-index: 10;
    background: rgba(15, 23, 42, 0.92); backdrop-filter: blur(14px);
    border: 1px solid rgba(255,255,255,0.1); border-radius: 10px;
    padding: 14px 16px; min-width: 220px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.25);
  }}
  .controls h4 {{ color: #00f2fe; font-size: 0.85rem; margin-bottom: 10px; font-weight: 600; }}
  .controls label {{
    display: flex; align-items: center; gap: 8px; cursor: pointer;
    padding: 4px 0; font-size: 0.85rem; color: #cbd5e1;
  }}
  .controls label:hover {{ color: #f8fafc; }}
  .controls input[type="radio"], .controls input[type="checkbox"] {{ accent-color: #00f2fe; }}
  .controls .divider {{
    border-top: 1px solid rgba(255,255,255,0.08); margin: 10px 0;
  }}
  .controls .slider-group {{ margin-top: 6px; }}
  .controls .slider-group .label-row {{
    display: flex; justify-content: space-between; align-items: center;
    font-size: 0.8rem; color: #94a3b8; margin-bottom: 4px;
  }}
  .controls input[type="range"] {{
    width: 100%; accent-color: #00f2fe; cursor: pointer;
  }}

  .legend {{
    position: absolute; bottom: 30px; left: 12px; z-index: 10;
    background: rgba(15, 23, 42, 0.92); backdrop-filter: blur(14px);
    border: 1px solid rgba(255,255,255,0.1); border-radius: 10px;
    padding: 12px 16px; box-shadow: 0 8px 24px rgba(0,0,0,0.25);
  }}
  .legend h4 {{ color: #00f2fe; font-size: 0.8rem; margin-bottom: 8px; font-weight: 600; }}
  .legend .bar {{
    width: 180px; height: 14px; border-radius: 4px;
    background: linear-gradient(to right, #00204d, #00336f, #414d6b, #7c7b78, #bca35f, #ffea46);
  }}
  .legend .labels {{
    display: flex; justify-content: space-between; font-size: 0.7rem;
    color: #94a3b8; margin-top: 3px;
  }}
  .legend .no-data {{
    display: flex; align-items: center; gap: 6px; margin-top: 6px;
    font-size: 0.7rem; color: #94a3b8;
  }}
  .legend .no-data .swatch {{
    width: 14px; height: 14px; border-radius: 3px; background: #475569;
  }}
</style>
</head>
<body>

<div id="map"></div>
<p id="map-status" role="status" style="position:absolute; top:12px; left:12px; z-index:1000; padding:8px; background:#0f172a; color:#f8fafc;">Loading completeness data…</p>

<div class="top-bar">
  <div class="header-left">
    <a class="back-btn" href="../oswm_qc_main.html">← Back to QC Main</a>
    <h3>
      <img src="{project_logo_url}" alt="OSWM">
      Pedestrian Network Completeness — {city_name}
    </h3>
  </div>
  <div class="mode-switch">
    <button id="mode-geometry" class="active">Geometry</button>
    <button id="mode-attributes">Attributes</button>
  </div>
</div>

<div class="controls">
  <div id="controls-geometry">
    <h4>Geometry Layer</h4>
    <label><input type="radio" name="metric_geom" value="footway" checked> Footway / Road</label>
    <label><input type="radio" name="metric_geom" value="sidewalk"> Sidewalk / Road</label>
  </div>
  <div id="controls-attributes" style="display:none;">
    <h4>Attribute Tag</h4>
    <label><input type="radio" name="metric_attr" value="surface" checked> Surface</label>
    <label><input type="radio" name="metric_attr" value="smoothness"> Smoothness</label>
    <label><input type="radio" name="metric_attr" value="width"> Width</label>
    <label><input type="radio" name="metric_attr" value="tactile_paving"> Tactile Paving</label>
    <label><input type="radio" name="metric_attr" value="wheelchair"> Wheelchair</label>
    <label><input type="radio" name="metric_attr" value="kerb"> Kerb</label>
    
    <div class="divider"></div>
    <label style="color:#00f2fe; font-weight:600;"><input type="checkbox" id="show-features-cb"> Show Features</label>
  </div>
  <div class="divider" id="time-divider" style="display:none"></div>
  <div class="slider-group" id="time-slider-group" style="display:none">
    <div class="label-row">
      <span>Timestamp</span>
      <span id="ts-label"></span>
    </div>
    <input type="range" id="ts-slider" min="0" step="1">
  </div>
</div>

<button id="stats-btn" style="position: absolute; bottom: 240px; left: 12px; z-index: 10; width: 44px; height: 44px; border-radius: 50%; background: rgba(15, 23, 42, 0.92); border: 1px solid rgba(255,255,255,0.1); box-shadow: 0 4px 12px rgba(0,0,0,0.3); color: #00f2fe; cursor: pointer; display: flex; align-items: center; justify-content: center; backdrop-filter: blur(14px);">
  <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="20" x2="18" y2="10"></line><line x1="12" y1="20" x2="12" y2="4"></line><line x1="6" y1="20" x2="6" y2="14"></line></svg>
</button>

<div id="stats-modal" style="display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(0,0,0,0.6); z-index:9999; backdrop-filter:blur(4px); align-items:center; justify-content:center;">
  <div style="background:rgba(15, 23, 42, 0.95); border:1px solid rgba(0, 242, 254, 0.3); border-radius:12px; box-shadow:0 12px 32px rgba(0,0,0,0.5); padding:20px; width:800px; max-width:95vw;">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:16px; border-bottom:1px solid rgba(255,255,255,0.1); padding-bottom:12px;">
      <h3 style="color:#00f2fe; margin:0; font-size:1.2rem;">Tile Statistics</h3>
      <button id="close-stats" style="background:none; border:none; color:#94a3b8; font-size:24px; cursor:pointer; line-height:1;">&times;</button>
    </div>
    <div style="display:flex; gap:20px; flex-wrap:wrap;">
      <div style="flex:1; min-width:300px; height:300px; position:relative;">
        <canvas id="hist-canvas"></canvas>
      </div>
      <div style="flex:1; min-width:300px; height:300px; position:relative;">
        <canvas id="box-canvas"></canvas>
      </div>
    </div>
  </div>
</div>

<div class="legend">
  <h4 id="legend-title">Footway / Road Ratio</h4>
  <div class="bar"></div>
  <div class="labels">
    <span id="legend-lbl-0">0</span>
    <span id="legend-lbl-1">0.25</span>
    <span id="legend-lbl-2">0.5</span>
    <span id="legend-lbl-3">0.75</span>
    <span id="legend-lbl-4">1.0+</span>
  </div>
  <div class="no-data"><div class="swatch"></div><span id="legend-no-data-text">No road data</span></div>

  <div style="border-top: 1px solid rgba(255,255,255,0.08); margin: 12px 0 8px;"></div>
  <label style="display:flex; align-items:center; gap:8px; font-size:0.8rem; color:#cbd5e1; cursor:pointer;">
    <input type="checkbox" id="auto-scale-cb" checked style="accent-color: #00f2fe;"> Auto-scale zoom
  </label>
  <div id="manual-zoom-group" style="display:none; margin-top:8px;">
    <div style="display:flex; justify-content:space-between; font-size:0.75rem; color:#94a3b8; margin-bottom:4px;">
      <span>Manual Zoom</span>
      <span id="manual-zoom-label">Z12</span>
    </div>
    <input type="range" id="manual-zoom-slider" min="{MIN_ZOOM}" max="{MAX_ZOOM}" value="{MIN_ZOOM}" step="1" style="width:100%; accent-color:#00f2fe; cursor:pointer;">
  </div>
</div>

<script>
const ATTRIBUTE_RULES = {attribute_rules_js};

async function fetchCompletenessFile(path) {{
  const response = await fetch(path);
  if (!response.ok) throw new Error(path + ' returned HTTP ' + response.status);
  return response;
}}

async function loadCompletenessData() {{
  const inlineData = {inline_data};
  const data = inlineData ?? await (await fetchCompletenessFile('./data.json')).json();
  if (data.format !== '{ARCHIVE_FORMAT}') return data;

  if (!/^[0-9a-f]{{64}}$/.test(data.archive) || !Number.isInteger(data.parts) || data.parts < 1) {{
    throw new Error('Invalid completeness history index');
  }}
  const parts = [];
  for (let i = 0; i < data.parts; i++) {{
    const name = String(i).padStart(6, '0') + '.bin';
    const response = await fetchCompletenessFile('./{HISTORY_DIR}/' + data.archive + '/' + name);
    parts.push(await response.blob());
  }}
  const gzipStream = new Blob(parts).stream().pipeThrough(new DecompressionStream('gzip'));
  return new Response(gzipStream).json();
}}

function completenessGeoJSON(data) {{
  const features = [];
  const dates = new Map(data.timestamps.map((date, i) => [date, i]));
  const fields = [
    'road_length', 'footway_length', 'sidewalk_length', 'footway_ratio', 'sidewalk_ratio',
    ...Object.keys(ATTRIBUTE_RULES).map(tag => tag + '_ratio')
  ];
  for (const [zoom, level] of Object.entries(data.zoom_levels)) {{
    for (const [tile, info] of Object.entries(level.tiles)) {{
      const [w, s, e, n] = info.bbox;
      const properties = {{tile_id: tile, zoom: Number(zoom), bbox: info.bbox}};
      for (const entry of info.data) {{
        const date = dates.get(entry.timestamp);
        if (date === undefined) continue;
        for (const field of fields) {{
          if (Object.hasOwn(entry, field)) properties[field + '_t' + date] = entry[field];
        }}
      }}
      features.push({{
        type: 'Feature',
        geometry: {{type: 'Polygon', coordinates: [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}},
        properties
      }});
    }}
  }}
  return {{type: 'FeatureCollection', features}};
}}

loadCompletenessData().then(data => {{
const TIMESTAMPS = data.timestamps;
const lastIdx = TIMESTAMPS.length - 1;
const GEOJSON = completenessGeoJSON(data);
const BOUNDARY_GEOJSON = {boundary_geojson_str};
const protocol = new pmtiles.Protocol();
maplibregl.addProtocol("pmtiles", protocol.tile);
document.getElementById('map-status').hidden = true;
const timeSlider = document.getElementById('ts-slider');
timeSlider.max = lastIdx;
timeSlider.value = lastIdx;
if (TIMESTAMPS.length > 1) {{
  document.getElementById('time-slider-group').style.display = 'block';
  document.getElementById('time-divider').style.display = 'block';
}}
const BASEMAP_URL = new URL('../../data/basemaps/dark.pmtiles', window.location.href).href;

const map = new maplibregl.Map({{
  container: 'map',
  style: {{
    version: 8,
    sources: {{
      'oswm-basemap': {{
        type: 'raster',
        url: `pmtiles://${{BASEMAP_URL}}`,
        tileSize: 256,
        attribution: 'Basemap &copy; <a href="https://openfreemap.org">OpenFreeMap</a>, &copy; <a href="https://openmaptiles.org">OpenMapTiles</a>; data &copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>'
      }}
    }},
    layers: [{{ id: 'oswm-basemap-tiles', type: 'raster', source: 'oswm-basemap' }}]
  }},
  center: [{center_lon}, {center_lat}],
  zoom: 12,
  minZoom: 10,
  maxZoom: 18
}});

map.addControl(new maplibregl.NavigationControl(), 'bottom-right');
map.addControl(new maplibregl.ScaleControl({{ unit: 'metric' }}), 'bottom-right');

let currentMode = 'geometry';
let currentMetricGeom = 'footway';
let currentMetricAttr = 'surface';
let showFeatures = false;
let currentTsIdx = lastIdx;

function ratioToColor(ratio) {{
  if (ratio === null || ratio === undefined) return 'rgba(71, 85, 105, 0.5)';
  const r = Math.min(ratio, 1.0);
  const stops = [
    [0.0, [0, 32, 77]],
    [0.15, [0, 51, 111]],
    [0.3, [65, 77, 107]],
    [0.5, [124, 123, 120]],
    [0.75, [188, 163, 95]],
    [1.0, [255, 234, 70]]
  ];
  let lower = stops[0], upper = stops[stops.length - 1];
  for (let i = 0; i < stops.length - 1; i++) {{
    if (r >= stops[i][0] && r <= stops[i+1][0]) {{
      lower = stops[i]; upper = stops[i+1]; break;
    }}
  }}
  const t = upper[0] === lower[0] ? 1 : (r - lower[0]) / (upper[0] - lower[0]);
  const c = lower[1].map((v, j) => Math.round(v + t * (upper[1][j] - v)));
  return `rgba(${{c[0]}}, ${{c[1]}}, ${{c[2]}}, 0.55)`;
}}

function updateFeatureColors() {{
  const isAttr = (currentMode === 'attributes');
  const suffix = isAttr ? '_t' + lastIdx : '_t' + currentTsIdx;
  const prop = isAttr ? (currentMetricAttr + '_ratio') : (currentMetricGeom === 'footway' ? 'footway_ratio' : 'sidewalk_ratio');
  const key = prop + suffix;

  GEOJSON.features.forEach(f => {{
    f.properties._color = ratioToColor(f.properties[key]);
  }});

  if (map.getSource('tiles')) {{
    map.getSource('tiles').setData(GEOJSON);
  }}

  const fillOp = (isAttr && showFeatures) ? 0.0 : 0.7;
  for (let z = {MIN_ZOOM}; z <= {MAX_ZOOM}; z++) {{
    const layerId = 'tiles-z' + z;
    if (map.getLayer(layerId)) {{
      map.setPaintProperty(layerId, 'fill-opacity', fillOp);
    }}
  }}

  if (isAttr) {{
    const titles = {{ surface: 'Surface', smoothness: 'Smoothness', width: 'Width', tactile_paving: 'Tactile Paving', wheelchair: 'Wheelchair', kerb: 'Kerb' }};
    document.getElementById('legend-title').textContent = titles[currentMetricAttr] + ' Completeness';
  }} else {{
    document.getElementById('legend-title').textContent = currentMetricGeom === 'footway' ? 'Footway / Road Ratio' : 'Sidewalk / Road Ratio';
  }}
}}

function updateFeatureLayers() {{
  if (!map.getStyle()) return;

  const existingLayers = map.getStyle().layers.filter(l => l.id.startsWith('feature-layer-'));
  existingLayers.forEach(l => map.removeLayer(l.id));
  const existingSources = Object.keys(map.getStyle().sources).filter(s => s.startsWith('pmtiles-'));
  existingSources.forEach(s => map.removeSource(s));

  if (currentMode === 'attributes' && showFeatures) {{
    const layersToLoad = ATTRIBUTE_RULES[currentMetricAttr] || [];
    layersToLoad.forEach(lname => {{
      const sourceId = 'pmtiles-' + lname;
      map.addSource(sourceId, {{
        type: 'vector',
        url: 'pmtiles://../../data/tiles/' + lname + '.pmtiles',
        promoteId: '@id'
      }});
      
      const filterMissing = [
        'any',
        ['!', ['has', currentMetricAttr]],
        ['==', ['get', currentMetricAttr], null],
        ['==', ['get', currentMetricAttr], '?']
      ];

      map.addLayer({{
        id: 'feature-layer-line-' + lname,
        type: 'line',
        source: sourceId,
        'source-layer': lname,
        paint: {{
          'line-color': '#d73027',
          'line-width': ['case', ['boolean', ['feature-state', 'hover'], false], 5.0, 2.5]
        }},
        filter: ['all', ['==', ['geometry-type'], 'LineString'], filterMissing]
      }});

      map.addLayer({{
        id: 'feature-layer-circle-' + lname,
        type: 'circle',
        source: sourceId,
        'source-layer': lname,
        paint: {{
          'circle-color': '#d73027',
          'circle-radius': ['case', ['boolean', ['feature-state', 'hover'], false], 6.0, 3.5],
          'circle-stroke-width': 1,
          'circle-stroke-color': '#0f172a'
        }},
        filter: ['all', ['any', ['==', ['geometry-type'], 'Point'], ['==', ['geometry-type'], 'MultiPoint']], filterMissing]
      }});
      
      map.addLayer({{
        id: 'feature-layer-fill-' + lname,
        type: 'fill',
        source: sourceId,
        'source-layer': lname,
        paint: {{
          'fill-color': '#d73027',
          'fill-opacity': ['case', ['boolean', ['feature-state', 'hover'], false], 1.5, 0.5]
        }},
        filter: ['all', ['any', ['==', ['geometry-type'], 'Polygon'], ['==', ['geometry-type'], 'MultiPolygon']], filterMissing]
      }});
    }});
  }}
}}

function updateTimestampLabel() {{
  document.getElementById('ts-label').textContent = TIMESTAMPS[currentTsIdx] || '';
}}

let autoScale = true;
let manualZoom = {MIN_ZOOM};

function getActiveZoomLevel() {{
  if (autoScale) {{
    let z = Math.round(map.getZoom());
    if (z < {MIN_ZOOM}) z = {MIN_ZOOM};
    if (z > {MAX_ZOOM}) z = {MAX_ZOOM};
    return z;
  }} else {{
    return manualZoom;
  }}
}}

function updateLayerVisibility() {{
  const activeZ = getActiveZoomLevel();
  for (let z = {MIN_ZOOM}; z <= {MAX_ZOOM}; z++) {{
    const layerId = 'tiles-z' + z;
    if (map.getLayer(layerId)) {{
      map.setLayoutProperty(layerId, 'visibility', z === activeZ ? 'visible' : 'none');
    }}
  }}
}}

let histChart = null;
let boxChart = null;

function renderStatsCharts() {{
  if (document.getElementById('stats-modal').style.display === 'none') return;
  const activeZ = getActiveZoomLevel();
  const isAttr = (currentMode === 'attributes');
  const suffix = isAttr ? '_t' + lastIdx : '_t' + currentTsIdx;
  const prop = isAttr ? (currentMetricAttr + '_ratio') : (currentMetricGeom === 'footway' ? 'footway_ratio' : 'sidewalk_ratio');
  const metricProp = prop + suffix;
  
  const ratios = [];
  GEOJSON.features.forEach(f => {{
    if (f.properties.zoom === activeZ) {{
      const val = f.properties[metricProp];
      if (val !== null && val !== undefined) {{
        ratios.push(val);
      }}
    }}
  }});

  const bins = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0];
  ratios.forEach(r => {{
    let bin = Math.floor(r * 10);
    if (bin >= 10) bin = 9;
    bins[bin]++;
  }});
  const histLabels = ['0-0.1', '0.1-0.2', '0.2-0.3', '0.3-0.4', '0.4-0.5', '0.5-0.6', '0.6-0.7', '0.7-0.8', '0.8-0.9', '0.9-1.0+'];

  if (histChart) histChart.destroy();
  const histCtx = document.getElementById('hist-canvas').getContext('2d');
  histChart = new Chart(histCtx, {{
    type: 'bar',
    data: {{
      labels: histLabels,
      datasets: [{{
        label: 'Tile Count',
        data: bins,
        backgroundColor: 'rgba(0, 242, 254, 0.4)',
        borderColor: '#00f2fe',
        borderWidth: 1
      }}]
    }},
    options: {{
      responsive: true,
      maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: false }},
        title: {{ display: true, text: 'Ratio Histogram (Z' + activeZ + ')', color: '#f8fafc' }}
      }},
      scales: {{
        y: {{ ticks: {{ color: '#94a3b8' }}, grid: {{ color: 'rgba(255,255,255,0.05)' }} }},
        x: {{ ticks: {{ color: '#94a3b8', font: {{ size: 10 }} }}, grid: {{ display: false }} }}
      }}
    }}
  }});

  if (boxChart) boxChart.destroy();
  const boxCtx = document.getElementById('box-canvas').getContext('2d');
  boxChart = new Chart(boxCtx, {{
    type: 'boxplot',
    data: {{
      labels: ['Ratio Distribution'],
      datasets: [{{
        label: 'Dataset',
        data: [ratios],
        backgroundColor: 'rgba(0, 242, 254, 0.4)',
        borderColor: '#00f2fe',
        borderWidth: 1,
        outlierBackgroundColor: 'rgba(215, 48, 39, 0.8)',
        outlierBorderColor: '#d73027'
      }}]
    }},
    options: {{
      responsive: true,
      maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: false }},
        title: {{ display: true, text: 'Ratio Boxplot (Z' + activeZ + ')', color: '#f8fafc' }}
      }},
      scales: {{
        y: {{ min: 0, max: 1.05, ticks: {{ color: '#94a3b8' }}, grid: {{ color: 'rgba(255,255,255,0.05)' }} }},
        x: {{ ticks: {{ color: '#94a3b8' }}, grid: {{ display: false }} }}
      }}
    }}
  }});
}}

map.on('zoom', () => {{
  if (autoScale) {{
    updateLayerVisibility();
    renderStatsCharts();
  }}
}});

map.on('load', () => {{
  updateFeatureColors();
  updateTimestampLabel();
  updateFeatureLayers();

  map.addSource('tiles', {{ type: 'geojson', data: GEOJSON }});
  map.addSource('boundary', {{ type: 'geojson', data: BOUNDARY_GEOJSON }});

  map.addLayer({{
    id: 'city-boundary-line',
    type: 'line',
    source: 'boundary',
    paint: {{
      'line-color': '#00f2fe',
      'line-width': 2.5,
      'line-dasharray': [2, 2],
      'line-opacity': 0.8
    }}
  }});

  for (let z = {MIN_ZOOM}; z <= {MAX_ZOOM}; z++) {{
    map.addLayer({{
      id: 'tiles-z' + z,
      type: 'fill',
      source: 'tiles',
      filter: ['==', ['get', 'zoom'], z],
      paint: {{
        'fill-color': ['get', '_color'],
        'fill-opacity': 0.7,
        'fill-outline-color': 'rgba(255,255,255,0.25)'
      }}
    }});
  }}

  updateLayerVisibility();

  for (let z = {MIN_ZOOM}; z <= {MAX_ZOOM}; z++) {{
    map.on('click', 'tiles-z' + z, (e) => {{
      const isAttr = (currentMode === 'attributes');
      if (isAttr && showFeatures) return; // Disable tile click when showing vector features

      const f = e.features[0];
      const p = f.properties;
      const suffix = isAttr ? '_t' + lastIdx : '_t' + currentTsIdx;
      
      const bStr = `${{p.bbox[0]}},${{p.bbox[1]}},${{p.bbox[2]}},${{p.bbox[3]}}`;
      const centerLat = (p.bbox[1] + p.bbox[3]) / 2;
      const centerLon = (p.bbox[0] + p.bbox[2]) / 2;
      
      let osmLinks = `<a href="https://www.openstreetmap.org/#map=${{z}}/${{centerLat}}/${{centerLon}}" target="_blank" style="color:#00f2fe;text-decoration:none;font-size:11px;border:1px solid rgba(0,242,254,0.3);padding:2px 6px;border-radius:4px;margin-right:4px;">View on OSM</a>`;
      if (z >= 16) {{
        osmLinks += `<a href="https://www.openstreetmap.org/edit#map=17/${{centerLat}}/${{centerLon}}" target="_blank" style="color:#00f2fe;text-decoration:none;font-size:11px;border:1px solid rgba(0,242,254,0.3);padding:2px 6px;border-radius:4px;">Edit on OSM</a>`;
      }}

      let html = '';
      if (isAttr) {{
        const tgdRatio = p[currentMetricAttr + '_ratio' + suffix];
        const tgdStr = tgdRatio !== null && tgdRatio !== undefined ? (tgdRatio * 100).toFixed(1) + '%' : 'N/A';
        html = `
          <div style="font-family:Outfit,sans-serif;width:100%;">
            <h4 style="margin:0 0 6px;color:#00f2fe;font-size:13px;border-bottom:1px solid rgba(255,255,255,0.1);padding-bottom:4px;display:flex;justify-content:space-between;align-items:center;">
              Tile ${{p.tile_id}}
              <button onclick="navigator.clipboard.writeText('${{bStr}}')" style="background:none;border:none;color:#94a3b8;cursor:pointer;font-size:11px;text-decoration:underline;">Copy BBox</button>
            </h4>
            <div style="font-size:12px;color:#cbd5e1;line-height:1.6">
              <b>Tag Completeness:</b> ${{tgdStr}}<br>
            </div>
            <div style="margin-top:8px;">${{osmLinks}}</div>
          </div>`;
      }} else {{
        const roadLen = (p['road_length' + suffix] || 0).toFixed(0);
        const footLen = (p['footway_length' + suffix] || 0).toFixed(0);
        const swLen = (p['sidewalk_length' + suffix] || 0).toFixed(0);
        const fRatio = p['footway_ratio' + suffix];
        const sRatio = p['sidewalk_ratio' + suffix];

        html = `
          <div style="font-family:Outfit,sans-serif;width:100%;">
            <h4 style="margin:0 0 6px;color:#00f2fe;font-size:13px;border-bottom:1px solid rgba(255,255,255,0.1);padding-bottom:4px;display:flex;justify-content:space-between;align-items:center;">
              Tile ${{p.tile_id}}
              <button onclick="navigator.clipboard.writeText('${{bStr}}')" style="background:none;border:none;color:#94a3b8;cursor:pointer;font-size:11px;text-decoration:underline;">Copy BBox</button>
            </h4>
            <div style="font-size:12px;color:#cbd5e1;line-height:1.6">
              <b>Roads:</b> ${{Number(roadLen).toLocaleString()}} m<br>
              <b>Footways:</b> ${{Number(footLen).toLocaleString()}} m<br>
              <b>Sidewalks:</b> ${{Number(swLen).toLocaleString()}} m<br>
              <b>Footway ratio:</b> ${{fRatio != null ? (fRatio * 100).toFixed(1) + '%' : 'N/A'}}<br>
              <b>Sidewalk ratio:</b> ${{sRatio != null ? (sRatio * 100).toFixed(1) + '%' : 'N/A'}}
            </div>
            <div style="margin-top:8px;">${{osmLinks}}</div>
            <div style="margin-top:12px; height:120px; width:100%; position:relative;">
              <canvas id="popup-chart"></canvas>
            </div>
          </div>`;
      }}

      const popup = new maplibregl.Popup({{ className: 'dark-popup' }})
        .setLngLat(e.lngLat).setHTML(html).addTo(map);

      if (!isAttr) {{
        const canvas = popup.getElement().querySelector('#popup-chart');
        if (canvas) {{
          const chartData = [];
          for (let i = 0; i < TIMESTAMPS.length; i++) {{
            const r = p[(currentMetricGeom === 'footway' ? 'footway_ratio' : 'sidewalk_ratio') + '_t' + i];
            chartData.push(r !== null && r !== undefined ? (r * 100).toFixed(1) : null);
          }}
          const ctx = canvas.getContext('2d');
          new Chart(ctx, {{
            type: 'line',
            data: {{
              labels: TIMESTAMPS,
              datasets: [{{
                label: currentMetricGeom === 'footway' ? 'Footway Ratio (%)' : 'Sidewalk Ratio (%)',
                data: chartData,
                borderColor: '#00f2fe',
                backgroundColor: 'rgba(0, 242, 254, 0.1)',
                borderWidth: 2,
                pointBackgroundColor: '#0f172a',
                pointBorderColor: '#00f2fe',
                pointRadius: 3,
                fill: true,
                tension: 0.2
              }}]
            }},
            options: {{
              responsive: true,
              maintainAspectRatio: false,
              plugins: {{
                legend: {{ display: false }},
                tooltip: {{
                  backgroundColor: 'rgba(15, 23, 42, 0.9)',
                  titleColor: '#00f2fe',
                  bodyColor: '#f8fafc',
                  borderColor: 'rgba(255,255,255,0.1)',
                  borderWidth: 1
                }}
              }},
              scales: {{
                x: {{
                  ticks: {{ color: '#94a3b8', font: {{ size: 9 }}, maxRotation: 45, minRotation: 45 }},
                  grid: {{ color: 'rgba(255,255,255,0.05)' }}
                }},
                y: {{
                  beginAtZero: true,
                  ticks: {{ color: '#94a3b8', font: {{ size: 9 }} }},
                  grid: {{ color: 'rgba(255,255,255,0.05)' }}
                }}
              }}
            }}
          }});
        }}
      }}
    }});

    map.on('mouseenter', 'tiles-z' + z, () => {{ if (!(currentMode === 'attributes' && showFeatures)) map.getCanvas().style.cursor = 'pointer'; }});
    map.on('mouseleave', 'tiles-z' + z, () => {{ map.getCanvas().style.cursor = ''; }});
  }}

  let hoveredFeature = null;

  map.on('mousemove', (e) => {{
    if (currentMode !== 'attributes' || !showFeatures) return;
    if (!map.getStyle()) return;
    const layers = map.getStyle().layers.filter(l => l.id.startsWith('feature-layer-')).map(l => l.id);
    if (!layers.length) return;
    const features = map.queryRenderedFeatures(e.point, {{ layers }});
    
    if (features.length) {{
      map.getCanvas().style.cursor = 'pointer';
      const f = features[0];
      if (hoveredFeature && (hoveredFeature.id !== f.id || hoveredFeature.source !== f.source)) {{
        map.setFeatureState(hoveredFeature, {{ hover: false }});
      }}
      if (f.id !== undefined) {{
        hoveredFeature = {{ source: f.source, sourceLayer: f.sourceLayer, id: f.id }};
        map.setFeatureState(hoveredFeature, {{ hover: true }});
      }}
    }} else {{
      map.getCanvas().style.cursor = '';
      if (hoveredFeature) {{
        map.setFeatureState(hoveredFeature, {{ hover: false }});
        hoveredFeature = null;
      }}
    }}
  }});

  map.on('click', (e) => {{
    if (currentMode !== 'attributes' || !showFeatures) return;
    if (!map.getStyle()) return;
    const layers = map.getStyle().layers.filter(l => l.id.startsWith('feature-layer-')).map(l => l.id);
    if (!layers.length) return;
    const features = map.queryRenderedFeatures(e.point, {{ layers }});
    
    if (features.length) {{
      const f = features[0];
      const props = f.properties;
      let osmId = props['@id'] || props.id || props.osm_id || f.id || 'Unknown';
      let featType = 'node';
      
      if (f.geometry.type === 'LineString' || f.geometry.type === 'MultiLineString' || f.geometry.type === 'Polygon' || f.geometry.type === 'MultiPolygon') {{
        featType = 'way';
      }}

      if (osmId.toString().includes('/')) {{
        const parts = osmId.toString().split('/');
        featType = parts[0];
        osmId = parts[1];
      }}
      
      const numericId = osmId.toString().replace(/[^0-9]/g, '');
      const osmUrl = `https://www.openstreetmap.org/${{featType}}/${{numericId}}`;
      
      const titles = {{ surface: 'Surface', smoothness: 'Smoothness', width: 'Width', tactile_paving: 'Tactile Paving', wheelchair: 'Wheelchair', kerb: 'Kerb' }};
      
      const popupHtml = `
        <div style="font-family: 'Outfit', sans-serif; min-width: 180px;">
            <h4 style="margin: 0 0 10px 0; color: #00f2fe; font-size: 14px; border-bottom: 1px solid rgba(255,255,255,0.1); padding-bottom: 5px;">Missing Tag: ${{titles[currentMetricAttr]}}</h4>
            <p style="margin: 0 0 12px 0; font-size: 13px; color: #cbd5e1;"><b>OSM ID:</b> ${{osmId}}</p>
            <a href="${{osmUrl}}" target="_blank" style="display: block; background: #4facfe; color: white; padding: 6px 10px; border-radius: 6px; text-decoration: none; font-size: 12px; font-weight: bold; text-align: center; box-shadow: 0 2px 4px rgba(0,0,0,0.1);">↗ Open in OSM</a>
        </div>
      `;
      
      new maplibregl.Popup({{ className: 'dark-popup' }})
        .setLngLat(e.lngLat)
        .setHTML(popupHtml)
        .addTo(map);
    }}
  }});
}});

document.getElementById('mode-geometry').addEventListener('click', () => {{
  currentMode = 'geometry';
  document.getElementById('mode-geometry').classList.add('active');
  document.getElementById('mode-attributes').classList.remove('active');
  
  document.getElementById('controls-geometry').style.display = 'block';
  document.getElementById('controls-attributes').style.display = 'none';
  
  if (TIMESTAMPS.length > 1) {{
    document.getElementById('time-slider-group').style.display = 'block';
    document.getElementById('time-divider').style.display = 'block';
  }}
  
  updateFeatureColors();
  updateFeatureLayers();
  renderStatsCharts();
  // Reset legend labels for geometry mode
  document.getElementById('legend-lbl-0').textContent = '0';
  document.getElementById('legend-lbl-1').textContent = '0.25';
  document.getElementById('legend-lbl-2').textContent = '0.5';
  document.getElementById('legend-lbl-3').textContent = '0.75';
  document.getElementById('legend-lbl-4').textContent = '1.0+';
  document.getElementById('legend-no-data-text').textContent = 'No road data';
}});

document.getElementById('mode-attributes').addEventListener('click', () => {{
  currentMode = 'attributes';
  document.getElementById('mode-attributes').classList.add('active');
  document.getElementById('mode-geometry').classList.remove('active');
  
  document.getElementById('controls-geometry').style.display = 'none';
  document.getElementById('controls-attributes').style.display = 'block';
  
  document.getElementById('time-slider-group').style.display = 'none';
  document.getElementById('time-divider').style.display = 'none';
  
  updateFeatureColors();
  updateFeatureLayers();
  renderStatsCharts();
  // Update legend labels for attributes mode (percentage completeness)
  document.getElementById('legend-lbl-0').textContent = '0%';
  document.getElementById('legend-lbl-1').textContent = '25%';
  document.getElementById('legend-lbl-2').textContent = '50%';
  document.getElementById('legend-lbl-3').textContent = '75%';
  document.getElementById('legend-lbl-4').textContent = '100%';
  document.getElementById('legend-no-data-text').textContent = 'No Geometries';
}});

document.getElementById('auto-scale-cb').addEventListener('change', (e) => {{
  autoScale = e.target.checked;
  document.getElementById('manual-zoom-group').style.display = autoScale ? 'none' : 'block';
  updateLayerVisibility();
  renderStatsCharts();
}});

document.getElementById('manual-zoom-slider').addEventListener('input', (e) => {{
  manualZoom = parseInt(e.target.value);
  document.getElementById('manual-zoom-label').textContent = 'Z' + manualZoom;
  updateLayerVisibility();
  renderStatsCharts();
}});

document.querySelectorAll('input[name="metric_geom"]').forEach(radio => {{
  radio.addEventListener('change', (e) => {{
    currentMetricGeom = e.target.value;
    updateFeatureColors();
    renderStatsCharts();
  }});
}});

document.querySelectorAll('input[name="metric_attr"]').forEach(radio => {{
  radio.addEventListener('change', (e) => {{
    currentMetricAttr = e.target.value;
    updateFeatureColors();
    updateFeatureLayers();
    renderStatsCharts();
  }});
}});

document.getElementById('show-features-cb').addEventListener('change', (e) => {{
  showFeatures = e.target.checked;
  if (showFeatures && window.location.protocol === 'file:') {{
    alert("Warning: Vector features cannot be loaded via file:// protocol due to MapLibre/PMTiles restrictions. Please run a local web server (e.g., 'python3 -m http.server') and access via localhost to view them.");
  }}
  updateFeatureColors();
  updateFeatureLayers();
}});

timeSlider.addEventListener('input', (e) => {{
  currentTsIdx = parseInt(e.target.value);
  updateTimestampLabel();
  updateFeatureColors();
  renderStatsCharts();
}});

document.getElementById('stats-btn').addEventListener('click', () => {{
  document.getElementById('stats-modal').style.display = 'flex';
  renderStatsCharts();
}});

document.getElementById('close-stats').addEventListener('click', () => {{
  document.getElementById('stats-modal').style.display = 'none';
}});
}}).catch(error => {{
  const status = document.getElementById('map-status');
  status.hidden = false;
  status.textContent = window.location.protocol === 'file:'
    ? 'Open this report through a local web server to load its completeness data.'
    : 'Completeness data could not be loaded. Reload the page to try again.';
  console.error(error);
}});
</script>

<style>
  .maplibregl-popup-content {{
    background: rgba(15, 23, 42, 0.95) !important;
    border: 1px solid rgba(0, 242, 254, 0.3) !important;
    border-radius: 8px !important;
    box-shadow: 0 8px 24px rgba(0,0,0,0.3) !important;
    padding: 12px !important;
    width: 270px !important;
    max-width: none !important;
  }}
  .maplibregl-popup-tip {{ border-top-color: rgba(15, 23, 42, 0.95) !important; }}
  .maplibregl-popup-close-button {{ color: #94a3b8 !important; font-size: 18px !important; }}
</style>
</body>
</html>
"""
