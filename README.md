# KLEE + LLM 按需依赖摘要

核心目标：在有限总预算内，用按需摘要减少 KLEE 路径爆炸和求解开销，提高真实改动区域的测试覆盖。摘要保留必要输入输出和简单内存效果；复杂效果保留真实调用或明确拒绝。

**当前实验入口仅允许离线版本：独立入口探测结束 → LLM 生成关系摘要 → 验证并直接链接 → 主 KLEE 运行 → 进程结束后反馈修复 → 新进程运行下一轮 → 原代码回放。** 在线生成和同进程热加载参数会报错，不自动切换模式。用户已确认保留独立入口探测，它不是正式测试进程中的参数接入。详见 [实验模式与版本约定](AGENTS.md)。不保证所有函数适配或所有实验加速。

## 新设备安装

运行基线：**x86_64 Ubuntu 22.04 / Windows WSL2 Ubuntu 22.04**、Python 3.10+、LLVM 13 和项目补丁版 KLEE 3.2。其他设备可使用兼容 Linux 虚拟机；原生 Windows、macOS、ARM 尚未验证。

在 Linux/WSL 终端执行：

也可使用本次交付的源码 ZIP：解压后进入目录，从 `bash tools/setup.sh` 开始；未推送的本地修改不会出现在 GitHub 克隆中。

```bash
git clone https://github.com/gurenyian/klee_ODAllm.git
cd klee_ODAllm
bash tools/setup.sh --system-deps
source "$HOME/.local/share/klee-odallm/env.sh"
python tools/doctor.py
```

安装固定 KLEE commit `92ee8201a050184aacaaeef645ade491f5c93c41`，依次应用在线加载、入口检查点、入口条件导出和运行途中暂停补丁，并安装独立 Python 环境、头文件和回放库。无需 Snap 或原作者机器路径。可用 `--prefix /path/to/install --jobs 2` 配置；系统包安装需要 sudo，项目运行不需要。

模型设置、Windows 操作和完整检查步骤见 **[环境配置](docs/environment/README.md)**。

## 运行实验

为目标项目的固定 commit 生成 `compile_commands.json` 并完成构建。设置 `ODA_LLM_API_KEY`、`ODA_LLM_MODEL`，需要时设置 `ODA_LLM_BASE_URL`；配置在运行命令所在的 Linux shell 生效，密钥不提交 Git。

```bash
python tools/doctor.py --require-model
python run_offline.py \
  --repo /path/to/repo --commit FULL_SHA \
  --compile-commands /path/to/build/compile_commands.json \
  --target-file src/target.c --target changed_function \
  --focus-candidate src/dependency.c::dependency_function \
  --output /path/to/new-run --budget 300
```

默认最多三轮，每轮从 Harness 启动新的 KLEE 进程；生成和验证在该轮进程启动前完成。`--restart-from-entry` 仅为兼容旧命令保留，现已是默认行为。`--focus-candidate` 不绕过候选筛选。

实验前确认实际入口、工具版本/指纹、Commit、Harness、预算和修复轮数。模式记录写入输出目录旁的 `*.execution-mode.json`，最终 `report.json` 同时保留 `execution_mode` 与 `tool_version`。批处理与单次运行共用模式校验，含在线配置的批次在任何案例启动前整体报错。历史在线结果不能作为离线结果。

“全部依赖”指收集编译链接所需的依赖闭包。外层直接调用是摘要站点，深层源码提供效果上下文，其余函数保留原实现。第一轮选择使用静态相关性，后续才有实测求解成本。详情见 **[当前流程说明](docs/offline-workflow.md)**。

## 无 API 冒烟检查

```bash
python -m unittest discover -s tests -p 'test_portable_offline.py' -v
python -m unittest discover -s tests -p 'test_offline_restart_order.py' -v
python -m unittest discover -s tests -p 'test_online_direct_link.py' -v
```

先加载安装生成的 `env.sh`。这些测试检查模式隔离和离线实现，不代表已获得真实项目覆盖提升。名称含 `offline_checkpoint` 的旧测试实际覆盖历史在线检查点机制，不能作为当前离线重启流程的端到端证据。

## 代码组织

| 位置 | 职责 |
| --- | --- |
| `run_offline.py` | 推荐入口，复用自动 harness 与离线执行实现 |
| `tools/setup.sh`、`tools/doctor.py` | 固定版本安装、能力与依赖检查 |
| `harness_auto.py`、`oda_commit.py` | harness 上下文/验证、AST、源码与覆盖等共享能力 |
| `examples/online_summary/run_auto.py` | commit/构建绑定、自动 harness、实验编排 |
| `examples/online_summary/direct_link.py` | 离线生成、编译、失败与实测成本反馈 |
| `examples/online_summary/checkpoint.py` | 历史检查点实现，当前实验入口禁用 |
| `examples/online_summary/direct_effects.py` | 有限输入的返回值、输出内存与 TLS 比较 |
| `examples/online_summary/*.patch` | 固定 KLEE 版本的运行时补丁 |
| `llm_integration/` | 模型客户端和无凭据配置样例 |
| `tests/`、`docs/` | 测试、当前流程、环境和兼容入口说明 |
| `evidence/`、`upstream/` | 忽略的运行证据和源码缓存，不是发布依赖 |

实现目录保留原名，避免破坏导入、历史命令和测试。`pilot.py`、`fullflow.py` 等仍被共享代码引用，不能仅凭名字旧就删除。

## 结果如何判断

检查 `report.json` 的候选、`effective_summary_keys`、原代码回放覆盖和总成本。摘要生成、编译或执行成功均不等于覆盖提升。所有重试及模型/验证成本应计入比较；时间上限停止的运行不能按停止时间直接宣称加速。

当前效果验证有输入域和签名限制，不证明所有输入等价；外部宿主副作用也不随 KLEE 状态回滚。完整限制见 [流程说明](docs/offline-workflow.md)。

兼容入口：[旧在线方式](docs/online-workflow.md)、[早期通用离线配置](docs/generic-runner.md)、[自动 harness](docs/harness-auto.md)。`reproduce_int64.py` / `run_int64.ps1` 是固定历史案例入口，不是当前检查点流程。
