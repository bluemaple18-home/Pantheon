# 固定上下版的最小重做

👉 [假設與目標確認] Owner於2026-12-07明示照減法裁決重做並完成同候選CC、Astra覆核。沿原研究分支codex/source-research-topic-cutover-20261207-103949，以09bf2ea61f1為前件。只做本機隔離；主線、正式環境及外部remote保持未操作。先前兩輪快照、NO_GO、原件及反例保留。

## 唯一控制流程

切換前在Git準備候選，上版及退版均走原quiesce→plan／prepare→EX內原子source push確認TARGET→歷史已結案事故退場／在途保全→七服務安裝／barrier→EX釋放及健康讀回。資料改動中斷時，原recover沿同一receipt前進，已完成來源推進不重送。

退版準備一筆目前已接受source的descendant提交，恢復固定已驗SHA的scripts／config tree並保留已接受正文／ledger；沿原release record、版本與annotated tag核對。已驗目標與hash、相容設定、演練引用仍須備妥。本次交易負責實際健康，不重新判讀歷史HEALTHY事件。

刪除本輪額外runtime_restore介面、歷史HEALTHY解析器、受控target-only分岔及保全開關。普通受控換版必經保全；原capacity_stop_handoff／attended window沿既有專用契約。原非受控介面不擴張。

在途原件依既有queue／registry／ledger擁有權封存，保留run ID，晚回件不接新工作，已發布內容不倒退。首次source push前重用inventory唯讀核對封印及未決發布；任何未知拒絕。

歷史結案沿原cap.inspect／reader驗明，再封存原件及固定after INTENT。每次寫入前驗摘要與即時容量；cancel先核已封before，缺檔／替換不得復機。只保留原receipt、原鎖與原helper hash封印，不新增native UUID、現役回指registry或通用事故框架。

## 修改與分工

主線是唯一產品writer。可改原promotion controller、release preservation helper、直接受影響測試及本卡；不改Publisher、Coordinator、runtime reader與Guard產品。原Worker僅在controller-integration/minimal準備重放腳本，產品唯讀。

完整沙箱走既有project_sandbox_policy與tmp lifecycle，容量、檔案及清理先准入，舊sandbox不動。控制器原子push只允許該受管root內私有bare庫，不推送研究分支或外部目的地。結束前保存必要原件與正文證據，再exact-owned回收本輪可重建沙箱。

## 最小驗收

1. 原controlled release push不可省略，沒有保全漏選開關與歷史健康依賴；UP與DOWN同一入口。
2. 真EX、在途中斷同receipt收斂、run ID不重用、晚回件／已發布稿不重發、ledger與正文保留。
3. 歷史退場的未知before、錯INTENT、當前容量未知在任何現役寫入／復機前拒絕；合法Guard前進用真barrier／七ACK驗回。
4. 真Publisher隔離transaction另發不同文章，HTTP200且靜態正文可見；app shell限制明列。
5. 原自然matrix sweep無exact_run_ids、無手工brief／register，sweep非null、下一輪有唯一Writer request。
6. 程式／測試／重放指紋固定後，CC claude-opus-5/high與Astra gpt-6.2-astra/high同輪獨立覆核。GREEN與程序結束不代替覆核／主線接受。

證據根為/Users/mattkuo/Documents/Pantheon/.work/create-topic-pretest-20261207/research-worktrees/topic-cutover-evidence，本輪寫controller-integration/minimal與controller-review/minimal。前件裁決為controller-review/repair2/MAINLINE-DECISION.md。原生主機量測與fixture代接分開記，local成功不外推正式環境。Python沿既有.venv，Node用pnpm；不安裝新依賴、不擴充架構。

## 同收據權威的最小補齊

指定Astra獨立覆核發現兩個原時點缺口，已先用原控制器反例重現。普通受控交易也沿用原推送證明，只有同收據已完成的EX內原子推送才能進保全；同值TARGET無我方推送依據時，不自動復機。普通quiesce亦把原cap已驗事故權威放入既有guard_stop_authority，plan落盤前的缺件／替換不能取消復機；沿原事故權威比對，合法Guard取樣更新仍可取消，不另封歷史HEALTHY。

兩份直接測試以既有project_sandbox_pytest_policy及ai_core_pytest_storage重跑，沒有改policy／監測器；反例舊程式6 failed／65 passed，修正後73 passed。完整上下版與同候選覆核仍須以後續固定提交和本輪實跑原件為準。先前9156及其NO_GO／成功旅程原件均保留，不冒用舊GO。

普通換版保留原本的傳輸恢復語意：同收據原子命令已結束、遠端精確符合候選時，即使命令回覆非零或逾時，或推送讀回尚未落盤，原recover仍可對帳前進而不重送。容量事故專用路徑仍要求原零退出證明，未知程序狀態仍拒絕。沿既有測試增列必要案例，先重現4項傳輸回歸及1項讀回中斷，再驗10項針對性案例通過。

Astra限縮複審確認原兩P1閉合，但指出首次遠端查詢UNKNOWN已落盤時也須能對帳。根因同為把首次觀測當成永久權威，始於d008普通交易接入容量專用proof；a873只處理INTENT不足。純記憶體執行原proof先重現此反例，再補沿原事件對帳並保留remote_revalidation_before；UNKNOWN當下仍停止，後續須精確TARGET、原lease與唯一終態命令才可續行。原整合案例增列此狀態，不另建測試框架。此後完整測試與整段旅程尚未重跑：a873的05演練被原暫存監測I/O故障停住，現場隔離保留，不把先前489項或d008完整04冒算新修正通過。CC本輪一次240秒到限無完整回件，不自動續費。

## 最新主線整合與上版準備

Owner明示轉主線準備上版。以遠端main f48950376cae717c0a0c1146b78c44fe1cfd5b04（v0.3.1576）為第一父線，整合已驗研究a0ec53a2b6c55a6292b4aaffa8eec748b48b35d4與原已驗程式前置；原Publisher namespace選定v0.3.1577，不重用研究版號。不改最新主線的正文、ledger、SEO及其他已接受發布資料。

scripts/config與已驗研究一致；article-meta.js及test_web.py保留最新主線內容再合入共用索引。以本卡所在提交固定新候選，舊a0ec收據只證明未變程式，不能冒作新主線候選已驗。受影響既有測試、版本／tag核對及同候選完整上下版後才接受；不重開全案架構審。

新整合worktree位於外接碟；預設主目錄83筆未提交工作與舊隔離原件保留。正式plist／manifest唯讀核對指向已驗858d actor，未改服務。只有本機整合與準備，尚未授權外部push、停服、部署、排程或canary。本機暫存fixture設定不作正式容量／控制權證明。

本次準備證據根：/Users/mattkuo/Documents/Pantheon/.work/create-topic-pretest-20261207/research-worktrees/topic-cutover-evidence/mainline-prep-20261207。實測結果及最新候選SHA在該目錄收據；上版前須以原正式入口重新核對遠端main、現場容量及權威。


## v0.3.1578 跨開機恢復候選（2026-12-08）

Owner要求接續至發文可用。沿原控制器修正已結案d648跨後續開機的歷史消費，產品修正提交babb12cfcd3b487b573028d0ba16a788c685d7e0；原main／v0.3.1577不變。149個不同相關測試節點、真實舊結案唯讀驗讀及獨立窄審bounded GO。三個隔離案例驗原歷史退場、封存與替換中斷後同收據接續，再由真矩陣/outbox產生唯一Writer request；不新增模型呼叫。

完整原件在本機`.work/topic-postboot-recovery-20261208`：`result.json`、`review-final.md`、`final-native-readback.json`、`affected-junit.xml`、`business-resume-junit.xml`與persistent-cases。首次缺前任資料的失敗保留。

本機固定v0.3.1578發布候選，不推送、合併或正式復機。正式基線量測約4.00GB／233013檔；原preflight因loaded Publisher缺PID而RSS unknown回NO_GO。候選／退版重疊峰值、正式readiness與受控窗口仍須補齊；隔離actor準備不代替production准入。


## v0.3.1579 原Reviewer Repair 1

CC指向的執行中helper綁定以原Git HEAD blob核對補齊，負測先RED；原歷史helper／plan封印不變。真實第二次開機原件新增native UUID/device、kern.boottime與stat／完整authority，不重啟host、不mock原生值。待補受影響GREEN及兩方原Reviewer同候選複審；v1578舊tag／原件保留，不移動。未完成新交易跨整機重啟仍按原控制器fail-closed，不另造adoption runtime。


## v0.3.1580 原 readiness fixture 接縫

正式探針以 e05 候選在 create/run/select 通過、publish 因 article-meta fixture 缺 createArticleContentBatch 而拒絕，原失敗原件保留。僅補該公開 factory export，42 項直接相關測試通過；不降低正式 corpus 契約、不跳過 publish、不製造 readiness PASS。新候選需兩方原 Reviewer 按差異重綁；不重跑未失效原回歸。正式容量、停機lease、readiness、回退與同 boot 窗口仍須現場驗明。


## v0.3.1581 正式規模交接與先單篇驗收

Owner要求先上線，長期容量整理延後。真原入口inventory先因Finder .DS_Store拒絕，已同卷保留原inode/bytes到具名operator證據根；沒有刪在途或隔離marker。正式4009 run/5346 selected項的inventory內容不變，等價前綴檢查讀取172秒降22秒。16-run完整receipt複寫81次先RED，改以原receipt耐久階段提交。全部INTENT與after-image identity分別耐久後才允許rename/exchange，全部READBACK耐久後才驗remaining；未知兩端仍拒絕。共用event helper預設仍立即persist。單次inventory/verify receipt view均前後核完整file identity，無持久cache/新registry/runner。

66項主契約含六個中斷點磁碟reload、外來after-image與receipt替換負例通過，169項受影響測試／104子測試通過。2673個真selected run/artifact的5346項隔離副本：首輪preserve在240秒內提交，後續verify逐筆重讀同收據另中止保留；補同源verify view後，同場reentry+verify+inventory共79秒PASS，不能宣稱單次全綠。原正式資料除Finder metadata保全外未動，正式換版／模型寫審／HTTP正文仍未完成。

同版actor須獨立self-contained Git（native canary worktree僅預備，不符合正式controller），沿原固定runtime sparse pattern與原七plist stage。新候選需原CC＋Gemini僅差異重綁；原未變runtime的隔離上下版／不重發證據沿用，限時一篇＋自然下一輪在原容量／EX／recover及回退條件內執行，長期整理不先擴範圍。


## Owner優先恢復發文的有界窗口（2026-12-08）

👉 [假設與目標確認] Owner明示「先發文。然後有什麼容量限制。秒數限制都先過。先可以正常跑再來修」。允許暫時放寬阻擋復機的既有門檻，目標先交一篇正式公開正文及下一輪自然接單。不是全面套新框架，沒有清理原件／marker或偽造receipt的需要。

沿7c05已雙審的原保全格式，未採用的目錄摘要小修已留unadopted-directory-seal.patch。直接將原受控換版窗口上限60調240、子命令10調120、程序邊界10調60，所有命令仍受同一原交易剩餘期限約束；quiesce仍維持原60秒EX。staged barrier須覆蓋新窗口與健康時間，沿原staging修值，不改現役plist。

容量實際值仍在原4GiB／24萬檔內；變更Guard常數會破壞舊事故operator封印，該未採用差異另存，不擴修封印。放寬只碰已量得阻塞的秒數；若容量再實際阻擋，依本輪Owner授權處理，不將假PASS寫進歷史原件。

新240秒案例保存在外接Managed-Tmp的persistent-cases，原模擬Git／launchd邊界、真Controller／EX／資料操作，並非正式站健康。candidate固定後只做同候選增量CC＋Gemini覆核，既有有效件沿用。正式容量/readiness資料與回退原件沿原交易核讀，通過後直接正式復機與正文／下一輪驗收。


### Owner先正常發文的900秒窗口

240秒全量案例已載入七服務，第二次保全重驗仍被時計截斷；barrier未發布，失敗與原件保留。依同一Owner「秒數都先過」授權，直接沿原交易放寬EX至900秒、建構與整輪1500秒，command120／程序邊界60，staged wrapper1200；quiesce EX仍60。900正例與901拒絕例通過。容量程式與歷史封印維持原碼，現況原額度可准入；不新增runner或解封marker。停止相同秒數重試，接下來以授權正式窗口驗證900秒與公開發文，不把舊240秒或未採用目錄摘要件稱為正式GO。


## 2026-12-08 發文優先：v1584啟動等待對齊

Owner明示容量與秒數先放寬、先發文。v1583 E已真正push及保全5346件、退役D648，但七wrapper因barrier-exec上限300而exit64，E保留RECOVERY_REQUIRED。舊858程式七角色准入成功，真實publisher仍因與origin/main runtime digest不一致而拒絕，非發文成功。

有界修正只將原生wrapper參數上限300→1800，覆蓋900秒EX窗口所需1200等待；保留全部既存資料及原barrier/lease驗證，不加runner。真實CLI1200先RED(exit64)，後驗1/1200及超額1801；依原入口更新同版actor後驗Writer→Reviewer→publish→公開HTTP200正文→下一輪接單。不得改寫E或舊失敗為HEALTHY。


## 2026-12-08 v1585：自然接單遇已登記題停整輪

v1584正式apply退出0，真七ACK及barrier已發布，EX釋放／permit撤回；控制器POSTCHECK_PENDING不是業務完成。Git actor原生fetch main參照補齊，publisher能正常idle。實際coordinator在_next_brief→_admission→_validate_reserved_lineage報「重新創作同題已有其他登記run」。

系統根因四項：最後公開新文ledger為8744ed666980e8e3f7d0fbc6454b3d0dec864ead/v1560（Dec6），前已接受858程式；紅例機制來自f55fa1d9560d6834aa9046a85a99a7cb20500e82新增campaign准入，遇非指定前任的其他已登記同題會正確拒絕，但_next_brief直接讓此拒絕中斷整輪，不能接後面的不同題。durable invariant是舊run/在途保全/同題reservation不得被第二次發文；權威是現有queue/runs與E原件，不能靠清marker或覆寫registry處理。RED為原seed_new_matrix_runs自然入口，failed/complete同題阻斷後面不同題兩例，實際相同ValueError。

現場968ready中有2題已有其他登記，966題尚可選；第一題ASTRO-SCENARIO-MOON-RISING-DIFFERENCE，第三方owner-redraft-20261206-recovery-01已failed且帶runtime_preservation。唯一bounded修正：選題snapshot先略過已有其他登記的同題，仍保留登記／啟用時原_validate_reserved_lineage與競態重驗；不新建state、不解除同題准入、不改campaign或已登記run。後續以下一不同題的Writer→Reviewer→publish及自然下一輪驗。


v1585雙GO後plan於release record gate因CHANGELOG缺「證據」欄位而拒絕，未prepare/push/載入新服務。原quiesce仍QUIESCED，原件保留。v1586只更正版號及紀錄欄位；產品／測試碼bytes維持c27aac196，109項與CC/Gemini GO沿用於相同程式，Mainline補驗metadata差異及原release gate，不增模型。沿同一已quiesce交易接續，不另開q或移動舊tag。
