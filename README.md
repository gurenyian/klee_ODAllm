# KLEE + LLM 按需依赖摘要：Commit 覆盖率研究原型

本项目研究：在有限测试预算内，用 LLM 为昂贵的仓库内部依赖生成摘要，辅助 KLEE 探索新 commit 的修改区域，再用真实依赖回放生成输入，测量修改区域覆盖率和总成本。

**当前主流程：Commit 绑定的自动 harness + KLEE 运行时按需摘要。** 工具读取固定提交的编译数据库和源码，生成并验证 harness；随后只把修改目标的直接仓库内调用列为摘要站点，深层调用用作效果分析上下文。策略组在 KLEE 到达合格站点时请求 LLM，编译并尝试加载摘要；两组输入最终都在原始代码上回放并测量修改区域覆盖。旧的离线流程仍可用于复现，见下文。当前没有证据证明该策略在真实项目评估集上提高覆盖率。

## 推荐入口：在线自动化

先按[当前在线流程指南](docs/online-workflow.md)准备与目标 commit 一致的 `compile_commands.json`、Clang 13、已应用[在线补丁](examples/online_summary/klee-v3.2-online-c-complete.patch)的 KLEE 3.2 和模型配置。在 Linux/WSL 中运行：

```bash
python3 examples/online_summary/run_auto.py \
  --repo /path/to/repo --commit FULL_SHA \
  --compile-commands /path/to/build/compile_commands.json \
  --target-file src/target.c --target changed_function \
  --output evidence/new-online-run --budget 180
```

多案例使用 `python3 examples/online_summary/run_auto_batch.py --cases cases.json --output-root evidence/new-batch --klee /path/to/patched/klee`；[批处理格式与整体链路](docs/online-workflow.md#批处理)见指南。批处理会完成其余案例并逐项记录失败，但只在全部案例完成时返回成功退出码。输出中的 `evidence/` 不提交 Git。最新两例的直接依赖摘要候选均为 0；生成 harness、加载摘要和取得覆盖提升是三个不同的验证阶段。

## 历史离线流程：通用初版入口

运行中触发 LLM 的例子见 [在线摘要实验](examples/online_summary/README.md)；受限 C stub、输出指针写入和在线等价性检查见 [运行时 stub 实验](examples/online_summary/STUB_MODE.md)。它仍是独立的有界实验入口，不支持任意依赖函数或通用内存模型。
按 Commit 的通用选点、运行中请求和原程序回放入口见 [在线 typed-stub 指南](examples/online_summary/GENERIC_TYPED.md)；可选 `--compiled-c` 在同一 KLEE 进程执行运行中编译的 C stub。目前支持解析器和整数输入/输出指针两种受限 ABI，无候选会明确记录，不代表覆盖所有 Commit。

完整配置、驱动规范、依赖筛选及局限见 **[通用 Commit 运行指南](docs/generic-runner.md)**。

```bash
# 已配置 README 所列 LLVM/KLEE 环境及模型环境变量后
python3 oda_commit.py run --config /path/to/experiment.json --output evidence/new-run

# 用独立的简单 C Git 仓库验证完整流程
python3 examples/simple_commit/create_demo.py --directory evidence/demo-project
python3 oda_commit.py run --config evidence/demo-project.json --output evidence/demo-run
```

Windows + WSL 可运行 `run_commit.ps1 -Config <配置文件> -Output <新输出目录>`，模型请求在 Windows 侧进行。手动 libgit2 配置为 `examples/libgit2_unescape/experiment.json`；自动生成使用下面的配置，详见 **[自动 harness 指南](docs/harness-auto.md)**。仓库的源文件和构建参数仍需提供，复杂对象的初始化依据不足时停止。

```powershell
.\run_commit.ps1 -Config .\examples\libgit2_unescape\auto-experiment.json `
  -Output .\evidence\libgit-auto-01
```

## 1. 已实现什么

- 固定 commit/parent、源码归档 SHA-256、受测目标和 diff 新增行。
- 利用真实 CMake 编译数据库、Clang AST 提取目标/依赖源码和调用事实，区分普通调用与内建操作。
- 非叶函数优先考虑摘要；叶函数默认真实执行，成本或路径压力超限时进入候选。
- 使用项目配置的 OpenAI 兼容接口真实请求 LLM，保存上下文、提示、原始回复、模型标识、token 和耗时。
- 检查结构化候选的前提、必要输出行为和探测成本，失败或没有测得局部成本下降时保留真实实现。
- 两组 KLEE 生成输入，完整真实 libgit2 原生回放，LLVM 统计修改行与目标函数覆盖。
- 单案例固定候选复现：可复用历史模型输出，也可重新请求模型；两种模式分别记录来源和成本。

以下离线入口仍使用固定案例和输入域；通用离线初版扫描用户列出的 C 翻译单元。它们不使用上述在线 KLEE 补丁或运行时 `ExecutionState` 摘要注入；AST 清单也不等于完整影响/别名分析。

## 2. 离线流程

```mermaid
flowchart TD
    A[固定 commit、parent 与受测修改区域] --> B[下载完整源码并校验 SHA-256]
    B --> C[CMake 编译数据库与 Clang AST]
    C --> D[依赖分类与真实驱动成本探测]
    D --> E[上下文包与 LLM 候选摘要]
    E --> F[结构、适用范围、必要行为及成本检查]
    F -->|通过| G[在策略组采用摘要]
    F -->|失败或无收益| H[策略组保留真实依赖]
    D --> I[相同驱动的 KLEE 基线]
    G --> J[KLEE 策略组]
    H --> J
    I --> K[提取具体测试输入]
    J --> K
    K --> L[完整真实库回放]
    L --> M[LLVM 覆盖数据与 diff 交集]
    M --> N[覆盖率、总成本及来源核验]
```

受测目标和受保护修改代码不能被摘要替换。`strlen` 等优先使用 KLEE-uclibc；溢出宏保留编译器内建语义。两个 KLEE 组共用历史的 `git_error_set` 诊断 No-op，其 TLS 诊断副作用被排除在当前观察范围之外；这不是“整库全部真实实现”的符号执行基线。原生覆盖回放则链接完整真实库，不使用依赖摘要或诊断 No-op。

## 3. 目录与入口

```text
commit_policy_experiment.py   三个固定 commit 的选择、模型、检查与覆盖流程
oda_commit.py                通用简单 C commit 的自动依赖/摘要/两组覆盖入口
harness_auto.py              收集真实上下文、LLM 生成、失败反馈及有界验证
run_commit.ps1               通用入口的 Windows + WSL 运行器
include/oda_harness.h         用户驱动的原生观察接口
examples/online_summary/     当前在线自动化入口、KLEE 补丁、运行时适配、样例和说明
  run_auto.py                单案例：自动 harness → 在线摘要 → KLEE → 原代码回放
  run_auto_batch.py          多案例：逐项记录结果，汇总报告
examples/                    独立 Git 仓库创建器和真实 libgit2 配置/驱动
docs/generic-runner.md        通用初版使用说明与适用边界
docs/harness-auto.md          离线入口的自动 harness 说明
docs/online-workflow.md       当前在线主流程和批处理说明
reproduce_int64.py            推荐的单案例分阶段入口
run_int64.ps1                Windows + WSL 一键运行器
source_cache.py              按固定 SHA 下载/校验源码，缓存不提交 Git
llm_integration/             OpenAI 兼容客户端与无凭据配置样例
fixtures/
  common/                   公共诊断模型
  multicommit-policy-20261019/ 固定提交、原始代码、模型上下文和真实响应
  reports/                  历史结果参考；不会替代本次实际执行
tests/                      摘要契约测试与历史负例脚本
notes/                      研究需求、决策规范、论文与历史过程记录（非当前入口）
third_party/                所附 libgit2 代码片段的上游许可和来源
evidence/                   本次运行产物，自动生成并被 Git 忽略
upstream/                   下载的完整源码归档，自动生成并被 Git 忽略
```

`fullflow.py` 提供 AST JSON/KTest 等共享辅助，也保留较早实验入口。`pilot.py` 提供模型配置/JSON 辅助及最初的试验入口。`workflow.py`、`generate_fullflow.py`、`audit_workflow.py` 保留历史结构化关系/Clar/父版对照实现，不是当前推荐的首次运行入口；完整历史证据未打包，直接运行这些旧入口需要按旧记录准备材料。

`notes/` 中部分命令含原实验机器路径，属于历史记录。**克隆后以本 README 的命令为准。** 原 Windows/Wine 工作目录、实际 API key、构建库和大体积 profile 均未上传。

## 4. 环境准备

与当前实验一致的 Windows + WSL 安装、模型配置、环境检查和首次运行，见 **[环境配置 README](docs/environment/README.md)**。

已验证的配置：Windows PowerShell + WSL Ubuntu 22.04，Python 3.10 或以上、CMake、Clang/LLVM 13、KLEE 3.2 Snap 及其 uclibc。原生 Ubuntu 也可以按分阶段方式运行。

### Ubuntu / WSL 依赖

在 Ubuntu 终端执行：

```bash
sudo apt-get update
sudo apt-get install -y git build-essential cmake pkg-config clang-13 llvm-13 \
  zlib1g-dev libssl-dev python3 python3-venv python3-pip

# 需要发行版已启用 snapd；已有 KLEE 时不必重复安装
sudo snap install klee

clang-13 --version
llvm-profdata-13 --version
llvm-cov-13 --version
/snap/bin/klee --version
```

KLEE 安装方式参见 [KLEE 官方入门](https://klee-se.org/getting-started/)及 [Snap 包](https://snapcraft.io/klee)。本原型默认使用上述已验证工具组合；自行替换 KLEE/LLVM 构建时需确认 bitcode、头文件、运行库和 profile 工具兼容。

默认 KLEE 路径为 `/snap/bin/klee`，头文件根为 `/snap/klee/current/usr/local`；其他安装方式可在运行 KLEE 阶段所在的 Linux 环境设置 `ODA_KLEE_BIN`、`ODA_KLEE_ROOT`。`ODA_WORK_ROOT` 可修改 Linux 源码/构建根目录，默认为 `/tmp/klee-odallm`。`/tmp` 可能被系统清理，长期保存构建时应指定持久路径。

### 克隆与 Python 依赖

Windows PowerShell：

```powershell
git clone https://github.com/gurenyian/klee_ODAllm.git
Set-Location klee_ODAllm
python -m pip install -r requirements.txt
wsl -l -v
```

仓库如果为私有，需要当前 GitHub 账号有访问权限。默认复制路径不限于 D 盘；一键入口通过 `wslpath` 转换实际 checkout 路径。

如使用 Windows 虚拟环境，可以通过运行器的 `-PythonExecutable` 指定其 Python 路径；Linux 阶段使用 WSL 内的 `python3`。

## 5. 推荐：一键复现整数解析案例

例子：commit `1e9bbdc068642beb7cecd780d4c58e9571a0d787`，目标 `git_config_parse_int64`，候选依赖 `git__strntol64`。

### 使用已验证的历史 LLM 输出

在项目根目录的 Windows PowerShell 执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\run_int64.ps1 -RunName demo-cached-01
```

首次运行会从 GitHub 下载固定 commit 的完整源码并校验哈希，随后重新构建、提取 AST、测量成本、核验候选、运行两组 KLEE 和真实库覆盖。**不是读取旧 KTest 冒充新运行。** 模型提示、响应和原始 API 回执来自 `fixtures/`；本次新 API 请求数和新请求耗时为 0。缓存源回执单独保留。

### 让自己的 LLM 重新生成

设置环境变量，或复制 `llm_integration/local_llm_config.example.py` 为同目录的 `local_llm_config.py` 并在本地填写：

```powershell
$env:ODA_LLM_API_KEY = '<填写自己的密钥，不要提交>'
$env:ODA_LLM_MODEL = '<服务支持的模型名称>'
$env:ODA_LLM_BASE_URL = '<OpenAI 兼容接口地址；使用默认服务时可不设置>'

powershell -NoProfile -ExecutionPolicy Bypass -File .\run_int64.ps1 -RunName demo-fresh-01 -FreshLlm
```

新模型模式按项目客户端调用两轮并保存回执。请求模型名和服务返回模型标识分别记录，不据配置名推断实际后端。模型输出可能不同；检查失败时流程停止，不绕过验证。

两种模式均固定原实验已选的依赖以便复现；本次自动成本选择判断另存为 `selection-measured.json`。**这不是对新一轮自动候选选择有效性的证明。** 是否最终采用摘要仍按本次行为和成本检查决定。

运行名用于隔离输出；相同运行名用于恢复未完成阶段，从头重做应使用新名字。发行版或 Python 不同时可指定：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\run_int64.ps1 -RunName demo-02 `
  -Distribution Ubuntu-22.04 -LinuxUser root -PythonExecutable python
```

## 6. 原生 Ubuntu 分阶段运行

在已安装上述 LLVM/KLEE 的 Ubuntu 环境：

```bash
git clone https://github.com/gurenyian/klee_ODAllm.git
cd klee_ODAllm
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt

# 可选：让源码/构建在重启后也保留
export ODA_WORK_ROOT="$HOME/.cache/klee-odallm"

# init 加 --fresh-llm 才会在 generate/refine 请求模型
python reproduce_int64.py init --run demo-linux-01
python reproduce_int64.py build --run demo-linux-01
python reproduce_int64.py prepare --run demo-linux-01
python reproduce_int64.py generate --run demo-linux-01
python reproduce_int64.py refine --run demo-linux-01
python reproduce_int64.py validate --run demo-linux-01
python reproduce_int64.py evaluate --run demo-linux-01
python reproduce_int64.py report --run demo-linux-01
```

阶段含义：`init` 准备精确源码；`build` 构建真实库；`prepare` 提取 AST/diff 并探测原依赖；`generate/refine` 获取两轮候选；`validate` 检查必要行为和成本；`evaluate` 运行 KLEE、真实回放及覆盖；`report` 核对源代码、模型来源、同驱动、回放和预算后打印结果。

原生 Linux 的模型环境变量在同一个 shell 中设置；Windows+WSL 一键模式的模型请求在 Windows 侧执行。

## 7. 查看结果

运行成功时最后显示 `Audit: passed`，并生成：

```text
evidence/int64-repro/<RunName>/summary.json
evidence/int64-repro/<RunName>/int64/
  selection-measured.json       本次自动成本判断
  selection.json                复现固定候选及新测成本
  llm/git__strntol64/            提示、上下文、两轮回复、回执、summary.c
  adoption.json                 必要行为核验与最终采用决定
  real.c / policy.c             实际编译的两组 KLEE 驱动
  baseline-klee/ / policy-klee/  新生成的 KTest 和执行日志
  native-replay.c               真实库回放程序
  coverage/baseline/            真实回放 profile、输入、LLVM 导出和 metrics
  coverage/policy/
```

PowerShell 示例：

```powershell
$result = Get-Content .\evidence\int64-repro\demo-cached-01\summary.json -Raw -Encoding UTF8 | ConvertFrom-Json
$result.status
$result.baseline.coverage
$result.policy.coverage
```

`commands.jsonl` 保存实际编译、KLEE、回放和 LLVM 命令、退出码及耗时。源码归档在 `upstream/` 缓存；每次 Linux 源码/构建位置写入 `run.json`。

## 8. 覆盖率和成本口径

主指标为：**选定目标函数中，diff 新增/改写后且被 LLVM 映射为可计数行的行覆盖率**。不是整个仓库或 commit 所有文件的覆盖率。删除行不在新版本分母中，摘要和驱动自身代码不计入收益。

```text
修改行覆盖率 = 真实回放执行次数大于 0 的修改行 / 全部可计数修改行
```

另记录整个目标函数的行覆盖，以及 LLVM 导出的真假分支侧覆盖。宏、短路条件和 switch 的分支侧由 LLVM 定义；花括号也可能被映射为可计数行，`3/3` 不代表三个独立操作。尚未单独实现修改区域分支覆盖率。

LLVM 流程为 `Clang -fprofile-instr-generate -fcoverage-mapping` → 运行真实库程序产生 `.profraw` → `llvm-profdata-13 merge` → `llvm-cov-13 export/show` → 与 diff 取交集。只有同一工具/版本/构建和统计范围下的组间数据可以直接对照。

预算上限为每组 300 秒。策略计入 AST/探测准备（含相关编译）、本次模型调用、摘要验证/编译/探测、策略编译、最终 KLEE 和原生回放。模型缓存本次 API 成本为 0。共同的完整原生库/回放程序构建，以及事后覆盖导出/报告不纳入组间计费；这是明确的测试成本口径，不是所有安装和准备工作的总墙钟时间。

当前候选成本启发式：最长 5 秒驱动探测；驱动墙钟至少 4.5 秒或完成加未完成路径至少 64 时考虑生成候选。采用规则为检查通过、正常执行且摘要探测墙钟不超过原驱动的 90%。这些阈值没有完成统计校准，测量也不是依赖函数内部的独占耗时。

## 9. 已有结果与证据边界

以下为 2026-10-19 保存的先导结果，原始数据在 `fixtures/reports/results.json`，不是对新机器运行结果的保证：

| Commit / 目标 | 修改行：基线 → 策略 | 当时依赖处理 | 总计费秒：基线 → 策略 |
| --- | --- | --- | --- |
| `1e9bbdc0` / 整数解析 | 6/6 → 6/6 | 采用 `git__strntol64` 摘要 | 8.39 → 57.21 |
| `6d63f4b6` / 布尔解析 | 1/1 → 1/1 | 采用 `git__parse_bool`；保留 `git_config_parse_int32` | 9.71 → 48.40 |
| `7bf87ab6` / 反转义包装 | 3/3 → 3/3 | 叶函数升级候选，检查通过但未变快，保留真实实现 | 1.39 → 12.96 |

**本轮没有覆盖增益，也没有总成本优势。** 单次局部 KLEE 加速不能替代包含模型与检查开销的整体收益；当前短包装函数也缺少覆盖提升空间。

重要限制：

- 数字依赖为 5057/5020 组样本和边界对照，不是全域等价证明；反转义仅穷举固定的 12 字节字母表域。
- 固定输入域/对象大小和非别名前提，不代表自动恢复真实调用前置条件；代码保留 uclibc 外部调用警告。
- 原生回放证明给定驱动下的真实实现覆盖，**不能证明该状态从完整应用入口可达**。复杂 Context/句柄必须通过合法构造和必要调用序列建立，不能任意符号化整个对象。
- 一次重复、人工冻结案例和切片；模型生成/检查、真实库测试可运行，但论文的新颖性和覆盖有效性尚未建立。

## 10. 三案例流程与历史代码

三案例入口阶段为 `fetch → build → prepare_cases → generate → refine → validate → evaluate → record`。所有执行 KLEE/编译的阶段应在 Ubuntu 运行。原生 Ubuntu 安装 Python 依赖后可在同一 shell 运行全部阶段：

```bash
python commit_policy_experiment.py fetch
python commit_policy_experiment.py build
python commit_policy_experiment.py prepare_cases
python commit_policy_experiment.py generate
python commit_policy_experiment.py refine
python commit_policy_experiment.py validate
python commit_policy_experiment.py evaluate
python commit_policy_experiment.py record
```

此入口的 `generate/refine` 会按新测选择请求模型，需要先配置 LLM；仅考虑被选中的依赖，不保证每次恰好六个请求。新结果在 `evidence/multicommit-policy-20261019/`，`record` 生成该目录的 `report.md`。不要把单例固定候选复现和三例实测选择当作同一种实验。

历史入口、论文和研究计划见 `notes/`，最初以 Oracle/父版失败为中心的材料保留作历史，当前目标以 [研究需求](notes/research-requirements-20261017.md)为准。

## 11. 未完成任务

- [x] 简单 C 初版：指定目标和构建输入，自动建立递归直接调用清单、局部条件数据流/内存写入标记、依赖子树保护，运行两组测试及真实覆盖回放。见通用运行指南。
- [ ] 扩展复杂项目构建、自动定位目标、宏/间接调用/别名分析和更精确成本归因；当前不是任意仓库的无配置测试工具。
- [ ] 从真实调用者、原测试 fixture/API 序列建立合法驱动；自动提取字段关联、指针/资源和跨调用前提。
- [ ] 改造 KLEE：在真实调用点采集路径条件与内存上下文，在线触发模型，并检查当前状态是否满足摘要适用条件。
- [ ] 为调用内部超限保留入口状态，支持安全回退/重试；不能在部分副作用已发生后直接覆盖整函数摘要。
- [ ] 实现更一般的读写/别名/全局/回调模型、限定域验证和缓存失效；LLM 的自述不作为语义保证。
- [ ] 记录更准确的调用/求解成本和覆盖进展，估计包含生成与检查费用的净收益，避免基线已覆盖完还付出模型开销。
- [ ] 统计修改区域分支覆盖，处理宏展开的源码归属，并区分合法单元驱动覆盖与集成 API 路径覆盖。
- [ ] 筛选有真实覆盖缺口的更多仓库/commit，固定开发/评估集，做多次重复、阈值敏感性、消融和同预算比较。
- [ ] 把历史 Clar、负例与旧 Oracle 流程迁移为独立可复现测试；目前推荐主入口不依赖完整旧运行产物。
- [ ] 固定更完整的依赖环境并增加可重复的自动化实验/CI；当前只验证所列工具组合。

## 12. 本地检查与源码来源

```bash
python -m unittest discover -s tests -p 'test_*.py' -v
python reproduce_int64.py --help
python source_cache.py --case int64
```

配置文件 `llm_integration/local_llm_config.py`、`.env`、源码缓存、构建库、KTest、覆盖 profile 和运行日志均被 Git 忽略。无密钥配置样例可提交，实际密钥只保留在本地或环境变量中。

源码片段/模型上下文来自固定版本的 libgit2，见 [上游来源和许可证](third_party/README.md)。仓库保留的是小型代码与模型样例；完整上游归档运行时下载并校验，不把完整第三方仓库提交进来。
