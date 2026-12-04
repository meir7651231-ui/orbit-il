# Production image (package 8). One container = one web process = the scheduler too.
#   docker build -t building-mgmt .
#   docker run --rm -p 8000:8000 -e APP_ENV=development building-mgmt     # local demo: mock providers, SQLite in the container
# The image is PRODUCTION by default: started without its settings it refuses to run and says what is
# missing, instead of serving a development server (mock routes, API explorer) on a public address.
# Real deployments set the environment of render.yaml (PostgreSQL, PROVIDER_MODE=live, secrets).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    APP_ENV=production \
    VAR_DIR=/var/data/var \
    FILES_DIR=/var/data/files \
    DATABASE_URL=sqlite:////var/data/var/app.db \
    PORT=8000

# Pango: WeasyPrint (PDF, Hebrew RTL). HarfBuzz-subset: fast font subsetting in every PDF.
# postgresql-client: pg_dump / pg_restore for scripts/backup.sh and scripts/restore_check.sh.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
        postgresql-client openssl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv/app
COPY pyproject.toml alembic.ini ./
COPY app ./app
# Editable install: the application finds its own files (migrations, 01-legal, the landing page)
# relative to the source tree at /srv/app.
RUN pip install -e ".[prod]"

# Files that live outside the `app` package and are read at run time:
COPY 01-legal ./01-legal
# the public landing page, served at /landing/ (docs/wp7-handoff.md: without it /landing/ answers 404)
COPY 07-sales/landing ./07-sales/landing
COPY scripts ./scripts

RUN useradd --system --create-home --uid 10001 app \
 && mkdir -p /var/data/var /var/data/files \
 && chown -R app:app /var/data /srv/app
USER app
VOLUME ["/var/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import os,urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT','8000'), timeout=4).status == 200 else 1)"

CMD ["sh", "scripts/start.sh"]
