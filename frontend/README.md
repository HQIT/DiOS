# DiOS Console 与 No.N1 工作台

基于 React + TypeScript + Vite，共用前端工程，按入口区分产品：

- **No.N1**：企业的第 N+1 个部门。工作台入口为 `#workbench/employee/overview`，当前使用内存中的合成数据展示员工协作流程。
- **DiOS Console**：通用能力底座的运维界面，入口为 `#console/topology`。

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
