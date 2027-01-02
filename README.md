# Harness-PLE

An agent harness for [Physical-Engineering's Last Exam](https://github.com/google-research/ple) (PLE). One
[Pi](https://github.com/badlogic/pi-mono) agent (1.1.0) does the engineering. A supervisor around it keeps the session alive,
opens every file that is handed in, and sends faults back while there is still time.

Model: set in `submission.yaml`, now `google-cloud/claude-opus-5-5`. Thinking level: high.

## How one task runs

1. **Prepare.** The first prompt gets a list of the task's files and of the programs in its container. For building models
   and PDF drawings, a ready program is put beside the files (`tools/`).
2. **Work.** Pi works in one session: first a list of the limits with their sources, then a simple valid version of each
   deliverable, then the better one. If the session breaks off or the model is away, the supervisor waits and goes on.
3. **Gate.** Plain code opens every delivered file: missing, damaged, blanks left, names unlike those in the task, wrong
   clause numbers, pipes through walls. The agent gets the findings and can answer that something is meant so.
4. **Cover.** A script names the documents, and the demands in them, that the list of requirements lacks. At most two turns.
5. **Last look.** A design is tested once more by its own engineer; if the task wants the cheapest or lightest, it first tries
   to beat its result. A memo or work in an application is read by a fresh session that can change nothing.
6. **Hand in.** Files that a later turn lost or broke are put back. If time or tokens run out earlier, a last call finishes
   the files and the summary.

The harness never reads graders, expected outputs or its own `artifacts/`, and no rule or prompt names a task or a model.

## Files

| Path | Purpose |
|---|---|
| `submission.yaml` | Model, install and start commands, settings |
| `harness.py` | The supervisor, the prompts and Pi's configuration |
| `guide.ts` | Pi extension: page viewing, model check, uploads by name, the kept task, reminders |
| `parts/gate.py`, `proofread.py`, `cover.py` | The checks of steps 3 and 4 |
| `parts/extract.py` | Takes the text out of documents, in the task container |
| `parts/render.py`, `model_check.py`, `container.py` | Behind the tools of `guide.ts`, in the serve container |
| `tools/ifc_write.py`, `route.py`, `symbols.py` | Given to the model: write building models, find routes, list drawing symbols |
| `serve.py`, `taskbridge.py`, `task-tools.ts` | From the official starter, unchanged |
| `tests/` | Tests without a model |

## Settings

`HPLE_THINKING` is Pi's thinking level. Every other setting is `"1"` or `"0"`, and all are on. With all of them off and the
level at `max`, Pi starts exactly as in the official starter.

| `HPLE_` | Meaning |
|---|---|
| `MCP_DIRECT`, `MCP_SEARCH` | Show the task's MCP tools as normal tools; of servers with very many only the names, loaded when needed |
| `MODEL_LIMITS` | Real context, reply length and thinking levels for models that Pi does not know |
| `DRAWINGS`, `MODEL_CHECK` | Tools to look at pages and pictures, and to measure overlaps in building models |
| `MODEL_WRITER`, `ROUTER`, `SYMBOLS` | The three programs in `tools/`, only for tasks that can use them |
| `UPLOADS` | File contents go to MCP tools by name instead of being typed out |
| `FILE_MAP`, `TOOLS` | The first prompt lists the files, and the libraries and programs |
| `LIMITS_FIRST`, `REQUIREMENTS`, `SEARCH`, `APPLIES`, `FULL_ANSWER` | Short paragraphs of prompt: hard limits before cost; list them with sources; search layouts by program; check that a report belongs to what is there; a final reply that stands on its own |
| `DRAFT`, `PACE` | A first version after 35% of the time at the latest; reminders of the time left |
| `OWN_PROMPT`, `OUTPUTS` | A system prompt for engineering in place of Pi's for coding; long output with its start and its end, edits with the lines they changed, pictures with their names |
| `RECOVERY`, `RESTART`, `PATIENCE` | Go on after a break, without the signed thoughts that Claude refuses once an earlier part of the conversation has changed; start an empty session if replies stay cut off; wait for a model that is away |
| `KEEP_TASK`, `KEEP_FILES` | The task's words outlive a summary of the conversation; lost or broken files come back |
| `TOKEN_LIMIT` | The work ends at 90 million tokens, since the contest allows 100 |
| `GATE`, `PROOFREAD` | Missing and damaged files; blanks, wrong names, files that do not open |
| `LAYOUT`, `CLAUSES`, `CLASHES`, `BARE` | More for the gate: lost columns, wrong clause numbers, services through walls, empty building models |
| `COVER`, `SWEEP` | Documents, and single demands, that the list of requirements lacks |
| `CRITIC` | A fresh session reads memos and work in applications |
| `BEST`, `ONE_TURN` | One turn to beat the result if the task wants the best, with the self-check as its last step |
| `SELF_CHECK`, `SECOND_WAY`, `RUN_ALONE` | Test the delivered files; work out deciding results another way; start delivered programs on a fresh copy |

## Limits

- It finds missing, damaged and contradictory work. It cannot tell whether an engineering result is right, and the self-check
  is done by the same model, which can repeat its own mistake.
- Scores so far, on a development model only, are in [RESULTS.md](RESULTS.md).
- The limits of Gemini 4, Gemini Helium and Claude 5.6, which Pi 1.1.0 does not know, come from documentation and have not
  been tried on a real request. That the Gemini models take pictures here is an assumption.
- Overlaps between hollow or bent solids can be missed or have no depth. Building models above 6 MB are not checked for
  clashes.

The last log line of a run, `harness-ple: {...}`, holds counts only. `"unsteady": 1` in it means that more than a tenth of the
time was lost to failed requests, so the score says little.

## Reproduce

```bash
git clone https://github.com/google-research/ple && cd ple
uv run python -m kit check ../Harness-PLE
uv run python eval/run.py ../Harness-PLE --env-file local.env
```

The tests need no model, Docker or network:

```bash
npm ci && python3 -m unittest discover -s tests -t .   # with requirements.txt installed
node --test tests/guide.test.mjs                       # Node 22.18 or later
```

## Credits and license

Based on the official `pi-opus` starter (Google LLC, Apache-2.0).

Libraries: `pypdfium2`, `Pillow`, `IfcOpenShell` (LGPL-3.0-or-later, unchanged), `openpyxl`, `python-docx`, `ezdxf`.

Apache-2.0. See `LICENSE`.
