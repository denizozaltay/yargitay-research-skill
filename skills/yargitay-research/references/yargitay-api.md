# Bedesten üzerinden Yargıtay kararları

29 Aralık 2026 tarihinde canlı denendi. Adalet Bakanlığının resmî servisi
`https://bedesten.adalet.gov.tr` üzerinde çalışır. Çağrılar belgelenmiş
bir geliştirici sözleşmesine dayanmaz. Şema değişirse doğrulamayı durdur.

## Arama

`POST /emsal-karar/searchDocuments` için JSON örneği

```json
{"data":{"itemTypeList":["YARGITAYKARARI"],"phrase":"arsa payı","pageNumber":1,"pageSize":10}}
```

`data.emsalKararList` satırlarında `itemType.name` yalnız YARGITAYKARARI olabilir.
`documentId`, `birimAdi`, `esasNo`, `kararNo` ve `kararTarihiStr` kullanılır.
`data.total` yerel süzme öncesindeki sayıdır. Sorgu eşleşmesini tam metinde kontrol et.
Daire ve tam E./K. için birimAdi, esasNoYil, esasNoSira, kararNoYil ve
kararNoSira kullanılır. Aralıkta yıl servise gider, sıra aralığı ve tarihler
yerelde kontrol edilir. Tarih tek başına yeterli değildir. Sayfa boş olsa da
has_more değerine bak. search-all sınırları içinde scanned ham kayıtları,
returned seçilen tekil kayıtları gösterir. Kesilen taramayı eksiksiz sunma.

## Tam metin

`POST /emsal-karar/getDocumentContent` gövdesi `{"data":{"documentId":"873957200"}}`.
data.content Base64 kodlu UTF-8 HTML, data.mimeType text/html olmalıdır.
Belgeyi yalnız doğrulanmış arama kaydıyla eşleştirerek kullan. POST adresini
tıklanabilir karar bağlantısı olarak verme. Portal UUID ile Bedesten sayısal
kimliği birbirine dönüştürülemez. Eski kimlikleri aramayla yeniden doğrula.

## Hata yönetimi

health bilinen bir kararın künyesini ve metnini canlı kontrol eder.
probe_missing ve probe_mismatch durumlarında referans kararı ayrıca kontrol et.
403 erişim reddidir. 429 için istemcinin sınırlı beklemesini koru.
schema_changed durumunda künye veya içerik uydurma. Gerçek yanıtla test verisini
karşılaştır. Kullanıcı doğrudan portalı istiyorsa veya yalnız UUID verdiyse
`https://karararama.yargitay.gov.tr/kararlar/{uuid}` adresini yalnız mevcut ve
izinli bir tarayıcıyla kontrol et. Erişim yoksa eksik künyeyi iste.
