# The AI engine (llama.cpp's server) comes prebuilt for amd64 and arm64 from the
# official llama.cpp image - nothing is compiled on your system, installing takes
# about as long as downloading ~300 MB. (Named here and not in build.yaml: the
# Supervisor does not accept the "." in "llama.cpp" there.)
FROM ghcr.io/ggml-org/llama.cpp:server-b12921
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY rootfs /
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PATH=/app:$PATH
HEALTHCHECK --interval=60s --timeout=5s --start-period=120s \
  CMD python3 -c "import socket; socket.create_connection(('127.0.0.1', 8080), 3)"
ENTRYPOINT ["python3", "/app/run.py"]
CMD []
