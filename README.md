# DatumLoop

DatumLoop is a harness in development for Kaggle’s [Physical-Engineering’s Last Exam (PLE)](https://www.kaggle.com/competitions/physical-engineerings-last-exam).

The goal is to turn project briefs, drawings, and spreadsheets into complete engineering deliverables. We’ll test whether the harness selects the governing evidence, checks its calculations, and verifies the files it actually exports.

## Status

The untouched official Pi starter is preserved on [`pi-baseline`](https://github.com/HESleagacy/Datumloop-ple/tree/pi-baseline). The [AWS baseline experiment](AWS_BASELINE.md) validated the build and recorded our first file-delivery smoke-test improvement. No scored development-task results yet.

We’ll use original fixtures for fast regressions and the official public development set for matched baseline comparisons. The dataset, graders, and experiment logs stay separate from the submission repository.

[PLE benchmark](https://ple-bench.com/) · [Official kit](https://github.com/google-research/ple) · [Research paper](https://arxiv.org/abs/2610.30537)
