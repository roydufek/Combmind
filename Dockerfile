# Combmind (inside: brain) — MCP server. Multi-stage: `test` runs pytest during the CI build (a failing test fails the build); `runtime` ships.
FROM python:3.15-slim-trixie AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src

FROM base AS test
COPY tests ./tests
COPY tools ./tools
RUN pip install --root-user-action=ignore ".[test]" && python -m pytest -q

# v0.16.1: the embedding server ships inside the brain (brain decision 0003). llama.cpp's llama-server, built HERE on the same
# Debian as the runtime (the upstream image is Ubuntu 26.04 — newer libc/libstdc++ than trixie). Pinned to the exact commit the
# old brain-embed container ran (b13209), so vectors don't change. CPU only; every CPU variant of the build's architecture
# (x86: SSE…AVX-512; arm64: armv8…), picked at start.
FROM debian:trixie-slim AS llama
ARG LLAMA_TAG=b13209
ARG LLAMA_COMMIT=a48159cd9903ccaaa585f393ec086a0a921d89b5
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates cmake build-essential \
 && git clone --depth 1 --branch "$LLAMA_TAG" https://github.com/ggml-org/llama.cpp /src \
 && cd /src && test "$(git rev-parse HEAD)" = "$LLAMA_COMMIT" \
 && cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=ON -DGGML_NATIVE=OFF -DGGML_BACKEND_DL=ON \
          -DGGML_CPU_ALL_VARIANTS=ON -DLLAMA_CURL=OFF -DLLAMA_OPENSSL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
 && cmake --build build --target llama-server ggml -j"$(nproc)" \
 && mkdir /out && cp build/bin/llama-server /out/ && cp -P build/bin/*.so* /out/ \
 && case "$(uname -m)" in x86_64) ls /out/libggml-cpu-haswell.so /out/libggml-cpu-x64.so ;; *) ls /out/libggml-cpu-*.so ;; esac >/dev/null

FROM base AS runtime
# Debian security updates (the base image lags them), install the app, then DROP pip: the runtime never needs it and its
# vendored libs (msgpack, urllib3, …) were the image's only fixable Python CVEs (CI run 1, 2026-12-08).
COPY --from=llama /out/ /opt/llama/
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/* \
 && LD_LIBRARY_PATH=/opt/llama /opt/llama/llama-server --version \
 && pip install --root-user-action=ignore . && rm -rf /app/src \
 && python -m pip uninstall -y --root-user-action=ignore pip \
 && useradd --system --uid 10001 --home-dir /data --no-create-home brain && mkdir -p /data && chown brain:brain /data
USER brain
ENV BRAIN_DATA=/data BRAIN_PORT=8790
EXPOSE 8790
# The app's own unauthenticated health route; python is in the image (no curl/wget needed).
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8790/healthz', timeout=4).status == 200 else 1)"]
CMD ["brain-server"]
