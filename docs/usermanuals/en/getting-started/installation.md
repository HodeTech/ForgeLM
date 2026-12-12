---
title: Installation
description: Install ForgeLM from PyPI, with optional extras for ingestion, scale, and export.
---

# Installation

ForgeLM ships as a single PyPI package with optional dependency groups (called *extras*) for the heavier features. Most users start with the base install and add extras as needed.

## Requirements

| Requirement | Minimum | Recommended |
|---|---|---|
| Python | 3.10 | 3.11+ |
| OS | Linux, macOS | Linux for GPU training |
| RAM | 8 GB | 16 GB+ |
| Disk | 5 GB free | 50 GB+ for model caches |
| GPU (training) | None for ingest/audit | Single 12 GB CUDA GPU minimum for SFT 7B |

:::note
**No GPU?** You can still use ForgeLM for ingestion, audit, evaluation prep, and deployment config generation — every CPU-only workflow runs on the same `forgelm` command.
:::

:::note
**Intel Macs (x86_64) are not supported.** ForgeLM requires `torch>=2.7.0` (the first release with a dtype `transformers` 5.10 imports), and PyPI publishes no `torch>=2.7` wheel for x86_64 macOS. Use Apple Silicon, Linux, or Windows.
:::

## Base install

```shell
$ pip install forgelm
```

This gives you the trainer, all six alignment paradigms, evaluation, safety scoring, compliance artifact generation, and the CLI. It's enough to fine-tune a model end-to-end if your data is already in JSONL format.

Verify the install:

```shell
$ forgelm --version
$ forgelm --help
```

`python -m forgelm …` is an equivalent entry point and accepts the same arguments:

```shell
$ python -m forgelm --version
ForgeLM 0.9.1rc1
```

Reach for it when the `forgelm` console script is missing or shadowed — common in conda environments, CI images, and editable installs. It is also the form the project uses internally.

## Optional extras

ForgeLM splits heavy or rarely-needed dependencies into extras so you don't pull them in unless you need them.

### Document ingestion (`[ingestion]`)

```shell
$ pip install 'forgelm[ingestion]'
```

Adds support for ingesting PDF, DOCX, EPUB, TXT, and Markdown files into SFT-ready JSONL via `forgelm ingest`. Pulls in `pypdf`, `python-docx`, `ebooklib`, and a few smaller text-handling libraries.

### Large-corpus deduplication (`[ingestion-scale]`)

```shell
$ pip install 'forgelm[ingestion-scale]'
```

Adds MinHash LSH (via `datasketch`) for near-duplicate detection on corpora bigger than ~50 K rows. The default simhash-based detector is fast and exact-recall, but MinHash scales to millions of rows. Pull this in only if you need the scale.

### GGUF export (`[export]`)

The optional `[export]` extra installs the `llama_cpp` bindings on Linux and macOS. Conversion runs independently. This example installs the additional dependencies for a small Llama checkpoint in ForgeLM's environment and extracts a known llama.cpp revision from the verified source archive.

```shell
$ python -m pip install "sentencepiece==0.2.3" "protobuf>=4.21"
$ archive=llama_cpp_python-0.3.38.tar.gz
$ curl -fsSL -o "$archive" "https://files.pythonhosted.org/packages/6c/50/e3eba8a25c3927659da15d80bdc3f5ce8692f4f7cda16eeabde5185e1164/$archive"
$ echo "0570c9736b5e2a239b651da18687238eeba7fc2369dcdfd8cbb009dc1321e23f  $archive" | shasum -a 256 -c - && tar -xzf "$archive" llama_cpp_python-0.3.38/vendor/llama.cpp
$ export FORGELM_GGUF_CONVERTER="$PWD/llama_cpp_python-0.3.38/vendor/llama.cpp/convert_hf_to_gguf.py"
$ forgelm doctor
$ python "$FORGELM_GGUF_CONVERTER" --help
```

Other trusted revisions work too. Keep `gguf-py/` beside the real script and include `conversion/` for versions that import it. Monolithic versions such as b4000 and b6000 need only `gguf-py/` alongside the script. Symlinks resolve to their targets. The `gguf.converter` row in `forgelm doctor` checks files. Test imports with `--help`. Preserve ForgeLM's Transformers version when adding model-specific dependencies. Missing scripts or packages on disk stop export with exit 2. K-quants also require `llama-quantize` (see [GGUF export](#/deployment/gguf-export)).

### Distributed training (`[distributed]`)

```shell
$ pip install 'forgelm[distributed]'
```

Adds DeepSpeed ZeRO-2 / ZeRO-3 support for multi-GPU training. Required only if you're training a model larger than fits on a single GPU. (The extra name is `distributed`; the actual dep it pulls is `deepspeed>=0.14.0`.)

### Combining extras

`pyproject.toml` does not define an `[all]` aggregate. Combine the extras you actually need by listing them comma-separated:

```shell
$ pip install 'forgelm[qlora,eval,tracking,merging,export,ingestion]'
```

This is intentional — pulling DeepSpeed / bitsandbytes / Presidio / sentence-transformers all at once on a CPU-only laptop is rarely what an operator wants, so we keep the choice explicit.

## Container install

If you'd rather not install Python dependencies on your host, the official Docker image bundles ForgeLM with all extras:

```shell
$ docker pull ghcr.io/hodetech/forgelm:latest
$ docker run --gpus all -v $PWD:/workspace ghcr.io/hodetech/forgelm:latest \
    --config /workspace/configs/run.yaml
```

A `docker-compose.yml` is also published; see [Docker Operations](#/operations/docker) for the multi-service pattern (training + experiment tracking + webhook receiver).

## Verifying GPU access

If you've installed ForgeLM for GPU training, confirm CUDA is wired up correctly:

```shell
$ forgelm doctor
```

`forgelm doctor` reports a tabular pass / warn / fail diagnostic over 18 probes:
- `forgelm.install` — the install itself is importable and coherent. This is the first row of real output and the one that catches a broken or half-upgraded install
- Python version (>=3.10 floor; >=3.11 recommended)
- torch + CUDA availability (CPU-only is a `warn`, not a `fail`)
- `numpy.torch_abi` — the NumPy/torch ABI pair is compatible
- GPU inventory (per-device VRAM in GiB)
- Optional extras: `qlora`, `unsloth`, `distributed`, `eval`, `tracking`, `export`, `ingestion`, `ingestion-pii-ml`, `ingestion-scale` — missing extras `warn` with the exact `pip install 'forgelm[<name>]'` hint
- `pypdf_normalise.turkish` — Turkish text normalisation in the PDF ingestion path
- HuggingFace Hub reachability (via `HF_ENDPOINT` if set; skipped under `--offline`)
- Workspace disk space (<10 GiB → `fail`, <50 GiB → `warn`)
- `FORGELM_OPERATOR` audit-identity hint (Article 12)

There is deliberately **no `extras.merging` probe**. Model merging is implemented natively on the core `peft` + `torch` dependencies, so the `merging` extra is an empty no-op (`merging = []` in `pyproject.toml`) and has nothing to check. If you were looking for that row, its absence is correct and not a sign of a broken install.

Pass `--output-format json` for a structured envelope (`{"success": bool, "checks": [...], "summary": {pass, warn, fail}}`); pass `--offline` for air-gap mode (skips the network probe and instead inspects the local HF cache).

:::tip
Run `forgelm doctor` *before* `forgelm --config ...` for any new environment. It catches missing CUDA libraries, version mismatches, and GPU-not-found errors in two seconds rather than two hours into training.
:::

## Common installation issues

:::warn
**`bitsandbytes` import error on macOS / Apple Silicon.** `bitsandbytes` does not currently support Metal/MPS. On macOS, ForgeLM falls back to full-precision training. For 4-bit quantized training (QLoRA), you need a Linux host with a CUDA GPU.
:::

:::warn
**`undefined symbol: __cudaRegisterFatBinaryEnd`.** Your PyTorch and CUDA toolkit versions are mismatched. Reinstall PyTorch matching your CUDA version: `pip install torch --index-url https://download.pytorch.org/whl/cu121` (replace `cu121` with your CUDA version).
:::

:::warn
**`OSError: HuggingFace token not found`.** Some models (e.g. Llama 3, Llama Guard) require a HuggingFace access token. Set it via `huggingface-cli login` or the `HF_TOKEN` environment variable. See [CLI Reference](#/reference/cli) for all auth env vars.
:::

## Next steps

Now that ForgeLM is installed, head to [Your First Run](#/getting-started/first-run) for an end-to-end training walkthrough — you'll have a fine-tuned model in about 5 minutes of reading and 30 minutes of GPU time.
