FROM python:3.13-slim
WORKDIR /srv
COPY pyproject.toml README.md ./
COPY app ./app
COPY demo ./demo
RUN pip install --no-cache-dir . && pip uninstall -y wildflower-portal \
 && useradd --system --uid 10001 portal && mkdir /data && chown portal /data
ENV WF_CONTAINER=1 WF_DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8000
HEALTHCHECK CMD python -c "import os, urllib.request as u; u.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/health', timeout=3)"
# app.serve starts as root to take over /data, then becomes the portal user (10001) for good.
# One process on purpose: the timer that runs autopilot lives inside it.
CMD ["python", "-m", "app.serve"]
