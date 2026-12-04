# DiOS Console 与 No.N1 工作台

基于 React + TypeScript + Vite，共用前端工程，按入口区分产品：

- **No.N1**：企业的第 N+1 个部门。独立站点入口为 `/`，组织、员工及执行记录连接真实服务。
- **DiOS Console**：通用能力底座的运维界面，入口为 `#console/topology`。

真实管理入口：`/organization` 管理部门/真人成员，`/employees` 创建数字员工、试运行、启用、工作与停用。API 由独立 `non1-server` 提供；开发代理默认指向 `127.0.0.1:13593`，可通过 `NON1_API_URL` 配置。独立 No.N1 入口与路由契约见下文。

No.N1 管理员工、岗位与工作，DiOS 管理执行、资源和 E2AG 授权。底座 API、SDK、包名与命令保持兼容。

## 开发

```bash
npm install
npm run dev
```

开发模式下 `/api` 请求会自动代理到 `http://localhost:8000`（后端）。

## 构建

```bash
npm run build
```

产物位于 `dist/`，可通过 nginx 或 Docker 部署。


## No.N1 独立入口

`npm run dev:non1 -- --host 0.0.0.0 --port 13592 --strictPort` 在根路径提供 No.N1；`npm run build:non1` 输出独立 `dist-non1`。`NON1_API_URL` 指定独立 No.N1 服务，默认 `http://127.0.0.1:13593`。生产部署应反向代理 `/api/`，为已登记页面提供 SPA 深链接回退；见 `deploy/non1/nginx.conf`。

统一导航采用 `/`、`/work`、`/employees`、`/organization`。原 `/dios/#workbench/...` 和 `#workforce/...` 由别名表兼容。未接通部分显示“尚未开放”；总览及工作列表读取真实持久化记录，状态显示观测时间。旧合成工作台代码留作参考，不进入 No.N1 构建。

[URL/API 契约](../docs/design/non1-uri-contract.md)
