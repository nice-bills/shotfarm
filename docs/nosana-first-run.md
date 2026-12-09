# First real Nosana runs (9 Dec 2026)

## Run 1: no GPU, $0
- `farm.py up --count 1 --timeout-min 30`. Deployment `AQ4J5V1y55DLw34ThgddXZpYhA3ugeA4TT9NvzTVeh1i`.
- Nosana never started a job: credit-paid jobs need a timeout of at least 3000 s. The deployment sat RUNNING with `online: false`, logging `JOB_LIST_ERROR` events. Stopped at our 20 min wait.
- Fixed: `farm.py up` refuses timeouts under 50 min and gives up after two `*_ERROR` events.

## Run 2: one RTX 5090, about 8 minutes, about $0.07
- `farm.py up --count 1 --timeout-min 60 --max-usd 0.55`. Deployment `Df76BcbFsmZtoMi14eNxSsVM7yX5BKRq5ADH9AHqbtmv`.
- Nosana reported the endpoint `online` after about 1 minute, but the proxy answered 503 ("Service Initializing") while the models downloaded. ComfyUI answered `/system_stats` after about 7 minutes.
- Fixed: `shotfarm check --wait-min N` keeps retrying a starting node; `--save DIR` keeps its `/object_info`.
- Stopped with `farm.py down` right after the check.

## What the node has
- Image `nosana/comfyui:2.0.11` runs ComfyUI 0.33.3. 856 node types. 32 GB RAM.
- H3 nodes: `EmptyMiniMaxH3LatentAV`, `MiniMaxH3ImageToVideo`, `MiniMaxH3ReferenceToVideo`, `MiniMaxH3SigmaShift`, plus Music3 nodes.
- **`MiniMaxH3AddGuide` is missing.** It was added in ComfyUI PR #15439 (merged 13 Aug 2026), first released in ComfyUI v0.34.0 (25 Aug). 2.0.11 (24 Aug) is the newest `nosana/comfyui` tag on Docker Hub.

## What this means
The final pass of draft-then-parallel needs `MiniMaxH3AddGuide` (guide clip at the head, pinned frame at the tail). Ways forward:
1. Our own image: `FROM nosana/comfyui:2.0.11`, upgrade ComfyUI to a pinned release >= v0.34.0, publish it (GHCR or Docker Hub, public), and point the job definition at it. Most reliable; publishing is the user's call.
2. Ask Nosana (Discord) for a newer `nosana/comfyui` image. Free, but we don't control when.
3. Fallback with today's image: first+last-frame finals through `MiniMaxH3ImageToVideo`. This is the plain pinned-ends method that stalls motion at joins, so it is the baseline to beat, not our method.
