# 文章列表網頁降載：接續既有單篇成果

Owner授權先處理影響網頁讀取的文章降載，明示參考既有半成品；不改已校正寫作規則。base=e31fef4068f93128942ef5f3e6584c9f45329072；分支codex/article-load-reduction-20261208；獨立外接worktree。

已驗缺口：/articles 的 articles.js 靜態圖900模組、7933597 bytes，896正文模組；中文單篇 article.js 靜態圖3模組27102 bytes已降載。舊 .ai 卡與現版main.py/loader/fixture可參考：原目錄.ai/codex_task_article_resource_fanout_20261118.md、codex_task_article_payload_once_20261124.md。v1192曾因第二次全站正文生成退版，其舊GO不可當現版驗收。原目錄83 dirty只讀，禁止移植整包。

Measured minimum：把原列表12張卡由既有產頁結果輸出到articles.html初始HTML，保留原pickLatestArticles排序、SEARCH_SNIPPETS、getArticlePath與getProductThemeRecord結果。articles.js只保留輕量視覺初始化與既有純選取API（現有tests仍import它），不再import registry。可在articles.js匯出純projection helper供registry_articles既有Node批次呼叫，沿同一listArticleRecords與createArticleContentBatch結果攜回僅12張卡metadata；不可再呼叫第二次全站body builder或多啟一個registry Node程序。沿prerender尾段更新articles.html固定註解marker，卡片欄位用html.escape。不是新authority/registry/bundler/server。

可改：app/web/static/articles.js、app/web/articles.html、scripts/prerender_article_shells.py、必要tests/test_article_hub_load.py（新）及tests/test_web.py受影響部分、本卡。若更少方案可保同等契約，先最小實作。禁止改：main.py/單篇loader、registry/locale/文章正文、校正/policy/model/配額/順序、publisher/runtime/lockfile、SEO URL/canonical/sitemap/redirect、正式服務/state/ledger；不push/部署/全庫掃描/付費模型/新runner。

實作驗收：原本GET /articles初始HTML無cards與重型靜態圖須真RED，再GREEN；12張卡path/title/description/serial/product/theme及順序與原JS projection等價；初始HTML無JS仍可讀/點；注入字串正確escape；canonical/JSON-LD/meta不變；記事新發/更新後同原prerender入口自動更新卡片，重跑冪等；原中文單篇fanout核心測試沿用/受影響才跑。使用原.venv與Node，不安裝依賴。原生pytest TMPDIR放外接Managed-Tmp，每輪原件在persistent-cases，禁固定basetemp裝唯一原件。Worker先局部測試，不全量prerender改上千頁；Mainline另做隔離before/after產頁成本、瀏覽器network/console/手機及原件。卡片加入不得損壞publisher mutation rollback/write-set，核原capture涵蓋articles.html。

單一Worker寫產品；Mainline同時只在獨立baseline目錄量測，不寫本worktree產品。交付changed paths、紅綠命令/退出、已有原件、未驗項；不commit，由Mainline收diff與實測後原子commit。程式碼校正以繁中註解。標準原生工具，不重啟run_managed或scanner、不清marker。

## Writer 交付：2026-12-08

狀態：已交付局部產品修正，Mainline 尚待產頁成本與瀏覽器驗收；未提交、未推送、未部署。

- 基準：e31fef4068f93128942ef5f3e6584c9f45329072；分支 codex/article-load-reduction-20261208。
- 改檔：app/web/static/articles.js、app/web/articles.html、scripts/prerender_article_shells.py、tests/test_article_hub_load.py（新）、tests/test_web.py（兩條受影響 source assertion），以及本卡。
- 實作：原 registry_articles 同一 Node/listArticleRecords/createArticleContentBatch 結果僅在選中12筆附加 hubCard；原 build_prerender_articles 透傳，原 prerender 尾段更新固定 marker；全部卡片欄位 html.escape，無變動不重寫。articles.js 保留原純排序 API、SEARCH_SNIPPETS 與視覺初始化，不再載入 registry。
- 真 RED：新增測試初版3項失敗，exit=1；初始 HTML 無卡片、projection不符、靜態圖仍含 registry。
- 首輪 GREEN：39 passed / 70 deselected，exit=0，涵蓋局部9項及原hub/fanout受影響30項。
- 最終局部：11 passed，exit=0；補齊 baseline/new/rewrite 真正原 Node 腳本→透傳→原 prerender 尾段更新／冪等。合計41個不同測試案例已通過，不代表全庫。
- 靜態圖（非browser傳輸量）：900模組／7,933,597 bytes → 3模組／19,765 bytes；無registry/body。原始HTML卡片區外bytes與HEAD相同，含canonical/JSON-LD/meta。
- publisher原路徑核對：MutationJournal._owned_files/_publisher_owned_path涵蓋 app/web/articles.html，原各發文入口 journal.capture(_run_prerender)；局部fixture已測卡片 pre/post image 可歸因。未改publisher，未執行正式rollback。

原生命令（cwd=本worktree）：

```sh
export TMPDIR=EVIDENCE_ROOT/tmp XDG_CACHE_HOME=EVIDENCE_ROOT/cache PYTHONDONTWRITEBYTECODE=1
# 實際 EVIDENCE_ROOT 見下方；未傳 --basetemp，pytest自行在外接TMPDIR下建新目錄。
/Users/mattkuo/Documents/Pantheon/.venv/bin/python -m pytest tests/test_article_hub_load.py -q -p no:cacheprovider --junitxml=EVIDENCE_ROOT/persistent-cases/final-local.xml
# 首輪回歸同時指定 tests/test_web.py，-k 如下：
# initial_html_has_twelve or initial_cards_match or articles_static_graph or existing_batch_carries or prerender_updates_cards or all_card_fields or missing_or_duplicate or publisher_capture_attributes or articles_latest_hub or articles_hub_ or article_breadcrumb_uses_product or article_fanout_
# 僅更新列表HTML（未執行全量prerender）：
/Users/mattkuo/Documents/Pantheon/.venv/bin/python -c 'from scripts.prerender_article_shells import update_articles_hub_cards; print(update_articles_hub_cards())'
node --check app/web/static/articles.js
git diff --check
```

原件：`/Volumes/VibeCode/Development/Managed-Tmp/article-hub-load-oqqk4jqb/persistent-cases`；red.log/xml、green.log/xml、final-local.log/xml、generate-hub.log、static-graph-and-html.json、result.json、candidate.patch、candidate/產品與測試快照。所有tmp／fixture及原件device=16777240；原件在tmp／pytest basetemp外，保留不清理。上限256MiB／2000檔，本輪實測932,950 bytes／37檔（本收據寫入前），外接剩餘148,439,441,408 bytes。

限制：未全量prerender、未跑全庫、未做browser/network/手機及產頁成本量測（由Mainline獨立baseline接續）；未證正式frozen actor相容與正式回退，未改queue/state、模型／寫作校正、正式服務或主目錄dirty。既有Starlette與test_web escape warning保留；不得將本次局部GREEN當正式放行。

### 快取補件與最終回件（取代上節相應結論）

- Mainline補充：原版Mainline完整prerender 6.628秒，web 63,060,092 bytes／2950檔、增量0、maxRSS 229,539,840；原版browser12卡、375px無overflow、console0。resource inventory250封頂，觀察248script／244body；900僅靜態圖，不能當網路總數。本Worker未重做這些baseline量測。
- articles.html原script URL追加 `&amp;hub=ssr-20261208-1`，不改main.py／全域token。快取測試先真RED 1failed（exit1），修正後14passed（exit0）；之後補齊實際正文檔名模式的靜態圖斷言1passed。
- 本版實際入口為 `pipeline._bump_article_cache_queries()`，沒有 `_bump_asset_references()`；沿原入口連續兩次換v已過。其既有regex會取代含局部參數的整段query，新v本身即避開舊cache，SSR12卡與其他HTML皆保留。未改pipeline。
- 本輪總計42個不同案例已通過（原受影響30＋局部12）；早期RED與歷次GREEN都保留，不宣稱單次整包通過。node語法與最終git diff --check皆exit0。
- 最終HTML相對HEAD僅卡片區與局部script query不同，head/SEO仍逐byte等價。先前 static-graph-and-html.json／candidate 快照是在快取補件前；最終以 result-final.json、final-candidate/、final-candidate.patch、final-commands.txt為準。
最終原件：`/Volumes/VibeCode/Development/Managed-Tmp/article-hub-load-oqqk4jqb/persistent-cases`；cache-red.log/xml、cache-green.log/xml、final-static.log/xml與上述最終檔案；device均16777240。限制不變：Mainline候選全量產頁成本／browser驗收待辦，不作正式放行。


## Mainline 本機驗收：2026-12-08

狀態：已整合於本任務分支並通過本機驗收，尚未 merge／push／部署。此節取代上方「Mainline 待辦」狀態，歷次失敗原件仍保留。

- 入口：`GET /articles`；沿 `scripts/prerender_article_shells.py` 原生入口更新初始 HTML，原發文流程的 `_run_prerender`／MutationJournal 已涵蓋。未另建 runner 或增加全站正文生成。
- 真實 browser：12 張卡片欄位、順序與原版一致；實際只請求 3 支 JS，點文章前零正文模組。375×812 無水平溢出，console 零錯誤／警告。點入 personality-4359 後正文 1400 字、FAQ 5 題、相關文章 6 篇皆與原版相等，FAQ 展開正常。單篇 canonical path 相等，preview origin 隨本機 port 改變，符合原契約。
- HTML：初始卡片 0→12；原始頁面 11,431→19,682 bytes。title、canonical、19 個 meta、4 組 JSON-LD 相同；文章正文與單篇既有 loader 沿用。靜態 JS source graph 900 模組／7,933,597 bytes→3 模組／19,765 bytes，此為依賴量而非完整頁面網路大小。
- 原生完整產頁：相同 1129 筆來源，baseline 6.628 秒／maxRSS 229,539,840 bytes，candidate 6.385 秒／234,078,208 bytes；單次量測不宣稱速度顯著變快。兩版均 3 個 Node 程序、1 次正文批次、1 次 metadata index。全站 web 均 2950 檔、單次產頁增量 0；候選比原版合計僅多 7,355 bytes，重跑全 2950 檔冪等。未重現 v1192 的第二次全站正文生成。
- 測試：現行受影響 42 案例通過（原 30＋局部 12），歷史 JUnit 43 個 identifier 中含被三個參數案例取代的舊無參數名稱，不能重複計數。原始 3 項 RED、快取 1 項 RED 與各輪 GREEN 保留；不是單次全庫全綠。5 個產品／測試檔案 SHA 均與 Writer 最終候選相符；node --check、git diff --check 通過。僅任務卡由 Mainline 補驗收。
- 安全收束：只結束本輪自建兩個 localhost preview，PID／cwd／命令／監聽埠核對後 SIGINT，兩程序 exit 0、埠已關閉。正式服務、校正與模型、既有主目錄 83 dirty 均未改動。

原生可重現命令：cwd 為本任務 worktree；沿上節外接 TMPDIR／XDG_CACHE_HOME，pytest 完整參數見保全 `worker/final-commands.txt` 及各 JUnit/log。完整產頁使用 `/usr/bin/time -l /Users/mattkuo/Documents/Pantheon/.venv/bin/python -B scripts/prerender_article_shells.py`（本機隔離，非正式命令）；CLI／退出／容量／device 原件見 baseline、candidate 的 prerender-process.json 與 prerender-result.json。

原件已另保全至 `.work/article-load-reduction-20261208/retained-evidence/{baseline,worker,candidate}`，索引為同層 `sha256-index.json`；均 device 16777240，在 pytest basetemp 之外，不再只靠 Managed-Tmp。browser 原生截圖已留本 chat，未偽造本機圖片。完整 Node 計數以 all-node-process-counts.json 為準，早期 subprocess.run 子集合僅觀察到 2 個，已註明限制。曾以 system Python 執行觀察而缺 fastapi，改用原 .venv 後成功，環境失敗紀錄亦保留。

未驗／正式套用邊界：未部署、未跑全庫、未量 FCP／LCP 或正式 GSC／排名。舊 frozen actor 對候選 runtime 的原生配對檢查確實拒絕，同候選配對通過（candidate/runtime-pairing-boundary.json）；後續上線必須沿原部署流程同步不可變 actor，禁止僅推來源或繞過 guard。正式回退、容量監控與全鏈路 receipt 尚未用本候選驗證；本輪本機通過不等於正式發文鏈恢復。


## Owner 雙審與 Repair 1：2026-12-08

Owner 明示 CC＋Gemini 同候選獨立審查，通過再上線，已校正寫文設定禁止變動。首輪兩方審 eebe62c86：Gemini GO 無 finding；CC GO 但有 2 個 P2 與 3 個非阻塞 P3，Mainline 不把 GO 文案當 P2 已結案。完整原件在 `.work/article-load-reduction-20261208/review/{cc,gemini}`。

原上線控制器要求 SemVer 與 annotated tag；c4499a5ac 只將 pyproject.toml／package.json／CHANGELOG 對齊 0.3.1587，產品 bytes 完全等同 eebe62c86。Repair 1 僅改 publisher.TEST_COMMAND 追加新測試檔，以及測試本身：原快取初值與後續正常換 v 都可驗、舊未換版入口仍拒絕；新增原 _run_release_tests 分派測試。PREFLIGHT 快速入口、所有寫文校正／模型／字數／禁詞／policy／配額／排程／guard 均未改。

紅例為快取初始值已被原 pipeline 換版兩例，加發文分派漏件一例，共3 failed／1 passed；修正後局部新檔15＋原發布門檢3＝18 passed。非 Git 外接 fixture 經原入口連續兩輪換 v 後，整份局部檔仍通過；空卡負例會失敗。首次裸 import 負例發現 source scanner 只識別 from-import 而漏掉 bare import，原漏檢保留；同一 Repair 補正 regex 後，裸 import／具名 import 兩種負例皆確實失敗，正常15案例維持通過。不宣稱單次全綠。

P3 保留、不擴修：現場 registry 路徑唯一，重複路徑屬異常資料未有現場案例；視覺模組目前可在 Node 求值，已接入 release gate 的同批次實跑測試可抓 DOM 耦合回歸，無須本輪新增模組；現有 snippets 無半角分號，排序另由原 balanced／tie-break 測試保護，oracle 字串解析改善列後續項。此三項並非聲稱已修。

修正原件另保全於 `.work/article-load-reduction-20261208/repair1/retained-evidence`，索引 sha256-index.json；外接非 Git fixture 在 pointer.json 指定 Managed-Tmp，唯一原件在 basetemp 外。最終修正候選須交原 CC＋Gemini 同版獨立增量覆核，P2 未結案前不推送／啟用新版服務。
