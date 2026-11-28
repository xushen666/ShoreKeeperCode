FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

RUN useradd -m -s /bin/bash sk \
    && mkdir -p /app /workspace /home/sk/.shorekeeper/logs /home/sk/.shorekeeper/traces \
    && chown -R sk:sk /app /workspace /home/sk/.shorekeeper

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN uv sync --no-dev --no-editable \
    && chown -R sk:sk /app

USER sk
WORKDIR /workspace

ENV PATH="/app/.venv/bin:$PATH" \
    HOME="/home/sk" \
    SK_HOST="0.0.0.0" \
    SK_PORT="7437" \
    SK_LOG_FORMAT="json"

EXPOSE 7437

ENTRYPOINT ["sk-core"]
