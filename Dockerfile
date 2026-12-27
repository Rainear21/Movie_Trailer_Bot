FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    PORT=8080

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
RUN useradd --create-home bot && mkdir -p /data && chown bot /data
USER bot

# Set by the publish workflow; HomeBot compares this label to spot new builds.
ARG BOT_VERSION=""
ENV BOT_VERSION=$BOT_VERSION
LABEL org.opencontainers.image.version=$BOT_VERSION

VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,os; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/healthz')"
CMD ["python", "bot.py"]
