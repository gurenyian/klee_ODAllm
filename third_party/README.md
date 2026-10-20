# 上游来源

`fixtures/` 中的原函数片段、commit 补丁，以及模型提示/上下文包含来自 [libgit2/libgit2](https://github.com/libgit2/libgit2) 的代码。

固定版本：

- `1e9bbdc068642beb7cecd780d4c58e9571a0d787`
- `6d63f4b63af72aa41e41be3d7b3acaf5b093fd33`
- `7bf87ab6987cf6b9e166e23d2d9dbdcd2511fb32`

对应归档中的原始 `COPYING`、`AUTHORS` 保存在 `libgit2/<commit>/`。完整源码归档的 SHA-256、父提交和修改信息保存在每例 `source-lock.json` 中。

模型响应中的 C 代码是历史生成的候选，所附检查结果只适用于记录的输入域；模型解释中的一般性描述不作为全域正确性保证。模型上下文保留原记录中的路径用于哈希和来源核验，不会按这些路径访问其他人的机器。

KLEE、LLVM、zlib、OpenSSL 等通过外部安装/链接使用，本仓库不附带其完整源码或二进制发行包。
