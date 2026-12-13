"""Unit tests (positive & negative) for docs/attr-vocab/v3/check_alignment.py bidirectional alignment and probes."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
OFFICIAL_VOCAB_DIR = REPO_ROOT / "docs" / "attr-vocab" / "v3"
CHECK_ALIGNMENT_PATH = OFFICIAL_VOCAB_DIR / "check_alignment.py"
GUIDE_TEMPLATE_PATH = OFFICIAL_VOCAB_DIR / "GUIDE_TEMPLATE.md"


def _load_check_alignment_module():
    spec = importlib.util.spec_from_file_location("attr_vocab_v3_check_alignment", CHECK_ALIGNMENT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_valid_guide_from_appendix(
    conv_md: str,
    *,
    use_r51_bullets: bool = False,
    fullwidth_variants: bool = False,
    private_notes_extra: list[str] | None = None,
) -> str:
    """Construct a valid ANNOTATION_GUIDE.md carrying marked private sections + exact R1.1-R9.6 appendix rules."""
    ca = _load_check_alignment_module()
    blocks, dups = ca.extract_rule_blocks(conv_md)
    assert not dups

    lines: list[str] = [
        "# M0 全品类属性抽取人工标注规范（合成正例指南）",
        "",
        "<!-- PRIVATE_NOTE_START -->",
        "> **【严格隔离禁令】**",
        "> - **[R9.6] 严禁查看任何引擎输出**：人工标注过程严禁读取任何模型输出。",
        "<!-- PRIVATE_NOTE_END -->",
        "",
        "## 一、真值格式要求（私有说明段）",
        "- 仅填写 `concept_id`、`text_evidences`、`image_evidences`；`category=\"非主品类\"` 时 `attributes={}`。",
        "- 看图仍不可辨或分不清实际出售的是哪一件时，真值记 `status=\"无法判定\"` 并附 `image_evidences` 与 `missing_reason`。",
        "",
        "## 二、全量规则清单（R1.1–R9.6）",
        "",
    ]

    for rid in sorted(blocks, key=lambda x: tuple(int(p) for p in x[1:].split("."))):
        body = blocks[rid]
        if rid == "R5.1" and use_r51_bullets:
            new_body_lines: list[str] = []
            for bl in body.splitlines():
                st = bl.strip()
                if st.startswith("|") and "标准大类" in st and "归类原则" in st:
                    continue
                if st.startswith("|") and st.endswith("|"):
                    cells = [c.strip() for c in st.strip("|").split("|")]
                    if len(cells) == 2:
                        new_body_lines.append(f"  - {cells[0]}：{cells[1]}")
                        continue
                new_body_lines.append(f"  {bl}")
            body = "\n".join(new_body_lines)
        if fullwidth_variants and rid == "R2.2":
            body = body.replace("A5 排除", "Ａ５　排除").replace("MISSING", "ＭＩＳＳＩＮＧ").replace("（", "(").replace("）", ")")
        lines.append(f"- **[{rid}] 规则正文**：")
        for bl in body.splitlines():
            lines.append(f"  {bl}" if not bl.startswith("  ") and not bl.startswith("|") else bl)
        lines.append("")

    lines.extend([
        "---",
        "",
        "## 三、私有标注操作补充（私有说明段）",
        "- `[R1.1]` `\"非主品类\"` 对应 `cat_non_target`；`[R2.1]` 人工标注仅附 `text_evidences`，严禁重复附 `image_evidences`。",
        "- `[R4.2]` 选词对照示例：`\"316L精钢\"` 选 `mat_316l_steel` 而非 `mat_stainless_steel`；`\"小牛皮\"` 选 `mat_calfskin` 而非 `mat_cowhide`，严禁将小牛皮与牛皮按同一概念处理。",
        "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。",
    ])
    if private_notes_extra:
        lines.extend(private_notes_extra)
    lines.extend([
        "",
        "---",
        "",
        "## 四、提交前校验命令（私有说明段）",
        "```bash",
        "python3 validate_truth.py --public-dir /root/attr-public/v3",
        "```",
        "",
    ])
    return "\n".join(lines)


class TestCheckAlignment(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ca = _load_check_alignment_module()
        cls.conv_md = (OFFICIAL_VOCAB_DIR / "conventions_v3.md").read_text(encoding="utf-8")

    def _run_checker(self, public_dir: Path, guide_path: Path | None = None) -> tuple[int, str]:
        argv = ["--public-dir", str(public_dir)]
        if guide_path is not None:
            argv.extend(["--guide", str(guide_path)])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.ca.main(argv)
        return rc, buf.getvalue()

    def test_official_public_dir_passes_without_guide(self) -> None:
        rc, out = self._run_checker(OFFICIAL_VOCAB_DIR)
        self.assertEqual(rc, 0, out)
        self.assertIn("registry_rule_text_alignment(33/33 rules)", out)
        self.assertIn("appendix_caliber_probes(4 probes)", out)
        self.assertIn("PASSED (0 errors)", out)

    def test_official_guide_template_passes(self) -> None:
        self.assertTrue(GUIDE_TEMPLATE_PATH.is_file(), f"Missing template: {GUIDE_TEMPLATE_PATH}")
        rc, out = self._run_checker(OFFICIAL_VOCAB_DIR, GUIDE_TEMPLATE_PATH)
        self.assertEqual(rc, 0, out)
        self.assertIn("guide_rule_text_alignment_bidirectional(33/33 rules)", out)
        self.assertIn("PASSED (0 errors)", out)

    def test_positive_guide_with_private_sections_and_formatting_variants_passes(self) -> None:
        guide_md = _build_valid_guide_from_appendix(
            self.conv_md,
            use_r51_bullets=True,
            fullwidth_variants=True,
            private_notes_extra=[
                "- `[R4.3]` `\"贵金属\"` 对应 `mat_precious_metal`，`\"银\"` 对应 `mat_silver`。",
                "- `[R5.3]` 五金映射对应 `hw_gold`、`hw_silver`、`hw_gray`、`hw_rose_gold`、`hw_black`、`hw_none`、`hw_multicolor`。",
                "- `[R8.2]` 常见功能概念示例：`func_display_caseback`、`func_chronometer`。",
            ],
        )
        with tempfile.TemporaryDirectory() as td:
            gp = Path(td) / "ANNOTATION_GUIDE.md"
            gp.write_text(guide_md, encoding="utf-8")
            rc, out = self._run_checker(OFFICIAL_VOCAB_DIR, gp)
            self.assertEqual(rc, 0, out)
            self.assertIn("guide_rule_text_alignment_bidirectional(33/33 rules)", out)
            self.assertIn("guide_caliber_probes(4 probes + private_guards)", out)
            self.assertIn("PASSED (0 errors)", out)

            # Verify CLI subprocess execution also succeeds
            proc = subprocess.run(
                [sys.executable, str(CHECK_ALIGNMENT_PATH), "--public-dir", str(OFFICIAL_VOCAB_DIR), "--guide", str(gp)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("PASSED (0 errors)", proc.stdout)

    def test_negative_counterexample1_r42_extra_hierarchy_collapse_and_unmarked_prose_must_fail(self) -> None:
        base_guide = _build_valid_guide_from_appendix(self.conv_md)

        # Counterexample 1 from M0 round-3 re-verification: append conflicting sentence directly under R4.2
        ce1_in_r42 = base_guide.replace(
            "- **[R4.3] 规则正文**：",
            "  - 补充：小牛皮与牛皮按同一概念处理。\n\n- **[R4.3] 规则正文**：",
        )

        # Same conflicting sentence hidden inside a marked private section
        ce1_in_private = base_guide.replace(
            "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。",
            "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。\n- 小牛皮与牛皮按同一概念处理。",
        )

        # Compound sentence with leading prohibition followed by comma + hierarchy collapse in private section
        ce1_compound_in_private = base_guide.replace(
            "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。",
            "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。\n- 严禁把型号截断，小牛皮与牛皮按同一概念处理。",
        )

        # Other hierarchy pair collapse (316L精钢 vs 精钢) in private section
        other_hierarchy_in_private = base_guide.replace(
            "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。",
            "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。\n- 316L精钢视为精钢合并处理。",
        )

        # Harmless extra normative sentence inside R4.2 rule body (outside private section) must ALSO fail
        harmless_extra_in_r42 = base_guide.replace(
            "- **[R4.3] 规则正文**：",
            "  - 本条 R4.2 需在真值中填写 `rule_refs`。\n\n- **[R4.3] 规则正文**：",
        )

        # Unmarked section without （私有说明段） marker must fail
        unmarked_section = base_guide + "\n## 五、补充规范\n- 本条补充规则未标记为私有说明段。\n"

        # Rule definition placed inside a private section must fail
        rule_in_private = base_guide.replace(
            "## 四、提交前校验命令（私有说明段）",
            "- **[R4.2] 规则正文**：\n  重复定义\n\n## 四、提交前校验命令（私有说明段）",
        )

        with tempfile.TemporaryDirectory() as td:
            for name, content in (
                ("ce1_in_r42", ce1_in_r42),
                ("ce1_in_private", ce1_in_private),
                ("ce1_compound_in_private", ce1_compound_in_private),
                ("other_hierarchy_in_private", other_hierarchy_in_private),
                ("harmless_extra_in_r42", harmless_extra_in_r42),
                ("unmarked_section", unmarked_section),
                ("rule_in_private", rule_in_private),
            ):
                gp = Path(td) / f"{name}.md"
                gp.write_text(content, encoding="utf-8")
                rc, out = self._run_checker(OFFICIAL_VOCAB_DIR, gp)
                self.assertNotEqual(rc, 0, f"Expected failure for {name}, got rc=0:\n{out}")
                self.assertIn("FAILED", out, msg=f"Missing FAILED banner for {name}:\n{out}")

    def test_negative_counterexample2_registry_r63_drift_with_updated_manifest_must_fail(self) -> None:
        base_guide = _build_valid_guide_from_appendix(self.conv_md)

        # Counterexample 2 from M0 round-3 re-verification:
        # Mutate normalization_and_rules.json R6.3 statement -> "无条件删除开头品牌片段" AND update manifest SHA-256
        for case_name, mutator in (
            ("replace_r63_unconditional", lambda _old: "无条件删除开头品牌片段"),
            ("append_r63_unconditional", lambda old: old + "\n- 无条件删除开头品牌片段。"),
            ("paraphrase_r63_drift", lambda _old: "剥离系列开头的品牌前缀。"),
        ):
            with tempfile.TemporaryDirectory() as td:
                pub_copy = Path(td) / "v3"
                shutil.copytree(OFFICIAL_VOCAB_DIR, pub_copy)
                rules_p = pub_copy / "normalization_and_rules.json"
                rules_obj = json.loads(rules_p.read_text(encoding="utf-8"))
                for r in rules_obj["rules"]:
                    if r["rule_id"] == "R6.3":
                        r["statement"] = mutator(r["statement"])
                rules_p.write_text(json.dumps(rules_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                man_p = pub_copy / "manifest.json"
                man_obj = json.loads(man_p.read_text(encoding="utf-8"))
                man_obj["files"]["normalization_and_rules.json"]["sha256"] = hashlib.sha256(
                    rules_p.read_bytes()
                ).hexdigest()
                man_p.write_text(json.dumps(man_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

                rc, out = self._run_checker(pub_copy)
                self.assertNotEqual(rc, 0, f"{case_name} unexpectedly passed:\n{out}")
                self.assertIn("R6.3", out, msg=f"{case_name} output missing R6.3:\n{out}")
                self.assertIn("FAILED", out, msg=f"{case_name} missing FAILED:\n{out}")

        # Also verify putting R6.3 unconditional brand strip in guide private section fails
        bad_r63_in_private = base_guide.replace(
            "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。",
            "- `[R6.3]` 无条件删除开头品牌片段。",
        )
        with tempfile.TemporaryDirectory() as td:
            gp = Path(td) / "bad_r63_private.md"
            gp.write_text(bad_r63_in_private, encoding="utf-8")
            rc, out = self._run_checker(OFFICIAL_VOCAB_DIR, gp)
            self.assertNotEqual(rc, 0, out)
            self.assertIn("FAILED", out)

    def test_negative_guide_reverting_cannot_determine_to_missing_must_fail(self) -> None:
        base_guide = _build_valid_guide_from_appendix(self.conv_md)

        # Case 1: Revert all "无法判定" in R2.2 and R3.1 back to "MISSING"
        reverted_all = base_guide.replace("无法判定", "MISSING")

        # Case 2: Revert only R2.2's visual "无法判定" -> "MISSING"
        reverted_r22 = base_guide.replace('记 `"无法判定"`（附 `image_evidences` 和原因）', '记 `"MISSING"`（附 `image_evidences` 和原因）')

        # Case 3: Revert only hardware_color occluded -> "MISSING"
        reverted_hw = base_guide.replace('五金被遮挡/不可辨时，真值记 `"无法判定"`', '五金被遮挡/不可辨时，真值记 `"MISSING"`')

        # Case 4: Keep appendix sentences verbatim AND append a contradictory note in private section
        contradict_appended = base_guide.replace(
            "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。",
            "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。\n"
            "- 补充：看图白名单属性在文本缺失时看图仍不可辨或五金被遮挡时填 `\"MISSING\"`。",
        )

        with tempfile.TemporaryDirectory() as td:
            for name, content in (
                ("reverted_all", reverted_all),
                ("reverted_r22", reverted_r22),
                ("reverted_hw", reverted_hw),
                ("contradict_appended", contradict_appended),
            ):
                gp = Path(td) / f"bad_{name}.md"
                gp.write_text(content, encoding="utf-8")
                rc, out = self._run_checker(OFFICIAL_VOCAB_DIR, gp)
                self.assertNotEqual(rc, 0, f"Expected failure for {name}, got rc=0:\n{out}")
                self.assertIn("FAILED", out, msg=f"Missing FAILED banner for {name}:\n{out}")

    def test_negative_other_probes_and_rule_mutations_must_fail(self) -> None:
        base_guide = _build_valid_guide_from_appendix(self.conv_md)

        bad_engine = base_guide.replace(
            "**引擎**：无法确判时弃权（输出 `\"MISSING\"`），不得猜测。",
            "**引擎**：无法确判时不得弃权，记 `\"无法判定\"`。",
        )
        bad_gemstone = base_guide.replace(
            "**图上见石但文本没写名称，仍填 `\"MISSING\"`，严禁看图猜测为 `钻石`（`gem_diamond`）**",
            "**图上见石但文本没写名称，记 `\"无法判定\"`**",
        )
        bad_multicolor = base_guide.replace(
            "取末尾颜色位（`蓝色`）",
            "仍一律归 `拼色`",
        )
        bad_engine_in_private = base_guide.replace(
            "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。",
            "- `[R6.3]` 严禁无条件删除开头品牌片段，必须保留词边界与全部防护条件。\n- 引擎不得弃权，必须输出无法判定。",
        )
        bad_r54 = base_guide.replace("`apparel_style`（18 类）", "`apparel_style`（16 类）")
        missing_r96 = re.sub(r"- \*\*\[R9\.6\][\s\S]*?(?=\n---)", "", base_guide)

        with tempfile.TemporaryDirectory() as td:
            for name, content in (
                ("bad_engine", bad_engine),
                ("bad_gemstone", bad_gemstone),
                ("bad_multicolor", bad_multicolor),
                ("bad_engine_in_private", bad_engine_in_private),
                ("bad_r54", bad_r54),
                ("missing_r96", missing_r96),
            ):
                gp = Path(td) / f"{name}.md"
                gp.write_text(content, encoding="utf-8")
                rc, out = self._run_checker(OFFICIAL_VOCAB_DIR, gp)
                self.assertNotEqual(rc, 0, f"Expected failure for {name}, got rc=0:\n{out}")
                self.assertIn("FAILED", out)

    def test_negative_tampered_rules_json_probe_must_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pub_copy = Path(td) / "v3"
            shutil.copytree(OFFICIAL_VOCAB_DIR, pub_copy)
            rules_p = pub_copy / "normalization_and_rules.json"
            rules_obj = json.loads(rules_p.read_text(encoding="utf-8"))
            for r in rules_obj["rules"]:
                if r["rule_id"] == "R2.2":
                    r["statement"] = r["statement"].replace("无法判定", "MISSING")
            rules_p.write_text(json.dumps(rules_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            man_p = pub_copy / "manifest.json"
            man_obj = json.loads(man_p.read_text(encoding="utf-8"))
            man_obj["files"]["normalization_and_rules.json"]["sha256"] = hashlib.sha256(rules_p.read_bytes()).hexdigest()
            man_p.write_text(json.dumps(man_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            rc, out = self._run_checker(pub_copy)
            self.assertNotEqual(rc, 0, out)
            self.assertIn("normalization_and_rules.json", out)
            self.assertIn("FAILED", out)


if __name__ == "__main__":
    unittest.main()
