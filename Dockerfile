# ==============================================================================
# Site Spider - Production Dockerfile
# ==============================================================================
# 默认包含 openpyxl（Excel 图表报告）与 Playwright Chromium Headless Shell（JS 渲染对比）。
# 如仅需核心爬虫 + Excel 导出（更小镜像、更快构建），构建时可传入：
#   INSTALL_PLAYWRIGHT=false ./deploy.sh docker build
# 国内服务器加速可传入：
#   PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
#   PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright \
#   ./deploy.sh docker start
# ==============================================================================

ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}

ARG INSTALL_PLAYWRIGHT=true
ARG PIP_INDEX_URL=""
ARG PLAYWRIGHT_DOWNLOAD_HOST=""

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    CHROMIUM_NO_SANDBOX=true \
    TZ=Asia/Shanghai

WORKDIR /app

# 基础证书、时区支持与 libatomic1（Playwright 内置 Node.js driver 运行依赖 libatomic.so.1）
RUN DEBIAN_FRONTEND=noninteractive apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates \
        tzdata \
        libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# 先安装依赖以充分利用 Docker 层缓存（仅改业务代码时无需重装依赖/浏览器）
COPY requirements.txt ./

RUN set -eux; \
    export DEBIAN_FRONTEND=noninteractive; \
    if [ -z "${PIP_INDEX_URL}" ]; then unset PIP_INDEX_URL; fi; \
    if [ -z "${PLAYWRIGHT_DOWNLOAD_HOST}" ]; then unset PLAYWRIGHT_DOWNLOAD_HOST; fi; \
    if [ "${INSTALL_PLAYWRIGHT}" = "true" ] || [ "${INSTALL_PLAYWRIGHT}" = "1" ]; then \
        pip install -r requirements.txt; \
        python -m playwright install --with-deps --only-shell chromium; \
        rm -rf /var/lib/apt/lists/*; \
    else \
        grep -Ev '^[[:space:]]*(#|playwright|$)' requirements.txt > /tmp/requirements-lite.txt || true; \
        if [ -s /tmp/requirements-lite.txt ]; then \
            pip install -r /tmp/requirements-lite.txt; \
        fi; \
        rm -f /tmp/requirements-lite.txt; \
    fi

# 复制应用代码并切换到非特权用户运行
COPY run.py ./
COPY site_spider ./site_spider

RUN groupadd --system spider \
    && useradd --system --gid spider --create-home --home-dir /home/spider spider \
    && mkdir -p /app/output /app/logs /ms-playwright \
    && chown -R spider:spider /app /ms-playwright

USER spider

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; op = urllib.request.build_opener(urllib.request.ProxyHandler({})); r = op.open('http://127.0.0.1:8765/healthz', timeout=3); code = r.status; r.close(); raise SystemExit(0 if code == 200 else 1)"

STOPSIGNAL SIGTERM

CMD ["python", "run.py", "--host", "0.0.0.0", "--port", "8765"]
