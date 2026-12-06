# R / LibreOffice Calc examiner runtime

Image: `ale-examinee:exp1201-office-r-v1`, layered on the registered media/scientific runtime. Public software only; no task inputs, answers, task-specific solution scripts, gateway keys or model scores are included.

Validated on Linux/arm64:

- R 4.5.0; qcc 2.7; MASS; survival 3.8.3.
- LibreOffice Calc 26.8.3.1 and Python UNO.
- OfficePy: openpyxl 3.1.5, python-docx 1.2.0, et-xmlfile 2.0.0, typing-extensions 4.16.0; system lxml.
- Inherited media/geospatial Python capabilities, not an unrestricted software environment.

[Dockerfile](Dockerfile) pins the key R/Calc packages and qcc source checksum; [requirements-officepy.txt](requirements-officepy.txt) pins public pure-Python wheels by version and SHA-256. The qcc source is retrieved from the current CRAN path or its archive fallback and checked before installation. qcc uses GPL >=2, R GPL-family terms, LibreOffice MPL/LGPL-family terms, and OfficePy packages their distribution licenses.

From the repository root, after building/verifying the base images:

```bash
docker build -t ale-examinee:exp1201-office-r-v1 runtime/examinee-office-r
docker run --rm --network none --read-only --memory 1g --cpus 2 \
  --cap-drop ALL --security-opt no-new-privileges --user 65534:65534 \
  --tmpfs /tmp:rw,nosuid,size=256m -e HOME=/tmp -e LANG=C.UTF-8 \
  --workdir /tmp ale-examinee:exp1201-office-r-v1 python3 -I /opt/runtime-smoke.py
```

[smoke.py](smoke.py) uses synthetic fixtures to check nls, qcc, survival, RDS serialization, PNG/Cairo capability, OfficePy round trips and native Calc recalculation with formulas preserved. It is an environment check, not task scoring or a model measurement.

Use this image explicitly for R/Calc tasks. In a normal candidate Python invocation, `PYTHONPATH=/opt/ale-officepy` supplies OfficePy. Python `-I` intentionally ignores `PYTHONPATH`; the isolated smoke explicitly adds the immutable software path.

Only the existing sandbox grants writable output/scratch and a scratch HOME. No runtime downloads are required. Never mount repository roots, host home directories or credentials. Check the [verified image record](../expert-media/verified-images.json) and use new tags/revalidation if rebuilding changes versions; do not overwrite/resume an old measurement tag with different contents. Registration does not imply all future task requirements (e.g. Godot, FreeCAD, PDAL, extra R packages) are satisfied.
