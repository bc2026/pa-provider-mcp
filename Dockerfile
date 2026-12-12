FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE server.py ./
RUN uv pip install --system --no-cache .
ENV PORT=8000
EXPOSE 8000
USER nobody
CMD ["sh", "-c", "pa-provider-mcp --transport http --host 0.0.0.0 --port ${PORT}"]
