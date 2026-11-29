FROM python:3.12-slim

# tzdata: CHECK_WINDOW is local time, so the container needs real time zones
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY meshauth ./meshauth

ENV PYTHONUNBUFFERED=1 \
    ADMINS_CSV=/data/admins.csv \
    PATH_CACHE=/data/path_cache.json
VOLUME /data

ENTRYPOINT ["python", "-m", "meshauth"]
CMD ["run"]
