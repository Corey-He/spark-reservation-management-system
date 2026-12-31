# Spark Reservation Management System

面向多用户共享单台/多核统一内存 GPU 服务器（示例配置：`spark-node`，Ubuntu 24.04 ARM64 / 20 核 / 121GiB 统一内存 / 1× NVIDIA GB10 / 3.7T ext4）的**本地 Web 预约 + 动态 cgroup v2 资源管控 + GPU 独占隔离 + Slurm / slurmdbd / MariaDB 混合调度系统**。

---

## 核心特性与资源配额

| 角色 / 状态 | CPU 限制 | 运行内存 / Swap 限制 | GPU 权限 | Slurm 提交权限 | 登录 / 时长限制 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **当前有效预约人员**（同一时段最多 1 人） | **16 核 CPU** (`1600%`) | **100 GB 内存**（软限 95 GB）/ **4 GB Swap** | **独占全部 `/dev/nvidia*`** | 允许 `sbatch`/`srun`/`salloc`（自动对齐剩余预约时长） | 可脱机提交后台任务，也可直接交互用 GPU；GPU 连续空闲 **5 小时提醒 / 6 小时自动释放** |
| **管理员（未预约时）**（在配置中指定初始管理员，可动态增删） | **2 核 CPU** (`200%`) | **4 GB 内存**（软限 3600 MB）/ **1 GB Swap** | 无计算权限（保留 `seat0` 本地桌面显示） | 仅允许 `sinfo`/`squeue`/`sacct` 查看 | 不受 48 小时预约上限与 6 小时未预约自动退出限制 |
| **普通用户（未预约时）** | **1 核 CPU** (`100%`) | **1 GB 内存**（软限 900 MB）/ **512 MB Swap** | **无 GPU 权限** | 仅允许查看；提交被 `job_submit.lua` 实时中文拦截 | 连续在线最多 **6 小时**（5.5 小时提醒，满 6 小时自动退出并清理运行中程序） |

其它核心规则：
- **个人磁盘存储空间**：基于 ext4 `usrquota` 强制限制每个用户软限 `285 GB` / 硬限 **`300 GB`**（个人目录 `/home/<user>` 文件存储上限，与整机运行内存无关，可在管理员后台调整）。
- **隔离普通用户账号与用户组管理**：管理员指定初始账号与密码一键开户，创建私有用户组、默认加入 `sparkusers` 组（无 `sudo`/`docker`）、主目录 `/home/<user>` 权限 **`0700`** + 默认 `umask 077`（各用户目录互不可读），并自动同步注册到 `slurmdbd` 记账账户 `users`。管理员变更角色时自动同步 `sparkusers`（普通）与 `sudo`（管理员附加组），也可在后台“账号管理 → 用户组”中可视化调整系统附加用户组（内置最后一名 `sudo` 管理员防锁定保护，不影响正在运行的任务）。
- **48 小时免审批上限 + 14 天预约窗口**：最多仅可预约当前系统时间起未来 **14 天内**的时段（禁止预约过去时间段）；普通用户“进行中剩余 + 未来已预约/待审批 + 本次申请”超过 **48 小时**时，前后端强制进行**两次确认**，确认后标记为 **“待管理员审批”**，管理员在后台批准后生效。
- **实时动态性能监控、7 天历史曲线与在线资源视图**：后台守护进程在有网页端访问监控时每 **3 秒**采样一次（无人查看时按 **10 秒**采样），并按 **10 秒**粒度持久化写入独立 SQLite 库 `metrics.db`（默认自动保留最近 **7 天**，共约 60,480 点，重启后自动回填最近曲线）；首页右侧提供 3/5/15 分钟实时曲线，管理后台新增 **“历史监控”**（1h/6h/12h/24h/3d/7d 及自定义时间段、峰值虚线、拖拽放大、同步十字线与 CSV 导出）与 **“使用分布”**（按实际占用时间统计用户分布、履约率、每日时间轴与提前结束/闲置回收明细，预约日历亦同步展示实际使用时段）。管理员可实时查看所有在线用户的会话方式（本地桌面 / SSH / JupyterHub）、CPU 与内存占用。
- **按操作人聚合的审计日志**：管理员审计日志按操作人分组并按最近操作时间倒序排列，点击任意操作人即可弹窗查看该人历史操作明细。
- **使用文档下载与管理**：顶栏右上角（“改密”与“退出”之间）提供“文档下载”入口；管理员可在管理后台 **“文档管理”** 子页上传、替换或删除单个使用文档（支持 PDF/Word/PPT/Excel/Markdown/TXT/HTML/ZIP，上限 50 MB，未上传时提示用户暂未上传）。
- **到期自动释放与资源回收**：预约结束、提前结束或 GPU 连续空闲满 6 小时时，立即同步执行：
  1. 更新 `slurm_active.env` 封锁新作业提交；
  2. 执行 `scancel -u <user>` 取消该用户全部 `RUNNING` / `PENDING` Slurm 作业；
  3. 收回 `/dev/nvidia*` POSIX ACL 并清理残留 GPU 计算进程（保护本地桌面 `Xorg`/`gnome-shell`）；
  4. 将 `user-<uid>.slice` 立即恢复为未预约默认配额，写入审计日志与通知日志。
  - *连续预约无缝续接*：若同一用户紧邻的下一段已批准预约与当前时段间隔不超过 **5 分钟**（可在配置 `policy.contiguous_gap_minutes` 调整），系统不回收 GPU、Slurm 作业及 cgroup 配额，Slurm 作业时长上限自动对齐整条连续预约链终点（并自动延长此前已被截断的 `sbatch` 作业时长），且不会提前发送误导性的到期清理提醒。
- **Slurm + `slurmdbd` + MariaDB 完整记账**：无 `InvalidAccount` 错误，作业排队原因清晰显示 `(Resources)`，`sacct` 完整记录历史作业与 `AllocTRES`；Web 首页实时展示当前 Slurm 作业队列。统一内存架构下，`job_submit.lua` 会自动拦截申请 GPU 但显式申请内存低于 **30G** 的作业，强制调整至 **30G** 并向提交人输出中文提示（纯 CPU 作业、未指定 `--mem` 或 `--mem=0` 不受影响）。
- **Web 高优先级保护**：不预留死 1C/2G 核心与内存，使用 `systemd` 保护（`CPUWeight=500`、`CPUQuota=100%`、`MemoryLow=256M`、`MemoryMax=1G`、`OOMScoreAdjust=-800`）。
- **钉钉通知预留接口**：内置 `DingTalkNotifier`（HMAC-SHA256 加签 + Markdown 卡片 + `@指定手机号` + 后台测试按钮），默认关闭并记录全量日志，后续填写配置即可启用。
- **交互式 SSH 状态提示**：`/etc/profile.d/99-spark-booking-status.sh` 仅在交互式登录 shell 输出状态栏，不污染 `scp`/`sftp`/`rsync`。
- **只读系统级 Conda + 个人隔离默认环境 + JupyterHub 统一管理**：
  - `/opt/conda` 部署 Miniforge3 并全局收紧为 `chmod -R a-w,a+rX`（仅 `root`/管理员经 `sudo` 可维护升级）；
  - 公共只读科研环境 `/opt/conda/envs/sci-public` 集成科学计算栈与主机 CUDA 13.0 激活钩子，并注册全局只读 Jupyter kernel；
  - 新建用户自动通过 `--copy` 克隆生成个人 `/home/<user>/.conda/envs/default`（严格归属用户、`0700` 隔离、计入 300G 磁盘配额、与其它用户零串扰），全局启用 `PYTHONNOUSERSITE=1` 与 `PIP_USER=0` 防止只读环境 `pip` 回退污染 `~/.local`，交互式登录自动激活 `default`；用户可自由在个人主目录新建自定义环境；
  - JupyterHub（端口 `8000`）采用 `SystemdSpawner` 将每个用户的单机 JupyterLab 绑定至 `user-<uid>.slice`，严格继承预约系统的 CPU/内存/Swap/GPU/6h 清退限制，并通过 `nb_conda_kernels` 自动发现 `sci-public`、`default` 及用户自建环境；同时启用空闲 Kernel 6 小时自动回收与管理员未预约空闲 JupyterLab 6 小时自动停止（不影响 SSH/桌面）。

---

## 目录结构

```text
Spark Reservation Management System/
├── .gitignore
├── README.md
├── requirements.txt
├── app/                     # FastAPI Web 服务与 REST API
│   ├── __init__.py
│   └── main.py
├── common/                  # 配置加载、SQLite WAL 数据库、Linux/Slurm/Quota 系统操作
│   ├── __init__.py
│   ├── config.py
│   ├── db.py
│   └── sysops.py
├── enforcer/                # 常驻守护进程（配额/ACL/GPU 空闲监控/硬回收/6h 清退/状态快照）
│   ├── __init__.py
│   └── daemon.py
├── notify/                  # 钉钉 Webhook 预留通知模块
│   ├── __init__.py
│   └── dingtalk.py
├── static/                  # 零外网依赖中文日历与管理后台前端
│   ├── index.html
│   ├── style.css
│   └── app.js
├── bin/
│   └── spark-booking-cli    # 管理员 SSH 命令行工具
├── client/
│   ├── spark-booking-win.bat       # 全组通用 Windows 一键 SSH 隧道启动器
│   └── spark-booking-mac.command   # 全组通用 macOS/Linux 一键 SSH 隧道启动器
├── config/
│   ├── config.yaml.example  # 系统配置模板（不含密钥）
│   ├── mariadb/
│   │   └── 99-slurm.cnf
│   └── slurm/
│       ├── slurm.conf
│       ├── slurmdbd.conf.example
│       ├── gres.conf
│       ├── cgroup.conf
│       └── job_submit.lua
├── deploy/
│   ├── checkpoint.sh        # 创建全量检查点（代码/配置/在线SQLite备份/系统状态快照）
│   ├── install.sh           # Ubuntu 24.04 一键幂等部署 / 安全升级脚本（升级前自动打检查点）
│   ├── rollback.sh          # 一键校验与回退脚本（支持 --list / --dry-run / --restore-db）
│   ├── uninstall.sh         # 卸载系统集成文件脚本
│   ├── gdm3/
│   │   └── PostLogin-Default        # 本地 seat0 桌面登录前同步授予显示设备 ACL
│   ├── modprobe.d/
│   │   └── zz-spark-gpu-permissions.conf  # 限制 nvidia 设备节点为 0600（重启生效）
│   ├── profile.d/
│   │   ├── 90-spark-conda.sh
│   │   └── 99-spark-booking-status.sh
│   ├── systemd/
│   │   ├── jupyterhub.service
│   │   ├── spark-booking-enforcer.service
│   │   ├── spark-booking-web.service
│   │   ├── slurmctld-10-after-slurmdbd.conf
│   │   └── spark-booking-enforcer-10-after-slurm.conf
│   ├── tmpfiles.d/
│   │   └── spark-booking.conf
│   └── udev/
│       └── 99-spark-gpu-booking.rules
└── tests/
    └── test_booking_system.py  # 单元与集成回归测试套件
```

---

## 快速部署（Ubuntu 24.04）

```bash
sudo bash deploy/install.sh
```

部署完成后请检查并根据实际环境调整：
1. `/etc/spark-booking/config.yaml`（`web.public_url`、`policy.initial_admins`、`slurm.default_account`、配额阈值、钉钉通知）。
2. `/etc/slurm/slurm.conf`（节点名 `NodeName`、`CPUs`、`RealMemory`、`Gres`）。
3. **全组通用一键安全访问（免改路由器、免装客户端）**：
   - **Windows**：将 [client/spark-booking-win.bat](client/spark-booking-win.bat) 发给课题组同学，双击后输入各自 Linux 用户名和密码，自动建立加密隧道并打开浏览器（`http://127.0.0.1:8080`，JupyterHub 为 `http://127.0.0.1:8000`；若端口被占用会自动回退到 `18080`/`18000`）。
   - **macOS / Linux**：将 [client/spark-booking-mac.command](client/spark-booking-mac.command) 发给同学，macOS 首次执行 `chmod +x spark-booking-mac.command` 后即可双击运行；Linux 直接 `bash spark-booking-mac.command`。
   - **局域网直连（同子网）**：`http://<服务器IP>:8080`；或手动 SSH 隧道：
   ```bash
   ssh -p <SSH端口> -N -L 127.0.0.1:8080:127.0.0.1:8080 -L 127.0.0.1:8000:127.0.0.1:8000 <用户名>@<服务器IP>
   ```

### 检查点与回退
升级部署前 `deploy/install.sh` 会自动在 `/var/backups/spark-booking/checkpoints/` 下创建全量检查点（默认自动保留最近 30 份，可通过 `SPARK_BOOKING_MAX_CHECKPOINTS` 调整）；也可手动操作：
```bash
sudo bash /opt/spark-booking/deploy/checkpoint.sh create <label>   # 手动创建检查点
sudo bash /opt/spark-booking/deploy/checkpoint.sh prune 20         # 手动仅保留最近 20 份检查点
sudo bash /opt/spark-booking/deploy/rollback.sh --list             # 查看检查点列表
sudo bash /opt/spark-booking/deploy/rollback.sh --dry-run <id>     # 预演并校验完整性
sudo bash /opt/spark-booking/deploy/rollback.sh <id>               # 回退代码与系统配置（保留当前数据库）
sudo bash /opt/spark-booking/deploy/rollback.sh <id> --restore-db  # 连同 SQLite 数据库一并回退
```

### 运行测试
```bash
PYTHONPATH=. /opt/spark-booking/venv/bin/python -m unittest discover -s tests -v
```

---

## 日常使用

### 学生常用命令（预约生效期间）
```bash
sbatch job.sh                                            # 提交脱机批处理作业（关闭 SSH 不中断）
squeue                                                   # 查看当前运行/排队作业
sinfo                                                    # 查看节点状态
scancel <JobID>                                          # 取消自己的作业
sacct -X --format=JobID,JobName,State,Elapsed,AllocTRES  # 查询历史作业账单
```

### 管理员命令行工具
```bash
sudo spark-booking-cli status                              # 查看实时状态快照
sudo spark-booking-cli create-user alice --quota-gb 300    # 新建隔离普通用户账号（自动注册 slurmdbd）
sudo spark-booking-cli set-admin alice admin               # 提升/取消管理员（同步用户组）
sudo spark-booking-cli sync-groups                         # 仅增量同步所有托管用户的默认用户组
sudo spark-booking-cli set-quota alice 300                 # 修改磁盘配额
sudo spark-booking-cli sync                                # 立即唤醒 enforcer 同步状态
```

### 启用钉钉机器人通知
编辑 `/etc/spark-booking/config.yaml`：
```yaml
notifications:
  enabled: true
  dingtalk:
    enabled: true
    webhook_url: "https://oapi.dingtalk.com/robot/send?access_token=你的token"
    secret: "SEC你的加签密钥"
    at_mobiles:
      alice: "1380000xxxx"
```
保存后重启服务并在管理员后台点击 **“发送测试记录”** 验证：
```bash
sudo systemctl restart spark-booking-enforcer spark-booking-web
```

---

## 管理员维护只读 Conda
```bash
sudo chmod -R u+w /opt/conda                          # 临时开放管理员写权限
sudo /opt/conda/bin/mamba install -p /opt/conda/envs/sci-public <pkg>
sudo chmod -R a-w,a+rX /opt/conda                     # 更新后重新锁回只读
```

## 安全与仓库说明
- 本仓库**不包含**任何真实服务器密码、数据库密码、Session 密钥或钉钉 Token；实际密钥文件均已列入 `.gitignore`。
- `deploy/install.sh` 会在目标机上自动随机生成 `/etc/spark-booking/session.key` 与 `/etc/spark-booking/slurm-db.pass`（权限均为 `0600`），且 MariaDB 默认仅绑定 `127.0.0.1`。
- 普通使用账号严禁赋予 `sudo` 或 `docker` 组权限，否则可绕过 cgroup/ACL/Slurm 管控。
- `common/db.py` 已排除非登录系统账号及 `slurm`/`munge`/`nobody`（UID 范围 `1000..59999`），避免系统服务账号混入预约平台用户表。
