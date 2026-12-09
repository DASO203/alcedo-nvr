# Changelog

## 0.3.0 - 2026-12-09

- **Recordings come first**: the AI engine runs at a lower priority and, with *threads* on 0 (automatic), uses all processor cores but one. On smaller machines alarm recordings no longer lose frames while the AI works, and the AI no longer competes with them.
- With 2 cores one is kept free as well (the AI gets one core); the log warns that such a machine is too slow for AI reviews.
- The log names the processor at start (helps to judge how long a review takes).

## 0.2.0 - 2026-12-03

- **No more building on your system**: the AI engine (llama.cpp server) now comes prebuilt from the official llama.cpp image for amd64 and arm64. Installing takes about as long as downloading ~300 MB instead of compiling for a long time - which could also fail on systems with little memory.
- **Errors are reported**: if the AI engine stops (e.g. not enough memory), Alcedo AI keeps answering on port 8080 with the reason - Alcedo shows it in its AI guide - and starts the engine again a little later. The log shows the free memory at start.

## 0.1.0 - 2026-12-02

- First release: built-in local AI for Alcedo NVR. llama.cpp server with a small vision model (Qwen2.5-VL 3B; a smaller model was tested and left out because its answers were unusable), downloaded on the first start with progress on `/health`. Installed and started from the Alcedo AI guide.
