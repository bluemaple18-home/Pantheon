# Pantheon 新語系與站內連結發布流程

## 導覽與收錄責任

四個產品入口是命盤、人格、塔羅、星盤。產品頁整理該系列的主題、類型與精選文章。主題頁提供完整類型目錄與三篇預覽；標籤頁收錄同一實體的全部文章。每個語言中的同一實體沿用一個正式網址。感情、工作、人際等閱讀情境可跨產品，透過情境主題和相關文章橫向連接。

例如中文的人格入口連到 MBTI 與 ENFP。MBTI 的類型列可直達代表文章或 ENFP 完整總覽。文章標籤連回 ENFP，總覽麵包屑可返回 MBTI 或人格入口。星座配對在星盤系列內建立；一篇文章確實談到另一系列時，仍可保留正文的跨系列推薦。

## 新增語系

1. 在 `app/web/static/site-locales.js` 登記語碼、路徑前綴、hreflang、htmlLang 與產品名稱。沿用現行語系的資料契約，檢查前綴和 hreflang 唯一。新增語言依原生發文流程準備題庫、審稿與首批正文。
2. 補齊頁面文字、實體詞表與同義詞，檢查 `scripts/article_link_terms.py`、`scripts/article_tag_archives.py` 及 Pages 路由。新語言只為有該語言公開文章的實體建頁。檢查網站切換語言時通往實際存在的頁面。
3. 在外接暫存區執行 `scripts/build_pages_seo.py --output-dir <新的輸出目錄>`。建置先產生文章與標籤頁，再從總表依語系拆出非空的 `sitemap-語碼.xml` 並寫入 `sitemap-index.xml`。檢查建置後的 robots.txt 公告索引。新增語系的第一批正式頁應出現在自己的子表。
4. 核對索引逐一指向實體子表；子表 URL 無重複，所有子表聯集等於總表。逐種頁型核對語言前綴、正式 canonical、實際可達的 HTML 連結和回到產品的路徑。對標籤頁核對每個 hreflang 雙向互指、且目標確有該語言內容。不同語言的原生文章須有實際對應關係才互列。
5. 執行 `tests/test_sitemap_locales.py`，以及以 `PANTHEON_PAGES_SITE` 指定本次輸出的 `tests/test_pages_seo_artifacts.py`。發布後從正式站讀回 robots、索引、新子表及代表頁的 HTTP 200 與正文。透過既有 Search Console 流程查看 sitemap 讀取和後續索引狀態。
