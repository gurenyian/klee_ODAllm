# 运行中生成并验证 C stub

`run_dynamic.py --stub` 是独立于旧查表/表达式模式的实验入口。它对新 commit 的目标函数及未修改的仓库内部依赖做 AST 调用图分析，只给可达、与目标条件或内存写入相关、**内部还调用仓库函数**的 `int(unsigned int, unsigned int *)` 依赖埋点；修改过的依赖及其上层调用者受保护。叶子函数不入选，含未建模外部调用或辅助函数内存写入的依赖也不入选。KLEE 首次到达任一合格候选就请求 LLM，受 `--max-requests` 限制，不再使用 `--min-hits`；多个候选时是先到达者先请求，并非按内部调用数排名。这复用了旧版“非叶子优先”的调用图依据，**尚未接入旧版短时截断成本探测**，不能把有内部调用直接等同于路径爆炸。补丁版 KLEE 导出当前 KQuery 路径约束和符号实参，提示词同时提供候选函数及内部 helper 的实现。模型返回**同名同签名的 C 函数体**，可包含 `if/else`、`*output` 写入和 `return`，而不是查表或单个表达式。

这不是任意 C/LLVM 热加载。Clang AST 只接受受限语法，然后编译为已链接进 KLEE bitcode 的分支/写入/返回指令。写入先保存在局部状态，成功返回时提交到原输出指针；失败时执行原函数。独立 KLEE 验证程序重新编译原仓库源码（含内部 helper），对全部 32 位符号输入和符号初始输出值比较原函数与指令解释器的返回值和输出内存；证明超时、错误、不完整或调用不支持的外部函数时拒绝采用。原依赖仍保留在 policy bitcode 中供回退。生成的测试始终在原代码上回放，测量真实修改区域覆盖。

在已有 Clang/LLVM 13、模型配置和补丁版 KLEE 3.2 的 Ubuntu/WSL 中：

```bash
ODA_ONLINE_PYTHON=/tmp/oda-online-venv/bin/python \
  python3 examples/online_summary/run_dynamic.py \
  --output evidence/online-stub-new --budget 90 \
  --state-aware-klee /tmp/oda-klee-build/bin/klee --stub
```

补丁和首次构建命令见 `STATE_AWARE.md`；已有补丁勿重复应用。`events/stub-0.c` 是模型 C 源码，`events/site-0.json` 有路径上下文及证明日志，`selection-trace.jsonl` 记录同一 KLEE 进程的请求与采用，`report.json` 记录两组 KLEE 耗时、KTest 回放和真实依赖覆盖。现有仓库可配合 `--repo`、`--commit`、`--sources`、`--target-file`、`--target`；签名或构建条件不满足时拒绝候选。

基线与策略采用相同 KLEE 墙钟预算、单查询上限和内存上限；模型请求和证明发生在策略组 KLEE 墙钟时间内。若基线因路径爆炸耗尽预算，保留完整 KTest、日志及 `censored`/`termination` 标记，回放已有测试；零测试只能说**未观察到覆盖**，不能说目标不可达。`total_charged_seconds` 另计回放时间，当前未计两组构建时间，所以不构成严格端到端等预算实验。

`evidence/online-stub-callgraph-20261026-01` 是真实模型同进程示例：调用图选中内部调用 `count_low_bits` 的 `complex_update`；首次到达（`visit=1`）即请求 LLM，提示词含 helper 实现。模型生成含 `*output` 写入的 stub；KLEE 等价性证明完成 16 条路径且无部分路径。基线/策略真实回放分别 6/2 条，修改行均 1/1、目标分支侧分别 4/4、3/4，策略耗时更高。**这验证选点与在线生成，不证明覆盖率或成本收益。**

更严格的选点对照在 `evidence/online-stub-callgraph-control-20261026-01`：目标先调用同签名的 `leaf_update`，再调用内部依赖 `count_low_bits` 的 `complex_update`。前者可达、相关、未修改，却因是叶子函数没有进入候选；后者首次到达即触发真实模型请求，并通过含 helper 原实现的 16 路径等价性证明。基线/策略在原代码上的有效回放为 4/2 条，修改行均 1/1，分支侧为 4/4 与 3/4；策略耗时约 2.92 秒，基线约 0.25 秒。该例只验证**选点规则和运行中摘要机制**，并无覆盖或成本收益。

局限：仅一个 `unsigned *` 输出参数、受限表达式/控制流、内部 helper 不能有未建模副作用；当前状态导出没有解引用指针的符号内存快照，证明覆盖任意初始输出值而非根据快照专门生成；调用图筛选不是实际求解器瓶颈判断。真实大型 commit 仍需通用类型/内存模型、性能驱动选点及严格总预算实验。旧查表/表达式模式仍保留访问次数阈值，不受 `--stub` 新规则影响。
