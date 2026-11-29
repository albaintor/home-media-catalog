FROM python:3.12-slim-trixie
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
WORKDIR /app
# Keep stable OS dependencies independent of Python requirements and app code.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ffmpeg libnfs14 tzdata \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --gid 1000 library \
    && useradd --uid 1000 --gid 1000 --no-create-home library \
    && mkdir /data && chown library:library /data
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY home_media_catalog ./home_media_catalog
# NAS checkouts may have mode 0600/0700, and Compose may select a different UID.
# Keep the application root-owned and readable by every runtime UID.
RUN chmod 755 /app \
    && find /app/home_media_catalog -type d -exec chmod 755 {} + \
    && find /app/home_media_catalog -type f -exec chmod 644 {} +
USER library
EXPOSE 8000 8443
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"
CMD ["python", "-m", "home_media_catalog.tls"]
