FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    MOMENTRAID_HOST=0.0.0.0 \
    MOMENTRAID_DATA_DIR=/data

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home momentraid \
    && install -d -o momentraid -g momentraid /data

WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY *.py index.html ./

USER momentraid
VOLUME ["/data"]
EXPOSE 8000
CMD ["python", "app.py"]
