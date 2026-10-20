# 调用结构能否直接决定摘要：固定 libgit2 的实例

范围：独立实验目录 D:/libgit2-klee-oda，固定提交 1e9bbdc068642beb7cecd780d4c58e9571a0d787。不是 Wine 函数，也不是最新版 libgit2。部分实例来自同版本其他函数，不表示它们全部是当前 git_config_parse_int64 的直接依赖。

## 证据范围

本轮用原编译数据库和 Clang 13 检查 AST，另生成 -O0/-O2 LLVM IR。核对 upstream/fix.tar.gz 的 SHA-256，并确认涉及的 util.c、config.c 在源码包、WSL 源码和本地 artifacts 副本中字节一致。检查脚本和结果在 evidence/dependency-selection-20261019/inspect_calls.py、inspection.json。

本轮没有运行这些新增例子的 KLEE 性能或覆盖实验。因此下述“可能昂贵”“优先保留”是源码结构与输入上下文判断，不是已测得的性能结论。已有解析器耗时单独引用历史记录，不能混成新测量。

## 1. 有子调用，但可以是很小的确定工作量

artifacts/fix/src/util/util.c:257：

```c
int git__prefixncmp(const char *str, size_t str_n, const char *prefix)
{
    return prefixcmp(str, str_n, prefix, false);
}
```

AST 有一个对子函数 prefixcmp 的调用。辅助函数在 util.c:218，循环受 str_n 限制，大小写转换分支只在 icase 为真时执行。这里传入 false，不会进入该分支。

对于 git__prefixncmp(s, 1, "a")，最多处理一个循环迭代；到结尾可能再读取一个前缀字符。只要对象有效，就不涉及无界递归展开。不能因为它是非叶函数就认定值得付出 LLM 生成成本。它与原始 git__prefixcmp 的算法工作也很接近，但调用图分类不同。

结论：有子调用可以提高候选优先级，不足以证明成本高；需要看实际入参和可达分支。

## 2. 无子调用，但符号输入仍可引入探索成本

artifacts/fix/src/util/util.c:241：

```c
int git__prefixcmp(const char *str, const char *prefix)
{
    unsigned char s, p;

    while (1) {
        p = *prefix++;
        s = *str++;

        if (!p)
            return 0;

        if (s != p)
            return s - p;
    }
}
```

AST 没有 CallExpr，-O0/-O2 IR 也都没有普通函数调用。它仍然有逐字符循环、前缀结束判断和字符匹配判断。若输入/前缀较长且有关字符为符号值，执行器可能探索不同的结束或失配位置，并构造字符串比较约束。

若前缀只有一个确定字符，它又可能很便宜。因此这不是“该叶函数总是昂贵”的证据，而是“叶函数不保证低成本”的反例。这里不声称必然指数级路径增长。

结论：无子调用可以默认真实执行，但应保留成本超限后进入摘要候选的可能。

## 3. 同一源码，编译优化会改变叶/非叶分类

从本轮 actual LLVM IR 排除 llvm.* 调试/内建后得到：

| 函数 | -O0 的普通调用 | -O2 的普通调用 |
| --- | --- | --- |
| git__prefixcmp | 无 | 无 |
| git__prefixncmp | prefixcmp | 无 |
| git__linenlen | memchr | memchr |

git__prefixncmp 的子函数被内联后，IR 中变成叶函数。因此采用调用结构规则时必须说明统计层级、优化阶段和是否排除内建，不能把源级嵌套数和 KLEE 最终执行的调用层级混为一谈。

结论：单纯有/无调用的规则对构建配置敏感，不能代表固有复杂度。

## 4. 非叶函数可能包裹本次要测试的修改代码

artifacts/fix/src/libgit2/config.c:1469 中，git_config_parse_int32 调用 git_config_parse_int64，再检查结果能否放入 32 位整数；它还调用 git_error_set。

```c
if (git_config_parse_int64(&tmp, value) < 0)
    goto fail_parse;
```

这是当前目标 parse_int64 的调用者，不是它的下级依赖。如果后续从 parse_int32 或更上层配置接口测试同一修复，直接摘要包裹 parse_int64 的边界会绕过真正修改的代码，不能作为修改区域真实覆盖的证据。

结论：不论下级调用多少，只要整体替换会绕过受测修改区域，就要保护该边界。

## 5. 现有解析器是支持该启发式的一个实例，但不是充分证明

git__strntol64 的 AST 调用包括字符分类、乘法/加法溢出内建和错误报告。它确实是当前实验已选用的摘要对象。因此“优先查看非叶依赖”的想法有实用价值。

但源码中的乘法/加法辅助名称会展开成编译器内建，而不是继续调用一个庞大实现；输入是否包含空白、符号、其他进制也会改变可达路径。

历史 evidence/workflow-v2-20261015-r2/costs.json 记录：原解析器 fix 组 KLEE 约 37.565 秒，摘要 fix 组约 0.765 秒；模型生成约 71.193 秒，关系检查约 38.812 秒。仅替换后的 KLEE 阶段较快，不能由此断言首次生成的端到端成本更低。原解析器组仍使用诊断 No-op，不是所有依赖完整真实的基线。

这些历史数据不是修改区域覆盖增益的测量，也不能推广为所有非叶函数都有摘要收益。复用次数、缓存和输入上下文会影响生成成本能否摊销。

## 可采用的最小版本

1. 先排除会绕过受测修改区域的摘要边界，复用适用的现有实现/模型。
2. 对其余依赖：非叶函数优先列为摘要候选，叶函数默认真实执行。
3. 让调用入参、静态循环/分支和动态成本纠正这个初始分类；不要默认每次非叶调用都会执行所有下级函数。
4. 只有适用条件和必要关系可以表达、检查通过的候选才采用；失败回退，不随意返回常量。
5. 在真实新版本上测覆盖并计入生成/检查成本，比较全真实、只按调用结构、结合成本三种策略。

这是一种可先实现并用实验验证的启发式，不是由调用图直接推导出的最优选择规则。

## 检查过程中的修正

前两次检查在内联 prefixcmp 的 AST 范围定位处失败：GIT_INLINE 的起始位置使用 expansionLoc，旧提取器直接读取 offset。本轮只在独立证据脚本中处理宏位置，第三次检查通过，没有修改 fullflow.py 或原始源码。
