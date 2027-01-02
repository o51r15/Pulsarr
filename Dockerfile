# The Docker CLI is needed to start the short-lived worker containers that run
# inside the VPN container's network namespace. Copying the static binary from
# the official image avoids adding an apt repository to the Python image.
FROM docker:cli AS dockercli

FROM python:3.12-slim

LABEL org.opencontainers.image.title="Pulsarr" \
      org.opencontainers.image.description="Keeps qBittorrent supplied with the best-performing public trackers" \
      org.opencontainers.image.source="https://github.com/o51r15/pulsarr"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY static/ ./static/
COPY config.example.json .

RUN mkdir -p /app/data

EXPOSE 7374
VOLUME ["/app/data"]

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
    CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:7374/api/ping', timeout=4).status == 200 else 1)"

# Reads PUID, PGID and UMASK and drops root before starting the command.
# With PUID unset the command runs as the container was started (root).
ENTRYPOINT ["python3", "-m", "app.entrypoint"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7374", "--log-level", "info"]
