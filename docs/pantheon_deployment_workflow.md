# Pantheon 正式部署 Workflow

## 1. 目的

本文件規範 Pantheon 從改版到公開頁驗收的正式流程。任何會影響 `mysticpantheon.com` 公開頁、API、文章內容、SEO、sitemap、redirect、靜態資產 cache 的變更，都必須依照本 workflow 執行。

核心原則：

- 不能只說「推了」，要有測試與公開頁證據。
- 不能只驗本機，公開網址也要驗。
- 不能讓舊 cache 蓋住新內容。
- 不能把未關聯的 dirty changes 混進部署。
- 不能把內部管理語言、未達門檻 topic、錯誤 tag 規則推到公開頁。

## 2. 分支與部署來源

正式公開部署以 `main` 為 production source。

開始任何部署前先確認：

```bash
git worktree list
git status --short
git branch --show-current
```

規則：

- 只有確認要上線的變更可以進入 commit。
- 若 worktree 有不屬於本次任務的 dirty files，不能順手加入。
- `outputs/` 這類未追蹤輸出資料預設不加入 commit。
- 若目前不在 `main`，只能做開發與驗收；要正式上線必須明確合併或 cherry-pick 到 `main` 後推送。

### Publisher 部署契約 preflight

Publisher launchd 範本會鎖定 actor root、Gemini queue root、publisher state
root、安裝時 runtime SHA 與 push mode。服務每次啟動會在任何 publish mutation
前核對：

- actor、queue、state 是否仍為部署時指定路徑；
- actor worktree 是否乾淨；
- runtime SHA 是否仍等於安裝契約；
- local `HEAD` 是否等於本機追蹤的 `origin/main`；
- 實際 push mode 是否等於部署契約。

任一項漂移都會 fail closed。部署人員可先走唯讀路徑：

```bash
PANTHEON_GEMINI_QUEUE_ROOT=<repo-root>/.work/gemini-runner \
  bash scripts/install_agy_content_publisher_launchd.sh --preflight
```

`--preflight` 只驗證並輸出 dry-run 計畫，不寫入 LaunchAgents、不載入服務、
不建立 publisher state，也不發布或 push。確認 actor 已同步最新 remote refs
後才執行 preflight；此命令本身不執行 `git fetch`。

### 單次 Canary actor provisioning

單篇 Canary 必須先用 repo-owned 的準備入口產生固定 actor 與單次 publisher
plan。此入口只接受 sandbox 內的 absolute canonical paths，並要求 actor source
是完整 40 字元 SHA、為指定 remote ref 的 descendant、publisher state root 為空、
Python executable 與 runtime manifest digest 已固定。

```bash
.venv/bin/python -m scripts.prepare_pantheon_canary_actor preflight \
  --repo-root <repo-root> \
  --sandbox-root /absolute/sandbox/root \
  --actor-root /absolute/sandbox/root/actor \
  --queue-root /absolute/sandbox/root/queue \
  --publisher-state-root /absolute/sandbox/root/state \
  --log-root /absolute/sandbox/root/logs \
  --runtime-manifest /absolute/sandbox/root/runtime-manifest.json \
  --python /absolute/python \
  --actor-sha <40-char-sha> \
  --remote-ref origin/main \
  --exact-run-id <run-id>
```

`prepare` 只會建立指定 sandbox actor worktree、空白 queue/state/log roots 與
runtime manifest；不會載入 launchd、不會建立 run、不會呼叫模型、不會 publish、
不會 tag 或 push。產生的 publisher plan 必須同時包含
`--exact-run-id <run-id>`、`--max-runs 1`、`--deployment-preflight`、fixed actor
SHA 與 runtime digest；任一漂移都 fail closed。

### 全停後的單篇發布（本輪待驗收）

需要先驗發布鏈時，沿原 `scripts.agy_content_publisher` 的單一
`--exact-run-id` 與完整 `expected-*` 契約執行；其他語系與產稿排程不必一同啟動。
已通過的稿件審查直接沿用，發布測試、交易、tag、push 及公開正文驗收照舊。

全停證據以 `--all-stop-receipt` 與 `--all-stop-sha256` 交付原工作租約接點，
不能以 standalone 的 `SKIPPED`、一般歷史 PASS 或目前沒有 PID 代替。
取得原 SH 租約後，核對同事故與正式 roots 的原生 STOPPED／DRAINED、
收據及原狀態身分、當下七服務皆 disabled／ABSENT，以及即時容量。
收據漂移、程序未排空、服務再現、鎖忙或缺完整單篇契約時，均在交易前拒絕。

此路徑保留原事故、恢復已用額度與發布重試歷史，不把停線狀態改寫成復機成功，
不恢復排程。下一篇符合條件的核准稿仍走同一入口，只更換 selector，
不得另加事故 ID、文章 ID、語系或個人路徑特例。

完成須以原發布帳本與 commit／tag／push 結果對回同一稿件，再驗公開網址
HTTP 200、可見正文及核准正文一致。單篇通過後才處理其他語系；
其他語系缺核准稿時如實保留待辦，不重寫或略過品質審查。

### 題庫換版與日常發文入口

題庫或 actor 換版沿 `scripts/pantheon_content_runtime_promotion.py` 的
Publisher／Guard 控制器執行。實作契約見[固定上下版任務卡](task_cards/topic_release_controller_20261207.md)。
`gsc_daily_cycle.py` 只更新 GSC 快照；日常發文由既有 Coordinator 的
`--new-matrix-sweep … cycle`、四個 lane runner 與 Publisher 接續，使用已安裝
plist 的完整參數及 manifest。不要另開一個競爭 queue 的手動 runner。

**啟動（Launch）**：從本輪指定 worktree 核對掛載、HEAD、dirty、其他 writer
與 Python 路徑。乾淨 worktree 沒有 `.venv` 時，明確指定已驗專案 Python；
不為找不到相對路徑重裝環境。下列 help 只檢查入口，不啟動服務：

```bash
PANTHEON_PYTHON=/absolute/path/to/verified/.venv/bin/python
"$PANTHEON_PYTHON" -B -m scripts.pantheon_content_runtime_promotion --help
"$PANTHEON_PYTHON" -B -m scripts.agy_gemini_coordinator --help
"$PANTHEON_PYTHON" -B -m scripts.agy_content_publisher --help
```

**環境檢查（Doctor）**：從現役七份 plist 讀取 actor、manifest 路徑與 digest、
queue、state、barrier 及 interpreter。使用原入口唯讀驗證 manifest：

```bash
"$PANTHEON_PYTHON" -B -m scripts.pantheon_content_runtime_manifest validate \
  --manifest "$PANTHEON_MANIFEST" --expected-digest "$PANTHEON_MANIFEST_DIGEST"
launchctl print "gui/$(id -u)/com.pantheon.agy-gemini-coordinator"
launchctl print "gui/$(id -u)/com.pantheon.agy-content-publisher"
launchctl print "gui/$(id -u)/com.pantheon.content-capacity-guard"
```

兩個 manifest 變數必須來自同一現役 plist；其餘四個 lane 也逐一查詢。
`launchctl print` 要看頂層 state、PID、最近退出碼，不能把巢狀資源群組的
`state = active` 當成服務正在執行。manifest validate 通過只證明該 manifest
可驗，不證明七服務健康或已接候選。

讀取既有 `queue/capacity-guard-state.json` 的取樣時間、事故與容量結果；
歷史 PASS 不代替現在的量測。舊事故已結案時，沿既有
`pantheon_capacity_stop_handoff.inspect(manifest, allow_closed=True, require_capacity=False)`
唯讀核對結案權威；這個模式不驗當前容量，不是放行。開機 UUID、卷或封印
不符即保留 NO_GO，先補原恢復入口的跨開機相容證據。
已驗 postboot 世代的 d648 結案，可由上述 inspect 與原封存退場入口在後續開機
驗讀：核同卷 UUID、當前開機與完整原件，僅換算歷史裝置號；保留舊 plan、
helper、inode／內容與程序血緣的核對。驗讀不會啟動現役工作；新交易仍須
取得當前 lease／容量及身分，原事故退場後才沿正常入口接單。
禁止直接改封印常數、
舊 receipt、隔離 marker 或刪鎖。`check`、quiesce 與 installer 不作唯讀探針。

**主要旅程（Drive）**：以下是換版順序，正式執行仍須完成容量、監控／停損、
Guard／lease、不可變 actor、退版相容前置及該輪明確授權。CLI 存在不等於
已執行或正式 ready；不得將隔離案例 request 直接套到正式路徑。

1. 以目前現場建立 quiesce request，走 `quiesce-publisher-guard --request-json …`。
   固定候選及 release record／annotated tag 後，以同一 transaction root 建立
   promotion request；普通受控換版明確設定 `push_source=true`、
   `controlled_quiesce=true`，不使用 target-only 分岔。
2. 同一 request 依序走 `plan-publisher-guard`、`prepare-publisher-guard`、
   `apply-publisher-guard`。三者均用 `--request-json`；prepare／apply 加上
   plan 回傳的 `--expected-plan-digest`。沿原 EX 內原子來源推進、歷史事故
   退場／在途保全、七服務安裝／barrier、釋放 EX 與健康讀回。
3. 中斷沿同一 request、plan digest、transaction receipt 走
   `recover-publisher-guard`；已確認的來源推進不重送。不猜測新 run ID、
   不手工重排已發布稿。取消停機使用原 `cancel-quiesce-publisher-guard`，
   仍須先核封存 before，缺件不得復機。
4. 新版發出不同文章後，再驗退版、在途保全、不重發、舊版另發，以及原
   matrix sweep 自然接下輪的唯一 Writer request。Writer／Reviewer／publish
   與公開 HTTP 200、正文可見全部成立，才算該業務鏈完成。

**證據（Evidence）**：每輪本機案例用標準 pytest；業務原件在
`.work/native-development-acceptance-20261207/persistent-cases` 下建立唯一新目錄，
不把固定 `--basetemp` 作唯一原件。既有接續驗收結果在同層 `result.md`，
長存封存為 `retained-evidence/accepted/collection.json`。這是首次漏件失敗後
同現場接續通過的 fixture／既存模型回應演練；新舊文章僅在本機預渲染正文
回讀通過，app shell 本身沒有正文，不代表正式站點健康。後續沿失效範圍重驗。

**清理（Cleanup）**：只處理本輪擁有的程序與可重建 scratch；本機原件、
collection 雜湊、首次失敗、Git bundle 與正文封存須留下。本輪若只有唯讀
查核，沒有服務需要停止；不重啟歷史掃描器或清除隔離標記。

## 3. 改版前檢查

### 回歸除錯閘門

若原本可成功發文或部署的流程連續出現兩個以上相關故障，立即停止逐症狀修補、追加 Repair 與 production promotion。修改前必須先完成：

- 找出最後一次成功發文的版本與執行條件。
- 比對成功版本至目前版本的回歸區間。
- 確認 run registry、run state、actor、queue 與 promotion replacement boundary 的所有權及生命週期。
- 建立能重現同一故障的 red-capable 測試。
- 將修復收斂成單一 bounded Repair；未證明共同根因前不得新增下一張 Repair。

涉及 runtime promotion 時，registry 存在不能單獨證明 active run 已保存。promotion 前後必須驗證 registry 指向的實體 `run_dir` 存在、identity 一致且內容未漂移；dangling `run_dir` 必須 fail closed，禁止以自動建立新 run 取代原 identity。

發文鏈的最終完成條件固定為 Writer、Reviewer、publish 均成功，且公開網址實際可讀。內部 receipt、queue success、commit、push 或 promotion 均不得單獨宣告完成。

每次部署前先確認變更類型。

| 類型 | 必查檔案 |
|---|---|
| 文章內容 / SEO | `app/web/static/article-registry.js`, `app/web/static/article-meta.js`, `app/web/static/article-seo.js` |
| 文章頁 UI | `app/web/article.html`, `app/web/static/article.js`, `app/web/static/styles.css` |
| 最新文章頁 | `app/web/articles.html`, `app/web/static/articles.js`, `app/web/static/styles.css` |
| 管理頁 | `app/web/article-admin.html`, `app/web/static/article-admin.js` |
| URL / sitemap | `app/web/_redirects`, `app/web/sitemap.xml`, `app/web/robots.txt` |
| API / 算力 | `main.py`, `app/api/`, `app/calculators/`, `app/ai/` |

部署前必須先看 diff：

```bash
git diff --stat
git diff --name-only
```

## 4. Cache 版號規則

靜態頁部署時，瀏覽器與 CDN 可能使用快取。一般 HTML 直接使用的 JS/CSS 照舊更新 cache query。文章頁使用固定的 `/static/article-entry.js`，由 Pages `_headers` 要求重新驗證。入口本身引用本次發布的 `article.js?v=…`。上版時用已快取舊頁的同一個瀏覽器核新版正文，以及入口是否實際回傳 `Cache-Control: no-cache, must-revalidate`。

| 變更 | 必須同步更新 |
|---|---|
| `app/web/static/article-meta.js` | `app/web/static/article.js` import query、`app/web/static/article-entry.js` import query |
| `app/web/static/article-registry.js` | `article-meta.js` import query；若 admin 用到 registry，也更新 `article-admin.js` import query |
| `app/web/static/article.js` | `app/web/static/article-entry.js` import query |
| `app/web/static/styles.css` | 對應 HTML 的 stylesheet query |
| `app/web/static/article-admin.js` | `app/web/article-admin.html` script query |
| `app/web/static/articles.js` | `app/web/articles.html` script query |

命名慣例：

```text
article-content-YYYYMMDD-N
article-product-theme-YYYYMMDD-N
tag-management-YYYYMMDD-N
```

完成後公開驗收必須確認頁面實際載入新 query，例如：

```text
/static/article.js?v=article-content-20260710-22
```

## 5. 文章與 SEO Gate

文章部署前必須符合：

- URL 使用流水號：`/articles/{category}/{category}-{number}`。
- canonical、breadcrumb、sitemap、上一篇/下一篇都使用正式 URL。
- 正式推送前必須確認 `mysticpantheon.com` 以單一步驟永久轉址至
  `www.mysticpantheon.com`；驗證失敗時停止發布，不得新增文章擴大 canonical 分裂。
- 相關文章不顯示流水號。
- 可見延伸閱讀最多 6 條，可包含上一篇 / 下一篇、分類文章入口與推薦文章；推薦文章最多 5 篇。
- FAQ 不出現內部管理語言。
- topic 連結只給已達門檻的標籤。
- 未達 10 篇文章的標籤只能顯示 chip，不能產生公開集結頁。

目前 topic 生成門檻：

```text
PUBLIC_TOPIC_MIN_ARTICLES = 10
```

標籤規則：

- 顯示短標籤：`塔羅`、`愚者`、`正位`、`逆位`、`感情`、`工作`。
- 不顯示長詞標籤：`愚者牌正位`、`愚者牌逆位`、`工作塔羅`。
- 不把「關鍵字長詞」直接當 topic。
- topic 是否產生，以管理頁「標籤集結頁管理」為準。

## 6. 必跑測試

若本次涉及 API、算力或 `services/` Node bridge，先安裝 lockfile 指定的 Node 依賴：

```bash
pnpm install --frozen-lockfile
```

`services/ziwei/iztro_chart.mjs` 需要 `iztro`；缺少依賴時會依設計回退到 `pantheon_ziwei`，這不算正式 provider 驗收通過。

一般部署：

```bash
uv run pytest
git diff --check
```

如果本機 `uv run pytest` 因環境問題不可用，可用已建立的 `.venv`：

```bash
.venv/bin/python -m pytest
git diff --check
```

只改文章與前台時，至少先跑：

```bash
.venv/bin/python -m pytest tests/test_web.py
git diff --check
```

但收工前仍以全套測試為準。

## 7. 本機瀏覽器驗收

涉及 UI、文章、SEO、tag、cache、管理頁時，必須開本機 server 做瀏覽器驗收。

```bash
.venv/bin/uvicorn main:app --host 127.0.0.1 --port 9878
```

驗收頁面依變更選擇：

| 變更 | 至少驗收 |
|---|---|
| 單篇文章 | 對應文章 URL |
| 產品線頁 | `/articles/{product}` |
| 最新文章頁 | `/articles` |
| topic | `/topics/{topic}` 與未達標 topic redirect |
| 管理頁 | `/article-admin` |
| redirect | 舊 URL 與目標 URL |

瀏覽器驗收要確認：

- 文字實際出現在 DOM，不只看 source。
- 靜態資產 query 是新版本。
- mobile 版文字不溢出、不重疊。
- chip href 符合規則。
- FAQ、延伸閱讀、上下篇位置符合規範。

## 8. Commit 與 Push

### 8.1 文章發布版本與記錄

凡 push 範圍包含文章來源或預渲染文章頁，必須在同一個 release commit 完成：

1. 同步提升 `pyproject.toml` 與 `package.json` 的 SemVer 版本。
2. 在 `CHANGELOG.md` 最上方新增同版本記錄，至少包含日期、release tag、公開文章總數、發布範圍、驗證與證據路徑。
3. 建立指向 release commit 的 annotated tag：`v<version>`。
4. 執行 release gate，並在同一次 push 推送 `main` 與 tag。

```bash
.venv/bin/python scripts/check_release_record.py --base-ref origin/main --require-head-tag
git push origin main v<version>
```

啟用 repository hook 後，文章 push 若缺少升版、記錄、annotated tag，或 tag 未與 `main` 同次推送，pre-push 會拒絕操作：

```bash
git config core.hooksPath .githooks
```

一般文件或不涉及文章內容的修正不強制升版。

提交前檢查：

```bash
git diff --stat
git status --short
```

只加入本次變更檔案：

```bash
git add <file>
git commit -m "<短句說明>"
```

正式部署推送；非文章發布可只推 `main`：

```bash
git push origin main
```

禁止：

- 把不相關 dirty files 一起 commit。
- 用 `git reset --hard` 清工作區。
- 沒跑測試就推。
- 沒做公開頁驗收就宣稱完成。

## 9. 公開頁驗收

push 後等待部署完成，再驗公開網址。

必驗：

- 受影響公開 URL。
- 至少一個 mobile viewport。
- 靜態資產 query 是否更新。
- 這次修正的問題是否真的不存在。

範例驗收項：

```text
URL: https://www.mysticpantheon.com/articles/tarot/tarot-0003?codex_public_acceptance=<commit>
Script: /static/article.js?v=article-content-20260710-22
Expected tags: 塔羅 / 愚者 / 正位 / 逆位 / 感情 / 工作
Forbidden tags: 愚者牌正位 / 愚者牌逆位 / 工作塔羅
```

若公開頁仍載入舊 cache：

1. 不回報完成。
2. 等 20 到 60 秒再驗。
3. 若仍舊版，檢查 HTML 是否有升 query。
4. 若 HTML 已升但 JS 舊，檢查 import query。

## 10. 回退流程

題庫／runtime 退版使用上節同一 Publisher／Guard 換版入口。先從目前已接受
source 建立 descendant 提交，恢復固定已驗 SHA 的 scripts／config tree，
保留已接受文章與 ledger，補齊版本、release record、annotated tag、相容設定
與演練引用，再走 quiesce → plan／prepare → apply；中斷用同 receipt recover。
單純 revert 原碼不能證明 actor、queue、在途工作與七服務已恢復。

以下只適用公開頁原碼撤回；若同時涉及 runtime，先依上述受控退版契約處理。
若已推送但公開頁錯誤：

1. 先確認錯誤 URL、錯誤畫面、錯誤 commit。
2. 用 revert，不用 reset。

```bash
git revert <bad-commit>
git push origin main
```

3. 驗公開頁載入 revert 後的新 commit。
4. 回報回退 commit、公開驗收 URL、剩餘風險。

## 11. 回報格式

部署完成回報必須包含：

```text
Commit:
推送分支:
變更摘要:
測試:
本機瀏覽器驗收:
公開頁驗收:
公開頁載入的 cache query:
截圖或證據路徑:
未處理事項:
```

不得只回「已推」或「改好了」。

## 12. 最低完成標準

一次部署要算完成，必須同時滿足：

- 變更已 commit。
- 已推到 production source。
- 測試通過。
- `git diff --check` 通過。
- 公開頁載入新 cache。
- 公開頁驗到指定修正。
- 工作區沒有本次遺留修改。
- 若有未追蹤檔案，明確說明未加入原因。


## Cloudflare 原生 SEO 建置隔離路線（本機通過，尚未啟用）

此入口把網站建置與既有 Writer／Reviewer／Publisher 分開。原 source 的17份 `TRANSACTION_RUNTIME_PATHS` 及 `main.py` 不寫入；`scripts/build_pages_seo.py` 用原生 Git archive 取得固定內容，在暫存副本套用 `config/pages_seo_build.patch`，沿既有生成器匯出網站到 `dist`。Patch只重用已審SEO生成及render差異，不改寫文設定、不新增服務或共用runner。副本包含的非公開tracked檔不匯出，輸出只有 `app/web`。

本機試跑命令（需乾淨的固定source與全新輸出目錄）：

```bash
uv run --frozen --no-dev python -B scripts/build_pages_seo.py
```

輸出已存在（含懸空symlink）會拒絕覆寫；source與patch均取同一固定Git commit，忽略工作區未提交patch。網站在輸出同磁碟的原生暫存副本完整複製後才rename交付，適用單一writer；一般例外自動清理，強制終止可能留下本輪暫存，但不暴露半成品正式output。使用不同 `--output-dir` 可保留每輪原件。只在本輪建立的原生 TemporaryDirectory 清理副本，原 source、成功輸出與既有資料不清除。

已重播 v0.3.1663／v0.3.1665 兩份既有自然內容快照：語系902→903，新增英文 `/en/articles/tarot/tarot-3152` 與中文 `/articles/tarot/tarot-3258` 均進入產物；沒有為驗收產新稿或呼叫模型。兩輪原始HTML契約各4項通過，新快照涵蓋903份英日韓語系頁與1192份中文頁。

官方Wrangler 4.172.1 的 Pages本機模式也驗過三語與中文公開路徑HTTP200、canonical、無noindex及讀者載入後正文；不需要改本機七服務。較早Python靜態fixture的一次module fetch錯誤保留，Wrangler完成讀者載入後四頁console無錯；不能反推原錯誤唯一根因。

### Cloudflare 隔離建置入口（正式專案未套用）

- 原設定紀錄為 build command空白、output `app/web`；正式操作前須重讀現場before-image。新 output擬為 `dist`。
- 本機已測 Node24.12.0、Python3.12.12、uv0.9.25；Pages設定草案固定 `NODE_VERSION=24.12.0`、`PYTHON_VERSION=3.12.12`，uv指定相同Python且禁止自行下載。真正雲端版本與依賴安裝仍需由preview原件確認，不改全專案requires-python。
- uv未列在目前Pages v3預裝工具表，勿假定存在；以下bootstrap下載限 `.tools`，不改專案鎖檔。隔離專案須設官方 `SKIP_DEPENDENCY_INSTALL=true`，由下列uv命令安裝既有鎖定依賴；否則Pages預設 `pip install .` 會因本repo多個top-level目錄而失敗。
- provider非阻塞stdout曾使逐檔 `print` 觸發errno11／exit120；生成器stdout寫入本輪 `.tools/pages-build.stdout.log`，只印末行。stderr與錯誤退出不改，`set -eu` 和後續5項artifact pytest不得省略。

```sh
set -eu
mkdir -p .tools/pages-tmp
export TMPDIR="$PWD/.tools/pages-tmp"
export PIP_CACHE_DIR="$PWD/.tools/pip-cache"
export UV_CACHE_DIR="$PWD/.tools/uv-cache"
export UV_PROJECT_ENVIRONMENT="$PWD/.tools/pages-venv"
export UV_PYTHON_DOWNLOADS=never
python3 -m pip install --target .tools/pages-uv --no-compile uv==0.9.25
.tools/pages-uv/bin/uv run --frozen --python 3.12.12 python -B scripts/build_pages_seo.py > .tools/pages-build.stdout.log
tail -n 1 .tools/pages-build.stdout.log
PANTHEON_PAGES_SITE="$PWD/dist" .tools/pages-uv/bin/uv run --frozen --python 3.12.12 python -B -m pytest -q tests/test_pages_seo_artifacts.py
```

本機PASS不替代同候選CC＋Gemini定版審查、Linux雲端build／preview、容量與正式頁讀回。正式回退須保留設定before-image與上一個成功production deployment ID：回復原build command/output，再用Pages原生部署回退；這些正式控制動作本輪都沒有執行。停止新建置不需停Writer或改寫文校正。

本輪持續證據：`native-cloudflare-seo-20261210` 案例，含固定base SHA、2輪process/JUnit、artifact hashes、原生Wrangler HTTP/DOM、runtime before/after與失敗原件。

本機失敗邊界回歸沿標準入口：`uv run --frozen python -m pytest tests/test_build_pages_seo.py`。只驗原生Git固定來源、複製失敗、既存／symlink輸出保全與暫存位置，不啟動正式服務。

產物驗收已接回 `tests/test_pages_seo_artifacts.py`，以上建置草案在生成後以原生pytest核初始全文、og:locale、sitemap／真實日期、中文hreflang及runtime來源不變；未指定產物目錄時僅明示skip，不宣稱通過。Oracle沿已接受公開registry與JS reader，證明HTML忠實呈現讀者內容，不認證翻譯語義或加新寫文品質門檻。語系清空會使驗收失敗；不另存文章數量權威或硬設903下限，合法退稿／刪文仍沿既有流程。

隔離專案 `pantheon-seo-preview-59e8` 已建立，候選59e8f57第三次雲端build產出dist，但讀者期望程序60秒timeout；當時未完成pytest、上傳或公開頁驗收。後續修正沿原批次索引納入來源與ID一致的已發布語系路徑，不增加60秒限制、不略過三語文章；正式狀態仍以案例原件為準。以上設定屬專案層級，本輪只套用隔離專案；原pantheon保持空白命令、輸出 `app/web`、production分支 `main`。

## 程式改版固定流程（不發文章時的上線）

文章由 Publisher 自動發布；只有網站或程式要改版時走這裡。每次都用同一支工具，不複製、不改腳本：

```sh
P=".venv/bin/python -B scripts/pantheon_site_release.py"
$P check    --branch <已驗收分支>                       # 唯讀
$P rehearse --branch <已驗收分支> --summary "一句話說明"    # 不停發文；全部通過才准停機
$P stop                                               # 等服務做完再停，發文自此暫停
$P prepare                                            # 定版與換版前檢查，尚未上線
$P apply                                              # 上線；每次只能執行一次
$P verify                                             # 唯讀讀回
$P restore                                            # 新版推上主線之前都可用，回到停機前
```

- 前一版、版號、執行目錄、交易編號都由現場讀出；原件留在 `.work/releases/<時間>-<分支>/`。現役設定也指向這個資料夾，不可清除。
- `rehearse` 在發文照常時先做完會失敗、會花時間的事：複製整個網站、完整性檢查、發文前檢查、建站與連結檢查、歷史稿件核對、
  各母語各試發一篇（試發用本機假資料，不碰正式資料、不呼叫模型、不推送）。一次列出全部問題，修好再演練；讀寫採低優先，不與發文搶外接碟。
- `stop` 只認最近一次通過的演練：內容沒再改、未超過 6 小時、之後主線只多了新文章。任何一項不符就要重新演練，不提供略過選項。
  `prepare` 定版前會再核對一次；會改現場的步驟共用同一把鎖，停機後到服務回來前，任何工作目錄都不能另起演練或換版。
- 停機後不再複製整個網站，只補演練之後新發的文章；完整歷史由 `plan` 讀一次並封存檔案指紋，`prepare`、`apply` 比對指紋，`recover` 仍完整重讀。
- `stop` 之前要有 Owner 對這次上線的明確同意；`prepare` 會擋下仍在碰執行目錄的程序。

## 站內連結與集結頁

`scripts/build_pages_seo.py` 每次建站都會執行 `scripts/article_internal_links.py`，新文章自動套用，不登記文章編號：

- 標題寫成「X 是什麼」的文章自動成為 X 的入口；其他文章提到 X 時自動連過去。各語言的標題寫法與詞彙在 `scripts/article_link_terms.py`。
- 主題頁自動列出全部文章並分組；沒有登記用詞的新主題，直接用主題頁名稱。
- 單篇資料對不上時只略過該篇並印出原因，不擋發文；`PANTHEON_PAGES_SITE=<產物> pytest tests/test_pages_seo_artifacts.py` 會檢查全站連結、錨點、每篇都已套用且有被集結頁列出。
