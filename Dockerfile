# Live-demo image: FastAPI wrapper + headless Chromium. Works on Render.com and Hugging Face Spaces (Docker SDK).
FROM mcr.microsoft.com/playwright/python:v1.44.0-jammy

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=7860 \
    WEB_RUNS_DIR=/tmp/web_runs

WORKDIR /app

# Dependencies first so this layer is cached until requirements.txt changes.
# playwright==1.44.0 in requirements.txt matches the base image, so the bundled browsers are reused.
COPY requirements.txt ./
RUN pip install -r requirements.txt fastapi==0.111.0 uvicorn==0.30.1

COPY src/ ./src/
COPY templates/ ./templates/
COPY static/ ./static/

# The base image ships an unprivileged user (pwuser, uid 1000, which is also what Hugging Face Spaces expects).
RUN mkdir -p "${WEB_RUNS_DIR}" \
    && chown -R pwuser:pwuser /app "${WEB_RUNS_DIR}" \
    && chmod 700 "${WEB_RUNS_DIR}"
USER pwuser

# Render and Spaces set PORT at run time; 7860 is the default for Spaces and for local runs.
EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '7860'), timeout=3)"

# One worker on purpose: the per-IP rate limiter lives in memory. --no-proxy-headers because the app reads
# X-Forwarded-For itself (see TRUSTED_PROXY_HOPS in src/web_ui.py).
CMD ["sh", "-c", "exec uvicorn src.web_ui:app --host 0.0.0.0 --port ${PORT:-7860} --workers 1 --no-proxy-headers --no-server-header"]
