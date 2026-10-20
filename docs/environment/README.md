# 环境配置：Windows + WSL 2

本文统一使用当前实验的配置：**Windows 启动工具并请求 LLM，WSL Ubuntu 负责编译、KLEE、真实回放和覆盖率统计。**

## 1. 当前配置

以下版本于 2026-10-20 在实验机器上核对：

| 项目 | 配置 |
| --- | --- |
| 操作入口 | Windows PowerShell |
| 代码目录 | Windows `D:\klee_ODAllm`，WSL `/mnt/d/klee_ODAllm` |
| Windows Python | 3.14.0；运行模型客户端，当前 OpenAI SDK 2.31.0 |
| Linux 环境 | WSL 2，发行版名 `Ubuntu-22.04`，Ubuntu 22.04.5 |
| Linux 用户 / Python | `root` / Python 3.10.12 |
| 编译及覆盖工具 | Clang / LLVM 13.0.1 |
| KLEE | 3.2，Snap 安装，当前 revision 22 |
| KLEE 命令 / 安装根 | `/snap/bin/klee` / `/snap/klee/current/usr/local` |

以下命令均按这个目录、发行版和用户编写。已有组件先检查，缺少时再安装；不用重新配置整套系统。安装源的版本可能变化，装完仍需核对 LLVM/KLEE 的兼容性。

## 2. 检查 Windows 和 WSL

**Windows PowerShell：**

```powershell
git --version
python --version
wsl --list --verbose
wsl -d Ubuntu-22.04 -u root -- whoami
```

确认发行版为 `Ubuntu-22.04`、`VERSION` 为 `2`，最后输出 `root`。Windows 需要先装好 Git 和 Python。

只有尚未安装 WSL 时，才在**管理员 PowerShell**执行，并按提示重启、完成 Ubuntu 首次启动：

```powershell
wsl --install -d Ubuntu-22.04
```

进入实验所用的 Linux 环境：

```powershell
wsl -d Ubuntu-22.04 -u root
```

## 3. 安装 Linux 工具

**以下在刚进入的 Ubuntu 终端执行：**

```bash
apt-get update
apt-get install -y \
  git build-essential cmake pkg-config ca-certificates \
  clang-13 llvm-13 libclang-common-13-dev \
  python3 zlib1g-dev libssl-dev snapd
```

当前 Ubuntu 22.04 的 Clang profile runtime 由 `libclang-common-13-dev` 提供。模型在 Windows 调用，WSL 不需要另装模型客户端。

先检查服务和 KLEE；已经安装的 KLEE 不用重复安装：

```bash
ps -p 1 -o comm=
snap list klee
```

没有 KLEE 时执行：

```bash
systemctl enable --now snapd.socket
snap install klee
```

若提示没有 systemd，编辑 `/etc/wsl.conf`，保留原有设置，在 `[boot]` 段设置：

```ini
[boot]
systemd=true
```

保存其他 WSL 工作后，在 **Windows PowerShell** 执行以下命令，重进 Ubuntu 再安装 KLEE：

```powershell
wsl --shutdown
wsl -d Ubuntu-22.04 -u root
```

`wsl --shutdown` 会停止全部 WSL 发行版。配置说明见 [Microsoft WSL](https://learn.microsoft.com/en-us/windows/wsl/install) 和 [systemd 说明](https://learn.microsoft.com/en-us/windows/wsl/systemd)。

**Ubuntu 中检查版本和必要文件：**

```bash
python3 --version
clang-13 --version
opt-13 --version
llvm-link-13 --version
llvm-profdata-13 --version
llvm-cov-13 --version
/snap/bin/klee --version
test -f /snap/klee/current/usr/local/include/klee/klee.h && echo 'header OK'
test -f /snap/klee/current/usr/local/lib/libkleeRuntest.so && echo 'replay library OK'
```

确认 LLVM 工具为 13 系列，KLEE 也基于兼容的 LLVM，两个 `OK` 均出现。使用完整 `/snap/bin/klee` 路径可避免 PATH 问题。

## 4. 获取代码并配置 Windows Python

**回到 Windows PowerShell。已有 `D:\klee_ODAllm` 时跳过克隆，直接进入目录：**

```powershell
Set-Location D:\
git clone https://github.com/gurenyian/klee_ODAllm.git
Set-Location D:\klee_ODAllm
python -m pip install -r requirements.txt
python -c "import sys, openai; print(sys.version); print(openai.__version__)"
```

这里使用 Windows 的 `python`，运行器也会使用它请求模型。仓库如为私有，克隆前需确保 Windows Git 账户有访问权限。

## 5. 配置 LLM

**仍在 Windows PowerShell，同一个窗口设置：**

```powershell
$env:ODA_LLM_API_KEY = '<填写自己的密钥>'
$env:ODA_LLM_MODEL = 'deepseek-chat'
$env:ODA_LLM_BASE_URL = '<填写正在使用的兼容接口基础地址>'
```

当前实验请求模型名为 `deepseek-chat`；密钥和基础地址使用你自己的配置。基础地址按服务要求填写，不填完整的 `/chat/completions` 路径。新开 PowerShell 后需重新设置变量。

先检查配置是否被读到，不打印密钥、不请求模型：

```powershell
python -c "from llm_integration.llm_client import load_llm_config_from_env; c=load_llm_config_from_env(); print('key configured:', bool(c.api_key)); print('model:', c.model); print('custom base URL:', bool(c.base_url))"
```

接口需支持当前工具使用的 Chat Completions、JSON 输出、`temperature=0` 和 `max_tokens` 参数。实际请求/返回模型名会分别保存在回执中。

## 6. 验证环境并运行示例

**Windows PowerShell，项目根目录：**

```powershell
Set-Location D:\klee_ODAllm
wsl -d Ubuntu-22.04 -u root -- python3 -m unittest discover -s /mnt/d/klee_ODAllm/tests -p "test_*.py" -v
```

当前应有 18 项检查通过，包括真实 KLEE、原生回放和覆盖统计；注意关键集成检查不能因缺工具而显示 `skipped`。

接着在 WSL 中创建独立 C 示例，保证生成配置中的路径是 Linux 路径：

```powershell
wsl -d Ubuntu-22.04 -u root -- python3 /mnt/d/klee_ODAllm/examples/simple_commit/create_demo.py --directory /mnt/d/klee_ODAllm/evidence/env-demo-project
```

然后一键运行，模型在 Windows 调用，其余阶段在 WSL：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\run_commit.ps1 `
  -Config .\evidence\env-demo-project.json `
  -Output .\evidence\env-demo-run01 `
  -Distribution Ubuntu-22.04 -LinuxUser root -PythonExecutable python
```

再次运行时换一个新输出名，例如 `env-demo-run02`。演示仓库已创建时无需重建。

查看结果：

```powershell
$result = Get-Content .\evidence\env-demo-run01\summary.json -Raw -Encoding UTF8 | ConvertFrom-Json
$result.status
$result.fresh_model_requests
$result.groups.baseline
$result.groups.policy
```

顶层 `status` 应为 `passed`。两组分别报告真实修改行覆盖率、目标函数分支覆盖率和总测试耗时。摘要可能通过检查后采用，也可能被拒绝而保留原实现；这不要求每次都提高覆盖率。

换自己的仓库时，按 [通用运行指南](../generic-runner.md) 提供 commit、目标函数、合法 harness 和编译参数。

## 7. 常见问题

| 问题 | 检查 / 处理 |
| --- | --- |
| `openai` 未安装 | 在 Windows 执行 `python -m pip install -r requirements.txt` |
| 找不到 KLEE | WSL 中先试 `/snap/bin/klee --version` |
| bitcode 版本不兼容 | 核对 Clang、LLVM 工具及 KLEE 使用的 LLVM 版本 |
| KLEE 打不开文件 | 输出放在项目 `evidence/`，避免 Snap 看不到的系统 `/tmp` |
| 模型缺密钥、401 或 400 | 检查当前 Windows 窗口的配置、模型权限与接口参数 |
| 输出目录已存在 | 改新 `-Output` 名称，不覆盖旧证据 |
| WSL 找不到配置里的 `D:\...` | 演示配置应通过 WSL 的 Python 创建 |
| 实验失败 | 先看输出目录的 `failure.json`、`logs/*.stderr`、`adoption.json` |

本指南只配置环境；驱动合法性、依赖选择规则和结果解释见 [工具使用说明](../generic-runner.md)。
