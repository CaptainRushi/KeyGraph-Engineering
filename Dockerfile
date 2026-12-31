FROM python:3.12-slim-bookworm

LABEL org.opencontainers.image.source="https://github.com/CaptainRushi/KeyGraph-Engineering"
LABEL org.opencontainers.image.description="KeyGraph Engineering repository memory and verification CLI"
LABEL org.opencontainers.image.licenses="MIT"

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY .kge/kge/*.py ./.kge/kge/
RUN python -m pip install --no-cache-dir . \
    && python -c 'import sqlite3; sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE fts USING fts5(content, tokenize=trigram)")'

WORKDIR /work
ENV PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
ENTRYPOINT ["kge"]
CMD ["--help"]
