# NVIDIA-hosted Pi smoke test

This development-only branch uses Nemotron 3.5 Super VL through NVIDIA's OpenAI-compatible HTTPS endpoint. Compared with the AWS experiment, only the model endpoint changes; the create-vs-edit prompt and 512-token reply cap stay fixed. This is a model comparison, not a claim of a new harness improvement.

The GitHub Actions job uses a hosted Ubuntu runner. It builds the entry with the pinned PLE kit and runs the kit's synthetic file-write and MCP checks. No AWS instance, local Docker build, Hugging Face token, gated dataset, or scored task is involved. The job's timeout is 25 minutes. The workflow does not upload raw logs.

## Run once

1. In GitHub, open **Settings → Secrets and variables → Actions → New repository secret**. Name it `NVIDIA_API_KEY` and paste the NVIDIA Build key there. Never commit the key or a `.env` file.
2. Check out `nvidia-smoke` and push a commit whose message contains `[nvidia-smoke]`:

   ```sh
   git switch nvidia-smoke
   git commit --allow-empty -m 'Run NVIDIA synthetic checks [nvidia-smoke]'
   git push origin nvidia-smoke
   ```

   The commit marker is the opt-in trigger while this workflow lives only on this branch; a normal push does not run the smoke job. GitHub's **Run workflow** button may not be available until the workflow exists on the default branch.
3. Open **Actions → NVIDIA PLE smoke**. Both `smoke` and `mcp` must report `PASS`. The job fails if MCP only warns. The kit's warning that this dev model cannot be used for final submission is expected.

A pass shows that Pi produced the expected synthetic outputs through the evaluator, including the MCP result. It doesn't measure performance on real PLE engineering tasks. Keep the NVIDIA key and this dev-only model configuration out of the final submission.

## Compare the prompt change

The separate **NVIDIA paired delivery** workflow runs Q17, a fresh synthetic quantity takeoff requiring two new files. Trigger it with a commit containing `[nvidia-compare]` instead of `[nvidia-smoke]`. Both arms share Nemotron, the 512-token cap, the same pinned kit and limits, and fresh workspaces. The baseline uses the official Pi prompt; the candidate adds the create-vs-edit guidance. The workflow checks that only `harness.py` differs between the staged entries, and keeps the checker outside both entries. Read the job summary for each arm's deliverables, runtime, requests, and token use. One run per arm is a pilot, not proof of generalization.
