# DiOS Console 与 No.N1 工作台

基于 React + TypeScript + Vite，共用前端工程，按入口区分产品：

- **No.N1**：企业的第 N+1 个部门。工作台入口为 `#workbench/employee/overview`，当前使用内存中的合成数据展示员工协作流程。
- **DiOS Console**：通用能力底座的运维界面，入口为 `#console/topology`。

真实管理入口：`#workforce/organization` 管理部门/真人成员，`#workforce/employees` 创建数字员工、试运行、启用、工作与停用。API 由独立 `non1-server` 提供；开发代理默认指向 `127.0.0.1:13593`，可通过 `NON1_API_URL` 配置。原工作台的“组织与成员”“数字员工”菜单进入真实管理页，其余仍为场景演示。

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
