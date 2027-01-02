# Iterations on the public dev tasks

One line per task and run of the workflow "Dev tasks", oldest first. Development model: NVIDIA Nemotron 3 Ultra
(`nvidia/nemotron-3-ultra-550b-a55b`), which also judges the tasks that need a judge. So these scores guide the work and
do not compare with the public board. One attempt each: differences of a few hundredths can be chance.

| Date | Commit | Task | Score | Tokens in / cached / out | Minutes | Remarks |
|---|---|---|---|---|---|---|
| 2 Jan 2027 | `3cec305` | landscape-sheet-revision | 0.312 | 0.33M / 3.09M / 42k | 14 | 34 rate limits cost 22% of the time. Memos skipped the look for documents that no list names; 92 of 112 were not named |
