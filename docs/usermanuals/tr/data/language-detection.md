---
title: Dil Tespiti
description: Her veri bölümünün örnekleminde en sık görülen dil kodlarını yorumlayın.
---

# Dil Tespiti

> [Veri Kümesi Denetimi](#/data/audit) **her veri bölümünden** metin içeren en fazla 200 satır seçer. Seçilen her metnin ilk 512 karakterini kullanır.

## Raporu okuma

`train.jsonl` dosyasını içeren bir dizinde eğitim bölümünün sonuçlarını şu komutlarla inceleyebilirsiniz.

```shell
forgelm audit data/ --output audit
jq '.splits.train.languages_top3' audit/data_audit_report.json
```

```json
[
  {"code": "tr", "count": 180},
  {"code": "en", "count": 15},
  {"code": "unknown", "count": 5}
]
```

`languages_top3` listesindeki her kayıt dil kodunu (`code`) ve örneklemde bu sonucu veren satır sayısını (`count`) gösterir. Bu örnekte 15 satırın dili İngilizce olarak belirlenmiştir. Rapor yalnızca en sık görülen üç sonucu gösterdiğinden sayıların toplamı örneklem büyüklüğünden az olabilir. Metin içermeyen bölümlerde `languages_top3` alanı bulunmaz.

Dil özeti tek tek satırları göstermez ve tespit edilen dili beklenen bir dille karşılaştırmaz.

## `unknown` sonucunu yorumlama

ForgeLM, 20 karakterden kısa metinleri dil tespiti yapmadan `unknown` olarak sayar. Dili belirlemeye yetecek ipucu taşımayan metinler de `unknown` sonucunu verebilir.

ForgeLM, en az 20 karakter içeren metinler için [`langdetect`](https://github.com/Mimino666/langdetect) kullanır. Bu kütüphane, Nakatani Shuyo'nun `language-detection` kütüphanesinin Python uyarlamasıdır ve 55 dili destekler. ForgeLM bu kütüphaneyi içe aktaramazsa örneklemdeki metinleri yine `unknown` olarak sayar. Bölüm ve işçi sayısı kaç olursa olsun her denetimde yalnızca bir kez kurulum uyarısı verir. İsteğe bağlı bağımlılığı kurup denetimi yeniden çalıştırın.

```shell
pip install 'forgelm[ingestion]'
```

`langdetect` isteğe bağlıdır. Python 3'te `forgelm[ingestion]` kurulurken pip, 1.0.9 sürümünü [PyPI'deki kaynak dağıtımından](https://pypi.org/project/langdetect/1.0.9/#files) derler.
