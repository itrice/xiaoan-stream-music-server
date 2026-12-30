FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SOURCE_MUSIC_DIR=/srv/extend/Music \
    MUSIC_DIR=/mnt/extend/Music \
    DATA_DIR=/mnt/extend/music-server/data \
    HOST=0.0.0.0 \
    PORT=8765

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p /mnt/extend/music-server/data && chown -R 1000:1000 /app /mnt/extend

USER 1000:1000
EXPOSE 8765
CMD ["python", "server.py"]
