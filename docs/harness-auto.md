# LLM 自动生成 harness

配置仓库、commit、目标函数、源文件和编译参数后，工具自动收集上下文并请求 LLM 生成候选，经过编译、KLEE 和真实实现回放验证后，接入已有的依赖摘要与两组覆盖率流程。手动 harness 仍可使用。

## 运行

沿用 [环境配置](environment/README.md) 和模型环境变量，在 Windows PowerShell 执行：

```powershell
.\run_commit.ps1 -Config .\examples\libgit2_unescape\auto-experiment.json `
  -Output .\evidence\libgit-auto-01
```

模型在 Windows Python 请求，编译、KLEE、原生回放在 WSL 执行。输出目录及其 `.harness` 同级目录必须全新。原本的手动配置也可加 `-AutoHarness` 强制生成。

原生 Linux 在同一 shell 配好模型环境变量后运行：

```bash
python3 oda_commit.py run --config examples/libgit2_unescape/auto-experiment.json \
  --output evidence/libgit-auto-01
```

`--auto-harness` 可覆盖手动配置。不指定开关时，配置的 `harness` 为 `"auto"` 或没有该字段，即启用自动生成。`--repo/--commit/--target` 覆盖会先应用于上下文收集，再固定为解析后的精确提交。

## 配置范围

沿用 [通用配置](generic-runner.md)，把 `harness` 改为 `"auto"`，`input_contract` 可以省略。若提供 `input_contract`，它会作为请求范围交给模型；自然语言约定仍需人工审阅，工具不证明模型完全遵守了语义。

```json
{
  "harness": "auto",
  "harness_options": {
    "max_input_bytes": 8,
    "max_attempts": 3,
    "budget_seconds": 120,
    "probe_seconds": 5,
    "context_chars": 140000,
    "max_test_files": 4
  }
}
```

这些字段合入已有的仓库/目标/构建配置，不能单独运行。`max_input_bytes` 是工具创建的无约束符号字节数（默认16，范围1..4096）；模型将其确定地映射成有界参数。输入长度和掩码属于实验输入域，必须在生成的 `input_contract` 中说明，不代表其他输入无效。

默认最多3次尝试，上限5次。自动 harness 总预算默认 `min(120, 实验总预算-25)` 秒，包含上下文准备、模型请求、失败尝试和验证；显式配置也必须至少留下25秒给实验。每轮 KLEE 探测默认5秒。`harness_context_paths` 可以补充精确提交内的构造器或 fixture 文件路径，仍受上下文字数上限约束。

自动收集用户列出的完整 C 翻译单元及其 AST、编译器报告的项目头文件、目标的引用文件、最多4份原测试和4份其他调用者文件。超出预算的可选文件记入 `omitted_context_files`；必需源文件超限则停止。构建方式、生成头文件和复杂链接配置仍由用户提供，工具不会自动配置任意项目。

## 验证与修正

1. 记录精确提交、源文件哈希、类型/调用关系及原测试。LLM 返回分段 C 代码、输入约定、初始化依据的原文引用和未知项。
2. 工具统一声明 `oda_input` 并且只符号化一次。模型负责存储/初始化、输入映射、调用、观察和清理。禁止模型添加 KLEE 约束、提前退出、预处理指令或额外替换函数；未知项或不存在的来源引用会被拒绝。
3. Clang AST 检查目标直接且无条件调用一次、符号输入到参数的局部传递，以及非 void 返回值被记录。静态检查通过仍是未验证候选；允许修复错误的初始化和索引映射，并同步更正输入约定。原始符号字节数、用户请求范围及禁止约束/跳过目标的规则保持不变。
4. 编译 bitcode 和原生程序，使用真实依赖执行短 KLEE 探测；拒绝错误、实际未建模外部调用或没有输入。最多32个具体输入做真实原生回放，重复前2个检查基本可重复性，LLVM 覆盖必须证明目标被执行。
5. 驱动中的错误连同 KLEE 报错、具体输入和带行号驱动反馈给 LLM，限预算、限次数重试。错误发生在真实目标或依赖代码时，保留证据并停止自动修正，不通过改变输入躲过该错误。完整验证通过后才冻结输入映射、调用、观察和输入约定，将同一固定 harness 用于两组实验。达到上限仍失败则停止，不启动实验。

源代码原文引用、局部输入传递和样本回放都只是证据。它们不证明对象不变量、完整别名关系、全部必要观察字段、自然语言范围一致或完整应用入口可达。无参/全局输入目标、C++、间接调用、跨文件复杂构造器等不在当前已验证范围内；上下文不足应明确失败。

未验证候选的输入映射可以修正，每轮原始回复和输入约定均保留。工具固定用户请求上下文和原始符号字节数，但不证明两轮映射的输入域相等；生成的自然语言范围仍需审阅。运行时修正的验证记录见 [修正流程记录](../fixtures/harness-repair-20261021/README.md)。

## 产物与成本

例如 `-Output evidence/run-01` 会生成：

```text
evidence/run-01.harness/
  context.json                 源码/头文件/原测试、AST事实和省略文件
  attempts/1/                  prompt.txt、response.txt、candidate.json、receipt.json
    validation.json            本轮通过/拒绝、错误和反馈
  harness.c                    最终实际驱动
  generated-experiment.json    精确版本/驱动/来源绑定的下游配置
  summary.json                 有界验证结论、总成本和限制
  logs/、klee/、replay/         命令日志、具体输入和真实覆盖
evidence/run-01/
  summary.json、report.md       正式两组真实修改行覆盖和计费
```

两组都全额计入自动 harness 的共同成本，策略组再计入依赖筛选、摘要请求和检查成本。正式报告含 `shared_harness_generation_seconds`、`harness_model_requests`、`dependency_model_requests`，`fresh_model_requests` 是两类请求的合计。原始模型响应、回执和生成代码绑定；修改驱动、输入约定、版本或构建/预算配置后需要新运行。

需要分阶段诊断时使用 Linux `harness_auto.py prepare --config ... --output ...`，Windows/Linux `generate --output ...`，Linux `validate --output ...`。`validate` 退出0表示通过、2表示还有预算可请求下一轮、1表示失败。Linux `harness_auto.py run` 只完成生成和验证；`oda_commit.py run` 才继续两组实验。

实际验证结果见 [自动 harness 验证记录](../fixtures/harness-auto-20261021/README.md)。`passed` 表示本次有界流程完成，不代表覆盖提升或通用语义正确。
