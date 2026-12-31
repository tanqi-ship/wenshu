# wenshu 容器镜像：只装运行期依赖，首次启动自动建库并发布 bank-mini-v1。
# 模型模式由 scripts/docker_entry.py 决定：.env 里模型三要素齐全走 real，否则 replay。

# 基础镜像已自带 uv 与 Python 3.12；从 ghcr.io 拉取，避开 docker.io 的网络限制。
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# 依赖层单独缓存：只改业务代码时不必重装依赖。
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY app ./app
COPY scripts ./scripts
COPY fixtures ./fixtures
COPY frontend ./frontend
COPY alembic.ini ./alembic.ini
COPY alembic ./alembic
COPY tests/cassettes ./tests/cassettes

RUN uv sync --locked --no-dev

ENV PATH="/app/.venv/bin:$PATH"

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/ready', timeout=4)"]

CMD ["python", "-m", "scripts.docker_entry"]
