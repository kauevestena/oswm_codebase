from constants import *
from oswm_codebase.functions import *
from time import sleep, time
import osmnx as ox
from overpass_acquisition import features_from_polygon_with_failover
from pbf_acquisition import PROVENANCE_KEY, features_from_city_checkpoint, pbf_options_from_config
from time_utils import parse_timestamp



def main():
    """Acquire current features from a city checkpoint or a full snapshot."""
    checkpoint = os.getenv("OSWM_REPLICATION_CHECKPOINT")
    try:
        registry = read_json(updating_infos_path)
    except (FileNotFoundError, ValueError):
        registry = {}
    timestamp = registry.get("Data Fetching") if isinstance(registry, dict) else None
    since_dt = parse_timestamp(timestamp, METADATA_TIMEZONE)

    boundary_polygon = ensure_node_boundary()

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
