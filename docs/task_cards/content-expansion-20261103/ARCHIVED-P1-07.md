# P1-07 舊證據封存索引

55 份歷史原件，包括舊候選 patch，對應舊差異的 17,579 行新增；原件不作為現役 runtime 或正式啟用的證據。程式原始碼、測試及未結案規格沒有在這次清整中刪除。

## 回復方式

- [可攜原件封存](archive-20261209/p1-07-originals-20261209.tar.gz)，SHA-256 `0444c10811f6f95c4beac89131e173a77805eb4541a81e61578812b862441a02`。壓縮檔內 `MANIFEST.json` 與下表保留每份原件的路徑與 SHA-256。
- 在新的空白隔離目錄解壓查閱；不直接解壓至現役工作區，不執行封存內的 runner、patch 或部署命令。解壓不代表恢復服務。
- 原本機 Git 快照 `706b26de4a6fcbad3920194f989cd3ed2c6d63a1` 只作歷史來源身分；公開來源不保證包含該物件。獨立回復應使用上面的可攜壓縮檔。
- 舊 README 的原路徑連結須先還原相關原件才能查閱；其他未隨封存交付的證據不在本包保證範圍。

## 原件清單

| 原路徑 | SHA-256 | 舊差異新增行 |
| --- | --- | ---: |
| <a id="file-2329210938cd"></a>`docs/task_cards/content-expansion-20261103/CANDIDATE-CONTENT-P1-07.patch` | `bd8c670317a6bfc58124787a5dc3c155d6256078bcac8c51e320fd3a5424241c` | 1067 |
| <a id="file-b332bd1b86ce"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/agg-bypass-cli-reject-receipt.json` | `709f763195e3c9b11c8e8d346f865fcd8af918860fd0ded2bb282acc0d628e1c` | 34 |
| <a id="file-1e849376e81b"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/agg-ledger-fault-receipt.json` | `13e662126d26d77955aae817be15aeeef441afefc650c0a9ff14ee98e623de81` | 501 |
| <a id="file-50c3c981ed59"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/agg-ledger-fault.log` | `aef6f6a770a668cfb9a7bb87836756ebb01db6af6453852626da8ad27e60ad9c` | 880 |
| <a id="file-7cf55e0aa2bc"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/agg-ledger-reconcile-receipt.json` | `3c2ed1e8cd5d40b72aa239e2931ce1e9e17e6e4b511077107389b4a5b655573a` | 50 |
| <a id="file-7a967faae2ef"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/agg-stop-receipt.json` | `a4a35920da7946b78a4932d7614fe45d24c16502a1a7b23b6e3efb027c5e696d` | 618 |
| <a id="file-f2a6d35e5620"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/agg-stop.log` | `8471a73856f4e8c0caaa9283397fb6bb068c6b19bc217fb0ee111ec9985baca2` | 858 |
| <a id="file-47bb41828474"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-dry-run-receipt.json` | `025a0609952dda1086e318b52e07e921a96ecdea0f972eb8828cb22176fb18ef` | 36 |
| <a id="file-bfd437f5eef7"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-n2-receipt.json` | `d0f97997bc1de55f08b4655325d5eda0dfa4349a1210d4dec4a72ef626998a8b` | 115 |
| <a id="file-8df5d93877b0"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-n2-stderr.log` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` | 0 |
| <a id="file-c48557cc1202"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-n2-stdout.log` | `a732974a3c9a585a10d817e62b6ae52711af8ca76de1d2bf83f05137f8887b4d` | 858 |
| <a id="file-d5c3478170ca"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-preflight-receipt.json` | `89ce7ae0f83963321341ea4c710c2345e86c26278fbdc31402aeeb8c778e3885` | 36 |
| <a id="file-f4b68d27ed0c"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-real-runner.py` | `47c6dd06811d04ff3e43b8b5eb5cf2a7c9d72438b35ebc638099a148af9dbedf` | 97 |
| <a id="file-21b1e9e5a11f"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-single-dry-run-receipt.json` | `758deca6747ea7ec879a56473158903a33d96558b020f0a8fd1c630a5e32513d` | 35 |
| <a id="file-5c5c391ba563"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-single-preflight-receipt.json` | `c53ccffde42e2e979cc7edb0af0e21e8cdf428987167cd8eb0403a9669486707` | 35 |
| <a id="file-50d2aa0ecabd"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-single-receipt.json` | `e598ceafc16c23cf2568710326934e791a5591f0c6884f379ec5b8d76c8444bc` | 109 |
| <a id="file-e101c007f07e"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-single-runner.py` | `aeac64fd0b58aa074e8fe408b6f845ccd148edfd70f985535d3e2c5af5b4b489` | 98 |
| <a id="file-5fd1532de81d"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-single-second-receipt.json` | `4b0750b7849a6e4f8a0e56d2528fa92ef78e75aff21c1e565131542fba8171e0` | 85 |
| <a id="file-a97158d9a71b"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-single-second-runner.py` | `d2a2905e03592fce88685d93177038e97a0ad0277bd4154a2296ab315bea5da7` | 98 |
| <a id="file-2d20900f8b89"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-single-second-stderr.log` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` | 0 |
| <a id="file-ed18333b05a8"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-single-second-stdout.log` | `a676518829fb5eb0b79a7d2a1319c45247eeab82ac37b1a2362a09439cc81c77` | 858 |
| <a id="file-ab0b9ba11446"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-single-stderr.log` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` | 0 |
| <a id="file-3ff59208aa93"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/cli-single-stdout.log` | `1a40ae5e50dd7af67cef0aae3d5a42d0b3fd9ecfea2f77881302fe366d7dc756` | 857 |
| <a id="file-9b499af7a1e6"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/finalcli-dry-run-receipt.json` | `f984ea114d6b71f9d48cd2b11471fa4ee64f8343d4653de5a8e2efb600ebd391` | 36 |
| <a id="file-e1713aaa7275"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/finalcli-n2-receipt.json` | `9b5232e4c6fad9d83be9f7acc0989e1a5ef05b0c302263c7999db03ba4fa3514` | 115 |
| <a id="file-22ffe6a987f1"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/finalcli-n2-stderr.log` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` | 0 |
| <a id="file-36aeaab34fcd"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/finalcli-n2-stdout.log` | `0547fca8f9a7885072325f6dd9aa4aadfbe179c90bd21dd833cfc32b2f0280d7` | 858 |
| <a id="file-3c36e6534c4d"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/finalcli-preflight-receipt.json` | `517395f951a898530022943e2134545d7ccef51b7fe82da82c9f29bb225f9522` | 36 |
| <a id="file-0e079edc2a06"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/finalcli-real-runner.py` | `f40eefd91925a4577778d92ab3ad27bb6dcc57f7204451c919a21008d319624b` | 97 |
| <a id="file-80547d80f433"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/finalcli-runtime-manifest.json` | `db34e9973d3e88419f52d785e6e84652b306d9a212e8dd3694591323bb2f1e52` | 27 |
| <a id="file-4ee9e3791b70"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/git-refs-receipt.json` | `7efb78971c79612a2fb0845f3b99aa0acc9ca5e2829e360c28fb72e19c1b461b` | 41 |
| <a id="file-7723ff75f5f1"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/isolated-cli-runtime-manifest.json` | `a92774d3abfee1179cebe3dee24e11b8ed827dff941a9bff20a8acd9d4f40f29` | 27 |
| <a id="file-e8779020700f"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/n10-ledger-fault-receipt.json` | `709a1f4f3ac3088bb543c2e5f46ffbdd90031f19b24642274a1eb32962de637d` | 693 |
| <a id="file-6968bb12898e"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/n10-ledger-fault.log` | `cffb52ecf19114f599dc319a8bcdfd1fa3f6c6e29edac5ebc18a0ab3a9fa7989` | 887 |
| <a id="file-ef6049e85f91"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/n10-reconcile-receipt.json` | `0e2b95fecdf8dc46b3844a6ece3ba71ebcc3adbbcca673d1bcafb0d3945888b4` | 132 |
| <a id="file-f01451fba3ad"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/n2-receipt.json` | `b358acc6e178683f15239bdd18fc21e1227cb4eca48000b1a89b9df135031df7` | 505 |
| <a id="file-fa85b045727b"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/n2-retry-receipt.json` | `b73414403e335f91f92840fa981932d61322386fbc8da6b9fae52b2ecf4d19df` | 565 |
| <a id="file-d76238917f88"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/n2-retry.log` | `0aa6af9211eb50bcdd867c24c2226cd1413759674c317f4860db9cafa4458a79` | 858 |
| <a id="file-7500c6d85e15"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/n2-stop-receipt.json` | `ed6a01575a51f2f4945b9eeb8c5b73d4d667eb877e49b7046ca0919c537624cb` | 618 |
| <a id="file-d7217dbc2f76"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/n2-stop.log` | `2b521efca26f6301520f5091fbf18714bb65f513bece0af11a6cfe734b2b9dc1` | 858 |
| <a id="file-6c4306e32f45"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/n2.log` | `c4b55123ca8a5e90397547c0202382ebf60855173561b4d7136b33b6e0826d2a` | 855 |
| <a id="file-dc33cf95c15e"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/quota-at-cap-receipt.json` | `3176e846685a4e038be405fd5728ef8dc453b82f9857fbaf002266bd13db89eb` | 78 |
| <a id="file-ac98cc22e09f"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/quota-at-cap.log` | `122050994d413fd92d88fafc79bf8469838c414a02fa6fbb600854eb442473ce` | 16 |
| <a id="file-7d6df0eaf5a2"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/quota-over-receipt.json` | `3c6c8a4c0ee1642910f457a3c719f43ebb23798f456fcca1f5a1c12f273765a9` | 78 |
| <a id="file-c3c277ea1914"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/quota-over-retest-receipt.json` | `752e34205d124d153c00333aed25c15e854acd1799f205e06e393ff9f331f2cf` | 78 |
| <a id="file-67189f4eec9a"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/quota-over-retest.log` | `c8cc471e354020eb1b7876297c6b0247248d636e147c217a50c3944244d3dabe` | 16 |
| <a id="file-9ae5c09e83dc"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/quota-over.log` | `a34f279f7fda01fafad4c0d6a7a91934ceebd3f8e251a8cf5de0b9b8ed413ee6` | 16 |
| <a id="file-314d4e5748f7"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/quota-projection-receipt.json` | `2bfe10f1d7eee272fb3358727651ee23d8e0e167fd3ba5071b44dc59d38ab105` | 304 |
| <a id="file-16b4bee4db95"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/quota-under-n10-receipt.json` | `72ea522897bfc962411a409cd13c308dc282d55a3a260e3ed1ae28c88450711b` | 805 |
| <a id="file-d32b09ac32ec"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/quota-under-n10.log` | `30222f71877c99bfb7c8e80af8d0df82fa6c6a55c1a27b598c07741c81d6dced` | 866 |
| <a id="file-85957d695696"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/real-git-runner.py` | `08db66d8f1c6c59d5c3feb3597aa8f694cee73c56e31e9d7fd2dbd46c5964a5d` | 136 |
| <a id="file-2b20d2805b31"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/repair2b-evidence-index.json` | `72f82cfe12545493065558a79719dceeb8f64cc9fceaed030fa62c5a50fcb680` | 99 |
| <a id="file-c7ce9039a13d"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/repair2c-evidence-index.json` | `e3375957b81cf30991ff91a8502df634aea0b0d35e90b169bf28ea216606f26e` | 94 |
| <a id="file-2bdbf83521ad"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/review-recheck-receipt.json` | `8b6527dc7c962cbea59150547edfe94be9b68088c528fb07c823450ab6102057` | 32 |
| <a id="file-1ecf8c51036c"></a>`docs/task_cards/content-expansion-20261103/evidence-p1-07/snapshot-receipt.json` | `d781d93f8afb07c541d2b9b879596a516b9495fcbecc68f444669d3af25f2a7e` | 428 |
