# DatumLoop

DatumLoop is a harness in development for Kaggle’s [Physical-Engineering’s Last Exam (PLE)](https://www.kaggle.com/competitions/physical-engineerings-last-exam).

The goal is to turn project briefs, drawings, and spreadsheets into complete engineering deliverables. We’ll test whether the harness selects the governing evidence, checks its calculations, and verifies the files it actually exports.

## Status

The untouched official Pi starter is preserved on [`pi-baseline`](https://github.com/HESleagacy/Datumloop-ple/tree/pi-baseline). The [AWS baseline experiment](AWS_BASELINE.md) validated the build and recorded our first file-delivery smoke-test improvement. The [NVIDIA baseline run](NVIDIA_BASELINE.md) scored it on one of the 29 development tasks: 0.160 on `wind-diaphragm-shear`, with a development-only model. One task says little about the full set.

[`mcp-direct`](https://github.com/HESleagacy/Datumloop-ple/tree/mcp-direct) is the first candidate: the starter with its MCP tools shown to the model directly. It has not been compared with the baseline yet.

We’ll use original fixtures for fast regressions and the official public development set for matched baseline comparisons. The dataset, graders, and experiment logs stay separate from the submission repository.

[PLE benchmark](https://ple-bench.com/) · [Official kit](https://github.com/google-research/ple) · [Research paper](https://arxiv.org/abs/2610.30537)
