FROM ale-examinee:py3.12-sci-v1

COPY requirements-ortools.txt /opt/ale/requirements-ortools.txt
RUN python -m pip install --no-cache-dir --no-deps -r /opt/ale/requirements-ortools.txt \
    && python -m pip check

COPY smoke.py /opt/ale/ortools-smoke.py
RUN python /opt/ale/ortools-smoke.py
