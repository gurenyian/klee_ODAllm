# 从零配置环境并运行 libgit2 示例

面向**只有 Windows、尚未安装开发环境**的电脑。统一采用当前实验方式：Windows PowerShell/Python 请求 LLM，WSL 2 Ubuntu 负责编译、KLEE、真实回放和覆盖率。

## 1. 安装 Windows Git 和 Python

需要 Windows 11 x64，或满足 [WSL 安装要求](https://learn.microsoft.com/en-us/windows/wsl/install)的 Windows 10，并能联网访问 GitHub、Ubuntu 软件源、Snap 和模型接口。

1. 安装 [Git for Windows](https://git-scm.com/install/windows)，保留加入命令行 PATH 的选项。
2. 下载 [Python 3.14.0](https://www.python.org/downloads/release/python-3140/) 的 **Windows installer (64-bit)**，勾选 **Add python.exe to PATH**，选择 **Install Now**，保留 pip。
3. 安装后重新打开普通 PowerShell，检查：

```powershell
git --version
python --version
python -m pip --version
```

下文使用 `D:\klee_ODAllm`。没有 D 盘时，将文中的 `D:\`、`/mnt/d/` 对应改成 `C:\`、`/mnt/c/`。

## 2. 安装 WSL 2 和 Ubuntu

打开**管理员 PowerShell**：

```powershell
wsl --install -d Ubuntu-22.04
```

按提示重启 Windows，打开 Ubuntu 22.04，完成首次初始化并设置 Linux 用户名和密码。然后回到 **Windows PowerShell**：

```powershell
wsl --list --verbose
wsl -d Ubuntu-22.04 -u root
```

确认列表中 `Ubuntu-22.04` 的 `VERSION` 为 `2`。第二条命令进入 Ubuntu，统一使用当前实验的 `root` 用户，下面的 Linux 命令无需加 `sudo`。

## 3. 安装 Linux 工具和 KLEE

**Ubuntu 终端：**

```bash
apt-get update
apt-get install -y \
  git build-essential cmake pkg-config ca-certificates nano \
  clang-13 llvm-13 libclang-common-13-dev python3 \
  zlib1g-dev libssl-dev snapd systemd systemd-sysv
nano /etc/wsl.conf
```

保留文件其他内容，确保 `[boot]` 段中有以下设置；已有时不重复添加：

```ini
[boot]
systemd=true
```

按 **Ctrl+O、Enter** 保存，**Ctrl+X** 退出编辑器，再执行 `exit` 回到 Windows。保存其他 WSL 工作后，在 **PowerShell** 重启 WSL（会停止全部 WSL 发行版）：

```powershell
wsl --shutdown
wsl -d Ubuntu-22.04 -u root
```

**重新进入的 Ubuntu 终端：**

```bash
systemctl enable --now snapd.socket
snap install klee
python3 --version
clang-13 --version
opt-13 --version
llvm-link-13 --version
llvm-profdata-13 --version
llvm-cov-13 --version
/snap/bin/klee --version
test -f /snap/klee/current/usr/local/include/klee/klee.h && echo 'header OK'
test -f /snap/klee/current/usr/local/lib/libkleeRuntest.so && echo 'replay library OK'
exit
```

已验证组合为 Ubuntu 22.04.5 / Python 3.10.12、Clang/LLVM 13.0.1、KLEE 3.2 Snap（revision 22，基于 LLVM 13）。确认两个 `OK` 都出现。Snap 提供的版本可能变化，需核对其 LLVM 版本与本项目的 13 系列兼容。

Clang 覆盖运行库由本发行版的 `libclang-common-13-dev` 提供；模型在 Windows 调用，Ubuntu 不需要另装模型 SDK。systemd 设置依据见 [Microsoft 官方说明](https://learn.microsoft.com/en-us/windows/wsl/systemd)。

## 4. 下载项目和安装 Python 依赖

**Windows PowerShell：**

```powershell
Set-Location D:\
git clone https://github.com/gurenyian/klee_ODAllm.git
Set-Location D:\klee_ODAllm
python -m pip install -r requirements.txt
python -c "import sys, openai; print(sys.version); print(openai.__version__)"
```

仓库如为私有，按 Git 提示使用有权限的 GitHub 账户登录。已有克隆时直接进入项目目录，不重复克隆。这里和后续运行器均使用 Windows 的 `python`。

## 5. 配置模型

**同一个 Windows PowerShell 窗口：**

```powershell
$env:ODA_LLM_API_KEY = '<自己的密钥>'
$env:ODA_LLM_MODEL = 'deepseek-chat'
$env:ODA_LLM_BASE_URL = '<自己的兼容接口基础地址>'
```

把占位内容替换为真实配置；基础地址不填完整的 `/chat/completions` 路径。新开窗口需重新设置。服务需支持当前工具的 Chat Completions、JSON 输出、`temperature=0` 和 `max_tokens` 参数。

仅检查是否读到配置，不输出密钥、不发送请求：

```powershell
python -c "from llm_integration.llm_client import load_llm_config_from_env; c=load_llm_config_from_env(); print('key configured:', bool(c.api_key)); print('model:', c.model); print('custom base URL:', bool(c.base_url))"
```

## 6. 运行真实 libgit2 实例

本例测试 commit `7bf87ab6987cf6b9e166e23d2d9dbdcd2511fb32` 的 `git_buf_text_unescape`。仓库已提供 [配置](../../examples/libgit2_unescape/experiment.json)和 [harness](../../examples/libgit2_unescape/harness.c)，无需自己编写。工具会自动获取该版本源码、分析依赖、探测成本、运行两组 KLEE 并真实回放。

**Windows PowerShell，项目根目录：**

```powershell
Set-Location D:\klee_ODAllm
$RunDir = '.\evidence\libgit-env-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
powershell -NoProfile -ExecutionPolicy Bypass -File .\run_commit.ps1 `
  -Config .\examples\libgit2_unescape\experiment.json `
  -Output $RunDir `
  -Distribution Ubuntu-22.04 -LinuxUser root -PythonExecutable python
```

输出名包含时间，重跑时不会混入旧结果。**不要提前创建 `$RunDir` 目录。** 全程保持此 PowerShell 窗口打开。

## 7. 查看测试结果

**仍在同一个 PowerShell 窗口：**

```powershell
$r = Get-Content (Join-Path $RunDir 'summary.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$r.status
$r.fresh_model_requests
$r.groups.baseline.coverage
$r.groups.policy.coverage
$r.groups.baseline.total_charged_seconds
$r.groups.policy.total_charged_seconds
Get-Content (Join-Path $RunDir 'report.md') -Encoding UTF8
```

检查 `status` 为 `passed`，两组 `all_dependencies_real` 为 `true`。本机参考结果是**修改行覆盖两组均为 3/3**；该目标包装函数无分支，分支项为 0/0。耗时以本次报告为准。

该案例可能不触发 LLM：依赖未满足候选规则时保留真实实现，`fresh_model_requests` 为 0 是正常结果，也不能据此证明模型 API 已连通。覆盖率相同不代表环境失败。

## 常见问题

| 现象 | 处理 |
| --- | --- |
| `git` / `python` 找不到 | 检查安装时的 PATH 选项，再重新打开 PowerShell |
| WSL 安装报虚拟化错误 | 按系统提示启用硬件虚拟化，检查 Windows 是否满足 WSL 要求 |
| snapd 提示没有 systemd | 检查 `/etc/wsl.conf`，执行 `wsl --shutdown` 后重进 |
| 找不到 `clang-13` 等安装包 | 确认 Ubuntu 22.04 和软件源；必要时启用 Universe |
| KLEE 读不到 bitcode | 保持项目和输出位于 Windows 磁盘映射目录，避免系统 `/tmp` |
| 模型缺密钥 / 401 / 400 | 检查当前 Windows 窗口的配置、账户权限及接口参数 |
| 实验中途失败 | 查看 `$RunDir` 下的 `failure.json`、`logs/*.stderr` 和 `adoption.json` |

更换目标函数和驱动的要求见 [通用运行指南](../generic-runner.md)。
