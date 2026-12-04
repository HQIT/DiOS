# No.N1 · 数字员工与工作项

同一数字员工可按工作类型绑定不同执行配置，保留稳定身份、职责、版本和任务历史。WorkItem 负责业务目标、员工绑定、成果关联和人工确认。模板、修订与工作项存放在独立 SQLite 中；DiOS 提供任务、成果和 E2AG 执行治理。

No.N1 定位为“企业的第 N+1 个部门”，提供客户无关的数字员工管理与协作能力。本包是 No.N1 的独立 Linux/WSL 管理包。提供受信任运维 CLI 和 No.N1 组织/员工管理 Web API；真实企业 SSO 与细粒度业务角色沿 #36 后续联验。

## 安装

在仓库根目录、独立 Python 3.12 环境中执行：

```bash
pip wheel --no-deps sdk/python applications/workforce-registry -w workspace/workforce-dist
pip install workspace/workforce-dist/dios_sdk-0.1.22-py3-none-any.whl workspace/workforce-dist/dios_workforce_registry-0.7.1-py3-none-any.whl
dios-workforce --help
dios-workitem --help
```

运行前由 DiOS 管理员预置每名员工独占的主体、凭据和 E2AG 策略。专用主体由员工生命周期管理，须与目录桥接包的受管人员集合分开；一个主体只有一个生命周期写入方。员工凭据需拥有相应 profile 的 `run.submit` 和 `run.read` 权限。知识/能力引用属于业务配置，执行授权仍由 DiOS 决定。

## 从模板到任务

以下路径为部署示例；`PROFILE_DIGEST` 使用 `dios task profiles` 返回的真实指纹。API 需提供 `profile-precondition >=1,<2` 和 `e2ag-work >=1,<2`。

`template.json`：

```json
{
  "name": "技术助手", "role": "研发支持", "responsibilities": "提供带出处的分析",
  "owner": "团队负责人", "audience": "团队成员",
  "capability_refs": ["review"], "knowledge_refs": [],
  "bindings": {
    "review": {"profile_id": "review", "profile_digest": "PROFILE_DIGEST", "requires": {"e2ag-work": ">=1,<2"}}
  }
}
```

`employee.json` 的 identity 使用该员工凭据请求 `/api/os/runtime/identity` 返回的五个字段：

```json
{
  "identity": {"issuer": "example:issuer", "scope": "default", "id": "employee-001", "subject": "employee:001", "actor": "service:001"},
  "overrides": {"name": "团队技术助手"}
}
```

`config.json` 和 token 文件由当前用户拥有，权限设为 `0600`。`admin.command` 使用已部署 DiOS Python 环境的绝对路径，须能导入 `app.runtime.cli`，并指向对应实例的数据库及身份目录。管理员配置只授予运维人员。

```json
{
  "employees": {"employee-001": {"base_url": "http://127.0.0.1:8000", "token_file": "/srv/workforce/secrets/employee-001.token"}},
  "admin": {
    "command": ["/srv/dios/backend/.venv/bin/python", "-m", "app.runtime.cli", "--database-url", "sqlite+aiosqlite:////srv/dios/state/runtime.sqlite"],
    "catalog": "/srv/dios/secrets/principals.json"
  }
}
```

```bash
dios-workforce --state-dir /srv/workforce/state template --template assistant --template-version 1 --file template.json
dios-workforce --state-dir /srv/workforce/state draft --employee employee-001 --template assistant --template-version 1 --file employee.json --expected-version 0
dios-workforce --state-dir /srv/workforce/state publish --employee employee-001 --config config.json --expected-version 1
dios-workforce --state-dir /srv/workforce/state submit --employee employee-001 --config config.json --work-type review --sample first-item --goal '分析边界条件' --key request-001
dios-workforce --state-dir /srv/workforce/state show --employee employee-001
dios-workforce --state-dir /srv/workforce/state disable --employee employee-001 --config config.json --expected-version 2
```

提交返回 DiOS Run ID，可由 Console 或 SDK 继续观察。`--sample` 必须是对应执行配置已登记的输入；动态业务输入按后续 WorkItem 扩展接入。

## 工作项与人工确认

0.2.0 提供 `dios-workitem`，与员工注册表共用受保护的上层状态目录。复核人与员工采用不同的主体，`config.json` 增加：

```json
{
  "reviewers": {
    "reviewer-001": {"base_url": "http://127.0.0.1:8000", "token_file": "/srv/workforce/secrets/reviewer-001.token"}
  }
}
```

创建时通过该凭据确定复核人身份；员工绑定固定当前发布修订。以下示例假设员工仍为 active，工作项从未创建；实际调用使用上一条返回的 `version`。

```bash
dios-workitem --state-dir /srv/workforce/state create --id work-001 --title '边界分析' --work-type review --sample first-item --goal '检查输入边界' --reviewer reviewer-001 --config config.json
dios-workitem --state-dir /srv/workforce/state bind --id work-001 --employee employee-001 --expected-version 1
dios-workitem --state-dir /srv/workforce/state dispatch --id work-001 --config config.json --expected-version 2
dios-workitem --state-dir /srv/workforce/state show --id work-001
```

派发返回的 `run_id` 由 DiOS Worker 执行。管理员通过现有 `identity-update` 为复核主体配置该 Run 的 `run.read`、`artifact.read` 对象权限；WorkItem 不自动授予权限。`objects` 更新应保留该主体原有授权映射，且使用当前身份 revision。受保护变更文件中的对应条目为：

```json
{"objects": {"ACTUAL_RUN_ID": ["run.read", "artifact.read"]}}
```

配置授权后观察结果：

```bash
dios-workitem --state-dir /srv/workforce/state observe --id work-001 --reviewer reviewer-001 --config config.json --expected-version 3
```

运行尚未结束时仍为 `running`；成功且全部成果通过当前权限及 SHA-256/长度校验后，进入 `awaiting_confirmation`。输出包含 Run 与成果 ID、摘要和大小；复核人通过 Console 或 SDK 下载查看原成果后再明确决策：

```bash
dios-workitem --state-dir /srv/workforce/state confirm --id work-001 --reviewer reviewer-001 --config config.json --decision accept --note '已核对分析内容和来源' --expected-version 4
dios-workitem --state-dir /srv/workforce/state show --id work-001
```

`accept` 进入 `confirmed`，`reject` 进入 `needs_revision`。确认再次读取真实成果并核验权限；撤权或成果变化会拒绝确认。相同决策重放只返回原回执，冲突决策拒绝。Run 成功、人工退回与业务通过分别记录。

派发应答丢失时，使用原工作项和原版本重试 `dispatch`，接续固定的员工提交键；查询超时保持原状态。失败 Run 进入 `execution_failed`，完整历史保留。每个工作项可顺序关联多个返工轮次，每轮对应一个 Run。人工接管、审批关联与补偿见下节。此 CLI 由受信任人员操作，复核归属使用真实 API 主体；企业 SSO 和多人入口另行联验。

## 退回返工与多 Run 历史

0.3.0 支持从 `needs_revision` 创建下一轮。复核人需要继续拥有上一轮成果的读取权限；员工必须处于 active，当前发布版本通过身份、E2AG 和兼容检查。新轮沿用工作类型和登记输入，显式填写新的执行目标。

若首轮在版本 4 被人工退回，退回回执版本为 5：

```bash
dios-workitem --state-dir /srv/workforce/state rework --id work-001 --reviewer reviewer-001 --config config.json --goal '依据退回意见补充空输入和异常分支分析' --key rework-001 --expected-version 5
dios-workitem --state-dir /srv/workforce/state dispatch --id work-001 --config config.json --expected-version 6
dios-workitem --state-dir /srv/workforce/state show --id work-001
```

`rework` 固定员工当前发布修订，原轮次的目标、员工版本、Run、成果和决策被完整归档。新轮获得新的提交键、Run 和 E2AG 工作授权；管理员为新 Run 单独配置复核读取权限后，再执行 `observe`、`confirm`。旧 Run 的分享不会自动扩展到新 Run。

同一个返工请求的 `--key`、`--goal` 和 `--expected-version` 保持不变。重放返回原创建回执，使用 `show` 获取当前版本；同键不同内容被拒绝。派发回执未知时重试原轮，确认退回后才显式新建轮次。旧轮的延迟确认因版本不符被拒绝。

`show` 返回按顺序排列的 `rounds`，包括已归档轮次和当前轮次，保留每轮的 Run、证据及人工决策。所有轮次归属同一个 WorkItem；不新建聊天或自动发送消息。

升级前结束本地管理命令，备份整个状态目录。首次打开 WorkItem 时原子升级本地数据库，旧工作项映射为第 1 轮，未确认提交保持原键。0.6.0 使用 schema 5，阻止 0.1–0.5 旧包写入；新包不降低 schema。尚无新写入时可恢复完整升级前备份回退；已有新轮次或父子关系时保留新库和所有 Run 关联，优先前向修复。

## 多岗位拆分与父级汇总复核

0.4.0 支持一层父子工作项。预先发布两个不同岗位的员工，并在 config.json 中配置岗位复核人 `leaf-reviewer` 和父级复核人 `parent-reviewer` 的凭据。先使用既有 `create`、`bind` 命令建立两个尚未派发的子项 `analysis-001`、`verify-001`，分别绑定两个员工；然后创建父项并固定拆分清单：

```bash
dios-workitem --state-dir /srv/workforce/state create-group --id group-001 --title '综合分析' --goal '综合两个岗位的分析与验证结果' --reviewer parent-reviewer --config config.json
dios-workitem --state-dir /srv/workforce/state split --id group-001 --children analysis-001 verify-001 --reviewer parent-reviewer --config config.json --expected-version 1
dios-workitem --state-dir /srv/workforce/state dispatch --id analysis-001 --config config.json --expected-version 2
dios-workitem --state-dir /srv/workforce/state dispatch --id verify-001 --config config.json --expected-version 2
dios-workitem --state-dir /srv/workforce/state show --id group-001
```

拆分要求 2–16 个已绑定不同员工、首轮尚未派发的子项。一次事务固定有序子项集合；同参数重放不重复关联，不同集合冲突。子项不能加入多个父项，也不能在拆分后直接改派。父项只管理业务协作；子项各自通过现有 Run、租约、预算和 E2AG 执行。实际并发仍由 Worker 与资源配额决定。

子项分别 `observe`、`confirm`。被退回的子项可沿既有 `rework` 新建轮次，保留原身份及全部历史；未确认、失败或待返工的子项都会阻止汇总。

管理员为父级复核人单独授予每个当前子项 Run 的 `run.read` 和 `artifact.read`，父子关系不授予读取权。全部子项确认后：

```bash
dios-workitem --state-dir /srv/workforce/state collect --id group-001 --reviewer parent-reviewer --config config.json --expected-version 2
dios-workitem --state-dir /srv/workforce/state review-group --id group-001 --reviewer parent-reviewer --config config.json --decision accept --note '两个岗位的结果满足整体目标' --expected-version 3
dios-workitem --state-dir /srv/workforce/state show --id group-001
```

汇总提供按清单排列的成果与决策，包含子项轮次、员工修订、Run 和校验信息。父级确认重新读取全部成果并检验权限与完整性，缺项或撤权时保留未确认状态。通过进入 `group_confirmed`；退回进入 `group_needs_revision`，原子项和历史保持。父级退回后的重新规划留待接管/改派流程，不自动重开已经确认的子项。当前支持一层拆分，递归拆分单独安排。

## 人工接管与运行时审批关联

0.5.0 提供人工接管、取消对账、交回员工和审批关联查询。接管由工作项原复核人发起，保留已认证身份、原因与稳定请求键。应用控制器使用该员工原有的专用凭据请求取消，DiOS 校验其 `run.cancel` 权限；复核人须能读取关联 Run。原 Run 尚未结束时保持 `takeover_pending`，确认终态后进入 `human_owned`，期间禁止派发和业务确认。

```bash
dios-workitem --state-dir /srv/workforce/state takeover --id review-001 --reviewer reviewer --config config.json --reason '人工检查待处理异常' --key takeover-001 --expected-version 3
dios-workitem --state-dir /srv/workforce/state reconcile-takeover --id review-001 --reviewer reviewer --config config.json --expected-version 4
```

应答未知时重放相同接管参数，或使用当前工作项版本对账。读取超时不表示原执行结束；取消请求已送达但 Worker 尚未确认时继续等待。具体版本以命令返回或 `show` 为准。未确认派发的 `dispatching` 工作项先沿原幂等键取得 Run 回执，再接管。

人工排查后，使用 `handback` 记录处理意见和新目标，开启新的执行轮次。它保留员工及原历史，验证员工当前发布与身份，后续 `dispatch` 重新经过 E2AG。人工处理意见不会直接成为业务验收结果。

```bash
dios-workitem --state-dir /srv/workforce/state handback --id review-001 --reviewer reviewer --config config.json --goal '按确认的目标继续执行' --note '异常原因已确认，继续处理' --key handback-001 --expected-version 5
dios-workitem --state-dir /srv/workforce/state dispatch --id review-001 --config config.json --expected-version 6
```

审批通过已有 DiOS Console/API 处理。`sync-approvals` 读取当前或指定历史轮次的工具调用，关联 WorkItem、轮次、Run、Attempt、Session、调用 ID、参数摘要、审批人、决定、有效期与失败原因。复核凭据须单独具有 `tool.read`；业务接管或父子关系均不授予此权限。

```bash
dios-workitem --state-dir /srv/workforce/state sync-approvals --id review-001 --reviewer reviewer --config config.json --expected-version 7
dios-workitem --state-dir /srv/workforce/state sync-approvals --id review-001 --reviewer reviewer --config config.json --round 1 --invocation INVOCATION_ID --expected-version 7
dios-workitem --state-dir /srv/workforce/state show --id review-001
```

列表最多返回现有 API 的 50 条最近调用，`partial=true` 表示范围不完整；已知旧调用可用 `--invocation` 精确刷新，历史记录不因未出现在本次列表而删除。每条记录显示实际观察时间，读取失败将本轮观察标记为 `unavailable`。旧版本响应拒绝覆盖新版本；重复响应不重复生成状态事件。缓存中的 `approved` 是历史观察，执行时仍由 E2AG 重检审批有效性与当前权限。

当前人工接管用于停止执行、排查并交回原员工。补偿使用下节的独立工作项。操作入口为受信任运维 CLI，外部业务消息默认不发送。

## 补偿与独立业务关闭

补偿由上层指定目标、登记输入和执行员工，使用独立 WorkItem、Run、E2AG 工作授权和人工复核。原成果、失败和审批记录持续保留。先按既有命令创建 `undo-001` 并绑定具备补偿能力的员工；补偿输入必须指向原副作用的准确资源标识。

```bash
dios-workitem --state-dir /srv/workforce/state plan-compensation --id work-001 --compensation undo-001 --reviewer reviewer-001 --config config.json --reason '释放原任务登记的资源' --key compensation-001 --expected-version 5
dios-workitem --state-dir /srv/workforce/state dispatch --id undo-001 --config config.json --expected-version 2
```

原工作项进入 `compensation_pending`，保留原 Run 和轮次。规划要求原 Run 已结束；失败或取消的 Run 还要求复核人具有 `tool.read` 并取得完整调用列表。未知副作用、观察失败或列表不完整时保持等待，先通过底座完成对账。成功 Run 沿用 DiOS 接收结果前的工具结清检查。每个原轮次只绑定一个补偿工作项，绑定后不能换员工或加入父级拆分。

补偿按普通工作项进行 `sync-approvals`、`observe`、`confirm`。工具执行需要的审批通过 DiOS 处理；业务规划不代替工具授权。补偿失败时保留等待状态，可按既有人工接管、交回或退回返工继续处理同一补偿工作项。成功和人工确认后，原复核人还需拥有补偿 Run 的成果读取权限，才能关闭原项：

```bash
dios-workitem --state-dir /srv/workforce/state confirm-compensation --id work-001 --reviewer reviewer-001 --config config.json --note '已核对释放结果与原资源关联' --expected-version 6
dios-workitem --state-dir /srv/workforce/state show --id work-001
```

最终状态 `compensated` 表示补偿经过业务复核；原目标的完成情况、原人工决策保持在历史中。版本使用实际返回值。重复请求不重复派发或执行补偿；冲突参数拒绝。父级汇总继续等待符合原目标的子项，不将补偿关闭算作子项成功。已最终复核的父项不允许通过子项补偿悄然改变汇总结论。

## 发布与恢复规则

模板版本和员工修订不可修改；修改模板需新版本，修改员工产生新草稿。发布校验真实身份、可见执行配置、授权动作、E2AG 和所需接口版本。失败保留当前已发布版本。多个工作类型可分别绑定不同 profile。

每次提交固定发布修订、profile 指纹与幂等键。应答丢失后使用相同 `--key`、输入和目标重试；同键不同内容拒绝。底层执行配置变更返回 `PROFILE_VERSION_CONFLICT`，原请求保留为 pending，可通过 DiOS 历史对账；重新发布后，新业务请求使用新键。

停用先持久化 `disabling`，阻止新任务，再通过 DiOS `identity-update` 禁用专用主体、撤销旧授权。应答丢失可使用原 `--expected-version` 重试；完成后状态为 `disabled`。停用保留历史，不保证已经产生的外部副作用可撤销。重启应用会接续本地记录。重新启用需管理员显式恢复主体并再次发布；旧 Work/Grant 保持撤销。

CLI 进程持有独占锁，授权更新子进程继承同一锁。部署升级先结束当前命令，再切换包；保留状态目录。当前包不提供并发共享 Registry 对象的 Web 服务接口。

## 验证

安装 wheel 后，在已安装后端测试依赖的环境执行：

```bash
python scripts/qualify_workforce_registry.py --output workspace/workforce-qualification
```

测试使用真实 API、中间件、E2AG 存储/校验和管理员子进程；Worker 使用确定性测试适配器。覆盖模板/发布、身份隔离、结果关联、重启、应答丢失、停用撤权、人工接管、取消对账、交回授权、审批关联与失效、补偿与副作用未知门禁、版本拒绝。真实企业目录/SSO、物理 Runtime 替换和跨 Harness 在线切换沿原验收继续。

原生联合场景使用现有 Docker 镜像，以隔离的 JSONL 和 ACP 进程执行本地登记/释放样例，验证重试、独立审批及人工关闭：

```bash
python scripts/qualify_workforce_registry.py --output workspace/workforce-joint --native-image YOUR_EXISTING_DIOS_IMAGE
```

样例不调用外部模型、不发送业务消息；真实 Harness 接入沿用已有专项证据。

[员工分层与验收](../../docs/design/workforce-registry-37.md) · [WorkItem 状态与验收](../../docs/design/workitem-40.md)


## No.N1 组织与员工管理 Web 入口

0.7.1 提供真实部门树、真人成员、员工建档、试运行、启用、工作与停用历史。组织与员工数据存入独立上层 SQLite；真实任务、会话、成果和撤权由 DiOS 提供。[设计与标准依据](../../docs/design/non1-management-36-37.md)

安装 Web 可选依赖后启动独立服务：

```bash
pip install './applications/workforce-registry[web]'
non1-server --config /srv/non1/non1.json --port 13593
```

配置须属主独占读取，示例结构如下；accounts 使用前述员工连接配置，templates 使用前述模板完整定义，admin 使用前述管理员配置。每个账号只分配一个员工，凭据至少 32 字符且由管理端预置。

```json
{
  "organization": "企业数字服务部门",
  "state_dir": "/srv/non1/state",
  "allowed_origins": ["https://non1.example.com"],
  "operators": [{"id": "platform-admin", "role": "admin", "token_file": "/srv/non1/secrets/operator.token"}],
  "accounts": {},
  "templates": {},
  "admin": {}
}
```

操作者角色为 admin 或 reader，均以当前单组织为数据范围；reader 无写入权。配置中的 accounts、templates、admin 填写完整后方可执行员工闭环。部署代理将 `/api/v1` 原样转发至独立 No.N1 服务；管理服务只绑定回环地址。前端入口为 `/organization` 和 `/employees`。远程部署由同源 HTTPS 代理提供入口。

首轮本地运行可使用隔离验证环境：

```bash
PYTHONPATH=backend:sdk/python/src:applications/workforce-registry/src \
  backend/.venv/bin/python scripts/run_non1_development.py \
  --state-dir "$PWD/workspace/non1-development" \
  --image dios-backend:tool-deadline-20261128
```

镜像须已在本机，脚本不拉取或构建镜像。No.N1 API 使用 13593、隔离 DiOS API 使用 13594；一个真实 Docker Worker 处理登记的合成输入，无外部模型调用。管理员凭据文件位置由脚本输出，内容不输出。首次生成 6 个专属验证身份，有效期 7 天；再次运行沿用原配置和历史，不自动重置或延期凭据。现有业务实例不参与此验证。

在页面依次创建部门、添加真人负责人、指定部门负责人、从模板创建员工，完成试运行后启用，再提交一项工作。停用将撤销执行身份，历史仍可查看，已保存观测显示时间。部门停用前应迁移成员并停用所关联的有效员工；成员停用前应交接其负责人引用。


No.N1 前端可独立构建部署，规范页面为 `/`、`/work`、`/employees`、`/organization`，规范 API 为 `/api/v1`。原 `/api/non1` 保留兼容。总览与工作列表读取注册表中的真实执行记录，显示观测时间，不增加模型调用。[地址契约](../../docs/design/non1-uri-contract.md) · [前端部署](../../frontend/README.md#non1-独立入口)。
