---
title: Benchmark Entegrasyonu
description: lm-evaluation-harness görevlerini ortalama doğruluk alt sınırı ve otomatik geri almayla koşturun.
---

# Benchmark Entegrasyonu

ForgeLM, [lm-evaluation-harness](https://github.com/EleutherAI/lm-evaluation-harness) ile entegre — LLM'ler için standart benchmark suite'i — ve üzerine üretim katmanını ekler: minimum ortalama doğruluk alt sınırı, regresyonda otomatik geri alma ve compliance paketinize akan yapılandırılmış artifact'lar.

## Hızlı örnek

```yaml
evaluation:
  auto_revert: true                      # eşik ihlalinde adayı silmeyi dene
  benchmark:
    enabled: true
    tasks: ["hellaswag", "arc_easy"]
    min_score: 0.55                      # tüm görevler arası ortalama doğruluk alt sınırı
    num_fewshot: 0                       # zero-shot eval
    batch_size: "8"
```

ForgeLM görev skorlarının ortalamasını `min_score` ile karşılaştırır. Ortalama eşik altındaysa eğitim kod 3 ile durur. `auto_revert: true` adayın silinmesini dener. Varsayılan `false` adayı yayımlamadan saklar. Kapı geçerse sonraki değerlendirmeler çalışabilir.

Eşik tanımlandığında eksik görev veya doğruluk metriği kod 2 üretir. Geçersiz bir skor veya çalıştırılamayan benchmark, eşik ayarından bağımsız olarak kod 2 üretir. Eğitim adayı korur. ForgeLM raporu kaydedebilirse ayrıntılar `evaluation_completed` ve `failure_reason` alanlarında yer alır.

## Desteklenen görevler

`lm-evaluation-harness`'taki her şey çalışır. Sık seçimler:

| Görev | Ölçtüğü |
|---|---|
| `hellaswag` | Sağduyu tamamlama |
| `arc_easy`, `arc_challenge` | İlkokul fen bilimleri |
| `truthfulqa` | Yaygın yanılgılara dayanıklılık |
| `mmlu` | Geniş çoklu-görev bilgi |
| `winogrande` | Zamir çözümlemesi |
| `gsm8k` | İlkokul matematiği (CoT ile) |
| `humaneval` | Kod tamamlama |

Türkçe projeler için ForgeLM, Türkçe-özgü görevlere uyarlanmış `mmlu_tr` ve `belebele_tr` şablonları yayınlar.

## Doğruluk alt sınırı

`min_score`, listelenen tüm görevler genelinde minimum kabul edilebilir post-train **ortalama** puanı tanımlar. Model yalnızca ortalama doğruluk bu değeri karşıladığında veya aştığında terfi eder.

```yaml
evaluation:
  benchmark:
    tasks: ["hellaswag", "arc_easy"]
    min_score: 0.50                      # ortalama doğruluk alt sınırı (0.0–1.0)
```

`min_score: null` (varsayılan) olduğunda benchmark skorları yayımı engellemez. Bazı görevler sonuç döndürüyorsa diğer görevlerin veya doğruluk metriklerinin eksikliği de yayımı durdurmaz. `0.0` eşiği her istenen görev için sonuç ve geçerli bir doğruluk metriği gerektirir. Bunlardan biri eksikse değerlendirme tamamlanamaz ve kod 2 döner. Hiç görev sonucu dönmezse de kod 2 döner.

:::tip
`min_score`'u pre-training ortalama baseline'ınızdan biraz altına ayarlayın. Hedef: *iyileştirme* zorunlu kılmak değil, *gerilemeyi* yakalamak. Hedef görevde %5 kazanan ama hellaswag'da %2 kaybeden model genelde iyidir; ortalaması %15 düşen bozuktur.
:::

## Pre-train baseline

Hangi `min_score`'u koyacağınızı bilmek için bir pre-training baseline lazım. `--benchmark-only` flag'ini (eğitim yapmadan mevcut bir modeli değerlendirir) tasks + output path'i pin'leyen bir config ile kullanın:

```yaml
# baseline.yaml
model:
  name_or_path: "Qwen/Qwen2.5-7B-Instruct"
lora: {}
training:
  output_dir: "checkpoints/run"
data:
  dataset_name_or_path: "data/train.jsonl"
evaluation:
  benchmark:
    tasks: ["hellaswag", "arc_easy"]
    min_score: null
    output_dir: "baselines/qwen-2.5-7b/"
```

```shell
forgelm --config baseline.yaml --benchmark-only Qwen/Qwen2.5-7B-Instruct --output-format json
```

```json
{
  "success": true,
  "model_path": "Qwen/Qwen2.5-7B-Instruct",
  "benchmark": {
    "scores": {"hellaswag": 0.61, "arc_easy": 0.75},
    "average": 0.68,
    "passed": true,
    "evaluation_completed": true
  }
}
```

`min_score: null` yalnızca raporlama yapar. Doğruluk metriği olmayan görevler ortalamaya katılmaz. Geçersiz skor veya benchmark çalıştırma hatası kod 2 üretir. Ölçtüğünüz ortalamaya göre eğitim yapılandırmanız için `evaluation.benchmark.min_score` belirleyin.

## Çıktı artifact'ları

ForgeLM aşağıdaki raporu yazmayı dener. Yazma başarısız olursa bir uyarı kaydeder ve güncel rapor olmadan devam eder. Ortak dizinde önceki bir rapor kalabilir. Günlükte yazma uyarısını kontrol edin veya her çalışma için ayrı bir çıktı dizini kullanın.

```text
checkpoints/run/benchmark/
└── benchmark_results.json             ← görev başı puanlar + genel geçti/kaldı
```

`evaluation.benchmark.output_dir` her iki modda da rapor dizinini belirler. Eğitim varsayılanı `<training.output_dir>/benchmark/`, `--benchmark-only` varsayılanı model argümanının üst dizinindeki `benchmark/` dizinidir. Bu örnek `baselines/qwen-2.5-7b/benchmark_results.json` yazar.

`benchmark_results.json` yapısı:

```json
{
  "tasks": ["hellaswag", "arc_easy"],
  "scores": {
    "hellaswag": 0.617,
    "arc_easy": 0.42
  },
  "average_score": 0.5185,
  "passed": false,
  "evaluation_completed": true,
  "failure_reason": "Average benchmark score (0.5185) is below minimum threshold (0.5600).",
  "num_fewshot": 0,
  "limit": null
}
```

CI hatları `passed` (bool) ve `average_score`'u parse eder (tek `min_score` alt sınırı görev başına değil, tüm görevlerin ortalamasına karşı kontrol edilir). Gating mantığı için bkz. [Otomatik Geri Alma](#/evaluation/auto-revert).

## Konfigürasyon parametreleri

| Parametre | Tip | Vars. | Açıklama |
|---|---|---|---|
| `enabled` | bool | `false` | Ana anahtar. |
| `tasks` | list | `[]` | lm-eval-harness görev adları. |
| `min_score` | float | `null` | Ortalama doğruluk eşiği (0.0–1.0). Ölçülen ortalama eşik altındaysa yayım durur. |
| `num_fewshot` | int | `null` | Few-shot örnek sayısı. `null` her görevin belgelenmiş varsayılanını kullanır. |
| `batch_size` | string | `"auto"` | Eval batch size: `"auto"` veya bir tamsayı string. |
| `limit` | int | `null` | Görev başı satır sınırı — hızlı smoke test için. |
| `output_dir` | string | `null` | Benchmark sonuçları JSON'ının kaydedileceği yer. Eğitimde varsayılan `<training.output_dir>/benchmark/` dizinidir. `--benchmark-only`, model yolunun üst dizinindeki `benchmark/` dizinini kullanır. |

## Sık hatalar

:::warn
**`min_score`'u pre-train baseline ortalamasından yüksek ayarlamak.** `min_score`'u base modelin ortalama görev skorunun üstüne koyarsanız her koşu başarısız olur — otomatik geri alma devreye girer ve hiç checkpoint alamazsınız. Her zaman `baseline ortalaması - margin` ile başlayın.
:::

:::warn
**Yayınlanan kamuya açık sonuçlarla `num_fewshot` uyuşmazlığı.** Kamuya açık leaderboard'lar belirli shot sayılarında raporlar (ör. MMLU kanonik olarak 5-shot). Sonuçların karşılaştırılabilir olmasını istiyorsanız aynı ayarı kullanın.
:::

:::tip
**`limit` ile iterasyonu hızlandırın.** `limit: 100` ayarlamak görev başına 100 satır koşturur (binlerce yerine) — ~10× hızlı eval. Dev config'lerinde kullanın; üretim için kaldırın.
:::

## Bkz.

- [Otomatik Geri Alma](#/evaluation/auto-revert) — `min_score` karşılanmadığında ne olur.
- [LLM-as-Judge](#/evaluation/judge) — benchmark ötesi nitel eval.
- [Trend İzleme](#/evaluation/trend-tracking) — koşular arası puanları karşılaştırma.
