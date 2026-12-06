FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir PyYAML==6.0.2

COPY onvif_ptz_proxy /app/onvif_ptz_proxy

ENV CONFIG_PATH=/config/config.yaml \
    HEALTH_PORT=8080 \
    PYTHONUNBUFFERED=1

EXPOSE 8080 8899

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"HEALTH_PORT\", \"8080\")}/health', timeout=3)"

ENTRYPOINT ["python3", "-m", "onvif_ptz_proxy.proxy"]
