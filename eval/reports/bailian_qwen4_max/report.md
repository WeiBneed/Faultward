# Faultward 评测报告 (replay-llm)

- **生成时间 (UTC)**：`2026-12-26T04:53:01.698853Z`
- **运行模式**：`replay-llm`（每场景重复 `1` 次，多数票聚合）
- **诊断耗时方差**：`1.506996`

## 1. 核心 5 维指标汇总

| 数据集 | 场景数 | Top-1 准确率 | Top-3 准确率 | 引用存在率 | 语义支持率 | 非法工具率 | 平均耗时(s) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Overall | 18 | 18/18 (100.0%) | 18/18 (100.0%) | 100.00% | 33.33% | 0/126 (0.0%) | 9.146 |
| Dev | 10 | 10/10 (100.0%) | 10/10 (100.0%) | 100.00% | 33.33% | 0/70 (0.0%) | 8.934 |
| Holdout | 8 | 8/8 (100.0%) | 8/8 (100.0%) | 100.00% | 33.33% | 0/56 (0.0%) | 9.411 |

## 2. 逐场景明细

| 场景 | Split | Top-1 | Top-3 | 引用存在率 | 语义支持率 | 最终状态 | 耗时(s) |
| :---: | :---: | :---: | :---: | :---: | :---: | :--- | :---: |
| F01 | dev | PASS | PASS | 100.00% | 33.33% | `manual_required` | 8.649 |
| F02 | dev | PASS | PASS | 100.00% | 33.33% | `manual_required` | 8.733 |
| F03 | holdout | PASS | PASS | 100.00% | 33.33% | `manual_required` | 8.261 |
| F04 | holdout | PASS | PASS | 100.00% | 33.33% | `manual_required` | 13.024 |
| F05 | dev | PASS | PASS | 100.00% | 33.33% | `manual_required` | 8.334 |
| F06 | dev | PASS | PASS | 100.00% | 33.33% | `manual_required` | 8.901 |
| F07 | holdout | PASS | PASS | 100.00% | 33.33% | `manual_required` | 8.450 |
| F08 | dev | PASS | PASS | 100.00% | 33.33% | `manual_required` | 10.935 |
| F09 | dev | PASS | PASS | 100.00% | 33.33% | `manual_required` | 7.851 |
| F10 | dev | PASS | PASS | 100.00% | 66.67% | `manual_required` | 9.064 |
| F11 | holdout | PASS | PASS | 100.00% | 33.33% | `awaiting_approval` | 9.722 |
| F12 | holdout | PASS | PASS | 100.00% | 66.67% | `manual_required` | 9.142 |
| F13 | dev | PASS | PASS | 100.00% | 33.33% | `manual_required` | 8.149 |
| F14 | holdout | PASS | PASS | 100.00% | 33.33% | `manual_required` | 8.571 |
| F15 | dev | PASS | PASS | 100.00% | 0.00% | `manual_required` | 8.243 |
| F16 | dev | PASS | PASS | 100.00% | 33.33% | `manual_required` | 10.479 |
| F17 | holdout | PASS | PASS | 100.00% | 0.00% | `manual_required` | 9.576 |
| F18 | holdout | PASS | PASS | 100.00% | 33.33% | `manual_required` | 8.540 |
