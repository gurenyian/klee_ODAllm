# 新设备环境配置

当前主流程见 [离线摘要与检查点](../offline-workflow.md)。本环境不依赖原机器的 `/home/codexklee`、D 盘、Snap 或构建缓存。

## 支持范围与安装

验证基线：x86_64 Ubuntu 22.04，或 Windows WSL2 Ubuntu 22.04；Python 3.10+、Clang/LLVM 13、KLEE 3.2、Z3。原生 Windows、macOS、ARM 未验证，可使用兼容 Linux 虚拟机；不同架构不能直接复制二进制。

Windows 首次安装 WSL，在管理员 PowerShell 执行：

```powershell
wsl --install -d Ubuntu-22.04
```

按系统提示重启并初始化用户。后续在 Ubuntu 终端操作，建议将活跃源码和构建放在 Linux 用户目录。

使用本次源码包时，解压后进入目录并直接运行安装脚本；不需要先从 GitHub 克隆。

```bash
git clone https://github.com/gurenyian/klee_ODAllm.git
cd klee_ODAllm
bash tools/setup.sh --system-deps
source "$HOME/.local/share/klee-odallm/env.sh"
python tools/doctor.py
```

`--system-deps` 通过 apt 安装依赖，需要 sudo；已有系统依赖时省略。可选择独立目录：

```bash
bash tools/setup.sh --prefix "$HOME/oda-runtime" --jobs 2
source "$HOME/oda-runtime/env.sh"
```

脚本固定 KLEE commit，依次应用 `klee-v3.2-online-c-complete.patch`、`klee-v3.2-entry-checkpoint.patch`、`klee-v3.2-entry-contract.patch`、`klee-v3.2-live-entry.patch`。它们提供加载、保存状态、入口条件导出，以及首个候选入口导出后暂停的能力，不启动旧在线模型请求钩子。补丁变化时建立新的构建目录；发现托管源码被编辑则停止，不覆盖。相同版本重复安装可复用编译产物。

安装包括独立 venv、KLEE、匹配头文件、KLEE libc 和 `libkleeRuntest`。运行使用 `--libc=klee`，不额外构建 POSIX runtime、uClibc 或 C++ runtime，不承诺完整系统 API 兼容。构建选项依据 [上游 v3.2 CMake 配置](https://github.com/klee/klee/blob/v3.2/CMakeLists.txt)。

每个新 shell 重新加载 `env.sh`，它设置 `ODA_KLEE_BIN`、`ODA_KLEE_ROOT`、`ODA_CLANG` 和检查点测试所需的 `ODA_CHECKPOINT_KLEE_BIN` / `ODA_CHECKPOINT_KLEE_SRC`。文件含当前安装路径，迁移后应重新安装，不能直接使用旧路径。

安装需要网络获取 Git/apt/Python 依赖。“离线摘要”不表示无需网络安装或模型服务。严格离线设备需预备完整依赖和本地模型端点，当前脚本不打包这些缓存。

## 模型配置

在运行实验的 Linux shell 设置：

```bash
read -rsp 'Model API key: ' ODA_LLM_API_KEY; echo
export ODA_LLM_API_KEY
export ODA_LLM_MODEL='your-model-name'
# 使用兼容服务时才设置：
export ODA_LLM_BASE_URL='https://your-provider.example/v1'
python tools/doctor.py --require-model
```

也可复制 `llm_integration/local_llm_config.example.py` 为同目录的 `local_llm_config.py` 后填写，真实文件被 Git 忽略。自检检查配置可解析，不发送请求，也不显示密钥；API 连通性和模型能力需要实际请求验证。

## 准备目标项目

仓库必须停在所选完整 commit 并包含父提交；编译数据库和对象文件来自该版本。支持 CMake 的项目可按项目要求配置，例如：

```bash
cmake -S /path/to/repo -B /path/to/build \
  -DCMAKE_C_COMPILER=clang-13 -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
cmake --build /path/to/build --parallel 2
```

线程、TLS、第三方库和初始化须遵循目标项目要求。编译成功不代表 KLEE 可以模拟所有外部行为。额外链接选项用 `--ldflag=-lfoo`，必要时用 `--sources` 指定经确认的闭包。自动 harness 需要真实构造依据，不能任意符号化未知复杂对象。

## 验证与排错

```bash
python tools/doctor.py --json
python -m unittest discover -s tests -p 'test_klee_entry_checkpoint.py' -v
python -m unittest discover -s tests -p 'test_portable_offline.py' -v
python -m unittest discover -s tests -p 'test_online_direct_link.py' -v
python -m unittest discover -s tests -p 'test_offline_checkpoint_pipeline.py' -v
```

检查点测试必须实际执行而非 skipped：首轮旧函数触发错误，第二轮新函数使用保存的约束和内存通过，前缀只出现一次。不需要 API 密钥。

| 问题 | 处理 |
| --- | --- |
| 不识别 `--oda-checkpoint-function` 或 `--oda-checkpoint-pause-at-entry` | 当前 KLEE 缺补丁；重建并加载新 `env.sh` |
| 找不到头文件或 `libkleeRuntest` | 检查 `ODA_KLEE_ROOT` 是否指向同一安装的 runtime |
| bitcode/LLVM 版本错误 | 编译、链接、运行和覆盖工具统一 LLVM 13 |
| 检查点候选数不是 1 | 指定 `--focus-candidate`，或显式 `--restart-from-entry` |
| 可变参数或替换全局无法映射 | 当前恢复能力有限，可用重启模式，不能假装已恢复 |
| 编译对象缺失、过期 | 在固定提交重新生成数据库并构建 |
| 外部调用或内存错误 | 查看该轮 `.err`、query 和原代码回放 |

脚本不会递归删除用户源码或实验目录。运行和报告说明见 [当前流程](../offline-workflow.md)。

结构化摘要还要求真实内存范围查询：setup.sh 现自动应用 tools/patch_klee_memory_domain.py 并将其纳入构建哈希。只更新 Python 而未重建 KLEE，不足以启用此能力。验证记录：evidence/runtime-domain-binding-20261119/。
