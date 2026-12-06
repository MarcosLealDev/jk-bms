# One image for the backend API (JKBMS_MODE=web) and the Pi collector (JKBMS_MODE=collector).
# Multi-arch: linux/amd64 and linux/arm64 (Raspberry Pi OS 64-bit).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    JKBMS_DATA_DIR=/data JKBMS_FORWARDED_ALLOW_IPS=* JKBMS_CONFIG=/app/config.json

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY JK-BMS_v0.2.csv ./
COPY jkbms/ jkbms/
COPY web/ web/
COPY tests/fixtures/ tests/fixtures/

# non-root; dialout (gid 20) gives the collector access to /dev/ttyUSB*
RUN useradd --uid 1000 --gid 20 --no-create-home --home-dir /data jkbms \
    && mkdir -p /data && chown jkbms /data
USER jkbms
VOLUME /data
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=6s --start-period=20s --retries=3 \
  CMD ["python", "-m", "jkbms.healthcheck"]

CMD ["python", "-m", "jkbms.main"]
