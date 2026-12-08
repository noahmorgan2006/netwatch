# netwatch hub - BatchForge Coding Solutions
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY netwatch.py server.py analyze.py compare.py ./
ENV DATA_DIR=/data PORT=8088 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8088
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8088/healthz', timeout=3)"
CMD ["python", "server.py"]
