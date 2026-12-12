# Dağıtık Eğitim Rehberi (Çoklu GPU)

ForgeLM, **DeepSpeed** ve **PyTorch FSDP** aracılığıyla çoklu GPU dağıtık eğitimi destekler. Bu sayede daha büyük modeller (30B+ parametre) eğitilebilir veya eğitim birden fazla GPU'da önemli ölçüde hızlandırılabilir.

## Ön Koşullar

```bash
# DeepSpeed
pip install 'forgelm[distributed]'

# FSDP, PyTorch'un içinde yerleşiktir — ek kurulum gerekmez
```

## Hızlı Başlangıç

### DeepSpeed ZeRO-2 (Önerilen Başlangıç Noktası)

```yaml
# my_config.yaml
distributed:
  strategy: "deepspeed"
  deepspeed_config: "zero2"
```

`torchrun` ile başlatma:
```bash
torchrun --nproc_per_node=4 -m forgelm.cli --config my_config.yaml
```

Veya `accelerate` ile:
```bash
accelerate launch --num_processes=4 -m forgelm.cli --config my_config.yaml
```

### FSDP Full Shard

```yaml
distributed:
  strategy: "fsdp"
  fsdp_strategy: "full_shard"
  fsdp_auto_wrap: true
```

```bash
torchrun --nproc_per_node=4 -m forgelm.cli --config my_config.yaml
```

---

## DeepSpeed Yapılandırması

ForgeLM'in wheel paketinde ve Docker derlemesinde üç ön ayar bulunur. `strategy: deepspeed` seçildiğinde
`deepspeed_config` verilmezse `zero2` kullanılır. Ön ayar adlarında paket içindeki dosya önceliklidir.
Özel ayarlar için JSON dosyasının yolunu açıkça belirtin. ForgeLM yalnızca pakette ilgili dosya eksikse
çalışma dizinindeki `configs/deepspeed/<ad>.json` dosyasına bakar ve o dosyayı kullanırsa uyarı verir.

Yükseltme sırasında eski `configs/deepspeed/zero2.json`, `configs/deepspeed/zero3.json` ve
`configs/deepspeed/zero3_offload.json` yollarını sırasıyla `zero2`, `zero3` ve `zero3_offload` ile değiştirin.
Bu yollarda dosya yoksa ForgeLM uyarı vererek paketteki ön ayarı kullanır. Açıkça seçilen mevcut dosya
önceliklidir. Geçersiz JSON, `NaN` ve sonsuz sayılar yapılandırma hatasıdır.

Modeli yüklemeden önce dosyanın bulunabildiğini ve JSON yapısını `python -m forgelm --config my_config.yaml --dry-run`
ile denetleyin. Eğitim için Windows dışındaki desteklenen bir sistemde `distributed` ek paketiyle DeepSpeed kurun.

### Ön Ayarlar (Presets)

| Ön Ayar | ZeRO Aşaması | Offload | En Uygun |
|---------|-------------|---------|----------|
| `zero2` | 2 | Hayır | 2-4 GPU'da 7B-13B modeller |
| `zero3` | 3 | Hayır | 13B-30B modeller, parametrelerin GPU'lar arasında bölünmesi |
| `zero3_offload` | 3 | optimizer state + parametreler → CPU | 30B-70B modeller, sınırlı VRAM, yeterli CPU RAM |

### Kullanım

```yaml
distributed:
  strategy: "deepspeed"
  deepspeed_config: "./my_ds_config.json"  # Kendi JSON'unuzun yolu (her kurulumda çalışır)
  # deepspeed_config: "zero2"       # Paketteki varsayılan ön ayar
```

### ZeRO Aşama Karşılaştırması

**ZeRO-2** (Optimizer + Gradient Bölümleme):
- Optimizer durumlarını ve gradyanları GPU'lar arasında böler
- Her GPU, model parametrelerinin tam bir kopyasını tutar
- Bellek tasarrufu ve iletişim yükü arasında iyi denge
- QLoRA (4-bit) ile iyi çalışır

**ZeRO-3** (Tam Parametre Bölümleme):
- Her şeyi böler: optimizer, gradyanlar VE parametreler
- Hiçbir GPU'nun tam modeli tutması gerekmez
- En yüksek bellek tasarrufu — çok daha büyük modeller eğitilebilir
- Daha yüksek iletişim yükü
- **Uyarı**: QLoRA (4-bit kuantizasyon) ile bilinen uyumluluk sorunları var

**ZeRO-3 + CPU Offload**:
- ZeRO-3 ile aynı, artı optimizer ve parametreleri CPU RAM'e aktarır
- Eğitim hızı pahasına GPU bellek tasarrufunu maksimize eder
- GPU VRAM darboğaz olduğunda ama CPU RAM yeterli olduğunda faydalı

### Custom DeepSpeed Config

Kendi JSON dosyanızı oluşturun.  HuggingFace Trainer'ın `"auto"`
değerleri ForgeLM YAML config'inizden çözmesini istiyorsanız o şekilde
bırakın:

```json
{
  "zero_optimization": {
    "stage": 2,
    "overlap_comm": true,
    "contiguous_gradients": true
  },
  "train_batch_size": "auto",
  "train_micro_batch_size_per_gpu": "auto",
  "gradient_accumulation_steps": "auto",
  "gradient_clipping": "auto"
}
```

---

## FSDP Yapılandırması

PyTorch Fully Sharded Data Parallel (FSDP), DeepSpeed'e alternatif olarak PyTorch'un içinde yerleşik bir çözümdür.

### Stratejiler

| Strateji | Açıklama | Bellek Tasarrufu |
|----------|----------|-----------------|
| `full_shard` | Parametreleri, gradyanları ve optimizer durumlarını böl | En Yüksek |
| `shard_grad_op` | Yalnızca gradyanları ve optimizer durumlarını böl | Orta |

`hybrid_shard` ve `no_shard` **kabul edilmez**: `fsdp_strategy` `full_shard` ya da `shard_grad_op` olmalıdır. ForgeLM'in gerektirdiği transformers 5.10 ve sonrası varsayılan olarak FSDP2 çalıştırır ve FSDP2 bu ikisini de desteklemez: eskiden `--dry-run`'ı geçip model yüklendikten sonra exit 2 ile (`fsdp=hybrid_shard is only available with FSDP1`) patlıyorlardı, şimdi doğrulamada exit 1 ile reddediliyorlar.

### Kullanım

```yaml
distributed:
  strategy: "fsdp"
  fsdp_strategy: "full_shard"
  fsdp_auto_wrap: true  # false selects NO_WRAP
  fsdp_offload: false                     # Offload parameters AND gradients (between forward/backward) to CPU
  # fsdp_backward_prefetch is a legacy FSDP1 option
  fsdp_state_dict_type: "FULL_STATE_DICT" # State dict handling
```

ForgeLM, Accelerate 1.10.1 veya üzeriyle FSDP2 kullanır. `full_shard` ileri geçişten sonra parametreleri
yeniden böler. `shard_grad_op` geri geçişe kadar parametreleri bir arada tutar. `fsdp_auto_wrap: false`
ile `NO_WRAP` seçilir. FSDP2 ön getirmeyi kendi yönetir. `fsdp_backward_prefetch` belirtirseniz uyarı alırsınız.

### FSDP'yi DeepSpeed yerine ne zaman seçmeli

- **FSDP**: Native PyTorch, ekstra bağımlılık yok, daha basit kurulum,
  çoğu use-case için iyi.
- **DeepSpeed**: Daha çok özellik (ZeRO-Infinity, NVMe offload), çok
  büyük modeller için daha iyi optimizasyon, 70B+ parametre eğitiminde
  daha çok savaş tecrübesi.

---

## Uyumluluk Notları

### QLoRA + Dağıtık

| Kombinasyon | Durum | Notlar |
|------------|-------|--------|
| QLoRA + ZeRO-2 | Çalışır | Çoklu GPU QLoRA için önerilir |
| QLoRA + ZeRO-3 | Kararsız | bitsandbytes + parametre bölümleme ile bilinen sorunlar |
| QLoRA + FSDP full_shard | Deneysel | Özel PEFT/FSDP entegrasyon bayrakları gerekebilir |
| QLoRA + FSDP shard_grad_op | Çalışır | ZeRO-2 seviyesi bölümlemeye benzer |

### Arka Uç Uyumluluğu

| Arka Uç | Çoklu GPU | Notlar |
|---------|-----------|--------|
| `transformers` | Evet | Tam DeepSpeed ve FSDP desteği |
| `unsloth` | Hayır | Yalnızca tek GPU — dağıtık config ayarlanırsa ForgeLM uyarı verir |

### LoRA + Dağıtık

LoRA/DoRA adapter'ları hem DeepSpeed hem FSDP ile iyi çalışır.
Adapter'lar bölümlenmenin overhead'ini önemsiz kılacak kadar küçükken,
dondurulmuş base-model parametreleri bölümlenmeden ciddi yarar görür.

---

## Çok Düğümlü Eğitim

Birden fazla makine üzerinde eğitim için `torchrun`'ı düğüm
yapılandırmasıyla kullanın:

```bash
# Düğüm 0 (master)
torchrun \
  --nproc_per_node=4 \
  --nnodes=2 \
  --node_rank=0 \
  --master_addr=192.168.1.100 \
  --master_port=29500 \
  -m forgelm.cli --config my_config.yaml

# Düğüm 1
torchrun \
  --nproc_per_node=4 \
  --nnodes=2 \
  --node_rank=1 \
  --master_addr=192.168.1.100 \
  --master_port=29500 \
  -m forgelm.cli --config my_config.yaml
```

---

## Docker + Çoklu GPU

```bash
docker build --build-arg INSTALL_DISTRIBUTED=true -t forgelm:distributed .
docker run --rm --gpus all --shm-size=16g --entrypoint torchrun \
  -v "$PWD:/workspace" forgelm:distributed \
  --nproc_per_node=4 -m forgelm.cli --config /workspace/my_config.yaml
```

> **Not**: `--shm-size=16g` çoklu GPU eğitimi için önemlidir. PyTorch, süreçler arası iletişim için paylaşılan bellek kullanır ve Docker'ın varsayılan paylaşılan belleği (64MB) yetersizdir.

---

## Sorun Giderme

### "CUDA out of memory"
- ZeRO-3 veya CPU offload'lu ZeRO-3 deneyin
- `per_device_train_batch_size` değerini düşürün
- Efektif batch boyutunu korumak için `gradient_accumulation_steps` değerini artırın

### "NCCL error" veya "timeout"
- Tüm GPU'ların görünür olduğunu doğrulayın: `nvidia-smi`
- Tanı için `NCCL_DEBUG=INFO` ortam değişkenini kontrol edin
- Zaman aşımını artırın: `export NCCL_TIMEOUT=1800`

### "DeepSpeed not found"
```bash
pip install forgelm[distributed]
```

### ZeRO-3 ile yavaş eğitim
- ZeRO-3 daha yüksek iletişim yüküne sahiptir — bu beklenen bir durumdur
- Model GPU belleğine sığıyorsa ZeRO-2'yi değerlendirin
- DeepSpeed yapılandırmasında `overlap_comm: true` etkinleştirin (ön ayarlarda varsayılan)
