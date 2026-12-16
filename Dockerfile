ARG BASE_IMAGE=python:3.12-slim-bookworm
FROM ${BASE_IMAGE}

ARG INSTALL_BROWSER=false
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    RIDGELINE_DATA_DIR=/var/lib/ridgeline-dispatch \
    RIDGELINE_BIND_HOST=0.0.0.0 \
    RIDGELINE_BIND_PORT=8080 \
    TZ=America/Chicago

RUN groupadd --system ridgeline && useradd --system --gid ridgeline --home /var/lib/ridgeline-dispatch --shell /usr/sbin/nologin ridgeline

WORKDIR /app
COPY pyproject.toml README.md ./
COPY ridgeline_dispatch ./ridgeline_dispatch
RUN pip install --upgrade pip && pip install . \
 && if [ "$INSTALL_BROWSER" = "true" ]; then \
      pip install "playwright>=1.44" && python -m playwright install --with-deps chromium && chmod -R a+rX /opt/playwright; \
    fi

RUN mkdir -p /var/lib/ridgeline-dispatch && chown ridgeline:ridgeline /var/lib/ridgeline-dispatch && chmod 700 /var/lib/ridgeline-dispatch
USER ridgeline
VOLUME ["/var/lib/ridgeline-dispatch"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status == 200 else 1)"

STOPSIGNAL SIGTERM
CMD ["ridgeline-dispatch", "serve"]
