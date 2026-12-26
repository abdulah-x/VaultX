# pip release used in both stages. The base image ships an older one that has
# known advisories.
ARG PIP_VERSION=26.2.2

# ── Build stage: install the Python dependencies ────────────────────────────
# The compiler lives only here. Every pinned dependency currently installs
# from a wheel; gcc is a fallback for a platform that has none, and it never
# reaches the final image.
FROM python:3.11-slim AS builder
ARG PIP_VERSION

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/* \
    && pip install "pip==${PIP_VERSION}"

COPY requirements.txt /tmp/requirements.txt
# Installed under /install so the final stage can copy the result into
# /usr/local without bringing pip's build leftovers along. Runtime
# dependencies only: test and lint tools are in requirements-dev.txt.
RUN pip install --prefix=/install -r /tmp/requirements.txt


# ── Final image ─────────────────────────────────────────────────────────────
FROM python:3.11-slim
ARG PIP_VERSION

# The UID/GID the application runs as. Fixed, so files it writes to the named
# volumes keep the same owner across rebuilds. On a Linux host that bind-mounts
# ./backend, build with --build-arg APP_UID=$(id -u) --build-arg APP_GID=$(id -g)
# if the container has to write into that directory.
ARG APP_UID=10001
ARG APP_GID=10001

# System packages needed at runtime:
#   curl                  the compose healthcheck of the API
#   postgresql-client-15  pg_dump/pg_restore/psql for services/backup_service.py
#
# The client is pinned to major version 15 to exactly match the PostgreSQL 15
# server in docker-compose.yml - Debian's default postgresql-client package
# pulls a newer major version whose client emits session-setup commands (e.g.
# transaction_timeout, added in PG17) the PG15 server rejects, which makes
# pg_restore exit non-zero even on an otherwise-successful restore.
#
# apt reads the ASCII-armored repository key directly (signed-by=...asc), so
# neither gnupg nor lsb-release has to be installed.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /usr/share/keyrings/postgresql.asc \
    && . /etc/os-release \
    && echo "deb [signed-by=/usr/share/keyrings/postgresql.asc] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client-15 \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid "${APP_GID}" app \
    && useradd --uid "${APP_UID}" --gid "${APP_GID}" --create-home --shell /usr/sbin/nologin app

# pip stays in the image, at the fixed release above: run_tests.sh installs
# requirements-dev.txt with it (as the application user, into its home
# directory). setuptools and wheel come with the base image, have known
# advisories and are not imported by anything at runtime, so they are removed.
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore "pip==${PIP_VERSION}" \
    && pip uninstall --yes --disable-pip-version-check --root-user-action=ignore setuptools wheel

COPY --from=builder /install /usr/local

WORKDIR /app

# Application code, owned by root and read-only to the application user: a
# process that is compromised at runtime cannot rewrite the code it runs.
# .dockerignore keeps .env, backups, caches and the tests out of the context.
COPY . .

# The two directories the application writes to. They are created here, owned
# by the application user, because a new named volume takes its ownership from
# the image directory it is first mounted on (backend_data and backup_data in
# docker-compose.yml). A volume created by an earlier, root-running image keeps
# its root ownership; see the note printed by entrypoint.sh.
RUN mkdir -p /app/data /app/backups \
    && chown "${APP_UID}:${APP_GID}" /app/data /app/backups \
    && chmod 750 /app/backups \
    && python -m compileall -q /app/app /app/alembic

# The entrypoint applies migrations, then starts uvicorn with real workers.
# It replaces a bare `uvicorn ... --reload` CMD: --reload is a development flag
# that spawns a file watcher, and because compose bind-mounts ./backend to /app,
# any write under that directory restarted the API and dropped in-flight
# requests. Set RELOAD=true to opt back into it locally.
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 755 /usr/local/bin/entrypoint.sh

EXPOSE 8000

USER ${APP_UID}:${APP_GID}

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
