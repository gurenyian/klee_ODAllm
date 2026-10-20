# libgit2 1e9bbdc 完整实验与实例讲解

> 本文保留最初 fullflow 实验的具体代码与结果。后续已新增上下文包及结构化关系流程，见 [调整说明](workflow-adjustment-20261015.md)；新旧结果独立保存。

本轮已完成依赖提取、原解析器基线、LLM 候选摘要、限定域等价核验、KLEE 字符串求解、真实库回放和 Clar 回归验证。19 个 KTest 在修复版真实库上全部符合数学预期，父提交有 9 次溢出输入回放失败；去重后的 8 个输入在 Clar 中分别为修复版 8/8、父提交 3/8。相邻边界 `8589934591G` 与 `8589934592G` 已由 KLEE 求解并完成真实库核对。

实验位于独立项目 `D:\libgit2-klee-oda`；本轮未修改 Wine 工程文件。前一聊天中完成的基线、摘要生成和验证记录已核查并沿用，本次续做了边界运行、重新汇总回放、Clar 和最终检查，没有将旧的固定六例结果当作本轮新结果。

## 1. 固定实验对象与判断标准

| 对象 | 本轮取值 |
| --- | --- |
| 修复提交 | `1e9bbdc068642beb7cecd780d4c58e9571a0d787` |
| 父提交 | `95ff8c2baceb270469657663ded9934d5faf5627` |
| 目标 | `git_config_parse_int64`，`src/libgit2/config.c` |
| WSL | 本机 `Ubuntu-22.04`，无远程执行 |
| 编译器 | Clang / LLVM 13.0.1 |
| KLEE | 3.2，STP / MiniSat，`--libc=uclibc` |
| 单次 KLEE 预算 | 60 秒、2048 MB |
| LLM | 通过现有客户端请求 `deepseek-chat`；提示、回复、JSON 均保留 |
| KLEE 输入域 | 12 字节对象：`[1-9][0-9]{9}[Gg]` 加 NUL |
| 观察 | 返回状态；仅成功时观察 `*out` |

上游修复把三处直接 `num *= 1024` 改成带溢出判断的乘法。G/g 后缀会依次经过 G、M、K 三层，每层乘以 1024，最终相当于乘以 `1024^3`。失败时应返回非零；成功时返回 0 且数值正确。测试不能只看“新旧结果不同”，还必须用独立数学计算判断谁正确。

两份源码归档的 SHA-256 已核对。最终 `verify` 又逐字节检查两版 `config.c`、`util.c`、`errors.c`、`integer.h`、`ctype_compat.h` 和 `deps/clar/clar.h`，与固定 SHA 的归档相同。Clar 集成只在隔离的 WSL 源码中额外添加两份测试文件。

证据：`../evidence/fullflow-20261015/source-manifest.json`、`clang-version.log`、`klee-version.log`、`verification.json`。

## 2. 如何提取依赖，如何决定分类

`fullflow.py prepare` 为两个提交分别构建真实库和 Clar，启用 CMake 的 `CMAKE_EXPORT_COMPILE_COMMANDS=ON`。工具从编译数据库取得该文件实际的包含路径、宏定义和语言选项，再调用 Clang AST，读取 `CallExpr` 绑定的函数声明。

这比只扫描名字更可靠。例如目标源码写的是 `git__multiply_int64_overflow`，在这台机器的 Clang 配置下，AST 看到的是宏展开后的 `__builtin_mul_overflow`。它不是一个需要另外生成 mock 的外部函数。工具同时记录原 token、展开位置、绑定名称和签名，并继续分析 `git__strntol64` 的下一层调用。

| 依赖 | 实际身份及影响 | 本轮处理与依据 |
| --- | --- | --- |
| `strlen` | 标准库函数，长度传给解析器 | 保留 libc 实现；由 KLEE uclibc 提供 |
| `git__multiply_int64_overflow` | 宏展开为乘法溢出内建操作，直接决定成功/失败 | 保留原宏和真实溢出语义 |
| `git__add_int64_overflow` | 解析器的传递依赖，展开为加法溢出内建操作 | 保留原宏 |
| `git__isspace` | 本配置展开到 libc 字符分类 | 保留宏及 libc 行为 |
| `git__strntol64` | 项目函数；返回值、解析整数、结束指针均影响后续行为 | 先跑原函数，再对照经过验证的限定域摘要 |
| `git_error_set` | 写入格式化错误与线程局部诊断状态 | 本次不读取诊断状态，LLM 生成 No-op；不验证错误文本 |

例如 `git__strntol64` 的 `num_end` 被解引用来决定后缀。如果仅让 LLM 随机返回一个整数，却没有正确设置 `num_end`，目标可能沿着错误路径运行。摘要必须同时保持三个观察量之间的关系。

提取出的直接及传递调用均有确定绑定。本轮在诊断、标准库和编译器内建操作处停止递归，不是扫描整个 libgit2 的所有函数。AST 调用提取由程序执行；“观察哪些副作用、如何分类”的规则由这个单目标实验适配器根据源码明确写出，并经人工复核及运行证据支持。目前没有实现通用数据流分类器，也不是让 LLM 独自裁定依赖是否重要。

证据：两版 `*-compile_commands.json`、`*-dependencies.json`、`*-ast-*.log`、`strlen-declaration.json`、`dependency-decisions.json`。实现入口：`fullflow.py` 中的 `ast_function` 和 `analyze`。

## 3. 先跑原实现，确认摘要是否有必要

`baseline` 把 AST 定位的原始目标函数和原解析器函数体组成 bitcode，保留真实的 `strlen`、字符分类和溢出宏。只有诊断状态按已声明的观察范围省略。因此这里的“原实现基线”指原解析逻辑，不等于整库所有诊断行为都参与 KLEE。

| 运行 | 完成路径 | 部分路径 | KTest | 断言错误文件 | 本次耗时 |
| --- | ---: | ---: | ---: | ---: | ---: |
| fix 原解析器 | 4 | 0 | 4 | 0 | 37.41 秒 |
| parent 原解析器 | 2 | 2 | 3 | 1 | 31.98 秒 |

父提交的部分路径因预期的 `ret != 0` 断言终止；不是超时后留下的未探索路径。KLEE 对同一位置的错误会去重，因此错误文件数、失败路径数和后续回放失败用例数可以不同。

基线可以在 60 秒内完成，所以解析摘要不是让本例“能够运行”的必要条件。接下来做摘要，是对缩小解析依赖成本的受控对照；若只求最小可行验证，原解析器方案本身已经可用。

## 4. LLM 摘要保留什么，怎样检查

这轮生成了诊断 No-op、解析摘要和 main，原始提示与响应都在证据目录。没有让 LLM 重写 `strlen` 或整数溢出内建操作。

解析摘要的前提为：`base == 0`、长度为 11、前十位是无前导零的十进制数字、后面是 G/g，且指针有效。该前提由入口约束和原始目标调用方式保证。所有十位十进制前缀都能放入 int64，因此这个依赖只需保持：

```text
返回值 = 0
*result = 前十个字符对应的十进制整数
*endptr = nptr + 10
```

例如输入 `8589934592G`：解析依赖本身成功返回 `8589934592`，结束指针指向 `G`。是否在乘以 `1024^3` 时溢出，仍由原始目标函数判断。摘要不提前判断后缀溢出，不添加 `klee_assume`，不创建新的符号输出，也不将结果随意符号化。

`summarized` 生成比较入口，对同一符号字符串同时调用原解析器和摘要，断言两者的返回值、数值、结束指针相等，并检查成功与指针位置。实际为 **2 条完成路径、0 部分路径、0 错误文件**，耗时 41.27 秒。这里的 2 条路径来自同一符号域的路径探索，不是仅检查两个固定字符串。

| 同一基础 main、相同预算 | 完成路径 | 部分路径 | KTest | 错误文件 | 耗时 |
| --- | ---: | ---: | ---: | ---: | ---: |
| fix 摘要版 | 2 | 0 | 2 | 0 | 0.79 秒 |
| parent 摘要版 | 1 | 1 | 2 | 1 | 0.79 秒 |

路径数变化来自解析器内部路径被摘要压缩；不能由 KTest 变少推断目标覆盖变差，也不能用路径数宣称完整源码覆盖。37.41 秒与 0.79 秒是本机本例单次观测，尚无多轮统计；摘要生成与等价验证成本也没有包含在这两项运行时间里。

证据：`parser_summary_prompt.txt`、`parser_summary_response.txt`、`parser_summary.json`、`parser_summary.c`、`fix-equivalence.c` 及其 KLEE 日志。

## 5. KLEE 如何生成测试，为什么增加边界目标

LLM 生成的基础入口执行 `klee_make_symbolic(input, sizeof(input), "input")`，符号化完整 12 字节对象。约束字符形态后，KLEE 自行求解字符串；不存在 `case_idx` 或上游固定字符串数组。

限制首位非零是为了避免 `base=0` 把前导零当成八进制。限制十位数字加 G/g，是为了聚焦这个提交的后缀乘法修复，并维持与前轮可比；这是实验边界，不能当作任意字符串测试。

main 将数字前缀累积为 `uint64_t`，以 `unsigned __int128` 计算 `prefix * 1024^3`。超出 `INT64_MAX` 时断言返回错误，否则检查返回 0 和完整输出值。导出脚本再用 Python 任意精度整数独立计算同一数学预期。

基础入口能找到溢出，但路径代表值不一定紧邻阈值。于是让 LLM 生成第二个 main，保持完全相同的字符约束，仅增加数学分支目标：

```text
limit = floor(INT64_MAX / 1024^3) = 8589934591
prefix == limit       -> 必须成功，输出等于数学乘积
prefix == limit + 1   -> 必须失败
其他 prefix          -> 保持原来的成功/溢出判断
```

没有把输入约束为这两个具体字符串；是让 KLEE 遇到上述分支时，求解满足条件的字符。最终检查也确认两个 main 的 `klee_assume` 列表相同。

边界入口结果：fix **4 完成 / 0 部分 / 4 KTest / 0 错误**；parent **2 完成 / 2 部分 / 4 KTest / 2 个断言错误文件**。生成了两个紧邻阈值的字符串：

| 输入 | Python 精确乘积 | 数学预期 | fix 真实库 | parent 真实库 |
| --- | ---: | --- | --- | --- |
| `8589934591G` | 9223372035781033984 | 有效 | ret=0，out 正确 | ret=0，out 正确 |
| `8589934592G` | 9223372036854775808 | 超过 INT64_MAX 1 | ret=-1 | 错误 ret=0，out=-9223372036854775808 |

最大有效边界与上游例子相同，但其本轮来源是 KLEE 的数学分支求解，来源映射在 `testcases.json` 中；最小溢出边界补充了基础入口未选出的相邻值。

## 6. 把每份 KTest 放回真实库

`replay` 读取二进制 KTest，检查对象名、长度、字符格式和原始字节，导出来源与预期。原解析器两版共 7 份、摘要两版共 4 份、边界两版共 8 份，合计 **19 份**；摘要等价检查的 2 份 KTest 不计入目标函数回放集合。

原生回放使用同一个基础 LLM main，把其中目标调用链接到完整真实 `libgit2.so`，通过 `libkleeRuntest` 和 `KTEST_FILE` 读取原 KTest。两版库分别设置加载路径；原库里的解析、长度计算、诊断和乘法都真实执行，不使用 KLEE 摘要。

另外运行实际返回值检查器记录 ret/out；最终脚本核对每次数学判断与原生断言退出是否一致。失败时 out 不属于有效输出，不用它判断修复版是否正确。

| 真实库 | 19 份 KTest 符合预期 | 不符合预期 | 8 个不同输入中的有效/溢出分布 |
| --- | ---: | ---: | --- |
| fix | 19 | 0 | 3 个有效值、5 个溢出值，全部正确处理 |
| parent | 10 | 9 | 3 个有效值正确、5 个溢出值错误接受 |

9 是带重复来源的失败回放次数，5 是不同失败字符串数。父版回放中的 SIGABRT 来自测试入口发现错误返回后触发断言，不应描述为真实库自行崩溃。

父版的有符号溢出在 C 语言中属于未定义行为。这里记录的是本次 Clang、Debug 构建和本机运行的具体表现，不能推广到任意优化级别或平台。修复版本使用具备明确溢出检测语义的内建操作，并在溢出时返回失败。

完整的 8 个输入、精确乘积和实际返回值见 `../evidence/fullflow-20261015/testcases.md`；每份来源见 `testcases.json`，逐次观察和退出状态见 `native-results.json` 与 `replay-*.log`。

## 7. Clar 怎样辅助 KLEE

本轮使用原版 Clar 注册、断言和运行框架，没有重写框架。Clar 与 KLEE 分别承担三个可区分的检查：

1. **先确认原始测试可运行。** 两版各运行 `config::read`：fix 51/51、parent 50/50。父版原来没有修复新增的溢出测试，因此“父版原测试全通过”不意味着没有这个缺陷。
2. **把 KLEE 字符串沉淀成原生回归。** 从 19 份 KTest 去重为 8 个字符串，脚本生成 `tests/libgit2/config/klee_generated.c`。合法值检查 ret 和完整 64 位结果；溢出值检查返回失败。两版使用相同测试文本和期望。
3. **用上游原有 oracle 独立核对修复。** 将修复提交的 `number_suffix_overflow` 测试原样移植到另一测试 suite，仅改函数名。两版都执行它，避免只依赖 LLM main。

例如 KLEE 生成的最小溢出值变成：

```c
void test_config_klee_generated__case_003(void) {
    int64_t out = 0;
    int ret = git_config_parse_int64(&out, "8589934592G");
    cl_must_fail(ret);
}
```

这里的具体字符串由 KTest 导出，期望由 Python 数学 oracle 生成。Clar 是执行框架，不负责自己发明正确答案。成功例使用 `cl_assert_equal_i`；已检查本提交的 Clar 宏先转为 `intmax_t`，没有把 int64 结果截断到 int32。

| Clar 测试组 | fix | parent |
| --- | --- | --- |
| 原始 `config::read` | 51 通过 / 0 失败 | 50 通过 / 0 失败 |
| KLEE 生成、去重后的回归 | 8 通过 / 0 失败 | 3 通过 / 5 失败 |
| 移植的上游溢出回归 | 1 通过 / 0 失败 | 0 通过 / 1 失败 |

父版上游回归测试在首个失败断言停止，因此 1 个失败测试函数不能解释为其内部所有断言都已执行。原始 config::read 和这两个新增组均完成 TAP 计数核对，没有新增跳过。没有运行整个 libgit2 全量测试套件。

正确运行器名称为 `config::klee::generated` / `config::klee::regression`，因为 Clar 将路径和命名单下划线转换成分隔符；此前首次写成 `config::klee_generated` 没有匹配，已修正并真正执行测试。

## 8. 每一步的命令和复核入口

所有原始产物集中在 `D:\libgit2-klee-oda\evidence\fullflow-20261015`。`commands.jsonl` 按执行顺序保存命令、cwd、耗时和退出状态，保留此前失败重试；同名阶段日志保存该阶段最新一次输出。prompt/response 文件保存 LLM 生成依据；本轮续做没有再次向模型请求已有摘要。

完整阶段顺序如下，命令均在本机 WSL 的 `/mnt/d/libgit2-klee-oda` 运行：

```bash
python3 fullflow.py prepare
python3 fullflow.py analyze
python3 generate_fullflow.py main
python3 generate_fullflow.py error
python3 fullflow.py baseline
python3 fullflow.py clar_original
python3 generate_fullflow.py parser
python3 fullflow.py summarized
python3 generate_fullflow.py boundary
python3 fullflow.py boundary
python3 fullflow.py replay
python3 fullflow.py clar_generated
python3 fullflow.py verify
```

这是本次阶段顺序的记录。脚本固定服务于该提交和该证据目录，KLEE 不覆盖已有输出目录；不要直接在当前证据上再次执行整条生成链。需要全新重复实验时，应复制实验脚本并将 `fullflow.py` 的 OUT/WORK、`generate_fullflow.py` 的 out 改为全新的对应目录；LLM JSON 缓存也要明确选择复用或重新生成。新实验不是本次工作的必要步骤。

当前证据可以直接复核，无须重新生成或安装环境。Windows PowerShell：

```powershell
wsl -d Ubuntu-22.04 --user root --cd /mnt/d/libgit2-klee-oda -- python3 fullflow.py verify
```

WSL 源码和构建目录由前轮 root 创建，构建和 Clar 阶段沿用该用户以匹配已有权限。本次没有改变目录权限。`verify` 检查源码归档、AST 已解析调用、KLEE 结束统计和错误类型、KTest 字节、Python 数学期望、真实库观察、回放断言与 Clar TAP，并输出 `verification.json` 和可读的 `testcases.md`。它复核已保存证据，不是重新运行 KLEE。若希望实际重放当前 19 份输入，可先运行 `fullflow.py replay`，再执行 `verify`。

## 9. 这次能证明什么，尚未覆盖什么

证据支持：在声明的十位十进制 G/g 输入域、当前 KLEE 模型及原生构建下，修复版通过上述检查；父提交对 KLEE 发现的 5 个不同溢出字符串错误接受，真实库回放和 Clar 都复现差异。解析摘要对返回状态、解析数值、结束指针的限定域符号等价检查也通过。

不外推到空指针、空白、正负号、八/十六进制、K/M 后缀或任意长度字符串。上游 Clar 含有 k/m 的具体案例，这能增加明确的回归检查，不能替代那些输入域的符号探索。诊断错误文本、线程局部状态不在本次观察集合；扩大观察范围就要重新审查 No-op 是否成立。

本轮 `strlen` 来自 libc，没有旧摘要的 32 字节循环上界。编译日志保留继承 C90 选项引起的声明风格警告，KLEE 日志保留 libc 启动环境中的 POSIX 外部函数警告；本次没有目标依赖缺失、超时或非预期错误，但仍需限定于该模型的执行语义。

这是一份单提交、有限输入域、可复核的研究实验，不是通用提交扫描器，也不构成整个 libgit2 正确性或完整覆盖率的结论。
