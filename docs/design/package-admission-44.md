# 包来源、许可与能力准入

DiOS 以固定包摘要为准入对象。包内容、来源版本、许可证或能力声明发生变化，都会产生新摘要并进入待复核状态。所有传递依赖分别通过准入后，Deployment 才能启动验证任务。

## 声明与证据

包 manifest 可携带 `declaration`：

```json
{
  "source": {"uri": "https://github.com/example/agent", "revision": "完整40或64位小写十六进制提交或内容标识"},
  "license": "Apache-2.0",
  "capabilities": ["repository.read", "report.create"]
}
```

来源必须指向 HTTPS 位置和固定提交或内容标识。许可证使用 [SPDX 表达式](https://spdx.github.io/spdx-spec/v2.3.1/SPDX-license-expressions/)，由 `packaging.licenses` 校验和规范化。声明随 manifest 一同参与包摘要。未声明来源、许可与能力的历史包可查看和锁定，受控运行需要补齐声明并完成复核。

复核声明采用 [in-toto Statement v1](https://github.com/in-toto/attestation/blob/main/spec/v1/statement.md)：`subject` 绑定包名及 manifest 的 SHA-256，`predicateType` 为 `urn:dios:package-review:v1`，`predicate` 包含精确声明与检查结果。这里的 predicate 定义 DiOS 的准入检查语义；[SLSA](https://slsa.dev/spec/v1.2/provenance) 构建来源验证可作为检查证据接入，当前未自动授予 SLSA 等级。

每份复核必须包含 `source`、`license` 及每个 `capability:<名称>` 的检查，全部通过才能准入。检查结构为：

```json
{
  "result": "passed",
  "evidence": {"kind": "file", "id": "对象ID", "version": 1},
  "digest": "sha256:证据内容摘要"
}
```

证据复用通用对象服务的 `file` 或 `artifact`，绑定版本、摘要和作用域；缺失、跨作用域、摘要不符、已删除或过期的证据阻断准入。来源、许可证适用性及能力实测由受信复核者确认。登记操作不运行包代码、不访问外部来源、不自动扩大工具权限。

## 智能体适配器准入

采用运行契约 0.2 时，将 DiAgent 声明中的 `adapter` 和 `capabilities` 放入根包的 `declaration`，保留来源与许可。适配器标识、版本、Harness 版本、传输和输入上限随包摘要一起复核。声明不授予工具权限。

[DiAgent 初版声明格式](https://github.com/HQIT/DiAgent/blob/bab7c869d5e1646cc25df1a4d498cf90563706e1/schema/adapter.schema.json)只列出 Task 的 `task-files` 和 `jsonl-v1`。登记 Service 时，使用包含 `service-http-v1` 的 `schema/adapter.schema.json`，将 `adapter.transport` 设为 `service-http-v1`。

以下为冻结执行配置的增量字段，`agent` 对应锁文件中唯一声明适配器的根包，类型为 `harness`。

```json
{
  "agent_adapter": {"agent_ref": "agent-01", "package": "agent", "contract_version": "0.2", "requires": []}
}
```

- 编译时要求 E2AG、版本匹配、传输与 Worker 一致，且输入上限已核定。当前受管 Task 入口使用 `jsonl-v1`。
- `task-files` 和 `service-http-v1` 均可登记，绑定 JSONL 配置时返回 `ADAPTER_TRANSPORT_UNSUPPORTED`。Service 的冻结版本使用 `bridge: service-http-v1` 和 `launch.kind: service`，固定镜像摘要与部署网络。普通 Task Worker 不接受这个启动配置。
- 即使 `requires` 为空，根包也须具备上下文隔离、取消确认和原生工具拦截能力。额外要求由同一包满足，依赖包的能力不叠加。
- 入队前按 Worker 对 `payload` 的 JSON 编码计算 UTF-8 字节数，并沿用现有包复核和 E2AG 授权检查。能力的真实行为由复核证据证明。

持有调用锁的 `CallOwner` 使用 `service:<call_id>` 在当前作用域登记 Run。应用入口须提供经过验证的同作用域主体和本人委托，省略主体的策略路径只供受信内部调用。每次重试均复核准入权限。首次写入在与主体更新相同的作用域写锁内再次核验主体修订和工作策略，排队期间主体停用、修订或授权变化时拒绝登记。账本保存调用标识、协议和请求摘要，消息正文留在调用方。相同输入重试返回原 Run，输入、主体、工作范围或冻结版本变化时拒绝登记。登记时不创建 Attempt，不启动进程，也不派发 HTTP 请求。

管理员在冻结配置中为每个 Agent 指定稳定的 `agent_ref`，沿用包名的字符规则。同一 Agent 跨版本沿用同一引用，使用相同适配器的不同 Agent 分别指定引用。首次升级已包含 `agent_adapter` 的配置时，先排空旧任务，补齐引用并重新发布。未启用适配器契约的配置沿用原准入规则。

DiOS 从冻结配置写入引用，提交者不能覆盖。每个作用域内，同一引用最多有一次在途执行。等待、取消待确认或结果未知时，后续任务留在队列并显示 `AGENT_BUSY`。确认结束或对账解除占用后，其他 Worker 可继续领取。不同引用仍受原容量和预算约束。

Harness 的选择与启动由 DiAgent 适配器负责。DSH 使用 [Headless SDK 入口](https://github.com/HQIT/DiAgent/blob/164f3ee1968f02e3d362a0aa8918012b2b2ecf59/src/dsh/task-runtime.ts#L93-L97)，镜像按[运行依赖裁剪](https://github.com/HQIT/DiAgent/blob/164f3ee1968f02e3d362a0aa8918012b2b2ecf59/docker/agent-task-dsh/prune-runtime.mjs)，保留协议、执行和受控工具所需依赖。其他 Harness 可通过独立 Adapter 接入，按同一契约声明能力并接受 E2AG 治理。DiOS 不加载厂商 SDK。

## 运行实例与执行尝试

配置了 `agent_ref` 的任务由 DiOS 在领取时分配 `remote.runtime_instance_id`。Worker 用它作为执行后端句柄，按原 `attempt_id` 关联 DiAgent 输入、会话与 E2AG 授权。预分配标识后仍可在启动前拒绝任务。

当前按需执行每次重试分配新实例。对账同时核对 Attempt、启动句柄、退出回执和原进程启动标识。中途观测不到进程时保留原绑定，替换进程或其他实例的回执无法结清本次执行。

旧记录和未启用适配器契约的任务沿用 Attempt ID 作为句柄，历史回执无需迁移。升级时先停领并排空受管任务，控制面和 Worker 均升级后再恢复领取。旧 Worker 按 Attempt ID 启动新受管任务时，启动报告会被拒绝。

### 实例观测与执行状态

本地 `workers` 查询按 Attempt 返回受管实例标识 `runtime_instance_id`、实例状态 `instance_state`、最近观测 `runtime.observed_at`、已记录阶段 `phase` 和当前执行状态 `execution_state`。观测超过 `--fresh-seconds` 窗口后，实例与执行均显示 `unknown`，保留上次观测及阶段。租约过期或结果待对账时，近期实例观测仍可查看，执行状态为 `unknown`，具体原因见 `unknown_reason`。

适配器明确报告 `idle` 时，实例显示空闲，未结工作仍占用 Agent，执行状态待核实。暂停、等待输入或审批均保留原绑定。存在未知执行时，`actual_concurrency` 返回 `null`。

`report_sequence` 是 Attempt 阶段快照序号，允许跳号。`event_version` 是同一 Run 内从 1 连续递增的事件版本。`apply_projection` 收到跳号事件时，按 Run 补查缺失区间和目标摘要，账本缺号返回 `EVENT_GAP` 并保留原投影。重复和旧事件不推进投影，同版本摘要冲突拒绝。补查不代替逐条签收。

### Worker 重启对账

本地 Worker 先按原启动记录核对实例句柄和进程启动标识。实例仍存活且启动时已登记独立回执能力时，通过原 Attempt 绑定和会话只读查询结果。完成回执须与完整 JSONL 终帧一致，通过结果授权、证据与工具回执检查后，确认原 Attempt。仅有退出日志不能确认这类任务成功。

执行未完成、观测失联或身份冲突时保留占用。取消、撤权或失败回执核验通过后，由绑定的执行后端停止原进程，凭匹配的退出证据对账。按需 Docker 沿用退出回执。重启对账不续旧租约、不重新发送输入或工具调用。

### 停止与回收的执行边界

受管实例创建时，Docker 后端把实例、Run、Attempt、Worker 身份与原执行代次的绑定摘要写入容器标签。停止和删除前，后端核对该摘要、容器 ID 与进程启动时间，对已核验的容器 ID 操作。远端 Worker 对账与终态清理命令沿用原绑定。E2AG 授权和控制面所有权裁决仍由 DiOS 负责。

旧代次、无绑定请求、进程证据缺失或同名替换均拒绝控制。缺少绑定能力的后端在启动前拒绝受管任务。升级前须排空带实例 ID 但没有绑定标签的旧容器。默认 `local-docker-v1` 后端仅支持按需启动，禁止原地重启容器或将其转给下一次执行。

### 实例复用

默认按需回收。冻结配置要求 `task-result-v2` 时，可在顶层设置 `"instance_policy":{"mode":"warm","idle_seconds":60}` 或 `"instance_policy":{"mode":"resident"}`。保温期限从结果确认时算起，常驻实例保留至停用或回收。用户挂载、容器内凭据及未声明常驻工具能力的工具通道继续按需回收。

本地受信后端须按原绑定执行 `release(handle, session_id, receipt)`，返回与 Run、Attempt、会话和结果回执一致的 `released` 证明。Worker 复核原进程空闲后才解除 Agent 占用。清理失败时按原绑定停止并移除实例，销毁未确认时继续占用，保留已确认结果。

下一次领取重新核验 E2AG 授权。复用仅限原作用域、节点、后端、Agent、配置版本、主体、操作者和策略。新绑定上的 `reuse(handle, spec, previous)` 须原子核对原所有者与进程，隔离会话和工作数据，再接受本次输入。超期、撤权和停领触发回收。原 Attempt 标识与启动绑定随移交预留一并入库。移交不明时保留占用，等待对账。[定向用例](../../backend/tests/test_managed_instance.py)使用受控测试后端。

### 受管常驻执行

本地 Docker Worker 通过冻结配置显式启用。默认按需路径保持不变。

1. 使用通过准入的 [Adapter 声明](https://github.com/HQIT/DiAgent/blob/2d571a78eb848cf61523511600e6fce2c05edbb5/schema/dsh-resident-adapter.json)和对应镜像。`agent_adapter.requires` 在原有能力上增加 `task-result-v2` 与 `resident-jsonl-v1`，设置 `"instance_policy":{"mode":"resident"}`。通过 `launch.command` 传入 `["--resident"]`，镜像入口支持 `--control`。控制目录使用实例独占的临时文件系统。使用固定模型，默认关闭工具。禁止自定义挂载、容器内 Secret 和子任务。
2. 在 E2AG 受信策略的 `profiles.<profile_id>` 或对应版本中设置 `work_scope`，例如 `"work_scope":"project-a"`。每个隔离范围必须使用独立标识。当前粒度为策略配置，提示词中的客户或工作名称不会切换范围。缺少范围或请求自行传入 `work_scope_digest` 时拒绝执行。
3. Worker 在启动和移交前核验授权。相同主体、操作者、Agent、版本、策略和范围内，Adapter 保留内部对话，按 Attempt 独立绑定会话及回执。原所有者在移交后不能继续控制实例。范围变化时先确认旧容器已移除，再启动新容器。销毁后上下文随实例释放。
4. Worker 通过本地 Docker 执行镜像控制入口，查询结果、释放或停止。恢复沿用已有回执与进程核验，禁止因入账中断重发提示。停领后按原绑定回收实例。

[定向联验](../../backend/tests/test_resident_docker.py)使用本地已构建的受管任务镜像和隔离网络中的固定响应模型。在 Linux 的 `backend` 目录设置 `DIOS_TEST_DSH_IMAGE` 为本地镜像引用，运行 `DIOS_TEST_DOCKER=1 PYTHONPATH=.:tests:../sdk/python/src python -m unittest -v test_resident_docker`。同一 Agent 连续执行 A、A、B 三次，检查第二次携带 A 的上下文、入账恢复不重复调用模型、第三次更换进程且不带 A 的内容。

#### 常驻实例使用受管工具

[工具能力声明](https://github.com/HQIT/DiAgent/blob/187a2948637cf388a472f0612ad8d7638e59504a/schema/dsh-resident-adapter.json)及冻结配置都需增加 `resident-tools-v1`，例如 `"tool_channel":{"tools":{"lookup":"search"}}`。本地 Worker 使用已有工具目录、审批人和凭据配置。只读挂载由 Worker 创建的专用通道目录。原无工具适配器的冻结摘要保持不变。

每次领取重新检查工具权限，为本次 Attempt 创建独立监听，绑定新会话后才允许调用。执行结束时清退连接并移除监听，实例空闲期间没有工具入口。工具别名和注册内容的摘要随启动记录保存，变化时回收旧实例，重新发现工具。

需要凭据的工具在目录中声明 `credential_ref`。冻结版本和工作策略中的 `secret_refs` 须与工具引用匹配（冻结配置的输入字段为 `secrets`）。网关在派发时解析当前获准的凭据并核验版本和内容。凭据轮换沿用已有提供方规则，引用版本改变需更新冻结配置。常驻通道不接受 `worker_secret_refs`、远端工具网关或模型凭据挂载。

[工具联验](../../backend/tests/test_resident_docker.py)使用真实 DSH 和 Worker，模型与外部工具采用测试响应。前两项工作分别等待审批并使用不同的测试凭据，第三项等待审批时取消。预期同一实例、三个会话、两次派发，取消后移除容器。

#### 受管模型凭据

本地 Worker 在原工具目录旁提供一次任务有效的模型套接字。要求 [DiAgent 声明](https://github.com/HQIT/DiAgent/blob/987a779d2824913cd2a76bae9ded1a69c759d1f6/schema/dsh-resident-adapter.json)和 `agent_adapter.requires` 同时包含 `model-socket-v1`。沿用 E2AG、已授权的 `tool_channel.tools` 和非特权用户。禁止额外挂载和远端工具网关，明确设置 `launch.network` 为 `none`。按需运行可用 `command: null` 沿用镜像入口，常驻保持上述 `--resident` 及 `resident-tools-v1` 约束。

在冻结配置中加入以下字段，已有工具的凭据引用须一并保留。

```json
{
  "model_channel": {"model":"example","base_url":"https://model.example.org/v1","credential_ref":"inference"},
  "secrets": [{"ref":"inference","version":"v1","target":"/run/secrets/inference"}]
}
```

工作策略绑定更新后的配置摘要与 `secret_refs`。宿主凭据目录的 `inference` 条目沿用版本、范围、状态、允许的配置、路径和内容摘要，另外要求 `base_url` 与 `model` 同时匹配。此引用仅供模型请求使用，`target` 只用于沿用凭据描述格式。镜像内模型名保持一致，地址为 `http://127.0.0.1/v1`，省略 `api_key`。

Worker 仅转发指定模型的 `POST /v1/chat/completions`。每次请求重新检查当前会话、执行所有权、工作授权与凭据。轮换时先备好新文件，再原子切换目录条目的路径与摘要。停用、摘要不符或授权失效会阻断后续请求。引用版本变化需重新冻结。任务结束关闭两侧连接并移除监听。[定向测试](../../backend/tests/test_model_channel.py)覆盖轮换及拒绝条件。

Linux 本地 Docker、同一镜像、ecnu-max、并发 1。以 Worker 开始领取为起点，正文计至模型流首次返回非空内容，完成计至 Worker 返回。短文本用相同三条提示，按需和复用各取三次中位数。

| 运行方式 | 发起模型请求 | 收到首段正文 | 工作完成 |
| --- | ---: | ---: | ---: |
| 按需启动 | 5.24 秒 | 5.70 秒 | 7.51 秒 |
| 常驻首次启动（单次） | 7.71 秒 | 8.17 秒 | 9.87 秒 |
| 常驻后续复用 | 2.42 秒 | 3.28 秒 | 4.90 秒 |

常驻容器轮间内存约 204–225 MiB。另一次工具任务由测试身份经 E2AG 批准，模拟外部工具执行一次，模型请求两次，共 9.89 秒。审批任务单独计时。

## 停止与结果裁决

受管任务以原 Run、Attempt、Worker 实例和执行代次为准。取消先获准时，迟到的完成提交不能生效。成功先提交时，后续取消返回原结果。重复取消返回当前状态。

Worker 根据启动记录核对执行句柄、运行适配器、节点启动标识和进程实例。只有原进程已退出或死亡，才能以退出观测确认停止。普通进度报告、适配器本地停止标记、进程失联均不能代替退出证据。Worker 失联后沿用原绑定的退出回执和对账流程。

工具已派发或结果未知时，保留占用并等待核实，禁止自动重放。撤权仍阻止后续执行和成果接收。核实原工具回执后可继续对账。尚未派发的审批请求随任务终止关闭。

### 独立结果确认

本地受管任务在冻结版本要求 `task-result-v2` 且绑定后端提供 `get_result(handle, session_id)` 时，Worker 在启动记录中标记 `managed_result`。原进程仍在运行时，只有原会话的完整 JSONL 终帧与独立查询返回的结果一致，且 Run、Attempt、输入摘要、会话和 Task v2 输出摘要对应同一回执，才能进入确认。摘要由受信适配器对原始结果字节计算，DiOS 复算绑定摘要，核验并保存实际收到的产物。

E2AG 复核结果接收权限。工具副作用结清后，原回执、产物编号和成功状态在同一事务提交。答复丢失时按原绑定取回同一编号，已有裁决不重新授权或记账。缺少独立回执时仅凭退出日志不能确认成功。普通按需 Docker 继续核验退出证据。

### DSH Headless 联验

[定向用例](../../backend/tests/test_headless_worker.py)运行真实 Docker Worker、E2AG、DiAgent 和 DSH。模型端点在隔离网络内返回固定工具请求，工具端记录调用。测试不使用外部模型凭据。

| 场景 | 验收条件 |
| --- | --- |
| 批准 | 模型只看到获准的 `lookup`。审批前零调用，批准后按原参数执行一次，结果回到 DSH，原 Attempt 成功并回收容器 |
| 等待审批时取消 | 工具零调用，未派发请求关闭。原会话和进程实例保持一致，Worker 核实退出、回收容器，迟到的完成提交被拒绝 |

在本机 Linux Docker 上用非 root 用户执行。准备[受管任务镜像](https://github.com/HQIT/DiAgent/blob/164f3ee1968f02e3d362a0aa8918012b2b2ecf59/README.md#dsh-受管执行入口)，工作目录为 `/app`，入口为 `node --disable-sigusr1 dist/task/managed.js`，镜像内的 `python3 -I` 可导入 `dios_sdk.mcp`。联验使用 DSH 和 SDK Client 0.2.2-rc.3、dios-sdk 0.1.23。测试配置沿用 `NARB_DISABLE_NATIVE_CACHE=1`，直接加载镜像中的原生模块，保留 Worker 的只读根文件系统和 `/tmp` 的 `noexec`。

```sh
cd backend
DIOS_TEST_DOCKER=1 DIOS_TEST_DSH_IMAGE='<本地镜像 ID>' PYTHONPATH=.:tests:../sdk/python/src \
  python -m unittest -v test_headless_worker
```

## 状态、授权与撤销

```mermaid
flowchart LR
    P[固定包摘要：待复核] --> R[来源、许可、各项能力证据]
    R --> A[准入 / 拒绝]
    A --> D[Deployment 与任务提交门禁]
    D --> E[E2AG 执行与结果接收检查]
    A --> X[撤销或重新复核]
    X --> F[旧任务准入版本失效]
```

准入账本按作用域、包摘要和复核版本追加，数据库禁止修改或删除旧记录。写入采用预期版本比较与幂等键，竞争复核只有一方成功。查询保留最新状态及分页历史。

任务提交在同一数据库事务中固定每个包的复核版本。E2AG 在执行授权、续接、工具所需的当前授权检查及结果接受时检查该版本：撤销或任何新复核会使旧绑定失效，重新批准后仍需提交新任务。机器执行、会话绑定、工具授权与预算继续沿用现有 E2AG 链路。

Deployment 提交及激活时重新检查现行准入，普通任务提交同样受门禁控制。客户端不能提供或替换任务的 `package_admissions`。只有通过受控 Revision 发布和任务提交形成的绑定可以进入这条路径。

## 管理入口

Linux 受信本地管理 CLI：

```sh
.venv/bin/python -m app.runtime.cli --database-url "$DIOS_RUNTIME_DATABASE_URL" \
  --scope example package-review record --file review.json \
  --expected-version 0 --key review-001 --actor reviewer

.venv/bin/python -m app.runtime.cli --database-url "$DIOS_RUNTIME_DATABASE_URL" \
  --scope example package-review show 'sha256:包摘要' --after 0 --limit 50
```

`review.json` 包含 `manifest`、`decision`、`statement`。`decision` 为 `admitted`、`rejected` 或 `revoked`；首次复核预期版本为 0，后续使用当前版本。`--actor` 是受信本地操作审计标识，远程用户审批身份与企业目录 API/Console 入口由 K04-1.04 接入。

新增 `runtime_package_admission_schema` 与不可变复核账本，迁移保留原表。应用到既有数据库需要先排空任务，再执行已有迁移与恢复流程。已入队且未捕获准入版本的旧包任务无法获取新的执行授权。

## 工程验证

[工程证据](evidence/package-admission-20261126.json)：78 项相关测试通过、0 跳过，涵盖来源/许可声明、固定证据、跨作用域拒绝、竞争复核、不可变历史、部署与任务门禁、E2AG 撤销及重新批准、真实 Docker 执行和备份恢复。开发环境已迁移部署，85 个任务、89 次尝试、239 个产物身份完整保留。
