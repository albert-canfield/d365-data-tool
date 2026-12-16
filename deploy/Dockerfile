# Build from the repository root:  docker build -f deploy/Dockerfile -t d365tool .
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml README.md* LICENSE* ./
COPY src ./src
RUN uv venv /opt/venv && VIRTUAL_ENV=/opt/venv uv pip install --no-cache .

FROM python:3.12-slim
COPY --from=build /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    D365TOOL_HOME=/home/d365/.d365tool
RUN useradd --create-home --uid 10001 d365 \
    && mkdir -p /jobs /home/d365/.d365tool \
    && chown -R d365 /jobs /home/d365
USER d365
WORKDIR /jobs
ENTRYPOINT ["d365"]
CMD ["--help"]
