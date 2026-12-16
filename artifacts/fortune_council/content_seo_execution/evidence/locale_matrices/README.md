# 分語系題庫資料契約與本批候選

## 2026-12-16 現況

本分支 en／ja／ko 的原核准路徑已準備完成／held對表列及各3個本地新題；zh-TW沿原正式題庫，另核3個可選樣本，不新增複本。這是資料候選，尚未整合origin/main、啟動Writer、服務或部署。原source必須核origin/main祖先與Git blob的契約不變。

814筆已核精確對應完整保留在legacyArticleIds；115個語系列的legacyHoldArticleIds保守保留。兩種引用可同時存在，held優先禁止選題，不把列數相加成文章數。79篇固定題庫外舊文保留原inventory，沒有唯一row可註記時不補假關聯。已公開正文與模組不動，不重做HTTP驗收。

外語JSON只納入本批可用新題與有原引用的V2列，MD保留有原引用的legacy列及本批新題。未整理的中文占位仍留draft，不進可寫集合。舊完成／held概念文字不冒稱已完成本地SEO，原選題器須實測僅回傳本地新題。各語SEO-NOTES.md列語彙證據與搜尋量未知限制。

## 歷史資料契約（保留原文，以下數字／狀態以當時為準）

# 分語系矩陣草案與資料契約

固定初始概念基準：main `4bcbab17a5e65094e200e95774933bc99015fb2b`。每個 en/ja/ko 的 draft/ 各有 legacy 219 與 V2 1,720 rows，V2 同 ID 優先，合併 1,939 概念。各檔可獨立編輯，沒有 runtime mapping registry。

## 路徑與准入

- `scripts.agy_seo_copy_pipeline.resolve_locale_matrix_rows(root, locale)` 預設只讀核准基底的 cluster_plan.md / content-matrix-v2.json。四語系 allowlist 為 zh-TW/en/ja/ko；zh-TW 沿既有 MATRIX_PLAN/MATRIX_V2_PLAN，不增加第四份複本。
- en/ja/ko 現在只有 draft/ 資料；必須顯式 allow_draft=True 才能做報告。核准基底缺檔時預設拒讀，不回中文、不用 draft 代替。檔內 status 文字不是核准權威；真正阻擋靠路徑與下游固定主線 commit/path/blob。
- 草案不接 Writer、不因草案存在就搶 native slot 或排除既有翻譯。正式接 caller、Git snapshot pin 與交易占位留 LM-02/03。

## 欄位與既有文章對照

legacy 沿 priority/id/primaryKeyword/title/intent；V2 沿既有 family/entityType/entity/scenario/section/product/category。locale 從固定路徑決定；id 沿既有概念／source article identity。topic_id 不是固定跨語系概念鍵；沒有增加 translationKey 欄位。

published inventory：zh-TW 取 article-registry.js 的 listArticleRecords/getArticlePath；其他語系取 article-locales.js 的 listArticleLocaleRecords，沿 articleId/sourcePath 對照，localizedArticlePath 只計算既有 URL。固定版本觀察共 1,320 原文章、en 347／ja 238／ko 331 records，未見重複 slot/URL 或缺原 articleId。中文已存在不能代表外語已存在，也不自動證明 hreflang 等價。

1,939 是不重複 row ID 的 coverage 數，不是已證明語意互不重複的概念數。沿既有 keyword filter 另找到 107 筆「ID 不同、用語可能相近」的候選，寬泛詞也可能命中多篇無關意圖，不能自動選一篇作對照或當 duplicate 結論。詳細候選留 .work/locale-matrix-20261213/LM-01-alias-candidates.json；有歧義 row 保留待資料 review，不新增 mapping registry，也不阻擋其他明確可用 row。

live root registry 的有界觀察僅為在途候選，沒有驗 processing/stage/pending-seed/replacement 全鏈或取得共同鎖，不能授權 slot 空位；LM-03 必須重核。一次性詳細報告留 .work/locale-matrix-20261213/LM-01-candidate-report.json，不作產品讀取來源。

## SEO 與交接限制

各語系草案仍保留中文概念原文作占位，不是假裝已做當地研究。英文一筆 Aries career 提案及公開頁面證據見 en/SEO-NOTES.md；沒有搜尋量證據，尚未經資料 review 核准，不在正式基底。首筆真實 approved SEO row 仍待交付，實際 native Writer／發布不得以 fixture 替代。

LM-01 已交付 resolver、draft coverage 與路徑／欄位／inventory 契約，可供 LM-02 的隔離介面實作使用；不代表首筆真實 SEO 資料或原生發文已驗收。LM-02 測試可用明確隔離的 approved fixture，不能把它回寫為真實研究。

## 本地驗證

Worker 修訂契約 39 RED → 39 GREEN，既有 pipeline 269 tests passed（Node24）；主線另重跑39 tests，並讀真實四語系資料驗 coverage、三語default拒讀，以及檔案內容/mtime未變。未接正式caller、未commit主線、未發文。
