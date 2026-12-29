# Yargıtay Research Skill

Adalet Bakanlığı Bedesten servisindeki Yargıtay kararları üzerinde kapsamlı, iteratif ve doğrulanabilir
içtihat araştırması yapmayı agent'a öğreten taşınabilir bir Agent Skill.

Güncel istemci sürümü: **2.1.1**

Bu proje bir karar listesi veya hukuk yorumu servisi değildir. Skill araştırma
stratejisini tanımlar; beraberindeki Python istemcisi yalnızca resmî kaynaktan
arama sonuçlarını ve karar tam metinlerini güvenilir, makinece okunabilir şekilde
getirir.

## Neden bu skill var?

AI modelleri ve ikincil hukuk kaynakları bazen son derece inandırıcı görünen
fakat yanlış E/K numaraları, hatalı olay özetleri veya karar metninde bulunmayan
sözde alıntılar üretebilir. Bu skill, Yargıtay'a atfedilecek her kararı resmî
karar bankasında bulmayı, tam metnini doğrulamayı ve yalnız bundan sonra hukuki
analizde kullanmayı amaçlar.

## Agent için kurulum

Bu GitHub reposunun kök URL'sini ChatGPT Work, Codex, Claude Code veya Agent
Skills destekleyen başka bir agent'a verip şunu söyleyin:

```text
Bu repodaki Yargıtay araştırma skill'ini kur ve Yargıtay araştırmalarında kullan.
```

Agent, dağıtılabilir skill'i `skills/yargitay-research/` altında bulmalıdır.
Kurarken bu klasörü içeriğiyle birlikte korumalı ve `SKILL.md` dosyasını giriş
noktası olarak kullanmalıdır. Root README, testler ve CI skill paketine dahil
değildir.

Manuel kurulum gerekiyorsa `skills/yargitay-research/` klasörünü agent
ortamınızın skill dizinine kopyalayın.

## Temel güvence

Skill şu kaynak politikasını uygular:

- Model hafızası, kullanıcı tarafından verilen künye ve ikincil hukuk siteleri
  yalnızca araştırma ipucudur.
- Bir kararın hukuki sonucu veya gerekçesi, resmî kaynaktan kararın tam metni alınmadan
  kullanılmaz.
- Resmî kaynaktan doğrulanamayan karar emsal olarak sunulmaz; doğrulama sorunu
  açıkça belirtilir.
- Kararın söylediği husus, kararlar arasından çıkarılan eğilim ve agent'ın somut
  olaya ilişkin değerlendirmesi birbirinden ayrılır.

## Gereksinimler

- Python 3.10 veya üzeri
- Kodun çalıştığı ortamdan https://bedesten.adalet.gov.tr adresine HTTPS erişimi

### ChatGPT Web ve Claude Web

Sohbette web araması açık olsa bile Python ortamının ağ izni ayrı olabilir.
Kurulumu aynı oturumda health komutuyla sınayın. Claude'da Settings → Capabilities
altında kod çalıştırma ve Allow network egress ayarlarını kontrol edin.
Alan adı listesi varsa yalnız bedesten.adalet.gov.tr yeterlidir. Kurumsal
hesaplarda bu ayarı yönetici belirleyebilir. proxy_access_denied, vekil
sunucunun bağlantıyı engellediğini belirtir. Bu durumda arama gerçekleşmez.

[Claude ağ ayarları](https://support.claude.com/en/articles/12111783-create-and-edit-files-with-claude)
· [ChatGPT Work erişimi](https://help.openai.com/en/articles/20001275-agentic-tools-in-chatgpt)

Harici Python paketi gerekmez. MCP, tarayıcı otomasyonu, veritabanı ve LLM API
bağımlılığı yoktur.

## Künye ve alıntı doğrulama

`skills/yargitay-research/` dizininden çalıştırın.

```bash
python scripts/yargitay.py verify --chamber "3. Hukuk Dairesi" --esas 2024/186 --karar 2025/259
python scripts/yargitay.py verify --chamber "3. Hukuk Dairesi" --esas 2024/186 --karar 2025/259 --date 15.01.2025 --document-id 1121288500 --quote "whatsapp yazışmalarında dava konusu paraların borç olarak gönderildiğine dair" --include-text
```

Daire, Esas ve Karar zorunludur. Tarih, sayısal Bedesten belge kimliği ve alıntı isteğe bağlıdır.
`verify` tam metni yeniden alır ve diskteki karar önbelleğini kullanmaz.
Alıntı yerelde karşılaştırılır. Büyük harfler ve noktalama korunur, ardışık boşluklar
ve satır sonları tek boşluk sayılır. Komut satırı geçmişine hassas metin yazmayın.
`--include-text` tam metni aynı yanıta ekler.

| status | Anlamı |
|---|---|
| VERIFIED | Başlık, tarih ve istenen ek kontroller eşleşti. |
| MISMATCH | Adayın metni, üst verisi veya verilen künye alanlarından biri çelişiyor. |
| QUOTE_NOT_FOUND | Künye eşleşti, verilen ifade birebir bulunamadı. |
| NOT_FOUND | Yapılan aramalarda tam künye bulunamadı. |
| AMBIGUOUS | Metinler farklı, adaylar belirsiz veya tarama eksik. |
| NEEDS_REVIEW | Başlık, bileşik Esas veya karar tarihi elle kontrol edilmeli. |
| UNAVAILABLE | Erişim, şema veya veri alma hatası oluştu. |

Tek bir metin seçilebildiğinde alıntı sonucu `checks.quote` alanında gösterilir.
Künye uyuşmazlığı veya inceleme gereksinimi önceliklidir. Bu sırada bulunamayan
alıntı `warnings` içinde `QUOTE_NOT_FOUND` olarak da görünür.
Kısa Esas ile başlıktaki bileşik numara karşılaşırsa `COMPOSITE_ESAS` uyarısı
verilir. Özgün künyeyi koruyun ve tam numarayı kontrol edin.

Aynı künyede en fazla beş farklı belgenin çıkarılmış metni birebir karşılaştırılır.
Eşit metinlerin kimlikleri `identical_document_ids` alanında yer alır.
Metinler farklıysa veya sınır aşılırsa `AMBIGUOUS` döner. Kaynağını bildiğiniz
bir belgeyi `--document-id` ile seçebilirsiniz. Bu durumda yalnız seçilen
metin incelenir, bütün adaylar `candidates` içinde kalır.

Yalnızca `verified: true` mekanik doğrulamayı gösterir. `ok: true` ve çıkış
kodu 0, kontrolün tamamlandığını bildirir. Teknik hatalarda ve geçersiz
girdilerde çıkış kodu 2'dir. `checks` içindeki null, alanın okunamadığını gösterir.
Bir ifadenin metinde geçmesi, Yargıtayın o görüşü benimsediğini kanıtlamaz.

Tam eşleşme çıkmazsa istemci daire olmadan aynı çifti, ardından iki numarayı
ayrı ayrı arar. Her sorguda en fazla 100 kayıt incelenir. Bileşik Esas numarası
(örneğin `2017/4-1386`) başlıkta asıl biçimiyle aranır. Farklı belgelerdeki
kısmi eşleşmeler `possible_mixed_citation` uyarısı üretebilir. Bu kayıtlar
alternatif karar olarak kabul edilmez.

## Komutlar

```bash
cd skills/yargitay-research
python scripts/yargitay.py health
python scripts/yargitay.py search --query '"TCK 32" AND "akıl hastalığı"'
python scripts/yargitay.py search-all --query '"vesayet" AND "cezai sorumluluk"' --max-results 100
python scripts/yargitay.py search --chamber "18. Hukuk Dairesi" --case-year 2009 --case-first 575 --case-last 575 --decision-year 2009 --decision-first 1652 --decision-last 1652
python scripts/yargitay.py get 873957200
```

İki terim de gerekliyse aralarına büyük harflerle AND koyun. Yan yana
tırnaklı ifadeler daha geniş sonuç verebilir. Eşleşmeyi tam metinde kontrol edin.

Arama daire/kurul, Esas/Karar numarası aralıkları ve karar tarihi aralığıyla
filtrelenebilir. Tüm seçenekler için:

```bash
python scripts/yargitay.py search --help
```

Komut sonuçlarının stdout çıktısı JSON'dur (`--help` insan tarafından okunabilir
yardım metnidir). Başarılı çıktılarda `ok: true`; beklenen hatalarda `ok: false`
ve kararlı bir hata nesnesi bulunur.

## Cache ve erişim sınırları

Karar tam metinleri varsayılan olarak işletim sisteminin kullanıcı cache
dizininde saklanır. `YARGITAY_CACHE_DIR`, `--cache-dir`, `--no-cache` ve
`get --refresh` seçenekleriyle davranış değiştirilebilir.

Cache dosyaları karar tam metni içerebilir. Kişisel veri veya hassas dosyalarla
çalışılan ortamlarda `--no-cache` kullanın ve yerel veri saklama politikanızı
uygulayın.

İstemci resmî sisteme yük bindirmemek için istekleri varsayılan olarak en az üç
saniye aralıkla gönderir. Bu aralık ayrı CLI süreçleri arasında da korunur;
`--no-cache` karar metni cache'ini kapatır, erişim sınırlayıcısını kapatmaz.
İstemci 429, resmî JSON hata zarfı ve geçici sunucu hatalarında sınırlı geri
çekilme uygular. Toplu aramalar `--max-results` ile sınırlandırılır.

## Proje yapısı

```text
skills/yargitay-research/
├── SKILL.md
├── agents/openai.yaml
├── scripts/yargitay.py
└── references/
    ├── research-method.md
    ├── verification-and-citation.md
    └── yargitay-api.md
```

## Kaynak ve kapsam

2.0.0, Yargıtay portalındaki değişiklikten sonra tarayıcısız erişim için
Adalet Bakanlığının Bedesten servisine geçti. `health` resmî bir kararın
hem aramasını hem tam metninde E./K. numaralarını denetler.
Bedesten ile Yargıtay portalının kapsamı, eşleştirmesi ve sıralaması farklı olabilir.
Arama metni Bedesten'e gönderilir. Özel dosya içeriği ve kişisel veri göndermeyin.

- Bedesten sayısal belge kimliği kullanır. Portal UUID'si için daire ve E./K.
  bilgileriyle yeniden arayın. Eski önbellek kayıtları kullanılmaz.
- `official_source_url` POST adresidir. Atıfta kaynak, künye ve belge kimliğini yazın.
- Tarihler (GG.AA.YYYY) ve sıra aralıkları çekilen sayfalarda süzülür.
  Tarihe ek olarak sorgu, daire veya E./K. verin. `total` süzme öncesi,
  `scanned` incelenen ham kayıt, `returned` dönen kayıt sayısıdır.
- Servis şeması değişebilir. [Teknik ayrıntılar](skills/yargitay-research/references/yargitay-api.md).

Bu proje Yargıtay veya Adalet Bakanlığı tarafından geliştirilmemiştir.
Sonuçlar hukuki bilgi amaçlıdır.

## Geliştirme

```bash
python -m pip install -r requirements-dev.txt
ruff check skills tests
python -m unittest discover -s tests -v
python -m compileall -q skills tests
```

Canlı entegrasyon testi her commit'te çalıştırılmaz. Resmî servise yönelik
testler düşük sıklıkta ve erişim sınırlarına saygılı biçimde yürütülmelidir.

## Lisans

[MIT](LICENSE)
