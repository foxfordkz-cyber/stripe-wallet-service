# Test runner image for scripts/demo.sh: Python 3.12, the project's runtime + dev dependencies,
# and only the files the test suite needs (no .env, no host virtualenv).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/srv

WORKDIR /srv

COPY pyproject.toml .
RUN python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; print('\n'.join(p['dependencies'] + p['optional-dependencies']['dev']))" > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY alembic.ini ./
COPY migrations migrations
COPY app app
COPY stripe_mock stripe_mock
COPY tests tests
COPY scripts/demo/run_in_container.sh /usr/local/bin/run-demo

RUN useradd --system --uid 10001 app
USER app

ENTRYPOINT ["sh", "/usr/local/bin/run-demo"]
