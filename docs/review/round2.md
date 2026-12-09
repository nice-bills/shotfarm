# Review round 2 (Opus, 9 Dec 2026): Nosana runs, image, real workflows

Scope: `git diff 7a43085..560f4e1`. No render-breaking bug, no GPU left billing by accident. Findings, all to be fixed:

1. Medium. Draft size fixed at 736x416 (1.77) vs storyboard 1280x768 (1.67). H3 stretches first_frame but center-crops last_frame and AddGuide images, so drafts and finals disagree on framing. Fix: draft size derived from the storyboard ratio (rounded to 32) through placeholders; test ratios match within 1%.
2. Medium. scheduler.py retries every error 3x and drops nodes after 2 failures. A broken template (e.g. final.json audio wiring) wastes a full sampling pass per retry and can knock out all nodes. Fix: ComfyUI rejections (400 with node_errors) and node execution errors are fatal, no retry.
3. Low-medium. strategies.py finish() est_cost_usd leaves out the 10% Nosana fee. Fix: apply NOSANA_NETWORK_FEE.
4. Low-medium. farm.py up exits 2 on partial failure but keeps healthy deployments running without saying so. Fix: say "N healthy deployments are still billing; run down", or stop all unless --keep-partial.
5. Low. farm.py gives up after any two *_ERROR events; comment says identical. Events shape was untested. Fix: test against the real reply (tests/fixtures/nosana_events.json) and require the same message twice; test the active_jobs branch.
6. Low. shotfarm check: per-node deadline (N slow nodes wait N x wait-min); /object_info fetch uncaught with 10 s timeout. Fix: one shared deadline, failures mark the node DOWN, longer timeout.
7. Low. comfyui-image.yml rebuilds and overwrites tag 0.47.0-2 on any branch push. Fix: build on main or manual dispatch only, tag from the workflow per build, deploy by digest.
8. Low. test_real_workflows.py checks hand-typed frame counts and 1344x768. Fix: derive frame counts and sizes from examples/storyboard.yaml through the real functions; test check --wait-min.
9. Low. Local farm.yaml lacks templates; check passes but render fails on first job. Fix: check fails when a listed template path is missing; copy templates block locally (done by hand, farm.yaml is gitignored).

GPU-only questions: does LoadVideo -> GetVideoComponents -> AddGuide audio run; does LoadVideo give exactly 22 frames (add a 22-frame assertion before upload). Cheapest test: one node, one guided segment.
