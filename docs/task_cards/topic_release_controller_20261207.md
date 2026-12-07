# 固定上下版控制流程整合

👉 [假設與目標確認] 在原 Publisher／Guard 控制器建立固定可重跑的上下版、在途保全與恢復流程。沿研究分支 codex/source-research-topic-cutover-20261207-103949，只做本機隔離演練。Owner 已於2026-12-07核准第二輪整包修正五項P1、歷史容量事故退場及同候選Astra／CC複審成本。

## 固定流程與權威

1. 以原 quiesce 停止七服務、排空工作，封印當前 manifest／plist／根目錄與 shutdown lease 身分。
2. 原 plan／prepare 封印候選、全部已登記 run 及其 executable request 清單。未知 owner、未決發布、歧義或漂移先拒絕。受控 target-only 必須明示 preserve_inflight=true。
3. 原 apply 在 controller lock及實際 shutdown EX下執行副作用。若現役Guard仍含歷史結案，先以原cap.inspect／原reader驗已安裝世代的完整結案、外層terminal READBACK與固定原件，逐位元封存，再固定after image及INTENT，原子移除已驗RECOVERED欄位。原capacity helper、Guard及runtime reader不放寬。open／UNKNOWN仍停線。
4. 同一EX內逐件保全pending、processing、approved但未發布的原件及已發run的可執行殘留。沿原registry保留歷史ID，綁定原件及收據，不重用ID、不誤接晚回件。published／superseded沿原ledger mode、article set及lifecycle核對。
5. 安裝原七服務wrapper、七ACK、barrier，撤permit並釋放EX後驗自然tick。TARGET及合法published descendant都不得帶未決publication marker進HEALTHY。
6. 上下版一律沿同一控制器。回復以當前已發source的descendant恢復已驗scripts／config tree，保留app／公開正文／ledger。原HEALTHY權威需完整health、EX釋放、permit與七自然終態及barrier／ACK；prepare封存位元相同的manifest／healthy原件，避免原receipt正常recover影響新交易。
7. 原recover只收斂同一receipt。保全或歷史退場開始後cancel不可恢復舊服務。只認封印before／after；未知current／archive／image保留並停線。barrier後只讀回，容許已驗原Guard正常監測前進，不重啟已准入服務。
8. Publisher沿既有isolated transaction worktree發文，runtime actor／manifest／plist保持原身分。發文後重驗原正式入口，下一Coordinator週期必須自然接單。不得直接在actor呼叫底層發文函式代替正式流程。

## 最小範圍與取捨

只修改原promotion controller、同職責release preservation helper、兩份回歸測試及本卡。沒有新增CLI、registry、DB或runtime。更少的修改無法封住跨版本在途及歷史事故的生命週期；更大的Publisher／runtime重寫沒有實測需求，不吸收。controlled release push與既有非受控caller保留原序列化契約。

## 驗收與證據

五項P1沿原Worker實作後停止writer，主線才整合歷史退場，維持sequential single writer。Repair1的NO_GO與所有失敗原件保留；本輪同候選尚須完整旅程及雙審，不能以單組GREEN放行。

本輪證據根為 /Users/mattkuo/Documents/Pantheon/.work/create-topic-pretest-20261207/research-worktrees/topic-cutover-evidence/controller-integration/repair2；覆核快照及回件寫入同證據根的controller-review/repair2。

主要測試為 tests/test_topic_release_controller.py、tests/test_topic_closed_history.py，以及原controller／promotion／D648三份既有回歸。合併473項及104個子測項通過，見full-regression-final.log。新歷史退場測試含實際EX、原finalize／inspect／reader、七個中斷點、跨程序receipt讀回、原件漂移、native boot／volume drift、未完整結案與准入後Guard前進。主機歷史封印、launchd／程序表及感測採具名fixture adapter，不能視為正式主機證據。

完整重放入口為證據根的full_cycle.py、final_return.py、business.py、closed_history_adapter.py及verify_publication.py。使用已保存Writer／Reviewer回件及本機Git目的地，原controller實跑UP→新版發文→歷史結案退場→在途保全→DOWN→晚回件拒收→舊版另發→自然下一輪，再讀實際發布提交的本機HTTP200與正文。Git只clone／fetch／update-ref，Publisher push=false，測試另行執行。正式runtime身分、原隔離transaction及shared lease均驗回。

曾發現重放腳本直接在actor commit的偏離，原件與修正理由見HARNESS-LIFECYCLE-DECISION.md；未因此改動產品runtime契約。Git local clone與自動maintenance競態改採file transport，fixture缺少正式model route及boundary kwargs、lane工作根目錄與transport環境的失敗均保留在逐次full-cycle日誌。

重跑環境為 /Users/mattkuo/Documents/Pantheon/.venv/bin/python、TMPDIR=/private/tmp、PYTHONDONTWRITEBYTECODE=1、GIT_ALLOW_PROTOCOL=file、UV_OFFLINE=1、UV_NO_SYNC=1。業務子程序沿用既有.venv及隔離uv-cache。回復健康原件 /private/tmp/pantheon-local-return.2vrbsyd4 已由完整原validator驗為VERIFIED，必須保留manifest、barrier、七ACK、receipt及Git objects。

## 收斂條件

完整旅程須與送審程式／測試指紋相同，Astra與CC讀同一固定候選、獨立產出正式回件，主線再裁決。CC維持claude-opus-5/high，Astra維持gpt-6.2-astra/high。CC先前配額回報台北14:10重置，配額錯誤不算審查完成。若有新P0／P1或原finding未解除，保持NO_GO並交具體重現；不得自行開第三輪Repair。

原研究線可本機原子提交，禁止push、主線變更及正式環境操作。最終回報須區分程式交付、本機驗收、雙審與主線接受。
