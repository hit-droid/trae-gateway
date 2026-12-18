FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY traegw ./traegw
RUN pip install .

EXPOSE 8790

# Configure by mounting a TOML config:
#   docker run -p 8790:8790 -v $PWD/gateway.toml:/config/gateway.toml trae-gateway serve --config /config/gateway.toml
# or purely with environment variables:
#   docker run -p 8790:8790 -e TRAEGW_TOKEN=... -e TRAEGW_API_KEYS=sk-... trae-gateway
ENTRYPOINT ["traegw"]
CMD ["serve", "--host", "0.0.0.0"]
