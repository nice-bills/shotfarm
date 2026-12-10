# Workflow templates

ShotFarm drives ComfyUI through its API, so it needs H3 workflows in **API format**.
The files here are those workflows. `farm.example.yaml` points at them.

| File | Placeholders | Used by | Graph |
|---|---|---|---|
| `image.json` | `{{PROMPT}}` `{{SEED}}` `{{WIDTH}}` `{{HEIGHT}}` | all | 5-frame text-to-video (T2VA). ShotFarm keeps the first frame as a keyframe. |
| `i2v.json` | + `{{FRAMES}}` `{{FIRST_FRAME}}` | `sequential` | first frame -> clip |
| `fl2v.json` | + `{{LAST_FRAME}}` | `parallel` | first + last frame -> clip |
| `draft.json` | `{{PROMPT}}` `{{SEED}}` `{{FRAMES}}` `{{FIRST_FRAME}}` `{{DRAFT_WIDTH}}` `{{DRAFT_HEIGHT}}` | `draft-parallel` | `i2v` at the storyboard's ratio, ~0.3 MP (1280x768 -> 640x384) |
| `draft_pinned.json` | + `{{LAST_FRAME}}` | `draft-parallel` (edits) | `fl2v` at the storyboard's ratio, ~0.3 MP |
| `final.json` | `{{PROMPT}}` `{{SEED}}` `{{WIDTH}}` `{{HEIGHT}}` `{{FRAMES}}` `{{GUIDE_CLIP}}` `{{LAST_FRAME}}` | `draft-parallel` | guide clip + its sound at frame 0, animatic frame pinned at the end |

A placeholder that is the entire value becomes a typed value, so numbers stay numbers.

## What every file shares

`UNETLoader` -> `LoraLoaderModelOnly` (8-step turbo) -> `MiniMaxH3SigmaShift` -> `KSampler`,
conditioned by `MiniMaxH3ImageToVideo`. Then `VAEDecode` + `VAEDecodeAudio` -> `CreateVideo`
(24 fps, with sound) -> `SaveVideo` (mp4). ShotFarm downloads whatever the `SaveVideo` reports.

Settings: `weight_dtype: default`, `steps: 8`, `cfg: 1.0`, shift 12.0 video / 3.0 audio.
The negative input is `ConditioningZeroOut` of the positive one. At cfg 1.0 the model never
evaluates it, but `KSampler` requires it.

The guide clip needs its frames and its sound separately, so `final.json` splits it with
`GetVideoComponents`:

```
LoadVideo ({{GUIDE_CLIP}}) -> GetVideoComponents ─┬─ frames -> MiniMaxH3AddGuide(frame_idx 0)
                                                 └─ audio  ->        (same node, audio_vae)
LoadImage ({{LAST_FRAME}}) -> MiniMaxH3AddGuide(frame_idx -1) -> KSampler.positive
```

`EmptyMiniMaxH3LatentAV` is not needed. `MiniMaxH3ImageToVideo` already outputs the AV
latent (output index 1), and the guide nodes only add to the conditioning. All of them
must read that same latent.

`MiniMaxH3AddGuide` needs ComfyUI v0.34.0 or newer. The stock `nosana/comfyui:2.0.11`
image (ComfyUI 0.33.3) does not have it, so `final.json` needs our image:
`ghcr.io/nice-bills/shotfarm-comfyui@sha256:96d51541a6b8ead6803c8a7db93608c011ee6c2b9ac1224b85c17fdf739691db` (tag 0.47.0-2) (see `docs/nosana-first-run.md`).

## Were these run?

**No.** These files have not rendered a single frame on a GPU yet. They are checked
against `nosana/nodes/object_info-comfyui-0.47.0.json`, the `/object_info` captured from
a real RTX 5090 deployment on 9 Dec 2026. `tests/test_real_workflows.py` fails if a node
type, input name, link, output type, model file, enum value or number range is not what
the node reports. That catches a 400 from `/prompt` without paying for a GPU. It does not
prove the graphs look right.

Re-capture the catalog after changing the image: `python -m shotfarm check --wait-min 30 --save out/nodes`.

## Exporting your own

1. Open ComfyUI on one of your Nosana H3 deployments (port 8188).
2. Build the graph by hand. **Do not use ComfyUI's bundled `api_minimax_h3_*` templates**:
   they call MiniMax's cloud API, not the weights on the node.
3. Settings -> enable dev mode, then **Workflow -> Export (API)**.
4. In the JSON, replace values with the placeholders in the table above.
5. Run `python -m shotfarm check` after exporting. It reports any node a template needs
   that the deployment lacks.

| Placeholder | Meaning |
|---|---|
| `{{PROMPT}}` | Segment prompt (ShotFarm appends the segment's audio description) |
| `{{SEED}}` | Per-segment seed |
| `{{FRAMES}}` | Frame count on H3's 17k+5 grid, for the node's `length` input. Always use this in `final`, whose length differs from the segment's |
| `{{SECONDS}}` | Segment length (4–15) |
| `{{WIDTH}}` `{{HEIGHT}}` | Output size, multiples of 32 (`final`, `i2v`, `fl2v`, `image`) |
| `{{DRAFT_WIDTH}}` `{{DRAFT_HEIGHT}}` | Draft size: the storyboard's ratio on the 32 grid, no larger than 0.3 MP, so the animatic frames and the film frame the same way |
| `{{FIRST_FRAME}}` | Uploaded first-frame image name (LoadImage node) |
| `{{LAST_FRAME}}` | Uploaded last-frame image name (fl2v / final) |
| `{{GUIDE_CLIP}}` | Uploaded 22-frame MP4 with sound (LoadVideo node; final only) |

Every template must run on the **Image to Video variant**. The Nosana variants ship one
diffusion model each (FL2VA or Ref2VA), so a Ref2VA `final` would need a second pool of nodes.

## Unverified

Guesses or defaults that only a real run can settle. Each one is a single value, so a fix
is one edit and no code change.

- **Sampler:** `res_multistep`. The Nosana readme says `KSampler` but not which sampler.
  `res_multistep` is what Comfy-Org's own H3 benchmark workflow uses (`benchmarks/video_minimax_h3_t2v.json`).
- **Scheduler:** `simple`, also from that benchmark. `KSampler` + `simple` is not the same
  code path as the benchmark's `SamplerCustomAdvanced` + `BasicScheduler`.
- **Shift:** 12.0 / 3.0 are `MiniMaxH3SigmaShift`'s own defaults and what the Nosana readme
  quotes. Set explicitly here so a default change cannot move them.
- **Audio wiring in `final`:** `LoadVideo` -> `GetVideoComponents` -> `AddGuide.image` +
  `AddGuide.audio`. The node signatures allow it and the PR describes a clip with its
  soundtrack, but the PR's example workflow has no video input, so this combination has
  not been run. If it fails, the fallback is to anchor frames only and lose guide sound.
- **Bit depth 8 / sRGB / codec `none` in `CreateVideo`:** copied from the benchmark workflow.
- **Long segments:** a 15 s final segment is 362 + 17 = 379 frames, past the 362-frame range
  MiniMax trained on. Nothing here stops it and no run has tried it. Shorten the segment
  or accept untested length.
