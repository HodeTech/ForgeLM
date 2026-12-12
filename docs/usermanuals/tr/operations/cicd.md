---
title: CI/CD Hatları
description: ForgeLM'i öngörülebilir exit kodlarıyla GitHub Actions, GitLab CI veya Jenkins'e bağlayın.
---

# CI/CD Hatları

ForgeLM, CI/CD hattının bir adımı olarak temiz şekilde yerleşmek üzere tasarlandı. Her komutun öngörülebilir bir exit kodu, her çıktının yapılandırılmış bir formatı (JSON veya JSONL) ve her kapının net bir verdict'i var — arada gri bölge yok. Aynı exit-kod kontratı; terminalden, notebook'tan veya bir orchestrator'dan çalıştırsanız da geçerli.

## Exit-kod kontratı

| Exit | Anlamı | CI ne yapmalı |
|---|---|---|
| `0` | Başarı | Artifact'ları terfi ettir |
| `1` | Konfigürasyon hatası | Hızlıca başarısız ol; YAML'ı düzelt, sonra dene |
| `2` | Çalışma zamanı hatası veya kullanılabilir değerlendirme kanıtı yok | Günlüğü ve değerlendirme raporunu incele |
| `3` | Ölçülmüş eşik ihlali yayımı durdurdu | İhlali incele. Silme sonucunu `reverted` alanından oku |
| `4` | İnsan onayı bekliyor | Hattı askıya al; reviewer'ı tetikle |
| `5` | Sihirbaz iptal edildi — config üretilmedi | Hata değil; terfi ettirilecek bir şey yok |
| `6` | Bütünlük hatası — bir artefakt okundu ve hash karşılaştırması uyuşmadı | Yüksek sesle başarısız ol; artefakt sahibini çağır. Körlemesine terfi ettirme veya yeniden deneme |

Genel aralık `0`–`6`'dır. Pipeline'ınızın `case` bloğu eski 0–4 tablosuna göre yazıldıysa `5` ve `6` için dal ekleyin — özellikle `6` güvenlikle ilgili olandır ("bu artefakt imzalandıktan sonra değiştirildi") ve asla genel bir default'a düşmemelidir. Tam kontrat için [Exit Kodları](#/reference/exit-codes).

## GitHub Actions

Eksiksiz bir hat:

```yaml
# .github/workflows/train.yml
name: Eğit ve değerlendir

on:
  push:
    branches: [main]
    paths:
      - "configs/**"
      - "data/**.jsonl"
  workflow_dispatch:

jobs:
  audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
      - uses: actions/setup-python@v6
        with: { python-version: "3.11" }
      - run: pip install 'forgelm[ingestion]'
      - name: Veri denetimi
        run: |
          forgelm audit data/train.jsonl --output-format json > audit.json
          jq -e '.success == true and (.pii_severity.by_tier | .critical == 0 and .high == 0)' audit.json

  train:
    needs: audit
    runs-on: gpu-runner                    # CUDA'lı self-hosted
    steps:
      - uses: actions/checkout@v5
      - run: pip install forgelm
      - name: Config doğrula
        run: forgelm --config configs/run.yaml --dry-run
      - name: VRAM fit-check
        run: forgelm --config configs/run.yaml --fit-check
      - name: Eğit
        run: forgelm --config configs/run.yaml
      - name: Artifact'ları yükle
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: training-artifacts
          path: checkpoints/run/
```

Artifact upload'taki `if: always()` önemli — başarısızlıkta bile audit log ve kısmi artifact'lar değerli.

## GitLab CI

`FORGELM_AUDIT_SECRET` değerini hem `train` hem `deploy` işine erişilebilir tek bir maskeli GitLab CI/CD değişkeni olarak tanımlayın. Eğitim bu değerle denetim günlüğünü imzalar. Dağıtım, `verify-audit --require-hmac` ve onay için aynı değeri kullanır.

Pipeline'ın başarılı sayılması için manuel `deploy` işi tamamlanıp başarılı olmalıdır. Sonraki bir adım başarısız olsa bile bu iş güncellenen çalışma dizinini yükler. Böylece model dosyaları ve onay kaydı saklanır.

Aynı kalıcı dizini iki runner'da da aynı mutlak yola bağlayın ve `FORGELM_RUN_ROOT` değerini bu yol olarak ayarlayın. `configs/run.yaml` dosyasında `training.output_dir: checkpoints/run`, varsayılan `final_model_dir: final_model` ve yerel eğitim girdileri için mutlak yollar kullanın. Her eğitim işi paylaşılan dizinde ayrı bir çalışma alanı kullanır.

Dağıtım yeniden denendiğinde paylaşılan dizindeki imzalı denetim günlüğü okunur. Kaydedilmiş onay tekrar kullanılır ve yayımlanan model doğrulanır. Hâlâ bekleyen bir çalışma normal onay akışından geçer. Yeniden deneme süresi boyunca paylaşılan çalışma alanını saklayın. İş artefaktlarını inceleme için anlık kopya olarak kullanın.

```yaml
# .gitlab-ci.yml
stages:
  - audit
  - train
  - deploy

audit:
  stage: audit
  image: python:3.11
  before_script:
    - apt-get update
    - apt-get install -y --no-install-recommends jq
    - pip install 'forgelm[ingestion]'
  script:
    - forgelm audit data/train.jsonl --output-format json > audit.json
    - jq -e '.success == true and (.pii_severity.by_tier | .critical == 0 and .high == 0)' audit.json

train:
  stage: train
  tags: [gpu]
  script:
    - |
      set -e
      : "${FORGELM_AUDIT_SECRET:?Set FORGELM_AUDIT_SECRET in GitLab CI/CD variables}"
      : "${FORGELM_RUN_ROOT:?Mount the shared ForgeLM run directory}"
      pip install forgelm
      workspace="$FORGELM_RUN_ROOT/$CI_PROJECT_ID/$CI_PIPELINE_ID/$CI_JOB_ID"
      mkdir -p "$workspace"
      printf '%s\n' "$CI_JOB_ID" > training-job-id.txt
      cd "$workspace"
      forgelm --config "$CI_PROJECT_DIR/configs/run.yaml" --dry-run
      forgelm --config "$CI_PROJECT_DIR/configs/run.yaml" --fit-check
      forgelm --config "$CI_PROJECT_DIR/configs/run.yaml" --output-format json > "$CI_PROJECT_DIR/training-result.json"
  allow_failure:
    exit_codes: [4]
  after_script:
    - |
      source_run="$FORGELM_RUN_ROOT/$CI_PROJECT_ID/$CI_PIPELINE_ID/$CI_JOB_ID/checkpoints/run"
      if [ -d "$source_run" ]; then
        mkdir -p training-evidence
        cp -a "$source_run" training-evidence/run
      fi
  artifacts:
    paths:
      - training-job-id.txt
      - training-result.json
      - training-evidence/run/
    when: always

deploy:
  stage: deploy
  image: python:3.11
  tags: [gpu]
  needs: [train]
  when: manual
  allow_failure: false
  resource_group: "forgelm-$CI_PIPELINE_ID"
  before_script:
    - apt-get update
    - apt-get install -y --no-install-recommends jq
    - pip install forgelm
  script:
    - |
      set -e
      : "${FORGELM_RUN_ROOT:?Mount the shared ForgeLM run directory}"
      train_job_id=$(cat training-job-id.txt)
      case "$train_job_id" in
        ''|*[!0-9]*) exit 1 ;;
      esac
      run_dir="$FORGELM_RUN_ROOT/$CI_PROJECT_ID/$CI_PIPELINE_ID/$train_job_id/checkpoints/run"
      model_path="$run_dir/final_model"
      forgelm verify-audit "$run_dir/audit_log.jsonl" --require-hmac
      jq -e '.success == true' training-result.json > /dev/null
      if jq -e '.awaiting_approval == true' training-result.json > /dev/null; then
        run_id=$(jq -er '.run_id | strings | select(length > 0)' training-result.json)
        decision=$(forgelm approvals --show "$run_id" --output-dir "$run_dir" --output-format json)
        status=$(printf '%s\n' "$decision" | jq -er --arg run_id "$run_id" \
          'select(.success == true and .run_id == $run_id and .corrupted != true) | .status')
        case "$status" in
          granted) ;;
          pending)
            pending=$(forgelm approvals --pending --output-dir "$run_dir" --output-format json)
            staging_path=$(printf '%s\n' "$pending" | jq -er --arg run_id "$run_id" \
              'select(.success == true) | [.pending[] | select(.run_id == $run_id and .staging_exists == true)]
               | select(length == 1) | .[0].staging_path | strings | select(length > 0)')
            test "$staging_path" = "$model_path.staging.$run_id"
            forgelm verify-integrity "$staging_path"
            approval=$(forgelm approve "$run_id" --output-dir "$run_dir" --output-format json)
            printf '%s\n' "$approval" | jq -e --arg run_id "$run_id" --arg path "$model_path" \
              '.success == true and .run_id == $run_id and .final_model_path == $path' > /dev/null
            ;;
          *) exit 1 ;;
        esac
      else
        jq -e --arg path "$model_path" \
          '.awaiting_approval == false and .final_model_path == $path' training-result.json > /dev/null
      fi
      forgelm verify-integrity "$model_path"
      ./scripts/promote-to-prod.sh "$model_path"
  after_script:
    - |
      train_job_id=$(cat training-job-id.txt)
      case "$train_job_id" in
        ''|*[!0-9]*) exit 1 ;;
      esac
      source_run="$FORGELM_RUN_ROOT/$CI_PROJECT_ID/$CI_PIPELINE_ID/$train_job_id/checkpoints/run"
      if [ -d "$source_run" ]; then
        mkdir -p deploy-evidence
        cp -a "$source_run" deploy-evidence/run
      fi
  artifacts:
    when: always
    paths:
      - deploy-evidence/run/
```

## Jenkins

```groovy
pipeline {
  agent any
  stages {
    stage('Audit') {
      steps {
        sh '''set -e
forgelm audit data/train.jsonl --output-format json > audit.json
jq -e '.success == true and (.pii_severity.by_tier | .critical == 0 and .high == 0)' audit.json
'''
      }
    }
    stage('Train') {
      agent { label 'gpu' }
      steps {
        sh 'forgelm --config configs/run.yaml --dry-run'
        sh 'forgelm --config configs/run.yaml --fit-check'
        sh 'forgelm --config configs/run.yaml'
      }
      post {
        always {
          archiveArtifacts artifacts: 'checkpoints/run/**'
        }
      }
    }
  }
}
```

## JSON çıktı modu

Tek aşamalı bir eğitim koşusunda (`pipeline:` içermeyen config), sonuç zarfındaki `success` alanı boolean türündedir:

```shell
$ forgelm --config configs/run.yaml --output-format json | jq '.success'
true
```

JSON zarfı stdout'a gider; okunabilir loglar stderr'de düz metin olarak kalır.
JSON modu WARNING altındaki logları bastırır ve log olaylarını stdout'a kopyalamaz.
Tüm alanlar için [JSON çıktı şemaları](#/reference/json-output) sayfasına bakın.

`.success` değerini yazdırmak bir CI kontrolü değildir: `jq`, `false` için de normalde 0 ile çıkar.
Başka bir komut üzerine yazmadan önce ForgeLM ve `jq` sonuçlarını `PIPESTATUS` ile ayrı yakalayın.
Yalnızca ForgeLM'in 4 ile çıkması onay beklendiğini gösterir; `jq` boş girdide de 4 ile çıkabilir.
ForgeLM'in sıfır dışındaki kodlarını koruyun. ForgeLM 0 ile çıkıp JSON doğrulaması başarısızsa bu betik 1 ile çıkar.
ForgeLM sözleşmesi için [Çıkış Kodları](#/reference/exit-codes) sayfasına bakın.

```bash
set -o pipefail
command_status=(0 0)
forgelm --config configs/run.yaml --output-format json \
  | jq -e '.success == true' || command_status=("${PIPESTATUS[@]}")
forgelm_status=${command_status[0]}
json_status=${command_status[1]}
if [ "$forgelm_status" -eq 4 ]; then
  printf 'Awaiting human approval\n' >&2
  exit 4
elif [ "$forgelm_status" -ne 0 ]; then
  exit "$forgelm_status"
elif [ "$json_status" -ne 0 ]; then
  printf 'JSON validation failed (jq exit %s)\n' "$json_status" >&2
  exit 1
fi
exit 0
```

`pipeline:` içeren config, üst düzey `success` yerine `final_status` taşıyan bir pipeline durumu üretir.
Çok aşamalı bir koşuda `completed` şartını arayın;
`stopped_at_stage` ve `gated_pending_approval` başarılı sayılmamalıdır:

```bash
set -o pipefail
command_status=(0 0)
forgelm --config configs/pipeline.yaml --output-format json \
  | jq -e '.final_status == "completed"' || command_status=("${PIPESTATUS[@]}")
forgelm_status=${command_status[0]}
json_status=${command_status[1]}
if [ "$forgelm_status" -eq 4 ]; then
  printf 'Awaiting human approval\n' >&2
  exit 4
elif [ "$forgelm_status" -ne 0 ]; then
  exit "$forgelm_status"
elif [ "$json_status" -ne 0 ]; then
  printf 'JSON validation failed (jq exit %s)\n' "$json_status" >&2
  exit 1
fi
exit 0
```

Bilinen sınırlama: eğitim ve pipeline koşuları, zarftan önce JSON olmayan kütüphane çıktısı yazabilir
([#412](https://github.com/HodeTech/ForgeLM/issues/412)). Örnekler temiz JSON stdout gerektirir;
JSON ayrıştırma hatası CI adımını başarısız kılmalıdır.

## Model cache

Model indirme taze CI koşusunun en yavaş kısmıdır. Cache'leyin:

```yaml
# GitHub Actions
- uses: actions/cache@v4
  with:
    path: ~/.cache/huggingface
    key: hf-${{ runner.os }}-${{ hashFiles('configs/**.yaml') }}
```

Çoklu-runner kurulumunda cache'i paylaşımlı depolamaya (S3, NFS) yönlendirin; tüm runner'lar paylaşır.

## Eşzamanlılık kontrolü

Çoğu proje eğitimi paralel değil seri koşturur — aynı GPU'da paralel iş OOM'a yol açar. Concurrency kullanın:

```yaml
# GitHub Actions
concurrency:
  group: training-${{ github.ref }}
  cancel-in-progress: false              # iptal etme; sıraya al
```

## Self-hosted GPU runner'ları

GitHub Actions için self-hosted GPU:

1. GitHub runner'ı GPU host'a kurun.
2. Etiketleyin: `self-hosted, linux, x64, gpu`.
3. Job'ta referans verin: `runs-on: [self-hosted, gpu]`.

ForgeLM, runner'ı CUDA, Python ve önceden kurulu extra'larla kurmak için bir `Dockerfile.runner` referansı yayınlar.

## Sık hatalar

:::warn
**Exit kodları bastırmak.** `forgelm ... || true` kapı kontratının tüm amacını yok eder. Gerçekten devam etmeniz gerekiyorsa exit koduna göre dallanın.
:::

:::warn
**Audit ve eğitimi aynı runner'da çalıştırmak.** Audit CPU-only; eğitim GPU ister. Önce ucuz runner'da audit çalıştırın, audit geçerse pahalı GPU runner'da eğitin. Veride bug olduğunda GPU zamanı boşa harcanmaz.
:::

:::warn
**Başarısızlıkta artifact yüklememek.** Bir koşu başarısız olduğunda audit log en değerli kanıttır. Her zaman artifact upload'lara `if: always()` (GitHub) / `when: always` (GitLab) koyun.
:::

:::tip
Gece eğitimleri için otomatik geri alma + Slack webhook konfigüre edin. Sabah ya terfi etmiş bir modele ya da net bir olay raporuna uyanırsınız — asla "bilmiyorum, sabah 3'te bozuldu" gizemine değil.
:::

## Bkz.

- [Exit Kodları](#/reference/exit-codes) — CI'nın dayandığı kontrat.
- [Webhook'lar](#/operations/webhooks) — Slack/Teams bildirimleri.
- [Otomatik Geri Alma](#/evaluation/auto-revert) — exit 3'ü tetikleyen.
