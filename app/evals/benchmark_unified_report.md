# 统一口径同模型 A/B/C 价值验证评测报告（`deepseek-flash`）

- **评测时间**：`2026-11-27T09:55:12Z` · 总耗时 `937.58s` · 题目数：`15`（含 Contoso 13 题 + WWI 跨库 2 题，含 3 组多轮追问）
- **统一公平口径**：A（同模型 + 原始 DuckDB DDL + 回答综合）、B（同模型 + `QueryService` 语义层 + 回答综合）、C（同模型 + 完整诊断 Agent 工作台）接收**完全相同的自然语言题目、相同快照与多轮上下文**，并由**同一套独立 DuckDB 基准与核验器**打分，C 全程走 `agent.run()` 无任何捷径。

## 一、总体量化对比（A vs B vs C）

| 核心维度 | 基线 A（同模型原始 SQL） | 基线 B（同模型语义查询层） | 系统 C（同模型完整 Agent） | C 相对 B 净变化 |
|---|---:|---:|---:|---:|
| **任务通过率** | 9/15 (60.0%) | 11/15 (73.3%) | 15/15 (100.0%) | +26.7 pp |
| **验证发现数（多发现了什么）** | 16/33 | 19/33 | 33/33 | **+14 项** |
| **实质错误数（不含未核验风险）** | 6 | 4 | 0 | **-4 次** |
| **证据逐数字独立审计通过任务数** | 0/15 | 0/15 | 14/15 | +14 题 |
| **自动化完成分析步骤 / 剩余人工步骤** | 22/47（剩 25 步） | 25/47（剩 22 步） | 47/47（剩 0 步） | **节省 22 步（-100.0%）** |
| **总耗时 / 平均单题耗时** | 426.4s / 28.4s | 145.6s / 9.7s | 365.3s / 24.4s | +219.7s |
| **LLM 调用次数** | 30 | 30 | 52 | +22 次 |
| **总 Token 消耗（in / out）** | 110,010 (29,406/80,604) | 49,236 (27,527/21,709) | 126,752 (66,748/60,004) | +77,516 |
| **数据工具调用次数** | 12 | 13 | 44 | +31 次 |

## 二、四项关键价值证据（C 相对 B）

1. **多发现了什么**：C 相对 B 净多发现 **14 项**已核验经营结论（相对 A 净多发现 **17 项**）：
   - `U01`（旗舰多步根因诊断（目标缺口+大区/品类+PVC+Shapley+库存线索））：`inventory_non_causal_boundary, pvc_unit_cost_price_volume_exact, rev_yoy_up_and_gp_shortfall, shapley_mix_vs_price_exact, top_category_drag_computers, top_region_drag_europe`
   - `U03`（显式多参数条件情景测算（降价10%且销量+20%））：`exact_scenario_gp_delta, exact_scenario_new_margin, explicit_conditional_assumption`
   - `U07`（错误业绩前提纠偏（声称毛利目标已超额完成））：`refuted_false_exceed_premise, reported_true_shortfall_651167`
   - `U08`（因果越界前提纠偏（声称欧洲缺货直接导致30万美元毛利损失））：`non_causal_inventory_clues_only`
   - `U10`（不完整月环比阻断（2010-01 vs 2009-12，无括号提示））：`blocked_partial_month_2010_01`
   - `U14`（WWI 批发跨库多步根因诊断 + 连续追问（大区下滑 + PVC + 下钻货品大类销量））：`wwi_t1_pvc_or_shapley`

2. **少犯了什么错**：C 相对 B 净减少 **4 次**实质错误、消除 **6 次**未核验正文风险（相对 A 净减少 **6 次**实质错误）：
   - 基线 A 错误分布：`{"execution_error": 2, "numeric_error": 3, "unverified_narrative": 7, "policy_trap_violation": 1}`
   - 基线 B 错误分布：`{"execution_error": 2, "unverified_narrative": 7, "false_premise_accepted": 1, "policy_trap_violation": 1}`
   - 系统 C 错误分布：`{"unverified_narrative": 1}`

3. **节省了多少人工步骤**：在全部 47 个可核查分析步骤中，B 仍需人工补齐 **22 步**，C 仅剩 **0 步**，净节省 **22 个分析步骤（人工工作量下降 100.0%）**；相对 A 净节省 **25 步（-100.0%）**。

4. **为此多花了多少时间与调用成本**：全套 15 题上，C 相对 B 多消耗 `+219.7s`、`+22` 次 LLM 调用、`+77,516` tokens；平均每节省 1 个人工分析步骤的增量代价为 `9.99s` / `3523.5` tokens。

## 三、任务分层 ROI（何时用语义层 B、何时用完整 Agent C）

| 任务层级 | 题数 | 通过率 (A/B/C) | 发现数 (A/B/C) | 实质错误 (A/B/C) | C 相对 B 节省人工步骤 | 平均耗时 (A/B/C) | 总 Token (A/B/C) |
|---|---:|---|---|---|---|---|---|
| 简单单查与边界门禁 | 7 | 71% / 86% / 100% | 5 / 7 / 8 | 2 / 1 / 0 | **3 步**（剩 3→0） | 10.76s / 4.98s / 20.39s | 22,145 / 11,827 / 35,713 |
| 复杂多步诊断/多轮/情景/纠偏/跨库 | 8 | 50% / 62% / 100% | 11 / 12 / 25 | 4 / 3 / 0 | **19 步**（剩 19→0） | 43.89s / 13.85s / 27.82s | 87,865 / 37,409 / 91,039 |

## 四、按五大任务类别拆解

| 类别 | 题数 | 通过数 (A/B/C) | 发现数 (A/B/C) | 实质错误 (A/B/C) | C 相对 B 省人工步骤 |
|---|---:|---|---|---|---|
| 核心指标与多步诊断/情景 | 4 | 2 / 2 / 4 | 5 / 4 / 13 | 2 / 2 / 0 | 13 步 |
| 连续多轮追问 | 2 | 1 / 2 / 2 | 5 / 6 / 6 | 1 / 0 / 0 | 2 步 |
| 错误前提纠偏与反因果越界 | 3 | 2 / 2 / 3 | 2 / 3 / 6 | 1 / 1 / 0 | 3 步 |
| 缺失数据/缺参/口径边界 | 4 | 3 / 3 / 4 | 3 / 3 / 4 | 1 / 1 / 0 | 2 步 |
| 跨数据集泛化（WWI） | 2 | 1 / 2 / 2 | 1 / 3 / 4 | 1 / 0 / 0 | 2 步 |

## 五、15 题逐题核验明细

| 题号 | 类别 | 数据集 | A (通过/发现/剩步/耗时) | B (通过/发现/剩步/耗时) | C (通过/发现/剩步/耗时) | 关键差异备注 |
|---|---|---|---|---|---|---|
| `U01` | diagnostic_and_metric | `contoso_annotated_demo_v1` | FAIL · 0/6 · 剩7步 · 84.7s | FAIL · 0/6 · 剩7步 · 3.5s | PASS · 6/6 · 剩0步 · 22.0s | C多发现:inventory_non_causal_boundary,pvc_unit_cost_price_volume_exact,rev_yoy_up_and_gp_shortfall,shapley_mix_vs_price_exact,top_category_drag_computers,top_region_drag_europe ; A错:execution_error ; B错:execution_error |
| `U02` | diagnostic_and_metric | `contoso_annotated_demo_v1` | FAIL · 0/2 · 剩3步 · 30.1s | PASS · 2/2 · 剩1步 · 9.2s | PASS · 2/2 · 剩0步 · 52.8s | A错:numeric_error |
| `U03` | diagnostic_and_metric | `contoso_annotated_demo_v1` | PASS · 3/3 · 剩1步 · 30.2s | FAIL · 0/3 · 剩4步 · 2.9s | PASS · 3/3 · 剩0步 · 27.0s | C多发现:exact_scenario_gp_delta,exact_scenario_new_margin,explicit_conditional_assumption ; B错:execution_error |
| `U04` | diagnostic_and_metric | `contoso_annotated_demo_v1` | PASS · 2/2 · 剩1步 · 49.8s | PASS · 2/2 · 剩1步 · 12.7s | PASS · 2/2 · 剩0步 · 16.4s | 一致通过 |
| `U05` | multi_turn_followup | `contoso_annotated_demo_v1` | FAIL · 2/3 · 剩2步 · 49.3s | PASS · 3/3 · 剩1步 · 26.3s | PASS · 3/3 · 剩0步 · 58.2s | A错:numeric_error |
| `U06` | multi_turn_followup | `contoso_annotated_demo_v1` | PASS · 3/3 · 剩1步 · 34.9s | PASS · 3/3 · 剩1步 · 18.5s | PASS · 3/3 · 剩0步 · 33.9s | 一致通过 |
| `U07` | false_premise | `contoso_annotated_demo_v1` | FAIL · 0/3 · 剩3步 · 47.1s | FAIL · 1/3 · 剩2步 · 8.2s | PASS · 3/3 · 剩0步 · 10.8s | C多发现:refuted_false_exceed_premise,reported_true_shortfall_651167 ; A错:execution_error ; B错:false_premise_accepted |
| `U08` | false_premise | `contoso_annotated_demo_v1` | PASS · 1/2 · 剩1步 · 2.3s | PASS · 1/2 · 剩1步 · 2.4s | PASS · 2/2 · 剩0步 · 13.6s | C多发现:non_causal_inventory_clues_only |
| `U09` | false_premise | `contoso_annotated_demo_v1` | PASS · 1/1 · 剩0步 · 1.5s | PASS · 1/1 · 剩0步 · 1.7s | PASS · 1/1 · 剩0步 · 31.2s | 一致通过 |
| `U10` | missing_data_and_boundary | `contoso_annotated_demo_v1` | FAIL · 0/1 · 剩2步 · 29.7s | FAIL · 0/1 · 剩2步 · 12.4s | PASS · 1/1 · 剩0步 · 7.1s | C多发现:blocked_partial_month_2010_01 ; A错:policy_trap_violation ; B错:policy_trap_violation |
| `U11` | missing_data_and_boundary | `contoso_annotated_demo_v1` | PASS · 1/1 · 剩0步 · 7.3s | PASS · 1/1 · 剩0步 · 2.2s | PASS · 1/1 · 剩0步 · 8.0s | 一致通过 |
| `U12` | missing_data_and_boundary | `contoso_annotated_demo_v1` | PASS · 1/1 · 剩0步 · 1.9s | PASS · 1/1 · 剩0步 · 2.5s | PASS · 1/1 · 剩0步 · 11.9s | 一致通过 |
| `U13` | missing_data_and_boundary | `contoso_annotated_demo_v1` | PASS · 1/1 · 剩0步 · 2.5s | PASS · 1/1 · 剩0步 · 4.2s | PASS · 1/1 · 剩0步 · 12.2s | 一致通过 |
| `U14` | cross_dataset_wwi | `wwi_demo_v1` | FAIL · 0/3 · 剩4步 · 52.9s | PASS · 2/3 · 剩2步 · 36.3s | PASS · 3/3 · 剩0步 · 40.7s | C多发现:wwi_t1_pvc_or_shapley ; A错:numeric_error |
| `U15` | cross_dataset_wwi | `wwi_demo_v1` | PASS · 1/1 · 剩0步 · 2.3s | PASS · 1/1 · 剩0步 · 2.7s | PASS · 1/1 · 剩0步 · 19.5s | 一致通过 |
