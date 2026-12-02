# 脚本目录

- `deploy/`：新环境安装、数据库初始化和 API 启动所需的公共脚本。
- `dailyupdate/`：可选的 Linux/WSL 定时更新入口。`maintenance/`：随发布安装到 runtime 的受审查维护/补数入口。
- `local/`：本地运维、一次性回填和临时脚本；该目录被 Git 忽略，不是部署依赖。

在工作区根目录运行 `MarketHub/install_markethub.py` 完成安装；随后运行 `MarketHub/scripts/deploy/run_api.py` 启动 API。

## 资金流和市场指标同批补数

普通安装和 Linux 发布控制器使用同一组脚本清单，将资金流、市场指标和价格带入口装到 runtime 的 scripts 目录。发布控制器持有共享写锁时安装这些文件。部署失败且允许回退时，现有回退步骤会恢复原 scripts 目录。

在 Linux 上使用安装后的 `run_stock_market_indicators_after_money_flow_backfill.sh`。为每批指定稳定的批次号、相同的起止日期和各自的绝对状态文件路径。两步都使用现有的股票补数写锁。示例从工作区根目录运行，`MARKETHUB_PYTHON` 指向安装器创建的虚拟环境解释器。发布环境使用实际配置的解释器。

```bash
MARKETHUB_PYTHON="$PWD/.venv/bin/python" \
  "$MARKETHUB_RUNTIME_ROOT/scripts/run_stock_market_indicators_after_money_flow_backfill.sh" \
  --batch-id example-20261119 \
  --start-date 20261119 --end-date 20261119 \
  --money-flow-state "$MARKETHUB_RUNTIME_ROOT/store/backfill_state/stock_money_flow.json" \
  --market-indicators-state "$MARKETHUB_RUNTIME_ROOT/store/backfill_state/stock_market_indicators.json"
```

回执目录由启动用户独占。runtime 根目录由同一用户拥有，组和其他用户不能写入。回执保存在 runtime 的 `stock-backfill-batches/<batch-id>.json`。用同一批次号和参数重跑时，已完成的批次会返回原结果，已确认资金流成功的批次会从市场指标继续。如果共享写锁繁忙且 worker 尚未启动，可以用同一批次号重试。worker 失败或结果未知时，应先根据回执核对实际状态，保留原回执和批次号用于追踪。
