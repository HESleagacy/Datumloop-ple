# NVIDIA Phase 1 Pi baseline

This Phase 1 run measured the **untouched Pi starter** through NVIDIA's
OpenAI-compatible Nemotron endpoint. It was a baseline run, not a DatumLoop
candidate run and not a full 29-task evaluation.

## Setup

- PLE kit: `5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2`
- Untouched Pi baseline: [`a40b96c`](https://github.com/HESleagacy/Datumloop-ple/commit/a40b96c4b2acb64f7433a66ce1eba557a0ba6116)
- Runner: GitHub-hosted `ubuntu-24.04`, Docker, 4 CPUs
- Model: `nvidia/nemotron-3.5-super-vl-120b-a12b`
- Endpoint: NVIDIA OpenAI-compatible API
- Configuration: the baseline harness was archived unchanged; only the
  temporary `submission.yaml` model settings were changed for this development
  run
- Cost: unknown; NVIDIA free-endpoint usage was used and no AWS resources were
  involved

## Official kit check

- Build: **PASS**, 139 MiB bundle in 23 seconds
- Model connectivity: **PASS**, 1.4 seconds
- WebSocket listen: **PASS**
- Synthetic file delivery: **PASS**, 1 request, 3,673 input / 81 output tokens
- Synthetic MCP delivery: **PASS**, 7 requests, 22,906 input / 603 output
  tokens

## One-task public pilot

The selected checks-only development task was `wind-diaphragm-shear`.

| Result | Value |
|---|---:|
| Score | **0.160317** |
| Status | `ok` |
| Runtime | **7,956 seconds** (about 2h 13m) |
| Input tokens | 18,616,264 |
| Cached input tokens | 17,508,768 |
| Output tokens | 346,725 |
| Attempts | 1 |
| Generated artifact bundle | 1.1 MiB |
| Generated deliverable | `submission.zip`, 48 KiB |

The evaluator reported the task as complete and measured. The score is a
baseline observation for one task only; it is not representative of the full
dev-set mean.

## Run records

- [GitHub Actions run 51030623004](https://github.com/HESleagacy/Datumloop-ple/actions/runs/51030623004)
- Phase 1 artifact: the original upload was removed because it contained a
  trajectory trace with gated task text; the corrected workflow will produce a
  metadata-and-deliverable-only artifact on the next run
- Branch commit used for the runner: [`7e1e4ad`](https://github.com/HESleagacy/Datumloop-ple/commit/7e1e4ad4566ad475b181dd219105901e6eebbf8f)

The corrected artifact is retained by GitHub for 14 days. Gated task inputs,
raw task directories, trajectory traces, and raw task logs are not committed to
this repository or included in the uploaded artifact.

## Interpretation

Phase 1 is now complete for the pilot definition: untouched Pi built, passed
the official smoke and MCP checks, produced a gradable official deliverable,
and recorded score, runtime, and model usage.

The next phase should use this result as the control while the independent
engineering fixtures are authored. Any harness change must be compared with
this baseline using the same model, task, and budget before it is considered
an improvement. NVIDIA remains development-only; the final competition entry
must use an eligible `google-cloud/*` model.
