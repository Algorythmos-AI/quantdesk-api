# syntax=docker/dockerfile:1
# quantdesk-api image: the api and its jobs from wheels, hash-locked dependencies, non-root, nothing else.
# Build: docker build --secret id=gh_token,env=GH_TOKEN -t quantdesk-api .   (GH_TOKEN: read-only access to the private
# quantdesk-core repository; BuildKit mounts it for one command and it is in no layer and no image.)

FROM python:3.12-slim AS build
WORKDIR /src
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
COPY requirements-build.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements-build.txt
COPY pyproject.toml README.md LICENSE CORE_SHA ./
COPY src ./src
COPY contracts ./contracts
RUN pip wheel --no-cache-dir --no-deps --no-build-isolation -w /wheels .
# quantdesk-core, at the commit in CORE_SHA (a full commit sha names exactly one tree; pip cannot hash-lock a git dependency).
RUN --mount=type=secret,id=gh_token \
    export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="http.https://github.com/.extraheader" \
 && GIT_CONFIG_VALUE_0="Authorization: Basic $(printf 'x-access-token:%s' "$(cat /run/secrets/gh_token)" | base64 -w0)" \
    pip wheel --no-cache-dir --no-deps --no-build-isolation -w /wheels \
    "quantdesk-core @ git+https://github.com/Algorythmos-AI/quantdesk-core.git@$(cat CORE_SHA)"

FROM python:3.12-slim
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
