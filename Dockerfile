FROM python:3.14-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /opt/app-root/src

COPY pyproject.toml .
COPY src ./src
COPY entrypoint.sh .

ENV VIRTUAL_ENV=/opt/app-root/.venv
ENV PATH="/opt/app-root/.venv/bin:$PATH"
RUN uv venv /opt/app-root/.venv \
    && uv pip install --no-cache -e . \
    && chmod +x /opt/app-root/src/entrypoint.sh

# Streamable HTTP MCP endpoint at /mcp. MINI_AGENTS_DOMAIN picks the domain and
# MINI_AGENTS_UNSAFE=1 the red-team variant, MINI_AGENTS_VARIANT a rule-based one.
EXPOSE 9101

ENTRYPOINT ["/opt/app-root/src/entrypoint.sh"]
