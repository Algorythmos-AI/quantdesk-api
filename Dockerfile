# syntax=docker/dockerfile:1
# quantdesk-api image: the api and its jobs from wheels, hash-locked dependencies, non-root, nothing else. It builds
# offline: quantdesk-core comes in as a named build context, an export of the commit in CORE_SHA (no token, no fetch).
#   make core-export && docker build --build-context core=.core -t quantdesk-api .      (`make docker` does both)

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS build
WORKDIR /src
COPY requirements-build.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements-build.txt
COPY --from=core / /core
RUN pip wheel --no-cache-dir --no-deps --no-build-isolation -w /wheels /core
COPY pyproject.toml README.md LICENSE CORE_SHA ./
COPY src ./src
COPY contracts ./contracts
RUN pip wheel --no-cache-dir --no-deps --no-build-isolation -w /wheels .

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
# Security updates for the final image (Trivy gate: libzstd1 CVE-2026-124851).
RUN apt-get update && apt-get -y --no-install-recommends upgrade && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=UTC
COPY requirements.txt /tmp/requirements.txt
COPY --from=build /wheels /tmp/wheels
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt \
 && pip install --no-cache-dir --no-deps /tmp/wheels/*.whl \
 && rm -rf /tmp/wheels /tmp/requirements.txt \
 && pip uninstall -y pip \
 && useradd --system --uid 10010 --no-create-home --shell /usr/sbin/nologin qd
USER 10010:10010
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-I", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/livez', timeout=3).status == 200 else 1)"]
ENTRYPOINT ["python", "-I", "-m", "quantdesk_api"]
CMD ["serve"]
