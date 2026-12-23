# 四角色演示账号 overlay（不计入 sentinelops_data_v1 基线）

在数据包导入之后执行 [demo_four_role_accounts.sql](demo_four_role_accounts.sql)。

| 用户名 | 口令（本地演示） | 角色 | 说明 |
| --- | --- | --- | --- |
| demo_ops_admin | demo-only | OPS_ADMIN | 平台运营 |
| demo_manager | demo-only | CUSTOMER_MANAGER | 演示客户经理；追加负责企业 1–12 |
| demo_enterprise_admin | demo-only | ENTERPRISE_ADMIN | 演示企业管理员；企业 1 |
| demo_service_agent | demo-only | SERVICE_AGENT | 演示客服 |

基线 2 个可登录运营账号仍是 `ops_admin` / `ops_admin_2`（口令 demo-only，角色 OPS_ADMIN）。
基线其余 14 个 user_account 行是业务参照用户（manager_01..06、service_01..06、enterprise_admin_01/02），没有 user_role，不参与登录。
