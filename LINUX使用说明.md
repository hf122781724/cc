# 并发测试工具 · Linux 使用说明

本项目**不需要修改任何 Python 文件**即可在 Linux 主机上运行。`main.py` 和 `engine.py` 是跨平台的，唯一与 Windows 相关的分支是 `sys.platform == "win32"` 时的 `spawn` 启动方式；在 Linux 上会跳过，直接用 `fork`，通常效率更高。

Linux 上需要补的只是启动方式和文档适配：新增了 `s.sh`，本文件说明 Linux 下的用法与调优。

---

## 1. 环境准备

要求：Python 3.11 或以上、pip、aiohttp、rich。

`s.sh` 会自动完成检测与安装：

```bash
chmod +x s.sh
./s.sh
```

流程：

1. 检查 `main.py` / `engine.py` 是否齐全。
2. 依次查找 `python3`、`python`、`python3.11`~`python3.14`，以及当前虚拟环境。
3. 检查 pip；缺依赖时用 pip 安装 `aiohttp rich`；系统 pip 被限制时自动在项目目录创建 `.venv`。
4. 导入验证并打印环境信息。
5. 进入交互命令行，可直接输入命令。

也可以手动准备：

```bash
python3 -m pip install aiohttp rich
python3 main.py --help
```

---

## 2. 两种用法

### 2.1 带参数直接跑，跑完进入交互命令行

```bash
./s.sh -u https://example.com -c 500 -d 30
```

参数会原样传给 `main.py`，跑完后仍可继续输入命令。

### 2.2 不带参数，直接进入交互命令行

```bash
./s.sh
```

进入后示例：

```text
命令> python3 main.py --help
命令> python3 main.py -u https://example.com -c 500 -d 30
命令> exit
```

交互命令行支持：

- `python3 ...` / `python ...` / `py ...`：用检测到的解释器执行，保留 shell 引号规则。
- `main.py ...`：直接运行主程序。
- `python3` / `python` / `py`：进入 Python REPL。
- 其他输入交给 `bash -c`，例如 `cls` 换成 `clear`、`ls`、`top` 等。
- `exit` / `quit`：退出；连续两次空回车也会退出。

也可以完全绕过脚本直接运行：

```bash
python3 main.py -u https://example.com -c 500 -d 30
```

---

## 3. 常用命令示例

```bash
# 恒定并发压测
python3 main.py -u https://example.com -c 500 -d 30

# 阶梯探测极限
python3 main.py -u https://example.com --mode step --step-max 3000

# POST 表单（自动拼成 form-urlencoded）
python3 main.py -u https://api.example.com/login \
  -F 'account=7{{rand:9}}' -F 'password=123123' -F 'code=0000'

# POST JSON，请求体从文件读，避免 shell 引号问题
python3 main.py -u https://api.example.com/login -X POST \
  -H 'Content-Type: application/json' --body-file body.json

# 老式终端不支持实时刷新时
python3 main.py -u https://example.com -c 500 -d 30 --plain
```

**shell 引号**：Linux 下建议用**单引号**包裹含占位符、JSON 或 `$` 的值，避免 shell 把 `${rand:10}` 当成变量展开。`{{rand:10}}` 这种写法本身不会被 shell 解释，但仍建议加引号。

完整参数列表见 `load-test-guide/load-test-guide.html`，其中 `py main.py` 在 Linux 下对应 `python3 main.py`。

---

## 4. 高并发调优

Linux 一般比 Windows 更适合高并发，但几千并发时仍建议调整资源限制。

### 4.1 提高文件描述符上限

临时生效：

```bash
ulimit -n 100000
```

永久生效，编辑 `/etc/security/limits.conf`：

```text
* soft nofile 100000
* hard nofile 100000
```

重新登录生效。systemd 服务还需要在 unit 里加 `LimitNOFILE=100000`。

### 4.2 扩大临时端口范围

```bash
sudo sysctl -w net.ipv4.ip_local_port_range="1024 65535"
sudo sysctl -w net.ipv4.tcp_tw_reuse=1
sudo sysctl -w net.core.somaxconn=65535
```

永久生效，写入 `/etc/sysctl.conf` 后执行 `sudo sysctl -p`。

### 4.3 容器场景

Docker 里建议：

- 使用 `--network host`，避免 NAT 层额外开销和端口限制。
- 容器内的 `ulimit` 受宿主机限制，启动时要带 `--ulimit nofile=100000:100000`。

---

## 5. 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `python3: command not found` | 没装 Python 3 | 按第 1 节安装，或用 pyenv/conda |
| pip 报 `externally-managed-environment` | 系统 Python 受保护 | 用 `python3 -m venv .venv` 后 `source .venv/bin/activate`，再运行 `./s.sh` |
| 依赖安装超时 | 默认源慢 | 脚本已优先用清华源，可手动 `pip install -i https://pypi.tuna.tsinghua.edu.cn/simple aiohttp rich` |
| 大量 `ClientConnectorError` | 文件描述符 / 临时端口耗尽 | 执行第 4 节调优，保持默认长连接 |
| Rich 实时画面不刷新或叠加 | 终端不支持 ANSI | 加 `--plain` 用滚动输出 |
| 中文输出乱码 | 终端编码不是 UTF-8 | `export LANG=zh_CN.UTF-8`；脚本已设置 `PYTHONUTF8=1` |

---

## 6. 网络出口说明（重要）

当前代码**没有任何代理参数**，aiohttp 默认也不读取系统代理环境变量。因此：

- 只开 V2Ray 的本地混合端口（如 `127.0.0.1:10808`），**不会影响本工具**：请求仍直连，目标看到你的本地 IP。
- 只有 V2Ray 的 **TUN / 全局透明代理**在网络层接管流量时，才会改变出口：
  - TUN 开 + 全局路由 → 目标看到代理出口 IP。
  - TUN 开 + 绕过大陆 → 国内目标直连、境外目标走代理。
  - TUN 关 → 一律直连，目标看到本地 IP。

如果压测的目标是国内服务并希望测真实链路，建议关闭 TUN 或把路由规则设为国内直连；这样数据不会被虚拟网卡和代理链路干扰。

---

## 7. 与 Windows 版的差异

| 项目 | Windows | Linux |
|---|---|---|
| 启动脚本 | `启动.bat` / `启动旧版.bat` | `s.sh` |
| Python 命令 | `py main.py` | `python3 main.py` |
| 引号规则 | PowerShell 会吃内层双引号 | 用单引号最稳 |
| 端口调优 | 注册表改动态端口范围 | `ulimit` + `sysctl` |
| 路径分隔 | `\` | `/` |
| 多进程启动 | `spawn` | `fork`（默认） |
