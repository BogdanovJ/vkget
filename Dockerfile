FROM python:3.15-slim

ARG YTDLP_VERSION=2026.12.06
ARG VKGET_GIT_SHA=unknown
ARG VKGET_BUILT_AT=
ENV YTDLP_VERSION=${YTDLP_VERSION}
ENV VKGET_GIT_SHA=${VKGET_GIT_SHA}
ENV VKGET_BUILT_AT=${VKGET_BUILT_AT}

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && curl -fsSL "https://github.com/yt-dlp/yt-dlp/releases/download/${YTDLP_VERSION}/yt-dlp" -o /usr/local/bin/yt-dlp \
 && chmod +x /usr/local/bin/yt-dlp

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

RUN mkdir -p /config /downloads
ENV PYTHONUNBUFFERED=1
EXPOSE 8080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
