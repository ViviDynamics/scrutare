# The QARE stack's image (compose.qa.yaml builds it). Never deployed: unlike the release
# Dockerfile, which installs a prebuilt wheel, it installs scrutare from this tree with the dev
# extra and keeps the tests, so a QARE suite can run pytest inside the booted service. The
# pinned nare comes from the public QARE Core image. The runner imports
# images anonymously and the guest cannot fetch a wheel from GitHub.
# qa.Dockerfile.dockerignore, not .dockerignore, decides what the build context holds.
# Exercise the caller's release independently of future nare wheel updates.
FROM ghcr.io/vividynamics/qare-core:2026.12.80@sha256:2370fdb841a92ed74c7c3119e393aa5c823aed175896034970de4bd421623ce2 AS qare-settings
COPY tests/fixtures/qare-organization.yaml /tmp/organization.yaml
RUN mkdir /tmp/export && qare --version > /tmp/export/version \
    && qare config export --org-config /tmp/organization.yaml \
        --repository ViviDynamics/scrutare > /tmp/export/policy.json

FROM ghcr.io/vividynamics/qare-core:2026.12.80@sha256:2370fdb841a92ed74c7c3119e393aa5c823aed175896034970de4bd421623ce2 AS nare-source
ENV NARE_WHEEL=nare-2026.12.23-py3-none-any.whl
ENV NARE_WHEEL_SHA256=a1e393a4c28726cb759cb2932c59b0a7b232e0ef2dd0d2d89257dfa712c56416
COPY nare.pin /tmp/nare.pin
# Only the pure Python package and its distribution metadata cross Python
# versions. Drop pip's local records so uv generates a fresh console script.
RUN . /tmp/nare.pin \
    && test "$NARE_WHEEL" = "nare-$NARE_RELEASE-py3-none-any.whl" \
    && site="$(python3 -c 'import sysconfig; print(sysconfig.get_path("purelib"))')" \
    && meta="nare-$NARE_RELEASE.dist-info" \
    && grep -Fxq 'Tag: py3-none-any' "$site/$meta/WHEEL" \
    && test "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["archive_info"]["hashes"]["sha256"])' "$site/$meta/direct_url.json")" = "$NARE_WHEEL_SHA256" \
    && mkdir /tmp/nare-dist /tmp/package && cd /tmp/package \
    && cp -R "$site/nare" "$site/$meta" . \
    && rm -f "$meta/INSTALLER" "$meta/REQUESTED" "$meta/direct_url.json" \
    && sed -i -e '/^\.\.\//d' -e '/\/INSTALLER,/d' -e '/\/REQUESTED,/d' -e '/\/direct_url\.json,/d' "$meta/RECORD" \
    && python3 -m zipfile -c "/tmp/nare-dist/$NARE_WHEEL" nare "$meta"

FROM python:3.14-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*
COPY --from=nare-source /tmp/nare-dist /tmp/nare-dist
COPY .qa/nare-requirements.txt /tmp/nare-requirements.txt
COPY nare.pin /tmp/nare.pin
RUN . /tmp/nare.pin \
    && uv venv --python /usr/local/bin/python /opt/nare \
    && uv pip install --python /opt/nare/bin/python --require-hashes -r /tmp/nare-requirements.txt \
    && uv pip install --python /opt/nare/bin/python --no-index --no-deps "/tmp/nare-dist/nare-$NARE_RELEASE-py3-none-any.whl" \
    && uv pip check --python /opt/nare/bin/python \
    && test "$(/opt/nare/bin/nare --version)" = "$NARE_RELEASE"
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src/scrutare/__init__.py src/scrutare/__init__.py
RUN uv sync --python /usr/local/bin/python --locked --extra dev --no-install-project
COPY --from=qare-settings /tmp/export /opt/qare-export
ENV SCRUTARE_QARE_EXPORT=/opt/qare-export
COPY . ./
RUN uv sync --python /usr/local/bin/python --locked --extra dev
RUN useradd --system --create-home --uid 10001 scrutare \
    && mkdir -p /data /run/scrutare \
    && chown -R scrutare:scrutare /app /data /run/scrutare
USER 10001:10001
ENV PATH="/app/.venv/bin:$PATH" \
    SCRUTARE_TEST_NARE_EXECUTABLE=/opt/nare/bin/nare
CMD ["scrutare-app"]
