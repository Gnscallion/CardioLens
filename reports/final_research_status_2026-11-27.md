# CardioLens 最终科研状态报告

生成日期：2026-11-27  
项目副本：`C:\Users\Administrator\Documents\Codex\medicalAI`

## 1. 执行结论

本次已完成 PTB-XL 研究性标签映射配置、PTB-XL AAMI 逐搏验证门禁、第二个真实候选模型训练，以及 Chapman 信号漂移测试和 PTB-XL 元数据校验。未满足 DS2 与真实外部验证双重条件的模型不会被设置为 active；当前注册表仍保持原 active 版本，未发生模型切换。

## 2. PTB-XL 映射与门禁

配置文件：`store/external/ptbxl_label_mapping.json`

当前映射仅用于记录级探索性研究：N←NORM，S←PAC/SVTAC/AFIB/AFLT，V←PVC/VPB；F、Q 不作未经验证的一对一映射。配置明确写入 `research_only=true` 和 `aami_beat_validation_allowed=false`。

使用本地官方 PTB-XL 元数据校验结果：21,799 条记录，年龄、性别和设备字段均可形成分组；11,439 条记录可得到当前映射，595 条为多标签记录，9,765 条未映射。结果可用于记录级人口与设备覆盖分析，不能解释为 AAMI 逐搏性能。

外部逐搏评估接口已增加硬门禁：选择 PTB-XL 时直接拒绝，并提示改用 INCART 或 MIT-BIH 等具有逐搏标注的数据集。

## 3. 第二候选模型

候选版本：`cardiolens-cnn-noaug-2026.5-candidate`  
权重：`models/experiments/ecg_cnn_noaug_2026_candidate.pt`  
指标：`models/experiments/metrics_ecg_cnn_noaug_2026_candidate.json`

该模型使用真实 MIT-BIH 数据训练，关闭波形增强并保留少数类平衡采样。DS2 结果如下：

| 指标 | 结果 | 门槛 | 判定 |
|---|---:|---:|---|
| Accuracy | 0.7776 | 0.8000 | 未通过 |
| 五类 Macro-F1 | 0.4290 | 0.4000 | 通过 |
| 四类主指标 Macro-F1 | 0.5172 | 0.4000 | 通过 |
| S 召回率 | 0.3413 | 仅观察 | 少数类仍偏低 |
| F 召回率 | 0.5722 | 仅观察 | 样本量较小 |
| Q 召回率 | 0.0414 | 仅观察 | 明显不足 |

由于 Accuracy 未达 0.80，且尚无与该权重绑定的真实外部验证结果，候选模型被登记为 candidate，不允许 active。训练后原 active 权重已恢复，避免训练结果覆盖正式运行模型。

## 4. 数据集测试状态

### Chapman-Shaoxing

本地官方子集包含 999 条记录、999 条波形、12 导联、500 Hz；年龄字段覆盖 999 人，性别字段为 Male 593、Female 406，年龄范围 4–89 岁。基于真实波形抽取的 20 个双导联窗口完成漂移接口测试：当前模型参考集 109,452 个搏动窗口，测试窗口 20 个，PSI 总值 5.1038，系统判定为 high drift 并写入漂移历史。

该数值是监测告警，不是性能下降证明；Chapman 标签为记录级诊断标签，不能直接承担 AAMI 逐搏公平性结论。

### INCART

现有 INCART 外部导入链路可读取 WFDB `.hea/.dat/.atr` 并执行 AAMI 映射，但当前本地数据仅覆盖 2 名患者，且类别分布主要为 N/V，S/F/Q 支持不足。因此只能作为解析链路和小样本逐搏流程测试，不能形成正式外部公平性结论。

### PTB-XL

PTB-XL 元数据校验已通过，具备较大的年龄、性别和设备覆盖；但其 SCP-ECG 标签是记录级多标签诊断信息，当前映射中存在多标签和未映射代码。因此只允许记录级研究、人口覆盖和漂移探索，不允许 AAMI 逐搏验证。

## 5. 公平性状态

系统已具备 `sex`、`age_group`、`device` 和 `group` 分组指标接口，并强制要求真实 `patient_id`、真实标签和患者级独立性。当前数据可形成元数据覆盖统计，但尚未满足正式公平性结论条件：INCART 患者数不足，Chapman 缺少可直接对应 AAMI 逐搏标签，PTB-XL 只有记录级映射。报告因此不输出伪造的组内 Accuracy、Recall 或 F1。

## 6. 模型激活状态

当前 registry 的 active 仍为 `cardiolens-cnn-2026.1-compatible`。模型切换接口要求同时满足 DS2 指标、患者级划分、官方外部数据、质量门禁、患者级 Bootstrap 区间、数据哈希、结果哈希及全部类别支持；未满足条件的 candidate 会被拒绝激活。新候选模型目前明确标记为不可激活。

## 7. 后续必要条件

若要形成正式科研结论，仍需补充：至少 10 名外部患者、每个 AAMI 类别至少 10 个真实样本、独立患者级划分、真实年龄/性别字段，以及与目标模型权重和输入数据绑定的验证哈希。PTB-XL 不能替代逐搏外部验证；Chapman 也不能在没有可靠逐搏标签映射的情况下替代 INCART/MIT-BIH。

本报告中的“未通过”和“不可用于结论”均为保护性门禁，不代表数据集或模型文件损坏。
