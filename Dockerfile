FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'
COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev
ARG UID=1000
RUN useradd -u ${UID} -m app && mkdir -p /data && chmod 0777 /data
USER app
ENV PATH="/app/.venv/bin:$PATH" HOME=/tmp
EXPOSE 8080
HEALTHCHECK CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/.well-known/oauth-protected-resource/mcp' % os.environ.get('NOTE_PORT','8080'))" || exit 1
CMD ["note-server", "serve"]
