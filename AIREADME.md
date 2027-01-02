# MarketHub AI 安装与部署指南

本文件面向第一次接触 MarketHub 的安装 AI。先阅读用户 prompt，所有路径、主机、端口、数据库、远程目标和调度器都必须由用户指定；缺少关键值时主动询问。不得把安装 AI 自己机器上的路径、主机名、端口、数据库、账号、服务名或调度器配置带到用户目标机器；只能使用用户提供或在目标机器探测确认的配置。

## 0. 参数收集

确认 OS（Windows/Linux/WSL2）、WORKSPACE_ROOT、Python >= 3.12 解释器路径、是否已有 PostgreSQL + TimescaleDB、DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD、provider token、SCHEDULER 和时区。没有数据库时，询问用户是否授权 AI 在目标机器安装；如果用户没有现成数据库且授权安装，AI 必须自己安装并配置，不得要求用户手工完成。密码、token 和私有主机信息不得写入 Git 或文档。

## 1. 目录与两个仓库

MarketHub 和 QuoteMux 必须同级，安装器复制到工作区根目录：

<WORKSPACE_ROOT>/
  MarketHub/
  QuoteMux/

在用户确认的工作区执行：

git clone --branch main https://github.com/williamxhero/MarketHub.git MarketHub
git clone --branch main https://github.com/williamxhero/QuoteMux.git QuoteMux

已有仓库先检查 git status --short；有未提交修改停止并询问，干净时才允许 git pull --ff-only。安装器必须从工作区根目录调用。

## 2. 前置依赖

安装 Git、Python、pip、curl。运行时需要 PostgreSQL 和 TimescaleDB。数据库不存在时，安装 AI 应根据用户确认的 OS 使用原生包管理器安装 PostgreSQL 和 TimescaleDB，创建运行所需的数据库和账号，并写入运行环境；数据库已存在时，使用用户提供的 DB_* 参数连接。不要因为数据库尚未准备好就结束安装。

CREATE EXTENSION IF NOT EXISTS timescaledb;

不要假设数据库端口、数据库名、用户或密码。将确认或刚刚创建的 DB_* 值写入运行环境文件或 secret 存储。然后判断项目是否需要提前建表：如果 MarketHub/QuoteMux 的启动或初始化入口会自动创建表，直接调用该入口；如果必须提前创建，安装 AI 自己执行项目已有的初始化入口，例如 MarketHub/scripts/deploy/bootstrap_database.py。不要要求用户手工执行 SQL，也不要让 AI 凭空重写替代项目契约的全量建表脚本。

## 3. 安装核心和 Packages

在工作区根目录执行：

<PYTHON> MarketHub/install_markethub.py

该安装器创建共享 .venv，以 editable 模式安装 QuoteMux，安装 MarketHub 依赖，准备 Console、runtime、日志、缓存和环境文件；随后从 git+https://github.com/williamxhero/QuoteMux_Packages.git@main 在线安装全部 source packages，并自动运行数据库 bootstrap。不要 clone QuoteMux_Packages，也不要设置 QUOTEMUX_PACKAGE_REPO_SPEC 指向本地目录。带 requirements.txt 的 package 进入隔离环境，需要时安装 Playwright Chromium。

数据库 bootstrap 会创建或确认数据库角色和数据库、启用 TimescaleDB、创建基础行情/引用表、初始化 QuoteMux 缓存/采集/超时策略表。安装器会先运行 scripts/deploy/install_database_service.py 探测并尝试安装数据库服务；如果目标 OS 的包管理器或管理员权限不可用，AI 必须报告该真实权限阻塞，而不是要求用户手工建库/建表。安装结果必须包含成功的 PackageInstallResult 和数据库初始化输出；失败停止。

## 4. 配置与启动

在用户指定的 runtime 环境文件中设置 MARKETHUB_HOST、MARKETHUB_PORT、MARKETHUB_DB_*、MARKETHUB_RUNTIME_ROOT、QUOTEMUX_RUNTIME_ROOT、QUOTEMUX_PACKAGE_VENV_ROOT 和 provider secrets。不要把示例值当默认值。

启动 API：

<PYTHON> MarketHub/scripts/deploy/run_api.py

启动脚本会读取环境文件并加入 QuoteMux、Packages 和 API 源码路径。使用用户确认的主机和端口验收：

curl --fail http://<MARKETHUB_HOST>:<MARKETHUB_PORT>/api/health
curl --fail http://<MARKETHUB_HOST>:<MARKETHUB_PORT>/admin
<PYTHON> -c "from quotemux import install_all_packages; print(install_all_packages())"

在 Admin 执行一次“安装或更新全部 Packages”，并检查 runtime 日志。健康接口、数据库、manifest、provider 依赖任一失败时停止并报告命令、退出码和 traceback。

## 5. 持久运行与定时更新

先询问用户选择的 Windows Task Scheduler、Linux systemd、WSL2 systemd 或 Task Center，以及时区。QuoteMux 到期检查调用为：

POST http://<MARKETHUB_HOST>:<MARKETHUB_PORT>/api/admin/capture/run-due-async

调度器必须使用能保留真实退出码的 shell 执行器；Task Center 通常使用 shell_file。安装器复制到用户指定的 MARKETHUB_RUNTIME_ROOT/scripts/ 的入口包括 global-data-update.sh、global-data-update-with-health.sh、data-health-check.sh、stock-intraday-capture-with-health.sh 和 reconcile_task_center.py；这些脚本依赖 Linux shell 工具，不能直接交给 Windows 原生任务计划。注册后必须手动运行一次，验证状态、退出码、日志和数据库变化。

分钟线必须由 Task Center 单独触发 `stock-intraday-capture-with-health.sh`。推荐每个交易日北京时间 20:15 执行 `reconcile_task_center.py --task intraday` 写入或校验该任务；脚本要求 `stocks.quotes.intraday` 返回完整成功，partial 结果会保留缺口并返回失败。全局日线发布会等待正在运行的分钟线 capture 结束，再读取健康快照和发布，避免发布期间 market data version 被写入任务改变。

回填链监控脚本由安装器复制到 `$MARKETHUB_RUNTIME_ROOT/scripts/monitor_stock_backfill_chain.sh`。systemd monitor 应指向这个稳定运行路径，不能指向会随 release 切换消失的 `MarketHub/scripts/local` 路径。

### 2026-11-19 沪深普通股金融补数

已安装的 `run_stock_market_indicators_after_money_flow_backfill.sh` 用同一个批次导入目标日的资金流和市场指标。正式导入要求起止日期均为 `20261119`，并同时提供 `--input-bundle`、`--input-sha256`、`--source-approval`、`--source-approval-sha256` 和 `--source-raw-directory`。审核清单和输入交付物分别用 SHA-256 固定，程序自动检查两者的一致性，无需独立审核方。目标股池采用 [MarketHub #41 已复核的 5,216 只沪深有价普通股](https://github.com/williamxhero/MarketHub/issues/41#issuecomment-7624290171)，并与已提交的定日行情覆盖回读一致。

审核 JSON 使用 `format=markethub-stock-backfill-source-approval-v3`、`review_mode=automated`、`target_trade_date=2026-11-19`、`market_scope=shsz_ordinary_a_v2`、`stock_universe_sha256`、`input_sha256` 和 `stages`，不需要 `independent_source_review` 或 `reviewed_by`。阶段键为 `money_flow` 和 `market_indicators`。各阶段保留归一输入中的 `provider` 和 `raw_sha256`，填写 `effective_trade_date`、`source_published_at`、`license_or_entitlement`、`normalization`、`fields`、`raw_objects` 和 `original_index_sha256`。按阶段把原始字段索引存为 `<original_index_sha256>.index.json`。来源发布时间使用带时区的 ISO 时间。Phields 和 Supermind 必须提供发布时间，其他来源未提供时填 `null`。

按 `raw_objects` 中每项的 `sha256` 与字节数 `size`，将原件放在证据目录的 `<sha256>.raw`。有多份交付物时一并列出，且清单应包含以 `raw_sha256` 标识的原始数据或交付清单。字段逐项记录 `definition` 与归一后的 `unit`。四项资金流使用 `yuan`，市值使用 `ten_thousand_yuan`，股本使用 `ten_thousand_shares`，换手率和两类股息率使用 `percent`。程序自动检查来源字段定义、记录完整性、归一规则，以及原件和归一文件的哈希与逐字段数值绑定。来源授权声明按证据记录，程序不把格式或哈希校验描述为法律授权结论。

`--check-input` 仅做只读检查，同时提供审核三项参数可复核完整证据以及当前库的定日行情覆盖。`--inspect` 用原归一文件及摘要回查当前范围批次。旧批准、回执和断点保留供审计，不能作为普通 A 股新批次的批准或续跑依据。

正式目标日的资金流、市场指标和 `audit.stock_daily_financial_review` 在一个数据库事务中提交。先提交数据库，再保存版本 8 的文件回执。遇到文件回执写入失败，可用同一批次 ID、相同路径和原审核材料重跑。入口会比对已提交的审核、定日行情、两表数值及来源，核对成功时只恢复缺失的文件回执。只有符合当前范围与格式的两阶段回执可通过 `--inspect` 读取。旧范围回执保留原件，遇到未确认状态先按原回执对账。目标日之外继续使用既有分阶段入口。

如果用户选择 Task Center，先读取其 health、README、API schema 和现有任务，再按 schema 注册，禁止猜 payload 或覆盖现有任务。

如果用户选择 systemd，创建 service/timer 时使用用户确认的环境文件和绝对脚本路径，并执行 daemon-reload、enable --now 及一次手动运行。

如果用户选择 Windows Task Scheduler，只注册 API 启动任务和 HTTP 到期检查；不要声称 Bash 全局更新已经部署。

## 6. 已有部署升级到 storage-v2

本节只适用于已经运行旧版 MarketHub、数据库中分钟表仍是普通 PostgreSQL 表的环境。它是一次性能存储迁移，不是普通覆盖升级；全新安装以及已经完成 storage-v2 的环境不要重新执行破坏性迁移。正式版本合同、恢复语义和机器可读 manifest 位于 `migrations/storage_v2_20260823/`，执行 AI 必须先完整阅读该目录的 `README.md` 和 `manifest.json`。

本次合同：

- 迁移 ID：`markethub-storage-v2-20260823`
- 源版本：`storage-v1-postgresql-ordinary-bars`
- 目标版本：`storage-v2.0.0-timescale-parquet-arrow`
- PostgreSQL：16 或 18
- TimescaleDB：不低于 2.27.2

其他人的 AI task 在 pull 本次版本后按以下顺序执行：

1. 确认 MarketHub、QuoteMux、QuoteMux_Packages 三个同级仓库干净，再分别执行 `git pull --ff-only`。不得覆盖或丢弃用户未提交修改。
2. 目标只能是用户实际部署 MarketHub 的机器。不要把执行 AI 自己的 Windows、WSL、路径、主机名、服务名、端口或数据库参数当成目标环境，也不要把本机 WSL 演练当成远端迁移前置步骤。
3. 先用通用入口的 `-PreflightOnly` 做只读发现。脚本会读取目标机器真实的 systemd unit、服务用户、env 文件、发布/运行目录、API、PostgreSQL/TimescaleDB、目标表和磁盘余量，并保存 `preflight.json`。发现结果不满足 manifest 时停止，不创建 release、不写数据库。
4. preflight 通过后，仍从同一个 `deploy_and_migrate_remote.ps1` 入口安装完整新 release 并执行 `apply`、`verify`。不得手工运行迁移 SQL、rename/drop 表或绕过版本门。
5. 中途失败时保留证据和数据库现场，在本迁移目录修复脚本、增加或更新测试、提交修复后，再从同一顶层入口幂等重跑，直到脚本完成迁移与验收。
6. 只有 `apply.json`、`verify.json` 成功，四张 canonical 表均为 hypertable，且没有 shadow/failed/journal/trigger 残留时，才可追加 `-CleanupLegacy -PruneOldReleases`。清理也必须由脚本执行。
7. 最终核对 API health/OpenAPI、systemd 状态和重启次数、数据库迁移状态、证据目录、磁盘空间、唯一 current release，以及三个仓库对应的 Git commit。

通用示例（主机名和路径只作占位，必须替换为目标机器的真实值）：

```powershell
git -C MarketHub pull --ff-only
git -C QuoteMux pull --ff-only
git -C QuoteMux_Packages pull --ff-only

# 第一次只读探测，不部署、不迁移。
pwsh -File MarketHub/migrations/storage_v2_20260823/deploy_and_migrate_remote.ps1 `
  -HostName <TARGET_HOST> `
  -ExpectedSourceStorageVersion storage-v1-postgresql-ordinary-bars `
  -TargetStorageVersion storage-v2.0.0-timescale-parquet-arrow `
  -PreflightOnly

# preflight 通过后执行完整部署、迁移、验收；验收通过后清理 legacy 和旧 release。
pwsh -File MarketHub/migrations/storage_v2_20260823/deploy_and_migrate_remote.ps1 `
  -HostName <TARGET_HOST> `
  -ExpectedSourceStorageVersion storage-v1-postgresql-ordinary-bars `
  -TargetStorageVersion storage-v2.0.0-timescale-parquet-arrow `
  -CleanupLegacy `
  -PruneOldReleases
```

若目标机器的路径或服务名不是默认布局，可传 `-RemoteRoot`、`-RemoteRuntimeRoot`、`-RemoteEnvPath`、`-ServiceName` 和 `-HealthUrl` 作为发现提示；已有部署仍以目标机器 unit/env 的实际内容为准。数据库位于另一台主机时，AI 必须先在数据库主机核对迁移空间，再按迁移说明决定是否使用 `-ConfirmRemoteDatabaseSpace`。TimescaleDB 版本不足时只有在用户授权系统包升级后才能使用 `-InstallOrUpgradePrerequisites`。

迁移完成后的日常代码发布恢复为普通覆盖流程，不应每次重复运行此一次性迁移包。


## 7. 停止条件

缺少用户参数或 secret、TimescaleDB 不可用、PackageInstallResult 失败、API 非 2xx、调度器退出码丢失或数据健康检查失败时，停止并报告需要补充的参数与证据。

## 8. 已有 storage-v2 部署升级到 query-read-v3

本节适用于已经完成 storage-v2、现在升级查询性能架构的部署。它不是普通覆盖发布：首次升级必须构建 coverage read model，因而必须完整阅读 `migrations/query_read_v3_20260823/README.md` 和 `manifest.json`。

其他人的 AI task 在 pull 后必须先检查三个同级仓库干净并分别 `git pull --ff-only`，然后对用户真正的目标机器运行通用 preflight。不得套用本开发机或 yosef-server 的路径、用户、端口、数据库和服务名：

```powershell
pwsh -File MarketHub/migrations/query_read_v3_20260823/deploy_and_migrate_remote.ps1 `
  -HostName <TARGET_HOST> -PreflightOnly

pwsh -File MarketHub/migrations/query_read_v3_20260823/deploy_and_migrate_remote.ps1 `
  -HostName <TARGET_HOST>
```

入口先读取真实 systemd/env/current release/数据库，再通过正式 freeze 工具、正式 release 部署器和版本化 migration 脚本执行。迁移中出现问题时，先修复本目录脚本和测试并 commit/push，再从同一入口幂等重跑；禁止手工创建 coverage 表、跳过 verify 或降低完整性门。只有 apply、verify、API health 和 freeze restore 都成功，才算迁移完成。后续版本恢复普通覆盖部署，不重复全量回填。
