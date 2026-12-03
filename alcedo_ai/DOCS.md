# Alcedo AI

The built-in local AI for **Alcedo NVR**: a small vision language model that looks at the pictures of every alarm, decides by your rules ("ignore cats") and describes in one sentence what happened.

**You normally do not install this app yourself.** In the Alcedo NVR web UI open *Settings → Local AI review* and choose **Alcedo AI (built-in)** – Alcedo installs, configures and starts this app and shows the progress.

## What happens

1. **Installation** – the AI engine ([llama.cpp](https://github.com/ggml-org/llama.cpp)) comes prebuilt from the official llama.cpp image (about 300 MB download, amd64 and arm64).
2. **First start** – the model is downloaded from Hugging Face into the app's data folder (with progress in the Alcedo guide).
3. **Afterwards** – everything runs locally. No picture leaves your network.

## Models

| Option | Model | Download | RAM |
|---|---|---|---|
| `standard` | Qwen2.5-VL 3B (Q4) | 2.8 GB | from 8 GB |

Smaller models (e.g. SmolVLM 500M) were tested and left out: they copy the answer template instead of looking at the picture.

On an Intel N100 class mini PC a review takes roughly 10–60 seconds on the CPU (estimate – depends on model and pictures). The alarm itself is raised immediately; the AI verdict follows.

## Technical

- Port 8080, only reachable inside Home Assistant (no port on your network).
- OpenAI-compatible API (`/v1/chat/completions` with pictures), `/health` shows the download progress.
- Models are stored in the app's `/data/models`; switching the model removes the old one.
- If the AI engine stops (e.g. not enough memory), `/health` answers with the reason and the engine is started again a little later.
