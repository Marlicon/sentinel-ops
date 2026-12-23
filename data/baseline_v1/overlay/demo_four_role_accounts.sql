-- 四角色演示账号 overlay —— 不属于 sentinelops_data_v1 基线（基线只有 2 个 OPS_ADMIN 可登录账号）。
-- 在 01/02/03 数据导入之后执行；重复执行幂等。密码为本地演示用 {noop}demo-only。
SET NAMES utf8mb4;
DELETE FROM user_role WHERE user_id BETWEEN 101 AND 104;
DELETE FROM customer_manager_assignment WHERE manager_id = 102;
DELETE FROM user_account WHERE id BETWEEN 101 AND 104;
INSERT INTO user_account (id, enterprise_id, username, display_name, password_hash, status, created_at) VALUES 
(101, NULL, 'demo_ops_admin', '演示平台运营', '{noop}demo-only', 'ACTIVE', '2026-12-18 12:00:00'),
(102, NULL, 'demo_manager', '演示客户经理', '{noop}demo-only', 'ACTIVE', '2026-12-18 12:00:00'),
(103, 1, 'demo_enterprise_admin', '演示企业管理员', '{noop}demo-only', 'ACTIVE', '2026-12-18 12:00:00'),
(104, NULL, 'demo_service_agent', '演示客服', '{noop}demo-only', 'ACTIVE', '2026-12-18 12:00:00');
INSERT INTO user_role (user_id, role_code) VALUES (101, 'OPS_ADMIN'), (102, 'CUSTOMER_MANAGER'), (103, 'ENTERPRISE_ADMIN'), (104, 'SERVICE_AGENT');
INSERT INTO customer_manager_assignment (enterprise_id, manager_id, assigned_at) VALUES (1, 102, '2026-12-18 12:00:00'), (2, 102, '2026-12-18 12:00:00'), (3, 102, '2026-12-18 12:00:00'), (4, 102, '2026-12-18 12:00:00'), (5, 102, '2026-12-18 12:00:00'), (6, 102, '2026-12-18 12:00:00'), (7, 102, '2026-12-18 12:00:00'), (8, 102, '2026-12-18 12:00:00'), (9, 102, '2026-12-18 12:00:00'), (10, 102, '2026-12-18 12:00:00'), (11, 102, '2026-12-18 12:00:00'), (12, 102, '2026-12-18 12:00:00');
