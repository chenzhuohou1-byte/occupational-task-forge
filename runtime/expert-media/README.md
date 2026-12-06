# Offline media/geospatial runtimes

Registers two existing, locally verified Linux/arm64 images; neither contains task inputs, reference answers, model credentials or model scores.

| Image | Definition | Capabilities |
|---|---|---|
| `exp1125-judge:trixie` | [Dockerfile.judge](Dockerfile.judge) | Audacity, FFmpeg/ffprobe, MuseScore 3, Xvfb/xdotool, PyQGIS bindings |
| `ale-examinee:exp1125-trixie-v1` | [Dockerfile.examinee](Dockerfile.examinee) | Above plus Python launcher, NumPy/SciPy/Pandas/Pillow/Shapely and VTK |

Verified software versions and local image IDs are in [verified-images.json](verified-images.json). PyQGIS is the QGIS Python SDK: this does **not** promise the `qgis` desktop executable, `qgis_process`, Godot, FreeCAD, R, LibreOffice or OfficePy packages in these base images.

From the repository root, on a machine without the existing tags:

```bash
docker build -f runtime/expert-media/Dockerfile.judge -t exp1125-judge:trixie runtime/expert-media
docker build -f runtime/expert-media/Dockerfile.examinee -t ale-examinee:exp1125-trixie-v1 runtime/expert-media
```

Do not overwrite a tag used by an active or historical measurement. If rebuilding changes software versions, use a new tag, validate it and register it before formal N7; do not resume old result files under a changed environment. The manifests identify the locally verified images, not registry-published pullable images. Only Linux/arm64 has been validated here; other platforms need their own checks.

The software registry is a platform-wide union for availability hints, not a guarantee that every registered image contains every listed tool. Select the task's actual runtime explicitly.

Candidate execution continues to use the existing Docker sandbox: no network, read-only root/input/software, non-root user, dropped capabilities and bounded memory/PIDs. An evaluator must additionally isolate candidate execution and keep reference materials outside candidate visibility.

Software comes from Debian repositories (Audacity/MuseScore/QGIS GPL-family licenses, FFmpeg build-dependent LGPL/GPL, scientific Python libraries under their respective licenses). This registration does not grant redistribution/training rights for any task materials.
