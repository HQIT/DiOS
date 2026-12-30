# 知识 Provider 契约

DiOS 管理可替换检索能力、来源版本和读取授权。项目、岗位、资料分类、产品字段和客户源系统的权限映射由独立应用负责。统一接口使用不透明来源标识、不可变对象引用和服务端认证主体。

## 来源与权限

每个来源包含 `source_id`、单调递增的 `revision`、精确 `object_ref`、`provenance` 和可选 `expires_at`。来源说明仅含 `namespace/key/version/locator`，URI 或位置字符串只用于引用展示，服务不主动访问。文本来源绑定一个文件或产物版本，其 SHA-256 和字节数由对象存储验证。

```mermaid
flowchart LR
    A[受管智能体] --> B[Worker 与 E2AG 派发]
    B --> K[限定来源和版本]
    K --> C[Knowledge Provider]
    V[现有 v1 认证入口] --> C
    C --> D[来源版本索引]
    C --> E[ObjectReader]
    E --> F[当前主体与对象权限]
    F --> G[不可变内容与生命周期]
    G --> H[文本及可核验引用]
```

查询身份来自 Runtime 的认证依赖；查询参数不能指定主体、项目或权限。`object.read` 和 `object.download` 均需通过，原生产物同时检查 Run 权限。权限过滤先于匹配和排序，结果不提供未授权来源的标题、数量或位置。释放结果前重查权限、身份、到期时间及来源索引版本；检索期间来源发生替换或删除返回 `KNOWLEDGE_VIEW_CHANGED`。

对象授权沿用 E2AG 决策记录。Agent 发起工具调用仍须通过现有 Work 授权、审批和派发控制点；数据读取接口本身不签发执行授权。各对象的权限判断以其实际检查时点为准；跨服务同时撤销的全局原子快照不在本地 Provider 的一致性声明中。

## 受管单来源检索

Worker 通过工具通道请求 `search_scoped`。E2AG 授权通过后，[DiOS 派发进程](../../backend/app/runtime/tool_invocations.py) 直接调用内置检索函数，再把片段和出处返回给 Worker。`local` 指函数在派发进程内执行，原件可以存放在远端对象存储。

操作员在工具目录登记 `transport=knowledge-local`、`name=search_scoped`、`permission.action=knowledge.search`，不配置 URL 或外部凭据。使用 [INPUT_SCHEMA](../../backend/app/services/knowledge_tool.py) 声明参数，按既有目录规则固定实现摘要，在工作权限和 Worker 工具别名中显式授予。配置示例见[派发测试](../../backend/tests/test_runtime_knowledge_tool.py)。

只有绑定有效主体的 Run 可以执行。派发、结果封存前和 Worker 取回成功回执时均复核 E2AG。读取原件和交付时核验来源修订、对象版本、读取与下载权限。原生执行产物还要核验 Run 和产物读取权。无主体时拒绝执行，不回退到操作员权限。

工具参数只指定一个来源。先按来源定位并校验固定版本，随后由已配置的 Provider 在这一份资料中匹配。示例中的标识须替换为实际绑定。

```json
{
  "query": "额定电压", "read_mode": "direct", "source_limit": 1, "passages_per_source": 2,
  "sources": [{"source_id": "manual", "source_revision": 7,
               "object_ref": {"kind": "file", "id": "spec", "version": 3}}]
}
```

成功时工具的 `content[0].text` 包含 `dios.knowledge/v2` JSON。以 `receipt_id`（调用 ID）、`source_id` 和回执内的 `rank` 区分各段。每段保留命中文字及前后各至多 64 个码点，按原文顺序返回 1–20 段。按原件 UTF-8 解码后的 Unicode 码点定位，`selector.start` 从零开始，`end` 不包含在内。直读模式的 `snapshot_id` 为原件 SHA-256 摘要。引用必须同时保留来源修订和精确对象版本。

无命中返回空 `items`。越权、版本变化和执行失效均不能当作无命中。工具结果按原有运行产物策略留存，Worker 取回时的权限复核不改变独立的历史产物访问策略。此工具只支持文本直读，不新增应用 HTTP 接口，也不改变 v1 的既有调用。

## 手动索引任务与受限发布

[知识索引契约 v1](../../contracts/runtime/knowledge-index-v1.json) 定义受管任务的消息与发布条件。当前已有受管提交和条件发布接口，默认部署仍使用文本直读。默认配置未声明持久索引，不能将来源绑定的 `applied` 或一次成功的全文查询显示为索引已发布。

### 运行时与 SDK

公开接口位于现有 Runtime 根路径。SDK 0.1.24 增加下列方法。仅在提供受管索引扩展并且调用者具有执行主体时，能力发现才增加 index.submit、index.status、index.cancel。现有两个读穿 Provider 保持原状。

| 请求 | TaskClient 方法 | 约束 |
|---|---|---|
| POST /knowledge/index-target | knowledge_index_target | 输入不可变对象引用，返回已批准的 target 与 active_generation_id。缺少已登记来源或处理配置时不创建任务 |
| POST /knowledge/index-jobs | submit_knowledge_index | 提交下方 submit。复用 Run 幂等回执、动态输入和 E2AG 准入 |
| GET /knowledge/index-jobs/{id} | knowledge_index_status | 操作 ID 等于 Run ID。按当前主体、来源及版本复核后读取执行记录 |
| POST /knowledge/index-jobs/{id}/cancel | cancel_knowledge_index | 路径与消息 ID 必须一致，使用 Run 版本竞争，已发布拒绝取消 |

[运行时接口](../../backend/app/services/knowledge_index.py) 通过 Provider 的 index_backend 扩展解析已获准的精确来源与配置。profile_ref.version 固定为执行配置摘要。只有启用 E2AG 的动态输入配置可用。现有已上传对象需要先有匹配的活动来源，应用不能自行创建受信任绑定。

提交事务内 reserve 固定当前票据和预期代次。受管执行配置通过权限 knowledge.index.build 发起构建，参数仅包含 target。构建成功且产生可信验证证据后，由受信服务端适配器在当前 Attempt 和租约仍有效时调用 publish_verified。发布对同一资源另查 knowledge.index.publish 权限，沿用现有委托与策略校验。head、verification 和 activate 必须复用传入事务，切换指针和记录 knowledge.index.published 同时提交。远端候选须预先准备好，事务内只切换本地指针。发布后按操作查询回执。

### 单节点可选持久索引

安装 [knowledge-platform](https://github.com/HQIT/knowledge-platform) 的 `hqit-knowledge-platform` 0.1.1 wheel，执行已有 Runtime 数据库迁移，在同一节点为 API 和 Worker 配置相同的私有读写目录、执行配置和 Provider。

| 环境变量 | 取值 |
| --- | --- |
| `DIOS_RUNTIME_KNOWLEDGE_PROVIDER` | `knowledge-platform-v1` |
| `DIOS_RUNTIME_KNOWLEDGE_INDEX_DIR` | 预先创建的专用目录，包含原文快照和派生索引，按执行域隔离 |
| `DIOS_RUNTIME_KNOWLEDGE_INDEX_PROFILE` | 已登记、支持动态输入的 E2AG 执行配置 ID |

管理员将有权读取的固定对象版本登记为唯一有效来源。受管执行配置在工具目录登记 `knowledge-local` 工具。建索引任务调用 `build_index`，参数仅含本次任务的 `target`，要求 `knowledge.index.build`。候选试读成功后，Worker 复核独立的 `knowledge.index.publish` 权限、票据和对象版本，在同一事务中激活代次并写回执。候选和原文归知识中台，票据、验证证据和发布回执归 DiOS。

受管索引检索的范围由调用方在提交 Run 时通过 `input_payload.knowledge_sources` 固定，每项包含 `source_id`、`source_revision`、`object_ref`、`generation_id`，条目不得重复，不设 8 份上限。范围随任务输入受 12288 字节限额约束，来源登记仍以每个执行域 100 份为限。已有调用方须将范围放入结构化任务输入，仅在提示词中提供标识会被拒绝。Worker 在检索前和结果交付前校验每个请求项完整匹配该范围内的一项。范围缺失、为空、格式错误或请求越界均拒绝。任务范围只能收窄已有权限，E2AG 授权、对象访问权和代次校验仍独立生效。工作空间及员工归属由上层应用管理。

员工的 `search_scoped` 要求 `knowledge.search`。按 [INDEXED_SCHEMA](../../backend/app/services/knowledge_tool.py) 发送以下三个字段，即检索当前已认证 Run 的完整固定范围：

```json
{"query": "额定电压", "read_mode": "indexed", "passages_per_source": 2}
```

需要收窄范围时，可同时附加 `sources` 和 `source_limit`：`sources` 为固定范围内的 1–8 份，`source_limit` 等于来源数。两者只出现一个、数量不符或来源越界均拒绝。

检索前后和交付前逐份检查授权和有效代次，任一来源失效则整次失败，不跳过来源，也不改为直读。每份最多 20 条，单次合计最多 160 条，完整响应最多 1 MiB。超出合计限额返回 `TOOL_RESULT_TOO_LARGE`，不截断结果，可减小 `passages_per_source` 或收窄范围后重试。结果按固定范围内的来源顺序返回，`rank` 仅在单个来源内有效。

Worker 将已登记的输入模式说明随工具下发，缺少说明时保留原别名提示。当前全文检索的 RUN_SCOPE_SCHEMA 使用空格分隔的原文字词，一次覆盖全部授权资料。模型根据 items 中的 passages 作答并标注来源，缺少证据时指出缺项。

工具目录固定了参数模式摘要。沿用旧模式的登记可继续使用显式来源形式，只允许员工搜索本次任务完整范围时，按 `RUN_SCOPE_SCHEMA` 登记，模型无需填写来源。需要同时支持显式子集和完整范围时采用新版 `INDEXED_SCHEMA`。两种模式均须同步更新授权中的 `resource_version`。该配置仅提供受管检索。工具授权配置及拒绝发布用例见[集成测试](../../backend/tests/test_runtime_platform_index.py)。

未启用该扩展时，现有查询不会生成索引任务。验证和发布阶段仅在具备对应事实时展示，当前无中间百分比。

### 谁可以发起和发布

在已有受管智能体工作上下文中，用户手动指定来源、精确对象版本和已批准的处理配置版本。DiOS 从可信上下文取得主体、授权范围和 Run，单独判定读取、构建和发布权限。检索权限不授予写入权。客户端只可提交 `submit` 和 `cancel`，按操作 ID 读取 `status`。内部 `publish` 仅由 DiOS 在校验通过后自动发起，禁止注册为面向应用或智能体的工具。

各入口分别校验 [JSON Schema 2020-12](https://json-schema.org/draft/2020-12/json-schema-validation) 对应的 `$defs`。根联合模式只用于离线检查，不能作为提交入口的输入模式。示例中的标识均为占位值。

**提交 submit**

```json
{
  "target": {
    "source_id": "manual", "source_revision": 7,
    "object_ref": {"kind": "file", "id": "spec", "version": 3},
    "profile_ref": {"id": "approved-profile", "version": "2"}
  },
  "idempotency_key": "request-42"
}
```

参考 [AIP-151](https://google.aip.dev/151) 的长任务模式。受理后返回操作状态与查询位置。采用 HTTP 时，[202](https://www.rfc-editor.org/rfc/rfc9110.html#section-15.3.3) 仅代表受理。操作 ID 在重试中保持稳定，Attempt 随实际执行更新。任务与受理时的目标、授权域和预期活动代次绑定。相同授权域与主体下，同键同参重放返回原操作，同键异参拒绝。不同键重复提交同一在建目标时，只复用有权查看且执行授权一致的操作。

| 状态 | 判定依据 |
|---|---|
| queued / awaiting_approval | 已持久受理或正在等待现有 E2AG 审批。批准内容绑定目标和动作。 |
| building / verifying / publishing | 分别对应隔离构建、完整性与可查询性验证、条件发布。每个阶段关联真实 Attempt。 |
| cancel_requested / cancelled | 请求取消先阻止后续发布，执行停止或确认未开始后才能标记取消。已发布的操作拒绝迟到的取消。 |
| result_unknown | 执行或提交结果未确定，按操作及代次对账。单次查询超时仅标记观测过期，保留最近状态，不重派。 |
| failed / published | 失败保留阶段和原因。发布成功必须有回执。历史回执仅证明当时已发布，当前可用性仍检查目标、活动代次和权限。 |

**取消 cancel** 使用操作版本作并发检查。以下请求与发布示例竞争同一版本，最多一个可以提交。

```json
{"operation_id": "op-42", "expected_version": 5}
```

**受限发布 publish** 由服务端组装。首次发布的预期代次为 null，重建时须与受理时记录的代次一致。客户端不能提供或刷新该值。

```json
{
  "operation_id": "op-42", "expected_version": 5, "attempt_id": "attempt-2",
  "invocation_id": "call-8", "generation_id": "g12",
  "expected_generation_id": "g11", "verification_ref": "check-12"
}
```

发布前通过 [E2AG 派发记录](../../backend/app/runtime/tool_invocations.py) 复核当前执行者、租约、授权代次、会话、参数和审批有效性。核验来源仍启用且未过期、对象仍可读、处理配置仍获准。验证证据必须绑定同一目标、原件摘要、Attempt 和候选代次，并证明内容完整且可查询。任一项无法确认均不得发布。

条件提交同时检查目标修订、当前构建任务、操作版本、有效执行授权、取消状态和预期活动代次。原子切换活动代次、写入回执并推进操作版本。旧任务晚到不得覆盖新任务。同一发布重放只回读已提交回执，不再切换。回执丢失时先对账，禁止盲目重发。

**状态 status** 的时间为服务端 Unix 秒。下例表示发布赢得版本竞争。若取消先提交，后续发布必须失败。

```json
{
  "operation_id": "op-42", "version": 6, "run_id": "run-6", "attempt_id": "attempt-2",
  "target": {
    "source_id": "manual", "source_revision": 7,
    "object_ref": {"kind": "file", "id": "spec", "version": 3},
    "profile_ref": {"id": "approved-profile", "version": "2"}
  },
  "state": "published", "observed_at": 1797638402,
  "receipt": {"invocation_id": "call-8", "generation_id": "g12",
              "verification_ref": "check-12", "published_at": 1797638401}
}
```

同版重建失败时，仍获授权且满足配置要求的旧代次可以继续使用。原件换版后，新版本等待新索引，不得回退到旧版或静默改为直读。历史引用继续绑定原件版本，重读时复核权限。

### 跨源语义发布

宿主以 `SemanticBarrier(console, gate, worker=(worker_id, instance))` 绑定已注册的本地 Worker。只读核验不提交任务。受管审批和发布按操作创建独立 Run、Attempt、会话与 E2AG 授权。沿用原主体、配置摘要和委托约束。当前单节点路径要求支持动态输入的普通配置，未绑定 Worker、子执行和固定执行修订均拒绝写入。

原检索可以正常结束。原 Run 和成功的限定检索调用提供证据，核验调用参数、工具登记、固定来源、对象权限、发布回执与活动代次。提交前按新会话检查动作权限，发布必须具备 `knowledge.semantic.activate`。知识中台按操作号去重，重试重新授权。回执分别记录原检索与新执行，提交后确认失败进入对账。

## v1 接口

基路径 `/api/os/runtime/knowledge`。

| 接口 | 内容与权限 |
| --- | --- |
| `GET /capabilities` | 返回协议版本、支持操作、格式、限额、索引及缓存模式 |
| `POST /search` | `{query, limit}`；返回获准文本、对象摘要、来源版本和位置 |
| `POST /excerpts` | `{object_ref, snapshot_id, selectors}`；按 1–20 个 `TextPositionSelector`（Unicode 码点，左闭右开）返回固定对象版本的 `excerpts`，合计最多 1 MiB UTF-8。要求对象读取与下载权限，不要求登记来源；摘要不符返回 `KNOWLEDGE_VIEW_CHANGED`。SDK 0.1.25 方法为 `knowledge_excerpts` |
| `GET /sources/{source_id}` | 管理者读取来源当前修订号与绑定，用于冲突处理 |
| `PUT /sources/{source_id}` | 管理者替换或删除来源；要求 `expected_revision` 和 `idempotency_key` |

替换请求使用 `state: active`、`object_ref`、`provenance` 和可选到期时间。删除请求使用 `state: deleted`，不携带对象和来源说明。旧版本不随新版本自动授权。更新同一来源只改变当前索引绑定；原对象和历史变更请求保留。

相同幂等键及请求返回原回执，不重复应用；同键不同请求拒绝。重放过去的成功更新不会恢复后来已删除的来源。并发修改以修订号冲突结束，调用者须重新读取业务状态后决定下一次变更。

Python SDK 0.1.15 提供 `knowledge_capabilities`、`search_knowledge`、`replace_knowledge_source`、`delete_knowledge_source`。

CLI 提供 `dios knowledge capabilities/search/show/apply`；`apply SOURCE_ID --file mutation.json` 使用相同修订号和幂等请求。通过 `DIOS_ACCESS_TOKEN` 提供凭据。公开 Python `dios_sdk.knowledge.KnowledgeProvider` 定义可独立实现的结构接口。

## 更新和失效传播

| 变化 | 查询效果 | 内容与历史 |
| --- | --- | --- |
| 来源替换 | 当前来源立即绑定新对象版本；新版本独立授权 | 旧对象及原变更请求保留 |
| 来源删除 | 当前索引标记删除；不再返回 | 保留来源 ID、修订号和变更回执 |
| 来源或对象到期 | 每次读取及释放结果前按当前时间过滤 | 留存与物理回收由对象服务执行 |
| 主体或对象撤销 | 使用当前凭据和对象权限重新检查 | 已下载到调用方的副本不受服务端删除控制 |
| 对象删除或派生失效 | ObjectReader 拒绝，检索结果不含该内容 | 沿用对象墓碑、恢复与共享内容回收规则 |

Provider 必须区分 `accepted`、`applied`、`failed`。只有对应索引完成更新、缓存失效完成或明确未使用缓存时，才能报告 `applied`。异步 Provider 应暴露稳定操作 ID 和查询状态；控制面观察超时不触发重复写入。当前两种实现共用事务化来源绑定与回执。

首个 `object-read-through-v1` 实现采用事务化的对象引用索引，每次查询重新读取对象，不保存派生文本索引或结果缓存。来源变更和回执在同一数据库事务提交，报告 `index_status: applied`、`cache_status: not_used`。授权、到期和删除直接作用于权威对象读取，无额外异步索引副本。响应均为 `no-store`。

本实现为有界字面检索：每个 scope 最多 100 个来源身份（含墓碑），每来源 1 MiB，每次读取总量 8 MiB，返回最多 20 条。超限明确失败，不减少范围后报告成功。支持 UTF-8 文本；向量检索、图遍历和记忆写入由 Provider 能力声明决定，本实现未声明这些操作。

## 可替换实现的共同要求

知识检索、图谱和记忆 Provider 共用来源版本、授权上下文、更新/删除回执和失效语义。图边、记忆记录等派生结果须关联全部来源版本，任一必需来源不可读时不得输出其派生文本。具体查询语言、向量维度、图遍历和记忆写入属于显式声明的扩展操作，不静默退化为字面检索。

模型和业务应用通过稳定契约消费结果；Provider 不获得调用者未授予的对象权限。[独立 MCP 工具适配器](../../adapters/knowledge-mcp/README.md)通过公开 SDK 访问知识接口，接入现有 Work 授权、独立审批和派发链路。MCP 凭据与 Runtime 读取凭据分离，读取主体由服务端绑定；禁用 operator 作为上游读取身份。

新工具调用读取当前权限和来源；同一已完成 invocation 的重放保留原始回执。来源删除影响新检索，历史执行回执保持原文及原引用，并继续受 Work/Attempt/Session 权限控制。撤销 Work 会阻止 Worker 取得历史回执。历史报告及其他派生成果的级联撤销需要各成果自己的生命周期绑定，当前检索工具不声明自动覆盖全部历史产物。

## FTS5 替代实现

通过部署配置 `DIOS_RUNTIME_KNOWLEDGE_PROVIDER` 选择 `object-read-through-v1`（默认）或 `sqlite-fts5-v1`。重启 API 生效，SDK 和 CLI 请求不变。来源 ID、修订号、权限和历史留在相同权威存储中。查询参数不允许指定 Provider；配置未知或引擎不可用返回明确错误，不静默切回另一实现。

| 实现 | 检索执行 | 内容副本 |
| --- | --- | --- |
| `object-read-through-v1` | 获准文本逐条字面匹配 | 请求内缓冲 |
| `sqlite-fts5-v1` | 获准文本的 SQLite FTS5 trigram 索引与 MATCH | 独立内存数据库，单次查询结束关闭 |

FTS5 索引在对象授权和完整性校验之后建立，只包含当前主体可读内容。排序后沿用来源修订、到期时间和对象权限复核。它不共享检索结果缓存，也不保存跨查询文本副本；新查询重新取得当前来源与权限。因此，删除、替换和撤销无需等待旁路索引同步。该实现验证第二检索引擎的可替换性；持久索引由单节点可选 Provider 提供。

[SQLite FTS5 trigram](https://sqlite.org/fts5.html#the_trigram_tokenizer)支持子串匹配，少于三个 Unicode 字符不能使用 MATCH 命中。本适配器对短词显式使用 SQLite `instr`，对其余词使用转义后的字面 MATCH；大小写统一 casefold，不把用户输入作为 FTS 查询语言执行。排序保持命中词数与来源 ID 的稳定顺序。

[SQLite 内存数据库](https://sqlite.org/inmemorydb.html)在连接关闭时释放。索引构建和查询在工作线程执行，取消通过停止信号与 SQLite progress handler 传入，等待线程结束后返回取消；引擎执行预算为 10 秒，超时返回 `KNOWLEDGE_QUERY_INTERRUPTED`。源码、依赖或运行镜像缺少 FTS5/trigram 时返回 `KNOWLEDGE_PROVIDER_UNAVAILABLE`。capabilities 暴露实际 SQLite 版本与索引生命周期。

[SQLite 本体属于公有领域](https://sqlite.org/copyright.html)，可随产品分发。此适配复用 Python 运行镜像的 SQLite 库，不引入独立数据库服务或客户业务模型；镜像中的其他组件仍遵守各自许可。Runtime 元数据后端与检索引擎独立选择。

## 已发布索引的读取权限

检索已发布代次时，按当前主体对构建配置的 `run.read` 权限核验来源。读取者无需获得构建配置的 `run.submit`。新建索引任务仍要求提交权限。受管检索继续校验执行身份、E2AG 工具权限、来源范围、原文访问权和已发布代次。撤销读取权限后，旧引用也无法用于新的检索。

## 方案依据

[LangChain Indexing API](https://reference.langchain.com/python/langchain-core/indexing/api/index)以来源 ID 和记录管理器跟踪更新、删除与清理；其全量清理要求输入完整数据集。DiOS 使用显式来源替换/删除，不将查询未返回某来源解释为删除。

[Qdrant 一致性说明](https://qdrant.tech/documentation/scaling/consistency-guarantees/)区分写入完成等待、写入顺序和读取一致性。DiOS 的 `applied` 要求适配器给出实际生效证据，不能仅凭入队或 WAL 接收成功确认删除。Qdrant 是后续候选适配，不是当前底座的强制依赖。

### 外部发布代次

knowledge-platform-v1 的 Worker 可用 DIOS_LIBRARY_READER 指向仅本用户可读的 JSON，配置 endpoint、token、scope、issuer、principal。仅为指定执行主体配置受限 check/search 凭据。外部服务使用 HTTPS，本机联验允许回环 HTTP。

search_scoped 沿用 E2AG、不可扩大的 Run 输入和返回前复核。library: 前缀标识已发布的外部资料。读取前核对主体、文件访问权、版本、代次及正文摘要，按原文位置核对返回片段。服务失联、撤权、代次发生变化或校验失败时拒绝交付，不回落至本地索引。普通本地来源继续使用原有索引流程。
