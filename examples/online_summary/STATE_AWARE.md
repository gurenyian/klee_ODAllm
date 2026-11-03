# KLEE 运行时状态上下文实验

现有 `run_dynamic.py` 的默认模式仍使用原生 KLEE：AST 自动发现依赖，运行到候选点后按到达次数触发 LLM，但回调无法读到 `ExecutionState`。本文件的可选模式使用 `klee-v3.2-state-context.patch` 为 KLEE 3.2 添加一个受 `ODA_ONLINE_CONTEXT` 控制的状态导出点。补丁在 `oda_online_mask_state(site, input)`、`oda_online_program_state(site, input)` 或 `oda_online_stub_state(site, input)` 调用前记录当前状态的 KQuery 约束、调用位置和符号实参；传给宿主回调的第二个参数是占位常量，bitcode 中的原符号输入没有被约束或替换。新 stub 模式见 `STUB_MODE.md`。

在 Ubuntu 22.04 / WSL 中构建独立 KLEE（不覆盖 Snap 安装）：

```bash
git clone --depth 1 --branch v3.2 https://github.com/klee/klee.git /tmp/oda-klee-src
git -C /tmp/oda-klee-src apply "$(pwd)/examples/online_summary/klee-v3.2-state-context.patch"
cmake -S /tmp/oda-klee-src -B /tmp/oda-klee-build \
  -DCMAKE_BUILD_TYPE=Release -DLLVM_CONFIG_BINARY=/usr/bin/llvm-config-13 \
  -DENABLE_SOLVER_STP=OFF -DENABLE_SOLVER_Z3=ON \
  -DENABLE_KLEE_UCLIBC=OFF -DENABLE_POSIX_RUNTIME=OFF \
  -DENABLE_UNIT_TESTS=OFF -DENABLE_SYSTEM_TESTS=OFF \
  -DENABLE_TCMALLOC=OFF -DENABLE_JEMALLOC=OFF
cmake --build /tmp/oda-klee-build --target klee -j 4
ODA_ONLINE_PYTHON=/tmp/oda-online-venv/bin/python \
  python3 examples/online_summary/run_dynamic.py \
  --output evidence/online-state-aware-new --budget 90 \
  --state-aware-klee /tmp/oda-klee-build/bin/klee --legacy-table
```

需要 Clang/LLVM 13、CMake、Z3 与 SQLite 开发包，以及配置好的模型客户端。输出目录必须全新。`live-context-trace.txt` 逐次记录实际到达的状态；`events/site-*.json` 保存发给模型的提示词、状态、修改谓词、响应及摘要校验；`report.json` 保存真实依赖回放与覆盖率。缺少状态导出时拒绝将请求算作成功。

这仍是**接口可行性原型，不是完整的目标算法**：选点继续按到达次数，摘要仍是输入 `0..15` 的已核验查表，其他输入运行原函数；只支持无副作用的 `int(unsigned)` 叶子依赖。当前路径约束使提示词更具体，但返回的查表尚未据此缩小状态域或形成一般化的符号关系；内存写入摘要、谓词驱动选点、跨状态摘要缓存/失效、有限预算下的真实新 commit 覆盖收益都尚未实现。

## 非查表的符号表达式模式

指定 `--state-aware-klee` 时默认采用符号表达式模式，不再查表；只有显式 `--legacy-table` 才重现旧实验。LLM 在实际到达依赖函数时返回 `input_min`、`input_max_exclusive` 和一条位向量表达式，而不是每个输入的输出表。Python 用白名单 AST 编译表达式，穷举其建议区间（至多 4096 个输入）；Python 求值器和实际编译的 C 表达式解释器都须逐项匹配原函数的原生执行，不通过则原函数回退。通过后，将表达式指令交给预编译的 `expression_runtime.h`，由 KLEE 在**原符号输入**上执行加减乘、位运算和移位；区间外仍运行原函数。区间由模型提出，不固定为 `0..15`，且没有向 harness 添加 `klee_assume`。

```bash
ODA_ONLINE_PYTHON=/tmp/oda-online-venv/bin/python \
  python3 examples/online_summary/run_dynamic.py \
  --output evidence/online-expression-new --budget 90 \
  --state-aware-klee /tmp/oda-klee-build/bin/klee --symbolic-expression
```

`evidence/online-expression-final-20261026-05` 是真实模型／KLEE 实验：模型对 `complex_score` 给出四个位的求和表达式和 `0..4096` 保护区间，4096/4096 个输入通过原函数、Python 求值器和已编译 C 解释器的穷举校验。KLEE 日志中有 21 次表达式指令外部调用；生成的测试全部用真实依赖回放。基线/策略分别得到 5/7 个可回放测试，但修改行覆盖均为 1/1，策略更慢；它只验证非查表符号摘要机制，并未证明覆盖率提升。

当前模式仍限制无副作用的 `int(unsigned)` 叶子函数、可枚举的连续输入区间及白名单表达式语法；不能摘要指针/内存写入，也没有证明区间外的摘要行为（区间外一律走原函数）。动态选点仍按到达次数，不是谓词难度或求解成本驱动；下一步需要依赖成本信号和真实 commit 的等预算比较。

`evidence/online-state-aware-20261026-03` 与 `evidence/online-state-aware-20261026-04` 记录了两种被正确拒绝的候选：把当前路径以外的输入写成零，以及把目标函数的返回值当成依赖返回值。`evidence/online-state-aware-20261026-05` 的调整后提示词产生了通过原函数校验的摘要。同一依赖两次到达携带相反的奇偶路径约束；最终请求含符号输入、修改谓词、依赖实现与完整提示词。基线和策略分别回放 5/5、6/6 个测试，但修改行均为 1/1；策略总耗时更高。这只证明状态传递与受校验的应用/回退，不证明覆盖率提升。
