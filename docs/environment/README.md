# 环境配置与首次运行指南

本文针对本仓库的 **KLEE + LLM 依赖摘要 Commit 测试初版**，从安装环境讲到真实回放和覆盖率检查。工具使用方法、驱动规范和研究边界见 [通用 Commit 运行指南](../generic-runner.md)。

建议第一次按顺序完成：

```text
选择运行方式 → 配好 Ubuntu / WSL → 安装 LLVM 与 KLEE
→ 配 Python → 无模型环境检查 → 配模型
→ 跑独立示例 → 看真实覆盖结果 → 换自己的仓库
```

已有环境时先检查版本和文件，缺什么再补什么，不必全部重装。

## 目录

1. [选一种运行方式](#1-选一种运行方式)
2. [版本与组件说明](#2-版本与组件说明)
3. [Windows 安装和检查 WSL](#3-windows-安装和检查-wsl)
4. [Ubuntu 安装编译依赖](#4-ubuntu-安装编译依赖)
5. [安装 KLEE 并检查运行库](#5-安装-klee-并检查运行库)
6. [获取代码和配置 Python](#6-获取代码和配置-python)
7. [不调用模型的环境冒烟检查](#7-不调用模型的环境冒烟检查)
8. [配置 LLM](#8-配置-llm)
9. [第一次运行通用 Commit 示例](#9-第一次运行通用-commit-示例)
10. [运行真实 libgit2 示例和旧版复现](#10-运行真实-libgit2-示例和旧版复现)
11. [换成自己的仓库与非默认工具路径](#11-换成自己的仓库与非默认工具路径)
12. [常见问题与定位顺序](#12-常见问题与定位顺序)
13. [保存环境快照与完成标准](#13-保存环境快照与完成标准)

## 1. 选一种运行方式

| 方式 | 代码放哪里 | 编译 / KLEE / 覆盖工具 | 模型请求 | 入口 |
| --- | --- | --- | --- | --- |
| A：Windows + WSL | Windows 本地磁盘，例如 `D:/klee_ODAllm` | WSL Ubuntu | Windows Python | `run_commit.ps1` |
| B：全部在 WSL | WSL 用户目录，例如 `~/research/klee_ODAllm` | WSL Ubuntu | WSL Python | `oda_commit.py run` |
| C：原生 Ubuntu | Ubuntu 用户目录 | Ubuntu | Ubuntu Python | `oda_commit.py run` |

**已有 Windows 项目目录时选 A；一直使用 Ubuntu 终端时选 B 或 C。** 方式 C 跳过第 3 节，其他 Linux 步骤相同。

方式 A 的 Windows 和 WSL 是两个 Python 环境：Windows 安装的包不会自动成为 WSL 的 Python 包，Windows 环境变量也不能假定会自动出现在 WSL 中。本文会在每组命令前标注执行位置。

当前模型通过远程兼容 API 调用，不要求在本机安装 CUDA 或训练模型。KLEE 和编译主要使用 CPU、内存和磁盘；运行器当前为每个 KLEE 进程设置 `--max-memory=2048`，这不是整个系统的内存上限。资源可先检查：

**Ubuntu / WSL：**

```bash
free -h
df -h .
```

## 2. 版本与组件说明

下面是 **2026-10-20 本机实际核对的组合**，不是对未来安装结果的版本锁：

| 组件 | 已验证版本 / 路径 | 用途 |
| --- | --- | --- |
| Ubuntu | 22.04.5 LTS，WSL 2 | 执行 Linux 工具 |
| Linux Python | 3.10.12 | 运行实验脚本；项目要求 Python 3.10+ |
| Clang | 13.0.1，`clang-13` | AST、LLVM bitcode、原生程序、覆盖率插桩 |
| LLVM | 13.0.1 | `opt-13`、`llvm-link-13`、`llvm-profdata-13`、`llvm-cov-13` |
| KLEE | 3.2，Snap revision 22 | 符号执行；本机显示基于 LLVM 13.0.1 |
| KLEE 命令 | `/snap/bin/klee` | 运行器默认位置 |
| KLEE 安装根 | `/snap/klee/current/usr/local` | 查找头文件及原生回放库 |
| Git | 本机 2.34.1 | 提取精确提交、父提交和 diff |
| CMake | 本机 3.22.1 | 旧 libgit2 固定案例的整库构建 |
| Python 第三方依赖 | `requirements.txt` 当前为 `openai>=1,<3` | 项目已有的兼容模型客户端 |

不要求 Git/CMake 补丁号和本机完全相同。**Clang、LLVM 工具、KLEE 所用 LLVM 的兼容性必须检查。** 先使用这里验证过的 13 系列，不要仅因为系统 `clang` 指向更新版本就替换命令中的 `clang-13`。

新通用入口默认用 KLEE libc；旧固定案例默认用 KLEE-uclibc。这些由脚本选择，不需要把操作系统 libc 手动替换掉。

KLEE 官方也提供其他安装方案；其 master 文档目前推荐的源码构建 LLVM 版本与本项目的已验证 Snap 组合不同。**本文优先复现本项目已有组合**，其他构建需重新检查，不把“安装了最新版”当作兼容性验证。[KLEE 官方安装入口](https://klee-se.org/getting-started/)

## 3. Windows 安装和检查 WSL

### 3.1 检查已有发行版

**Windows PowerShell：**

```powershell
wsl --version
wsl --status
wsl --list --verbose
```

找到需要使用的发行版名称，后面要逐字使用，例如 `Ubuntu-22.04`。`VERSION` 列应为 `2`。这里的 `VERSION=2` 指 WSL 2，不是 Ubuntu 版本。

已经有可用 Ubuntu 22.04 / WSL 2，可以跳到 3.3。没有安装时继续下一步。

### 3.2 安装 Ubuntu 22.04

**管理员 PowerShell，仅安装系统组件时需要管理员权限：**

```powershell
wsl --list --online
wsl --install -d Ubuntu-22.04
```

按提示重启 Windows，再启动发行版，完成 Linux 用户名和密码设置：

```powershell
wsl -d Ubuntu-22.04
```

登录后在 Ubuntu 里检查：

```bash
whoami
cat /etc/os-release
uname -m
```

记录 `whoami` 输出，后文称为“你的 Linux 用户名”。Linux 用户名可以和 Windows 用户名不同。普通用户执行 `sudo` 时输入的是 Linux 用户密码，输入时终端不显示字符是正常现象。

若已有发行版处于 WSL 1，仅在需要转换时执行：

```powershell
wsl --set-version Ubuntu-22.04 2
```

发行版列表或安装选项不可用时，先检查 Windows/WSL 是否满足官方安装条件；不要通过注销发行版来解决安装错误，注销会删除该发行版数据。[Microsoft WSL 安装说明](https://learn.microsoft.com/en-us/windows/wsl/install)

### 3.3 检查 systemd，供 snapd 使用

**Ubuntu / WSL：**

```bash
ps -p 1 -o comm=
systemctl is-system-running
```

PID 1 显示 `systemd` 即已启用。`systemctl` 显示 `degraded` 时，进一步查看具体失败服务，不要只因这一个词就重装 WSL：

```bash
systemctl --failed
```

只有尚未启用 systemd 时，编辑配置文件：

```bash
sudo nano /etc/wsl.conf
```

保留原文件其他设置，添加或合并下面的内容，已有 `[boot]` 段时在该段内设置，不重复创建：

```ini
[boot]
systemd=true
```

保存文件。**先保存其他 WSL 工作，再回到 Windows PowerShell：**

```powershell
wsl --shutdown
wsl -d Ubuntu-22.04
```

`wsl --shutdown` 会停止所有运行中的 WSL 发行版。重新进入后再次检查 PID 1。旧 WSL 不支持该设置时先执行 `wsl --update`，然后按提示重新启动；不要覆盖整个 `/etc/wsl.conf`。[Microsoft systemd 配置说明](https://learn.microsoft.com/en-us/windows/wsl/systemd)

本节配置由你按需执行；阅读指南不会自动修改系统设置。

## 4. Ubuntu 安装编译依赖

**Ubuntu / WSL，A/B/C 三种方式都需要：**

```bash
sudo apt-get update
sudo apt-get install -y \
  git build-essential cmake pkg-config ca-certificates curl \
  clang-13 llvm-13 libclang-common-13-dev \
  python3 python3-venv python3-pip \
  zlib1g-dev libssl-dev snapd
```

在本机 Ubuntu 22.04 软件源中，Clang 13 的 profile runtime 随 `libclang-common-13-dev` 提供；不要照搬其他发行版的 `libclang-rt-13-dev` 包名。实际运行库位于 `clang-13 -print-resource-dir` 输出目录下的 `lib/linux/`，第 7 节会验证能否链接。zlib/OpenSSL 开发包主要供 libgit2 等案例使用；你自己的仓库可能还需要其他开发包，由其构建依赖决定。

逐项检查，不只检查 `clang`：

```bash
git --version
cmake --version
python3 --version
clang-13 --version
opt-13 --version
llvm-link-13 --version
llvm-profdata-13 --version
llvm-cov-13 --version
```

确认上述 LLVM 工具主版本均为 13。`llvm-config-13` 可辅助查看，但运行本项目不依赖它：

```bash
command -v clang-13 opt-13 llvm-link-13 llvm-profdata-13 llvm-cov-13
```

若 Ubuntu 22.04 的软件源中找不到这些包，先确认系统版本和仓库配置，必要时启用该发行版的 Universe 仓库：

```bash
sudo apt-get install -y software-properties-common
sudo add-apt-repository universe
sudo apt-get update
```

然后重新执行缺失包的安装。这里没有要求你升级整套操作系统或修改全局 `update-alternatives`。

## 5. 安装 KLEE 并检查运行库

### 5.1 先检查 snapd

**Ubuntu / WSL：**

```bash
snap version
systemctl status snapd.socket --no-pager
```

若已安装 snapd 但 socket 未启动，可执行：

```bash
sudo systemctl enable --now snapd.socket
```

提示 “System has not been booted with systemd” 时回到 3.3，不要反复执行 `snap install`。

### 5.2 安装或检查 KLEE

先看是否已有可用安装：

```bash
snap list klee
```

尚未安装时执行：

```bash
sudo snap install klee
```

安装完成后：

```bash
/snap/bin/klee --version
snap list klee
```

检查 KLEE 输出中的 LLVM 版本。**`snap install` 安装的是当时仓库提供的版本，不能保证未来仍然是 3.2 / LLVM 13。** 若版本已变，不要假定旧 bitcode 仍能直接使用，应先完成第 7 节兼容性检查；当前代码还包含 LLVM 13 的命令选项。[KLEE Snap 发布页](https://snapcraft.io/klee)

使用完整路径是为了避免非交互 shell 缺少 `/snap/bin`。可选在当前终端设置：

```bash
export PATH="/snap/bin:$PATH"
```

运行器默认使用完整路径，即使 `klee` 短命令找不到，也不一定需要重装。

### 5.3 检查头文件和原生回放库

```bash
export KLEE_ROOT=/snap/klee/current/usr/local
test -f "$KLEE_ROOT/include/klee/klee.h" && echo 'KLEE header: OK'
test -f "$KLEE_ROOT/lib/libkleeRuntest.so" && echo 'Replay library: OK'
ls -l "$KLEE_ROOT/lib/libkleeRuntest.so"
```

两项 `OK` 都要出现：

- `klee.h` 用于编译符号输入入口。
- `libkleeRuntest.so` 让同一个入口在原生程序里读取具体 KTest 输入。

只有 KLEE 主程序而缺少头文件/回放库，还不足以运行完整流程。自编译安装根目录的调整见第 11 节。

## 6. 获取代码和配置 Python

### 6.1 方式 A：Windows 目录 + WSL 工具

**普通 Windows PowerShell：**

先确认 Windows 有 Git 和 Python 3.10+：

```powershell
git --version
python --version
```

若 `python` 不可用但 `py -3` 可用，下面创建虚拟环境那一步可改用 `py -3 -m venv .venv-win`。Windows Git/Python 可从各自官方安装入口获取，安装后重新打开终端：[Git for Windows](https://git-scm.com/downloads/win)、[Python Windows 发行版](https://www.python.org/downloads/windows/)。

下面用当前 Windows 用户的 `research` 目录举例，不要求必须有 D 盘。**已有克隆时直接把 `$ProjectRoot` 设置为现有目录，不重复克隆：**

```powershell
$ResearchRoot = Join-Path $env:USERPROFILE 'research'
New-Item -ItemType Directory -Force -Path $ResearchRoot | Out-Null
Set-Location $ResearchRoot
git clone https://github.com/gurenyian/klee_ODAllm.git
$ProjectRoot = Join-Path $ResearchRoot 'klee_ODAllm'
Set-Location $ProjectRoot
```

仓库如果为私有，需要当前 Git 账户拥有权限。不要把访问令牌写进仓库 URL 或配置文件；GitHub 网页能访问，不表示另一个操作系统里的 Git 自动拥有相同凭据。

创建独立 Windows 虚拟环境，不需要激活脚本：

```powershell
python -m venv .venv-win
$WinPython = Join-Path $ProjectRoot '.venv-win\Scripts\python.exe'
& $WinPython -m pip install --upgrade pip
& $WinPython -m pip install -r requirements.txt
& $WinPython -c "import sys, openai; print(sys.executable); print(openai.__version__)"
```

确认打印的是 `.venv-win` 内的 Python。后面将它通过 `-PythonExecutable` 传给运行器，可避免系统 Python/虚拟环境混用。

指定发行版和用户，**将示例用户名替换为 3.2 中 `whoami` 的实际输出**：

```powershell
$Distro = 'Ubuntu-22.04'
$LinuxUser = '你的Linux用户名'
wsl -d $Distro -u $LinuxUser -- python3 --version
wsl -d $Distro -u $LinuxUser -- /snap/bin/klee --version
$ProjectLinux = (& wsl -d $Distro -u $LinuxUser -- wslpath -a ($ProjectRoot.Replace('\','/'))).Trim()
$ProjectLinux
```

例如 `D:/klee_ODAllm` 对应 `/mnt/d/klee_ODAllm`。确认映射结果后进入 WSL，并在该目录继续 Linux 检查：

```powershell
wsl -d $Distro -u $LinuxUser
```

**Ubuntu / WSL，以下路径改成刚才 `$ProjectLinux` 的输出：**

```bash
cd /mnt/d/klee_ODAllm
python3 --version
```

方式 A 的模型阶段使用 Windows Python；Linux 编译/分析阶段目前主要用 Python 标准库。若还要从 Linux 执行全部流程，可以额外按 6.2 建立 Linux 虚拟环境。

运行器当前默认 Linux 用户为 `root`，这是本机验证时的配置。自己的安装建议显式传入所用用户名，避免不同用户的 PATH、Git 凭据和文件所有权混淆。

### 6.2 方式 B/C：整个流程使用 Linux Python

**Ubuntu / WSL：**

```bash
mkdir -p "$HOME/research"
cd "$HOME/research"
git clone https://github.com/gurenyian/klee_ODAllm.git
cd klee_ODAllm
python3 -m venv .venv-linux
. .venv-linux/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -c 'import sys, openai; print(sys.executable); print(openai.__version__)'
```

已有克隆时只需 `cd` 到该目录，再创建虚拟环境。Linux 克隆私有仓库需要 Linux Git 自己的认证设置；Windows Git 凭据不会因为使用 WSL 就自动共享。

新开终端后重新激活：

```bash
cd "$HOME/research/klee_ODAllm"
. .venv-linux/bin/activate
```

不要共用 `.venv-win` 和 `.venv-linux`，也不要在 Ubuntu 里运行 `.venv-win/Scripts/python.exe` 来执行编译/KLEE阶段。方式 B/C 不需要 Windows 的 PowerShell 运行器。

### 6.3 路径与输出目录注意事项

- 方式 A 的工程应放在 WSL 能映射的 Windows 本地磁盘；下面的 PowerShell 运行器针对这种布局验证。
- 方式 B/C 可放 Linux 用户目录，通常更适合大量 Linux 小文件操作；全部阶段都在 Linux 执行。
- **使用 Snap KLEE 时，不把工程、bitcode 或实验输出放到系统 `/tmp`。** Snap 的 `/tmp` 视图可能与宿主不同，编译器看到的文件未必能被 KLEE 读到。本文使用项目内被 Git 忽略的 `evidence/`。
- 通用入口 `--output` 必须是新目录；别先手动创建该输出目录。它的父目录可以存在。
- 环境变量 `ODA_WORK_ROOT` 用于旧固定案例的构建根目录；它不会改变通用入口 `--output` 的位置。

## 7. 不调用模型的环境冒烟检查

这一节直接验证：**Clang 编译 → KLEE 生成 KTest → 原生真实回放 → LLVM 覆盖率**。不请求 LLM，也不下载被测仓库；适合先排除底层环境问题。

### 7.1 创建一个很小的符号程序

**Ubuntu / WSL，先 `cd` 到本仓库根目录。以下命令在同一个 shell 依次执行：**

```bash
export KLEE_ROOT=/snap/klee/current/usr/local
mkdir -p evidence
SMOKE_DIR=$(mktemp -d "$PWD/evidence/environment-smoke.XXXXXX")
cat > "$SMOKE_DIR/smoke.c" <<'C'
#include "oda_harness.h"

int main(void)
{
    unsigned char input;
    int result;
    klee_make_symbolic(&input, sizeof(input), "input");
    klee_assume(input <= 2);
    if (input == 2)
        result = 100;
    else
        result = 10;
    oda_observe(&result, sizeof(result));
    return 0;
}
C
printf 'Smoke directory: %s\n' "$SMOKE_DIR"
```

这里 `SMOKE_DIR` 是本次检查的独立目录，和正式实验无关。

### 7.2 编译 bitcode 并运行 KLEE

```bash
clang-13 -O0 -g -emit-llvm -c -Xclang -disable-O0-optnone \
  -I"$PWD/include" -I"$KLEE_ROOT/include" \
  "$SMOKE_DIR/smoke.c" -o "$SMOKE_DIR/smoke.bc"

/snap/bin/klee --libc=klee --max-time=10s \
  --output-dir="$SMOKE_DIR/klee-out" "$SMOKE_DIR/smoke.bc"

find "$SMOKE_DIR/klee-out" -maxdepth 1 -name '*.ktest' -print
find "$SMOKE_DIR/klee-out" -maxdepth 1 -name '*.err' -print
```

预期有 `.ktest`，并且没有 `.err`。本机这个小程序完成了两条路径。此时只能说明符号执行能工作，还需要继续原生回放。

### 7.3 编译真实原生程序并回放全部输入

```bash
clang-13 -O0 -g -DODA_NATIVE \
  -fprofile-instr-generate -fcoverage-mapping \
  -I"$PWD/include" -I"$KLEE_ROOT/include" \
  "$SMOKE_DIR/smoke.c" \
  -L"$KLEE_ROOT/lib" -Wl,-rpath,"$KLEE_ROOT/lib" -lkleeRuntest \
  -o "$SMOKE_DIR/smoke-native"

for test_file in "$SMOKE_DIR"/klee-out/*.ktest; do
  KTEST_FILE="$test_file" \
  LLVM_PROFILE_FILE="$SMOKE_DIR/replay-%p.profraw" \
  "$SMOKE_DIR/smoke-native" || break
done

find "$SMOKE_DIR" -maxdepth 1 -name '*.profraw' -print
```

每次回放应输出 `ODA:` 开头的一行，且没有 `KLEE_RUN_TEST_ERROR`。十六进制数值随整数表示方式和字节序而异，不必把输出文本写死为某一平台的字节顺序。出现回放错误时先修复错误，再重新使用新冒烟目录检查，不把残留 profile 当成本次全部成功的证据。

### 7.4 合并并读取覆盖率

```bash
llvm-profdata-13 merge -sparse "$SMOKE_DIR"/*.profraw \
  -o "$SMOKE_DIR/coverage.profdata"

llvm-cov-13 report "$SMOKE_DIR/smoke-native" \
  -instr-profile="$SMOKE_DIR/coverage.profdata"

llvm-cov-13 show "$SMOKE_DIR/smoke-native" \
  -instr-profile="$SMOKE_DIR/coverage.profdata" \
  -show-line-counts-or-regions -show-branches=count
```

能看到 `smoke.c` 的执行次数和条件两侧覆盖后，底层链条才算通过。该检查不会改动被测项目源码。

### 7.5 运行项目回归检查

仍在仓库根目录：

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

2026-10-20 已验证 18 项检查通过，包含真正执行 KLEE/原生回放的集成检查，也包含错误摘要、函数体逃逸和模型来源被改动的拒绝检查。

**查看输出中的 `skipped`。** 如果 KLEE 或 `clang-13` 不在测试识别的位置，部分集成测试会跳过；只有跳过后的 `OK` 不能证明环境完整。测试类当前按 `/snap/bin/klee` 和 `clang-13` 判断是否执行，因此自编译路径需要另外完成上述冒烟检查。

## 8. 配置 LLM

### 8.1 在哪个系统配置

| 运行方法 | 配置放哪里 |
| --- | --- |
| `run_commit.ps1` / `run_int64.ps1` | Windows 环境变量或仓库本地配置文件；请求由 Windows Python 发出 |
| Ubuntu 中执行 `oda_commit.py run` | 当前 Ubuntu shell 的环境变量或同一克隆的本地配置文件 |
| 分阶段混合运行 | 在执行 `summarize` 的那一边配置 |

没有候选依赖时，通用入口不会请求模型，也不要求 API key。因此，跑一个“无需摘要”的案例成功，不等于已经检查了模型接口。

### 8.2 环境变量方式

**Windows PowerShell，方式 A：**

```powershell
$env:ODA_LLM_API_KEY = '<填写自己的密钥>'
$env:ODA_LLM_MODEL = '<服务实际支持的模型名>'
$env:ODA_LLM_BASE_URL = '<服务提供的兼容接口基础地址>'
```

**Ubuntu / WSL，方式 B/C：**

```bash
export ODA_LLM_API_KEY='<填写自己的密钥>'
export ODA_LLM_MODEL='<服务实际支持的模型名>'
export ODA_LLM_BASE_URL='<服务提供的兼容接口基础地址>'
```

尖括号中的内容必须替换。`BASE_URL` 按服务文档填写；通常应是基础地址而非完整 `/chat/completions` 请求路径，是否带 `/v1` 取决于服务。省略该变量时 SDK 使用其默认服务，不代表自动使用你之前配置过的其他提供商。

以上仅在当前终端及其子进程生效。新开终端时重新设置，或采用下面的本地配置方式；不要把真实密钥提交到仓库。

### 8.3 本地配置文件方式

仓库已有空白样例，不包含真实凭据。

**Windows PowerShell：**

```powershell
Copy-Item .\llm_integration\local_llm_config.example.py `
  .\llm_integration\local_llm_config.py
notepad .\llm_integration\local_llm_config.py
```

**Ubuntu / WSL：**

```bash
cp llm_integration/local_llm_config.example.py llm_integration/local_llm_config.py
nano llm_integration/local_llm_config.py
```

填写样例中的三个字符串即可：

```python
ODA_LLM_API_KEY = "<自己的密钥>"
ODA_LLM_MODEL = "<模型名>"
ODA_LLM_BASE_URL = "<兼容基础地址>"
```

已有本地配置时直接编辑，不执行覆盖复制。该文件已被 Git 忽略，可以确认：

```bash
git check-ignore llm_integration/local_llm_config.py
```

客户端优先读取环境变量，再回退到本地文件；API key 还兼容 `OPENAI_API_KEY`。若修改文件后仍连到旧服务，先检查当前终端是否设置了优先级更高的环境变量，不要打印真实密钥来排查。

### 8.4 只检查配置是否读到，不请求模型

**Windows PowerShell，仓库根目录，使用 6.1 的 `$WinPython`：**

```powershell
& $WinPython -c "from llm_integration.llm_client import load_llm_config_from_env; c=load_llm_config_from_env(); print('key configured:', bool(c.api_key)); print('model:', c.model); print('custom base URL:', bool(c.base_url))"
```

**Ubuntu / WSL，已激活 Linux 虚拟环境：**

```bash
python -c 'from llm_integration.llm_client import load_llm_config_from_env; c=load_llm_config_from_env(); print("key configured:", bool(c.api_key)); print("model:", c.model); print("custom base URL:", bool(c.base_url))'
```

此检查不输出密钥、不消耗模型调用，**也不能证明网络、余额或模型权限可用**。真实接口检查使用第 9 节的独立案例，保留正常模型回执，而不另发一条无研究用途的测试请求。

### 8.5 当前接口需要支持什么

通用入口实际请求 `chat.completions`，使用 JSON 输出要求 `response_format={"type":"json_object"}`，并设置 `temperature=0`、`max_tokens=3500`，单次调用超时不超过 120 秒且受剩余实验预算限制，SDK 自动重试关闭。

这些生成参数当前由通用入口固定；样例中的温度、token、超时配置字段不代表都能覆盖它们。旧固定案例有自己的参数和两轮请求逻辑。

提供商/模型必须接受当前请求参数。不接受 JSON 模式、`temperature` 或 `max_tokens` 导致的 400，属于接口适配问题，不应通过反复重装 LLVM 解决。当前通用入口不会自动改走其他 API。请求模型名称与服务返回标识分别保存在回执中。

## 9. 第一次运行通用 Commit 示例

先使用独立小型 C 仓库，避免把“模型接口、基础工具、复杂项目构建”问题混在一起。创建器生成带两个提交的真实 Git 仓库及配置。

### 9.1 方式 A：Windows + WSL 一键运行

回到 6.1 的 **Windows PowerShell**，恢复自己的变量；如果仍是同一窗口，原变量已存在：

```powershell
$ProjectRoot = 'D:\klee_ODAllm'  # 改成你的实际克隆路径
Set-Location $ProjectRoot
$Distro = 'Ubuntu-22.04'
$LinuxUser = '你的Linux用户名'
$WinPython = Join-Path $ProjectRoot '.venv-win\Scripts\python.exe'
$ProjectLinux = (& wsl -d $Distro -u $LinuxUser -- wslpath -a ($ProjectRoot.Replace('\','/'))).Trim()
```

先在 **WSL Python** 创建演示配置，这样配置里的本地仓库路径和驱动路径是 Linux 可用路径：

```powershell
wsl -d $Distro -u $LinuxUser -- python3 `
  "$ProjectLinux/examples/simple_commit/create_demo.py" `
  --directory "$ProjectLinux/evidence/setup-demo-project"
```

创建器打印 `setup-demo-project.json` 的位置。然后执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\run_commit.ps1 `
  -Config .\evidence\setup-demo-project.json `
  -Output .\evidence\setup-demo-run01 `
  -Distribution $Distro -LinuxUser $LinuxUser `
  -PythonExecutable $WinPython
```

`ExecutionPolicy Bypass` 仅用于这个 PowerShell 进程，不修改系统永久策略。三个阶段分别为：WSL `prepare` → Windows `summarize` → WSL `finish`。

再次实验时可继续使用同一演示配置，但 `-Output` 换成 `setup-demo-run02`。需要重建演示仓库时，`--directory` 也换一个新名字；不要删除旧证据来制造“新运行”。

### 9.2 方式 B/C：全部在 Ubuntu 运行

**Ubuntu / WSL，已激活 Linux 虚拟环境并完成模型配置：**

```bash
python examples/simple_commit/create_demo.py \
  --directory evidence/setup-demo-project

python oda_commit.py run \
  --config evidence/setup-demo-project.json \
  --output evidence/setup-demo-run01
```

### 9.3 查看成功标准和结果

**Windows PowerShell：**

```powershell
$result = Get-Content .\evidence\setup-demo-run01\summary.json -Raw -Encoding UTF8 | ConvertFrom-Json
$result.status
$result.fresh_model_requests
$result.adopted_summaries
$result.groups.baseline.coverage
$result.groups.policy.coverage
$result.groups.baseline.total_charged_seconds
$result.groups.policy.total_charged_seconds
```

**Ubuntu / WSL：**

```bash
python -m json.tool evidence/setup-demo-run01/summary.json
cat evidence/setup-demo-run01/report.md
```

应核对：

- 顶层 `status` 为 `passed`，两组有效且未超预算。
- 两组 `coverage.all_dependencies_real` 为 `true`。
- `changed_lines_total` 大于 0，报告包含真实修改区域覆盖和总计费耗时。
- 模型被调用时，`llm/*/receipt.json` 保存 `fresh_request`、响应 ID、请求/返回模型名、token 与耗时。模型失败则查看 `failure`，不能仅凭“最终保留真实实现”判断模型请求成功。

摘要可能采用，也可能因成本/行为检查被拒绝。工具有可能在成本未达阈值时不请求模型；先看 `selection.json`。**没有提升覆盖率不等于环境配置失败。** `passed` 说明本次流程完整，不是正确性证明或论文效果结论。

该独立示例用于接通模型和全流程；真实模型摘要通过检查的已运行记录见 [初版验证记录](../../fixtures/generic-v1-20261020/README.md)。

### 9.4 分阶段与恢复

需要查看中间结果时，在 Linux 分阶段运行：

```bash
python oda_commit.py prepare --config evidence/setup-demo-project.json --output evidence/setup-staged
python oda_commit.py summarize --output evidence/setup-staged
python oda_commit.py finish --output evidence/setup-staged
```

`prepare` 成功后缺模型配置，可以配置后继续 `summarize`。编译或原始探测失败时先处理失败原因，再使用新输出目录重新开始。通用入口不是所有阶段均可任意重跑的恢复系统。

方式 A 要在 Windows 执行 `summarize`，输出参数用 Windows 路径；`prepare/finish` 使用指向同一目录的 Linux 路径。Windows 运行模型阶段时传 `.venv-win` 的 Python。

## 10. 运行真实 libgit2 示例和旧版复现

### 10.1 通用入口的真实 libgit2 案例

**Windows PowerShell：**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\run_commit.ps1 `
  -Config .\examples\libgit2_unescape\experiment.json `
  -Output .\evidence\setup-libgit-run01 `
  -Distribution $Distro -LinuxUser $LinuxUser `
  -PythonExecutable $WinPython
```

**Ubuntu / WSL：**

```bash
python oda_commit.py run \
  --config examples/libgit2_unescape/experiment.json \
  --output evidence/setup-libgit-run01
```

会从公开 libgit2 仓库获取精确提交及父提交，使用配置中的两份完整翻译单元和驱动。网络、Git、头文件和原生链接都要可用。该驱动的输入域为 8 字节，和旧固定实验的 12 字节域不同。

当前实测该叶依赖成本较低，自动策略没有请求摘要，两组修改行覆盖均为 3/3；你机器的计时可能不同。不把它当作必然触发模型的接口测试。

### 10.2 原有整数解析案例：无 API key 的缓存复现

**Windows PowerShell：**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\run_int64.ps1 `
  -RunName setup-int64-cached01 `
  -Distribution $Distro -LinuxUser $LinuxUser `
  -PythonExecutable $WinPython
```

这会复用历史模型原始输出，但重新构建、运行 KLEE、核验候选、真实回放和计算覆盖。它需要网络下载完整源码归档，也需要 CMake/zlib/OpenSSL 等构建依赖；没有新 API 请求不等于无需编译环境。

若明确要重新调用模型，再加 `-FreshLlm`。固定复现入口保持原案例和候选；要指定新 commit 使用通用入口。两类入口的完整用法见 [主 README](../../README.md)。

## 11. 换成自己的仓库与非默认工具路径

环境通过后，准备自己的 `experiment.json`、合法驱动、源文件列表和编译选项，按 [通用运行指南](../generic-runner.md) 配置。需要区分：

- LLVM/KLEE 安装不完整是环境问题。
- 自己仓库缺生成头文件、源文件、链接库或初始化是项目适配问题。
- 模型超时或摘要不合格是模型/策略结果，不应默认为安装失败。

### 11.1 非 Snap KLEE

假设自己的安装根目录为 `/opt/klee`，实际存在 `bin/klee`、`include/klee/klee.h` 和 `lib/libkleeRuntest.so`：

```bash
export ODA_KLEE_BIN=/opt/klee/bin/klee
export ODA_KLEE_ROOT=/opt/klee
"$ODA_KLEE_BIN" --version
test -f "$ODA_KLEE_ROOT/include/klee/klee.h"
test -f "$ODA_KLEE_ROOT/lib/libkleeRuntest.so"
```

`ODA_KLEE_ROOT` 指安装前缀，不是源码目录，也不是 `include` 子目录。把第 7 节 `KLEE_ROOT` 和 KLEE 命令改为实际位置后重新检查。

方式 A 的这两个变量必须设置在 **WSL 编译/运行阶段的环境** 中；只在 Windows PowerShell `export`/赋值，不能保证运行器的 WSL 子进程收到它们。通用入口更明确的方式是在 JSON 里填写：

```json
{
  "klee": "/opt/klee/bin/klee",
  "klee_root": "/opt/klee",
  "clang": "clang-13",
  "opt": "opt-13",
  "llvm_link": "llvm-link-13",
  "llvm_profdata": "llvm-profdata-13",
  "llvm_cov": "llvm-cov-13"
}
```

这些字段是添加到完整实验配置中的可选覆盖，不是可独立运行的完整配置。自编译 KLEE/Docker 并非本项目已验证的即插即用路线；容器还需要额外的命令与路径适配，不能仅把 `klee` 改成 `docker`。

### 11.2 旧固定案例构建目录

旧入口可以在 Linux 端设置持久目录：

```bash
export ODA_WORK_ROOT="$HOME/klee-odallm-work"
```

这既避免 `/tmp` 清理，也避免 Snap 的临时目录可见性问题。方式 A 中需要确保该变量在运行旧入口的 WSL 非交互进程里生效；新通用入口直接使用 `--output`，不读取它来改输出路径。

## 12. 常见问题与定位顺序

### 12.1 建议按这个顺序排查

```text
确认当前是 PowerShell 还是 Ubuntu
→ 检查具体 Python / 发行版 / Linux 用户
→ 检查 clang-13 和 LLVM13 工具
→ 检查 KLEE 版本、头文件和回放库
→ 第7节无模型冒烟
→ 模型配置读取
→ 独立小仓库全流程
→ 自己项目的构建、驱动和策略问题
```

通用实验失败先读对应输出目录：

```text
failure.json               哪个阶段及异常类别
logs/*.stderr              编译、链接、KLEE、回放的具体信息
commands.jsonl             真正执行的命令、退出码及耗时
klee/*.json                超时、错误文件、外部调用等
selection.json             为什么请求或不请求模型
llm/*/receipt.json         模型请求是否成功
adoption.json              为什么采用或拒绝摘要
summary.json               两组是否完成、真实覆盖及预算
```

### 12.2 常见错误表

| 现象 | 常见原因 | 处理方式 |
| --- | --- | --- |
| 找不到 `Ubuntu-22.04` | 发行版实际名不同或未安装 | `wsl -l -v`，把实际名传给 `-Distribution` |
| 指定 Linux 用户不存在 | 把示例用户名当成真实用户名 | 进入该发行版用 `whoami` 确认；更新 `-LinuxUser` |
| snapd socket 不存在 / 无 systemd | WSL 服务管理尚未启用 | 第 3.3 节检查 PID1、合并 wsl.conf 并重启 |
| `klee: command not found` | `/snap/bin` 不在 PATH | 先试 `/snap/bin/klee --version`，不急着重装 |
| 缺 `klee/klee.h` | 安装根错误或开发文件不完整 | 检查 `KLEE_ROOT/include/klee/klee.h` |
| `Invalid record` / `Opaque pointers...` | bitcode 与 KLEE LLVM 版本不兼容 | 对照 `klee --version`，统一实际 Clang/LLVM 工具版本 |
| 缺 `libclang_rt.profile` | Clang profile runtime 缺失或资源目录不对 | Ubuntu 22.04 检查 `libclang-common-13-dev` 及 `clang-13 -print-resource-dir`；其他发行版查对应包 |
| 运行时缺 `libkleeRuntest.so` | 安装根、库文件或动态库搜索路径不对 | 检查 `ldd <原生程序>`；本运行器正常会设置 rpath |
| KLEE 打不开刚编译的 bitcode | 放在 Snap 看不到的 `/tmp`、路径映射不对或权限问题 | 使用项目 `evidence/`，查看命令里的真实绝对路径 |
| `ModuleNotFoundError: openai` | 包装进了另一个 Python | 用实际运行器的 `-PythonExecutable` 执行 `-m pip install -r requirements.txt` |
| 虚拟环境创建失败、缺 ensurepip | Linux venv 包缺失 | 安装 `python3-venv`，再创建新 Linux 虚拟环境 |
| `Missing env: ODA_LLM_API_KEY` | 当前模型进程没有读到配置 | 检查运行模式与配置位置，第 8.4 节仅检查是否配置 |
| 模型 401 / 403 | 密钥、账户或模型权限问题 | 在提供商处确认权限；不把密钥贴进 issue |
| 模型 404 / 400 | 模型名、基础 URL、JSON模式或请求参数不兼容 | 对照第 8.5 节和服务接口，查看回执类别 |
| `Use a new --output directory` | 已有同名输出，工具防止混入旧证据 | 改新输出名；不要先创建输出目录 |
| Windows 配置在 Linux 中找不到 `D:\...` | 用 Windows Python 生成了含 Windows 绝对路径的演示配置 | 在 WSL 重新创建配置，或按第 9.1 节操作 |
| 没有 `ODA:`、`invalid klee_assume`、KTest对象不匹配 | 驱动的回放协议、约束或初始化有问题 | 检查 KTest 名称/大小和驱动；不忽略回放错误 |
| 目标没有修改行 / 没有可执行修改行 | 指错函数、提交或只有删除/声明修改 | 检查 `target_file`、目标定义和 commit diff |
| 未解析符号 / 缺头文件 / 重复 main | 源文件列表、包含路径、生成步骤或入口配置不完整 | 修正 `sources/cflags/ldflags/harness`，并读具体链接日志 |
| 摘要没有采用 | 成本无收益、超时、未知行为或观察不一致 | 查看 `adoption.json`，这通常是正常回退 |
| 顶层 `incomplete` | 某组失败、超预算或发现最终摘要不一致 | 读该组 `reason` 和日志，不将残缺结果作为成功覆盖 |

### 12.3 网络与代理

先在真正发起网络请求的那一侧检查连接：方式 A 的模型请求在 Windows，远程源码获取在 WSL；方式 B/C 两者均在 Ubuntu。

WSL 获取公开源码可先检查：

```bash
git ls-remote https://github.com/libgit2/libgit2.git HEAD
```

能访问 GitHub 不代表能访问模型服务，反之亦然。模型请求失败时查看真实请求回执，而不是根据网页能否打开推断 API 权限。

若出现 WSL 的 “localhost 代理配置未镜像 / NAT 模式不支持 localhost” 提示，不代表每个实验都必然失败。WSL 中 `127.0.0.1` 不应被无条件当作 Windows 代理地址；应按你实际 WSL 网络模式和代理软件支持配置可达地址。本文不自动更改网络模式，也不关闭证书验证。[Microsoft WSL 网络说明](https://learn.microsoft.com/en-us/windows/wsl/networking)

不要公开粘贴带凭据的代理 URL、完整环境变量或 API key。收集日志时保留错误类别、工具版本和脱敏后的命令即可。

## 13. 保存环境快照与完成标准

**Ubuntu / WSL，仓库根目录：**

```bash
mkdir -p evidence/environment-record
{
  cat /etc/os-release
  uname -m
  python3 --version
  git --version
  cmake --version
  clang-13 --version
  opt-13 --version
  llvm-link-13 --version
  llvm-profdata-13 --version
  llvm-cov-13 --version
  /snap/bin/klee --version
  snap list klee
} > evidence/environment-record/tool-versions.txt 2>&1
```

使用 Linux 模型虚拟环境时，再记录该虚拟环境的包版本：

```bash
python -m pip list --format=freeze > evidence/environment-record/python-packages.txt
```

**Windows PowerShell，使用 Windows 模型虚拟环境时：**

```powershell
& $WinPython -m pip list --format=freeze |
  Set-Content -Encoding UTF8 .\evidence\environment-record\windows-python-packages.txt
```

`evidence/` 已被 Git 忽略；不要在环境快照中记录密钥。该记录用于解释实验版本，不会冻结 Snap 更新或自动锁定 Python 依赖。

当以下检查均完成时，可以认为本项目基础环境已配通：

1. 实际运行用户能执行 Clang/LLVM 与 KLEE，头文件和回放库存在。
2. 无模型冒烟生成 KTest、原生回放无错误，并导出 LLVM 覆盖率。
3. 回归测试没有因缺基础组件而跳过关键集成检查。
4. 独立 Commit 案例两组真实回放完成，有明确覆盖指标和成本报告。
5. 需要摘要的案例有真实模型成功回执；检查采用或拒绝原因，而不强制“必须采用”。

安装命令返回成功只是其中一步。以后换仓库时，继续按该仓库的构建依赖和真实输入前提补配置；不需要为了每个新 commit 重新安装整套环境。
