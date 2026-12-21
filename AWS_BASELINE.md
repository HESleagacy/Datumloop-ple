# AWS baseline experiment

The first DatumLoop experiment checked whether the official Pi starter could build on AWS and write an evaluator-verified deliverable using a small open-weight model.

## Setup

- PLE kit: `5cf736f`. Untouched Pi starter: [`a40b96c`](https://github.com/HESleagacy/Datumloop-ple/commit/a40b96c).
- AWS runner: x86-64 Ubuntu, 2 vCPUs, 8 GiB RAM. The untouched starter built in 42 seconds; the resulting bundle was 139 MiB. No model call was made during the build.
- Model tests used Ollama on the same instance. Qwen3 1.7B connected and returned a tool call in a direct probe, but did not produce the smoke-test file through Pi.

## First improvement

On Qwen2.5 1.5B with a 512-token reply cap, the starter tried to create a missing output with the `edit` tool. The tool attempted to read the file, got a not-found error, and the agent finished without a deliverable.

The follow-up kept the model and cap fixed and changed only the prompt: use `write` for new files, use `edit` for existing files, and recover from a missing-file edit by creating the requested output. The agent dispatched a `write_file` request, and the evaluator verified the file. The run took **33 seconds**, with one tool request and 3,018 input / 31 output tokens. The agent did not independently reopen the file.

This is one observed smoke-test improvement, not a measured gain on engineering tasks. The AWS-tested configuration was [reconstructed from the terminal changes](https://github.com/HESleagacy/Datumloop-ple/commit/7d4dab0); the reconstructed commit was not rerun.

## What remains

The MCP check still failed. Pi discovered the tool but tried to invoke it as a shell command, never made the actual MCP tool call, and did not write the required file. The next regression case should distinguish tool discovery from invocation and verify that the returned value reaches the deliverable.

No scored PLE development tasks were run on this AWS instance. The instance and its disk were removed after the experiment.
