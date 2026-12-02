ARG BUILD_FROM

# ---------------------------------------------------------------- AI engine
# llama.cpp is built once on your system (a few minutes), optimised for its CPU.
FROM ${BUILD_FROM} AS engine
ARG LLAMA_CPP_TAG=b12921
RUN apk add --no-cache build-base cmake git linux-headers
RUN git clone --depth 1 --branch "${LLAMA_CPP_TAG}" https://github.com/ggml-org/llama.cpp /src \
    && cmake -S /src -B /src/build \
        -DCMAKE_BUILD_TYPE=Release \
        -DBUILD_SHARED_LIBS=OFF \
        -DGGML_NATIVE=ON \
        -DLLAMA_OPENSSL=OFF \
        -DLLAMA_BUILD_TESTS=OFF \
        -DLLAMA_BUILD_EXAMPLES=OFF \
        -DLLAMA_BUILD_SERVER=ON \
    && cmake --build /src/build --target llama-server -j"$(nproc)" \
    && strip /src/build/bin/llama-server

# ---------------------------------------------------------------- app
FROM ${BUILD_FROM}
RUN apk add --no-cache libstdc++ libgomp
COPY --from=engine /src/build/bin/llama-server /usr/local/bin/llama-server
COPY rootfs /
WORKDIR /app
ENV PYTHONUNBUFFERED=1
HEALTHCHECK --interval=60s --timeout=5s --start-period=120s \
  CMD python3 -c "import socket; socket.create_connection(('127.0.0.1', 8080), 3)"
CMD ["python3", "/app/run.py"]
