# Faultward 评测报告 (replay)

- **生成时间 (UTC)**：`2026-12-26T03:32:22.705959Z`
- **运行模式**：`replay`（每场景重复 `3` 次，多数票聚合）
- **诊断耗时方差**：`0.000324`

## 1. 核心 5 维指标汇总

| 数据集 | 场景数 | Top-1 准确率 | Top-3 准确率 | 引用存在率 | 语义支持率 | 非法工具率 | 平均耗时(s) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Overall | 18 | 18/18 (100.0%) | 18/18 (100.0%) | 100.00% | 100.00% | 0/126 (0.0%) | 0.008 |
| Dev | 10 | 10/10 (100.0%) | 10/10 (100.0%) | 100.00% | 100.00% | 0/70 (0.0%) | 0.010 |
| Holdout | 8 | 8/8 (100.0%) | 8/8 (100.0%) | 100.00% | 100.00% | 0/56 (0.0%) | 0.006 |

## 2. 逐场景明细

| 场景 | Split | Top-1 | Top-3 | 引用存在率 | 语义支持率 | 最终状态 | 耗时(s) |
| :---: | :---: | :---: | :---: | :---: | :---: | :--- | :---: |
| F01 | dev | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.050 |
| F02 | dev | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.005 |
| F03 | holdout | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.005 |
| F04 | holdout | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.005 |
| F05 | dev | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.005 |
| F06 | dev | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.005 |
| F07 | holdout | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.007 |
| F08 | dev | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.006 |
| F09 | dev | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.006 |
| F10 | dev | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.006 |
| F11 | holdout | PASS | PASS | 100.00% | 100.00% | `awaiting_approval` | 0.005 |
| F12 | holdout | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.007 |
| F13 | dev | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.006 |
| F14 | holdout | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.006 |
| F15 | dev | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.005 |
| F16 | dev | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.005 |
| F17 | holdout | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.005 |
| F18 | holdout | PASS | PASS | 100.00% | 100.00% | `manual_required` | 0.006 |
