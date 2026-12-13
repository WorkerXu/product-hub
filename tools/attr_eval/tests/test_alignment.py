"""Unit tests (positive & negative) for docs/attr-vocab/v3/check_alignment.py rule prose alignment and probes."""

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
) -> str:
    """Construct a valid ANNOTATION_GUIDE.md carrying private sections + all R1.1-R9.6 appendix rules."""
    ca = _load_check_alignment_module()
    blocks, dups = ca.extract_rule_blocks(conv_md)
    assert not dups

    lines: list[str] = [
        "# M0 全品类属性抽取人工标注规范（合成正例指南）",
        "",
        "> **【严格隔离禁令】**",
        "> - **[R9.6] 严禁查看任何引擎输出**：人工标注过程严禁读取任何模型输出。",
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
        lines.append(f"  - *私有标注补充*：本条 `{rid}` 需按真值 Schema 填写证据与 `rule_refs`。")
        lines.append("")

    lines.extend([
        "---",
        "",
        "## 三、提交前校验命令（私有说明段）",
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
        self.assertIn("appendix_caliber_probes(4 probes)", out)
        self.assertIn("PASSED (0 errors)", out)

    def test_positive_guide_with_private_sections_and_formatting_variants_passes(self) -> None:
        guide_md = _build_valid_guide_from_appendix(
            self.conv_md,
            use_r51_bullets=True,
            fullwidth_variants=True,
        )
        with tempfile.TemporaryDirectory() as td:
            gp = Path(td) / "ANNOTATION_GUIDE.md"
            gp.write_text(guide_md, encoding="utf-8")
            rc, out = self._run_checker(OFFICIAL_VOCAB_DIR, gp)
            self.assertEqual(rc, 0, out)
            self.assertIn("guide_rule_text_alignment(33/33 rules)", out)
            self.assertIn("guide_caliber_probes(4 probes)", out)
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

    def test_negative_guide_reverting_cannot_determine_to_missing_must_fail(self) -> None:
        base_guide = _build_valid_guide_from_appendix(self.conv_md)

        # Case 1: Revert all "无法判定" in R2.2 and R3.1 back to "MISSING"
        reverted_all = base_guide.replace("无法判定", "MISSING")

        # Case 2: Revert only R2.2's visual "无法判定" -> "MISSING"
        reverted_r22 = base_guide.replace('记 `"无法判定"`（附 `image_evidences` 和原因）', '记 `"MISSING"`（附 `image_evidences` 和原因）')

        # Case 3: Revert only hardware_color occluded -> "MISSING"
        reverted_hw = base_guide.replace('五金被遮挡/不可辨时，真值记 `"无法判定"`', '五金被遮挡/不可辨时，真值记 `"MISSING"`')

        # Case 4: Keep appendix sentences verbatim AND append a contradictory private note
        contradict_appended = base_guide.replace(
            "本条 `R2.2` 需按真值 Schema 填写证据与 `rule_refs`。",
            "补充：看图白名单属性在文本缺失时看图仍不可辨或五金被遮挡时填 `\"MISSING\"`。",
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
        bad_r54 = base_guide.replace("`apparel_style`（18 类）", "`apparel_style`（16 类）")
        missing_r96 = re.sub(r"- \*\*\[R9\.6\][\s\S]*?(?=\n---)", "", base_guide)

        with tempfile.TemporaryDirectory() as td:
            for name, content in (
                ("bad_engine", bad_engine),
                ("bad_gemstone", bad_gemstone),
                ("bad_multicolor", bad_multicolor),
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
