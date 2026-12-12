---
title: Otomatik Geri Alma
description: Otomatik geri alma etkinken ölçülmüş eşik ihlali adayın silinmesini ve çıkış kodu 3 kullanımını tetikler.
---

# Otomatik Geri Alma

Kapı ölçülmüş bir eşik ihlalini doğrularsa ve `evaluation.auto_revert` etkinse ForgeLM bu koşunun adayını silmeye çalışır, olayı kaydeder ve 3 koduyla çıkar. Boş yanıtlar kullanılabilir bir güvenlik kararını engellediğinde aday korunur ve eğitim 2 koduyla durur. Puanlanabilen diğer yanıtlar ihlali doğrularsa yapılandırılan geri alma politikası uygulanır.

:::warn
**Geri alma bu koşunun adayını siler.** ForgeLM aday ağırlıkları koşuma özgü bir staging dizinine yazar. Aday, değerlendirmeden ve varsa gereken insan onayından sonra yayınlanır. Geri alma sırasında önceki yayınlanmış model korunur.
:::

Baştan ayırmaya değer iki nokta var; çünkü bunlar en sık yaşanan iki sürpriz:

1. **`evaluation.auto_revert: false` iken** ölçülen eşik ihlali kayda geçer, model korunur ve eğitim `0` ile tamamlanabilir.
2. **Kapı kullanılabilir kanıt elde edemediği için koşuyu durdurursa** model korunur. `2` koduyla sonuçlanan durumlar aşağıda listelenmiştir.

## Karar akışı

```mermaid
flowchart TD
    Start[Eğitim tamamlandı]
    Check{Kayıp, benchmark,<br/>güvenlik ve judge kapıları}
    Enabled{auto_revert: true?}
    OK([Onaya veya tamamlamaya ilerle])
    Kept([Modeli koru ve eşiği kaydet])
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

Boş model yanıtları güvenlik açısından kullanılabilir bir karara engel olursa eğitim `2` koduyla durur ve ağırlıklar korunur. Sınıflandırıcının yüklenememesi veya kararlarının okunamaması gibi diğer güvenlik değerlendirmesi sorunlarında, eğitim kaydı `safety.evaluation_completed: false` ile devam edebilir. Bağımsız `forgelm safety-eval` kullanılabilir karar üretemediğinde `2` koduyla çıkar.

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
4. Silme başarısızsa hatayı günlüğe yazar, `model.revert_failed` olayını kaydeder, iki yolu da sonuçta tutar ve `training.failure` bildirimini gönderir. Elle temizlik gerekebilir.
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
# configs/run.yaml içinde evaluation.auto_revert: true gerektirir —
# Varsayılan (false) ile ölçülmüş eşik ihlali başarısız çıkışı zorunlu kılmaz.
- name: Eğit ve değerlendir
  run: forgelm --config configs/run.yaml
  # 0: başarı, 2: değerlendirme tamamlanamadı, 3: aday geri alındı
```

Exit 3'ten gelen CI başarısızlıkları *beklenen* — kapı bir gerilemeyi yakalamış demektir. Bastırmayın; araştırın.

## Sık hatalar

:::warn
**"Bugün üretime girmek için" otomatik geri almayı kapatmak.** Neredeyse her zaman yanlış karar. Gerçekten göndermeniz gerekiyorsa floor'u tek koşu için açık bir yorumla ve takip issue'sıyla düşürün. Audit log override'ı kaydeder.
:::

:::warn
**Geri alınan adayı tekrar kullanmak.** Başarılı bir geri alma aday dizinini siler. Önceden yayınlanmış model kendi yayın yolunda kalır ve `training.output_dir` altındaki `checkpoint-*` dizinleri kalabilir. İhtiyaç duyduğunuz checkpoint'leri yedekleyin. Kalan checkpoint dizinlerinin saklanmaması gerekiyorsa bunları kendiniz silin.
:::

:::warn
**Her kapı sorunu için aynı çıkış kodunu beklemek.** Varsayılan `auto_revert: false` ile ölçülmüş bir eşik ihlali kaydedilir ve koşu `0` ile tamamlanabilir. Değerlendirme tamamlanamadığı için eğitim durduğunda çıkış `2` olur. `staging_path` korunan adayı gösterir ve `awaiting_approval` değeri `false` olur.
:::

:::tip
**Otomatik geri almayı sabote ederek test edin.** CI kurulumunda bilerek bir floor'u modelinizin geçemeyeceğini bildiğiniz değere düşürün. Otomatik geri almanın tetiklendiğini, webhook'un postaladığını ve olay kaydının yazıldığını teyit edin. Güvenlik ağını test ederken sorunları keşfetmek, gerçek bir gerilemede keşfetmekten daha iyidir.
:::

## Bkz.

- [Benchmark Entegrasyonu](#/evaluation/benchmarks) — floor eşiklerini tanımlar.
- [Llama Guard Güvenliği](#/evaluation/safety) — güvenlik eşiklerini tanımlar.
- [Webhook'lar](#/operations/webhooks) — geri almada bildir.
- [Audit Log](#/compliance/audit-log) — geri alma olaylarının kaydedildiği yer.
