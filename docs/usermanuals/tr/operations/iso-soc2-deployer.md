---
title: ISO 27001 / SOC 2 Operatörü
description: Denetim katı cookbook'u — sekiz yaygın soru, bunları yanıtlayan ForgeLM artefaktları ve 93-kontrollü SoA matrisi.
---

# ISO 27001 / SOC 2 Operatörü

> Yazılım ISO 27001 sertifikalı OLAMAZ — yalnız organizasyonlar sertifika alır. ForgeLM, ISO 27001:2022 Annex A kontrolleri ve AICPA SOC 2 Trust Services Criteria ile **uyumludur (aligned)**: ForgeLM'i eğitim pipeline'ınızda çalıştırmak, denetçinin açıkça istediği auditable kanıtları üretir. Bu sayfa navigasyon girişidir; derin cookbook docs ağacında yaşar.

## ForgeLM'in size sağladıkları

ISO / SOC 2 denetçisinin en çok önem verdiği dört sütun, doğrudan ForgeLM kanıtına sahiptir:

1. **Denetim izi** — `audit_log.jsonl` eklemeli bir SHA-256 zinciri ve başlangıç manifesti içerir.
   HMAC için ilk kayıttan itibaren her yazma işleminde ve doğrulamada aynı `FORGELM_AUDIT_SECRET`
   değerini sağlayın. `forgelm verify-audit ./archive/audit_log.jsonl --require-hmac` ile tüm satırları denetleyin.
   Anahtarsız doğrulama zincirin tutarlılığını sınar. Kaynağın kimliğini kanıtlamaz.
   Bu seçenekle anahtar eksikse çıkış kodu `1`, doğrulamada etiket eksik veya hatalıysa `6` olur.
2. **Değişiklik kontrolü** — Article 14 staging gate'i (`forgelm approve` / `reject`) + `human_approval.required/granted/rejected` audit olayları + run başına damgalanmış `config_hash` (per-run manifest sidecar field).
3. **Veri lineage** — `data_provenance.json` (SHA-256 fingerprint + size + mtime, ayrıca **`hf_revision_source` ile derecelendirilmiş** dataset HF Hub commit SHA'sı) + `data_governance_report.json` (collection_method, annotation_process, known_biases, personal_data_included, dpia_completed). Dereceyi SHA'dan önce okuyun: modeli eğiten korpusun kanıtı yalnızca `hf_revision_source: loaded`'dır.
4. **Tedarik zinciri** — Her temel wheel ortamı için CycloneDX 1.5 SBOM ve gecelik `pip-audit` ile `bandit` kontrolleri.

## Sekiz denetim katı sorusu

Derin rehber her birini tam `jq` / CLI komutu + döndürdüğü artefakt ile yanıtlar:

1. "Son 90 gündeki her model promotion için audit trail'i göster" → Her tamamlanmış koşum için `audit_log.jsonl` ve `audit_log.jsonl.manifest.json` dosyalarını aynı değişmez arşivden `./archive` altına salt okunur bağlayın.

   ```bash
   test -s ./archive/audit_log.jsonl.manifest.json && \
     forgelm verify-audit ./archive/audit_log.jsonl --require-hmac && \
     jq 'select(.event == "human_approval.granted")
         | (.timestamp[:19] + "Z" | fromdateiso8601) as $t
         | select($t >= now - 90 * 86400 and $t <= now)' ./archive/audit_log.jsonl
   ```

2. "Bu modeli kim onayladı?" → `training.started` ve `human_approval.granted` olaylarını kimliği doğrulanmış CI ve kimlik sağlayıcı kayıtlarıyla karşılaştırın. Beyana dayalı iki operatör adı tek başına görev ayrılığını kanıtlamaz.
3. "Veri lineage'ını göster" → `data_provenance.json`; `sha256` + `hf_revision` corpus'u pinler — ancak yalnızca `hf_revision_source` `loaded` olduğunda. `unverified`, SHA'nın paket yazılırken yapılan ve yüklemeyle hiçbir bağı olmayan bir Hub sorgusu olduğu anlamına gelir; `unresolved` ise hiçbir SHA alınmadığı ve hiçbir iddiada bulunulmadığı anlamına gelir.
4. "Tedarik zincirini göster" → [İşletim sisteminize ve Python sürümünüze ait envanteri indirin](#/operations/supply-chain) ve beyan edilen lisansları model koşullarından ayrı değerlendirin. Kullandığınız ForgeLM sürümünün kaynak kodu kök dizininde, dağıtım ortamının Python yorumlayıcısıyla `python3 tools/generate_sbom.py` çalıştırın. Wheel paketi bu betiği içermez. `qlora`, `ingestion` ve `eval` bağımlılıkları dahil ek paketlerin lisanslarını ayrıca inceleyin.
5. "Erişim kontrollerini göster" → IdP audit log + `FORGELM_OPERATOR` çapraz referansı.
6. "Şifreleme duruşunu göster" → operatör-tarafı substrate (KMS audit log + `data_governance_report.json`).
7. "Olay müdahalesini göster" → `audit.classifier_load_failed` + F-compliance-110 strict gate.
8. "GDPR Article 15 + 17'ye yanıt verebileceğinizi göster" → `forgelm reverse-pii` + `forgelm purge`.

## Daha fazla okumak için nereye

Aşağıdaki dosyaların tümü toolkit ile birlikte GitHub'da yayımlanır — depoda yer alırlar ama manual görüntüleyicisinin parçası değildirler.

- Derin rehber — tam operatör cookbook'u, on-iki maddelik kurulum checklist'i, yaygın tuzaklar:
  [`iso_soc2_deployer_guide-tr.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/guides/iso_soc2_deployer_guide-tr.md)
- Tam ISO 27001:2022 Annex A kontrol eşlemesi × ForgeLM kanıtı:
  [`iso27001_control_mapping-tr.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/reference/iso27001_control_mapping-tr.md)
- Tam SOC 2 Trust Services Criteria eşlemesi:
  [`soc2_trust_criteria_mapping-tr.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/reference/soc2_trust_criteria_mapping-tr.md)
- Önceden doldurulmuş 93-kontrollü Statement of Applicability matrisi:
  [`statement_of_applicability-tr.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/qms/statement_of_applicability-tr.md)
- Önceden doldurulmuş risk register:
  [`risk_treatment_plan-tr.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/qms/risk_treatment_plan-tr.md)
- Substrate-tarafı şifreleme rehberliği:
  [`encryption_at_rest-tr.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/qms/encryption_at_rest-tr.md)
- Operatör kimliği + secret yönetimi:
  [`access_control-tr.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/qms/access_control-tr.md)
- Olay müdahale runbook'u:
  [`sop_incident_response-tr.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/qms/sop_incident_response-tr.md)
- Değişiklik yönetimi runbook'u:
  [`sop_change_management-tr.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/qms/sop_change_management-tr.md)

## Ayrıca bakınız

- [Audit Log](#/compliance/audit-log) — denetçinin yürüdüğü append-only zincir.
- [Human Oversight](#/compliance/human-oversight) — Article 14 staging gate'i.
- [Tedarik Zinciri](#/operations/supply-chain) — SBOM + pip-audit + bandit operatör yüzeyi.
- [CI/CD Pipeline'ları](#/operations/cicd) — pipeline'ın kanıtı nasıl ürettiği.
