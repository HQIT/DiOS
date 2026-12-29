# 应用后端与 Service 绑定

待评审 · Service 接入 · 基线 1c940e77 · 2026-12-23
依据 [ADR 0007](../adr/0007-workload-authorization-and-e2ag-enforcement.md) 和 [ADR 0011](../adr/0011-capability-only-platform-boundary.md)。

## 从空绑定开始

1. 部署者在 DiOS 登记 `mode=service` 的 Agent，选定服务配置名（例如 `front`）。使用独立于 Task 的配置名。应用后端只需获准的 DiOS 地址、接入范围与专用 Secret，不能指定 Agent ID、镜像或容器地址。
2. 按[主体目录](runtime-principals-33-38.md)建立独立应用主体。使用与 `DIOS_RUNTIME_SCOPE` 一致的 scope，初始 `profiles`、`objects` 均为空。用现有 Secret 渠道把随机令牌交给应用后端，目录只存摘要和有效窗口。管理令牌单独保管。不要把令牌写入 Agent 环境、页面、URL、日志或配置提案。
3. 设置 `DIOS_RUNTIME_POLICY_FILE`，按[工作策略](work-authorization-33-34.md)填写版本 1 的 `policy_id`、`subject`、`actor`、`identity_catalog` 绝对路径及 `profiles`。在 `profiles.front` 只设置 `profile_digest` 和 `permissions`。部署方固定服务版本摘要，切换配置时更新。四层 `caller`、`service`、`workload`、`resource` 各自的列表都要包含同一条完整权限，`service` 层只能有一个接入目标。

|权限字段|部署侧取值|
|---|---|
|action|service.connect|
|resource_kind|agent_service|
|resource_id|登记的 Agent ID|
|resource_version|与当前 profile_digest 一致的 64 位小写十六进制摘要|
|constraint_revision|当前 policy_id|

4. 在应用主体的 `profiles.front` 设置 `actions: []`，`permissions` 列表放入上表同一条权限。先用 `identity-policy` 读取当前修订和配置，再用受信 CLI 更新。变更文件里的 `profiles` 会替换整个映射，保留其他获准绑定。配置目录和变更文件只允许管理进程访问。

```sh
python -m app.runtime.cli --scope "$DIOS_RUNTIME_SCOPE" identity-policy \
  --catalog "$CATALOG" --principal "$APP"
python -m app.runtime.cli --scope "$DIOS_RUNTIME_SCOPE" identity-update \
  --catalog "$CATALOG" --principal "$APP" --revision "$REVISION" --file "$PATCH"
```

从 backend 目录运行，按现有运行环境设置 `DIOS_RUNTIME_DATABASE_URL` 并完成运行库初始化。本功能无数据库迁移。

## 专用主体与多个服务

一个应用主体可同时绑定多个服务，例如 `front` 和 `other`。分别配置各自的目标和完整权限，移除 `other` 不影响 `front`。主体下每份配置的 `actions` 必须为空，所有权限仅限 `service.connect` 和 `agent_service` 的组合。不得授予对象分享、主体管理或对象发布权限。任一处混用都会使该主体的全部 Service 接入被拒绝。

Service 拒绝混用不会撤销原有 Task 权限。部署者不得给已交付的应用 Secret 追加 Task 权限。发现混用时先停用主体或撤销旧令牌，把其他权限迁至独立主体，换发应用专用令牌后再恢复。核对旧令牌在两个入口均失效。

## 调用和拒绝

服务端按部署地址确定服务配置名，每次准入调用 `await authorize_application(db, token, "front")`。入口位于 [service_app_binding.py](../../backend/app/services/service_app_binding.py)。先核对当前独立主体和权限，再从业务库检查目标存在且仍为 Service。只将主体来源、范围、应用标识、修订及服务目标与版本交给后续委托检查。应用身份不能推导用户、提交 Task 或授权工具。调用方仍须验证用户委托与会话归属。

无效凭据返回 `AUTH_UNAUTHENTICATED`，无绑定、目标不唯一、权限不符或目标已删除时拒绝接入。配置不可读时拒绝，不回退管理身份或 OAuth。此处只提供服务层校验，不开放新 HTTP 路由，不改变现有 Chat 和 A2A 行为。

## 停用、轮换与恢复

移除应用的指定服务授权可单独停用该绑定。停用整个主体沿用[主体启停操作](principal-lifecycle-api-33.md)。轮换时用新摘要替换旧条目或禁用旧条目，仅追加新令牌会保留旧令牌的有效期。恢复时读取最新修订，核对目标后重新授权，保留已撤销凭据的失效状态。每次新请求重验，不复用旧结果。

文件读取与后续执行不构成同一事务。本检查不授予在途执行权，也不重放已有操作。部署方需要维护策略摘要和实际发布版本之间的对应关系。可在仓库根目录运行 `PYTHONPATH=backend:backend/tests:sdk/python/src python -m unittest -v test_service_app_binding` 验证准入与失效。

## 本人委托与单轮关联

服务层 `service_delegation.derive` 只供可信调用方使用。部署须保证一个 scope 唯一对应一个组织，并固定该应用的完整连接绑定、可信根公开记录、OPA 配置、各级签发者与回调服务身份。用实际生效的工作策略标识和配置摘要标识发布代次，换版必须改变绑定。无法确定时停用该入口。
本人绑定来自服务端认证，须与当前本地本人凭据一致，应用连接与本人凭据不得共用主体。委托由根派生，非根签发者须逐级留证，末端代理者为应用。各级须有对应服务版本的 runtime.execute 和 runtime.accept_result 权限。
受理前用服务端轮号派生限时关联。重试、出队、查询、停止和接管时带原受理记录 `accepted` 重验，回调还须传已独立认证的服务身份 `callback`。不得由前端、首帧或回调创建受理记录。
结果不含凭据，也不能单独授权派发。此处不提供 HTTP、受理存储或回调发送。验证使用 `DIOS_TEST_OPA=1` 和仓库原生 OPA 测试镜像。
