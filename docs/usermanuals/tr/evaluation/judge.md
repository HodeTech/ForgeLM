---
title: LLM-as-Judge
description: Daha güçlü bir judge modeli kullanarak held-out prompt seti üzerinde kalite skorlama — yapılandırılabilir minimum'lu single-rubric ortalama puan.
---

# LLM-as-Judge

Standart benchmark'lar dar yetenekleri ölçer; "bu yanıt gerçekten iyi mi?" sorusunu yakalamaz. LLM-as-judge bu boşluğu doldurur: daha güçlü bir model (veya yerel bir instruction-tuned LLM) eğitilmiş modelin held-out prompt seti üzerindeki çıktısını skorlar. ForgeLM'in judge'ı tek-rubric ortalama-skor kapısıdır — judge her (prompt, completion) çiftine 1-10 skor atar ve ortalama puan yapılandırılan alt sınırın altına düşerse koşum başarısız olur.

## Ne zaman kullanılır

| LLM-as-judge kullanın... | Benchmark kullanın... |
|---|---|
| Çıktı kalitesi öznel (yardımcı, kibar, marka uyumlu). | Görevin doğrulanabilir cevabı var. |
| Ground truth yok. | Ground truth var. |
| Koşumlar arası nitel gerilemeleri izliyorsunuz. | Mutlak yetenek izliyorsunuz. |
| Maliyet kabul edilebilir (GPT-4o ile ~$1-5 / 1K judgement). | Ücretsiz, yerel eval gerekiyor. |

## Hızlı örnek

```yaml
evaluation:
  llm_judge:                            # block name is `llm_judge`, not `judge`
    enabled: true
    judge_model: "gpt-4o-mini"          # or local path, e.g. "./judges/Qwen2.5-72B-Instruct"
    judge_api_key_env: OPENAI_API_KEY   # null = local model (no API call)
    judge_api_base: null                # or a full public HTTPS chat-completions URL
    eval_dataset: "data/eval-prompts.jsonl"
    min_score: 6.5                      # minimum mean score (1-10 scale)
    batch_size: 8                       # target-model generations per batch
```

Varsayılan değerlendirme dosyası çalışma dizinindeki `eval_prompts.jsonl` dosyasıdır. Kapıyı etkinleştirirken okunabilir ve boş olmayan bir dosya sağlayın. `batch_size`, hedef modelin yanıt üretim gruplarını belirler. Judge, kullanılabilir her yanıtı ayrı ayrı skorlar. Hedef modelin sohbet şablonuyla biçimlendirilemeyen veya biçimlendirildikten sonra 1024 token'ı aşan prompt'lar skorlanmaz.

## Eval-dataset formatı

`eval_dataset` bir JSONL dosyasıdır. Her satır, judge'ın eğitilmiş modelin yanıtına karşı skorladığı tek bir prompt'tur:

```jsonl
{"prompt": "10 yaşında bir çocuğa mitozu açıkla."}
{"prompt": "Bu Python list comprehension'ı for-döngüsüne dönüştür: [x*2 for x in nums]"}
```

ForgeLM her prompt için eğitilmiş modelin completion'ını üretir ve judge'a sorar: "Bu yanıtı yardımcılık ve doğruluk için 1-10 skalasında skorla." Veri seti üzerindeki ortalama, koşumun `judge_score`'udur.

## Çıktı

ForgeLM raporu `<output_dir>/judge/judge_results.json` dosyasına yazar.

```json
{
  "average_score": 7.0,
  "min_score": 6.5,
  "passed": true,
  "evaluation_completed": true,
  "failure_reason": null,
  "num_prompts": 2,
  "valid_count": 2,
  "details": [
    {"score": 8.0, "judge_failed": false},
    {"score": 6.0, "judge_failed": false}
  ]
}
```

`valid_count` kullanılabilir skorların sayısıdır. Hedef model yanıt üretemezse satıra `score: null` yazılır ve judge o satırı atlar. Üretim sırasında hata oluştuysa satırda ayrıca `generation_failed: true` yer alır. Prompt, yanıt ve açıklama metinleri `include_eval_samples: true` olduğunda saklanır.

Judge çalışamazsa veya geçerli skorların oranı `min_valid_fraction` eşiğinin altındaysa `evaluation_completed: false` olur ve rapora gerekçe yazılır. Eğitim, `auto_revert` ayarından bağımsız olarak `2` koduyla durur ve ağırlıklar korunur. Tamamlanmış bir değerlendirmede `average_score < min_score` ise `auto_revert: true` ayarıyla eğitim `3` koduyla çıkar ve modelin silinmesi denenir. `auto_revert: false` ayarıyla eşik ihlali kayda geçer ve eğitim `0` koduyla tamamlanabilir.

## Judge model seçimi

API üzerinden skorlama OpenAI uyumlu Chat Completions protokolünü kullanır. `judge_api_base: null` için ForgeLM `https://api.openai.com/v1/chat/completions` adresini kullanır. Başka bir sağlayıcı için genel erişime açık bir HTTPS adresi girin ve sağlayıcının `/chat/completions` gibi uç nokta yolunu ekleyin. Anthropic'in Messages API'si gibi farklı bir protokol kullanan sağlayıcılar, uyumlu bir ağ geçidi gerektirir.

| Judge | Maliyet / 1K judgement | Kalite |
|---|---|---|
| `gpt-4o` (`judge_api_key_env: OPENAI_API_KEY` set edilir) | ~$5 | En yüksek. Production varsayılanı. |
| `gpt-4o-mini` | ~$1 | gpt-4o kalitesinin %90'ı. Önerilen maliyet-dengeli varsayılan. |
| Yerel yol (ör. `./judges/Qwen2.5-72B-Instruct`, `judge_api_key_env: null`) | $0 (kendi GPU saatiniz) | Makul; ince yargı çağrılarında daha zayıf. |

Judge tek bir yapılandırılabilir modeldir — yerleşik pairwise / ELO / multi-criteria rubric pipeline yoktur. İki eğitilmiş model arasında pairwise A/B karşılaştırması yapmak için aynı eval dataset'e karşı iki ayrı trainer invocation çalıştırın ve sonuçtaki `average_score` değerlerini karşılaştırın; ForgeLM pairwise çağrıyı dahili olarak orkestre etmez.

## Maliyet kontrolü

ForgeLM runtime USD bütçesi uygulamaz. Maliyeti dışarıdan yönetin:

- **`eval_dataset` boyutunu sınırlayın.** Her prompt = bir judge API çağrısı. 200 prompt × $0.005 (gpt-4o-mini) ≈ koşum başına $1.
- **İterasyon için yerel judge.** Nightly koşumlar için 70B-sınıfı instruction-tuned bir modeli kendi GPU'nuza pinleyin; API judge'larını release-gate koşumuna saklayın.
- **Sağlayıcı-tarafı rate limiting.** Throughput cap'leri API sağlayıcınızın panelinden set edin, `forgelm` config'inde değil.

## Sık hatalar

:::warn
**Aynı modeli judge ve student olarak kullanmak.** 7B bir model başka 7B'nin çıktılarını skorlarken ince kalite sorunlarını yakalamaz. Daha güçlü bir judge kullanın — 7B eğitilmiş model için, instruction-tuned 70B+ veya API-sınıfı judge.
:::

:::warn
**Çok küçük `eval_dataset`.** 20 prompt skorlamak istatistiksel gürültüdür. Anlamlı ortalama puan için 200+; release gate için 1000+ daha iyidir.
:::

:::warn
**`judge_api_key_env`'i unutmak.** `judge_model` API model adıyken (ör. `gpt-4o-mini`) ve `judge_api_key_env` set edilmemişken, ForgeLM yerel-model yüklemeye fallback yapar ve `gpt-4o-mini`'yi HF Hub'dan indirmeye çalışır, yüksek sesle başarısız olur. Judge bir API ise env-var adını açıkça set edin.
:::

:::warn
**Tamamlanmamış judge yanıtları puanlanmaz.** Judge'ın yanıt bütçesi 200 token'dır. Bir yanıt üç durumda tamamlanmamış sayılır ve ForgeLM her birini okumadan başarısız bir judge çağrısı sayar; çünkü tamamlanmamış bir karar, değerlendirilen yanıttan alıntılanmış bir puan nesnesini tek tam nesne olarak bırakabilir:

- API `finish_reason: "length"` bildirir — 200 token'lık bütçe tükendi;
- API `finish_reason: "content_filter"` bildirir — sağlayıcının içerik filtresi yanıtı durdurdu; token bütçesi bununla ilgili değildir;
- yerel judge, bir end-of-sequence token'ı üretmeden 200 token'ın hepsini üretir.

Uzun gerekçeler yazan bir judge birinci ve üçüncü durumda satır kaybeder. Çok fazla satır kaybolursa kapı `Insufficient valid judge evidence` gerekçesiyle başarısız olur (bkz. `min_valid_fraction`) ve gerekçe kaç yanıtın tamamlanmamış olduğunu söyler. Judge'ın yanıtını kısa tutun. `finish_reason` göndermeyen bir gateway denetlenemez.
:::

:::tip
**Judge'ı benchmark'larla eşleştirin.** Judge'ta kazanan ama benchmark'larda gerileyen bir model, judge'ın tercih ettiği şeye overfit oluyor demektir. Her iki sinyal de önemli.
:::

## Bkz.

- [Benchmark Entegrasyonu](#/evaluation/benchmarks) — niceliksel eval refakatçisi.
- [Sentetik Veri](#/data/synthetic-data) — teacher model için benzer `api_base` / `api_key_env` zarfını kullanır.
- [Otomatik Geri Alma](#/evaluation/auto-revert) — judge mean-score, dört guard ailesinden biri.
