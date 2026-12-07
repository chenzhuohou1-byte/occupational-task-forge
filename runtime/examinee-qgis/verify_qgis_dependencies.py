#!/usr/bin/env python3
"""CLI, wheel/SDK and real processing smoke using synthetic GIS data only."""
from pathlib import Path
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

for directory in ('/opt/ale-officepy', '/opt/ale-gispy', '/usr/share/qgis/python', '/usr/share/qgis/python/plugins'):
    sys.path.insert(0, directory)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    # Validate genuine desktop and processing CLIs, not SDK import alone.
    versions = {}
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen', HOME='/tmp', LANG='C.UTF-8')
    for executable in ('qgis', 'qgis_process'):
        path = shutil.which(executable)
        if not path:
            raise RuntimeError('Missing actual executable: ' + executable)
        r = subprocess.run([path, '--version'], env=env, capture_output=True, text=True, timeout=45)
        text = (r.stdout + r.stderr).strip()
        if r.returncode or '3.40.6' not in text:
            raise RuntimeError(f'{executable} unexpected version/exit: {r.returncode}, {text}')
        versions[executable] = {'path': path, 'version': text}
    import geopandas as gpd
    import pyogrio
    import pandas
    import numpy
    import shapely
    import pyproj
    from shapely.geometry import Point, Polygon
    from qgis.core import Qgis
    assert gpd.__version__ == '1.1.1', gpd.__version__
    assert pyogrio.__version__ == '0.13.0', pyogrio.__version__
    assert Qgis.QGIS_VERSION.startswith('3.40.6'), Qgis.QGIS_VERSION
    # Exercise wheel-GDAL GeoPackage I/O alongside QGIS imports; no original data.
    with tempfile.TemporaryDirectory(prefix='qgis3406_dependency_') as directory:
        path = Path(directory) / 'synthetic.gpkg'
        points = gpd.GeoDataFrame({'toy_id': [1, 2]}, geometry=[Point(-100, 30), Point(-90, 30)], crs='EPSG:4269')
        polygon = gpd.GeoDataFrame({'toy_zone': ['TEST-A']}, geometry=[Polygon([(-101, 29), (-99, 29), (-99, 31), (-101, 31), (-101, 29)])], crs='EPSG:4269')
        points.to_file(path, layer='toy_points', driver='GPKG', engine='pyogrio')
        polygon.to_file(path, layer='toy_zones', driver='GPKG', engine='pyogrio')
        got = gpd.read_file(path, layer='toy_points', engine='pyogrio')
        assert len(got) == 2 and got.crs.to_epsg() == 4269
        layers = pyogrio.list_layers(path).tolist()
        assert {row[0] for row in layers} == {'toy_points', 'toy_zones'}
        # Execute the CLI, not merely list algorithms or import the SDK.
        joined = Path(directory) / 'cli_join.gpkg'
        saved = Path(directory) / 'cli_zones.gpkg'
        commands = [
            ['qgis_process', 'run', 'native:joinattributesbylocation', '--',
             f'INPUT={path}|layername=toy_points', f'JOIN={path}|layername=toy_zones',
             'PREDICATE=0', 'JOIN_FIELDS=toy_zone', 'METHOD=0',
             'DISCARD_NONMATCHING=true', 'PREFIX=', f'OUTPUT={joined}'],
            ['qgis_process', 'run', 'native:savefeatures', '--',
             f'INPUT={path}|layername=toy_zones', f'OUTPUT={saved}'],
        ]
        for command in commands:
            r = subprocess.run(command, env=env, capture_output=True, text=True, timeout=90)
            if r.returncode:
                raise RuntimeError(f'{command[2]} failed ({r.returncode}): ' + (r.stderr + r.stdout)[-1500:])
        got = gpd.read_file(joined, engine='pyogrio')
        assert len(got) == 1 and got.crs.to_epsg() == 4269
        assert int(got.iloc[0]['toy_id']) == 1 and got.iloc[0]['toy_zone'] == 'TEST-A'
        got = gpd.read_file(saved, engine='pyogrio')
        assert len(got) == 1 and got.crs.to_epsg() == 4269 and got.iloc[0]['toy_zone'] == 'TEST-A'
    listing = subprocess.run(['qgis_process', 'list'], env=env, capture_output=True, text=True, timeout=90)
    if listing.returncode or 'native:joinattributesbylocation' not in listing.stdout or 'native:savefeatures' not in listing.stdout:
        raise RuntimeError('Native processing algorithms missing: ' + (listing.stderr or listing.stdout)[-1500:])
    result = {'status': 'PASS', 'CLI': versions, 'versions': {'QGIS_SDK': Qgis.QGIS_VERSION,
              'geopandas': gpd.__version__, 'pyogrio': pyogrio.__version__, 'GDAL_pyogrio': pyogrio.__gdal_version_string__,
              'pandas': pandas.__version__, 'numpy': numpy.__version__, 'shapely': shapely.__version__, 'pyproj': pyproj.__version__},
              'GeoPackageRoundtrip': True, 'processingAlgorithmsPresent': True,
              'qgisProcessSpatialJoinAndSave': True,
              'desktopGUIFunctionalTest': 'NOT_IN_THIS_TEST; run qgis_desktop_smoke.py through actual qgis --code'}
    args.out.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
