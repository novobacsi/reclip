#!/bin/sh
# The downloads and data folders must be writable by the user the container
# runs as (default uid 1000; see `user:` in docker-compose.yml).
for dir in /app/downloads "${RECLIP_DATA_DIR:-/app/data}"; do
    mkdir -p "$dir" 2>/dev/null
    if [ ! -w "$dir" ] || [ ! -x "$dir" ]; then
        echo "ReClip: $dir is not writable by uid $(id -u). Mount a folder owned by this user" \
             "(e.g. chown $(id -u):$(id -g) on the host), or run with the folder owner's uid." >&2
        exit 1
    fi
done

# Keep yt-dlp fresh on container start — sites (Instagram, Facebook, etc.) break
# its extractors frequently, and the usual fix is simply updating yt-dlp.
# Installs the module into /tmp/ytdlp (first on PYTHONPATH, see the Dockerfile);
# /tmp is a tmpfs, so this downloads yt-dlp on every start. Skip with RECLIP_NO_UPDATE=1.
if [ -z "$RECLIP_NO_UPDATE" ]; then
    echo "Updating yt-dlp..."
    pip install --no-cache-dir --disable-pip-version-check -q -U --target /tmp/ytdlp yt-dlp || \
        echo "  (couldn't update yt-dlp — continuing with the installed version)"
fi

exec "$@"
