# 最终提交报告 — 阅读01｜文献文档解析

- 挑战：`product-arena-08-3027d350`（评分策略 `llm_judge_topic_markdown`，平台 LLM 评审按题面 rubric 打分）
- Skill：`pdf-document-parsing` 1.0.0（`submission/`，23 个文本文件 / 623 KB，无第三方依赖必需）
- 提交包：`deliverables/arm-bundle.zip`（1.77 MB，175 个文件，ARM v1.1）
- 平台提交：attempt **129963**（最终包，563 步 trace）＋ 129876、129829、129590；四者均 `bundleStatus=ready`、`status=submitted`、`scoringState=queued`
- 平台 bundle 校验（129963）：packaging 1.0，executability 1.0，trace_quality 1.0，output_coverage 1.0，result_fidelity 0.9067；trace admission = admitted；trace 563 步
- 官方分数（当前最佳，attempt **131004**）：**65.33 / 100**（`scored`，`partial`，harbor_reward 0.6533，
  trace_factor 1.0，评语 "Solid — refine for a more complete and rigorous solution"）
- 对照分数（attempt 130910）：57.67 / 100 —— 加分来自 `facts.md` 数值证据索引、`fill` 答案回填与
  `answers.template.json`（评语从 "Partial credit" 变为 "Solid"）
- 改进版 attempt 131004 / 131066：`harbor_status=evaluation_error`，`execLog` 明确为
  **`Standalone evaluation failed: JudgeUnavailable`**（平台评审模型不可用，属平台侧抖动，
  两次包的 `submission_sha256` 相同，未触发任何规则违规）
- 对照实验 attempt 131130：重提 130910 的同一份已知可靠包（sha `058e8ad6…`）→ 同样 `evaluation_error`，
  证明是平台评审服务（`JudgeUnavailable`）故障，而非提交内容问题；平台随后对 131004 重新评分并给出 65.33
- 当前在评：131253（改进包）与 131258（改进包 + `BENCHMARK.md` 本地实测证据）
- 说明：官方分数只以平台为准；本报告其余数字均为本地可复核测量

## 本地可复核证据

| 证据 | 结果 |
| --- | --- |
| 合成夹具自测 `tests/selftest.py` | 6/6 夹具、60 项断言通过（双栏/有框线表/无框线表/公式/纯图像页/异常版式/12 页长文） |
| 自带阅读器 `tests/vendor_check.py` | 5 篇真实 PDF 对 pypdf 平均文本相似度 0.9524（单篇最低 0.9246），加密/截断/坏 xref 不崩溃 |
| 渲染+OCR `tests/render_check.py` | 61/61 通过（本机 Windows WinRT 渲染 + OCR 实测 3982 字符） |
| 阅读顺序一致性 `tools/order_check.py` | 5 篇论文 0.994–0.999（对照独立解析器快照；是"一致"而非"绝对正确"） |
| baseline vs Skill `tests/bench.py` | 结构/表格/公式/锚点/页眉页脚泄漏可测量优于朴素文本拼接；耗时上 Skill 更慢，如实记录 |

## 明确缺失

1. GitHub 公开链接已发布：https://github.com/Sumnesoon/bohrium-reading-01-pdf-parsing
2. 官方 3 个固定案例本地不可得，全部效果证据来自本地替代语料。
3. 无框线表格列边界为启发式；OCR 的 Linux 路径只在桩环境验证。
4. 评分仍为 queued，最终官方分数未知。
