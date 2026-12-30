# 选股盯盘工作台 v1.9.0 综合升级验收与交付报告

- **目标仓库**：`jasenchow888-ai/astock-workbench`
- **基线版本**：`v1.8.2` (`1352002ad8df076aab5ac6b6a2d4a0f64905ff48`)
- **发布版本**：`v1.9.0`（智能走势推演、实时交易决策辅助与量化验证版）
- **运行定位**：个人 A 股辅助决策与量化研究工具；**禁止自动下单、禁止编造行情/概率、预测模型默认处于「研究观察与核验模式」，不自动获得实盘入场推送权限**。
- **兼容性说明**：保持 `backend/storage.py` 账本架构版本 `VERSION = "1.8.0"` 不变，v1.9.0 所有新增数据表均采用 `CREATE TABLE IF NOT EXISTS` 与安全增量列补齐，确保现有 D 盘永久数据目录（`data_home.txt` -> `D:\ai自动化\炒股\数据`）原位无缝升级，不触发清空或重写。

---

## 一、GPT 交叉审查 10 项闭环修复对照表

| 编号 | 要求项 | 当前状态 | 自动化测试 | Windows 实机验证 | 关键实现位置 |
|---|---|---|---|---|---|
| 1 | 全市场历史相似特征库（替代前 80 股固定池） | **已完成** | 已通过 | 尚待真实交易日验证 | `backend/feature_store.py`, `app.py` |
| 2 | 真实大盘（5/20日、MA20、广度）与板块相对强度特征接入 + 缺失降权提示 | **已完成** | 已通过 | 尚待真实交易日验证 | `backend/feature_store.py`, `backend/similarity_engine.py`, `static/js/trajectory.js` |
| 3 | V0/V1/V2 严格时序防篡改 + `record_node_check` 零价/NaN/过期/演示/因果拦截 | **已完成** | 已通过 | 尚待真实交易日验证 | `backend/trajectory_engine.py` |
| 4 | 后台全自动预测与十节点核验调度（含节假日/午休静默、重启幂等、M1 补录） | **已完成** | 已通过 | 尚待真实交易日验证 | `backend/forecast_scheduler.py`, `app.py`, `backend/review.py` |
| 5 | 真实分钟行情自动归档（严格区分真实 OHLC 与快照、缺失修订、完整率、30日+90%训练门槛） | **已完成** | 已通过 | 尚待真实交易日验证 | `backend/minute_archive.py`, `backend/forecast_scheduler.py` |
| 6 | 预测通道诚实标注 + 分类核验统计（严禁混算）+ Brier Score 对照历史频率基准 | **已完成** | 已通过 | 尚待真实交易日验证 | `backend/trajectory_engine.py`, `static/js/trajectory.js` |
| 7 | 证券实际涨跌停幅度（ST ±5% / 主板 ±10% / 创业板与科创板 ±20% / 北交所 ±30% / 显式行情限价） | **已完成** | 已通过 | 尚待真实交易日验证 | `backend/similarity_engine.py` |
| 8 | 盘中剧本 A/B 五阶段确认阶梯（`接近 -> 初步满足 -> 等待连续确认 -> 正式满足 / 作废`） | **已完成** | 已通过 | 尚待真实交易日验证 | `backend/trajectory_engine.py`, `static/js/trajectory.js` |
| 9 | 29 章架构整合（申万宏源 A 股配色、MA30、MACD 配色、虚线预测叠加、脱敏导出） | **已完成** | 已通过 | 尚待真实交易日验证 | `backend/model_config.py`, `backend/indicators.py`, `static/js/chart.js`, `static/js/trajectory.js` |
| 10 | 原地安全覆盖升级工具（SQLite 在线备份 + 程序备份 + 完整性核验 + 失败自动回滚） | **已完成** | 已通过 | 尚待 Windows 实机执行 | `upgrade_inplace.py`, `一键原地升级到v1.9.0.bat` |

---

## 二、3,054 只股票全市场特征库实测基准（Linux 隔离环境）

使用 3,054 只合成股票 × 180 交易日（共 549,720 根日线，覆盖 10 个行业板块与指数上下文），在隔离 SQLite 数据库中实测：

| 指标 | 实测结果 | 说明 |
|---|---|---|
| 样本规模 | `3,054` 股 / `61,080` 条特征样本 | 每股最多保留 20 个代表性窗口，按行业分层与时间无前视过滤 |
| 首次后台全量建库耗时 | `124.72 s`（约 2 分钟） | 后台线程分批 `batch_size=300` 写入，不阻塞持仓风控主线程 |
| 日常增量更新耗时 | `1.38 s`（无新增日线时） | 仅增量计算新增交易日窗口，避免全量重算 |
| 单股查询 + 11,397 样本相似度匹配耗时 | `705.6 ms` | 含数据库查询、特征提取、6 组加权欧氏距离与分位数计算 |
| 内存占用 | 峰值 RSS `312.1 MB`（建库增量 `+41.0 MB`） | 适合个人 Windows 电脑常驻运行 |

---

## 三、全量自动化回归测试结果

以下 6 套测试均在隔离临时目录（`ASTOCK_TEST_ROOT` + `.isolated`）执行，零真实账本读写、零真实外部消息推送：

1. `python3 -B -m unittest discover -s tests -v`：**121 项全部通过**（`65.936s`，含 `test_v190_forecast_lab.py` 6 项 + `test_v190_closed_loop.py` 9 项对抗/闭环/原地升级测试）
2. `python3 -B -m tests.upgrade_v173`：**通过**（原目录零污染、单次迁移、ID 一致、sent/unknown 拦截正常）
3. `python3 -B -m tests.upgrade_v180`：**通过**（v1.7.3 -> v1.8.0 回滚与备份验证通过）
4. `python3 -B -m tests.local_routes`：**通过**（代理切换、GET/POST、loopback 路由全部通过）
5. `python3 -B -m tests.browser_v173`：**通过**（Playwright Chromium 实测 5 大页面、恢复门禁、弹窗、`page errors: []`）
6. `python3 -B -m tests.patrol_load --coach`：**通过**（35 轮巡检、3 项风险事件全程检出、`P50=35.7ms` / `P95=61.3ms` / `max=161.1ms`）

---

## 四、已知边界与诚实说明（尚未宣称完成的部分）

1. **真实分钟模型训练尚未就绪**：当前分钟级预测轨迹明确标注为「模拟参考通道（基于日线分位数扩张，非已验证每分钟 80% 预测区间）」。需在 Windows 本机连续积累 ≥ 30 个交易日且平均完整率 ≥ 90% 的真实分钟 OHLC 后，才进入真实分钟级相似匹配研究。
2. **Windows 真机开市验证待执行**：规则/全局/TUN 代理热切换、盘中 09:25 竞价 V1 / 11:30 午盘 V2 / 十节点自动采集、手机钉钉实收，均需在用户 Windows 电脑上通过真实交易日观察验证。
3. **无实盘盈利承诺**：本版本所有预测与相似匹配输出均处于研究观察模式，不改变原有 V1 / V2.1 / 硬止损 / T+1 / 大盘红灯拦截等任何风控底线。

---

## 五、Windows 原地覆盖升级与回滚指引（保留 D 盘数据）

1. **停止旧服务**：关闭当前运行的 `v1.8.2` 工作台黑框窗口。
2. **解压并运行升级脚本**：下载并解压 `v1.9.0` 压缩包到任意临时目录，双击新目录中的 **`一键原地升级到v1.9.0.bat`**，按提示输入旧安装目录路径（例如 `D:\夸克\astock-workbench-1.8.2\astock-workbench-1.8.2` 或 `D:\ai自动化\炒股`）。
3. **自动保护机制**：
   - 自动读取旧目录的 `data_home.txt`（指向 `D:\ai自动化\炒股\数据`）；
   - 使用 SQLite 在线备份 API 将原账本备份至 `<数据目录>\backups\pre-v190-<时间戳>\workbench.db`，并将旧程序文件打包至 `program-old.zip`；
   - 仅覆盖程序代码文件，**绝不触碰** `data_home.txt`、`storage/`、数据库、自选池、持仓账本、钉钉/代理配置；
   - 升级后自动执行 `PRAGMA integrity_check` 与关键表行数核对，若异常则**自动回滚**。
4. **手动回滚方法**：如需退回 `v1.8.2`，关闭程序后，将 `<数据目录>\backups\pre-v190-<时间戳>\program-old.zip` 解压覆写回原程序目录，并将备份的 `workbench.db` 复制回数据目录即可。
