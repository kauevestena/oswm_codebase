"""
  setup the variables for your city/territory:

  all of them are mandatory (do not remove any)!!

  This file may be outated, the most recent template is available here:

  https://github.com/kauevestena/oswm_codebase/blob/main/other/templates/config.py

  you can reset the template by running (from node rootfolder): 

  sh oswm_codebase/other/templates/copy_config.sh

"""

# Full city name, it may contain special characters, spaces...
# It can be also the name of a neighborhood if is such a big city or you just want a node for it
# Sometimes being more specific can help, so if you for example want the city of Salvador (Brazil)
# you should use "Salvador, Brazil", since just "Salvador" probably will return "El Salvador", the country
CITY_NAME = "Curitiba"

# Lowercase node ID used in the index map's data/regional_refresh.csv.
# Use underscores for spaces and keep this ID stable after registration.
CITY_SHORTNAME = "curitiba"

# Prefer an exact OpenStreetMap administrative relation for repeatable node
# boundaries.  Leave as None only when the node intentionally relies on the
# ranked CITY_NAME search and BOUNDING_BOX fallback.
OSM_RELATION_ID = None

# Stagger these UTC schedules across nodes before fleet enrollment.  The
# managed workflow synchronizer renders them into GitHub Actions workflows.
NODE_DAILY_CRON = "30 7 * * *"
NODE_WEEKLY_CRON = "5 8 * * 0"
# The managed codebase-sync workflow runs two hours before NODE_DAILY_CRON.
# Set NODE_CODEBASE_SYNC_CRON only when an explicit override is necessary.

# Public-service requests are bounded and identify OSWM.  Large cities and
# simultaneous cold starts should use controlled infrastructure instead.
NOMINATIM_URL = "https://nominatim.openstreetmap.org"
NOMINATIM_USER_AGENT = (
    "OpenSidewalkMap/1.0 (https://github.com/kauevestena/oswm_codebase)"
)
NOMINATIM_TIMEOUT_SECONDS = 30
NOMINATIM_ATTEMPTS = 3
NOMINATIM_BACKOFF_SECONDS = 2

OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api",
    "https://overpass.kumi.systems/api",
)
OVERPASS_ATTEMPTS_PER_ENDPOINT = 2
OVERPASS_BACKOFF_SECONDS = 5

# Geofabrik settings used for city replication and the standalone snapshot fallback.
# "auto" selects the smallest Geofabrik region covering the entire boundary.
# Use a Geofabrik region ID such as "chugoku" to pin a region (coverage checked).
PBF_FALLBACK_ENABLED = True
PBF_REGION = "auto"
PBF_CACHE_DIR = ".cache/oswm/pbf"  # Outside rebuilt/committed node data
PBF_MAX_DOWNLOAD_MIB = 1024
PBF_MAX_AGE_HOURS = 72

# Metadata records are published in English ("en") by default. The timezone is
# automatically determined from MID_LAT/MID_LGT (or BOUNDING_BOX).
# METADATA_TIMEZONE = "America/Sao_Paulo"  # Optional manual override


# username, for adresses
USERNAME = "kauevestena"

# repository name, for many weblink references:
REPO_NAME = "opensidewalkmap_beta"

# BOUNDING BOX:
# by now is mostly a fallback method, if the API fails to download the city polygon using CITY_NAME
# A good tool to find them is: bboxfinder.com
# # entire city:
BOUNDING_BOX = (
    -25.6450101000000004,  # SOUTHERNMOST LATITUDE
    -49.3891399999999976,  # WESTERNMOST  LONGITUDE
    -25.3467008999999983,  # NORTHERNMOST LATITUDE
    -49.1843181999999999,  # EASTERNMOST  LONGITUDE
)

# Set a midpoint for the map AND A Z LEVEL FOR THE INITIAL ZOOM:
MID_LAT = -25.46075
MID_LGT = -49.26135
INITIAL_Z_LEVEL = 19

# API usage examples use a 1 km x 1 km square centred on downtown. Nodes may
# choose a representative civic centre independently from the initial map view.
API_EXAMPLE_AREA_LABEL = "Curitiba downtown (Praça Tiradentes)"
API_EXAMPLE_CENTER_LAT = -25.42973
API_EXAMPLE_CENTER_LON = -49.27196
API_EXAMPLE_BBOX_SIZE_M = 1000

# MIN AND MAX ZOOM LEVELS FOR TILE GENERATION:
# (since there's the 100MB file size limit, for big datasets might be better to stay at 19 or even 18)
TILES_MIN_ZOOM = 9
TILES_MAX_ZOOM = 20

# ROUTING ELEVATION SOURCES
#
# OSM incline=* values always have priority. The providers below are tried in
# descending priority order only when a numeric mapped incline is unavailable.
# The default is globally valid: public Copernicus DEM COGs hosted by AWS,
# with GLO-30 preferred and worldwide GLO-90 used for any unreleased 30 m
# tile. A node may still insert a better local LiDAR/DTM COG before them:
#
# {
#     "type": "local_cog",
#     "path": "path/or/https-url/to/dtm.tif",
#     "source_name": "municipal_lidar_dtm",
#     "priority": 100,
#     "confidence": 90,
#     "resolution_m": 1,
#     "minimum_baseline_m": 8,
#     "sample_count": 7,
# }
#
# Only compact derived slopes are committed. Downloaded raster tiles live in
# the ignored .cache directory.
ELEVATION_CONFIG = {
    "enabled": True,
    "providers": [
        {
            "type": "copernicus_glo30",
            "role": "global_primary",
            "priority": 20,
            "cache_dir": ".cache/oswm/elevation/copernicus_glo30",
            "minimum_baseline_m": 45,
            "sample_count": 7,
            "max_abs_slope_percent": 40,
        },
        {
            "type": "copernicus_glo90",
            "role": "global_coverage_fallback",
            "priority": 10,
            "cache_dir": ".cache/oswm/elevation/copernicus_glo90",
            "minimum_baseline_m": 135,
            "sample_count": 7,
            "max_abs_slope_percent": 40,
        },
    ],
    "request_timeout_seconds": 120,
}

HAZARD_TERRAIN_CONFIG = {
    "enabled": True,
    "max_dimension": 1600,
    "smoothing_sigma_pixels": 3.0,
}


###  THE MORE DELICATE ONES: (leave them unchanged by default, unless you know what you are doing!)

# TAGS FOR ADDITIONAL FOOTWAYS
# you can check the reason behind those default ones at: https://kauevestena.github.io/opensidewalkmap/information/other_footways.html

# Values must all be set as a list, even if there's a single value!!

# depending on local rules, the other types of footways can differ, so you migh tune the options
OTHER_FOOTWAY_RULES = {
    "highway": ["footway", "steps", "living_street", "pedestrian", "track", "path"],
    "foot": ["yes", "designated", "permissive", "destination"],
    "footway": ["alley", "path", "yes"],
    "sidewalk": [
        "no"
    ],  # that's mostly for informal footways, complemented by the exclusion rules for footway
    "sidewalk:both": [
        "no"
    ],  # that's mostly for informal footways, complemented by the exclusion rules for footway
}

# since we download all features containing the tags of the previous rule-set, if there's another tag hierarchically above, we should exclude those features:
OTHER_FOOTWAY_EXCLUSION_RULES = {
    "highway": [
        "trunk",
        "motorway",
        "primary",
        "secondary",
        "trunk_link",
        "motorway_link",
        "primary_link",
        "secondary_link",
    ],
    "access": ["no", "private"],
    "foot": ["no", "use_sidepath", "private"],
}

# # The layer definitions for the other footways:
## WARNING: don't change the layer names or the order of the layers.
# You may change only the definitions in terms of the tags you want to use.
# The employed tags shall be a subset of the ones in OTHER_FOOTWAY_RULES
# any inclusion that might be on OTHER_FOOTWAY_EXCLUSION_RULES will be simply ignored

other_footways_subcatecories = {
    "stairways": {"highway": ["steps"]},
    "main_footways": {
        "highway": ["footway", "living_street", "pedestrian"],
        "foot": ["designated"],
        "footway": ["alley", "path", "yes"],
    },
    "potential_footways": {"highway": ["path", "track"]},
    "informal_footways": {"foot": ["yes", "permissive"]},
    "pedestrian_areas": {},  # defined only by geometry type (Polygon,Multipolygon)
}
