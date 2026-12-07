# ShotFarm, the ambitious version (draft Dec 5 2026)

## The task and the outcome behind it
- Task: add Arweave and MEXC to ShotFarm deeply, not just mention them.
- Outcome: win prizes you can sell (AR, MX), plus Nosana's $450 credits. Judges shortlist "based on readership and quality",
  so the post has to get read, not just exist.

## 1. Altitude: aim past the hackathon post
- Today's plan: a benchmark post ("parallel is N× faster").
- Higher: **a film that anyone can edit, forever.** One public ~2-minute film whose shots live permanently on Arweave.
  A reader can change one shot's prompt, and only that shot plus its neighbour at the join (2–3 finals and 1 cheap draft) is re-rendered on Nosana. The new version is a new link,
  and the old one keeps working. The post links to the film and its remixes, so readers come back. That's the readership lever.
- Plumbing it needs: a public page (Render plan already paid), an Arweave wallet with no real funds beyond credits,
  Nosana deployment IDs printed in every report, and a job queue with a hard spending cap.

## 2. Depth: do it the way render-farm and build-system experts would
- What studio pipeline engineers do that we don't: treat a film as a **dependency graph**, like a build system
  (Bazel, Nix). Each shot's identity is a hash of its inputs: prompt, seed, model, workflow, and the keyframes and guide clip it depends on.
  Change one shot, and only it, the shots whose join guides depend on it, and one pinned draft are rebuilt. Everything else is a **cache hit from Arweave**.
- Arweave becomes the farm's **remote build cache** and asset store. GPU nodes fetch inputs from an Arweave gateway, and the film itself
  is an Arweave manifest (an ordered list of shots). This is the deep integration: remove Arweave and editing stops working.
- Unreasonable target: **edit one shot of a 2-minute film and have the new cut live in under 5 minutes on warm nodes (about 9 cold) for under $0.10**,
  compared with a full re-render (about 24 segments, measured).
- Outside judges, not us: measured cache hit rate and dollars from Nosana job logs; Arweave transaction IDs anyone can check;
  a blind A/B seam test with real viewers; the existing seam metrics (`video_jump`, `audio_jump_db`).
- Challenge an assumption: "draft-then-parallel removes the motion stalls at joins". Try to break it on purpose with fast-motion shots before claiming it.

## 3. Range: other fields
- Verbs: "rent strangers' GPUs to make one film", "keep a film editable forever", "decide how many GPUs a deadline is worth".
- Build systems: content addressing and remote caching (above).
- Film editing: the manifest is an EDL (edit decision list, the list of cuts an editor hands to finishing). Versions are "cuts",
  like a director's cut, with a diff view showing which shots changed.
- Economics, the only honest MEXC hook: a **render quote**. Before rendering, ShotFarm prices the job live in USD, NOS and AR
  using MEXC's public market data (no account, no keys, no trading). It also suggests a GPU count from deadline × price,
  and the report records the real cost in each token at render time.
  It's still lighter than the Arweave work. Say that plainly in the post, and don't oversell it.
- Red team (questions a judge would ask):
  - Nosana judge: "Why not RunPod?" Answer: many independent nodes plus retries on dead nodes, measured on real cold starts and failures.
  - Arweave judge: "Why store disposable drafts permanently?" Answer: only final shots and manifests go permanent. Drafts stay temporary.
  - Everyone: "Is the video any good?" Answer: a watchable film, not only charts.

## What's missing right now
- Needs you:
  - Claim the Nosana credits.
  - Create an Arweave wallet with no real funds, and approve saving its key in this project (a Rule 0 item).
  - Find out whether Arweave's participant storage credits can be claimed.
  - Check MX prize eligibility for your country.
- Not built yet: the real H3 ComfyUI workflows, the content-hash cache layer, the Arweave upload and fetch, the manifest format,
  the MEXC price quote, the public film page, and the spending cap.

## Timeline (set Dec 6 2026)
| Dates | Phase | Needs you |
|---|---|---|
| Dec 6–8 | Idea post drafted (HackerNoon asks for it now) | You publish it |
| Dec 6–13 | Core: shot hashing, Arweave cache on ArLocal, film manifest, MEXC price quote, spending cap, tests on mock nodes | Claim Nosana credits |
| Dec 14–15 | Core review, then fix everything | — |
| Dec 15–22 | Real Nosana runs: one GPU first, then the 1/2/4/8 GPU matrix and a one-shot edit test | — |
| Dec 22–28 | UI: your ideas, then 3 mockups of the film page, then your pick, then build it | Your ideas and pick |
| Dec 29–Jan 4 | Public film on Arweave mainnet, progress post with the Nosana deployment ID | Arweave wallet/credits OK |
| **Jan 5** | **Nosana update deadline** | — |
| Jan 6–Feb 20 | Remix demo, blind A/B seam test, demo video, final post, get readers | You publish |
| Feb 27 | Round 2 ends | — |

Buffer: about one week before Jan 5 and one before Feb 27. If real GPU runs slip, the UI shrinks first, not the measurements.

## Rewritten prompt (recommended version)
> Turn ShotFarm into a content-addressed render farm. Hash every shot's inputs, use Arweave as the permanent remote cache and the
> film's manifest, and render only cache misses in parallel on Nosana. Add a pre-render quote priced live from MEXC public market
> data (read-only). Prove it with one public ~2-minute film and a one-shot edit: measure cache hit rate, time and cost against a
> full re-render, plus seam metrics and a blind A/B test. Keep a hard spending cap. Core first (cache + manifest + quote, tested
> on mock nodes and the Arweave testnet/local gateway), then a core review, then real GPU runs, then the post by Jan 5.
