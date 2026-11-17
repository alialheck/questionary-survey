# Evaluation project: FastAPI backend + the static frontend it serves from
# the project root (see FRONTEND_DIR in backend/app/main.py). Built and run
# on Northflank - see DEPLOYMENT.md.
#
#   docker build -t evaluation-app .
#   docker run -p 8000:8000 --env-file backend/.env evaluation-app
#
# Secrets (MONGODB_URI, OPENROUTER_API_KEY, ADMIN_PASSWORD, KOBO_TOKEN) are
# passed at run time and never baked into the image - backend/.env is
# excluded by .dockerignore.
FROM python:3.12-slim

# The image is for the cloud: production rules (docker-compose.yml switches
# them off for local use) and Gemma 4 on OpenRouter, free models only.
# MALLOC_ARENA_MAX=2 stops each worker thread from growing its own memory
# arena - a real saving on a 512 MB container.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MALLOC_ARENA_MAX=2 \
    APP_ENV=production \
    AI_PROVIDER=openrouter \
    PORT=8000

WORKDIR /app

COPY backend/requirements.txt backend/requirements.txt
RUN pip install -r backend/requirements.txt

# Only what the app needs: the frontend pages/assets and the backend, with
# the bundled workbooks (local accounts and saved scores are left out by
# .dockerignore - in the cloud they live in MongoDB).
COPY *.html ./
COPY css ./css
COPY js ./js
COPY img ./img
COPY backend/app ./backend/app
COPY backend/scripts ./backend/scripts
COPY backend/data ./backend/data

RUN useradd --create-home appuser && chown -R appuser /app/backend/data
USER appuser

WORKDIR /app/backend
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '8000'), timeout=4)"

# One process (the AI request counts are kept in memory). --proxy-headers:
# Northflank ends HTTPS at its proxy, which says so in X-Forwarded-Proto -
# needed for the HTTPS-only sign-in cookie. Only the proxy can reach the
# container, so its forwarded headers are trusted.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --workers 1 --proxy-headers --forwarded-allow-ips '*' --timeout-keep-alive 30"]
