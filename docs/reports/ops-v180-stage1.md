# v1.8.0 第一阶段运维说明

适用范围：开发分支 `dev/v1.7.3-data-safety`。全部结论来自隔离临时库与模拟夹具，不含用户真实账本、凭据或真实外发。

## 完整备份排除范围

本机完整备份复制账本目录中的业务文件，并单独快照 `workbench.db`。下列技术日志不进入完整备份，避免把运行噪声和诊断材料当成账本恢复源：

- `operations.sqlite` 及其 WAL/SHM/journal
- `telemetry/` 下的 `telemetry_YYYY-MM-DD.jsonl` 与 `summary_YYYY-MM-DD.json`
- 根目录遗留的 `summary_*.json`

账本、成交事实、资金流水、计划版本、星标和设置仍在完整备份内。清理技术日志不得删除上述业务数据。

## 导入导出边界

- 本机完整备份：目录快照，含私密设置，只留在受限磁盘。
- 脱敏 JSON（`/api/backup/export`）：部分交换，含 settings/strategies/watchlist/trades/alerts。`backup_kind=json_partial`，不含 fills、cashflows、公司行动、冻结和券商快照，不能当作全量备份。
- 交割单 CSV：只导入已映射的成交事实，预览去重后人工确认。
- 旧 JSON 的 `trades` 仍是批次投影；新账本以 fills/lots/allocations 为成交事实。两者不可互相替代。

## 通知状态

每个通道单独记录：

- `platform_accepted`：平台接口接受
- `unknown`：提交后失去响应，保持去重，不自动二次提交
- `failed`：明确失败
- `pending_confirmation`：平台已接受，手机实收待确认
- `phone_received` / 用户确认：仅表示用户在本机点了确认，仍不等于已完成 Windows 真机或手机实收验收

## 仍须 Windows 真机验证

- 规则代理、全局代理、TUN 热切换
- 真实开市交易时段稳定性
- 手机实收与到达时间
- 生产升级、回退和计划任务

本环境是 Linux 云主机，不能代替上述验收。
