# Changelog

## 0.5.0 - 2026-12-28

- **New model Qwen3.5 9B** (6.6 GB download, about 8 GB RAM): the most reliable judgement. It is about twice as slow as Qwen3.5 4B on a CPU. `auto` recommends it from 8 cores and 14 GB RAM - computers that used Qwen3.5 4B with `auto` download it at the next start; pick `qwen35_4b` to stay with the faster model.
- **Moondream 2 and Qwen2.5-VL 3B are marked outdated**: Qwen3.5 2B and 4B are faster and more reliable at the same size. They stay available for installations that use them.

## 0.4.0 - 2026-12-16

- **A choice of models**: Qwen3.5 0.8B, Moondream 2, Qwen3.5 2B, Qwen2.5-VL 3B and Qwen3.5 4B. The new default `auto` takes the model **recommended for this computer** (cores and memory): Qwen3.5 0.8B up to 2 cores or under 6 GB RAM, Qwen3.5 4B from 8 cores and 12 GB, Qwen3.5 2B otherwise. Alcedo NVR's AI guide shows the choice and the recommendation.
- **Uninstall models**: switching no longer deletes the previous model (switching back needs no download); models are removed in the guide instead. The Qwen2.5-VL 3B of earlier versions is kept and moved into its own folder - no new download.
- Qwen3.5 models answer directly (no "thinking" first - faster, and the answer fits the verdict).
- Model management for Alcedo NVR on port 8081 (inside Home Assistant only).

## 0.3.0 - 2026-12-09

- **Recordings come first**: the AI engine runs at a lower priority and, with *threads* on 0 (automatic), uses all processor cores but one. On smaller machines alarm recordings no longer lose frames while the AI works, and the AI no longer competes with them.
- With 2 cores one is kept free as well (the AI gets one core); the log warns that such a machine is too slow for AI reviews.
- The log names the processor at start (helps to judge how long a review takes).

## 0.2.0 - 2026-12-03

- **No more building on your system**: the AI engine (llama.cpp server) now comes prebuilt from the official llama.cpp image for amd64 and arm64. Installing takes about as long as downloading ~300 MB instead of compiling for a long time - which could also fail on systems with little memory.
- **Errors are reported**: if the AI engine stops (e.g. not enough memory), Alcedo AI keeps answering on port 8080 with the reason - Alcedo shows it in its AI guide - and starts the engine again a little later. The log shows the free memory at start.

## 0.1.0 - 2026-12-02

- First release: built-in local AI for Alcedo NVR. llama.cpp server with a small vision model (Qwen2.5-VL 3B; a smaller model was tested and left out because its answers were unusable), downloaded on the first start with progress on `/health`. Installed and started from the Alcedo AI guide.
