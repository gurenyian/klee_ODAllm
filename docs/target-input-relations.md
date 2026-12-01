# 目标谓词到输入关系

后续通用结构化规格、原代码验证与反例修复已接入 direct-link，详见 [结构化关系流程](structured-relations.md)。以下十进制模板保留为有明确来源标记的回退路径。

本流程接在 `run_offline.py` / `run_auto.py` 的 direct-link 路径中。它补充原来的 LLM 上下文拼接：支持的路径会真正求解；不支持的路径保留原因，不能计作推导成功。

## 实际处理顺序

1. `dynamic.discover` 使用各翻译单元原有编译参数提取 Clang AST，读取编译器整数宽度。保留宏展开后的运算，而不猜宏的语义。
2. `predicate_relations.CallerSlice` 把直接依赖的返回值、局部指针输出及输出指针后的字符读取作为待求变量，解释调用者的控制流。它保留短路逻辑、赋值后的新值、switch 的穿透执行，以及 add/sub/mul overflow 的数学结果与写回截断值。
3. `solve_relations` 根据当前组原代码回放的未覆盖行/分支选择 SMT 查询。给出可满足性、见证和投影区间。投影的最小值、最大值不能自动被视为连续、联合可达的输入域。
4. `input_relations.decimal_spec` 对支持的数值解析 ABI 提出受限十进制关系，并将输出约束代入，额外证明所报告的正数区间内不存在空洞。函数名、commit、目标行号、溢出阈值、后缀字节均不写死在生成器中。模板族本身是内置的，不能称为任意算法的自动发现。
5. 每条目标路径取最短可行十进制长度，组成适用域；调用点实际常量决定 base。程序化生成器产生无每位溢出检查的数值累积。长度、字符、指针非空及不重叠条件构成运行时 guard，其余输入执行原函数体。覆盖目标不会变成 Harness 中的 assume。
6. `verify_decimal` 编译真实原翻译单元和对比驱动，链接原依赖 bitcode，用 KLEE 比较返回值、数值和结束指针。遍历全部模板长度/base/后缀分区；每个分区的数字仍然符号化。超时、未完成路径、断言失败和未支持外部调用都不能获得通过证书。保留反例 KTest 与字段，后续 LLM 路径会收到验证反馈。
7. `direct_link._run_direct` 优先采用通过验证的模板。其他情形进入已有 LLM 路径。成功的模板流程不需要模型服务账户。生成、求解、验证、构建和中途覆盖反馈的时间计入 Policy 预算。
8. 下一轮前，`relation_feedback.original_feedback` 回放本组已经产生的测试，得到原代码覆盖反馈。结束报告分别记录替换函数进入情况和 `ODA_RELATION_FAST <candidate key>`，避免把进入 fallback 误认为执行了简化路径。

## 证据与判定

每个生成目录的 `relations/` 包含 `output-relations.json`、`input-relation.json` 和 `verification/verification.json`；后者保留命令、源码/函数体哈希、完成路径数、错误、反例和检查范围。`original-coverage/feedback.json` 是下一轮实际消费的覆盖反馈。

`bounded_verified` 仅表示指定适用域内的返回值/数值/结束指针关系验证完成。它不是整个仓库的等价性证明，也不能代替原代码回放。快路径命中、运行成本下降、原代码新增覆盖是三个不同指标，必须分别报告。

## 支持范围

- 调用者：直接调用、标量整数、直接局部输出绑定、比较、短路逻辑、基本算术、Clang 溢出 builtins、结构化 if、switch 穿透和直接 return。goto 前的目标可分析；goto 的目的地不继续推导。
- 输入摘要：当前确定性生成器支持 `int (int64_t *, const char *, size_t, const char **, int)` 的受限正十进制模板，必须经原代码验证。按目标所需长度生成，不要求完整重写通用解析器。
- 尚不支持的自动求逆：任意循环不变式、复杂指针别名/结构体图、跨多层调用的返回值变换、任意非线性函数、一般全局/TLS 效果等。遇到这些情况会报告 unsupported/partial/unavailable，保留原实现或进入已有候选生成路径。LLM 候选不会因此获得模板验证证书。

依赖：安装项目 `requirements.txt` 中的 `z3-solver`；原有 Clang、KLEE、llvm-cov/llvm-profdata 配置仍然适用。验证需要能够访问原始构建的 bitcode，不能仅提供一个缺少构建记录的汇总 JSON。
