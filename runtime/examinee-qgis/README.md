# QGIS desktop / processing examiner runtime

Only `ale-examinee:exp1201-qgis-v1` is registered. It extends the registered `ale-examinee:exp1201-office-r-v1` base with the **real QGIS desktop and `qgis_process`**, not just PyQGIS bindings. Validation is Linux/arm64 only; amd64 is not validated.

- QGIS desktop, processing and PyQGIS: Debian `3.40.6+dfsg-1` (SDK reports `3.40.6-Bratislava`).
- GeoPandas 1.1.1 and pyogrio 0.13.0: public binary wheels fixed by SHA-256 in [requirements-gis-arm64.txt](requirements-gis-arm64.txt). The pyogrio cp311-abi3 arm64 wheel supports the existing CPython 3.13.
- Existing OfficePy and system NumPy/Pandas/Shapely/PyProj are preserved; no dependency resolver replaces them. Inherited R/Calc/media capabilities remain those of the base.
- [verified-images.json](verified-images.json) records exact versions, wheel hashes, source hashes and local image IDs. QGIS uses GPL-family licensing; GeoPandas BSD-3-Clause and pyogrio MIT, with dependencies under their own distribution licenses. Registration grants no rights over task materials.

This is software registration and **toy environment smoke**, not dataset verification, task scoring or model/difficulty measurement. No task data, reference answers, credentials or private endpoints are included. Availability logic, scoring and quality/difficulty thresholds are unchanged.

## Provenance and rebuilding

The accepted local image was retagged from `ale-examinee:exp1201-qgis-candidate-v1` without changing its image ID. The original `ale.software.preparation` label remains historical build-time provenance; the fixed registry entry and image ID define registration, not that label. The source definition retains its software installation steps, with sanitized comments and improved synthetic acceptance scripts. The host launcher binds the **committed smoke scripts** read-only, so acceptance does not rely on older embedded scripts. Image-build source hashes and registered source hashes are distinguished in the verification record.

[Dockerfile](Dockerfile) pins the key QGIS Debian packages and both Python wheels. Debian dependencies are not a full snapshot, so a future rebuild need not produce the same image ID. Check the base ID first; build into a **new, unregistered tag**, then validate and request a separate registration. Never overwrite a measured or registered tag. No software-series wildcard is permitted.

```bash
# From repository root, after verifying the registered base image ID:
docker build --platform linux/arm64 --pull=false \
  -t ale-examinee:qgis-local-buildcheck runtime/examinee-qgis
```

## Persistent full-lifecycle smoke

With the fixed accepted image already available locally, run from a non-root host account:

```bash
python3 -I runtime/examinee-qgis/smoke.py
# Or keep results at a chosen NEW directory (must not already exist):
python3 -I runtime/examinee-qgis/smoke.py --out /path/to/new-qgis-smoke-results
```

[smoke.py](smoke.py) checks the fixed image ID/platform, uses the host UID/GID, no network, a read-only container, bounded resources and a writable **persistent host bind directory at `/results`**. It starts Xvfb directly and waits for its local display socket, avoiding `xvfb-run`'s startup signal-handshake hang when a non-root shell is container PID 1. The display uses no TCP listener in the network-isolated container. Only this software-smoke directory is mounted read-only; do not mount repository roots, home directories or credentials. The temporary HOME/profile stays in `/tmp`, but GeoPackages/project/results must not: `/tmp` outputs can trigger QGIS temporary-layer close warnings and block shutdown.

Acceptance requires all of the following:

1. [verify_qgis_dependencies.py](verify_qgis_dependencies.py): actual `qgis`/`qgis_process` version commands, GeoPandas/pyogrio GeoPackage roundtrip, and **real `qgis_process run` spatial join and feature export**, checked against known toy rows/CRS.
2. [qgis_desktop_smoke.py](qgis_desktop_smoke.py): run inside actual `qgis --code` under Xvfb, a visible native desktop, spatial join, native GeoPackage exports and project save.
3. The application's own Exit action plus an ordinary **Save** confirmation. Save dialogs are not disabled, data is not discarded, and no forced successful exit is used.
4. Both process exits are **0**, plus nonempty persistent GeoPackages, project and screenshot. `acceptance.json` is written only after these checks. A `PASS` operation file alone is insufficient; nonzero/timeout/abort always fails.

The launcher prints the persistent evidence path and retains logs, `exit-codes.json`, `dependencies.json`, `result.json`, `save-confirm.json`, `desktop.png` and the saved GIS artifacts. Standard timeout failures are not treated as acceptance. No task pipeline or model call is launched.
