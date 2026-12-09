# 翻譯公開頁導回修正與英日韓範圍驗收

Owner明示：接著修日文頁導回，查明全部翻譯或單一語系；寫文校正不動，自動產文／發文不能停，CC＋Gemini同候選雙審通過再上線。此為新前端問題切片；原503修正版9d57及failed控制器交易全部保留，不把它們混入此次修正或重置其失敗歷史。

目標：沿原公開路由、locale registry及讀者builder修真缺口。先實際核英／日／韓新舊已發布頁，對同一原文做語系對照；用既有source集合查全體published翻譯的共同條件，報範圍與未知，禁止僅HTTP200當正文成功。

可改先限app/web/static的實際路由／查找直接缺口，以及既有tests/test_web.py或test_article_hub_load.py、必要release metadata與本卡。修改前核最後成功、引入commit、durable invariant、RED-capable。禁止registry來源資料、locale正文、Writer/Reviewer模型／prompt／policy／字數／限額／批次／排程、backend transaction runtime檔、正式launchd／actor／queue/state/ledger、原UNKNOWN證據。不得停用Publisher、quiesce或強殺程序。不新增runner／registry／框架／模型probe。若直接修法涉及backend runtime mismatch，先記實測gap改找原seam，不推上讓既有Publisher失效。

驗收：原失敗RED→最小修正GREEN；全體locale registry來源查找範圍統計及英日韓舊／新source對照；原中文SSR、列表降載與缺語系合法拒絕不退步；既有Publisher.runtime_manifest在新source與現役C01一致。只跑失效範圍、沿用未失效原測試。原件外接persistent-cases且不以basetemp為唯一位置。

固定候選由CC及Gemini獨立同版審查；實際成功Read/hash覆蓋、原finding與未知保留。通過後以正常Git fast-forward/atomic push＋既有Cloudflare發布，保全自動發文在審查間推進的內容，不能force/reset main或移tag。不得為了部署修改正式服務，衝突沿原內容合併最小範圍處理。公開驗收需canonical HTTP200、實際語系標題與正文、無導回、原Writer/Reviewer校正與七plist hash未變、後續正常自動發文仍運作。

## 根因與最小修正範圍

來源已到v1630；公開同一原文EN正常、JA/KO新稿導回，browser pageAssets實際入口仍載入v1627 graph。wire entry Cache-Control=max-age=14400,must-revalidate，與repo _headers宣告no-cache不一致；不依賴尚未釐清的外部覆寫去假稱已修。單一新分頁共享browser HTTP cache，不能排除共享快取。原Node builder對3語系均正確，884個locale（EN335/JA229/KO320）sourcePath/ID/正文均有效。

最後成功控制：當輪EN v1627正文16段正常。機制由723b4ab2d783a135dd25c0cdeae24e3025a9713c引入unversioned article-entry；其parent原HTML用versioned article.js。durable invariant：每輪正常發布後，raw／翻譯讀者必須取得該輪registry圖；中文SSR仍只用同一次產出的payload。RED採原_bump_article_cache_queries連兩輪的暖快取客戶端，現況entry URL不變會沿用舊圖，不以冷讀磁碟檔冒充browser換版。

Measured minimum新增可改main.py僅render_article_shell_from_meta入口替換片段、app/web/article.html及既有tests/test_web.py/相關fixture。原因：原renderer只接受bare wrapper，版本化raw入口需保留其中文SSR固定v1 entry轉換，避免回到全站正文fanout或每輪改寫全部SSR。main.py和模板不在TRANSACTION_RUNTIME_PATHS；原Publisher已支援versioned article.js shell並自動逐輪換v，不修改producer。較少（只改_headers）無法解決已證wire策略和舊客戶端；較多（改CF全域／新增cache框架／換actor）不吸收。必跑前後原runtime_manifest一致、兩輪換v、中文SSR bytes穩定與原扇出核心回歸。

## 本機交付與既有服務相容

英／日／韓暖快取三例真RED，SSR相容例初次fixture缺policy已保留並補回原policy後確認真RED；修後原受影響48項全過（8.01秒），包含兩輪換v、舊stable模式、中文SSR bytes／payload／metadata單次計算及列表降載。現役C01的原runtime_manifest與候選逐檔完全相等，七服務仍loaded，八個受保護route／plist hash均相等。未停任何自動發文服務，未動runtime/校正。

舊JA與KO首篇分別7與4段正常；同原文EN近期16段正常，JA/KO近期導回；非全體亦非JA專屬，影響與讀者快取圖版本有關。884筆是source完整性盤點，不冒稱逐頁真browser成功。原生pageAssets已捕捉舊v1627入口圖與console，完整pre-navigation pageerror/requestfailed hooks並未由此工具提供，明列方法限制。
