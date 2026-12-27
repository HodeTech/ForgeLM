# Veri Hazırlama Rehberi

> **Kapsam.** Bu sayfa SFT-row şemasını kapsar. Modern veri pipeline'ı
> (DPO/SimPO/KTO/GRPO satır formatları, audit, ham doc'lardan ingest,
> PII / secrets maskeleme, multi-dataset karıştırma) için bkz:
>
> - [Doküman Ingestion Rehberi](../guides/ingestion-tr.md) — `forgelm
>   ingest` ham → JSONL.
> - [Veri Seti Audit Rehberi](../guides/data_audit-tr.md) — `forgelm
>   audit` ön-uçuş kapısı (PII, secrets, near-duplicate, leakage,
>   quality).
> - [Veri Setleri Formatları](../usermanuals/tr/concepts/data-formats.md)
>   — per-trainer format referansı (SFT messages, DPO `chosen` /
>   `rejected`, KTO `completion` + `label`, GRPO yalnız `prompt`).
> - [`forgelm.data.prepare_dataset`](library_api_reference-tr.md#veri-hazırlama)
>   — Python API.

ForgeLM, perde arkasında Hugging Face `datasets` (veri setleri) kütüphanesini kullanır. HF (Hugging Face) platformundaki yüz binlerce veri setine anında bağlanabildiği gibi, gözetimli ince ayar (supervised fine-tuning - SFT) yaparken sizin kendi veri setinizin doğru şekilde işlenmesi için de onu belirli yapısal ilkelere göre formatlamanız gerekir.

## Desteklenen Formatlar

ForgeLM'in veri işlemcisi (data processor), sistemde **Talimat/Yanıt (Instruction/Response)** formatında yapılandırılmış diyalogsal veri kümeleri (dataset) beklemektedir.

Eğer verileri Hugging Face Hub üzerinden yüklüyorsanız (örn. `dataset_name_or_path: "HuggingFaceH4/ultrachat_200k"`), veya `.jsonl` formatında yerel bir (local) test dosyası veriyorsanız, ForgeLM bu diyalogsal/konuşmaya dönük (conversational) sütunları (satır arama işlemi) tarayıp eşlemeye çalışır.

### Algılama Üzerine Şema Desteği (Implicit Schema Support)

Bu kurallar yalnızca metin tabanlı SFT için geçerlidir. `model.multimodal.enabled` değeri `true` olduğunda
`prepare_dataset` metni biçimlendirmez. Bu durumda yapılandırılan görüntü sütunu (varsayılan olarak `image`)
zorunludur ve korunur.

İstem ve yanıtları ayrı sütunlarda tutan SFT verileri için eski formatta şu sütunları kullanın.

| Alan | Zorunlu mu? | Öncelik sırasına göre sütun adları |
| --- | --- | --- |
| Sistem bağlamı | Hayır | `System` |
| Kullanıcı istemi | Evet | `User`, `instruction` |
| Asistan yanıtı | Evet | `Assistant`, `output`, `response` |

Veri setinde `text` sütunu varsa ve `User` ile `messages` sütunlarının ikisi de yoksa ForgeLM, `text` içeriğini
önceden biçimlendirilmiş eksiksiz bir eğitim örneği olarak kabul eder. `instruction`, `output` ve `response`
dahil diğer tüm sütunları yok sayar.

Veri setinizde yalnızca `text` (istem) ve `response` (yanıt) sütunları varsa her ikisini de eğitime dahil etmek
için `text` sütununun adını `instruction` olarak değiştirin.

## Örnek JSONL Yapısı (Yerel Veri)

Eğer sisteme şirketinize ve size özel bir şirket içi model veri aktarımı yapmak istiyorsanız, bunu her satırın birer JSON nesnesi olduğu `.jsonl` dosyası şekline getirebilirsiniz. `.jsonl` yapınızın var olan `dataset_name_or_path` dosyası üzerindeki yoluna (config kısmından) dosyanızın tam adresini (mutlak konumunu) vermeniz yeterli olacaktır.

Aşağıda standart kabul görmüş örnek JSONL yapısı:
```json
{"System": "Sen kodlamada uzman, yardımcı bir Python yapay zeka asistanısın.", "User": "Bir listeyi Python'da nasıl ters çevirebilirim?", "Assistant": "`[::-1]` kullanabilirsin veya listelerdeki `.reverse()` metodundan (method) yardım alabilirsin."}
{"System": "Sen kodlamada uzman, yardımcı bir Python yapay zeka asistanısın.", "User": "Python'da döngü (loop) nedir?", "Assistant": "Döngü (Loop), dizilim veya benzeri işlemlerde belirli işlemleri devamlı tekrarlatarak otomatik işleterek üzerinde dönmek için kullanılır. For ya da While kullanabilirsin."}
```

## Chat Templates (Sohbet Şablonları) ve Otomatik Biçimlendirme
2026 yılı itibarıyla, modern diyalogsal modellerin eğitiminde artık manuel metin biçimlendirmesine (örneğin `[SYSTEM]...[USER]...` yazmaya) gerek yoktur.

ForgeLM, bunun yerine Hugging Face'in `tokenizer.apply_chat_template()` metodunu kullanır. Bu da şu anlama gelir: ForgeLM, eğitmekte olduğunuz modelin mimarisini (ister Llama-3, ister Mistral, Gemma veya Qwen olsun) dinamik olarak anlar ve verilerinizi otomatik olarak **tam olarak o modelin kendi doğal dil bilgisine özgü yapıya** (örneğin `<|im_start|>user\n...<|im_end|>`) göre düzenler.

Bu özellik, sizin hiçbir manuel efor sarf etmenize gerek kalmadan SOTA (En ileri teknoloji) standardında maksimum model uyumluluğu ve eğitim doğruluğu sağlar.

Baz (temel) modelinizin sohbet şablonlarını (chat templates) desteklediğinden emin olun. Desteklemiyorsa, ForgeLM jenerik/standart bir etiket (bounding token) yapısına geri dönecektir.
