FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt "gunicorn>=27,<28"

# App code stays owned by root: the app can't modify itself. Only the two
# data folders are writable, by the default user (uid 1000).
COPY . .
RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin reclip && \
    chmod -R go-w /app && \
    mkdir -p /app/downloads /app/data && \
    chown reclip:reclip /app/downloads /app/data
USER 1000:1000

# The entrypoint installs a fresh yt-dlp module into /tmp/ytdlp on every start
# (/tmp is writable for any user id, also with a read-only root filesystem).
# The image's own yt-dlp launcher runs `from yt_dlp import main`, so putting
# /tmp/ytdlp first on PYTHONPATH makes it use the update; nothing in /tmp has
# to be executable, so /tmp can stay mounted noexec.
ENV HOME=/tmp \
    PYTHONPATH=/tmp/ytdlp

EXPOSE 8899

# start-period covers the yt-dlp update the entrypoint runs before gunicorn starts.
# The port must match gunicorn's -b in CMD.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8899/health', timeout=4)"

ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
CMD ["gunicorn", "-b", "0.0.0.0:8899", "-w", "1", "--threads", "4", "--timeout", "600", "--access-logfile", "-", "app:app"]
