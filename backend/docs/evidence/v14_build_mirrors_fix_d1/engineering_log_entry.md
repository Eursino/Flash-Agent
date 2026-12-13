## [2026-12-13] v1.4.1 构建加速 D1：MINOR-N1 + INFO-N2/N3 清零（t_620c70ae）
### 动作：部署文档副本同步 / trusted-host 空值硬化 / 最终收尾
### 对象：backend_dev / fix/v14-build-mirrors（基线 72958b9）
### 内容：
- 实现提交 **5dff7c8**：`07_config_secrets.md` §7 标题改为“节选”并注明未列全配置；§7.1 插入与 `deploy/.env.example:19-33` 逐字一致的 7 个构建源覆盖入口；`09_troubleshooting.md` §5.2 补 `PIP_TRUSTED_HOST` / `FA_PIP_TRUSTED_HOST`；三个 Dockerfile 的 pip 行改为 `--trusted-host "${PIP_TRUSTED_HOST:-mirrors.aliyun.com}"`，覆盖绕过 compose 的显式空 build-arg。
- 验证：7/7 入口逐字一致；国内/国际/自建 HTTP 三场景 **9/9 exit 0**，显式空 build-arg 边界 **3/3 exit 0**（合计 **12/12**，dash + 判别型 stub pip）；compose 与 72958b9 逐字节相同，三 Dockerfile 除 pip 行外全部逻辑指令相同，六类构建源参数化与安全指令零回退。
- INFO-N1 注记：历史 `secret_scan_r1.py` 的 `pg_dsn_password` 正则漏计带冒号 userinfo，仅影响软命中分类；hard=0 不受影响，以审查员独立扫描 **4 soft / 0 hard** 为准。历史证据不改写；本卡新扫描器使用修正分类。
- 证据：`docs/evidence/v14_build_mirrors_fix_d1/`（复跑脚本、12 场景干跑、一致性 grep、凭据扫描、README）。未重做六源参数化/国内默认/可达性/安全闭环；未改业务/契约/测试；宿主机项目容器 0，完整构建仍由测试服务器运维执行。

## [2026-12-13] v1.4.1 构建加速 D2：MINOR-N1/N2 清零（t_ad2648d9）
### 动作：章首措辞对齐 / D1 凭据证据计数刷新
### 对象：backend_dev / fix/v14-build-mirrors（基线 8be3b5d）
### 内容：
- 实现提交 **96dbe4e**：`07_config_secrets.md:4` 章首改为“`.env.example` 节选（完整项见 `deploy/.env.example`）”，与 §7 标题及说明一致；全文无其他矛盾措辞。
- 证据：重跑 `secret_scan_d1.py` 并刷新 `secret_scan.txt` 计数；0 hard 结论不变。未改历史 R1 证据、业务/契约/测试/Dockerfile 逻辑；六源参数化、国内默认、7 入口与 trusted-host 硬化零回退。
