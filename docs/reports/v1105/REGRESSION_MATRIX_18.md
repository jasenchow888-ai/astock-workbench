# A股选股与盯盘工作台 v1.10.5 — 全部 18 项现有功能回归验收矩阵

| # | 功能模块 | 验收状态 | 源码定位 | 测试与验收证据 |
|---|---|---|---|---|
| 1 | 今日作战台及市场温度计 | 已通过 | `app.py` (`/api/overview`, `/api/live-status`), `backend/strategies.py::get_market_thermometer`, `static/index.html` (`#page-dashboard`) | 全量单测 `test_v171_integration`、`test_v172_regression`、Playwright 桌面/移动加载通过 |
| 2 | 策略选股模板、自定义参数、保存、恢复及另存 | 已通过 | `backend/strategies.py`, `backend/db.py` (`strategies`), `app.py` (`/api/strategies*`), `backend/monitor_templates.py` | 全量单测 + `test_v1105_complete_closure::test_10` 模板配置保存与指纹校验通过 |
| 3 | 季报、财务、行业、日线及公告更新 | 已通过（实时外网待真机） | `backend/market_data.py`, `backend/v1_research_chain.py::_classify_fundamentals_status`, `backend/intraday_scanner.py` (修复 `meta_c.get("fund")`) | `test_v1104_full_audit`、`test_v1105_complete_closure::test_08`（仅缓存不联网）通过；实盘外网拉取待 Windows 真机 |
| 4 | V1、V2.1、VCP、RPS、五日低点研究 | 已通过 | `backend/strategies.py::build_daily_reachable_universe`, `backend/intraday_scanner.py::_template_live_check`, `backend/v1_research_chain.py` | `test_v1104_full_audit`、`test_v1105_complete_closure::test_02/03/04`（先筛后发、提前观察→企稳升级→撤销、多周期防抖）通过 |
| 5 | 全市场扫描、星标、动态候选及各级提醒 | 已通过 | `backend/intraday_scanner.py`, `backend/monitor.py`, `backend/alert_policy.py`, `backend/monitor_templates.py` | `test_v1105_complete_closure::test_02/05/07`（P0 永不停止、先筛后发、幂等防重）+ 735秒连续运行压测通过 |
| 6 | K线、分时、五档、成交明细及指标绘制 | 已通过 | `static/js/chart.js`, `static/js/app.js`, `app.py` (`/api/stocks/{code}*`) | `node --check` 全部 11 个 JS 文件通过 + Playwright 看图页渲染 0 JS 报错 |
| 7 | 科学计算器及交易计划联动 | 已通过 | `backend/v1105_workbench.py::build_calculator_plan`, `backend/strategies.py::calculate_position_plan`, `static/js/v1105.js`, `static/js/app.js` | `test_v1105_complete_closure::test_06`（一键填入、多方案、预算隔离、过期核验、零改账本）+ Playwright 端到端通过 |
| 8 | 实盘、模拟账本及成交导入 | 已通过 | `backend/ledger.py`, `backend/db.py`, `static/js/ledger.js`, `app.py` (`/api/trades*`) | 全量账本/FIFO/冲正/CSV 导入单测通过；2 位小数精度与实盘/模拟隔离保持不变 |
| 9 | 持仓管理、资金、止损、止盈、回本及补仓试算 | 已通过 | `backend/monitor.py`, `backend/portfolio_risk.py`, `backend/trade_plan.py`, `backend/holding_observations.py` | `test_v1105_complete_closure::test_07`（脱离选股条件仍风控、通道异常不阻塞）+ `tests/patrol_load.py` + 735秒压测通过 |
| 10 | 看图教练、AI配置、AI排雷及无API Key降级 | 已通过 | `static/js/coach.js`, `app.py` (`/api/ai/*`), `backend/trade_plan.py::coach` | 全量单测及无 API Key 降级回归通过 |
| 11 | 全天走势推演、日线预测、分钟预测及核验 | 已通过 | `backend/rolling_forecast.py`, `backend/model_inference.py`, `backend/forecast_scheduler.py`, `static/js/daily_forecast.js`, `static/js/trajectory.js` | 四模型 `.quant_venv` 双 SHA-256 + 真实冒烟预测通过；`test_v11049_final_integrity` + `test_v1105_complete_closure::test_09`（严格因果时间戳）通过 |
| 12 | 量化研究中心、历史报告、排行榜、筛选及导出 | 已通过 | `backend/rolling_forecast.py`, `backend/v1105_workbench.py::alert_review_stats`, `static/js/quant_research.js` | `test_v11048_quant_integrity`、`test_v11049_final_integrity`、`test_v1105_complete_closure::test_10`（2027冻结协议未改）通过 |
| 13 | 个人交易复盘、手续费及实际净收益 | 已通过 | `app.py` (`/api/journal/personal-replay`, `/api/v1105/alert_stats`), `backend/v1105_workbench.py` | 真实佣金/过户费/印花税计算与 `test_v1105_complete_closure::test_10` 通过 |
| 14 | 各手机渠道、桌面语音及提醒配置 | 部分通过（真机送达待Windows验收） | `backend/alert_policy.py`, `backend/monitor.py`, `static/js/app.js`, `static/js/v1105.js` | P0–P4 管理表、快捷模式、交集裁剪、幂等防重与 Playwright UI 验收通过；钉钉/飞书/QQ邮箱真机实收待 Windows 真机验收 |
| 15 | Windows启动、定时任务、.quant_venv就绪与降级 | 待Windows真机验收（Linux侧脚本已验） | `backend/windows.py`, `scripts/install_quant_deps.py`, `backend/v1105_workbench.py::get_prep_schedule` | Linux `.quant_venv --check-only` 通过；`schtasks` 与中文路径启动须在 Windows 真机验收 |
| 16 | 本地数据目录、完整备份、恢复、原地升级及回滚 | 已通过（中文路径待Windows真机） | `backend/storage.py` (`VERSION="1.8.0"`), `upgrade_inplace.py`, `tests/upgrade_v180.py` | `tests/upgrade_v180.py`（备份/原地升级/回滚/防旧写入器）+ 43 张表完整性校验通过 |
| 17 | 手机与各桌面分辨率显示 | 已通过 | `static/index.html`, `static/css/style.css`, `static/js/v1105.js` | Playwright 1440×900 桌面与 390×844 手机双视口截图与 0 报错验收通过 |
| 18 | 运行日志、故障诊断、脱敏导出及凭据保护 | 已通过 | `backend/operations.py`, `backend/v1105_workbench.py::why_no_alert_diagnostics`, `app.py` (`/api/diagnostics`, `/api/v1105/health/why_no_alert`) | `test_v1105_complete_closure::test_10` + Playwright 运行日志/健康页渲染通过 |
