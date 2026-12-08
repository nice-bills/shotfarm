# Running the farm on Nosana

ShotFarm only needs a list of ComfyUI endpoints. On Nosana, each endpoint is a deployment of the official **MiniMax H3** template.

## Deploy

The scripted way (recommended): `nosana/farm.py` creates and, more importantly,
stops deployments for you.

```bash
export NOSANA_API_KEY=nos_...          # Account -> API Keys; deployments:read + deployments:write

python3 nosana/farm.py up --count 4 --market nvidia-5090 --timeout-min 60
python3 nosana/farm.py status
python3 nosana/farm.py down            # stops everything it created, waits for STOPPED
```

- `up` uses strategy **Simple**, replicas 1, a timeout, `autostart`, and waits
  until the deployment reports a healthy endpoint before writing the URLs into
  `farm.yaml`. It prints the deployment ids (keep them: they are proof of work
  for the blog post) and the worst-case cost, and refuses a run above `--max-usd`.
  The guard fails closed: with no live price it uses the built-in table, and it
  refuses an unpriced market unless you pass `--no-cost-guard`.
- `up` and `down` merge into `farm.yaml`: only `endpoints` (and the recorded
  `deployments`) change, so `templates`, `model`, `usd_per_gpu_hour`,
  `cold_start_seconds` and `max_usd` survive and `render` keeps working.
- If `up` fails, is interrupted (Ctrl-C) or leaves a deployment pending at the
  deadline, it stops what this run created and says whether every stop was
  accepted. Failed stops are retried and reported, never hidden.
- `down` stops the union of the ids in `nosana/.deployments.json` and any
  deployment named `shotfarm-...`, so a crashed `up` cannot leak a GPU. Running
  it twice is safe.
- `--dry-run` prints the exact request bodies and calls nothing.
- The API key is read from `NOSANA_API_KEY` only; it is never printed or written
  to disk. `nosana/.deployments.json` and `farm.yaml` are gitignored.

Endpoint shapes, auth and the source links behind all of this:
[`API_NOTES.md`](./API_NOTES.md). The H3 container itself is
[`h3-i2v-job.json`](./h3-i2v-job.json), copied from the `minimax-h3-i2v-32gb`
template.

By hand, in the dashboard:

1. Open the template: <https://deploy.nosana.com/deployments/create/?template=minimax-h3-i2v-32gb>
2. GPU: **RTX 5090** (recommended by Nosana for H3) or RTX PRO 6000.
3. Strategy: **Simple**, replicas = 1 per deployment, and a timeout that fits the experiment (e.g. 1–2 h). The default "Infinite" strategy restarts forever and burns credits.
4. Repeat for as many GPUs as the experiment needs (1, 2, 4, 8).
5. Copy each deployment's **Service URL** into `farm.yaml`.
6. `python -m shotfarm check --farm farm.yaml` and wait until all nodes are UP with no missing nodes. Cold start is ~4 minutes; 44–55 GB of weights must reach each node first.

Use the Image to Video variant for every node. It has the FL2VA weights only, with no Ref2VA weights and no image model. See `workflows/README.md`.

You can also do this from an AI assistant with the [Nosana MCP server](https://learn.nosana.com/mcp/intro) ("deploy 4 MiniMax H3 instances on RTX 5090 with a 2 hour timeout", "stop all my deployments"). It runs on your credit balance, so review each call that changes a deployment:

```bash
claude mcp add --transport http nosana https://api.nosana.com/mcp
```

The REST API does the same with an API key: `POST https://api.nosana.com/deployments/{id}/stop`
(that is exactly what `farm.py down` loops over).

## Budget

Nosana's published figure is ~2 minutes per 5-second H3 clip on an RTX 5090. The hackathon guide quotes $0.48/GPU-hour, so about $0.016 per clip; Nosana has also advertised from $0.40, so check the market when deploying. The $70 credit buys about 145 GPU-hours. A 60-second film is 12 five-second segments:

| Run | GPU-hours (incl. ~4 min cold start per node) | Approx. cost |
|---|---|---|
| sequential, 1 GPU | ~0.5 | ~$0.24 |
| parallel, 8 GPUs | ~8 × 0.15 | ~$0.58 |

The full experiment matrix (3 strategies × 4 GPU counts × 2 film lengths, with repeats) fits comfortably inside the $70 hackathon credit. **Stop deployments as soon as a run finishes.**

## Supply note

Nosana reported in September 2026 that RTX 4090/5090 demand exceeds supply. If 8 × 5090 are not available at once, the scheduler works with whatever mix of nodes is up; the report records which nodes did what.
