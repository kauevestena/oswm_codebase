from constants import *
from oswm_codebase.functions import *
from time import sleep, time
import osmnx as ox
from overpass_acquisition import features_from_polygon_with_failover
from pbf_acquisition import PROVENANCE_KEY, features_from_city_checkpoint, pbf_options_from_config
from time_utils import parse_timestamp



def main():
    """
    NOTE: This script attempts to do an incremental data fetch using OHSOME API.
    If the data doesn't exist yet, or the OHSOME API fails, it will fallback
    to a full OSMnx data download, then a regional PBF if Overpass is unavailable.
    """
    # 1. Quick lookup to see if existing data is present
    all_data_exists = True
    for category in layer_tags_dict:
        if not os.path.exists(paths_dict["data_raw"][category]):
            all_data_exists = False
            break

    # 2. Check for the timestamp
    import sys
    sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "datahub/watcher")))
    try:
        from watcher_lib import _load_last_processed_time
        since_dt = _load_last_processed_time("Data Fetching")
    except Exception:
        since_dt = None
        
    # 3. Attempt incremental if we have data and a timestamp
    force_full_fetch = os.environ.get("OSWM_FORCE_FULL_FETCH", "").lower() in {
        "1", "true", "yes", "on"
    }
    checkpoint = os.getenv("OSWM_REPLICATION_CHECKPOINT")
    if not checkpoint and all_data_exists and since_dt and not force_full_fetch:
        print("[getting_data] Existing data found. Attempting incremental update...")
        try:
            import oswm_codebase.incremental_fetch as incremental_fetch
            success = incremental_fetch.fetch_incremental_data(since_dt)
            if success:
                print("[getting_data] Incremental update successful.")
                gen_updating_infotable_page()
                return
            else:
                print("[getting_data] Incremental update failed. Falling back to full download.")
        except Exception as e:
            print(f"[getting_data] Incremental update exception: {e}. Falling back to full download.")
    else:
        print("[getting_data] Missing data or timestamp. Proceeding with full data download...")

    # Getting the boundaries:
    # downloading the boundaries if doesn't exist:
    print("checking boundaries...")
    create_folder_if_not_exists(boundaries_folderpath)
    if not os.path.exists(boundaries_geojson_path):
        try:
            get_territory_polygon(CITY_NAME, boundaries_geojson_path, boundaries_md_path)
            boundaries_gdf = gpd.read_file(boundaries_geojson_path)
            boundary_polygon = boundaries_gdf["geometry"].iloc[0]

            # test if it's a polygon:
            if (boundary_polygon.geom_type != "Polygon") and (
                boundary_polygon.geom_type != "MultiPolygon"
            ):
                raise ValueError("not a polygon")

            # if it's a polygon, save it as geoparquet:
            save_geoparquet(boundaries_gdf, boundaries_path)
        except Exception as exc:
            print(
                "[getting_data] Boundary lookup failed; using the configured "
                f"fallback bounding box: {exc}"
            )
            # if there's no polygon, use the bounding box as input polygon:
            boundaries_gdf = bbox_geodataframe(BOUNDING_BOX)
            boundaries_gdf.to_file(boundaries_geojson_path)
            save_geoparquet(boundaries_gdf, boundaries_path)
            metadata = {"class": "bounding_box"}
            dump_json(metadata, boundaries_md_path)
            boundary_polygon = boundaries_gdf["geometry"].iloc[0]
    else:
        boundaries_gdf = gpd.read_file(boundaries_geojson_path)
        boundary_polygon = boundaries_gdf["geometry"].iloc[0]
        if not os.path.exists(boundaries_path):
            save_geoparquet(boundaries_gdf, boundaries_path)

    # now generating some "boundaries infos" json:
    metric_bondary_polygon = boundaries_gdf.to_crs(boundaries_gdf.estimate_utm_crs())[
        "geometry"
    ].iloc[0]

    boundaries_infos = {
        "name": CITY_NAME,
        "area": round(
            metric_bondary_polygon.area,
            3,
        ),
        "perimeter": round(metric_bondary_polygon.length, 3),
        "bbox": list(boundaries_gdf["geometry"].iloc[0].bounds),
        "center": list(boundaries_gdf["geometry"].iloc[0].centroid.coords[0]),
    }

    dump_json(boundaries_infos, boundaries_infos_path)

    # New approach: download all categories at once and then split in different layers:
    print("downloading all data")

    t1 = time()
    tags = merge_list_of_dictionaries(layer_tags_dict.values())
    if checkpoint:
        as_gdf = features_from_city_checkpoint(ox, checkpoint, boundary_polygon, tags)
    else:
        as_gdf = features_from_polygon_with_failover(
            ox,
            boundary_polygon,
            tags,
            endpoints=globals().get(
                "OVERPASS_ENDPOINTS",
                (
                    "https://overpass-api.de/api",
                    "https://overpass.kumi.systems/api",
                ),
            ),
            attempts_per_endpoint=globals().get("OVERPASS_ATTEMPTS_PER_ENDPOINT", 2),
            backoff_seconds=globals().get("OVERPASS_BACKOFF_SECONDS", 5),
            pbf_options=pbf_options_from_config(globals(), minimum_timestamp=since_dt),
        )
    acquisition = as_gdf.attrs.get(PROVENANCE_KEY, {})
    print(f"    took {time()-t1:.2f} seconds, with {len(as_gdf)} features")

    # removing all with globally invalid values:
    as_gdf = as_gdf[~as_gdf.isin(OTHER_FOOTWAY_EXCLUSION_RULES).any(axis=1)]
    print(f"    now with {len(as_gdf)} features after filtering out with exclusion rules")

    # working around with Fiona not supporting columns parsed as lists
    for column in as_gdf.columns:
        if as_gdf[column].dtype == object:
            as_gdf[column] = as_gdf[column].astype(str)

    # to get rid of fragmentation warning:
    as_gdf = as_gdf.copy()

    # adapting osmnx output:
    as_gdf.reset_index(inplace=True)
    as_gdf.replace("nan", None, inplace=True)
    as_gdf.rename(columns={"osmid": "id"}, inplace=True)

    print("splitting layers:")
    # small adaptations as OSMNX works differentlydownloaded in
    for category in layer_tags_dict:
        # outpath = f'data/{category}_raw.geojson'
        outpath = paths_dict["data_raw"][category]

        belonging = as_gdf.isin(layer_tags_dict[category]).any(axis=1)

        to_save = as_gdf[belonging].copy()

        # as_gdf[belonging].to_file(outpath)
        save_geoparquet(to_save, outpath)

        as_gdf = as_gdf[~belonging]

        print("    picking", category, "from data, with", len(as_gdf), "remaining")

        # as_gdf = ox.features_from_bbox(
        # BOUNDING_BOX[2], BOUNDING_BOX[0], BOUNDING_BOX[3], BOUNDING_BOX[1], layer_tags_dict[category])

    print("finishing...")
    # to record data aging:
    # An extract describes its replication cutoff, not the time we downloaded it.
    record_datetime("Data Fetching", value=parse_timestamp(acquisition.get("snapshot_timestamp")))
    dump_json(
        acquisition or {"provider": "overpass", "acquired_at": formatted_datetime_now()},
        os.path.join(os.path.dirname(updating_infos_path), "acquisition.json"),
    )
    sleep(0.1)

    # generate the "report" of the updating info
    gen_updating_infotable_page()

if __name__ == '__main__':
    main()
