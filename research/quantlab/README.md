# v1.10.0 日线量化研究

本工具作为独立进程运行，使用单独的 DuckDB。数据目录由使用者指定，例如 Windows 的 `D:\AStockQuantLab`。保持实盘工作台原有启动方式。研究层没有账本、提醒或下单入口。

## 安装和运行

在项目根目录执行以下命令。Python 3.12 已验证。建议在独立虚拟环境安装依赖。

```powershell
python -m pip install -r research/quantlab/requirements.txt
$QuantData = "D:\AStockQuantLab\sina"
$QuantResults = "D:\AStockQuantLab\pilot-results"
$QuantManifest = "research/quantlab/pilot_cohort.json"
python -m research.quantlab.sina --data-dir "$QuantData" --manifest "$QuantManifest" --max-requests 82
python -m research.quantlab.audit --data-dir "$QuantData"
python -m research.quantlab.experiment --data-dir "$QuantData" --manifest "$QuantManifest" --output "$QuantResults"
python -m research.quantlab.report --results "$QuantResults"
```

双击结果目录的 `index.html` 查看研究中心。可在本地下载汇总 JSON。结果目录内没有逐根行情、交易流水或配置。只想看已发布的报告时可以直接打开验收目录内的 HTML。

- 收集期间在数据目录创建名为 `PAUSE` 的文件即可在当前请求落盘后暂停。删去标志文件，再运行同一收集命令即可继续。已接受的窗口会跳过。采集单进程运行，停止后再读取或导出库。
- 采集受 `--max-requests` 和 `--delay` 限制。403、429 或连续传输故障会停止任务。按上游要求等待后才能继续。缺失窗口仍可见于审计结果。运行中的训练进程不支持保存估计器中间状态。
- 腾讯采集入口为 `research.quantlab.archive`，使用独立数据目录。可把另一个库的文件路径传给审计的 `--comparison`，在开发期比较重叠行情。每个库固定一个源，避免不一致的价格混入同一序列。
- `python -m research.quantlab.export --data-dir "$QuantData" --output "D:\AStockQuantLab\daily-parquet"` 从只读库导出按周期、年份、股票分区的压缩 Parquet。选择尚不存在的输出目录。研究数据用于获准的本地用途，原始归档不随仓库发布。

## 独立终测

模型和阈值须在开发期确定。完成开发走查后，才可在同一结果目录对同一数据、同一代码运行以下命令。

```powershell
python -m research.quantlab.experiment --data-dir "$QuantData" --manifest "$QuantManifest" --output "$QuantResults" --reveal-final
python -m research.quantlab.report --results "$QuantResults"
```

终测在打分前写入独占收据。收据记录数据、代码、开发期结果的指纹、预先选择的模型和边界。已经查看的日期成为历史证据。以后改变特征、参数、样本或评选规则，需要重新指定未参与选择的日期来验证。旧结果留存供复核。

## 研究口径

- 以信号日完整收盘为参考。次日开盘、收盘、最高、最低和第三个交易日收盘是独立标签，均预测对数价格变化。次日开盘使用未复权原始价；除权日若缺交易所参考价，只能作为原始价格误差样本。
- 全部股票按日期分组。训练、校准、测试按时序展开，段间隔离三个参考交易日，标签跨边界时丢弃。候选按相同样本与朴素基准比较。日期块重采样用于保留日期内横截面相关性。
- 既报告价格和方向误差，也报告区间宽度与漏报惩罚。三类概率只用于研究评分，页面没有个股概率输出。保留所有候选的开发阶段成绩和计算耗时。
- 反弹分组在识别日之后查高、低价，使用累计窗口。近五日低点指纳入信号日以前五个完成交易日，信号日收盘距其 0–2%。均线上升指 MA5/10/20 至少一条较前一日上升，缩量指当天成交量不高于前 20 个完成交易日平均量的 75%。点到价位的比例不用于估算可成交收益。
- 全市场历史股票池、停复牌状态、公司行动、分钟覆盖和行业历史仍需专门数据。缺少明确交易状态、当时盘口和成交深度的情况下，实证报告只做价格评估和触价研究。
