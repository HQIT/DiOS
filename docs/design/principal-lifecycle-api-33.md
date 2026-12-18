# 主体启停 API 与应用边界

DiOS #33 提供通用主体启停契约；No.N1 #12 管理员工生命周期，使用 SDK 调用该契约。岗位、岗位模板、员工档案与企业流程留在 No.N1。E2AG 的 Work、Grant、委派和执行处校验继续由 DiOS 实现。

```mermaid
sequenceDiagram
    actor Admin as 企业管理员
    participant N as No.N1 员工管理
    participant S as DiOS SDK
    participant D as DiOS 主体 API
    participant E as E2AG
    Admin->>N: 停用员工
    N->>N: 检查部门与账号范围，持久化停用意图
    N->>S: 相同主体、版本与幂等键
    S->>D: PUT /principals/{id}/enabled
    D->>D: 验证管理主体、目标授权、发行方与版本
    D->>E: 复用主体更新，撤销 Work / Grant / 委派
    D-->>N: 持久回执
    N-->>Admin: 已停用，保留历史
```

## 契约

前缀 `/api/os/runtime`，Runtime contract `1`，新增接口能力 `principal-lifecycle: 1.0`；Python SDK `0.1.23`。

| 接口 | 输入与结果 |
| --- | --- |
| `GET /principals/{id}` | 返回 issuer、scope、principal_id、revision、enabled、profiles，不返回令牌及凭据配置 |
| `PUT /principals/{id}/enabled` | 严格接收 enabled、expected_revision、expected_scope、expected_issuer、idempotency_key；只更改启用状态 |
| `TaskClient.principal_policy(id)` | 读取管理投影 |
| `TaskClient.set_principal_enabled(...)` | 先检查接口能力，执行版本化启停；运输失败保留原幂等键及结果未知标记 |

管理身份使用独立 Bearer 凭据及明确目标授权。可信部署配置在该主体条目中增加：

```json
{"principal_management":{"employee-001":["principal.read","principal.set_enabled"]}}
```

仅允许同作用域中已存在的目标；禁止管理自身与通配目标。普通员工和启动操作员令牌没有该接口管理权限。管理主体可配置空 profiles/objects，独立管理令牌仅存于 No.N1 服务端私有文件。当前管理策略绑定现有 FilePrincipals Provider；主体认证继续使用其既有可信来源逻辑。

请求必须指定期望发行方与作用域，防止配置误接实例。管理授权在请求入口和写事务内重新校验；撤权、过期、来源变化时拒绝后续写入。参数越界为 422，权限拒绝为 401/403，版本或幂等冲突为 409。

## 撤权、幂等与恢复

启停复用 `principal_updates.update`：主体版本增加，原 Work、Grant 与委派撤销；旧执行绑定无法通过执行、工具和结果接受边界。启用保留已有权限、令牌及期限，不恢复旧任务授权。No.N1 在启用后重新检查能力并要求新试运行，满足门禁后才发布员工。

新增独立组件表 `runtime_principal_admin_receipts` 保存 scope、管理主体、幂等键、请求摘要、请求、结果和时间，纳入既有 Runtime 备份。相同键和请求返回同一回执；参数改变或目标已被后续更新则冲突。管理 API 不创建虚构 Run。

沿用现有主体目录发布与数据库事务排序：先发布新主体版本，随后提交撤权与回执。中途失败时旧绑定立即失效；原请求重试补齐数据库撤权及回执。No.N1 先保留 disabling/enabling 意图，响应丢失和服务重启后沿原版本及幂等键重试；失败不显示为已完成。

启停 PUT 返回 503 时，主体目录可能已生效，回执仍待确认。SDK 保留 ApiError 及其状态码，并标记 `ambiguous=True` 和原 `idempotency_key`。调用方保留原请求、版本和幂等键重试，收到 409 时重新读取主体状态。身份查询成功不代表回执已提交。

部署先执行现有 `app.runtime.cli ... migrate`，再启动新 API。上层仅配置 API 地址与管理凭据，不持有 DiOS 身份目录或数据库路径。目录同步涉及权限映射的既有 CLI 另按原计划维护，不通过此 enabled-only 接口扩展。

## 依据与验证

接口遵循 [RFC 9110 的 PUT 幂等语义](https://www.rfc-editor.org/rfc/rfc9110.html#section-9.2.2)与[RFC 6750 Bearer Authorization](https://www.rfc-editor.org/rfc/rfc6750.html#section-2.1)。`expected_revision` 与幂等回执是 DiOS 明确定义的应用契约；它们延续既有 Runtime 版本检查，不宣称实现 HTTP If-Match。

`test_principal_lifecycle_api` 覆盖管理权限与安全投影、参数约束、实例错配、事务边界撤权、回执重放/重启、后续版本冲突和发布后事务失败恢复。既有 `test_principal_updates` 验证撤权排序、并发管理写入与委派。SDK HTTP 用例验证能力协商及结果未知的幂等键；No.N1 联合用例验证真实 TCP 响应丢失、应用重启与原请求接续。五进程及模型质量证据沿用既有独立资格，不在此重复运行。
