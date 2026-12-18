# 受限文件发布与 S3 资料存储

`POST /api/os/runtime/objects/files` 和 Python SDK `TaskClient.publish_file` 复用现有对象、版本、幂等与访问控制，文件上限 1 MiB。业务资料、归档和知识库模型归上层应用。

## 发布授权

身份目录中的主体默认无发布权限。需要上传的执行账户显式配置：

```json
{"object_publication":{"max_bytes":1048576}}
```

调用方不能指定授权人或扩大共享范围。版本发布与上传者自身的精确版本 read/download 授权在同一事务写入；幂等键按主体隔离。新版本要求创建者身份一致、原版本可读且生命周期有效。凭据与发布资格在存储完成后、登记版本前复查，原版本 ACL 在提交事务内复查。撤销导致发布失败；已写入但未登记的字节可能成为待清理对象，不自动开放。

原有 operator 接口行为保留。既有对象 ACL、生命周期与 E2AG 决策继续用于读取；上层业务权限由 No.N+1 检查。发布资格本身不表示一次业务审批已完成。

## S3 配置

安装 `pip install -r backend/requirements-s3.txt`，设置 `DIOS_FILE_STORAGE_CONFIG` 指向配置文件：

```json
{"endpoint_url":"http://127.0.0.1:13596","region":"us-east-1","bucket":"runtime-files","prefix":"files","addressing_style":"path"}
```

凭据沿用 boto3 标准凭据链，例如 `AWS_SHARED_CREDENTIALS_FILE`；配置文件不携带密钥，凭据不进入浏览器。存储桶由部署方创建，账户仅授予目标桶/前缀读写。生产网络配置 TLS。参数和认证依据 [boto3 配置](https://docs.aws.amazon.com/boto3/latest/guide/configuration.html)。

配置启用后，新资料对象使用 S3，既有本地资料继续由原 Provider 读取。Worker 工作目录和运行产物仍使用既有本地 Provider；本项不迁移这些存储。S3 配置参与存储身份计算，已有数据使用期间应保持配置稳定，变更存储位置须单独迁移。S3 字节需与数据库分别备份，现有本地快照不会包含远端桶。

对象使用 SHA-256 键和摘要校验，写入后读回验证；读取沿用逐块授权与完整性检查。存储失败明确返回 OBJECT_STORAGE_UNAVAILABLE，不静默切换存储。部署前须在目标服务验证 SigV4 Put/Head/Get。当前不依赖 multipart、原生版本、列表分页或生命周期策略。

## 混合存储的备份和回收

SQLite 快照保留资料版本、授权、存储标识和摘要。清单 `inventory.external` 按作用域列出 `file-storage` 依赖。本地回收只处理本地字节，即使远端文件摘要相同也分别管理。未知存储标识会阻止备份和回收。

恢复时先还原外部对象和相同的存储配置，再用原引用读取并校验资料。快照校验只覆盖数据库与本地文件，解除恢复暂停前还需确认远端对象可读。存储标识不符时拒绝读取。

## 变更点验证

`PYTHONPATH=.:tests .venv/bin/python -m unittest test_file_publication test_s3_files`（backend 目录）。真实 S3 测试由 `DIOS_TEST_S3_CONFIG` 指定隔离测试桶配置。覆盖未授权、同主体重试、跨主体隔离、大小限制、凭据撤销与 ACL 撤销竞争；S3 内容、损坏和拒绝访问。
