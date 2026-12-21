---
title: Language Detection
description: Read the most frequent language codes in each split's sample.
---

# Language Detection

> [Dataset Audit](#/data/audit) samples up to 200 rows containing text **per split**. It uses the first 512 characters of each sampled text.

## Read the report

For a directory containing `train.jsonl`, inspect the training split with these commands.

```shell
forgelm audit data/ --output audit
jq '.splits.train.languages_top3' audit/data_audit_report.json
```

```json
[
  {"code": "tr", "count": 180},
  {"code": "en", "count": 15},
  {"code": "unknown", "count": 5}
]
```

Each `languages_top3` entry gives a language code (`code`) and the number of sampled rows with that result (`count`). In this example, 15 sampled rows were classified as English. Only the three most frequent results appear, so their counts may add up to less than the sample size. A split with no text has no `languages_top3` field.

The language summary does not identify individual rows or compare them with an expected language.

## Interpret `unknown`

ForgeLM counts texts shorter than 20 characters as `unknown` without running the detector. Text with no recognizable language features can also yield `unknown`.

For longer texts (20 characters or more), ForgeLM uses [`langdetect`](https://github.com/Mimino666/langdetect), a Python port of Nakatani Shuyo's `language-detection` library that supports 55 languages. If ForgeLM cannot import it, the sampled texts still count as `unknown`. The audit logs one installation hint across all splits and workers. Install the optional dependency and run the audit again.

```shell
pip install 'forgelm[ingestion]'
```

`langdetect` is optional. On Python 3, pip builds version 1.0.9 from the [PyPI source distribution](https://pypi.org/project/langdetect/1.0.9/#files) when installing `forgelm[ingestion]`.
