# 主線清整收件（2026-12-09）

## 本機與公開來源

Owner 要求保留舊程式與寫文校正，讓自動發文繼續；本次只整理文件與歷史原件。

本機舊主線由 `0ed5673039277aa72f21f1ac75799e2e8ed1ea37` 收入 `31c4eecf8c9057fc22e7cf02544f9bdc8eb2ab38` 與 `c46502bd15b62d033f59881c02009abf67f8ec32`。兩提交只整合清整文件與保留裁決，原有 dirty、未追蹤資料及其他工作樹保留。

公開來源另從 `e897d6ffebd11fd477397605f93a17f12f4c69dc` 準備：59 份原件及舊 README 在這個來源本就不存在，因此本次只新增 4 份入口／索引及 3 份可攜封存，不把本機舊主線或舊程式歷史整包合併。舊畫面 `+20,181/-94 → +2,207/-94` 是本機特定比較基準的清整數字，並非公開來源的差異或節省磁碟容量。

## 其餘程式與測試

以下是本機舊 WIP 的保留裁決，不表示這些差異已在公開來源採用或通過本輪產品驗收。

| 舊路徑 | 處置與理由 |
| --- | --- |
| `scripts/agy_content_publisher.py` | rewrite 隔離分流已有現役承載；舊 `tmp_path_retention_policy=failed` 改動未採用，保留原件。 |
| `scripts/agy_seo_copy_pipeline.py` | 四片段量測與每欄字數提示會影響寫文校正，不吸收。 |
| `scripts/gsc_client.py` | 舊 `query_site_pages` 是未採用的 P2 提醒查詢，保留。 |
| `scripts/gsc_daily_cycle.py` | 舊 watcher 接線未採用，不改現行每日入口。 |
| `scripts/install_agy_gemini_coordinator_launchd.sh` | 舊 rollback 與現役有差異，沒有本輪逐副作用回退驗證，不覆蓋現役安裝器。 |
| `scripts/pantheon_content_capacity_guard.py` | 現役已有後續服務範圍／incident 接線，不倒灌舊恢復程式。 |
| `scripts/pantheon_content_runtime_manifest.py` | 現役已有 activation／receipt／barrier 接線及後續 lease 差異；舊版跨版相容未在本輪重驗。 |
| `scripts/pantheon_content_runtime_promotion.py` | 現役已有 Publisher guard 入口；舊 1,044 行增量不整包搬入，不啟動控制器。原 UNKNOWN／RESUME_REQUIRED 限制不在文件清整中解除。 |
| `tests/test_agy_content_publisher.py` | 舊隔離與 retention 測試保留，不取代現行測試。 |
| `tests/test_agy_gemini_coordinator.py` | 舊 G3 rollback 測試與現行不同，未宣稱等價涵蓋。 |
| `tests/test_agy_seo_copy_pipeline.py` | 隨未採用的寫文候選保留。 |
| `tests/test_publisher_release_test_retention.py` | retention 候選未採用，本輪沒有宣稱其五項測試正式通過。 |

另保留 9 份規格／研究文件：內容 backlog、prior-art registry、GSC daily pipeline、部署 workflow，以及 P1-01、P1-02、P1-03、P1-06B、P1-07 卡片。題庫、lineage、吞吐及批次規劃狀態不由本次清整改判完成。

額外未追蹤的 GSC watcher／測試及三份 pubguard 測試仍保留在原本機工作區；未知 `.tools/`、證據目錄與歷史工作樹未清除。它們不包含在這次 7 份公開文件中。

## 驗證與邊界

三份封存保留原始 bytes；以內附 manifest、索引與檔案 SHA-256 驗證 59 份原件及完整 README，並在新隔離目錄解壓核對。解壓後的歷史命令只供查閱，不應執行。完整 README 的其他證據連結未必全部可用。

本次不修改 app、scripts、tests、config、版本 tag、寫文參數、actor、launchd、排程或正式 marker；不停止或重啟自動發文。有效產品驗收沿用，文件送審不取代產品、跨版恢復或正式環境的放行。
