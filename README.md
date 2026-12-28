# DiOS

### 让不同 Agent 在统一权限、预算与恢复机制下工作

DiOS 是业务无关的开源 **Agent OS**：接入智能体与工具，持久调度任务，在实际执行处校验授权，保留会话、结果与证据。上层平台和应用通过 API、SDK 与事件使用这些能力。

**接入不同 Harness · E2AG 执行治理 · 持久任务与恢复 · 共享资源预算 · 可追溯成果**

[架构与原理](#架构与原理) · [实际效果](#实际效果) · [开始使用](#开始使用) · [工程路线](docs/planning/capability-wbs.md)

## 为什么需要 Agent OS

当 Agent 从一次对话进入长期业务运行，管理者需要知道：谁在执行、可以访问什么、用了多少资源、故障后如何接续，以及结果来自哪里。

| 你关心的事 | DiOS 提供的能力 |
| --- | --- |
| 现有 Agent 能否接入 | 支持 ACP、A2A。DiAgent 按[适配器契约](docs/design/package-admission-44.md#智能体适配器准入)接入不同 Harness，保留各自的执行循环。DSH 使用无界面 SDK 模式 |
| 授权、审批是否真的生效 | E2AG 在任务准入、工具派发、结果接受与恢复边界校验；撤权后拒绝后续动作 |
| 多个 Agent 会不会重复工作或争抢额度 | [同一受管 Agent 串行领取](docs/design/package-admission-44.md#智能体适配器准入)，不同 Agent 共享并发额度和消费预算。任务支持幂等、独占租约和执行代次 |
| 取消后何时能接下一项任务 | [确认原执行已停止、工具结果已核实](docs/design/package-admission-44.md#停止与结果裁决)后释放占用。已完成的任务保留原结果 |
| 断网或 Worker 退出后怎么办 | 保留执行现场与未知状态，恢复时对账；可验证的完整结果优先复用 |
| 能否解释一个结果 | Run → Attempt → Session → Artifact，关联来源、工具调用、审批和用量记录 |
| 上层应用如何启停执行身份 | [主体管理 API/SDK](docs/design/principal-lifecycle-api-33.md)：限定目标、版本检查、持久回执，复用 E2AG 撤权 |
| 应用如何持续演进 | 独立应用包、版本化接口；底座、上层平台、客户应用分别部署与升级 |

## 架构与原理

### 四层职责，能力复用

```mermaid
flowchart TB
    A[客户应用系统<br/>销售服务 · 工程协同<br/>教育服务 · 更多应用]
    P[No.N1 · 企业的第 N+1 个部门<br/>员工与岗位 · 人工协作<br/>业务工作流]
    D[DiOS · 通用能力底座<br/>任务与事件 · E2AG 治理<br/>身份 · 资源 · 预算<br/>执行恢复 · 对象证据<br/>能力注册 · 运行观测]
    I[Infrastructure<br/>Linux / WSL · 容器 · K8s<br/>存储与网络]
    M[DiAgent<br/>智能体运行时适配层]
    H[Agentic Harness<br/>Cursor · Codex<br/>DeepSeek Harness]
    T[能力生态<br/>MCP Servers<br/>Skills · Plugins]
    A --> P
    P -->|版本化 API / SDK / 事件| D
    A -.直接组合能力.-> D
    D -->|调度与生命周期| I
    D <-->|受管执行契约| M
    M <-->|Harness 原生接口| H
    D <-->|登记 · 授权 · 调用| T
    style D fill:#eaf1ff,stroke:#4263eb,stroke-width:3px,color:#14244d
```

组织、岗位、客户、项目和业务流程由上层产品定义；DiOS 管理主体、资源引用、执行授权与运行状态。**No.N1** 是客户无关的数字员工平台，定位为“企业的第 N+1 个部门”；客户应用承载各自业务。应用也可直接组合 DiOS 能力。[能力边界与独立部署](docs/adr/0011-capability-only-platform-boundary.md)

### 一项任务怎样成为可治理的执行

```mermaid
flowchart TB
    S[API / 事件 / 定时触发] --> R[持久任务<br/>固定输入与幂等键]
    R --> G[E2AG 授权<br/>资源与预算准入]
    G --> W[Worker<br/>运行监管与退出确认]
    W --> A[DiAgent 适配器<br/>DSH Headless]
    A -->|Worker 工具通道| C[受控工具调用<br/>权限 / 审批 / 撤权重检]
    C --> O[结果校验<br/>产物 · 来源 · 用量]
    W -->|退出或失联| U[保留 Attempt 与预算<br/>对账执行状态]
    U -->|核验原会话和结果| O
    U -->|确认可安全重试并重新授权| G
    style G fill:#eaf1ff,stroke:#4263eb,color:#14244d
    style C fill:#eaf1ff,stroke:#4263eb,color:#14244d
```

逻辑任务、执行尝试、[运行实例](docs/design/package-admission-44.md#运行实例与执行尝试)、Worker 进程和模型会话分别记录。失联时保留未确认执行及预算占用。租约和执行代次控制所有权，旧执行者的写入被拒绝。受管容器[停止与回收](docs/design/package-admission-44.md#停止与回收的执行边界)前还会核对原执行代次和进程身份。E2AG 将动作绑定到工作、尝试、会话、资源和授权版本，审批与恢复继续受当前权限约束。[执行模型](docs/design/domain-api-contract-v1.md) · [E2AG 集成](docs/design/e2ag-agent-integration.md)

[受管常驻执行](docs/design/package-admission-44.md#受管常驻执行)可在同一 Agent 和工作范围内串行延续对话。每项任务重新核验 E2AG 授权，独立记录结果。切换范围时先移除旧实例，再启动新实例。本地 Docker 支持固定模型的文本任务、受管工具和[按请求读取模型凭据](docs/design/package-admission-44.md#受管模型凭据)。工具审批按调用生效。启用受管模型通道后，容器禁用外网，模型密钥留在 Worker 宿主。

本地按需容器默认单槽。使用 `worker --revision-ref <版本A> --revision-ref <版本B> --slots 2` 并提供原有制品目录和 E2AG 策略，可由一个进程分别监管两个 Agent。各冻结版本仅允许 `agent_ref` 不同。槽位数不超过指定的 Agent 数，最多 128。每次领取仍核验版本、容量和 Agent 独占，实例独立续租，停领后等待在途任务结束。`--once` 最多领取一项。远端 Worker 和 A2A 仍使用单槽。

## 实际效果

### 独立上层平台 No.N1：从组织建档到受控工作

[No.N1](https://github.com/HQIT/No.N1) 已独立建库、构建与发布。组织与员工页面接入独立管理服务：创建部门与真人负责人，从岗位模板建立数字员工，完成真实试运行后启用，再发起工作、查看成果和停用。员工停用沿 DiOS 的 E2AG 链路撤销执行权限，历史持续保留。

```mermaid
flowchart LR
  A[部门与负责人] --> B[员工草稿]
  B --> C[真实试运行与成果核验]
  C --> D[启用与工作执行]
  D --> E[停用撤权 · 历史保留]
```

[打开与部署 No.N1](https://github.com/HQIT/No.N1/blob/main/applications/workforce-registry/README.md#non1-组织与员工管理-web-入口) · [组织模型、标准依据与能力边界](https://github.com/HQIT/No.N1/blob/main/docs/design/non1-management-36-37.md)。本地验证使用真实容器进程和合成输入；当前管理员入口使用预置独立身份，企业目录/SSO 与业务角色仍按计划联验。


以下为真实 Console 的合成任务与演示数据界面。

### 统一发现与管理能力

MCP、Skills、Plugins 和受控能力包集中管理；查看来源、版本、依赖、许可证及准入状态，再为任务授权使用。

[智能体适配器准入](docs/design/package-admission-44.md#智能体适配器准入)在冻结执行配置时核对契约版本、传输和能力，提交任务时按输入上限、包复核结果与 E2AG 授权决定能否入队。

![能力注册表：MCP、Skills、Plugins 与受控能力包](docs/design/evidence/package-catalog-zh-light-20261126.png)

### 在任务旁看到预算与授权

任务详情集中展示阶段、观测新鲜度、用量预留、工具次数和工作授权。父子任务共享预算，管理者可查看约束与撤销授权。Console 支持 Light / Dark / Auto 和中英文，默认随系统主题、浏览器语言。

![任务详情：共享预算、执行状态与 E2AG 授权](docs/design/evidence/task-tree-budget-20261126.png)

### 从结果回到执行与来源

在同一任务下查看执行与会话、工具与审批、成果对象、知识来源和用量报告；来源和版本引用支持继续追溯。

受管智能体可通过 [Worker 限定检索](docs/design/knowledge-provider-39.md#受管单来源检索) 查询指定版本的资料。结果保留原件摘要和每段原文位置，Worker 再次取回结果时复核运行授权与资料权限。

当前检索直接读取原文。[手动索引任务与受限发布](docs/design/knowledge-provider-39.md#手动索引任务与受限发布) 提供受管 Run 提交、状态、取消和内部条件发布接口。现有 Provider 未启用持久建库，选型待定。

![任务证据：执行、工具、成果与来源关联](docs/design/evidence/run-evidence-20261126.png)

### 可复核的工程场景

| 场景 | 已验证的效果 | 证据 |
| --- | --- | --- |
| 跨主机身份与 E2AG | 两台 Linux/WSL 主机间权限隔离、凭据撤销、实际工具拦截通过 | [双机验证](docs/design/identity-access-qualification-33.md) |
| 企业目录到执行权限 | 独立目录桥接包在线同步受管身份；部门隔离、移组/停用拦截、限流与中断恢复、旧授权拒绝，42 项测试通过 | [目录授权接入](https://github.com/HQIT/No.N1/blob/main/docs/design/directory-mapping-36.md) |
| Worker 故障与资源预算 | 双机共享预算、Worker 退出后原尝试恢复、网络重连与离线撤权通过 | [预算与恢复](docs/design/resource-recovery-45.md) |
| 外部智能体执行 | Cursor ACP 首条任务、审批、工具、报告与恢复路径已有真实执行证据 | [Harness 治理](docs/design/review-harness-58.md) |
| DSH 无界面执行 | 真实容器通过 Worker 和 E2AG 联验。批准后工具只调用一次，等待审批时取消则零调用，迟到结果被拒绝 | [联验范围与复现](docs/design/package-admission-44.md#dsh-headless-联验) |
| 数字员工到可追溯任务 | 独立员工注册包共享岗位模板、发布绑定执行版本、关联真实任务；停用触发 E2AG 撤权 | [员工发布与任务闭环](https://github.com/HQIT/No.N1/blob/main/docs/design/workforce-registry-37.md) |
| 从执行结果到业务确认 | WorkItem 关联员工、Run 与成果；人工退回后新建返工轮次，逐轮保留目标、成果和决策，撤权后拒绝后续动作 | [工作项、返工与人工确认](https://github.com/HQIT/No.N1/blob/main/docs/design/workitem-40.md) |
| 多岗位共同完成一项工作 | 父项固定分工，子项独立执行、返工和确认；父级逐项核验成果权限后汇总复核 | [多岗位协作](https://github.com/HQIT/No.N1/blob/main/docs/design/workitem-40.md#多岗位拆分与父级复核) |
| 执行异常时人工接管 | 先等待原执行结束，迟到完成回调拒绝采纳并保留待复核内容；人工处理后交回新轮，审批与业务确认独立保留 | [接管与审批关联](https://github.com/HQIT/No.N1/blob/main/docs/design/workitem-40.md#人工接管与审批关联) |
| 已产生副作用后需要补偿 | 独立补偿任务经过 E2AG 与工具审批；原记录保留，补偿成果和原工作项分别人工复核 | [补偿与业务关闭](https://github.com/HQIT/No.N1/blob/main/docs/design/workitem-40.md#显式补偿与业务关闭) |
| 应用独立交付 | 参考应用通过公开 SDK/API 接入，独立打包、升级与回滚 | [应用契约](docs/design/application-contract-47.md) |

不同 Harness 的协议和控制能力存在差异，按[接入能力矩阵](docs/design/agent-integration-capability-matrix.md)逐项验证。平台预算预留约束派发额度；供应商费用硬上限需要对应通道支持。高可用、完整跨节点故障矩阵和规模容量按[既定路线](ROADMAP.md)持续推进。

企业目录中的调岗和停用通过独立[目录桥接包](https://github.com/HQIT/No.N1/blob/main/applications/directory-bridge/README.md)在线对账、发布，再由 DiOS 的 E2AG 执行门禁生效。部门、岗位规则与同步账本留在上层；故障后复核目录并接续未确认变更。当前在线验证使用本地 SCIM 测试服务，企业真实目录与 SSO 联验暂缓。

### 上层员工服务如何使用底座

[数字员工注册包](https://github.com/HQIT/No.N1/blob/main/applications/workforce-registry/README.md)提供“岗位模板 → 员工修订 → 受控发布 → 任务与成果 → 停用撤权”的可运行 CLI。员工档案保存在独立平台库中，执行通过公开 SDK/API 进入 DiOS；发布固定执行配置版本，后台配置变更会被拒绝。两名员工共享模板仍使用独立权限，重启应用后历史持续保留。

上层 **WorkItem** 将“任务运行成功”接到“业务确认完成”：创建工作项、固定员工发布版本、关联成果，再由独立复核人明确确认。人工确认会重新核验当前成果权限与内容完整性；执行状态、业务状态和历史决策分别保存。需要补偿时，独立执行补偿任务，保留原历史并经人工复核后关闭。[运行示例与状态图](https://github.com/HQIT/No.N1/blob/main/docs/design/workitem-40.md)

Linux 单节点全新安装基线已验收 **70/70**，整体完成 **70/79**。物理环境与容量相关的 9 项延期。多 Harness 接入保留，运行中跨实现交接作为后续候选。[本期交付范围与接受清单](docs/planning/closure-scope-20261128.md) · [Docker / 采集器 / Harness 工程结项](docs/engineering/engineering-closure-20261128.md) · [人在回路验收：操作、观察与证据](docs/engineering/hil-acceptance.md)


人工退回可进入下一轮执行。同一工作项下，每轮拥有独立 Run 和 E2AG 授权，历史目标、员工版本、成果及决策连续保留；同轮重试复用原任务，新轮重新检查当前权限。[返工命令与历史查询](https://github.com/HQIT/No.N1/blob/main/applications/workforce-registry/README.md#退回返工与多-run-历史)

多岗位协作通过父子工作项组织：每名员工独立执行子项，复核人分别确认成果；父级取得各项成果的读取授权后统一复核。子项全部通过后仍需父级明确确认；父子关系、分工和业务决策都保存在上层平台。[拆分与汇总示例](https://github.com/HQIT/No.N1/blob/main/applications/workforce-registry/README.md#多岗位拆分与父级汇总复核)

异常工作可由人工接管：取消对账完成后再交回员工，新轮重新验证权限。工作项可查询各轮工具审批及失效记录，显示观察时间和未完整同步的范围。[接管命令与审批查询](https://github.com/HQIT/No.N1/blob/main/applications/workforce-registry/README.md#人工接管与运行时审批关联)

## 开始使用

Linux/WSL 需要 Python 3、Docker 和 Docker Compose。按 [Linux 安装指南](deploy/linux/README.md)准备对应版本的后端、前端镜像，初始化独立实例：

```bash
python3 deploy/linux/install.py init --root "$PWD/workspace/dios-local" \
  --backend-image dios-backend:candidate --frontend-image dios-frontend:candidate
python3 deploy/linux/install.py doctor --root "$PWD/workspace/dios-local"
docker --host unix:///var/run/docker.sock compose --project-directory "$PWD/workspace/dios-local" run --rm migrate
docker --host unix:///var/run/docker.sock compose --project-directory "$PWD/workspace/dios-local" up -d --wait backend frontend
```

打开 `http://localhost:3000/dios/`，API 默认位于 `http://localhost:8000`。Access Token 位于实例的受保护配置文件；执行配置与 E2AG 权限显式登记。Worker 配置、诊断和升级说明见安装指南。

Console 与 CLI 使用同一组控制面 API：

```bash
python cli/dios registry mcp github
python cli/dios registry skills mcp
python cli/dios registry plugins
python cli/dios connector types
```

## 继续了解与参与

[架构基线](docs/architecture/README.md) · [开放 Agent 接入](docs/architecture/agent-interoperability.md) · [Python SDK](sdk/python/README.md) · [工程手册](docs/engineering/handbook.md) · [任务计划](docs/planning/capability-wbs.md) · [Issues](https://github.com/HQIT/DiOS/issues)

欢迎交流共创：接入你的 Harness、贡献能力包，或用真实运行场景帮助完善执行与治理。

## License

MIT

工具执行在最后一次权限检查返回后复核执行期限：过期请求被拒绝，审批保持未消耗。[E2AG 期限验证与部署证据](docs/design/evidence/tool-delegation-deadline-20261128.json)


### No.N1 统一工作入口

No.N1 使用独立根路径站点：工作总览、工作与成果、数字员工、组织与成员共用导航和登录状态。总览及成果列表读取已持久化的员工与 Run 记录，显示观测时间；尚未接通的功能保留明确占位入口。[地址契约与标准依据](https://github.com/HQIT/No.N1/blob/main/docs/design/non1-uri-contract.md) · [独立前端部署](frontend/README.md#non1-独立入口)

### 受控资料发布

上层应用可通过公开 API/SDK 上传资料，以独立执行账户限制发布和读取，复用对象版本、幂等与访问控制。资料对象可使用 S3 兼容存储，文件上限 1 MiB。[配置与授权契约](docs/restricted-file-publication.md)。
