# 整数解析案例：完整流程与复现命令

适用环境：当前这台 Windows 的 PowerShell，项目 `D:\libgit2-klee-oda`，WSL 发行版 `Ubuntu-22.04`。运行的是已有真实 commit `1e9bbdc068642beb7cecd780d4c58e9571a0d787`，目标为 `git_config_parse_int64`，摘要依赖为 `git__strntol64`。

这是一个固定案例的复现：固定原实验已经选中的依赖，重新测量原实现成本、检查候选摘要、运行 KLEE、回放完整真实库。重新测得的自动选择结果保存在 `selection-measured.json`；固定候选的选择保存在 `selection.json`。两者可能因运行环境和耗时波动不同，不能把该复现当成新一轮自动选择有效性评估。

默认复用 10 月 19 日项目 LLM 真实生成的两轮输出，**重新执行编译、检查、KLEE 和覆盖率回放**，不是重新展示历史 KTest。模型缓存的原始 API 回执另存为 `source-generation-receipt.json`；本次复用回执标记 `fresh_request=false`、新 API 耗时为 0。也可以用 `-FreshLlm` 重新通过现有本机配置请求模型两次。

## 1. 推荐：一条命令跑完整流程

在 **Windows PowerShell** 中执行，不用先进入 Ubuntu：

```powershell
Set-Location D:\libgit2-klee-oda
powershell -NoProfile -ExecutionPolicy Bypass -File .\run_int64.ps1 -RunName my-int64-01
```

运行器会依次执行：

```text
init        Windows：准备精确提交的完整源码包与运行记录
build       Ubuntu：自动插桩并编译完整真实 libgit2
prepare     Ubuntu：提取 AST、修改行、原函数，测量原始依赖成本
generate    Windows：加载历史第一轮 LLM 输出，或请求新模型
refine      Windows：加载历史第二轮 LLM 输出，或请求新模型细化
validate    Ubuntu：编译、对照真实依赖检查必要行为，比较摘要成本
evaluate    Ubuntu：两组 KLEE → KTest 输入 → 完整真实库回放 → LLVM 覆盖率
report      Windows：核验来源和输出，打印结果，保存 summary.json
```

`-RunName` 是输出目录名。换一个名字即可重新独立运行，例如 `my-int64-02`；不指定时自动按时间生成。对同一个名字再次运行会保留已经完成的阶段，用于继续中断的任务。

### 重新调用项目模型

使用另一个全新的运行名：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\run_int64.ps1 -RunName my-int64-fresh-01 -FreshLlm
```

它读取现有 `ODA_LLM_*` 环境配置或 `llm_integration/local_llm_config.py`，无需将 API key 写进命令。原始请求、响应、API 回执和耗时都保存在本次目录。新模型输出可能不同；结构或行为检查失败时流程会停止，不会跳过检查来凑结果。

回执分别保存 `requested_model` 和 `returned_model`，服务端可能将配置名映射到另一个返回标识；以本次回执为准。

## 2. 希望逐步观察时，按下面的顺序执行

这些命令全部输入 **Windows PowerShell**；标有 `wsl` 的命令会自动进入 Ubuntu。不要与上一节在同一个 RunName 下并行运行。

```powershell
Set-Location D:\libgit2-klee-oda
$reproRunName = 'my-int64-steps-01'

# 第 1 步：准备固定 commit 的本地完整源码包；不会修改旧实验
python .\reproduce_int64.py init --run $reproRunName

# 第 2 步：CMake 构建真实静态库，Clang 自动加入 LLVM 覆盖插桩
wsl -d Ubuntu-22.04 -u root -- python3 /mnt/d/libgit2-klee-oda/reproduce_int64.py build --run $reproRunName

# 第 3 步：编译数据库 → AST → 原始函数/修改行 → 依赖成本探测
wsl -d Ubuntu-22.04 -u root -- python3 /mnt/d/libgit2-klee-oda/reproduce_int64.py prepare --run $reproRunName

# 第 4 步：读取真实 LLM 输出及 API 回执
python .\reproduce_int64.py generate --run $reproRunName

# 第 5 步：读取细化后的结构化候选
python .\reproduce_int64.py refine --run $reproRunName

# 第 6 步：检查返回值、整数结果、结束指针等必要行为；重新比较探测成本
wsl -d Ubuntu-22.04 -u root -- python3 /mnt/d/libgit2-klee-oda/reproduce_int64.py validate --run $reproRunName

# 第 7 步：真实依赖基线/策略两组 KLEE；真实库回放；LLVM 覆盖统计
wsl -d Ubuntu-22.04 -u root -- python3 /mnt/d/libgit2-klee-oda/reproduce_int64.py evaluate --run $reproRunName

# 第 8 步：回读核验并打印结果
python .\reproduce_int64.py report --run $reproRunName
```

如果希望上述分步方式也请求新模型，**只在第 1 步**加入 `--fresh-llm`，其他步骤不变：

```powershell
python .\reproduce_int64.py init --run $reproRunName --fresh-llm
```

初始化时就确定模型模式。同一个 RunName 不允许从缓存模式切换为新请求模式；需要换新名字。

## 3. 去哪里看结果

分步命令运行后：

```powershell
$reproOutput = "D:\libgit2-klee-oda\evidence\int64-repro\$reproRunName"
$reproSummary = Get-Content -LiteralPath "$reproOutput\summary.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$reproSummary | Select-Object status, model_mode, fresh_model_requests, historical_model_receipts_reused, adopted, validation
$reproSummary.baseline.coverage
$reproSummary.policy.coverage

# 阅读模型实际给出的第二轮 C 摘要
Get-Content -LiteralPath "$reproOutput\int64\llm\git__strntol64\attempt-2\summary.c"

# 阅读真实回放统计的带执行次数源码
Get-Content -LiteralPath "$reproOutput\int64\coverage\baseline\annotated-source.txt"
Get-Content -LiteralPath "$reproOutput\int64\coverage\policy\annotated-source.txt"
```

一键运行时，将 `$reproRunName` 设置为所用的 `-RunName` 后，同样可以使用上述查看命令。

| 文件 | 内容 |
| --- | --- |
| `summary.json` | 最终核验、模型来源、两组结果 |
| `int64/selection-measured.json` | 本次实际成本与自动选择判断 |
| `int64/selection.json` | 为复现原案例固定的候选与实际探测数据 |
| `int64/original/*.c` | 从提交源码 AST 提取的原始函数 |
| `int64/llm/git__strntol64/*` | 模型上下文、提示、原回复、候选、回执 |
| `int64/adoption.json` | 行为检查与最终是否采用摘要 |
| `int64/real.c` / `policy.c` | 两组真实运行的完整 KLEE 入口 |
| `int64/baseline-klee/` / `policy-klee/` | 新生成的 KTest、KLEE 统计与日志 |
| `int64/native-replay.c` | 调用完整真实库的回放入口 |
| `int64/coverage/{baseline,policy}/metrics.json` | 修改行、目标函数行及分支侧覆盖 |
| `int64/coverage/{baseline,policy}/test-inputs.json` | KTest 对应的输入 |
| `int64/coverage/{baseline,policy}/coverage.profdata` | 可用于再次查看 LLVM 覆盖报告的 profile |
| `commands.jsonl` | 实际编译、KLEE、回放、LLVM 命令及退出码和耗时 |

Linux 源码和完整构建目录为 `/home/codexklee/int64-repro/<RunName>/int64/`，证据位于 Windows D 盘。没有手动修改上游函数或增加源代码计数器。

## 4. 单独执行 LLVM 覆盖报告命令

完成上述流程后，可在 PowerShell 再次查看基线的源码与分支执行次数：

```powershell
$reproLinuxOutput = "/mnt/d/libgit2-klee-oda/evidence/int64-repro/$reproRunName/int64"
$reproLinuxSource = "/home/codexklee/int64-repro/$reproRunName/int64/source/src/libgit2/config.c"
wsl -d Ubuntu-22.04 -u root -- llvm-cov-13 show "$reproLinuxOutput/native-replay" "-instr-profile=$reproLinuxOutput/coverage/baseline/coverage.profdata" -name=git_config_parse_int64 -show-branches=count -show-expansions -use-color=0 $reproLinuxSource
```

将命令中的 `/coverage/baseline/` 改为 `/coverage/policy/`，即可查看策略组。这里始终使用同一个真实库程序，只切换回放 profile。请保留目标函数过滤参数，避免不必要的整库报告导出。

## 5. 结果该怎么理解

首先确认 `Audit: passed` / `summary.json` 的 `status=passed`，再看两组覆盖和总计费耗时。旧实验的修改行覆盖是 `6/6`，目标函数分支侧覆盖是 `22/30`，两组相同；不是“摘要一定提高覆盖率”的示例。摘要是否在本次采用取决于重新测量的成本，耗时和模型新输出可能变化，不能把旧耗时当成本次承诺。

沿用的采用门槛是：结构与当前输入域检查通过，必要行为对照无不一致，摘要探测正常结束且墙钟不超过本次原实现探测的 90%；否则保留真实实现。这里探测的是整个依赖驱动，不是函数内部的精确单次调用耗时。

预算上限为每组 300 秒；策略计入本次 AST/探测准备、验证及摘要探测、编译、KLEE、真实回放。缓存模型本次新 API 成本为零，`-FreshLlm` 则计入两轮新请求耗时。共同的完整原生库/回放程序构建以及事后覆盖导出与报告不纳入对照计费。模型模式的结果不能不加说明地混为同一端到端实验。

这是离线固定域实验：1/10/16/19 位非零首位十进制整数加 `K/M/G` 后缀。摘要检查是 5057 组固定种子及边界样本、两个输出初值，不是全域等价证明。KLEE 两组仍共用历史诊断 No-op；真实覆盖回放链接完整真实依赖。

## 6. 本次实际验证

2026-10-20 已在当前机器分别从新目录执行两种一键模式，均以 `Audit: passed` 结束：

| 运行目录名 | 模型模式 | 本次新 API 请求 | 两组修改行 | 两组目标分支侧 | 基线/策略总计费秒 |
| --- | --- | --- | --- | --- | --- |
| `verified-20261020` | 缓存历史模型输出 | 0 | 均 6/6 | 均 22/30 | 6.61 / 45.57 |
| `verified-fresh-20261020` | 新请求 | 2 | 均 6/6 | 均 22/30 | 6.36 / 60.26 |

两次均通过 5057 组、两个初值的必要行为检查，最终采用摘要，每组新生成并真实回放 18 个输入。fresh 请求的配置模型名是 `deepseek-chat`，本次服务返回标识为 `deepseek-flash`，不将两者混同。上述秒数为本次实测记录，不是后续运行的固定预期。

## 7. 如果命令失败

运行器在失败阶段停止，并显示运行目录；查看对应 `*.log.stderr` 和 `commands.jsonl` 的退出码，不要手工删除断言、跳过行为检查或把失败当成无覆盖。修复环境后可以使用同一个 RunName 继续；如果要从头重做、改变模型模式或输入材料，使用新的 RunName。

当前机器的环境检查命令：

```powershell
python --version
python -c "import openai; print('Windows model client: ready')"
wsl -l -v
wsl -d Ubuntu-22.04 -u root -- clang-13 --version
wsl -d Ubuntu-22.04 -u root -- /snap/bin/klee --version
wsl -d Ubuntu-22.04 -u root -- llvm-cov-13 --version
```

如果仅 Windows Python 缺少 `openai`，在项目目录执行 `python -m pip install -r requirements.txt`。当前机器已有 Ubuntu、Clang、KLEE 和原生构建依赖，无需为复现重新安装它们。
