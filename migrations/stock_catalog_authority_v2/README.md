# 替代目录证据离线复核

当前仅复核上海（`SHSE`）和深圳（`SZSE`）的普通 A 股。`markets` 必须且只能包含这两个市场，各自都须提供 `L/P/D` 三个分片。旧三市审批和回执保留归档。新流程由程序自动复核，不要求独立人工审核人。自动复核会验证结构、哈希、日期、代码范围、生命周期和原件逐行绑定。程序逐项报告原件中的行内容与归一结果是否一致。

当前流程使用自动证据清单。旧版 `markethub-catalog-authority-approval-v2` 及更早审批材料只用于兼容历史记录，不作为新流程的人工签字要求。自动证据清单由程序直接运行结构、哈希、日期、代码范围、生命周期和原件绑定检查。程序不会把清单中的声明当作检查结论，也不会单凭来源字段证明来源真实权威。

自动清单字段为 `format=markethub-catalog-automated-evidence-v1`、`scope`、`target_trade_date`、`cutoff`、`markets` 和 `transfers_sha256`。`markets` 使用相同的固定 SHA-256 证据文件引用格式。自动复核要求每个目标日的快照及事件回执都含固定原件摘要和逐行绑定索引。结构检查结果写入 `structural_decision`，可输出 `automated-evidence-verified`，并附成员清单、摘要和机器检查结果。总体验收会保留未完成的来源覆盖和定位条目，在 `admission_decision` 与 `admission_blockers` 中说明具体缺项。查看 `source_row_checks` 可按回执和分区定位未解析的引用。原件 JSON 数组使用从零开始的 `/L/0`、`/P/0`、`/D/0`、`/events/0`，转板对象使用 `/transfer`。程序对定位到的完整对象重算摘要。采集任务在候选生成前保存原始导出文件 <sha256>.raw，另存 <sha256>.inventory。清单的 format 为 markethub-dated-catalog-captures-v1，包含 scope、target_trade_date 和 captures（原件 SHA-256 到来源名的映射）。由采集作业通过 MARKETHUB_CATALOG_CAPTURE_INVENTORY_SHA256 传递清单摘要。摘要只能证明与该批采集内容一致，来源可信度取决于采集端。禁止从候选反向生成清单。

### Import a pinned acquisition batch

Use the inventory digest supplied by the acquisition job in `MARKETHUB_CATALOG_CAPTURE_INVENTORY_SHA256`. Never reconstruct it from a candidate. For two same-day snapshots, the default command writes indexes, receipts and the manifest into the evidence directory.

```text
python migrations/stock_catalog_authority_v2/import_snapshots.py --target-trade-date YYYY-MM-DD --evidence-root EVIDENCE_DIRECTORY
```

For an earlier snapshot, event segments or transfers, supply a new output directory under an existing parent. The historical import copies only pinned originals and the inventory into temporary storage. It creates the offline review directory only after the automated review passes. The command leaves the original files unchanged and refuses existing output paths.

```text
python migrations/stock_catalog_authority_v2/import_snapshots.py --target-trade-date YYYY-MM-DD --evidence-root EVIDENCE_DIRECTORY --history-output NEW_DIRECTORY
```

Each original uses `format=markethub-dated-source-export-v1`. Supply one baseline per market. Each baseline contains `metadata` and explicit `L`, `P` and `D` arrays, including empty arrays where applicable. The listed population must be nonempty. Snapshot metadata excludes `partitions` and `source_evidence_sha256`. Event exports contain `metadata` with the original count and a separate `events` array. Cover every interval through the target cutoff, including intervals with no changes. Transfer exports contain a single `transfer` object. Event and transfer sources omit the generated `source_evidence_sha256`.

For independent replay, use the returned `evidence_manifest_sha256` to locate `<digest>.json` in the resulting evidence directory. Keep the same external inventory digest. Missing evidence, source mismatches, gaps, overlaps and unused exports prevent acceptance. Successful offline replay does not authorize publication.

```text
python migrations/stock_catalog_authority_v2/lifecycle_review.py \
  --target-trade-date YYYY-MM-DD \
  --automated-evidence-manifest AUTOMATED_EVIDENCE.json \
  --evidence-root EVIDENCE_DIRECTORY
```

结构通过时输出 `structural_decision=automated-evidence-verified`。逐行、时点和采集清单核对也通过才返回 `decision=evidence-verified`，否则返回 `no-go` 和具体缺项。离线程序始终 `production_admission=false`，不写数据库。发布程序需使用相同采集清单重新验证，并检查发布包、成员、交易日历及数据库状态。

旧版 `--approval` 与 `--approval-sha256` 参数只读取 v2 历史格式。新证据使用上面的 `--automated-evidence-manifest` 参数。

所有归一化证据使用 `<SHA-256>.json` 命名。原始资料或原始资料的来源清单使用 `<SHA-256>.evidence` 命名，由各归一化回执的 `source_evidence_sha256` 固定。摘要均对文件原始字节计算。下表各对象使用 `scope=cn-a-share-listing-status`。

| 对象 | 字段与范围 |
| --- | --- |
| 历史审批回执 | 兼容读取 `format=markethub-catalog-authority-approval-v2`、`scope`、`target_trade_date`、`cutoff=asia-shanghai-1530`、`review`、`markets` 和 `transfers_sha256`。该格式保存旧人工声明，新自动流程不要求也不读取此字段。沪深各自固定 `snapshot_sha256`，按顺序列出 `event_sha256` 数组。 |
| 快照 | `format=markethub-catalog-authority-snapshot-v2`、`scope`、`market`、`source`、`source_evidence_sha256`、`as_of`、`complete=true`、`complete_through_utc`、`observed_at_utc`、`partitions`。三个分片键为上市 `L`、正式暂停上市 `P` 和终止上市 `D`，每个分片必须有 `count` 和 `rows`。证券行包含 `code`、`name`、`instrument_type=a_share_equity`、`listed_date` 和 `delisted_date`。后者只在 D 分片填写，其余为 `null`。 |
| 事件段 | `format=markethub-catalog-authority-events-v2`、`scope`、`market`、`source`、`source_evidence_sha256`、`from_exclusive`、`through`、`complete=true`、`complete_through_utc`、`observed_at_utc`、`count`、`events`。每段从上个截止点接续，首段连接快照截止点。没有事件的已确认时段也要提供零行段。 |
| 跨市场转板 | `format=markethub-catalog-authority-transfer-v2`、`scope`、`source`、`source_evidence_sha256`、`from_market`、`from_code`、`to_market`、`to_code`、`termination_date`、`listing_date`、`issuer_continuity=true`。将确认同一发行人连续性的文件摘要列入 `transfers_sha256`。旧市场的终止生效日和新市场的上市生效日都要与各市场输入逐项相符。 |

快照和所有带 `name` 的事件都须提供有效证券名称。复核拒绝空白、去除首尾空格后仅为 `-` 的占位值，以及含解码替换符（U+FFFD）、控制字符、格式控制符、未配对代理码点、行分隔符或段落分隔符的名称。名称内的空格与连字符保留，如 `优刻得-W`。若退市登记中的简称栏为 `-`，须由来源方核实名称并重新提交证据。复核入口不代填，校验失败返回 20。

所有回执以对应日期的北京时间 15:30 为截止点，`complete_through_utc` 写成该日 07:30 UTC。观测不能早于所声明的截止点。事件用 `effective_at_utc` 记录生效时刻，只给生效日的正式公告按当日北京时间 00:00 归一。事件时间须落在前一截止点之后且不晚于当前截止点。同一生效时刻按来源确认的正整数 `sequence` 排序。稳定的 `source_event_id` 在同一市场内不得重复。归一化时以原始事件的发行方与稳定编号确定该标识，独立于回执的来源标签。

同一市场的后继发行人沿用证券代码时，已核实的快照可用 `listed_date` 保留代码的历史上市日，并用 `current_issuer_listed_date` 记录现发行人证券的上市日。两个日期均须由固定的原始证据支持。现发行人上市日须晚于该代码进入市场的日期，且不得晚于快照截止日或该发行人证券的终止上市日。复核输出保留这两个日期，快照仍以同一市场和代码只计一个身份。带此字段的证券作为转板目的地时，用现发行人上市日对账。沪市 600018 的代码沿革见[原发行人终止上市公告](https://finance.sina.cn/sa/2006-10-19/detail-ikknscsi3838647.d.html)和[上交所年鉴](https://www.sse.com.cn/aboutus/publication/yearly/documents/c/10061087/files/5d57e51da9af4c2b946cc14811c6c4c3.pdf#page=278)。

复核分别检查沪深两市的普通股票代码段和来源声明。快照、事件及转板两端都应用同一代码段校验。转板的两端必须分别属于沪深两个市场。存托凭证、权证和投票代码不进入普通 A 股名册。来源仍须证明代码在相关市场和日期对应所申报的证券。 [上交所代码段指南](https://www.sse.com.cn/lawandrules/guide/stock/jyglywznylc/zn/c/c_20260831_10830435.shtml) · [深交所代码区间表](https://www.szse.cn/marketServices/technicalservice/doc/P020260306733846760075.pdf)

### Replay listing events

Use `enter_delisting_period` only when an original event documents a suspended security (`P`) entering delisting trading. Keep the distinct action in the source row and supply the standard event fields only. The security returns to the listed partition (`L`) with its original listing identity. Membership alone does not establish trading eligibility. Record `terminate` on the actual removal date. Reserve `resume_listing` for a documented resumption.

Replay keeps the security in `L` through later segments, renames and code changes until `terminate`. It rejects a new listing suspension during this period. To verify this rule, start from a snapshot preceding entry and include the entry event. An `L` snapshot alone cannot identify a delisting period.

All events include `action` and `code`. The other actions are `list`, `relist`, `replace_issuer`, `suspend_listing`, `rename` and `change_code`. Both `list` and `relist` require `name` and `instrument_type`. Supply the new `name` for `rename` and `new_code` for `change_code`. For transfers, retain each market's effective event and both roster entries. Each code must be in its market's A-share range. See `verified_market_transfers` for the verified link.

用 `replace_issuer` 回放已终止上市的证券代码被同一市场的不同发行人承接。事件记录后继发行人的 `name`、`instrument_type` 和原发行人的 `previous_issuer_delisted_date`。审批绑定的原始材料须分别支持原发行人终止上市和后继发行人承接代码。回放要求代码已为 `D`，且原发行人终止日与已重放记录一致。后继发行人生效时，名册恢复为 `L`，保留代码原上市日和已有的入场日，并以事件生效日记录 `current_issuer_listed_date`。其后可继续应用对新发行人的上市状态事件。同一发行人重新上市继续使用 `relist`。

沪深两市完整覆盖目标日且核对通过时返回 0，输出规范化名册和摘要。缺 P 分片、缺批准、截止点不符、事件时间覆盖中断、跨市场身份冲突或文件摘要不符时返回 20。离线结果的 `production_admission` 为 `false`，正式发布由 `publish_live.py` 重新执行同一套自动准入检查，不需要人工签字。

### 2026-11-19 原件与归一明细

2026-11-19 的目录审批须为沪深快照、每段补齐事件及涉及的转板保留原件索引。审批继续固定归一化回执及其 `source_evidence_sha256`，后者指向同目录的 `<sha256>.evidence` 索引。每份索引使用以下字段。

| 字段 | 核验内容 |
| --- | --- |
| `format` | `markethub-catalog-originals-index-v1` |
| `receipt_payload_sha256` | 去除 `source_evidence_sha256` 后整份归一回执的规范 JSON 摘要，包含市场和适用日期或区间。 |
| `originals` | 原件摘要到其正整数字节数的映射。每份原件在同目录以 `<sha256>.raw` 保存，按实际读取的字节核对。 |
| `bindings` | 快照按 `L`、`P`、`D` 分列。事件段使用 `events`，转板使用 `transfer`。每项的 `coverage` 列出证实完整性或显式空集的原件摘要，`rows` 按归一回执顺序逐行列出 `row_sha256` 和 `refs`。每条 `refs` 含原件 `sha256` 及可复查的 `locator`，例如页码和行号。转板的单行是去掉来源摘要后的整份转板回执。 |

规范 JSON 使用 ASCII 转义、排序对象键和紧凑分隔符 `(",", ":")`，保留数组顺序。自动复核检查交易所、日期、格式、哈希、覆盖范围和逐行摘要绑定。程序按分区重放 JSON 路径并核对整行摘要。自由文本定位和非 JSON 原件目前没有自动读取器，会列入 `unresolved_references`，并附 `reason` 说明原件格式不受支持、路径未定位到对象或行摘要不一致。应按真实原件格式实现并测试对应读取器，不能通过人工签字或清单声明绕过。现行沪深目录的分页抓取清单和单页应答不能代替目标历史日证据。零行的 P 和事件段仍须有原件支持覆盖结论。

复核结果的 `source_provenance` 记录已核验的归一回执、原件索引和汇总摘要。原生定日预检输出同一份 `catalog_source_provenance_sha256`。正式恢复还验证已审核的生命周期复核器字节，并把该证明摘要与实际写入的行情和目录复核绑定。正式日线发布与金融资格从该绑定读回。

### 绑定候选发布归档

从候选归档按原路径提取目录复核入口和 `MarketHub/scripts/local/verify_release_archive.py`。运行目录复核，在原有命令中同时添加以下五个参数。执行流程准备目录清单、发布清单和摘要，再由程序检查它们与固定证据是否一致；无需另找签发人。

```text
--release-archive MARKET_HUB.tgz --release-receipt native-release.json \
--runtime-replay SOURCE_RUNTIME_REPLAY.json --release-approval RELEASE_APPROVAL.json \
--release-approval-sha256 APPROVED_RELEASE_DIGEST
```

发布复核使用 `format=markethub-catalog-release-approval-v3` 和 `review_mode=automated`，并固定 `archive_sha256`、`release_receipt_sha256`、`runtime_replay_sha256` 和 `catalog_approval_sha256`。复核器会逐项检查归档、回执、已安装重放结果和归档成员摘要，不读取人工签字标志。`release_inputs` 填写 MarketHub、QuoteMux 与 QuoteMux Packages 的完整提交，键与项目打包回执相同。`member_sha256` 以归档内路径为键，固定 `MarketHub/install_markethub.py`、`MarketHub/scripts/local/deploy_yosef_server.ps1`、`MarketHub/scripts/local/verify_release_archive.py`、`MarketHub/migrations/stock_daily_dated_recovery_20261205/publish.py`、本目录的 `lifecycle_review.py` 和 `rehearsal.sql`，以及 `QuoteMux_Packages/packages/exchange_official/` 下的 `quotemux_package.json`、`__init__.py`、`source.py`、`contracts.py`、`http.py` 和 `replay.py`。

安装回放回执记录同一归档、三仓提交、五个已安装采集模块的 `provider_module_sha256` 和 `capture_replayed_with_new_wheels=true`。目录复核复用原生发布的归档与回补依赖检查，并核对归档成员和运行脚本。归档须包含 QuoteMux 采集维护锁与 `a_stock_data` 涨跌停快照处理器的可编译声明。所有发布材料及目录证据通过后，输出的 `release` 记录归档、审批和安装回放摘要，并以 `archive_stock_backfill_dependencies_verified=true` 记录归档依赖检查。安装回放日期和目录的证据截止时间各按其用途核验。校验全过程离线，`production_admission` 仍为 `false`。

联合复核普通 A 股定日事实时，另传 `--ordinary-facts-review FACT_REVIEW.json`。发布清单同时固定该回执的 `ordinary_facts_review_sha256`，并在 `member_sha256` 中加入归档的 `MarketHub/migrations/stock_daily_dated_recovery_20261205/preflight.py`。复核器从同一归档运行定日只读预检并检查回执。两项证据日期必须相同，联合复核检查整份名册的市场与代码，包括 `P` 和 `D` 行。两市均须有上市证券，定日事实的上市证券键摘要必须等于沪深目录的 `L` 摘要。日线与复权因子各覆盖有价证券，涨跌停价覆盖全部上市证券，停牌证据按明确的无价证券键计入。普通 A 股事实回执本身不证明证券目录成员，目录仍需提供完整的 `L/P/D` 证据并通过程序复核。

### 原生发布定日预检

从 MarketHub 工作区用原生发布脚本预检准备包。三仓须检出发布清单中的完整提交。目录清单、发布清单和准备包摘要由执行流程准备，程序交叉核对这些文件和已安装内容。准备包、回执和证据目录使用本地路径。如果 QuoteMux 或 QuoteMux Packages 的工作树不在默认位置，可以传 `-QuoteMuxSourceRoot` 或 `-QuoteMuxPackagesSourceRoot`。

```powershell
& .\scripts\local\deploy_yosef_server.ps1 -ReviewDatedStockCatalogRelease `
    -PreparedReleaseArchive RELEASE.tgz -PreparedReleaseArchiveSha256 ARCHIVE_SHA256 `
    -DatedCatalogTargetTradeDate YYYY-MM-DD -DatedCatalogEvidenceRoot EVIDENCE_DIRECTORY `
    -DatedCatalogApproval CATALOG_APPROVAL.json -DatedCatalogApprovalSha256 CATALOG_SHA256 `
    -DatedCatalogReleaseReceipt NATIVE_RELEASE.json -DatedCatalogRuntimeReplay SOURCE_RUNTIME_REPLAY.json `
    -DatedCatalogReleaseApproval RELEASE_APPROVAL.json -DatedCatalogReleaseApprovalSha256 RELEASE_APPROVAL_SHA256 `
    -DatedCatalogOrdinaryFactsReview FACT_REVIEW.json
```

预检对照当前三仓生成的归档清单，并用归档中固定的 V2 校验器联合核对沪深证据、已安装回放回执和程序核验的普通股事实回执。普通股事实回执须事先按原始行情文件生成，本命令校验其绑定和定日范围。成功后输出一行 `markethub-dated-stock-catalog-release-review-v1` JSON，含三个 Git 提交、各材料摘要、沪深 `L/P/D` 计数、普通股事实计数及 `production_admission=false`。此模式无需远端参数，在任何传输、远端查询或数据库操作前完成。

### 隔离库接收复演

按原路径额外提取 `rehearsal.sql`。在同一条发布复核命令中加 `--record-rehearsal`，并通过 `MARKETHUB_CATALOG_V2_REHEARSAL_DSN` 提供本机 PostgreSQL 隔离库的连接配置。库名以 `_rehearsal` 结尾，数据库角色须有创建 `audit` 表并写入回执的权限。两个审批和沪深目录证据全部通过后才连接该库。

完整名册和发布证据在同一事务写入 `audit.stock_catalog_v2_rehearsal`。返回的 `rehearsal.receipt_sha256` 可用于回查，`rehearsal.created` 表示是否首次写入。重试会核对已存名册和回执。`production_admission` 仍为 `false`，复演记录保存在独立审计表。

### 定日目录读模型复演

离线核对包含定日复演模块的发布审批时，在发布复核命令中加 `--review-dated-rehearsal`。该选项验证全部定日复演成员摘要，不连接数据库，也不写入回执，不能与 `--record-rehearsal` 或 `--stage-dated-rehearsal` 同用。

在已有 MarketHub 目录表的本机隔离库中，可同时传 `--record-rehearsal --stage-dated-rehearsal`。自动发布复核的 `member_sha256` 另外固定同一候选归档内的 `MarketHub/migrations/stock_catalog_authority_v2/dated_rehearsal.sql` 和 `MarketHub/services/markethub_api/src/services/stock_catalog_publication.py`。按原路径提取 `dated_rehearsal.sql`。候选和市场覆盖校验通过后，事务同时保存复演回执和既有目录版本表、明细表中的定日 `mhc-v2-…` 版本。`readmodel.stock_catalog_dated_rehearsal` 关联回执摘要和版本。来源记录为 `exchange_catalog_v2`，同步时间取沪深各自最后一份覆盖证据中较晚的观察时间，`fresh_through` 记录目标日。板块、行业及地区在来源没有供应时留空，现发行人日期等证据继续保存在回执名册。

返回 `rehearsal.dated_catalog` 的日期、版本、行数和写入状态。内部目录读函数可用该版本读回 `L/P/D`，默认视图按该版本状态过滤已退出上市的证券。事务核验版本来源、实时映射约束及定日数据的不可变触发器。相同审批与数据重试逐项核对已保存内容。复演不会产生公共 API 的当前版本或可用数据版本映射，`production_admission` 为 `false`。

使用定日目录复演并联合校验普通 A 股事实时，发布审批还须在 `member_sha256` 固定 `MarketHub/migrations/stock_daily_dated_recovery_20261205/` 下的 `preflight.py`、`recover.py`、`publish.py` 和 `publish_impl.py`。正常入口 `publish.py` 先核对有效数据库目标并读取固定回执，随后验证普通事实预检、恢复、导出实现和生命周期复核器的摘要，再从已核实字节执行这些模块。该入口在复演和导出期间复用同一数据库连接，并保留服务端库名与地址回读。普通 V1 导出继续使用既有配置连接。旧回执需使用新归档重新复演，以记录这些摘要。

用 `recover.py --require-factor-continuity` 复核跨日因子时，本次恢复涉及的市场都需要有明确开市的目标日。检查按市场选择相邻开市日，且要求跨过的日期都明确休市。每只有因子的股票至少需要一侧可比，任一侧的复权价格区间分离都会使严格恢复在写入前退出。结果的 `factor_continuity.markets` 列出各市场的目标日开市状态、相邻日期和逐键差异；汇总的 `trade_date` 仅在日期一致时填充。相邻日区间相容只验证连续性，绝对复权基准仍须依据来源证据单独核定。

### 2026-11-19 正式恢复的复权基准

在该目标日使用 `recover.py --adjustment-basis-approval` 和 `--adjustment-basis-approval-sha256` 复核正式因子来源。正式写入前，程序从已核验归档运行上面的 V2 联合复核，同时传入 `--review-formal-dated-recovery` 和 `--ordinary-facts-review`。发布审批还需固定归档中的 `MarketHub/migrations/stock_daily_dated_recovery_20261205/adjustment_basis.py`，以及定日复演和普通股事实所需的其它成员。

保存 V2 命令的完整 JSON 输出并计算该文件的 SHA-256。给 `recover.py` 传入 `--catalog-release-review` 和 `--catalog-release-review-sha256`。可先执行只读核验。执行写入时，当日事实、覆盖回执、复权基准及这次目录和发行复核的摘要在同一事务中提交。目标日的本机 `*_rehearsal` 数据库可继续使用留存材料演练；传入正式输入时执行相同的摘要和逐键核对。

审批 JSON 使用 `format=markethub-dated-adjustment-basis-approval-v2` 和 `review_mode=automated`，并记录 `target_trade_date=2026-11-19`、`fact_rehearsal_sha256`、`basis`、`raw_objects` 和 `sessions`。`basis` 填写 `id`、`provider`、`release`、`orientation=raw_price_multiplier`、`anchor` 和 `definition_sha256`。程序对照来源原件和归一明细，检查绝对锚点、同一来源版本、证券覆盖、缺交易键及每个因子的归一值。历史 v1 回执仍可读取。

将基准说明和来源原件保存在审核文件同目录的 `<sha256>.raw`，`raw_objects` 以原件摘要为键、字节数为值。按 `SHSE` 和 `SZSE` 分别填写 `sessions`，每市包含 `previous`、`target`、`next`，各项提供 `trade_date`、归一明细 `file`、`sha256` 和原件摘要数组 `raw_sha256`。目标日两市明细都固定事实清单声明的复权原件。

归一明细记录 `format=markethub-adjustment-basis-session-v1`、`market`、`trade_date`、`basis_id` 和 `rows`，每行提供 `code` 和十进制字符串 `adj_factor`。每个截面列全目标恢复的沪深因子键，上海存托凭证保留其独立身份。相邻日缺交易的键显式填 `null` 并经库内实际行情复验。库内相邻日期、因子或可比较价格区间发生不一致时，正式恢复在写入前退出。普通股导出仍沿用其自身覆盖规则。

带审批的定日恢复还会在事务中记录实际入库的沪深日线键及数值摘要。已有基准审核的目标日可以用同一份审批和同一份事实清单重放，补齐这个摘要。完整日线发布的范围涵盖 2026-11-19 时，在构建快照和提交公共版本前分别核对复权基准、当前行情和正式目录发行回执。正式清单的 `dated_recovery_review` 同时记录这些证据摘要。当前日线清单和文件通过已提交的数据库发布映射读回，历史清单仍可凭旧市场版本和原始发布校验和查询。

该日的正式金融预检、配对写入和新金融读取凭证也要求完整的定日行情及目录发行审核。旧金融回执可作原事实的只读核对。隔离定日导出和有界导出仍用于复演与检查。

### 2026-11-19 沪深正式金融来源原件

For the installed paired finance runner, supply `--input-bundle`, `--input-sha256`, `--source-approval`, `--source-approval-sha256` and `--source-raw-directory`. Add `--check-input` for a read-only preflight. With source evidence, the preflight reports `source_review_scope=read_only` and `production_admission=false`. A valid preflight does not authorize a write. Historical v2 approvals remain readable with their original review fields.

Initial and resumed writes for November 19, 2026 require `markethub-stock-backfill-source-approval-v3` with `review_mode=automated`. Both money flow and market indicators must declare a timezone-aware `source_published_at` no later than 15:30 Beijing time on that date. A missing time can remain unknown during read-only review where the provider contract permits it. Never substitute a retrieval time.

The six pinned Phields trade files were committed at 19:10:10 Beijing time on November 19 and the pinned calendar on December 11. Use this archive for research only. The runner rejects any of these seven digests in either stage of a write, even if the manifest declares an earlier time or another provider.

For the observed Sina MoneyFlow layouts, use daily `netamount` only as an unscaled yuan value for `net_inflow`. Keep the original `opendate` consistent with the target session. Order-size totals, bucket nets, rolling statistics, undated snapshots and intraday sums cannot directly supply the daily fields. A bucket total can exceed the sum of directional trades. Do not reconstruct inflow or outflow by splitting it with the net. The layout checks require recognizable source columns. They do not certify renamed or reduced exports. Source identity, publication time and all other evidence checks still apply.

The runner checks the target date, normalized input, SH/SZ security keys, field definitions, units, original digests and field-level bindings, then replays the pinned source packages. Automated review requires no human signatures. It does not supply missing securities or values, establish contractual rights, or independently prove a declared timestamp.

在原件目录放置 `<原件摘要>.raw` 和 `<索引摘要>.index.json`。正式配对使用 `format=markethub-stock-backfill-originals-index-v2`，`stage` 为 `money_flow` 或 `market_indicators`。另填该段的 `provider`、`effective_trade_date`、完整归一输入的 `input_sha256`、`objects` 和 `rows`。

| 索引字段 | 填写方式 |
| --- | --- |
| `objects` | 以审批固定的原件摘要为键。每项的 `format` 为 `json` 或 `csv`，支持 gzip 原件。填写原始行的 `code_field`、`date_field`，也可用 `market_field` 声明市场列。JSON 文件统一在外层声明交易日时，使用从文件根开始的 `date_pointer` 代替 `date_field`。行内明确的交易日也须一致。 |
| `rows` | 以六位归一证券代码为键，填入 `normalized_row_sha256` 和 `fields`。行摘要对读入后的归一行用 ASCII 转义、排序键及紧凑分隔符序列化，再计算 SHA-256。完整输入摘要继续固定原文件字节的数值写法。 |
| `fields` | 每个财务字段填写 `value`、`decimal_shift` 和 `support`。`value` 是用于核算数值的来源单元格，`support` 是补充引用列表，可填 `[]`。每条引用包含 `raw_sha256`、`record` 和 `field`。JSON 的 `record` 是从文件根到原始行的 JSON Pointer，CSV 则从表头后的第一行按 0 开始计数。`field` 是该行的原始数值字段名。 |

`decimal_shift` 是 `-12` 到 `12` 之间的整数。入口用精确十进制比较 `value × 10^decimal_shift` 与归一输入文件中的数值。单位相同填 `0`，股数由股换算为万股填 `-4`。`support` 的引用也须通过原件、证券、市场、日期和数值字段校验。每个归一字段的 `value` 及其完整引用集合须与其他字段区分，同一集合中各引用须唯一。

两个索引均须覆盖沪深 5,216 个交易证券键。资金流索引逐证券覆盖 `main_inflow`、`main_outflow`、`net_inflow`、`active_buy_amount`，市场指标索引覆盖 `turnover_rate`、`total_mv`、`float_mv`、`total_share`、`float_share`、`free_share`、`dv_ratio`、`dv_ttm`。需要计算的金融指标由相应来源包生成带日期的计算结果，`value` 引用该结果的原件单元格。上游原件继续留存，可用 `support` 列出相关数值。自动复核会对照字段合同、单位换算和固定来源包计算结果；来源权益仍记录在清单中，尚无可机器核验的合同材料时不会把权益声明写成已验证。原有 `--inspect` 入口可只读回查历史收据。

### 沪深实时目录发布

从已经复核的发行包提取 `MarketHub`，用该发行的 Python 环境执行 `publish_live.py`。目录审批须覆盖沪深两市最新已完成的交易日。入口按目标数据库时钟及北京时间 15:30 确定核验截止日。在锁定 `ref.trade_calendar` 后，逐日比对两份官方日历与数据库的开休市状态，从共同最新交易日核对至截止日。事务结束前重验。发布审批沿用归档、三仓提交及已安装来源回放的绑定，并额外固定 `publish_live.py`、`live_publication.sql`、`live_calendar_approval.sql`、`dated_rehearsal.sql`、`QuoteMux_Packages/packages/exchange_official/calendar.py` 与 `services/markethub_api/src/services/` 内的 `__init__.py`、`stock_catalog_candidate.py`、`stock_catalog_publication.py`、`stock_name_history_publication.py` 和 `market_data_version.py`。日历直接从与归档字节相符的已安装模块重放。

另提供 `markethub-live-stock-catalog-approval-v3` 操作清单和其 SHA-256，`review_mode` 必须为 `automated`。清单固定 `target_trade_date`、`database_name`、`expected_previous_catalog_version`、`catalog_approval_sha256`、`release_approval_sha256`、`membership_sha256` 和 `mode`。程序复核目标日、两市目录成员、候选发布归档、日历来源回执、目标库身份和现有目录版本。`calendar_approval_sha256` 的键为 `SHSE` 和 `SZSE`，每项列出对应市场不同年份的日历证据摘要。每份日历须包含覆盖所需日期的年度公告原件及其机器可核验的回执。历史 v1/v2 回执保留兼容，新写入使用 v3。首次发布时 `expected_previous_catalog_version` 填空字符串，已有目录时填切换前的完整版本。演练用 `mode=rehearsal`，连接配置由 `MARKETHUB_CATALOG_V2_REHEARSAL_DSN` 提供，库名须以 `_rehearsal` 结尾。

可用 `prepare_live.py` 自动生成目录发布审批与正式发布清单。它重新执行目录证据复核，核对固定发布归档及来源回放，并回放沪深官方日历。任一检查不通过时返回 `no-go` 且不生成清单。`--production-manifest` 只选择清单中的 `mode=production`，该工具本身不连接数据库，也不执行写入。

```sh
python -IB migrations/stock_catalog_authority_v2/prepare_live.py \
    --target-trade-date YYYY-MM-DD --approval CATALOG_EVIDENCE.json \
    --approval-sha256 CATALOG_SHA256 --evidence-root EVIDENCE_DIRECTORY \
    --receipt-sha256 NATIVE_RELEASE_RECEIPT_SHA256 \
    --release-archive RELEASE.tgz --release-receipt NATIVE_RELEASE.json \
    --runtime-replay SOURCE_REPLAY.json --runtime-replay-sha256 SOURCE_REPLAY_SHA256 \
    --database-name DATABASE_NAME --expected-previous-catalog-version CURRENT_VERSION_OR_EMPTY \
    --calendar-evidence-root CALENDAR_EVIDENCE_DIRECTORY \
    --shse-calendar SHSE_CALENDAR_SHA256 --szse-calendar SZSE_CALENDAR_SHA256 \
    --output GENERATED_APPROVAL_DIRECTORY --production-manifest
```

首次切换将 `--expected-previous-catalog-version` 设为空字符串。正式发布清单准备完成后，还需按下方 `publish_live.py` 入口再次执行全部机器检查，并用服务器本机 `MARKETHUB_CATALOG_V2_LIVE_DSN` 连接清单指定的数据库。数据库身份、当前版本、日历及目录证据仍由程序核验。

```sh
python -IB migrations/stock_catalog_authority_v2/publish_live.py \
    --target-trade-date YYYY-MM-DD --evidence-root EVIDENCE_DIRECTORY \
    --calendar-evidence-root CALENDAR_EVIDENCE_DIRECTORY \
    --approval CATALOG_APPROVAL.json --approval-sha256 CATALOG_SHA256 \
    --release-archive RELEASE.tgz --release-receipt NATIVE_RELEASE.json \
    --runtime-replay SOURCE_REPLAY.json --release-approval RELEASE_APPROVAL.json \
    --release-approval-sha256 RELEASE_APPROVAL_SHA256 \
    --live-approval LIVE_APPROVAL.json --live-approval-sha256 LIVE_APPROVAL_SHA256
```

成功回执给出 `mhc-live-v2-…` 版本、`data_version`、两市日历审批摘要和 `calendar_checked_through`。目录明细、名称历史快照、审批记录、公共版本映射及当前指针同一事务生效。安装后的数据库约束只让已准入的实时 V2 或既有 V1 成为公共目录。使用 `/api/stocks/catalog` 和返回的 `data_version` 固定分页，默认包含 `L/P`，可显式查询 `D`。当前版本再次收到同一审批时读回原验收结果。演练回执记录 `production_admission=false`。

正式切换使用 `mode=production` 的自动校验清单。在获准的服务器本机用 `MARKETHUB_CATALOG_V2_LIVE_DSN` 提供批准库的连接配置，并显式传入 `--apply-production`。连接仅接受本机套接字或数字回环地址，校验会话中的库名。定日复演版和演练审批不可用于正式切换。


## 历史候选的摘牌日期检查

使用 Python 3.11 或更高版本运行 `review_retrospective.py`。PDF 解析使用 PyMuPDF（本次验证版本 1.27.2.3），缺少该包时对应记录会标明原因。HTML 使用标准库读取。命令参数为 `--manifest`、`--manifest-sha256`、`--target-trade-date` 和 `--evidence-root`。

v4 定位表中每组 D 的第一条引用是摘牌材料。程序读取固定摘要的原件，按页码或正文检索证券身份及摘牌生效日，输出 `delisting_notice_checks` 和 `delisting_notice_counts`。结果区分代码、公告表头、简称、年鉴和大事记匹配。文字匹配只用于候选交叉核对。无法匹配的记录保留来源和原因，最后交易日不代替摘牌日。停牌与暂停上市分开统计。

上交所年鉴通过目录页的代码和简称关联附录中的公司全称及日期。部分旧简称使用显式别名表，表内不保存日期。年报跨页引用须核对同一原件的相邻页和连续句子，跨年封面引用另记身份页及其摘要。深交所大事记有些条目只列公司名，程序按年份、月份标题及当日条目定位，代码来自定位表。这类引用不能单独证明证券身份或目标时点全市场覆盖。

## 交易所分页原件自动复核

在本目录运行 `python review_exchange_pages.py --candidate <候选目录> --manifest-sha256 <外部固定的清单摘要> --target-trade-date YYYY-MM-DD`。候选目录包含 manifest.json、sources.json 和沪深 L/P/D 六个分区。原始 JSON 按来源索引相对于候选目录的上级目录读取。

程序检查上交所两个板块和深交所对应表的分页连续性、页数和行数，重新解析证券代码、简称、日期及排除项，逐行比较候选内容和原始行号。成功时输出 candidate-pages-verified，每条记录附原件摘要、JSON 指针和归一化行摘要。失败返回 20。当前仅支持留存的空 P 查询格式，非空 P 需要另外核对字段映射。

该结果只说明候选与所给页面一致。页面不提供目标日截止时点、暂停上市范围或跨市场转移的完整证明。保留缺失简称，发行人简称只作提示。报告不写生产库，也不能充当定日采集清单。

### 跨日期自动对账

可额外传入 `--prior-manifest`、`--prior-manifest-sha256` 和 `--prior-root`。程序会重新读取上一日期的原件，然后按市场和代码比较成员、状态、上市日和摘牌日，输出新增上市、已摘牌、日期冲突、未解释成员变化和缺失简称。对账只报告差异，不把页面变化自动写成正式事实。
