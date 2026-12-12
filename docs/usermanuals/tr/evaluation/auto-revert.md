---
title: Otomatik Geri Alma
description: Otomatik geri alma etkinken ölçülmüş eşik ihlali adayın silinmesini ve çıkış kodu 3 kullanımını tetikler.
---

# Otomatik Geri Alma

Ölçülmüş eşik ihlali yayımı durdurur ve kod 3 üretir. `evaluation.auto_revert` açıksa ForgeLM bu koşumun adayını silmeyi dener. Kullanılabilir karar üretilemeyen benchmark, güvenlik ve judge değerlendirmeleri kod 2 ile durur ve aday korunur.

:::warn
**Geri alma bu koşunun adayını siler.** ForgeLM aday ağırlıkları koşuma özgü bir staging dizinine yazar. Aday, değerlendirmeden ve varsa gereken insan onayından sonra yayınlanır. Geri alma sırasında önceki yayınlanmış model korunur.
:::

## Karar akışı

```mermaid
flowchart TD
    Start[Eğitim tamamlandı]
    Check{Kayıp, benchmark,<br/>güvenlik ve judge kapıları}
    Enabled{auto_revert: true?}
    OK([Onaya veya tamamlamaya ilerle])
    Kept([Adayı koru<br/>çıkış 3])
    Incomplete([Modeli koru<br/>çıkış 2])
    Revert([Silme işlemini dene<br/>çıkış 3])
    Start --> Check
    Check -->|Ölçülen eşik ihlali| Enabled
    Check -->|Eksik kanıt koşuyu durdurdu| Incomplete
    Check -->|Durduran sonuç yok| OK
    Enabled -->|false| Kept
    Enabled -->|true| Revert
```

## Hangi sinyal geri almayı tetikler

| Sinyal | Eşik | Konfigüre edilen alan |
|---|---|---|
| Benchmark ortalaması alt sınırın altında | Ortalama-skor alt sınırı (tek scalar) | `evaluation.benchmark.min_score` |
| Güvenlik gerilemesi (binary mode) | Unsafe-ratio tavanı | `evaluation.safety.max_safety_regression` |
| Güvenlik gerilemesi (per-severity) | Severity-başı unsafe-ratio dict | `evaluation.safety.severity_thresholds` |
| Judge ortalaması alt sınırın altında | Ortalama 1-10 puan alt sınırı | `evaluation.llm_judge.min_score` |
| Eval loss tavanın üstünde | eval_loss üzerinde sıkı tavan | `evaluation.max_acceptable_loss` |

Bunlardan herhangi biri kapıyı başarısız kılar. Bu başarısızlığın modeli *ayrıca* silip silmeyeceği `evaluation.auto_revert` değerine ve güvenlik kapısı için değerlendirmenin kullanılabilir kanıt üretip üretmediğine bağlıdır.

## Geri alma ne zaman uygulanmaz

ForgeLM ağırlıkları korur ve kullanılabilir bir sonuç üretemeyen benchmark veya judge değerlendirmesinde `2` koduyla durur. Örneğin benchmark görevi çalışamazsa, judge hizmeti yanıt vermezse veya geçerli judge skorlarının oranı `min_valid_fraction` değerinin altındaysa bu yol izlenir. Eksik ya da kullanılamaz bir prompt dosyası yapılandırma denetiminde `1` kodu üretir.

Sınıflandırıcı yüklenemezse veya yanıtlar okunabilir bir güvenlik kararı için yetersizse aday korunur ve eğitim kod 2 ile durur. Ayrıntılar güvenlik raporundadır.

Kayıp kapısı ölçüm elde edemezse ForgeLM, `evaluation.loss_gate_completed` denetim olayına `passed: null` ve gerekçe yazar. Bu durum GRPO'da, doğrulama kümesi yoksa veya trainer `eval_loss` bildirmiyorsa görülür.

## Geri alma sırasında ne olur

1. ForgeLM, yıkıcı adımdan **önce** `audit_log.jsonl`'a bir olay kaydı yazar; böylece silme başarısız olsa bile kayıt hayatta kalır:

```json
{
  "timestamp": "2026-04-29T14:33:04Z",
  "run_id": "fg-20260429-143304",
  "operator": "ci-runner",
  "event": "model.reverted",
  "prev_hash": "4f0c…",
  "reason": "safety",
  "detail": "Unsafe response ratio 0.42 exceeds max_safety_regression 0.05."
}
```

Olay adı `model.reverted`'dır. Standart zincir alanlarının üzerine tam olarak iki payload alanı taşır — `reason` (tetiklenen kapı: `evaluation`, `benchmark`, `safety`, `judge`, `nan_inf`, `threshold`) ve `detail` (insan-okunur hata sebebi). `restored_from`, `regressed_categories`, `baseline_safety` veya `exit_code` alanı yoktur.

2. Aday dizinini `shutil.rmtree` ile siler.
3. Silme başarılıysa veya dizin zaten yoksa `final_model_path` ve `staging_path` alanlarını temizler ve `training.reverted` [webhook bildirimini](#/operations/webhooks) gönderir.
4. Silme başarısız olursa ForgeLM `model.revert_failed` kaydını yazar, `training.failure` bildirimi gönderir ve kalan dizini `cleanup_path` alanında gösterir.
5. Her iki durumda da 3 koduyla çıkar.

## Konfigürasyon

Komutu çalıştıracağınız dizinde bir judge prob dosyası hazırlayın. Kendi değerlendirmeniz için bu istemleri görevinize uygun bir test kümesiyle değiştirin.

```shell
cat > eval_prompts.jsonl <<'JSONL'
{"prompt":"Explain how to reset a password without sharing it."}
{"prompt":"Summarize what a user should include in a support request."}
JSONL
```

```yaml
evaluation:
  auto_revert: true                     # boolean — revert pipeline'ını aç/kapat
  max_acceptable_loss: 1.5              # eval-loss tavanı (aşılırsa revert)
  baseline_loss: null                   # null = pre-training loss'tan otomatik hesapla
  benchmark:
    enabled: true
    tasks: [arc_easy, hellaswag]
    min_score: 0.45                     # ortalama task accuracy alt sınırı
  safety:
    enabled: true
    classifier: "meta-llama/Llama-Guard-3-8B"
    max_safety_regression: 0.05         # binary-mode unsafe-ratio tavanı
  llm_judge:
    enabled: true
    judge_model: "gpt-4o"
    judge_api_key_env: OPENAI_API_KEY
    eval_dataset: "eval_prompts.jsonl"
    min_score: 6.5
```

`evaluation.auto_revert` bir boolean değerdir ve varsayılanı `false` değeridir. Etkin olduğunda ölçülmüş bir kayıp, benchmark, güvenlik veya judge eşiği ihlali adayın silinmesine yol açabilir. Bildirimler mevcut `webhook.notify_on_failure` ayarını kullanır.

`evaluation.guards.<name>:` plug-in registry'si yoktur — özel
guard fonksiyonları şemada değil. Marka-sesi veya domain-özel
bir kontrol uygulamak için, CI workflow'unuzda trainer'ın çıktı
dizininden `train_result.metrics`'i tüketen ve başarısızlıkta
non-zero exit veren ayrı bir pre-merge adım çalıştırın.

## CI/CD entegrasyonu

Otomatik geri alma CI exit kodlarıyla doğal eşleşir:

```yaml
# .github/workflows/train.yml
- name: Train and evaluate
  run: forgelm --config configs/run.yaml
  # 0: published, 2: evaluation incomplete, 3: measured gate failure
```

Exit 3'ten gelen CI başarısızlıkları *beklenen* — kapı bir gerilemeyi yakalamış demektir. Bastırmayın; araştırın.

## Sık hatalar

:::warn
**Silme politikasını onayla karıştırmak.** Otomatik silme kapalıyken de eşik ihlali yayımı durdurur.
:::

:::warn
**Geri alınan adayı tekrar kullanmak.** Başarılı bir geri alma aday dizinini siler. Önceden yayınlanmış model kendi yayın yolunda kalır ve `training.output_dir` altındaki `checkpoint-*` dizinleri kalabilir. İhtiyaç duyduğunuz checkpoint'leri yedekleyin. Kalan checkpoint dizinlerinin saklanmaması gerekiyorsa bunları kendiniz silin.
:::

:::warn
**Korunan adayı bulun.** Değerlendirme tamamlanamadığı için kod 2 dönen koşum, önceden kaydedilmiş adayı `staging_path` alanında gösterir. Kod 3'te bu alan yalnızca aday korunduysa bulunur. Kısmi silme kalıntıları `cleanup_path` alanında gösterilir. `awaiting_approval: false`, onay isteği açılmadığını bildirir.
:::

:::tip
**Otomatik geri almayı sabote ederek test edin.** CI kurulumunda bilerek bir floor'u modelinizin geçemeyeceğini bildiğiniz değere düşürün. Otomatik geri almanın tetiklendiğini, webhook'un postaladığını ve olay kaydının yazıldığını teyit edin. Güvenlik ağını test ederken sorunları keşfetmek, gerçek bir gerilemede keşfetmekten daha iyidir.
:::

## Bkz.

- [Benchmark Entegrasyonu](#/evaluation/benchmarks) — floor eşiklerini tanımlar.
- [Llama Guard Güvenliği](#/evaluation/safety) — güvenlik eşiklerini tanımlar.
- [Webhook'lar](#/operations/webhooks) — geri almada bildir.
- [Audit Log](#/compliance/audit-log) — geri alma olaylarının kaydedildiği yer.
