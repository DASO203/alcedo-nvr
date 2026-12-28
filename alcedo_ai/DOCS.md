# Alcedo AI

The built-in local AI for **Alcedo NVR**: a small vision language model that looks at the pictures of every alarm, decides by your rules ("ignore cats") and describes in one sentence what happened.

**You normally do not install this app yourself.** In the Alcedo NVR web UI open *Settings → Local AI review* and choose **Alcedo AI (built-in)** – Alcedo installs, configures and starts this app and shows the progress.

## What happens

1. **Installation** – the AI engine ([llama.cpp](https://github.com/ggml-org/llama.cpp)) comes prebuilt from the official llama.cpp image (about 300 MB download, amd64 and arm64).
2. **First start** – the model is downloaded from Hugging Face into the app's data folder (with progress in the Alcedo guide).
3. **Afterwards** – everything runs locally. No picture leaves your network.

## Models

Choose the model in Alcedo NVR's AI guide (*Settings → Local AI review → Alcedo AI*). The guide shows this computer's processor cores and memory and marks the model **recommended** for it; `auto` (the default) uses exactly that one.

| Option | Model | Download | RAM in use | Good for |
|---|---|---|---|---|
| `qwen35_08b` | Qwen3.5 0.8B (Q8) | 1.0 GB | ~2 GB | 2 cores or little RAM – fastest |
| `qwen35_2b` | Qwen3.5 2B (Q4) | 2.0 GB | ~3 GB | 4–6 cores – balanced |
| `qwen35_4b` | Qwen3.5 4B (Q4) | 3.4 GB | ~5 GB | 8+ cores, 12 GB RAM |
| `qwen35_9b` | Qwen3.5 9B (Q4) | 6.6 GB | ~8 GB | 8+ cores, 16 GB RAM – most reliable, about twice as slow as 4B |
| `moondream2` | Moondream 2 (2B, f16) | 3.8 GB | ~5 GB | **outdated** – follows the verdict format less reliably; only offered unquantised by its makers, so slower than its size suggests |
| `qwen25vl_3b` | Qwen2.5-VL 3B (Q4) | 2.8 GB | ~4 GB | **outdated** – the model of Alcedo AI 0.3 |

**Recommendation rule**: up to 2 cores or less than 6 GB RAM → Qwen3.5 0.8B; from 8 cores and 14 GB RAM → Qwen3.5 9B; from 8 cores and 12 GB RAM → Qwen3.5 4B; otherwise Qwen3.5 2B.

The outdated models stay available for installations that use them; new installations should pick a Qwen3.5 model.

Switching keeps the models downloaded before, so switching back is instant. **Uninstall** a model you no longer use in the guide (the model in use cannot be removed).

## Technical

- Port 8080, only reachable inside Home Assistant (no port on your network).
- OpenAI-compatible API (`/v1/chat/completions` with pictures), `/health` shows the download progress.
- Models are stored in the app's `/data/models/<model>`.
- Port 8081 (also only inside Home Assistant): `GET /models` (catalog, installed models, cores, RAM, recommendation), `DELETE /models/<model>` (uninstall) – used by Alcedo NVR's guide.
- If the AI engine stops (e.g. not enough memory), `/health` answers with the reason and the engine is started again a little later.
