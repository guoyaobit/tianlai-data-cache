# 天籁原始数据缓存：部署与联调手册

本手册对应当前源码，供部署人员和消色散后端联调使用。示例地址、端口和目录均为占位值，必须根据现场网络及存储规划替换；不能直接视为已完成部署或通过性能验收。

缓存节点部署后在 `/run/tianlai` 挂载专用 tmpfs，容量上限为物理内存的90%，因此不受默认 `/dev/shm` 常见的50%上限约束。上限不预留内存；程序仍检查可用内存与系统保留量。首次启动会为每个接收口创建并预触页；再次启动复用已有数据页，但重建周期与事件状态，旧数据不会作为新缓存。停止服务仍保留内存；服务器重启会清空。可用 `findmnt /run/tianlai` 和 `df -h /run/tianlai` 查看挂载与用量。需要手动释放时，先停止 `tianlai-cache.service`，确认没有活动事件，再在该节点运行 `sudo tianlai-release-memory SERVER_ID`（内部编号0～13）。如果缓冲区尺寸改变，先释放旧文件再启动新程序。

## 1. 工作流程与范围

```text
消色散后端 ──CAPTURE/TCP+JSON──> 控制器（存储服务器管理网）
                                │ PREPARE / STORE / RELEASE
                                ▼
前端 ──UDP数据──> 14台缓存服务器 ──28路ZeroMQ/TCP──> 单100G口落盘服务
                                                        │ CAPTURE_RESULT/TCP+JSON
                                                        └──────────────> 消色散后端
```

每个接收口正常使用两个各 50 秒的内存缓冲区。收到触发后，程序保护指定历史区间；在发送和写盘期间，另一主缓冲区继续接收。释放后需要重新积累，才恢复约 100 秒周期跨度。因此处理事件期间不能承诺持续保有最近完整 100 秒历史。

当前实现只接受已定稿的历史数据；单个事件上限为 5 秒，忙时不能接收第二个独立事件。`READY` 表示节点满足程序的接收范围和状态条件，并不证明零丢包或当前仍在接收；应结合现场收包监控检查。

## 2. 部署前准备

### 按需隔离接收线程的 CPU

在 `deploy/ansible` 目录先预览单台节点的启动参数。确认核号后执行第二条命令，更新 GRUB 并检查生成的启动菜单。脚本不会自动重启。

```bash
ansible-playbook -i inventory.yml -K configure_cpu_isolation.yml --limit tianlaistore13 --check
ansible-playbook -i inventory.yml -K configure_cpu_isolation.yml --limit tianlaistore13
```

默认严格模式从已部署的 `server.yaml` 读取收发核。接收核启用 `isolcpus=domain,managed_irq`、`nohz_full` 和 `rcu_nocbs`。普通 IRQ 的默认目标为收发核以外的在线 CPU。CPU 0 必须留在接收核之外。其他 GRUB 文件已有相同参数时，脚本会报告冲突。受管理的 IRQ 仅尽量避开接收核，驱动和 irqbalance 也可能调整实际中断分布。

严格模式默认启用下表四项。只在手动运行此 playbook 时配置，普通软件更新不涉及。可在部署命令后追加 `-e tianlai_cpu_performance=false` 等参数关闭单项。每次运行都要保留所需的覆盖参数，长期配置可写入 inventory。

| 变量 | 作用和影响 |
| --- | --- |
| `tianlai_isolate_irqbalance` | 让 irqbalance 排除接收核，未安装时不会安装。若 /etc/default/irqbalance 已配置排除项，先核对冲突。 |
| `tianlai_isolate_workqueue` | 全局非绑定工作队列使用收发核以外的 CPU，不限制绑定到特定核的任务。 |
| `tianlai_cpu_performance` | 所有支持的 CPU 策略切到 performance，可能增加功耗和温度。 |
| `tianlai_disable_numa_balancing` | 全机关闭 NUMA 自动平衡，其他进程也受影响。 |

维护窗口重启后，在目标节点执行只读检查。默认配置路径为 `/opt/tianlai-store/config/server.yaml`，可用 `--config` 指定。也可直接使用仓库中的 `files/check_cpu_isolation.py`。

```bash
sudo /usr/local/sbin/tianlai-check-isolation
sudo journalctl -b -u tianlai-cpu-tuning.service --no-pager
```

检查以完整严格模式为基准，主动关闭的项目也可能显示 WARN。SKIP 表示接口不可用或服务未运行。IRQ targets on RX 列出亲和性覆盖接收核的 IRQ 编号，是否实际发生中断要对照 /proc/interrupts 的增量。出现 WARN 时退出码为 1。

确认收数正常后，可用 `--limit 'tianlaistore12,tianlaistore13,tianlaistore14'` 指定最后三台。切回仅调度隔离时，给部署命令追加 `-e tianlai_cpu_isolation_mode=domain`，撤销本项目的 irqbalance 覆盖和启动调优服务。完全撤销时，先切回 domain，再移除 `/etc/default/grub.d/98-tianlai-cpu-isolation.cfg` 并执行 `sudo update-grub`。重启后生效。重新分配收发核后需重新运行此 playbook。

完整部署为缓存、存储和显控节点配置全局 DNS，默认使用阿里公共 DNS `223.5.5.5` 和 `223.6.6.6`。节点须已启用 `systemd-resolved`，并由它管理 `/etc/resolv.conf`。在 YAML inventory 中可用 `tianlai_dns_servers: ['223.5.5.5', '223.6.6.6']` 覆盖默认列表，填 `[]` 跳过本次设置。现场需解析内部域名时填入现场 DNS。

在 `deploy/ansible` 目录运行 `ansible-playbook -i inventory.yml --ask-become-pass configure_dns.yml` 可单独应用 DNS。应用后用 `resolvectl dns` 查看全局地址，再用 `resolvectl query archive.ubuntu.com` 验证解析。软件更新流程沿用现有 DNS。

需要将缓存节点切换到 Linux 5.15.x 时，进入 `deploy/ansible` 后可单独设置 GRUB 默认启动项，例如先切换一台：

```bash
ansible-playbook -i inventory.yml --ask-become-pass configure_cache_kernel.yml --limit tianlaistore3
```

若 Ubuntu 22.04 缓存节点缺少可用的 5.15 启动项，该命令先通过 APT 安装 `linux-generic`，再检查 GRUB 菜单、内核及 initrd 并设置默认项。原有内核保留。请在维护窗口重启，用 `uname -r` 确认版本。按需运行此任务。完整部署可使用节点当前运行的内核。其他发行版或内核系列须先自行安装对应内核，可在清单覆盖 `tianlai_cache_kernel_series`。

1. 确认 0～13 号缓存服务器的接收口、PCI 地址、内存、管理网和专用数据发送口；确认存储服务器的管理网地址、高速数据网地址及落盘目录。控制器与落盘服务部署在这台存储服务器上。
2. 确认中心站和远端的积分周期计数起点一致。前端计数复位、重启或回绕时，停止旧任务并重启缓存重新预热；后续事件继续使用全局唯一的新`event_id`。
3. 核实Linux、g++、Boost头文件、yaml-cpp、spdlog（含fmt）开发库、Python 3.10+和生产环境的ixcap头文件及库。验证全路径MTU、光链路、内存和NUMA；地址及端口须由现场网络规划确定。
   管理网需要放通：后端到控制器TCP 18999、控制器到14台缓存节点TCP 19000、存储服务器到后端TCP 19001。
4. 保留 `Common/` 与 `F0-2/`、`F3-10/`、`F11-13/` 的相对目录；大小写与示例一致。原压缩包中的 `build/` 和可执行文件不代表当前源码已构建，应在目标环境重新编译。
5. 停止并检查将要清理的旧构建产物；项目根目录的 `make clean` 会删除三组构建目录、可执行文件及落盘服务构建产物，`make clean PROFILE=F3-10` 仅清理对应组。完成备份后再执行清理。

## 3. 配置和编译

每台服务器使用所属目录中的 `server_XX.yaml` 和 `receive_config.yaml`。主要配置如下：

也可使用 [Ansible 部署脚本](deploy/ansible/README.md)生成配置和安装服务。全部运行配置统一使用 YAML。

节点配置的 `controlBindIp` 已按部署说明填入 `172.0.0.128～141`，分别对应 tianlaistore1～14；`tools/nodes_example.json` 和 Ansible 示例清单也采用这些内网规划值。`172.0.0.204～217` 为对应 HDM 管理口地址，不应自动作为 SSH 或缓存程序监听地址。实际网卡配置及 SSH 可达性仍需核对。

BMC/HDM带外电源控制脚本位于[`deploy/bmc/bmc_power.sh`](deploy/bmc/bmc_power.sh)，使用说明和安全注意事项见[`deploy/bmc/README.md`](deploy/bmc/README.md)。账号和密码不写入仓库；GPU服务器的BMC地址因原始文档未提供而未加入地址表。

| 文件 / 字段 | 要填写或核对的内容 |
| --- | --- |
| `acquisition_id` | 内部固定为`tianlai`，不再写入缓存YAML。 |
| `integrationPerTrace` / `periodMicroseconds` | 默认 50000 / 200；须与前端实际包头一致。 |
| `halfBufferSeconds` / `maxEventSeconds` | 默认 50 / 50；单次触发最长 50 秒。 |
| `transitionMiB` / `reserveMemoryMiB` | 默认每台 32768 / 49152 MiB；分别为全机过渡区及系统预留。 |
| `deviceNameN` / `cpuIdN` | 每个接收口实际 PCI 地址和 CPU 绑定；`-1` 表示不绑定。 |
| `sendCpuId0/1` | 两个存储发送lane各自独占的物理CPU核。 |
| `controlBindIp` / `controlPort` / `controlPeerIp` | 节点管理网监听地址、端口及允许的控制器 IP；默认端口 19000。 |
| `sendEthName` / `sendSourceIp` | 单个存储数据网口及其无标签IP地址。 |
| `sendDestinationIp` / `sendDestinationPort0/1` | 存储100G口的单个IP；两个逻辑lane端口为`20000 + server_id`和`20100 + server_id`。 |
| 发送速率 | 不设置应用层限速，使用单个网口的可用带宽。 |
| `tools/nodes_example.json` | 改为所有 14 台节点的实际管理网地址和端口，并保存为现场配置。 |
| `logFilePath` | 默认`/var/log/tianlai/cache.log`；50 MiB轮转、最多5个备份，同时输出stderr。 |

从项目根目录编译：

```bash
make -j4 production
# 仅编译某一组：make -j4 production PROFILE=F3-10
```

ixcap 不在默认位置时使用 `IXCAP_INCLUDE` 和 `IXCAP_LIB` 指定路径。无 ixcap 的模拟构建使用 `make -j4 simulation`；也可加 `PROFILE=F0-2` 只构建一组。生产配置不包含 `simulationPortN`，使用 `--simulate` 前须为每个接收端口显式添加该参数。模拟程序不能替代真实网卡验证。

配置检查示例（其他节点替换目录及文件名）：

```bash
cd F0-2
./tianlai-store-f0-2 server_00.yaml receive_config.yaml --check-config
```

`--check-config` 不分配大缓存或初始化网卡，允许占位符；通过并不代表现场配置或硬件已验证。

## 4. 启动顺序

1. 确认`/data`已挂载到目标磁盘阵列且有足够空间，在存储服务器编译并启动 C++ 接收器，例如：

   ```bash
   make storage
   ./Storage/tianlai-storage --config Storage/storage.yaml --check-config
   ./Storage/tianlai-storage --config Storage/storage.yaml
   ```

   启动前修改`Storage/storage.yaml`中的数据目录、100G口单IP、28个来源端点和后端通知地址；需要放通TCP 20000～20013及20100～20113。数据IP直接配置在100G物理接口上，不使用VLAN。

   默认端口分配如下，Ansible 模板会自动生成；手工配置时必须保持一致：

   | lane 0端口 | lane 1端口 | 缓存节点server_id |
   | --- | --- | --- |
   | 20000～20013 | 20100～20113 | 0～13，端口尾号与server_id对应 |

2. 启动各缓存节点。示例为 0 号，其他服务器使用各自目录和配置：

   ```bash
   cd F0-2
   sudo ./tianlai-store-f0-2 server_00.yaml receive_config.yaml
   ```

3. 在同一台存储服务器上启动一个控制器，`--bind` 使用该服务器的管理网 IP。控制器接受所有能够连接该管理地址的触发来源，节点的 `controlPeerIp` 填控制器管理网 IP：

   ```bash
   python3 tools/controller.py --nodes tools/nodes_example.json \
     --journal /data/store-control \
     --bind 172.0.0.142
   ```

   此处地址为示例。控制器内部固定使用`tianlai`，外部请求不填写采集编号。控制器和落盘服务是同机的两个独立进程：控制器走管理网，落盘服务走高速数据网。控制器默认 `--period-us 200 --integration-per-trace 50000`，须与所有节点对应配置一致；程序不会自动验证此一致性。生产默认必须配置 0～13 全部节点；`--allow-partial` 只用于模拟或部分节点联调。不要启动两个控制器同时管理相同节点。

4. 消色散后端通过TCP/JSON监听固定端口19001；控制器使用触发连接的真实来源IP，不配置固定后端IP，`CAPTURE`中不填写回调地址或端口。后端可启动持久化通知接收器：

   ```bash
   python3 tools/result_listener.py --bind 0.0.0.0 --port 19001 \
     --allow-source STORAGE_SOURCE_IP --journal /data/tianlai-completions
   ```

   该程序先将每个`event_id`原子写入指定目录并`fsync`，再回复`ACK_RESULT`；同一事件重试时幂等确认。生产业务程序可直接消费这些JSON文件，或按同一协议集成。288路事件在节点0～10共22个lane形成持久化标记后发送`status=STORED`；384路事件需要节点0～13共28个lane。

## 5. 检查状态与发送触发

在存储/控制服务器上可直接汇总查看所有已启用缓存节点，`--watch 2`表示每2秒刷新：

```bash
tlcache
tlcache --watch 2
tlcache period
tlcache start all
tlcache stop 1-3
tlcache restart 2,5-7
```

`tlcache`可在存储服务器、任意缓存节点或显控节点执行状态查询，先显示存储服务状态，再显示缓存节点状态。`UPTIME`显示缓存进程本次启动后的运行时间；`RX_PORTS`显示活跃口数/总口数，`NO_DATA_PORTS`列出无数据端口。`LOSS_PORTS`中的`3:6`表示端口3累计缺6包。`tlcache period`列出各节点的周期范围和共同的已定稿范围；可否触发仍应以`tltrigger`的状态为准。详细状态仍保留在`tlcache --json`中供排障。管理查询端口先于大内存分配启动，因此准备内存期间也能查询，但不会接受触发。
状态查询会并行读取缓存运行数据和systemd服务状态，并对直接查询快速重试一次，通常在1秒内完成。`STOPPED`表示缓存服务未启动，`STARTING`表示服务正在启动或控制端口尚未就绪，`NO_REPLY`表示运行服务连续未返回完整响应，只有连接或网络不可达时才显示`OFFLINE`。

部署会为每个接收线程分配一个网卡NUMA本地物理核，并在发送网口所在NUMA节点为两个存储lane各分配一个独立发送核。生成的`server.yaml`使用`cpuIdN`和`sendCpuId0/1`记录分配；任何重复或CPU不足都会阻止服务启动或部署继续。

多节点服务启停可在存储服务器、任意缓存节点或显控节点执行。目标支持`all`、逗号和范围；命令经142控制器并行调用各缓存节点上独立运行的root管理服务，不在运行时调用Ansible、SSH或sudo。管理服务只接受142控制器地址，控制器只接受存储节点、缓存节点和显控节点发起的启停命令。停止或重启会先拒绝涉及未完成事件的操作并要求一次确认；自动化可加`--yes`，只有人工确认可以丢弃活动事件时才加`--force`：

```bash
tlcache start all
tlcache stop 1-3
tlcache restart 2,5-7
tlcache stop all --yes
```

显控节点`172.0.0.1`也可查询全部节点。它在inventory中属于`display`组，由`deploy.sh`统一安装`tlcache`、`tltrigger`和节点清单，并由`update_software.sh`一并更新；部署不会修改显控节点网卡配置。

显控节点使用不同的sudo密码。运行统一部署或更新脚本时，先输入`tianlaiview`的sudo密码，再在Ansible提示中输入其他服务器的sudo密码；两种密码均不写入仓库。

软件更新保留服务器的应用配置、网络配置、systemd 单元及开机启动设置。缓存服务在替换程序前停止，需恢复采集时执行 `tlcache start`。原本运行中的缓存管理服务会重启以加载新代码。
此时直接运行`tltrigger`会返回`STOPPED`及各节点状态，而不是TCP超时；启动后预热期间返回`BUSY_OR_WARMING`，全部节点可触发后才返回`READY`。

脚本使用`ubuntu`账户并通过SSH交互认证，不保存密码。部署后在显控节点可执行`tlcache`、`tlcache --watch 2`、`tlcache period`以及缓存服务启停命令。

每个接收线程会打印第一条成功解析的UDP数据头，包括`packet_id`、板卡号、trace/integration周期和长度；随后再打印第一条实际写入环形缓冲区的数据。如果ixcap已经收到帧但以太网/IPv4/UDP解析失败，会打印首个失败帧的长度，便于区分“没有流量”和“帧格式不匹配”。

可在任意缓存节点或存储节点使用`tltrigger`；它已内置控制器地址，并自动生成请求编号和事件编号。先查询384路是否就绪：

```bash
tltrigger
```

看到`READY`时表示参与节点具备共同可用缓存区间。`tltrigger period`可快速显示最新稳定积分周期及对应的trace/integration；需要查看节点阶段和完整协议返回时执行`tltrigger --json`。然后提交触发：

```bash
tltrigger 3
```

按绝对积分周期触发可使用`tltrigger 3 --period 7010000`，表示从周期7010000开始保存3秒。提交前会校验完整区间仍在所有参与节点的共同缓存内。

上述数字短命令自动查询共同可用范围，保存其中最近3秒的数据，并直到`COMPLETED`或出现需要人工处理的状态才退出；时长最短为一个积分周期、最长50秒，按积分周期递增。`--288`选择288路，省略时默认384路，控制器会自动选择对应服务器。默认只打印简短结果，加`--json`查看完整返回。若必须指定历史起点，仍可使用完整形式`tltrigger capture 3 --trace 120 --integration 45000`。使用高级形式未等待时，可复制返回的事件编号进行查询：

```bash
tltrigger 20261112-012345-abc123
```

需要恢复或取消暂停事件时使用`tltrigger resume EVENT_ID`或`tltrigger cancel EVENT_ID`。高级联调仍可使用`tltrigger --file request.json`发送完整协议JSON；完整字段与跨Trace格式见[协议说明](PROTOCOL.md)。

命令中断后执行`tltrigger wait`会自动找到当前未完成事件并继续等待，无需填写事件编号；当前无活动事件时返回`NO_ACTIVE_EVENT`。

`tltrigger`由Ansible安装到控制器/存储节点`172.0.0.142`和显控节点`172.0.0.1`的`/usr/local/bin`。运行全量部署或软件更新后即可直接使用，不需要再执行独立分发脚本。消色散后端使用说明见[用户对接文档](PROTOCOL.md)。

常见状态：`PREPARING`正在保护、`PREPARED`表示全体已保护、`STORING`正在双lane回传、`STORED`表示全体已持久化、`RELEASING`正在统一释放、`COMPLETED`表示全部完成。检查`missing_by_server`以及每台节点的`lane-0.json`和`lane-1.json`。

## 6. 故障与恢复

| 现象 | 检查和处理 |
| --- | --- |
| `BUSY_OR_WARMING` / 未就绪 | 检查是否有活动事件、积累时长、节点收包及控制器状态；`READY` 本身不能证明收包仍在持续。 |
| `EXPIRED` | 所请求的起点已经超出保留历史；检查触发延迟和周期范围。 |
| `NOT_READY` | 结束周期尚未定稿或尚未收到；当前实现不会等待未来数据。 |
| `PAUSED` / `SEND_FAILED` | 查看事件错误、各节点状态、网络和存储；按协议使用 `RESUME` 协调重试。若日志磁盘写入失败，先修复日志存储，重启后核对日志和各节点实际状态。节点已 `REJECTED` 的事件不能简单靠 `RESUME` 重新准备，须先明确处理/取消旧事件，再以新事件编号提交。 |
| 后端未收到完成通知 | 288路检查节点0～10共22个lane，384路检查0～13共28个lane，以及`event.json`中的`backend_acknowledged`、存储服务日志和后端TCP 19001。 |
| 有`.bin`但事件未完成 | 部分文件不能作为完成凭据；检查每节点两个lane标记和控制器状态。 |

控制器日志可用于重启后恢复状态，但缓存数据仍在节点内存，缓存进程退出或掉电后无法从内存恢复。取消事件会放弃相应受保护数据，应由现场操作人员根据事件状态决定。

## 7. 验收

在 Linux 项目根目录运行 `make test`，其中包含无 ixcap 的模拟构建；`make help` 可查看其他命令。模拟测试使用缩小缓存和本地数据，不代表真实环境的持续吞吐。正式投运前应核对：14 台接收映射和周期对齐、断流/丢包监控、跨缓冲触发、传输重试、掉电及故障恢复、通知与去重，以及真实网卡、NUMA、可用内存和磁盘阵列持续写入能力。测试结果应记录环境、版本、时长和缺包数量。
