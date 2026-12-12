---
title: Tedarik Zinciri
description: ForgeLM SBOM + pip-audit + bandit pipeline'ı için operatör yüzeyi — gecelik ne çalışır, tag başına ne çalışır, artefaktlar nereden alınır.
---

# Tedarik Zinciri

Temel wheel paketinin envanteri için sürüm SBOM dosyasını, bağımlılık ve kaynak taramaları için gecelik kontrolleri kullanın.

## Ne zaman ne çalışır

| Tetikleyici | Araç | Sonuç | Hata politikası |
|---|---|---|---|
| Sürüm etiketi (`v*`) | `tools/generate_sbom.py` | Matrisin her hücresi için bir GitHub sürüm dosyası | Eksik rapor üretim veya ekleme adımını durdurur |
| Gecelik 03:00 UTC | `pip-audit` (`tools/check_pip_audit.py` üzerinden) | Kurulu bağımlılıklara karşı PyPI güvenlik açığı verisi taraması | HIGH/CRITICAL ya da UNKNOWN severity → exit 1 + GitHub issue; MEDIUM → `::warning::`; LOW → sessiz |
| Gecelik 03:00 UTC + CI | `bandit` (`tools/check_bandit.py` üzerinden) | `forgelm/` üzerinde statik güvenlik taraması (`tests/` hariç) | HIGH → exit 1; MEDIUM → `::warning::`; LOW → sessiz |

## SBOM nereden alınır

Sürüm iş akışı 12 işletim sistemi ve Python birleşiminin her biri için CycloneDX 1.5 envanteri üretir.
Her görev temel wheel paketini temiz bir sanal ortama kurar. pip kurulum raporu, ek paketlerden ve test
araçlarından önce çözümlenen çalışma zamanı bağımlılıklarını kaydeder. PyPI yayınının ardından
`release-sboms` tüm dosyaları GitHub sürümüne ekler.

ForgeLM yalnızca `metadata.component` alanında yer alır. `components` listesi paket URL'lerini ve
sürümleri içerir. Mevcutsa arşivin SHA-256 özeti ve beyan edilen lisanslar da eklenir. Eksik veya
belirsiz lisansları elle inceleyin. Model ağırlıkları, veri kümeleri ve bağımlılık grafiği kapsam dışındadır.

```bash
# Set TAG to a release published with the runtime inventory workflow.
gh release download "$TAG" --repo HodeTech/ForgeLM --pattern 'sbom-*.json' --dir "$TAG"
file="$TAG/sbom-ubuntu-latest-py3.11.json"
jq '.metadata.component, .components[]' "$file"
```

[Dependency-Track yüklemesinde](https://docs.dependencytrack.org/usage/cicd/) çok parçalı form kullanın.

```bash
# Use an existing Dependency-Track project UUID.
curl --fail-with-body -H "X-Api-Key: $DT_KEY" \
  -F "project=$DT_PROJECT_UUID" -F "bom=@$file" \
  "$DT_URL/api/v1/bom"
```

`v0.5.5` öncesinde yayın iş akışı SBOM üretmiyordu.
`v0.5.5` ile `v0.11.1` arasındaki sürümlerde (ikisi dahil) geçici Actions dosyaları test araçları dahil koşucunun tüm paketlerini
listeler. Bu dosyalar yalnızca saklama süresi içinde (genellikle 90 gün) indirilebilir. Süresi dolan
kanıtları eksik olarak kaydedin. Yeni bir kurulumda farklı sürümler çözümlenebilir.

```bash
# For v0.5.5 through v0.11.1, find the successful run and set RUN_ID to its databaseId.
gh run list --repo HodeTech/ForgeLM --workflow publish.yml --branch "$TAG" --status success --json databaseId,createdAt
gh run download "$RUN_ID" --repo HodeTech/ForgeLM --name sbom-ubuntu-latest-py3.11 --dir "$TAG"
```

Aynı kurulum raporu ve platform için bileşenler sabittir. Karşılaştırırken `serialNumber` ve
`metadata.timestamp` alanlarını dışarıda bırakın. Etiket tek başına özgün bağımlılık sürümlerini
yeniden üretmez. Sürümler arasında aynı işletim sistemi ve Python sürümünü karşılaştırın. Dağıtım
ortamını belgelemek için o ortamda kaynak dizininden `python3 tools/generate_sbom.py` çalıştırın.
Bu tanılama modu `pip list` ile tüm araçları kapsar ve arşiv özeti ya da lisans bilgisi vermez.

## Gecelik kontrolü lokalde yansıtın

Bir PR push'lamadan önce, ForgeLM'in gecelik dayattığı aynı kontrolü çalıştırın:

```bash
pip install 'forgelm[security]'
pip-audit --strict --format json --output /tmp/pip-audit.json
python3 tools/check_pip_audit.py /tmp/pip-audit.json
```

Exit 0, ForgeLM CI'nın uyguladığı aynı severity politikasının geçtiği anlamına gelir. Exit 1, gecelik ateşlenmeden önce bir HIGH/CRITICAL açığın ya da pip-audit'in severity bildirmediği (UNKNOWN; çoğu bulgu böyledir) bir bulgunun ele alınması gerektiği anlamına gelir.

## Bandit kontrolünü lokalde yansıtın

```bash
pip install 'forgelm[security]'
bandit -r forgelm/ -f json -o /tmp/bandit.json
python3 tools/check_bandit.py /tmp/bandit.json
```

`tests/` hariçtir çünkü test fixture'ları meşru olarak güvensiz desenler kullanır (`assert`, dummy secret'lar). `forgelm/` altındaki production kod kapsamdır.

## Bir CVE kabul edildiğinde ama henüz düzeltilemediğinde

Upstream henüz düzeltmeyi yayınlamadıysa ve CVE'yi operatör-tarafı risk acceptance log'unuzda belgelediyseniz, bir YAML ignore dosyası yazıp `check_pip_audit.py`'ye opt-in `--ignores` flag'i üzerinden geçirin:

```yaml
# your_ignores.yaml
ignores:
  - id: CVE-2026-XXXX
    package: some-pkg
    reason: tek satırlık kısa özet
    threat_model: deployment yüzeyinizin etkilenen API'yi neden açığa çıkarmadığı
    verified_at: '2026-05-21'
    reevaluate_after: her quarter, ya da upstream fix gönderdiğinde
```

```bash
pip-audit --strict --format json --output /tmp/pip-audit.json
python3 tools/check_pip_audit.py /tmp/pip-audit.json --ignores your_ignores.yaml
```

Zorunlu alanlardan birinin (`id`, `package`, `reason`, `threat_model`, `verified_at`, `reevaluate_after`) eksikliği — ya da bir alanın hatalı değer taşıması (boş string, `YYYY-MM-DD` olmayan `verified_at`, ya da string listesi olmayan `aliases`) — gate'in kapalı fail etmesine yol açar; böylece dokümante edilmemiş bir suppression sessizce inemez. Her eşleşme run summary'de `::notice::` annotation olarak loglanır.

ForgeLM **varsayılan proje-seviyesi bir ignore listesi yayınlamaz**. Projenin kendi nightly'si check-in edilmiş bir `tools/pip_audit_ignores.yaml` taşır (proje-içi triage için), ama `check_pip_audit.py` `--ignores` olmadan hiçbir ignore okumaz; bu yüzden tool'u standalone çalıştıran deployer'lar hiçbir şey miras almaz. Her operatör-tarafı suppression kendi risk acceptance log'unuzda dokümante edilir ve quarterly-review yapılır.

## Daha fazla okumak için nereye

- Tam referans (severity politikası, suppression syntax'ı, ilgili ISO/SOC 2 kontrolleri):
  [`supply_chain_security-tr.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/reference/supply_chain_security-tr.md) (GitHub kaynağı).
- Operatör denetim cookbook'u (Q4 SBOM'u yürür, Q5 erişim kontrollerini yürür, Q7 olay müdahalesini yürür):
  [`iso_soc2_deployer_guide-tr.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/guides/iso_soc2_deployer_guide-tr.md) (GitHub kaynağı).
- SBOM emitter kaynağı (pure stdlib, sıfır dep):
  [`tools/generate_sbom.py`](https://github.com/HodeTech/ForgeLM/blob/main/tools/generate_sbom.py) (GitHub kaynağı).

## Ayrıca bakınız

- [ISO 27001 / SOC 2 Operatörü](#/operations/iso-soc2-deployer) — denetim katı cookbook girişi.
- [CI/CD Pipeline'ları](#/operations/cicd) — gecelik + PR-başına kontrollerin indiği yer.
- [Air-gap Ön-cache](#/operations/air-gap) — SBOM determinizmi için bağımlılıkları ön-cache'leme.
