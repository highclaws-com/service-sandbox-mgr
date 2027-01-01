# Schema source only; this stage is discarded.
FROM guacamole/guacamole:1.6.0 AS guacamole

FROM python:3.14.11-slim-trixie

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential curl openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://get.docker.com -o get-docker.sh \
    && VERSION=29.9.2 sh get-docker.sh \
    && pip install --no-cache-dir pip==26.2.2 uv==0.13.5

# Applied by init_db().
COPY --from=guacamole /opt/guacamole/bin/initdb.sh /opt/guacamole/bin/initdb.sh
COPY --from=guacamole /opt/guacamole/extensions/guacamole-auth-jdbc/postgresql/schema /opt/guacamole/extensions/guacamole-auth-jdbc/postgresql/schema

COPY pyproject.toml uv.lock ./

RUN uv sync --locked --no-dev --no-install-project --no-cache
ENV PATH="/app/.venv/bin:${PATH}"

COPY . .

CMD ["python", "main.py"]
