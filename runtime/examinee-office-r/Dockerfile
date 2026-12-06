# R/Calc examiner runtime. Contains public software only, never task inputs or reference answers.
FROM ale-examinee:exp1125-trixie-v1
USER root
RUN apt-get -o Acquire::Retries=3 update \
 && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
      r-base-core=4.5.0-3 r-recommended=4.5.0-3 \
      libreoffice-calc=4:26.8.3.1-0+deb13u1 python3-uno=4:26.8.3.1-0+deb13u1 \
      fonts-noto-cjk python3-pip ca-certificates curl
RUN (curl --fail --location --retry 3 https://cloud.r-project.org/src/contrib/qcc_2.7.tar.gz -o /tmp/qcc-source.tar.gz \
      || curl --fail --location --retry 3 https://cloud.r-project.org/src/contrib/Archive/qcc/qcc_2.7.tar.gz -o /tmp/qcc-source.tar.gz) \
 && printf '%s  %s\n' ff139a046e6b139ac25537b69be24e0ff32d6a39db6c941d1d02b4710f378251 /tmp/qcc-source.tar.gz | sha256sum --check \
 && R CMD INSTALL /tmp/qcc-source.tar.gz \
 && Rscript --vanilla -e 'stopifnot(as.character(packageVersion("qcc")) == "2.7"); library(MASS); library(survival)'
COPY requirements-officepy.txt /tmp/requirements-officepy.txt
RUN python3 -m pip install --no-cache-dir --only-binary=:all: --no-deps --require-hashes \
      --target /opt/ale-officepy --requirement /tmp/requirements-officepy.txt
ENV PYTHONPATH=/opt/ale-officepy
COPY smoke.py /opt/runtime-smoke.py
RUN python3 /opt/runtime-smoke.py
USER 65534:65534
