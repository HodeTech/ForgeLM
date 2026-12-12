---
title: Air-Gap Operasyonu
description: İnternet olmadan eğitim ve değerlendirme — her şeyi önceden cache'leyin, izole ağlarda koşturun.
---

# Air-Gap Operasyonu

Bağlantıyı kesmeden önce eğitim için gereken kaynakları önbelleğe alın ve ağ bağlantısı gerektiren servisler için yerel seçenekleri belirleyin.

## Online olması gereken (tek sefer)

Air-gap'e geçmeden önce şunları önceden cache'leyin:

| Kaynak | Cache yeri |
|---|---|
| Base model | `$HF_HUB_CACHE` |
| Tokenizer | (aynı — modelle birlikte) |
| Llama Guard | `$HF_HUB_CACHE` |
| `lm-evaluation-harness` görev veri kümeleri | `$HF_DATASETS_CACHE` |
| Python paketleri (`forgelm` + extra'lar) | yerel pip wheel cache |

Bağlı bir makineden önceden cache'leyin:

```shell
$ export HF_HUB_CACHE="$(pwd)/airgap-bundle/huggingface/hub"
$ export HF_DATASETS_CACHE="$(pwd)/airgap-bundle/huggingface/datasets"
$ forgelm cache-models \
    --model "Qwen/Qwen2.5-7B-Instruct" \
    --safety "meta-llama/Llama-Guard-3-8B" \
    --output "$HF_HUB_CACHE"

$ forgelm cache-tasks \
    --tasks hellaswag,arc_easy,truthfulqa,mmlu \
    --output "$HF_DATASETS_CACHE"
```

Eğitim dosyalarını ayrıca kopyalayın. Hub'daki bir veri kümesi için bağlı makinede aynı ortamda
`python3 -c 'from datasets import load_dataset; load_dataset("org/corpus")'` komutunu kendi veri kümesi kimliğinizle çalıştırın.
`cache-tasks` yalnızca seçilen değerlendirme görevlerini hazırlar. `airgap-bundle/` dizinini alt dizinleri ve
sembolik bağlantıları koruyarak çevrimdışı makineye taşıyın. Komutları bu dizinin üst dizininde çalıştırın.

## Air-gap host üzerinde

Hugging Face istemcilerinin ilk içe aktarmadan itibaren yerel önbelleği kullanması için bu değişkenleri Python'u başlatmadan önce ayarlayın.

```shell
$ export HF_HOME="$(pwd)/airgap-bundle/huggingface"
$ export HF_HUB_CACHE="$HF_HOME/hub"
$ export HF_DATASETS_CACHE="$HF_HOME/datasets"
$ export TRANSFORMERS_OFFLINE=1
$ export HF_HUB_OFFLINE=1
$ export HF_DATASETS_OFFLINE=1
$ export HF_HUB_DISABLE_TELEMETRY=1

$ forgelm --config configs/run.yaml --offline
```

`--offline` veya `model.offline: true` ile eğitimde webhook gönderimi atlanır. Etkin API hakemi, API öğretmeni, W&B veya MLflow seçilirse komut `1` koduyla çıkar. Kök ayar tüm pipeline aşamaları için geçerlidir. CLI, Hugging Face çevrimdışı bayraklarını ayarlar. Tüm bağımlılıkları önceden önbelleğe alın ve özel kod dahil tüm süreçler için ağ yalıtımını makinede uygulayın.

Yalnızca bir aşama çevrimdışıysa o aşamanın etkin izleme ve hakem ayarları denetlenir. Sentetik veri üretimi kökte ayrı bir komutla çalıştığı için çevrimiçi kökün API öğretmeni çevrimdışı aşamalara aktarılmaz.

## `--offline` kapsamı ve bağlantısız koşu hazırlığı

| Alt sistem | Bayrağın etkisi veya operatörün yapması gereken hazırlık |
|---|---|
| HuggingFace Hub indirmeleri | `--offline`, HF çevrimdışı ayarlarını yapar; gerekli artefaktları önceden önbelleğe alın. |
| W&B / MLflow | `training.report_to: none` veya `tensorboard` kullanın. Yerel bir MLflow URI'si de reddedilir. |
| Hakemler / öğretmenler | `judge_api_key_env` alanını kaldırın ve yerel hakem kullanın. Öğretmen için `local` veya `file` seçin. |
| Webhook | `allow_private_destinations: true` olsa bile gönderim yapılmaz. |
| Runtime'da pip install | Gerekli bağımlılıkları bağlantıyı kesmeden kurun; `--offline`, pip'i yönetmez. |
| Telemetri | CLI, `HF_HUB_DISABLE_TELEMETRY` için varsayılan olarak `1` kullanır ve açıkça ayarlanan değeri korur. Kütüphane kullanımında Hugging Face paketlerini içe aktarmadan önce ayarlayın. Diğer istemcilerin ayrı ayarları vardır. |

## Yerel sentetik veri

Air-gap'te sentetik veri üretimi gerekirse yerel teacher kullanın:

```yaml
synthetic:
  enabled: true
  teacher_model: "Qwen/Qwen2.5-72B-Instruct"  # HF Hub id — cache'lenmiş olmalı
  teacher_backend: "local"
  seed_prompts: ["Explain how to return an order."]
```

`teacher_model` ve `teacher_backend` alanlarını doğrudan `synthetic` altında belirtin. Bağlantıyı kesmeden önce modeli önbelleğe alın.

## Yerel LLM-as-judge

```yaml
evaluation:
  llm_judge:
    enabled: true
    judge_model: "Qwen/Qwen2.5-72B-Instruct"
    eval_dataset: "eval_prompts.jsonl"
```

Değerlendirme istemlerini ve modeli makinede tutun. Bkz. [LLM hakemi](#/evaluation/judge).

## Air-gap'te değerlendirme

`lm-evaluation-harness` genelde görev tanımlarını ve dataset'leri runtime'da indirir. Önceden cache'leyin:

```shell
$ forgelm cache-tasks --tasks hellaswag,arc_easy,truthfulqa,mmlu
```

Cache'i işaret edecek bir `evaluation.benchmark.tasks_dir` (veya başka bir) YAML alanı yoktur — `forgelm cache-tasks`, `lm-evaluation-harness`'ın altındaki `datasets` kütüphanesinin eval zamanında okuduğu aynı `HF_DATASETS_CACHE` (yoksa `HF_HOME/datasets`'e düşer) environment variable'ını kullanır. `--benchmark-only` çalıştırmadan önce yukarıdaki ["Air-gap host üzerinde"](#air-gap-host-üzerinde) bölümündeki environment variable'ları (`HF_HOME`, `HF_DATASETS_OFFLINE=1`) ayarlayın; cache otomatik olarak kullanılır — config bloğuna gerek yoktur.

## Air-gap modu doğrulama

```shell
$ forgelm doctor --offline
forgelm doctor — environment check

  [✓ pass] python.version          Python 3.11.4 (CPython).
  [✓ pass] torch.cuda              torch 2.7.0 with CUDA 12.6.
  [✓ pass] gpu.inventory           1 GPU(s) — GPU0: NVIDIA A100 (80.0 GiB).
  [✓ pass] extras.qlora            Installed (module bitsandbytes, purpose: 4-bit / 8-bit QLoRA training).
  [✓ pass] extras.eval             Installed (module lm_eval, purpose: lm-evaluation-harness benchmark scoring).
  [! warn] extras.tracking         Optional extra missing — install with: pip install 'forgelm[tracking]' (purpose: Weights & Biases experiment tracking).
  [✓ pass] hf_hub.offline_cache    HF cache at /opt/airgap/huggingface/hub: 3.4 GiB across 47 file(s). HF_HUB_OFFLINE=1.
  [✓ pass] disk.workspace          Workspace /opt/airgap — 412.0 GiB free of 500.0 GiB.
  [! warn] operator.identity       FORGELM_OPERATOR not set; audit events will fall back to 'airgap-op@nodeA'. Pin FORGELM_OPERATOR=<id> for CI / pipeline runs.

Summary: 7 pass, 2 warn, 0 fail.
```

`forgelm doctor --offline` herhangi bir şeyi `fail` olarak raporlarsa, air-gap operatörünün vaktini boşa harcamadan *önce* düzeltin. HF cache taraması önce `HF_HUB_CACHE`'i, sonra `HF_HOME/hub`'ı, en son varsayılan `~/.cache/huggingface/hub`'ı dener — taramayı deterministik yapmak için `HF_HUB_CACHE`'i pakete dahil ettiğiniz cache'e işaret ettirin.

## Paket boyutu tahmini

Tipik bir fine-tuning projesi için:

| Kaynak | Yaklaşık boyut |
|---|---|
| Base model (7B) safetensors | 14 GB |
| Llama Guard 3 8B | 16 GB |
| Tokenizer + config | <100 MB |
| Eval görev tanımları + cache'li dataset'ler | 500 MB - 2 GB |
| Python wheel'ler (forgelm + extra'lar) | 1-2 GB |
| **Toplam** | **~32-34 GB** |

Depolamayı buna göre planlayın.

## Sık hatalar

:::warn
**Environment variable'ları ayarlamayı unutmak.** `HF_HUB_OFFLINE=1` olmadan HuggingFace kütüphaneleri sessizce eve telefon etmeye çalışıp yerel cache'e fallback yapar. Fallback iyi çalışır ama dışarıya bağlantı yapmış olursunuz — bazı ortamlarda compliance ihlali.
:::

:::warn
**Önceden cache'lemeden `--offline` kullanmak.** İlk model yüklemesinde eğitim başarısız olur. Eksik kaynakları önden yakalamak için eğitim başlatmadan önce `forgelm doctor --offline` çalıştırın.
:::

:::tip
**Her şeyi önceden cache'lenmiş bir CI imajı kurun.** Air-gap CI için önceden-cache'li paketi Docker imajına paketleyin. Her CI koşusu cache'lenmiş durumdan başlar. Bkz. [Docker](#/operations/docker).
:::

## Bkz.

- [Docker](#/operations/docker) — önceden-cache'li imaj kurma.
- [Kurulum](#/getting-started/installation) — temel kurulum.
- [LLM-as-Judge](#/evaluation/judge) — yerel judge model.
