# QGIS desktop/processing runtime; public software and synthetic smoke only.
# Linux/arm64 verified. Rebuild into a NEW tag and revalidate, never overwrite v1.
# Check the registered base image ID before rebuilding:
# sha256:cebcf2d65bb140c6878d6127eb561c61964337aa9f544826aa22636ad520d33f
ARG BASE_IMAGE=ale-examinee:exp1201-office-r-v1
FROM ${BASE_IMAGE}
ARG QGIS_DEB_VERSION=3.40.6+dfsg-1
USER root
# Refuse version drift rather than silently installing a newer QGIS.
# Exact Debian package versions must still be available at build time.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      qgis=${QGIS_DEB_VERSION} \
      qgis-common=${QGIS_DEB_VERSION} \
      qgis-providers=${QGIS_DEB_VERSION} \
      python3-qgis=${QGIS_DEB_VERSION} \
      python3-pip python3-packaging python3-certifi xvfb xauth \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-gis-arm64.txt /opt/ale-software-prep/requirements-gis-arm64.txt
RUN python3 -m pip install --no-cache-dir --no-deps --only-binary=:all: --require-hashes \
      --target /opt/ale-gispy -r /opt/ale-software-prep/requirements-gis-arm64.txt
# Preserve original OfficePy; system NumPy/Pandas/Shapely/PyProj are not replaced.
ENV PYTHONPATH=/opt/ale-officepy:/opt/ale-gispy:/usr/share/qgis/python:/usr/share/qgis/python/plugins
COPY verify_qgis_dependencies.py qgis_desktop_smoke.py /opt/ale-software-prep/
# No task inputs, scoring code or reference answers are copied.
# Runtime acceptance is separate from building. Retain the original provenance
# label: registration is by fixed tag/ID, not this historical build-time label.
LABEL ale.software.preparation="qgis-3.40.6-desktop-candidate-not-registered"
WORKDIR /work
USER 65534:65534
