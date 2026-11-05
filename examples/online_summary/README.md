# 运行中触发 LLM 摘要：有界可行性例子

当前 Commit 绑定的自动化入口请先读[在线流程](../../docs/online-workflow.md)和[AUTO.md](AUTO.md)。本页以下保留早期查表、stub 和动态选点实验，供机制复现；它们不是当前完整自动化的运行命令。

新的调用图选点、同进程 C stub（含输出指针写入与全符号输入等价性检查）见 [STUB_MODE.md](STUB_MODE.md)。以下内容保留早期查表模式的历史说明。

这是一个独立实验入口，不修改现有 `oda_commit.py` 的离线策略。运行脚本先创建两个提交：父版检查 `score == 3`，新版检查 `score == 4`。目标 `process` 保持真实代码；未修改的仓库内部依赖 `classify` 有一个 0..15 输入域的符号摘要候选。

在策略组的 KLEE 执行真正到达 `classify` 调用点时，零参数外部函数 `oda_online_mask` 才启动 Python 模型请求。宿主钩子只传递常量站点信息，不传符号输入；模型返回 16 项查表关系，Python 用原始依赖的原生执行穷举比较。通过时表作为常量返回 KLEE，查表仍作用于符号输入。请求、解析、验证或超时失败时返回 `UINT64_MAX`，策略程序直接执行原依赖。原生回放始终调用真实依赖。

在已有 Clang/LLVM 13、KLEE 3.2、Python 模型配置和 `openai` 依赖的 Ubuntu/WSL 中运行：

```bash
python3 examples/online_summary/run.py --output evidence/online-summary-01 --budget 90
```

输出目录必须全新。如果 WSL 的 `python3` 没有项目模型依赖，可设置 `ODA_ONLINE_PYTHON` 为已安装依赖的 Linux 虚拟环境解释器。`request.json` 记录实际触发时间、模型响应、原始依赖/参考程序哈希及验证结果；`report.json` 记录两个 KLEE 组、真实 KTest 回放及修改行覆盖；`klee/*.stderr` 保留外部调用警告和失败信息。`run.py` 只有在请求发生于策略组 KLEE 进程运行期间、摘要验证通过、两组 KLEE 与真实回放均成功后才写出 `passed`。请求失败会走原函数并标记 `fallback`，不会冒充已验证的在线摘要实验。
默认直接运行 `ODA_KLEE_ROOT/bin/klee`，避免 Snap 启动器清理 `LD_PRELOAD`；非标准安装可用 `ODA_KLEE_BIN` 指定实际 ELF 可执行文件。触发判定还要求请求进程的父进程命令行包含策略组 bitcode，且 KLEE 日志包含 `oda_online_mask` 外部调用警告；仅有请求时间戳不算触发成功。
脚本会为 Snap 安装自动补充 KLEE 所需的库路径。2026-10-25 的 `Ubuntu-22.04` 实测在 `evidence/online-summary-20261025-live-03` 得到 `passed`：策略组执行期间请求了 `deepseek-chat`，16 项摘要通过真实依赖验证，KLEE 外部调用日志与父进程 bitcode 匹配。基线和策略组分别产生 4、3 个可回放测试，修改行均为 1/1、目标分支侧均为 4/4；这仅验证在线触发机制，不表示覆盖率提升。

这个例子用穷举小输入域验证**触发与接入机制**，不能证明真实项目的覆盖增益。宿主钩子不读取 KLEE 的路径约束、符号内存或每个状态的调用上下文；所有状态复用同一个已验证的 0..15 表。它还不能在任意 C 函数上动态替换函数体。下一阶段需要 KLEE 状态接口、前提蕴含检查与状态级回退，见 `notes/dependency-summary-policy-20261019.md`。

## 自动发现、运行时选点实验

`run_dynamic.py` 不在工具代码中指定依赖函数名。它先复用 `oda_commit.py` 的 AST 调用图与修改区域保护，自动给可达、影响目标控制流的无副作用 `int(unsigned)` 叶子依赖埋点；同一 commit 已修改的依赖、harness 或头文件不会被悄悄摘要。KLEE 执行中每到达一次候选入口便计数，默认第二次到达时只向第一个满足条件的候选请求 LLM。模型返回的 0..15 表逐项与原函数原生执行比较；摘要仅在该域内使用，其他输入继续执行原函数，harness 不增加输入 `assume`。这是基于到达次数的在线压力代理，不是 KLEE 求解器成本或路径约束感知的选点。

在 Ubuntu/WSL 中运行双候选示例：

```bash
ODA_ONLINE_PYTHON=/tmp/oda-online-venv/bin/python python3 examples/online_summary/run_dynamic.py --output evidence/online-dynamic-01 --budget 90
```

对已有两提交的 C 仓库，可传入 `--repo /path/to/repo --commit <sha> --sources target.c dependency.c harness.c --target-file target.c --target process`，并按需添加 `--cflag=...`、`--ldflag=...`；工具会复制 checkout，不修改原仓库。`--min-hits` 与 `--max-requests` 可调整触发阈值和请求上限。当前只支持完整源代码、可链接的上述纯整数函数和现成 harness；复杂指针/状态依赖会被跳过，不能宣称自动适配任意新 commit。
若没有候选达到阈值，报告 `no_selection` 并保留真实执行结果；模型请求或验证失败时报告 `fallback`。两种情况均不会冒充已采用摘要。

`site-inventory.json` 记录自动发现结果，`selection-trace.jsonl` 记录运行时触达与决策，`events/site-*.json` 记录模型和验证，`report.json` 记录真实回放覆盖。2026-10-26 的 `evidence/online-dynamic-20261026-verified` 实测自动发现两个候选：`cheap_score` 到达一次保持原函数，`complex_score` 第二次到达时触发真实 `deepseek-chat` 请求并通过穷举校验。基线/策略分别有 6/7 个真实回放测试，但修改行均为 1/1，没有覆盖增益。
