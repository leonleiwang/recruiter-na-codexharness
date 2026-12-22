# Recruiter-Na

<div align="center">

**招聘娜｜用人部门招聘助手**

**把用人需求整理成 JD，把候选依据说清楚。**

钉钉用人部门招聘助手 · Codex Harness · 有证据的候选决策

**中文** | [English](README.en.md)

**v0.2.4 · 开发者预览 · 支持个人测试环境验证**

</div>

招聘娜面向用人部门，支持发起、补充和继续**本人**招聘需求，以及查看**本人**需求进展。命中已核验画像后只补充本次增量要求；岗位画像、策略和简历库在后台使用。

公开源码版本由 `RELEASE_VERSION` 标识（0.2.4）；`VERSION` 保留工作流合同版本 5.0.2。两者不混用。

公开仓库只提供代码，不包含生产凭据、租户配置、候选人简历、内部岗位/JD 库、工单数据库或另行授权的 IM adapter。源码测试通过、服务启动、机器人收到了消息与真实业务验收分别记录。

## 核心能力与边界

| 能力 | 当前实现与边界 |
|---|---|
| 招聘需求与 JD | 语义匹配已核验画像；模板只作措辞参考，不增加硬条件 |
| 简历阶段标签 | 从本次 JD 提取能力/经验，由现有规则引擎匹配原文；只统计本阶段可核验项 |
| 面试确认项 | 单列面试重点，不进入简历阶段标签分子、分母 |
| 资格与候选决策 | v5 证据接地后确定性判定；正式支持检验技术员应届/社招，其他岗位不回退旧评分 |
| 推荐与换批 | 每批 3 人，沿同一顺序快照继续，不重复；耗尽后等待 HR 寻源 |
| 权限与删除 | 钉钉核验的 OA 账号标记创建人；只能删除本人创建的招聘需求，保留审计记录，不删除简历 |
| 简历交付 | 依赖合法源文件与钉钉业务回执；无回执不宣称发送成功 |
| 外呼联系 | 尚未接入正式外呼闭环，联系意向不代表已拨号 |

## 自然语言新建、继续与删除

直接描述“需要招聘一位……”即可发起新需求，同名岗位也可新建；原需求暂停保留。新草稿补充岗位描述时不会跳回旧候选评审，岗位明确后重新执行语义画像匹配。可说“继续 + 岗位名/需求编号”恢复旧需求；同名多条时用编号区分。

可说“删除当前招聘需求”或“删除 + 需求编号”。所有读写和删除都以钉钉验证的发送者身份为准，聊天中自报 OA 账号不能切换身份；删除是从业务列表移除并保留审计，不删除候选简历。创建者使用 OA 标识（如 `wanglei29`），每条需求仍有独立编号，允许同一人创建多条。`/new` 只处理会话入口，不清空工单。

## 简历阶段标签：分母按实际可核验项计算

若 JD 共 9 项，但其中 6 项只能在面试确认，则简历阶段只有 3 项可核验。三项全部命中时显示：

```text
简历阶段符合标签：3/3（规范操作与执行能力、检验科经验、人员带教经验）
```

另外 6 项留在面试确认项中。面试重点展示为“提问方向（标签）”，复用判据描述，不重复列出“简历未提及”。若这 3 项里只找到 1 项证据，则显示 **1/3**；简历没写不等于不会，也不通过缩小分母来凑满分。标签数由实际 JD 及本阶段适用范围决定，不固定为 3、7、8 或 9。

学历、证书、工作地点单独展示。具备报考资格或已报名待考均不等于已持证。未知信息进入待核实，不直接淘汰。标签是证据覆盖提示，不是客观人才分数，也不覆盖 v5 决策。

**历史推荐快照保留原值，需重新筛选后才使用新口径。** 已有 JD 的确认摘要在重新整理 JD 后更新。

## 技术架构

```mermaid
flowchart LR
  DD[钉钉发送者] --> WF[本人招聘需求与 JD]
  WF --> JD[本次 JD 标签]
  JD --> STAGE[区分简历核验与面试确认]
  STAGE --> RULE[规则引擎匹配简历原文]
  RULE --> CARD[标签名称与命中数展示]
  WF --> FACTS[简历事实]
  FACTS --> LLM[语义证据]
  LLM --> GROUND[证据接地]
  GROUND --> V5[v5 资格与候选决策]
  V5 --> CARD
```

卡片标签匹配、v5 决策、推荐顺序分别保留追溯数据；辅助匹配引擎的资格提示和推荐结论不覆盖 v5。活跃入口为 `resume_screening/decision/screening_v5.py`；legacy 历史评分模块仅用于回归与回滚分析，不由公开用人部门链路加载。详细模块说明见 [resume_screening](runtime/rn/resume_screening/README.md)。

## 快速开始

需要 Python 3.10+；启动钉钉桥还需要 Node.js 20+、Codex CLI 及合法取得的 IM adapter。公开代码可先做源码级验证：

```bash
git clone https://github.com/leonleiwang/recruiter-na-codexharness.git
cd recruiter-na-codexharness
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python scripts/secret_scan.py
PYTHONPATH=runtime python -m pytest tests/test_secrets_and_privacy.py tests/test_codex_packaging.py -q
```

Windows 可用 `.venv\Scripts\activate`。新环境使用示例配置，已有配置请保留；凭据只写入未跟踪的本地文件。上述命令不启动真实机器人，也不读取生产 MySQL。

### v0.3 混合召回

从获授权的 MySQL 简历导出生成向量召回索引。输入是 UTF-8 JSONL，每行包含 `_mysql_uid`（`candidate_resume.id`）、`name` 和 `raw_text`。`raw_text` 取招聘娜简历仓库返回的正文口径，运行时用它的指纹跳过已删除或变更的索引记录。索引构建程序只读取传入的文件，使用现有的 `MATCH_BAILIAN_BASE_URL` 和 `DASHSCOPE_API_KEY`，将脱敏的经历结构块及每个冻结 Policy 关联的整份 JD 送到百炼 `qwen3.7-text-embedding`。按全文 JD 与该简历最相近的结构块（MaxP）预建向量榜。

```bash
python scripts/build-vector-recall-index.py workspace/approved-resumes.jsonl workspace/policy-vector-recall.json
```

部署时将 `RECRUITER_VECTOR_RECALL_INDEX` 指向新生成的 `rn-vector-recall/2` 索引。用 `RECRUITER_SCREEN_POOL_LIMIT` 设置总容量，`RECRUITER_SCREEN_KEYWORD_SLOTS` 设置关键词独立补位上限（默认 2，设 0 关闭补位）。先找纯向量候选池之外的关键词补位，余下名额按原 MaxP 名次填充。按 MySQL 主键去重并回查入池简历全文，再走默认双次 B3 核验。未配置索引时只走关键词召回。冻结 Policy 或已授权简历集变化时重建索引。导出文件和索引存放在私有目录。

联网执行 `python -m match policy draft` 构建 Policy 2.0 草稿时，会自动生成关键词，保存在 `workspace/policy-recall`。可以用 `RECRUITER_RECALL_QUERY_CACHE` 指定部署用的共享缓存目录。缓存按岗位与 JD/画像内容绑定，筛选时只读取已有关键词，无需为词表单独复核。生成失败时草稿照常保存，筛选读取岗位路由配置。

已有 Policy 可用 `python -m match policy recall-queries --policy <文件> --allow-network --text-authorized` 补建关键词缓存。关键词更新后可直接在下次筛选使用，向量榜仍按完整 JD 维护。

## 配置与运行

| 配置/入口 | 用途 |
|---|---|
| [环境变量示例](deploy/recruiter-na.env.example) | 钉钉、模型路由、数据源及工单路径；只在部署环境填写实际值 |
| `config/codex/*.example` | 隔离的 Codex 模型配置，复制到指定 `CODEX_HOME` |
| `RECRUITER_REQUEST_DB` | 本人的招聘需求通过 owner 权限校验后写入 SQLite |
| `RESUME_BACKEND` / `RESUME_JSONL_PATH` | 授权的简历后端；个人测试优先用合成 JSONL |
| `RECRUITER_RESUME_SOURCE_ROOTS` | 简历原件交付白名单根目录，未配置则不能交付原件 |
| [安装脚本](deploy/install-cloud.sh) | 新环境安装参考；已有服务器升级需先确认实例并备份 |
| [服务单元](deploy/recruiter-na.service) | systemd 运行入口；实际部署可能有实例覆盖配置 |

真实运行还需运营方提供合法简历、已核验岗位/JD 材料和私有 adapter。公开源码不授予这些材料或依赖的使用权。

## 开发与验证

```bash
PYTHONPATH=runtime python -m pytest tests/test_readable_hiring_tags.py tests/test_screening_v5.py -q
node --test im/*.test.mjs
python -m compileall -q runtime/rn scripts
python scripts/secret_scan.py
```

`bash scripts/verify.sh` 是完整运维验证入口，依赖私有 adapter、授权的数据基础和可用解析/OCR 环境。公共源码副本不保证全量测试全绿；必须区分测试回归、缺失材料和环境失败。最新验证边界见 [v0.2.3 发布说明](docs/releases/v0.2.3.md)。

## 安全与贡献

敏感属性不得进入候选决策或推荐顺序；工单操作必须 owner-scoped。不要提交简历、工单数据库、密钥、截图或真实导出包。问题报告请使用合成样本，安全问题按 [安全说明](SECURITY.md) 私下反馈。

保留贡献者原始提交与作者信息；代码修复、源码发布、测试实例部署和业务验收分开记录。详见 [贡献约定](CONTRIBUTING.md)。

## 项目文档

- [使用说明](USAGE.md) · [Candidate Decision 合同](docs/RECRUITMENT_DECISION_V5.md)
- [解析与匹配引擎](runtime/rn/resume_screening/README.md) · [更新日志](CHANGELOG.md)
- [版本说明索引](docs/releases/README.md) · [English](README.en.md)

## 更新历史

- **v0.2.4**：每位推荐人末尾提供有效期内可直接下载的原始简历链接；无需新增钉钉权限，持链接可下载，选中后不重复放链接。
- **v0.2.3**：恢复当前实例的真实 MySQL 数据源，隔离虚拟候选及推荐快照；待核实项使用业务说明，增加公开 CI。
- **v0.2.2**：修复新草稿被旧评审劫持；自然语言切换和本人删除，OA 创建者标识。
- **v0.2.1**：简历阶段分母、JD 标签卡片、资格展示修复、中文默认文档与发布材料。

更早的实现记录保留在 [CHANGELOG](CHANGELOG.md)，不补造不存在的历史分支或验收。

## 许可证

[Apache-2.0](LICENSE) 仅适用于本仓库实际分发的文件，不涵盖被排除的私有数据、租户配置或另行取得的运行依赖。

## 简历下载：当前方案与后续切换

当前暂用限时直接下载链接：每位推荐人末尾显示“下载个人简历”，持链接即可下载，包括转发后的持有者；最长24小时有效，过期可要求重新显示本批候选人。需求删除、候选推荐撤销或原件变化后链接失效。选中后的回复不重复显示链接。无需新增钉钉成员权限或网站登录回调。招聘需求管理仍只允许本人。

以后取得权限后，再启用以下方式；两者已有代码与合成合同测试，尚未完成真实登录验收、未在线上启用：

- 企业员工登录校验（corporate）：配置网站登录回调，通过 OAuth 的企业标识匹配固定企业；不需要成员信息读取权限。
- 需求本人登录校验（owner）：配置网站登录回调，并取得成员身份映射所需权限（qyapi_get_member），仅需求本人可下载。

切换前需真实登录及下载验收。访问模式绑定票据，切换后旧模式票据不会自动获得新模式授权；不通过修改需求管理权限完成切换。
