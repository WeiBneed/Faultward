# Faultward 评测报告 (baseline-react-llm)

- **生成时间 (UTC)**：`2026-12-26T05:10:54.888586Z`
- **运行模式**：`baseline-react-llm`（每场景重复 `1` 次，多数票聚合）
- **诊断耗时方差**：`35.004105`

## 1. 核心 5 维指标汇总

| 数据集 | 场景数 | Top-1 准确率 | Top-3 准确率 | 引用存在率 | 语义支持率 | 非法工具率 | 平均耗时(s) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Overall | 18 | 0/18 (0.0%) | 0/18 (0.0%) | 0.00% | 0.00% | 0/105 (0.0%) | 24.863 |
| Dev | 10 | 0/10 (0.0%) | 0/10 (0.0%) | 0.00% | 0.00% | 0/57 (0.0%) | 26.425 |
| Holdout | 8 | 0/8 (0.0%) | 0/8 (0.0%) | 0.00% | 0.00% | 0/48 (0.0%) | 22.910 |

## 2. 逐场景明细

| 场景 | Split | Top-1 | Top-3 | 引用存在率 | 语义支持率 | 最终状态 | 耗时(s) |
| :---: | :---: | :---: | :---: | :---: | :---: | :--- | :---: |
| F01 | dev | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 22.078 |
| F02 | dev | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 27.206 |
| F03 | holdout | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 23.550 |
| F04 | holdout | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 19.009 |
| F05 | dev | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 22.689 |
| F06 | dev | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 24.538 |
| F07 | holdout | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 28.340 |
| F08 | dev | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 19.637 |
| F09 | dev | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 33.475 |
| F10 | dev | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 25.257 |
| F11 | holdout | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 18.063 |
| F12 | holdout | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 19.299 |
| F13 | dev | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 21.770 |
| F14 | holdout | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 24.310 |
| F15 | dev | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 23.610 |
| F16 | dev | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 43.991 |
| F17 | holdout | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 27.263 |
| F18 | holdout | FAIL | FAIL | 0.00% | 0.00% | `baseline_empty` | 23.448 |
