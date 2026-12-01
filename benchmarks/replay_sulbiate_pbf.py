import io,json,sys,os,time
from pathlib import Path
sys.path.insert(0,str(Path("oswm_codebase").resolve()))
import getting_data as gd
import geopandas as gpd, osmium
from pbf_acquisition import features_from_pbf
from time_utils import parse_timestamp
from shapely import equals_exact
def records(p):
    frame=gpd.read_parquet(p)
    return frame.set_index(["element","id"]).geometry.to_dict() if len(frame) else {}
raw=Path("data/raw"); saved={p.name:records(p) for p in raw.glob("*.parquet")}
pbf=Path("/tmp/oswm-sulbiate-261127.osm.pbf")
with osmium.io.Reader(str(pbf)) as fd:
    date=fd.header().get("osmosis_replication_timestamp")
assert date == "2026-11-27T21:21:21Z", date
def acquire(ox,boundary,tags,**kwargs):
    t=time.monotonic()
    df=features_from_pbf(ox,pbf,boundary,tags,excluded_tags=kwargs["pbf_options"]["excluded_tags"], snapshot_timestamp=parse_timestamp(date))
    print("replay",json.dumps(dict(features=len(df),seconds=time.monotonic()-t,**df.attrs["oswm_acquisition"])),flush=True)
    df.attrs["oswm_acquisition"].update(provider="geofabrik_pbf", snapshot_timestamp=date)
    return df
gd.features_from_polygon_with_failover=acquire
gd.main()
for name, old in sorted(saved.items()):
    new=records(raw/name); shared=new.keys() & old.keys()
    print(name,json.dumps(dict(previous=len(old),current=len(new),added=sorted(new.keys()-old.keys()),removed=sorted(old.keys()-new.keys()),geometry_changes=sorted(k for k in shared if not old[k].equals(new[k])))))
