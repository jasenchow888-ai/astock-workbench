# A股选股与盯盘工作台 v1.10.5 — Windows 原地升级、独立环境保留与回滚指南

## 一、版本红线与数据兼容性声明
- 数据库存储版本 `backend/storage.py::VERSION = "1.8.0"` **保持不变**。
- 本次新增的表（`alert_event_log`、`alert_user_marks`）与新增字段（`zone_state`、`left_zone_at`、`persisted_at`、`data_cutoff_at`、`computed_at`）均采用幂等 `CREATE TABLE IF NOT EXISTS` / `ALTER TABLE ADD COLUMN` 增量扩展。
- 全部历史实盘/模拟账本、成交记录、星标、资金/佣金/单笔风险预算配置、历史预测、研究报告以及已安装的 `.quant_venv` 独立量化环境 **100% 保留，不自动修改或覆盖**。
- 四个日线模型权重文件与 2027-forward-protocol-v1 前向评价协议 **零改动**。

## 二、Windows 原地升级步骤
1. **停止旧版本**：关闭工作台黑色命令行窗口（确认任务管理器无残留 `python.exe`）。
2. **完整备份数据目录**：在升级前进入软件数据目录（或在旧版设置页点击「立即完整备份」），确认已生成时间戳备份。
3. **解压新版 ZIP**：从 GitHub Release 下载 `astock-workbench-v1.10.5.zip`，解压到临时目录（例如 `C:\Temp\astock-v1.10.5`）。
4. **执行原地升级脚本**（保留原数据目录与 `.quant_venv`）：
   ```powershell
   cd <你的原安装目录>
   python upgrade_inplace.py --source C:\Temp\astock-v1.10.5
   ```
   > 若使用手动覆盖方式：请**保留**原目录下的 `.quant_venv/` 文件夹与数据目录，仅覆盖程序代码文件（`app.py`、`backend/`、`static/`、`scripts/`、`docs/`）。
5. **校验四模型独立环境**：
   ```powershell
   .\.quant_venv\Scripts\python.exe scripts\install_quant_deps.py --check-only
   ```
   正常应显示「检测到健康且已验签的独立量化环境 `.quant_venv`，四模型全部真实预测通过」。
6. **启动并自检**：双击原有启动脚本启动工作台，打开「运行与操作日志」查看 **v1.10.5 盘前 8 项数据准备自检** 与 **为何没有提醒诊断**。

## 三、安全回滚步骤
如升级后在 Windows 真机发现异常：
1. 关闭工作台进程。
2. 执行原地回滚（自动保护升级后新增的实盘成交记录，绝不静默覆盖新成交）：
   ```powershell
   python upgrade_inplace.py --rollback
   ```
3. 如升级后尚未产生新实盘成交且需恢复旧数据库，可按 `upgrade_inplace.py` 提示指定备份路径恢复；若已产生新成交，脚本会拒绝覆盖数据库并仅回滚程序文件，确保实盘账本零丢失。
