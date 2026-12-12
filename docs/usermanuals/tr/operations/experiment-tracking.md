---
title: Deney Takibi
description: report_to ayarı üzerinden W&B, MLflow ve TensorBoard entegrasyonu.
---

# Deney Takibi

`training.report_to` için `tensorboard` (varsayılan), `wandb`, `mlflow` veya `none` seçin.

## Hızlı örnek

```yaml
training:
  trainer_type: "sft"
  report_to: "wandb"                     # tek değer: tensorboard | wandb | mlflow | none
  run_name: "customer-support-v1.2.0"    # opsiyonel; None ise otomatik üretilir
```

Trainer geri çağrıları metrikleri kayıt ve değerlendirme aralıklarında iletir. Metrik adlarını ve sıklığını takip sisteminden doğrulayın.

## Desteklenen backend'ler

### Weights & Biases (W&B)

```yaml
training:
  report_to: "wandb"
```

Konfigürasyon environment variable'ları üzerinden (nested YAML bloğu yok):

- `WANDB_API_KEY` — auth token'ı (ya da eğitim host'unda bir kez `wandb login` çalıştırın).
- `WANDB_PROJECT` — proje adı.
- `WANDB_ENTITY` — takım / org slug'ı.
- `WANDB_LOG_MODEL` — ara kayıtları yüklemek için `checkpoint`, son model için `end` kullanın.

`pip install 'forgelm[tracking]'` ile kurun. Çevrimiçi eğitimde `WANDB_MODE=offline`, W&B kayıtlarını daha sonra eşitlemek üzere yerelde tutar.

### MLflow

```yaml
training:
  report_to: "mlflow"
```

Konfigürasyon environment variable'ları üzerinden:

- `MLFLOW_TRACKING_URI` — sunucu URL'si (örn. `http://mlflow.internal:5000`).
- `MLFLOW_EXPERIMENT_NAME` — deney adı.
- `MLFLOW_TRACKING_USERNAME` / `MLFLOW_TRACKING_PASSWORD` (ya da `MLFLOW_TRACKING_TOKEN`).

`pip install 'forgelm[tracking-mlflow]'` ile kurun. Yerel veritabanı için örneğin `sqlite:///mlflow.db` veya takip sunucusunun URL'sini açıkça belirtin. [MLflow 3.7 ve sonrası](https://mlflow.org/docs/latest/self-hosting/) yeni depolarda varsayılan olarak SQLite kullanır. ForgeLM veritabanını yönetmez veya MLflow sunucusu başlatmaz.

[MLflow kullanım takibi](https://mlflow.org/docs/latest/community/usage-tracking/) 3.2 sürümünden itibaren ayrı ayarlara sahiptir. İstemciyi ve sunucuyu başlatmadan önce `MLFLOW_DISABLE_TELEMETRY=true` veya `DO_NOT_TRACK=true` ayarlayın. Hugging Face ayarı yalnızca Hugging Face istemcilerini kapsar.

### TensorBoard

```yaml
training:
  report_to: "tensorboard"
```

TensorBoard temel bağımlılıklar arasındadır ve günlükleri yerelde tutar.

### Çevrimdışı eğitim

`--offline` veya `model.offline: true` ile eğitimde webhook gönderimi atlanır. Etkin API hakemi, API öğretmeni, W&B veya MLflow seçilirse komut `1` koduyla çıkar. Kök ayar tüm pipeline aşamaları için geçerlidir. Takip sistemi yerel depolama kullansa bile `none` veya `tensorboard` seçin.

## Koşu adlandırma

```yaml
training:
  run_name: "customer-support-v1-2"     # plain string; null = otomatik üretilir
```

`training.run_name` ForgeLM tarafındaki tek koşu-adlandırma knob'udur. `training.tags:` listesi ve `training.notes:` alanı **yoktur** — tag / note / artifact-upload / artifact-type ayarlarını trainer'ı çağırmadan önce **backend'in kendi environment variable'ları** üzerinden set edin:

```bash
# W&B
export WANDB_TAGS="dpo,qlora,tr,v1.2"
export WANDB_NOTES="dpo_beta 0.1'den 0.15'e çıkarıldı"
export WANDB_LOG_MODEL="checkpoint"   # or "end" — controls artifact upload

# MLflow
export MLFLOW_TAGS='{"trainer":"dpo","quantization":"qlora"}'
```

## Artifact yönetimi

ForgeLM `training.wandb:` veya `training.mlflow:` sub-bloğu **sunmaz**. Artifact yükleme backend environment variable'ları üzerinden konfigüre edilir (`WANDB_LOG_MODEL`, `MLFLOW_TRACKING_URI` + launch wrapper'ınızda per-run logging API'leri) — HF Transformers `Trainer`'ının izlediği aynı yöntem.

Çok büyük checkpoint'ler için W&B/MLflow artifact store'larından çok model registry (HuggingFace Hub) tercih edin. Free tier'lar küçük boyutlarda sınırlanır.

## Koşu karşılaştırma

W&B, MLflow veya TensorBoard üzerinde koşuları adlarına göre karşılaştırın. Trainer tarafından aktarılmayan metrikler için değerlendirme sonuçlarını ayrıca saklayın.

## Sık hatalar

:::warn
W&B ve MLflow kimlik bilgilerini istemcinin ortam değişkenleriyle sağlayın. YAML dosyasına yazmayın.
:::

:::warn
Erişilemeyen takip sistemi eğitimi kesintiye uğratabilir. Koşudan önce bağlantıyı denetleyin.
:::

:::tip
`training.report_to` tek hedef kabul eder. Metrikleri diğer servislere iletmek için seçtiğiniz takip sistemini kullanın.
:::

## Bkz.

- [Konfigürasyon Referansı](#/reference/configuration) — tam `report_to` ve backend ayarları.
- [JSON Çıktı Modu](#/operations/cicd) — kendi takibinize log'ları pipe etmek için.
