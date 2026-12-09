FROM ale-examinee:py3.12-sci-v1

COPY requirements-root.txt /opt/ale/requirements-root.txt
COPY smoke.py /opt/ale/root-smoke.py
RUN python -m pip install --no-cache-dir --no-deps --only-binary=:all: -r /opt/ale/requirements-root.txt \
    && python -m pip check \
    && python /opt/ale/root-smoke.py
