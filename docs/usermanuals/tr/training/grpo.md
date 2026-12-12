---
title: Group Relative Policy Optimization (GRPO)
description: Akıl yürütme için reinforcement learning — yerleşik shaping ile reward fonksiyonuna karşı eğit.
---

# Group Relative Policy Optimization (GRPO)

GRPO, ForgeLM'in reinforcement-learning trainer'ıdır. Model her prompt için birkaç yanıt üretir, reward fonksiyonunuz onları skorlar, GRPO yüksek-reward çıktıları desteklemek için policy'i günceller. Doğrulanabilir doğruluğu olan görevler (matematik, kod) veya programatik kalite sinyalleri için doğru seçim.

ForgeLM, sohbette yanıt başlangıcı dahil tüm istemi sayar. `model.max_length` yalnızca istemi sınırlar. Modelin bağlam kapasitesi biliniyorsa ForgeLM bu kapasitenin `grpo_max_completion_length` kadarını üretim için ayırır. Herhangi bir sınırı aşan satır tümüyle elenir. Eğitim manifesti `grpo_prompts_excluded` sayısını kaydeder. Yönetişim raporunda kalan eğitim satırları `splits.train` altında, girdi sayıları, elenen satırlar ve kullanılmayan doğrulama verileri `grpo` altında yer alır.

## Ne zaman GRPO

| GRPO kullan: | DPO/SimPO kullan: |
|---|---|
| Reward fonksiyonu yazabiliyorsunuz (math grader, test runner). | Kalite sinyali sadece insan tercihleri. |
| Görevlerin doğrulanabilir doğru cevabı var. | Açık uçlu görevler ("pazarlama maili yaz"). |
| Doğruluk dışında format-shaping reward istiyorsunuz. | Kararlı, çalışılmış eğitim dinamiği. |
| Reasoning model kuruyorsunuz. | Chat asistanı kuruyorsunuz. |

```mermaid
flowchart LR
    A[Prompt] --> B[N yanıt örnekle]
    B --> C[Her birini reward<br/>fn ile skorla]
    C --> D[Group-relative<br/>advantage hesapla]
    D --> E[Policy güncelle]
    E --> A
    classDef step fill:#1c2030,stroke:#f97316,color:#e6e7ec
    classDef io fill:#161a24,stroke:#0ea5e9,color:#e6e7ec
    class A,E io
    class B,C,D step
```

## Hızlı örnek

```yaml
model:
  name_or_path: "./checkpoints/sft-base"
  load_in_4bit: false
  max_length: 512

lora:
  r: 16
  alpha: 32
  target_modules: ["q_proj", "k_proj", "v_proj", "o_proj"]

data:
  dataset_name_or_path: "data/math-prompts.jsonl"

training:
  trainer_type: "grpo"
  max_steps: 1
  per_device_train_batch_size: 1
  gradient_accumulation_steps: 4
  learning_rate: 1.0e-6
  grpo_num_generations: 4
  grpo_max_completion_length: 32
  report_to: "none"
  output_dir: "./checkpoints/grpo"
```

Belirtilen LoRA katmanlarını içeren tam bir yerel SFT modeli kullanın. Bu örnek tek cihazda bir adım çalışır. Üretim grubunda dört yanıt ve istem başına dört üretim için en az bir eğitim satırı kalmalıdır. Genel olarak gereken satır sayısı, TRL'nin etkin üretim grubu boyutunun `grpo_num_generations` değerine bölümüdür. Tam bir grup kalmazsa eğitim başlamaz. Sıfır adımlı bir çalışma model yayımlayamaz.

`data/math-prompts.jsonl` dosyasına her satırda bir nesne yazın. Tüm veri kümesinde aynı istem biçimini kullanın.

```json
{"prompt": "What is 2+2? End with Answer: <number>", "gold_answer": "4"}
{"prompt": "What is 3+5? End with Answer: <number>", "gold_answer": "8"}
```

## Yerleşik biçim ödülü

Sohbet yanıtlarında tüm ödüller son asistan mesajının metin parçalarını sırayla birleştirip değerlendirir. Varsayılan ödülde `Answer: <değer>` ile bitmenin ağırlığı %80, en fazla 200 karaktere kadar uzunluğun ağırlığı %20'dir. Geçerli bir `gold_answer` varsa doğruluk ödülü eklenir. `grpo_reward_model` belirtildiğinde yalnızca yerel dizinden veya Hub kimliğinden yüklenen dizi sınıflandırıcısı kullanılır. Python işlevleri desteklenmez.

## Parametreler

GRPO knob'ları `training:` altında flat alanlardır (nested `training.grpo:` bloğu YOK — bkz. `forgelm/config.py` `TrainingConfig`):

| Parametre | Tip | Vars. | Açıklama |
|---|---|---|---|
| `training.grpo_num_generations` | int | `4` | Prompt başına örneklenen yanıt. Yüksek = daha kararlı advantage tahmini, daha fazla compute. |
| `training.grpo_max_completion_length` | int | `512` | Üretilen yanıt uzunluğu sınırı (legacy alias `grpo_max_new_tokens` kabul edilir). |
| `training.grpo_reward_model` | `Optional[str]` | `null` | Dizi sınıflandırıcısının yolu veya Hub kimliği. Yerleşik ödüller için boş bırakın. |
| `training.trainer_type` | string | `"sft"` | GRPO eğitim yolunu açmak için `"grpo"` olarak set edin. |

ForgeLM `group_size` (gerçeği `grpo_num_generations`), `beta`, `reward_function`, `format_reward`, `answer_pattern` veya `temperature`'ı yapılandırılabilir GRPO field'ı olarak **sunmaz**. KL `beta` ve sampling `temperature` TRL varsayılanlarıyla yönetilir; bunları yüzeylemek Phase 28+ backlog'unda.

## Bellek

GRPO en ağır trainer:
- Prompt başına `grpo_num_generations` yanıt üretir (varsayılan 4) — DPO'nun 4× inference maliyeti.
- Bellekte referans model tutar.
- Reward computation ek model yükleyebilir.

| Model | LoRA | `grpo_num_generations` | VRAM (QLoRA) |
|---|---|---|---|
| 7B | evet | 8 | 18 GB |
| 13B | evet | 8 | 28 GB (40 GB gerekir) |
| 7B | hayır | 8 | ZeRO-3 gerekir |

## Sık hatalar

:::warn
**Yanlış ölçekte reward.** `[0, 1]` (veya `[-1, 1]`) en iyi çalışır. Sınırsız reward (ör. `correct ? 1000 : 0`) gradient patlamasına yol açar. Mantıklı sınırlı aralığa normalize edin.
:::

:::warn
**Çok küçük `grpo_num_generations`.** `grpo_num_generations=2` ile GRPO'nun group-relative advantage tahmininin istatistiksel gücü yok. En az 4, kararlılık için 8+.
:::

:::warn
**Önce SFT yok.** Base modelde GRPO nadir yararlı sonuç verir — model formatı bile çıkaramaz, neredeyse her örnek minimum reward alır. Önce format için SFT, sonra doğruluk için GRPO.
:::

:::danger
**Reward hacking.** Model reward fonksiyonunuzdaki istem dışı pattern'leri sömürür. Sık vakalar:
- Chain-of-thought uzunluğunu ödüllendirme → model sonsuz yazar.
- Son cevabın tam-string eşleşmesini ödüllendirme → model başka şey çıkarmaz.
- "Sözdizim hatası yok"u ödüllendirme → model problemi çözmeyen trivial kod çıkarır.

Eğitimden *önce* reward fonksiyonunuzu adversarial çıktılara karşı test edin. Format shaper yardımcı olur ama tam savunma değildir.
:::

## Bkz.

- [Trainer Seçimi](#/concepts/choosing-trainer) — GRPO ne zaman DPO'yu yener.
- [Otomatik Geri Alma](#/evaluation/auto-revert) — reward-hacking regresyonlarını yakala.
- [Konfigürasyon Referansı](#/reference/configuration).
