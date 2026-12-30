# --- web UI (React + shadcn/ui) ---
FROM node:22-alpine AS web
WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build   # writes ../static

# --- the Navidrome plugin (plugin/build.sh does the same outside of Docker) ---
FROM golang:1.25 AS plugin
ARG ND_VERSION=v0.64.2
WORKDIR /src
COPY plugin/ ./
RUN rm -rf .pdk && git clone -q --depth 1 --branch "$ND_VERSION" https://github.com/navidrome/navidrome.git /nd \
    && mkdir .pdk && cp -r /nd/plugins/pdk/go .pdk/go && go mod tidy \
    && GOOS=wasip1 GOARCH=wasm go build -buildmode=c-shared -o plugin.wasm .

# --- API ---
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY --from=web /src/static ./static
COPY --from=plugin /src/plugin.wasm /src/manifest.json ./plugin/
RUN cd plugin && python -m zipfile -c musichub.ndp manifest.json plugin.wasm && rm manifest.json plugin.wasm
RUN useradd -u 1000 -m hub
USER 1000:1000
EXPOSE 8095
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8095/api/health',timeout=4)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8095", "--proxy-headers", "--forwarded-allow-ips", "*"]
