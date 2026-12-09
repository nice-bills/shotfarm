# Nosana API notes (deploy, health, stop)

Research for `nosana/farm.py`, done on **2026-12-07**. Everything below is either
quoted from a live document/OpenAPI file or marked **unconfirmed**. Nothing here
was run against a real account: there are no credits or API key in this repo yet,
so every statement about behaviour is documentation, not experience.

## Sources

| What | Link |
|---|---|
| Deployments concept, statuses | <https://learn.nosana.com/deployments/intro.html> |
| Deployment options (name/market/timeout/replicas/strategy) | <https://learn.nosana.com/deployments/options.html> |
| Strategies (`SIMPLE` vs `INFINITE`) | <https://learn.nosana.com/deployments/strategies.html> |
| Create a deployment | <https://learn.nosana.com/api/create-deployments.html> |
| List / get / start / stop / archive | <https://learn.nosana.com/api/manage-deployments.html> |
| API intro (base URL, auth, service map) | <https://learn.nosana.com/api/intro.html> |
| API reference overview (service base URLs) | <https://learn.nosana.com/api/reference.html> |
| API key + permissions | <https://learn.nosana.com/api/get-api-key.html> · <https://learn.nosana.com/api/scopes.html> |
| Job definition schema | <https://learn.nosana.com/deployments/jobs/job-definition/schema.html> |
| Interactive Swagger | <https://api.nosana.com/api/docs> |
| Endpoint → method map for all four services | <https://github.com/nosana-ci/nosana-kit/blob/main/packages/api/API_ENDPOINTS.md> |
| SDK source (auth headers, proxy behaviour) | npm `@nosana/api` 2.26.0, `dist/client/createClient.js`, `dist/client/deployment-manager/index.js` |
| MCP server | <https://learn.nosana.com/mcp/intro.html> |
| Official H3 template job definition | `GET https://api.nosana.com/templates/minimax-h3-i2v-32gb` (public, no auth) |

Live OpenAPI documents used for the request/response shapes:

- Deployment manager: `https://deployment-manager.k8s.prd.nos.ci/documentation/json`
- Host manager (markets): `https://host-manager.k8s.prd.nosana.com/swagger/json`
- Client manager (auth, credits, templates): `https://client-manager.k8s.prd.nosana.com/swagger/json`

## Authentication

- One proxy for everything: **`https://api.nosana.com`** ("All four services are
  also reachable through a single proxy at `https://api.nosana.com`" — API
  reference overview).
- Header: `Authorization: Bearer nos_xxx...`, from an API key made at
  <https://deploy.nosana.com> → Account → API Keys. Key creation asks for
  permissions; this tool needs `deployments:read` and `deployments:write`.
- The deployment manager's own OpenAPI lists `x-user-id` + a signed
  `authorization` header + an optional `x-nosana-api` key. **A plain API key does
  not send those.** From the SDK source (`@nosana/api`):

  > API keys can be revoked and regenerated, so the deployment manager never sees
  > them. The client manager proxies every `/deployments/*` route and swaps the
  > key for the user's non-rotatable system key. Wallet auth talks to the
  > deployment manager directly.

  So with an API key the SDK calls `client-manager.k8s.prd.nosana.com/deployments/*`,
  which is the same proxy `api.nosana.com` fronts (`x-proxied-by: client-manager`
  is visible in its responses). `farm.py` therefore only ever sends
  `Authorization: Bearer $NOSANA_API_KEY` to `https://api.nosana.com`.
  **Unconfirmed:** that a *fresh* key is accepted on the proxy path on the first
  try; we have no key, so this was not called. If it 401s, the fallback is the
  official SDK (`@nosana/kit`) rather than hand-written headers.

Never print the key. `farm.py` reads it from `NOSANA_API_KEY` only, and prints
only the method + URL, never headers.

## Creating a deployment (the shape that matters)

`POST /deployments/create` on `https://api.nosana.com`, JSON body
(`DeploymentCreateBody`):

```json
{
  "name": "shotfarm-20261207t2115-1",
  "market": "6Xt8hgVLLL2PSHC9NtJP8E8oTdA5ZJc95hZEnHcdqKqb",
  "replicas": 1,
  "timeout": 60,
  "strategy": "SIMPLE",
  "autostart": true,
  "job_definition": { "version": "0.1", "type": "container", "ops": [ ... ] }
}
```

- `name`, `replicas`, `timeout`, `job_definition` are required; one of
  `strategy` / `schedule` is required by the `anyOf`.
- `timeout` is **in minutes, minimum 1**. For `INFINITE` the same field must be
  ≥ 60 and `rotation_time` is required — another reason not to touch `INFINITE`.
- `replicas` 1–100. `autostart: true` skips the separate `POST /start`.
- `vault` / `new_vault` are optional; omitting both uses the owner's shared
  (oldest) vault, which is what the dashboard does.
- `idempotency_key` exists (1–128 chars, `[a-zA-Z0-9:/_.-]`, owner-scoped,
  duplicate → 409). **Not used** by `farm.py`: it protects against double-create
  of the *same* key, but a crashed run's already-created deployment still has to
  be found and stopped, so we rely on the name prefix + state file instead.
- Response: a `Deployment` object (see below).

### Why `SIMPLE`

`SIMPLE` "runs the specified number of job replicas once; considers the
deployment STOPPED when all replicas have stopped either because timeout was
reached or the job containers terminated". `INFINITE` keeps refilling replicas
forever, and `SIMPLE-EXTEND` extends until funds run out. Both burn credits
unattended; `SIMPLE` plus a timeout is the only shape we want.

## Deployment object (what `status` reads)

```json
{
  "id": "<43-44 char base58>",
  "name": "...",
  "vault": "...", "owner": "...", "market": "...",
  "status": "DRAFT | STARTING | RUNNING | STOPPING | STOPPED | INSUFFICIENT_FUNDS | ARCHIVED | ERROR",
  "replicas": 1, "timeout": 60, "strategy": "SIMPLE",
  "endpoints": [{ "opId": "...", "port": 8188, "url": "https://...", "online": true }],
  "active_jobs": 1, "created_at": "...", "updated_at": "..."
}
```

`endpoints[].online` is documented as "whether the deployment currently answers
here… per opId: a node opens one load-balanced proxy per op". That is the
health signal `farm.py up` waits for: `status == RUNNING` **and** an endpoint
with `online: true` and a non-empty `url`. That should be at least as strict as
probing ComfyUI's `/system_stats` ourselves, and it costs no extra traffic from
our side (we still run `python -m shotfarm check` afterwards, which does probe).

**Unconfirmed:** whether `online` flips before ComfyUI's own server is ready.
The `expose` field accepts `health_checks` (`http`, path, method,
`expected_status`, `continuous`), which would gate the tunnel on
`GET /system_stats` — the exact thing we want — but no template uses it and we
have not validated it, so the job definition here keeps the template's plain
`"expose": 8188`.

## Managing deployments

| Action | HTTP | Path |
|---|---|---|
| List (paginated) | GET | `/deployments?limit=10\|20\|50\|100&cursor=...&search=...&name=...&status=...` |
| Get one | GET | `/deployments/{deployment}` |
| Start a DRAFT/STOPPED one | POST | `/deployments/{deployment}/start` |
| **Stop** | POST | `/deployments/{deployment}/stop` → `{"status":"STOPPING","updated_at":"..."}` |
| Archive (permanent) | POST | `/deployments/{deployment}/archive` → `"ARCHIVED"` |
| Delete (permanent) | DELETE | `/deployments/{deployment}` |
| Events (why did it fail) | GET | `/deployments/{deployment}/events` |
| Jobs of a deployment | GET | `/deployments/{deployment}/jobs` |
| Validate a job definition, no create | POST | `/deployments/validate` → `{"valid": bool, "errors": [...]}` |

Notes:

- `/deployments` returns an **array** in the OpenAPI schema (`Deployments`), but
  the SDK types its result as `{ deployments }`. `farm.py` accepts either.
- Stopping is asynchronous: the response is `STOPPING`, and the deployment
  becomes `STOPPED` later. `down` polls until every target is `STOPPED` or
  `ARCHIVED` (or `--wait-seconds` runs out) before it reports success.
- Stop on an already-`STOPPED` deployment is harmless in practice but `farm.py`
  skips terminal ones and treats `404` as "already gone", so `down` is
  idempotent.
- Jobs paid by credits can also be stopped per job (`POST /jobs/{address}/stop`).
  Not used: stopping the deployment is the durable fix, because `SIMPLE` would
  otherwise leave a deployment that a later `start` could resurrect.

## GPU markets

`GET /markets/` (public, no auth) returns, per market: `address`, `slug`, `name`,
`type` (`PREMIUM` | `COMMUNITY`), `usd_reward_per_hour`, `nos_reward_per_second`,
`nodes`. Values read on 2026-12-07:

| Slug | Address | Type | USD/h |
|---|---|---|---|
| `nvidia-5090` | `6Xt8hgVLLL2PSHC9NtJP8E8oTdA5ZJc95hZEnHcdqKqb` | PREMIUM | 0.4545 |
| `nvidia-5090-community` | `8pr3btRVcbqqGxaZspd18QWm41eByTjZR1cB58nVWiNg` | COMMUNITY | 0.4545 |
| `nvidia-pro6000` | `Ekro9NTNqLbnMkN7x7y2rY9AeTkazcHj2PPaTxT1Cogz` | PREMIUM | 2.0391 |
| `nvidia-pro6000-community` | `3tB46gYRURjyhmdQkTBqjhfT7rR2h6qFCPC2jtHwuorA` | COMMUNITY | 0.6 |
| `nvidia-pro6000-we` | `37VPcEfrA34vLRygFQd7bWiosBwv3a5jPv4hcXdumytC` | PREMIUM | 5.0 |
| `nvidia-pro-6000-cc` | `EuYwNdSDduvFuTTS4fEgNL23rZRaTMbecM1J6fJJoQR1` | PREMIUM | 2.13 |

`farm.py --market` takes a slug, a name, or an address and resolves it against
the live list, so the addresses above do not go stale in the tool. Markets can
also be omitted entirely on create, in which case each job goes to the cheapest
`PREMIUM` market meeting `requirements` — useful, but it makes the price
unpredictable, so we pin a market.

"WE"/"SE"/"CC" appear to be operator variants of the same card; **unconfirmed**
which one Nosana recommends for H3 today. `nosana/README.md` says RTX 5090, with
RTX PRO 6000 as fallback; that is what the defaults encode.

## The H3 ComfyUI job definition

`GET /templates/minimax-h3-i2v-32gb` is public and returns the template's
`jobDefinition` (also copied to `nosana/h3-i2v-job.json`):

```json
{
  "version": "0.1", "type": "container",
  "meta": { "trigger": "api", "system_requirements": { "vram_total_mb": 30720 } },
  "ops": [{
    "type": "container/run", "id": "MiniMaxH3-i2v-comfy",
    "args": {
      "gpu": true,
      "image": "docker.io/nosana/comfyui:2.0.11",
      "expose": 8188,
      "resources": [
        { "type": "HF", "repo": "Comfy-Org/MiniMax-H3", "files": ["diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors"], "target": "/comfyui/models/diffusion_models/" },
        { "type": "HF", "repo": "Comfy-Org/MiniMax-H3", "files": ["text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"], "target": "/comfyui/models/text_encoders/" },
        { "type": "HF", "repo": "Comfy-Org/MiniMax-H3", "files": ["vae/minimax_h3_video_vae_fp16.safetensors", "vae/minimax_h3_audio_vae_fp32.safetensors"], "target": "/comfyui/models/vae/" },
        { "type": "HF", "repo": "lightx2v/Minimax-h3-Turbo", "files": ["minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"], "target": "/comfyui/models/loras/" }
      ]
    }
  }]
}
```

Related templates: `minimax-h3-i2v-80gb`, `minimax-h3-ref2v-32gb`,
`minimax-h3-ref2v-80gb`. We use the 32 GB Image-to-Video one (the README's
choice: FL2VA weights only, which is what first/last-frame pinning needs).

**Unconfirmed:** whether `docker.io/nosana/comfyui:2.0.11` ships
`MiniMaxH3AddGuide`. `python -m shotfarm check` answers that once a node is up.

## Stopping: what can go wrong

- `POST /deployments/{id}/stop` is the only call that matters for cost. There is
  no bulk "stop everything" route on the deployment manager; looping is correct.
- A run that dies between "deployment created" and "id written to disk" leaves an
  unrecorded deployment. `farm.py down` therefore stops the **union** of the ids
  in `nosana/.deployments.json` and every deployment in the account whose name
  starts with our prefix (`shotfarm-...`) and is not `STOPPED`/`ARCHIVED`. Both
  sources are ours by construction; nothing else is touched.
- `ARCHIVED` deployments cannot be restarted, so they are safe to ignore.
  `INSUFFICIENT_FUNDS` deployments are stale too, but they are still stopped so
  they leave the active list.
- Stopping is asynchronous, so `down` waits and prints the final status. If a
  deployment is still `STOPPING` after `--wait-seconds`, it prints a warning and
  exits non-zero rather than claiming success.

## What was not confirmed (no key, no credits)

1. That a Bearer API key works against `https://api.nosana.com/deployments/*`
   without `x-user-id` (docs and SDK say yes; untested).
2. The exact JSON list shape of `GET /deployments` (`[]` vs `{deployments: []}`).
   Handled both ways.
3. That `endpoints[].online` means "ComfyUI answers", not just "tunnel up".
4. Whether `--market nvidia-5090` has capacity for 8 simultaneous jobs; Nosana
   said in Sept 2026 that 5090 demand exceeds supply. `farm.py` reports how many
   deployments stayed unhealthy instead of silently substituting a market.
5. Cold start (~4 min, 44–55 GB of weights) — from `nosana/README.md`, not
   re-measured.

## Program upgrade, 10 Dec 2026 (email from Nosana to hackathon builders)

- We call the REST deployments API, not `@nosana/kit`, so the kit 2.27.0 upgrade needs no change here.
- A 10% network fee is added on top of the job price. The fee for the full timeout is escrowed up front; only time used is charged. `farm.py` cost guard, `quote` and the `max_usd` cap all include it.
- A job's timeout can't exceed the market limit (12 h now). `farm.py up` refuses `--timeout-min` above 720.
- Credit-paid jobs need a timeout of at least 3000 s (50 min). A 30 min job got no node; the deployment sat RUNNING with `online: false` and logged `JOB_LIST_ERROR` events every few minutes (`GET /deployments/{id}/events`), and no job ran, so nothing was billed. `farm.py up` now refuses timeouts under 50 min and gives up when the **same** `*_ERROR` message repeats (two different messages are not a reason to abandon a run), instead of waiting out `--wait-min`.

## Events reply, as actually returned (9 Dec 2026)

`GET /deployments/{id}/events` returned this for the 30 min deployment
(kept verbatim in `tests/fixtures/nosana_events.json`, one entry per retry):

```json
{
 "events": [
  {"category": "Deployment", "deploymentId": "AQ4J...", "type": "JOB_LIST_ERROR",
   "message": "Error Failed to list job batch: Credit-paid jobs must have a timeout of at least 3000 seconds; 1800 was requested.",
   "created_at": "2026-12-09T20:48:00.743Z", "tx": ""}
 ],
 "pagination": {"cursor_next": null, "cursor_prev": null, "total_items": 7}
}
```

So: an object with `events` (newest first) and `pagination`; the message lives in
`message`, the kind in `type` (suffix `_ERROR`). `farm.py.Api.errors` reads that
shape and the tests use the fixture, not a hand-written approximation.

## Partial failure and `--keep-partial`

When `up` creates several deployments and only some come online (or one logs a
repeated error), the default is now to stop **every** deployment the run created:
a half-finished farm is not worth the credits, and a lost run is cheaper than a
GPU nobody watches. `--keep-partial` keeps the healthy ones and prints
`N healthy deployment(s) are still billing; run 'down' when done` (with `down`
in backticks on screen).
