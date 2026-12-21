# P3 规则分流、解析适配与原子入库验收

## P2 评审修复

- operations.py 的 operate（103 行起）对历史代附件按邮箱目录归属校验，扫描与邮件队列仍限当前代。文件重试、重解析、恢复保持轮询时刻。
- queue.py 的 reparse_once 在清理过期 RUNNING 后继续寻找可领取任务。
- tests/test_intake_p2.py 的 test_old_epoch_file_operations 与 test_reparse_skips_expired_request 验证真实隔离 MySQL 上的上述行为。

## P3 实施

| 阶段 | 实现 |
| --- | --- |
| 采集留证 | message.py 的 archive 保存初步渠道特征与未认证标记，原始 EML 保留供受控验证；超限、格式不匹配等记录预检版本 |
| CLASSIFICATION | processing.py 的 Pipeline.classify 复用平台域名、BOSS 模板与文件名规则，要求来自可信验证器的证据。明确证书、合同等排除，未知或多主件待查。通过后写 T2，空岗位保留，受控事件 ID 幂等处理 |
| TEXT_EXTRACTION | local_text 使用既有 document.load_bytes；支持本地 PDF 和纯文本层 DOCX，OCR 可注入本地引擎。原始文本和完整性检查独立于结构化结果 |
| STRUCTURED_EXTRACTION | Pipeline.response 复用 recognition.extract 的脱敏、JSON Schema 与本地模拟模型接口。身份标签从原文提取，模型输入只有脱敏文本。现阶段明确要求 uses_network=False |
| VALIDATION | Pipeline.facts 对响应再做逐字引用校验并投影到 P1 字段，保留原文、结构化证据及版本，使用 prepare 核验核心经历。未知工作年限由 P1 规则保留 NULL 与依据。修正带括号真实标题误伤，姓名仍拒绝占位符，内容哈希拒绝已知脱敏标记 |
| PERSISTENCE | 读取已校验检查点并调用 T3 原子事务。受控 reparse_once 复用提文和校验，失败时保留原版本 |

未新增表或变更 001 DDL，实验清单和 26 条限制仍保留在既有实验入口。P3 的独立处理器无需清单、固定条数。可靠来源和明确简历文件名是当前自动处理的必要条件，未命中的文件留待审查，不调用模型。

### 独立入口与核对

设置专属 MySQL 配置及 PYTHONPATH=runtime 后，运行：

- python -m rn.resume_intake.processing --adapter trusted_local_module:factory
- python -m rn.resume_intake.processing --reconcile <新建本地文件.json>

适配器工厂返回 verify_source、model、version 及可选 extractor 参数。verify_source 接收本地邮件行和已校验 EML，只有受控网关证据能够确认来源才返回非空证据字典，可选 title、external_id；禁止仅凭来信自带认证头认定可信。model 使用既有 structured protocol，现阶段强制本地模拟。提文适配器返回 text、complete、engines。version 需覆盖规则、引擎和模型配置版本。运行入口独立于 IMAP，不由采集进程自动启动。

reconcile.py 输出三类计数及逐行渠道、规则、异常、投递、内部身份/版本 ID、岗位及当前六个月岗位池成员状态。核对使用与 P1 同样的有效简历和岗位内最新投递排序条件，未包含联系方式、正文、模型原文和原件路径。导出只能新建文件，应使用受控本地目录，不纳入 Git。

## 离线验证

- P1 契约、MySQL 集成与 P2/P3 集成测试一次运行 50 项通过，追加过期重解析测试后受影响的 6 项全部通过，累计 51 个不同用例通过。
- 原采集、提文、脱敏、业务筛选与招聘流程等离线回归 220 项通过，1 项 Windows 符号链接权限不足跳过，排除 2 项在线用例。
- 最后提文、结构化契约及保全相关 24 项定向复测通过（含上述回归，避免重复计数）。
- 新增 P3 场景覆盖经合成网关证明的 BOSS 邮件入库、伪造或未证明来源与 Moka 零自动解析、同封证书排除、多主件隔离、缺核心经历不入库、脱敏占位符防污染、真实括号标题、有效岗位池核对与受控重解析。核对文件由测试在临时目录中实际生成。
- 本机 MySQL 8.4.11 隔离实例、随机口令及回环端口，所有邮件和解析响应为合成材料。

## 待联调及风险

- 实际 263 网关可信认证证明、BOSS 岗位/平台事件 ID 提取格式、真实云端专用原件解析服务与通用模型授权仍需分阶段核实。当前通过显式本地适配器注入这些依赖，工厂无默认线上提供商。未形成可直接启用真实邮箱/解析服务的生产配置。
- DOC 原件可保存，当前自动解析返回 DOC_CONVERSION_REQUIRED，待核实受控本地转换或获准专用服务。含图片 DOCX 也暂待审查，现有文档提取在存在文本层时不会读取图片。OCR 完整性需用真实授权离线样本进一步评估。
- 身份抽取只认有明确标签的原文姓名、电话及邮箱，其他布局可能缺身份字段。缺少可靠来源、唯一简历标记或精确岗位时保留人工待查/空岗；模型不补身份，也不替代初筛。规则精确率与召回率尚未经真实样本复核。
- 真实生产版本、备份恢复及 Linux 链接防护仍待验证。未连接真实邮箱、真实解析服务或生产数据库，未迁移钉钉 SQLite，未提交推送。本阶段暂停等待 P3 验收。

最后的邮件留证及 P3 定向复测 4 项全部通过（与累计用例重叠）。测试实际导出的合成核对清单保存在 .pytmp-p3-evidence/synthetic-reconcile.json，3 封已采集邮件、3 个附件（完成、待查、排除各 1）、1 条 RECORDED 投递。已核实该目录由 Git 忽略，隔离测试数据库已清理。
