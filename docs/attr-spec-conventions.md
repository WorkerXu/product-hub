# 公开标注口径附录（指引）

自 2026-12-12 起，公开标注口径以 v3 为准，见 [attr-vocab/v3/conventions_v3.md](attr-vocab/v3/conventions_v3.md)。同目录还有：

- `concepts.json`：公开概念词表（同义写法、大类、品牌作用域、规格上下位关系）；
- `open_value_rules.json`：型号、机芯型号和 8 项硬参数的确定性解析规则；
- `normalization_and_rules.json`：格式归一参数和规则编号注册表；
- `truth_schema_v3.json`：封存真值的格式定义（只有格式，不含任何真值）；
- `manifest.json`：各文件的 SHA-256；
- `check_alignment.py`：附录、词表和标注规范的一致性检查脚本。

这些文件与 india 上的 `/root/attr-public/v3/` 同步，以 `manifest.json` 的摘要为准。附录与冻结规格冲突时，以 [attr-spec.md](attr-spec.md) 为准。

旧版（v2）附录内容见本文件的 git 历史。
