# Adapted from github.com/seanreed1111/idempotent-ingestion-pipeline (MIT) at 69ec9a11e498be956173ec09cabaff0d572ff758, Dockerfile.
FROM python:3.13-slim-trixie AS build
COPY --from=astral/uv:0.14.0 /uv /bin/
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.13-slim-trixie
RUN useradd --create-home --uid 10001 app
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
WORKDIR /app
COPY loans ./loans
USER app
CMD ["desk", "--help"]
