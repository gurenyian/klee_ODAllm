# 三个 Commit 的依赖选择与 LLM 摘要实验记录

日期：2026-10-19。结论：策略链已经在三个真实 libgit2 提交上跑通，真实调用项目配置的 LLM 六次。采用两个摘要，另一个候选因未降低探测成本而回退。**本轮没有提高所选修改行的覆盖率；计入生成、检查等成本后，三个案例总计费耗时均增加。** 这是流程试验及负面结果，不能作为 ISSTA 有效性结论。

## 1. 冻结的执行流程与标准

1. 从真实 commit/parent 元数据和完整源码归档确定受测目标、修改行；保护目标函数及修改依赖，不能用摘要跳过受测修改。另取 parent 原文件确认候选依赖函数体确实未改变。
2. 使用真实 `compile_commands.json` 和 Clang AST 识别普通调用与编译器内建。非叶函数优先列为候选；叶函数默认原实现。标准库保留 KLEE-uclibc，溢出宏保留内建语义。当前清单是冻结的目标函数切片，尚未实现全仓自动切片。
3. 对内部候选执行最长 5 秒、最多 512 个测试的真实实现探测。当前试验阈值：驱动墙钟至少 4.5 秒，或完成加未完成路径至少 64。非叶若便宜则保留；叶若超限则升级。**阈值是开发试验启发式；测到的是驱动整体成本，不能称为单次依赖的包含耗时。** 本轮全部有效探测正常完成，没有因错误退出而被误判为便宜。
4. 上下文包包含精确版本、原函数/调用者/辅助实现、AST 事实、输入构造和约束、对象与别名前提、观察字段、成本理由。由现有项目客户端读取本机配置，实际请求 `deepseek-chat`；保存提示、上下文、原始回复、结构化候选、响应 ID/模型/token/耗时和哈希。凭据不写入证据。
5. 每个候选两次请求：第一轮基本复制原实现，未采用；反馈要求按固定域简化，第二轮为实际受检候选。没有手工修改模型生成的函数语义。驱动由程序按预先冻结的域生成，不冒称 LLM 自动推断出来的输入域。
6. 检查结构/类型/前提；使用真实完整静态库对照依赖必要行为。整数/布尔为固定种子样本加边界，反转义穷举当前 12 字节字母表域；对输出参数采用两个初值。检查返回值、结果、结束指针或全部 21 字节缓冲区。不引入应用级正确输出 Oracle，采样检查也不是全域等价证明。
7. 在相同驱动上探测摘要。预先写入的采用规则要求候选通过检查、KLEE 正常运行，且墙钟不超过原探测的 90%；否则保留原实现。缓存记录版本/源码/调用点/输入域/观察范围/编译配置哈希；改变条件必须失效。当前是离线固定域的前提核验，没有运行时状态蕴含检查。
8. 每组总测试预算上限 300 秒；基线和策略使用相同输入域、KLEE 配置及原始目标函数。策略计入 AST/探测准备阶段（含编译）、两轮模型请求、行为检查/编译/摘要探测、策略编译、最终 KLEE 和原生回放。模型并行请求按各请求耗时之和保守计费。预留 10 秒回放；所有实际计费均低于 300 秒。共同的整库构建、固定驱动准备、事后覆盖导出/报告耗时均从两组排除。
9. 将 KTest 的 `raw` 输入解码，直接调用提交版本的完整真实静态库；原生回放中没有摘要和诊断 No-op。用 LLVM profile 统计 diff 新增的可执行行，另报告目标函数分支两侧覆盖；不把摘要或驱动自身覆盖算入指标。

**重要边界**：KLEE 对照使用真实函数切片，两个组共同复用历史 LLM 的 `git_error_set` No-op，排除了诊断 TLS 状态；其余指定依赖真实执行或按上述规则替换。`strlen` 等使用 KLEE-uclibc，不能称为系统 libc 原封执行。原生覆盖回放则使用全部真实库实现。当前流程是“离线探测→摘要→KLEE”，没有改造 KLEE 做同步运行时注入。

## 2. 三例原始目标代码与选择经过

案例选择沿用现有整数解析例，增加布尔解析以观察非叶候选和便宜非叶保留，再增加反转义以观察叶函数路径成本升级。筛选过的 `02a0d651` 同时引入目标与 `git__unescape`，摘要会跳过受测修改，故未采用该边界；`4c9134e5` 涉及带前后缀的缓冲区转义及分配，超出本轮固定无分配驱动范围，未纳入，并未声称其已经被测为昂贵。对应原始提交信息保存在证据根目录的 `metadata/`。本轮没有按覆盖增益筛掉负面结果。

### int64：`git_config_parse_int64`

提交 [1e9bbdc0](https://github.com/libgit2/libgit2/commit/1e9bbdc068642beb7cecd780d4c58e9571a0d787)，父提交 `95ff8c2baceb270469657663ded9934d5faf5627`。
提交说明：fix signed-int-overflow inconfig_parse_int64。指标仅覆盖 `src/libgit2/config.c` 中所选目标函数与新增行，不代表整个 commit。

```c
int git_config_parse_int64(int64_t *out, const char *value)
{
	const char *num_end;
	int64_t num;

	if (!value || git__strntol64(&num, value, strlen(value), &num_end, 0) < 0)
		goto fail_parse;

	switch (*num_end) {
	case 'g':
	case 'G':
		if (git__multiply_int64_overflow(&num, num, 1024))
			goto fail_parse;
		/* fallthrough */

	case 'm':
	case 'M':
		if (git__multiply_int64_overflow(&num, num, 1024))
			goto fail_parse;
		/* fallthrough */

	case 'k':
	case 'K':
		if (git__multiply_int64_overflow(&num, num, 1024))
			goto fail_parse;

		/* check that that there are no more characters after the
		 * given modifier suffix */
		if (num_end[1] != '\0')
			return -1;

		/* fallthrough */

	case '\0':
		*out = num;
		return 0;

	default:
		goto fail_parse;
	}

fail_parse:
	git_error_set(GIT_ERROR_CONFIG, "failed to parse '%s' as an integer", value ? value : "(null)");
	return -1;
}
```

| 依赖 | AST 分类 | 原实现探测（整个驱动墙钟/路径数） | 模型请求 | 最终处理 |
| --- | --- | --- | --- | --- |
| `git__strntol64` | 非叶 | 6.668s / 6 路径 | 请求 LLM | 采用摘要 |

- `git__strntol64`：checked=5057 sentinels=2 mismatches=0；原探测 6.668s，摘要探测 5.837s。最终：passed bounded behavior checks and pilot cost rule。候选、提示和 API 回执位于 `int64/llm/git__strntol64/attempt-2/`。

输入条件：`{"raw_bytes": 21, "selector_lengths": [1, 10, 16, 19], "suffixes": ["K", "M", "G"], "first_digit": "1..9", "remaining_digits": "0..9", "base": 0, "object_bytes": 21, "observations": ["return_status", "output integer", "end pointer for parser"], "nonaliasing": true, "excluded_effects": ["diagnostic_thread_local_state"]}`。
原始依赖代码见 `int64/original/`；逐调用清单见 `dependency-inventory.json`；最终 KLEE 程序见 `real.c`、`policy.c`；回放入口见 `native-replay.c`。

### boolean：`git_config_parse_bool`

提交 [6d63f4b6](https://github.com/libgit2/libgit2/commit/6d63f4b63af72aa41e41be3d7b3acaf5b093fd33)，父提交 `610dcaac065c0f27daca84b87795ed26926864f5`。
提交说明：config: Fix potential null value passed to %s。指标仅覆盖 `src/libgit2/config.c` 中所选目标函数与新增行，不代表整个 commit。

```c
int git_config_parse_bool(int *out, const char *value)
{
	if (git__parse_bool(out, value) == 0)
		return 0;

	/* git__parse_bool returns 0 for NULL, so this assertion should be correct */
	GIT_ASSERT_ARG(value);
	if (git_config_parse_int32(out, value) == 0) {
		*out = !!(*out);
		return 0;
	}

	git_error_set(GIT_ERROR_CONFIG, "failed to parse '%s' as a boolean value", value);
	return -1;
}
```

| 依赖 | AST 分类 | 原实现探测（整个驱动墙钟/路径数） | 模型请求 | 最终处理 |
| --- | --- | --- | --- | --- |
| `git__parse_bool` | 非叶 | 4.627s / 1 路径 | 请求 LLM | 采用摘要 |
| `git_config_parse_int32` | 非叶 | 3.818s / 8 路径 | 不请求 | 保留真实实现 |

- `git__parse_bool`：checked=5020 sentinels=2 mismatches=0；原探测 4.627s，摘要探测 1.040s。最终：passed bounded behavior checks and pilot cost rule。候选、提示和 API 回执位于 `boolean/llm/git__parse_bool/attempt-2/`。

输入条件：`{"raw_bytes": 21, "selector_lengths": [1, 10, 16, 19], "suffixes": [], "first_digit": "0..9 only for one digit; otherwise 1..9", "remaining_digits": "0..9", "base": 0, "object_bytes": 21, "observations": ["return_status", "output integer", "end pointer for parser"], "nonaliasing": true, "excluded_effects": ["diagnostic_thread_local_state"]}`。
原始依赖代码见 `boolean/original/`；逐调用清单见 `dependency-inventory.json`；最终 KLEE 程序见 `real.c`、`policy.c`；回放入口见 `native-replay.c`。

### unescape：`git_buf_text_unescape`

提交 [7bf87ab6](https://github.com/libgit2/libgit2/commit/7bf87ab6987cf6b9e166e23d2d9dbdcd2511fb32)，父提交 `693021262ba0eeac2923bbce1b2262717019c807`。
提交说明：Consolidate text buffer functions。指标仅覆盖 `src/buf_text.c` 中所选目标函数与新增行，不代表整个 commit。

```c
void git_buf_text_unescape(git_buf *buf)
{
	buf->size = git__unescape(buf->ptr);
}
```

| 依赖 | AST 分类 | 原实现探测（整个驱动墙钟/路径数） | 模型请求 | 最终处理 |
| --- | --- | --- | --- | --- |
| `git__unescape` | 叶 | 1.314s / 377 路径 | 请求 LLM | 保留真实实现 |

- `git__unescape`：checked=531441 sentinels=2 mismatches=0；原探测 1.314s，摘要探测 1.364s。最终：cost rule did not improve; retain real。候选、提示和 API 回执位于 `unescape/llm/git__unescape/attempt-2/`。

输入条件：`{"raw_bytes": 12, "encoding": "each raw byte 0..2 maps to a,b,backslash", "string_length": 12, "nul_index": 12, "object_bytes": 21, "observations": ["return_length", "all 21 mutable input bytes"], "nonaliasing": true}`。
原始依赖代码见 `unescape/original/`；逐调用清单见 `dependency-inventory.json`；最终 KLEE 程序见 `real.c`、`policy.c`；回放入口见 `native-replay.c`。


## 3. 实际结果

| Commit | 修改可执行行覆盖（基线→策略） | 目标函数分支侧覆盖 | 最终 KLEE 秒 | 总计费秒（含 LLM/检查） | 真实回放去重输入 |
| --- | --- | --- | --- | --- | --- |
| 1e9bbdc0 | 6/6 → 6/6 | 22/30 → 22/30 | 8.36 → 5.88s | 8.39 → 57.21s | 18 → 18 |
| 6d63f4b6 | 1/1 → 1/1 | 4/6 → 4/6 | 9.67 → 3.96s | 9.71 → 48.40s | 8 → 8 |
| 7bf87ab6 | 3/3 → 3/3 | 目标函数无分支 | 1.37 → 1.35s | 1.39 → 12.96s | 377 → 377 |

修改行覆盖率提升均为 0。分支指标属于目标函数，不能拿来称为整个 commit 的分支覆盖率；行覆盖 100% 也不代表断言真假两侧或整个函数全覆盖。`unescape` 的目标是迁移新增的短包装函数，修改区域本身缺少覆盖提升空间，因此尤其适合验证叶函数升级及回退机制，不适合作为有效性优势案例。

整数摘要只测得一次较小的探测降幅，布尔摘要明显减少孤立依赖探测耗时，但生成/检查开销没有被本轮目标探索摊薄；叶函数摘要检查通过却没有变快。**候选数量、摘要采用数量、KTest 数量和摘要代码内覆盖率都不是本课题的成功指标。** 当前例子证明决策链可执行，尚未证明方法能提高真实修改区域覆盖率。

## 4. 可追溯证据与限制

证据根目录：`D:\libgit2-klee-oda\evidence\multicommit-policy-20261019`。`results.json` 为最终结果，`audit.json` 回读确认源码/模型原始回复/编译候选/相同驱动/真实回放/预算对应；每例 `selection.json`、`adoption.json`、`dependency-inventory.json` 记录逐项决策。`coverage/baseline`、`coverage/policy` 保存原始 profile、LLVM 导出、带次数源码、输入和 metrics；`commands.jsonl` 保留命令、退出码和耗时。

六份新请求 receipt 证明 LLM 参与生成；第一轮和未采用的叶摘要都计入开销。每次模型回复中的原样代码另存为同目录 `summary.c`，便于直接阅读。未把缓存旧候选冒充本轮新生成。保留初始无效探测、第一次整库覆盖导出失败等工程排错日志，与正式有效重复分开：首次覆盖导出范围过大，后来限制到已冻结目标函数，复用了原有 KTest 和原生 profile，没有改变输入或为了覆盖结果重新运行 KLEE。

布尔候选仅在本轮非空数字字符串域内采用；模型说明中的完整布尔字面值行为不能当作已验证保证，其代码不能替代一般输入下的原函数。固定驱动的约束确保当前调用满足数字域，换成 `true/false` 等输入必须使该候选失效并回退真实实现。

局限：每例一次运行、有限输入域、人工冻结案例/目标/输入域、动态成本仅为驱动整体探测；数字案例仅采样核验；公共诊断模型与 KLEE-uclibc 仍有外部调用警告（见各 `*-klee.log.stderr`），未提供整库符号执行支持性证明；缓存清单尚非通用运行时缓存系统。覆盖统计只对应选定目标，不覆盖 commit 全部修改。当前数据不足以声称统计稳定加速或覆盖收益。

后续有效性实验应选择“基线在总预算内尚有未覆盖修改区域，且未修改内部依赖确实占据探索成本”的案例，再进行多次重复和阈值敏感性分析；不能把本轮零提升包装为覆盖率提高。

## 5. 复现

```powershell
Set-Location D:\libgit2-klee-oda
# 已保存的真实请求可回读；下列命令不会新增模型调用
python commit_policy_experiment.py record
# 从已冻结材料恢复计算阶段；已保存结果被保留
wsl -d Ubuntu-22.04 -u root -- python3 /mnt/d/libgit2-klee-oda/commit_policy_experiment.py validate
wsl -d Ubuntu-22.04 -u root -- python3 /mnt/d/libgit2-klee-oda/commit_policy_experiment.py evaluate
```

完整阶段为 `fetch → build → prepare_cases → generate → refine → validate → evaluate → record`；`generate/refine` 在 Windows 使用项目配置，`build/prepare_cases/validate/evaluate` 在 WSL 使用 Clang/KLEE，`record` 在 Windows 核验文件和 API 回执。现有同名成功阶段按证据复用，不删除旧目录以强行重跑。
