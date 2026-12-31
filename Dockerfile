FROM python:3.12-slim

LABEL org.opencontainers.image.title="KeyGraph Engineering (KGE)" \
      org.opencontainers.image.description="Persistent Session Memory and Context Packing for AI Coding Agents" \
      org.opencontainers.image.version="2.3.0" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/kge

COPY pyproject.toml README.md ./
COPY .kge/requirements.txt ./.kge/requirements.txt
COPY .kge/kge ./.kge/kge

RUN pip install --no-cache-dir -r .kge/requirements.txt \
    && pip install --no-cache-dir --no-deps .

RUN groupadd -r kge \
    && useradd -r -g kge -d /home/kge -m kge \
    && mkdir -p /workspace \
    && chown -R kge:kge /opt/kge /workspace

USER kge
WORKDIR /workspace

ENTRYPOINT ["kge"]
CMD ["--help"]
