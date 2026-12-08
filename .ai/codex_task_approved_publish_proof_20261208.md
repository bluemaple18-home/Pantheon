# APPROVE 稿件的 Publisher 證據阻塞修正

Owner 明示：先修5筆APPROVE無法發布，寫文校正不動；同一固定候選經CC＋Gemini雙審通過後上線，驗到實際新文Writer→Reviewer→publish→公開HTTP200正文。沒有新增原生Goal或token budget授權。base=22c36e1e160f3db9ee002a96d201bb0630af4402，分支codex/approved-publish-proof-20261208；現役manifest原路徑保留，不接管專案其他主線。

已接受：文章列表降載v1587已公開驗證；原受控換版、保全、七ACK/barrier、lease/permit收束與容量guard沿原卡，不另建runner/registry/DB/FSM。CodeGraph原對話已有Pantheon未索引結果，沿該失敗用定點rg，不重建索引。標準pytest、外接原生暫存；每輪業務原件保存在basetemp外並另保全進本worktree。

已驗缺口：16:48至19:02，17筆新run、10份候選、5份review標APPROVE卻被Publisher quarantine reason「create redraft fresh Writer/Reviewer proof rejected」，實際0發布；另5REJECT、4provider失敗、1換版前未產稿、2在途，不能說全部都是內容或API失敗。5份原稿現保全於 /Users/mattkuo/Documents/pantheon-control-v1587-20261208/preserved-inflight（000005/000010/000006/000009/000002），實體run_dir已改名；不得拿保全後改名造成的identity拒絕充作原始故障，不改原件或清quarantine/marker。最後成功新文ledger為8744ed666980e8e3f7d0fbc6454b3d0dec864ead / v0.3.1560（12/6 21:35），引入commit、durable invariant、真RED須在修改前閉合。

調查邊界：create_redraft.validate_lineage → Publisher._validate_redraft_publication → reconstruct_create_outputs；對照原Writer/Reviewer operation、outbox原request/result及producer真正呼叫的prompt/schema和attempt生命週期。先區分壞原件、錯接線與有效拒絕。只修實測直接缺口，保留fresh proof/lineage/日期/模型異同/雜湊驗證與原回退。寫文模型、prompt校正、字數、摘要限制、禁詞、policy、配額、排程與guard均禁止更動。

可改檔案先限定 scripts/agy_content_publisher.py、必要時 scripts/agy_seo_copy_pipeline.py 的非寫文校正驗證接縫、直接相關tests及本卡／release metadata；擴到其他產品檔先有具體measured gap記在本卡，不預設擴修。禁止正式mutation直到真RED→最小GREEN→同候選雙審；正式上線沿原quiesce→plan/prepare/apply/recover，保留舊actor。5份既有保全稿能否安全接回由原生相容入口裁決，不偽造新receipt／新run；必要新稿沿原排程與已校正Writer/Reviewer，不手動假造APPROVE。

驗收：原失敗可重現且可轉綠、五份證據接線核對、壞證據仍fail-closed、受影響發布測試、原子commit；CC/Gemini完整同版獨立回件、正式前置與資料保全、至少一篇真新文公開可讀及下一自然單。只問新產品決策或超出Owner既有成本授權的Repair2，不因本卡重置既有失敗歷史。


## Owner 優先確認的基線與回退

2026-12-08 實測：遠端main、annotated v0.3.1587 tag所指commit、現役publisher actor HEAD三者皆22c36e1e160f3db9ee002a96d201bb0630af4402，actor clean；現役manifest digest=1f07e6d20df159ea7fd516efd1f3a6443dc8736ee23d15b4f46a9c69ac3b2c6e，runtime digest=75622b6b6c0760408ee83da29cb46ed1bc10919cbcf0dd6f606a3661e50f0fb1。修正尚未動產品，只有本卡。

本輪回退基準＝v0.3.1587程式碼／相容actor與目前runtime資料契約；不是宣稱該版新文發佈已通。測壞留正式不動；正式新版驗收失敗按docs/pantheon_deployment_workflow.md第10節：從已接受source做descendant回退release，恢復此固定SHA的scripts/config，保留已接受文章與ledger、逐件保全在途，補版本/tag/manifest相容材料後沿同一控制器退版；中斷用同receipt recover。不reset main、不移動v1587 tag、不覆蓋queue/state整包備份。舊actor與原manifest來源目錄保持原位。本輪正式授權亦涵蓋這個明示故障條件與回退目標，既有Rule24/25及回退實測前置仍須成立。

回歸四證據現已核：最後成功新文為v1560/8744；新fresh-proof gate由f55fa1d9560d6834aa9046a85a99a7cb20500e82引入。五份真稿的同run namespace、Writer/Reviewer operation、原request prompt/schema、raw result hash及reconstruct_create_outputs重建候選/審核/repair counts皆逐份一致；尚待定位完整Publisher拒絕點，不拿已保全改名的目錄當原失敗。durable invariant：新稿必須沿原run/雙角色真回件發布；queue/原request/result為authority，promotion保全不消除先前quarantine，也不得憑review字樣強開publish。


## 測得的完整接線缺口與單一有界修正

1. 實際Publisher formal環境經 create_redraft.validate_lineage→_validate_reserved_lineage→_registry 讀到已有DanglingActiveRunTerminalized歷史紀錄時，呼叫coordinator.terminalize_dangling_active_run(execute=False)，後者的_read_run_state_by_id硬驗Coordinator service_label；現役Publisher明確是Publisher，故RuntimeManifestError: formal runtime environment is incomplete。不能冒稱Coordinator、清PANTHEON_FORMAL_RUNTIME或繞過caller正式驗證。最小方向是將既有終態收據的純讀驗證從mutation入口抽成薄fact helper，重用原身份／digest／missing-dir／receipt核對；coordinator mutation仍維持原准入，create_redraft的既有只讀registry/previous reader沿真caller讀fact。

2. 現役Publisher plist無AGY_GEMINI_MODEL_ROUTE_CONFIG及其DIGEST，但同世代Coordinator與new lane已有固定1ed24743202ff953bf32d07d570602e61c77194df45889cabc93b13495945e0e。單獨model_route_config_from_environment在真Publisher環境ValueError formal model route config identity is incomplete；加同Coordinator既有path/digest即PASS，writer仍gemini-3.5-flash-lite、reviewer仍gemini-3.1-flash-lite。沿原Publisher installer/preflight接入相同不可變route identity，缺／錯pin仍fail-closed；不改config內容或模型。

允許範圍因此明確擴到 scripts/agy_create_redraft.py、scripts/agy_gemini_coordinator.py 的唯讀終態proof seam、scripts/install_agy_content_publisher_launchd.sh、必要publisher template/runtime-manifest preflight、直接相關tests。不是新增共享框架。先以原fixture加入歷史terminalized紀錄與Publisher caller做真RED，並驗installer route pin；正式Mutation等雙審GO。

初次完整副本因缺歷史terminalization authority造成registry digest mismatch，第二次僅設FORMAL_RUNTIME但未帶整個manifest也不足；均是診斷環境失敗，不能算產品RED。已轉為現役完整env與原權威只讀對照：5份原稿離線純native驗證PASS、formal會走到上述Coordinator身分誤判；模型route缺pin另有直接真env對照。所有失敗原件均保留，詳pointer的persistent-cases。


## 有界 writer 交付（2026-12-08；未 commit）

基線／回退：v0.3.1587 / `22c36e1e160f3db9ee002a96d201bb0630af4402`；分支 `codex/approved-publish-proof-20261208`，HEAD 仍為基線。
本輪只交可審查 dirty 候選，不 commit／push／部署。未使用 paid models；未改正式 queue、launchd、marker、ledger、quarantine 或五份保全真稿。五稿恢復由 Mainline 沿原授權處理。

實作：create_redraft 的 _registry／_previous 改讀既有終態 fact helper。原 receipt identity、missing-dir、state、after、digest、receipt 相對路徑核對全部保留，補讀取期間前後 bytes 核對；不建立鎖／狀態／收據。mutation 仍驗 Coordinator 正式准入，原 lock／CAS／write／receipt 部分不變；Publisher 不得 plan 或 execute mutation。

Publisher installer／template 接同 Coordinator 的 `.pantheon-model-routes/model-route-config-<digest>.json`，source config 不變；新 target publisher_plist_preflight 對 pin／實際內容／actor source digest fail closed。**publisher_plist_receipt 維持舊 cohort 缺 pin 可讀**，未將新 target gate 下沉到舊 live receipt。配置 identity 仍為 `1ed24743202ff953bf32d07d570602e61c77194df45889cabc93b13495945e0e`，writer `gemini-3.5-flash-lite`、reviewer `gemini-3.1-flash-lite`。

Owner 補充的發布回歸接線：agy_content_publisher.py 僅在原 TEST_COMMAND 追加 `tests/test_create_redraft_publication.py` 一行；PREFLIGHT 與其餘產品內容逐字未變。沿原 release 分派測試驗到先 preflight 再完整命令，以及 preflight/full failure 的原行為。

### 真 RED／最終 GREEN 與失敗分類

所有命令 cwd：`/Volumes/VibeCode/Development/Codex-Worktrees/approved-publish-proof-20261208/Pantheon`。實際環境：`TMPDIR=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/tmp`、`XDG_CACHE_HOME=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/cache`、`PYTHONDONTWRITEBYTECODE=1`。以下為當時已實跑命令；RED 所在版本是修正前產品＋新增回歸，不能期待在最終候選仍 RED。stdout/stderr 在同名 .log，exit 在 .exit，JUnit 在 .xml；每次 tmp fixture 隨即保全為 persistent-cases/<name>-fixtures，不覆用 basetemp。

- `red`：exit **1**；產品 RED：完整 Publisher formal 已通過自身准入，_registry 與 _previous 均在 Coordinator 角色硬驗失敗。

```bash
/Users/mattkuo/Documents/Pantheon/.venv/bin/python -B -m pytest tests/test_create_redraft_publication.py -k test_formal_publisher_accepts_terminalized_history_without_mutation --basetemp=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/tmp/red -p no:cacheprovider -q --junitxml=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/persistent-cases/red.xml
```

- `route-red`：exit **1**；fixture 失敗：新增 plist 未設 0600，不算產品 RED；保留原件。

```bash
/Users/mattkuo/Documents/Pantheon/.venv/bin/python -B -m pytest tests/test_pantheon_content_runtime_manifest.py -k publisher_route_pin --basetemp=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/tmp/route-red -p no:cacheprovider -q --junitxml=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/persistent-cases/route-red.xml
```

- `route-red-valid`：exit **1**；產品 RED：修好 0600 前置後，6 個缺／錯 pin 反例 DID NOT RAISE，正例通過。

```bash
/Users/mattkuo/Documents/Pantheon/.venv/bin/python -B -m pytest tests/test_pantheon_content_runtime_manifest.py -k publisher_route_pin --basetemp=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/tmp/route-red-valid -p no:cacheprovider -q --junitxml=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/persistent-cases/route-red-valid.xml
```

- `green-focused`：exit **1**；fixture 接線失敗：已越過歷史終態，但完整 formal fixture 尚未帶 route pin；2 失敗、13 通過，不算最終 GREEN。

```bash
/Users/mattkuo/Documents/Pantheon/.venv/bin/python -B -m pytest tests/test_create_redraft_publication.py tests/test_pantheon_content_runtime_manifest.py -k 'formal_publisher or publisher_route_pin' --basetemp=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/tmp/green-focused -p no:cacheprovider -q --junitxml=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/persistent-cases/green-focused.xml
```

- `green-wiring`：exit **1**；fixture 失敗：Coordinator 測試參數遭迴圈 label 遮蔽；installer 新測試缺 pipeline import。6 失敗、18 通過；未放寬產品 gate。

```bash
/Users/mattkuo/Documents/Pantheon/.venv/bin/python -B -m pytest tests/test_create_redraft_publication.py tests/test_pantheon_content_runtime_manifest.py tests/test_agy_content_publisher.py -k 'formal_publisher or formal_coordinator_retains or publisher_route_pin or publisher_installer_stages_coordinator_route or publisher_installer_route_pin' --basetemp=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/tmp/green-wiring -p no:cacheprovider -q --junitxml=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/persistent-cases/green-wiring.xml
```

- `green-wiring-final`：exit **0**；GREEN：25 通過；含舊缺 pin receipt 可讀、新 target 缺／錯 pin 拒絕、Publisher 唯讀與 Coordinator mutation。

```bash
/Users/mattkuo/Documents/Pantheon/.venv/bin/python -B -m pytest tests/test_create_redraft_publication.py tests/test_pantheon_content_runtime_manifest.py tests/test_agy_content_publisher.py -k 'formal_publisher or formal_coordinator_retains or publisher_route_pin or publisher_installer_stages_coordinator_route or publisher_installer_route_pin or old_publisher_receipt_without_route' --basetemp=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/tmp/green-wiring-final -p no:cacheprovider -q --junitxml=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/persistent-cases/green-wiring-final.xml
```

- `green-regression`：exit **0**；GREEN：189 通過；受影響 redraft／lineage／manifest 原測試，非全庫。

```bash
/Users/mattkuo/Documents/Pantheon/.venv/bin/python -B -m pytest tests/test_create_redraft_publication.py tests/test_agy_create_redraft.py tests/test_pantheon_content_runtime_manifest.py --basetemp=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/tmp/green-regression -p no:cacheprovider -q --junitxml=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/persistent-cases/green-regression.xml
```

- `release-dispatch-red`：exit **1**；產品 RED：原 TEST_COMMAND 尚無本次發布回歸檔，count 0 != 1。

```bash
/Users/mattkuo/Documents/Pantheon/.venv/bin/python -B -m pytest tests/test_agy_content_publisher.py::test_run_release_tests_runs_fast_preflight_before_full_gate --basetemp=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/tmp/release-dispatch-red -p no:cacheprovider -q --junitxml=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/persistent-cases/release-dispatch-red.xml
```

- `green-installer-dispatch-coordinator`：exit **0**；GREEN：58 通過；原 installer、release 分派／失敗回退與 Coordinator 終態範圍。

```bash
/Users/mattkuo/Documents/Pantheon/.venv/bin/python -B -m pytest tests/test_agy_content_publisher.py tests/test_agy_gemini_coordinator.py -k 'installer or launchd_template_runs_content_publisher or run_release_tests or full_test_failure_rolls_back_updated_date or dangling_terminalization' --basetemp=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/tmp/green-installer-dispatch-coordinator -p no:cacheprovider -q --junitxml=/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/persistent-cases/green-installer-dispatch-coordinator.xml
```

### 持續原件與唯讀現場核對

原件根：`/Volumes/VibeCode/Development/Managed-Tmp/pantheon-approved-publish-bounded-ivgxhcvs/persistent-cases`，在 basetemp 外。`original-terminal-fact.json`：現役 Publisher 原 formal env，6 筆原權威 terminal state／receipt 經新 helper 全通過、前後 SHA 相等；不重建五份稿件、不改 caller label、不假造 receipt。`original-old-cohort-receipt.json`：現役 v1587 缺兩 pin 的原 plist 經 publisher_plist_receipt 相容讀取 PASS，原檔 bytes 不變。兩者只證純讀相容，不代表正式 tick 准入、quiesce 或回退執行。

`protected.diff` 為空；`protected-diff.json` 證模型／字數／prompt／config／policy／guard 無改；Publisher 除追加單行 TEST_COMMAND 外逐字同基線；Coordinator 其他 top-level code 與 mutation CAS/write/receipt suffix 同基線；plist 除兩 pin 外所有欄位（含排程）相等。`candidate.patch` SHA256：`4fe0f69faff57a31aec6e4c66ca47690a03c6e1c9de2fcd75d92e8ababc8eaf6`，逐檔 SHA 在 candidate-sha256.json。bash -n、git diff --check 均 exit 0。

有限容量：實際外接 device 16777240，預算 268435456 bytes。取樣見工具原始輸出：11:29:08Z 860 KiB、11:31:57Z 1412 KiB、11:33:35Z 5208 KiB、11:35:15Z 10008 KiB、11:37:09Z 14788 KiB、11:38:27Z 16868 KiB、11:39:53Z 52880 KiB、11:41:44Z 53680 KiB、11:42:40Z 54612 KiB、11:43:22Z 56464 KiB，間隔小於 300 秒；原生測試以本輪 unique basetemp 執行，未清任何歷史暫存。storage-final.json 保留後續實測 bytes／device／free。未為本輪建立 runner／lifecycle 或排程。

### Exact changed paths

- `ops/launchd/com.pantheon.agy-content-publisher.plist.example`
- `scripts/agy_content_publisher.py`
- `scripts/agy_create_redraft.py`
- `scripts/agy_gemini_coordinator.py`
- `scripts/install_agy_content_publisher_launchd.sh`
- `scripts/pantheon_content_runtime_manifest.py`
- `tests/test_agy_content_publisher.py`
- `tests/test_create_redraft_publication.py`
- `tests/test_pantheon_content_runtime_manifest.py`

另依 Owner 要求只在本卡尾追加交付紀錄；`.work` 使用唯一 `writer-bounded-20261208T1145` 子目錄保全回件，不覆寫 Mainline 的保全或研究產物。

### 尚未驗／未放行

本輪完成本機修正與受影響驗收；未執行完整 TEST_COMMAND 的所有其他測試、正式部署／排程／quiesce／rollback、真新稿公開 HTTP200 或下一自然單，未修改／恢復五份 sealed preserved-inflight。容量／監控／guard／lease／不可變 actor／正式回退相容須由原 Controller 與 Mainline 在固定同版 CC＋Gemini 覆核後續驗；本輪不新增模型呼叫、不以此 GREEN 放行正式服務。

## Mainline 固定送審版

2026-12-08：產品由單一 Worker 交付後停止寫入。Mainline 逐檔 SHA 對上交付原件，核讀 caller／target preflight／舊 cohort 相容與拒絕反例。五份保全稿用原 queue 的唯讀 lineage authority、真 Publisher 環境及同 Coordinator 原 route pin 完整驗 _validate_redraft_publication，五份 PASS 且原稿 bytes 不變；此為只讀接線驗證，不是恢復或發文 receipt。結果保全在本輪 retained-evidence/mainline/five-proof-after-wiring.json。

遠端 main 與 v1587 peeled tag 在定版前仍是22c36e1；v1588 tag 尚不存在。本輪新候選 v0.3.1588：只修兩個實測接線、追加原發布測試一行及必要版本記錄。position：Publisher 證據讀取→create_redraft→歷史終態查證與 installer→target preflight；impact：既有事實可讀，正式 mutation 仍 Coordinator 專屬，新 target 仍鎖原 route，舊 cohort receipt 可讀；failure_recovery：測壞正式不動，正式失敗沿固定v1587程式基準的 descendant rollback，保留資料，尚待原入口正式驗收。depth=Expanded，正式部署與公開新文未驗。
