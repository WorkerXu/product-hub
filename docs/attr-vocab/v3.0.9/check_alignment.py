#!/usr/bin/env python3
"""Automated alignment & consistency checker for /root/attr-public/v3.0.9 and ANNOTATION_GUIDE.md."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

try:
    import jsonschema
except ImportError:  # pragma: no cover
    jsonschema = None

_TM_SENTINEL = "\uE000"
_PUNCT_MAP = str.maketrans({
    "，": ",", "、": ",", "；": ";", "：": ":", "。": ".",
    "（": "(", "）": ")", "【": "[", "】": "]", "“": '"', "”": '"',
    "「": '"', "」": '"', "『": '"', "』": '"', "‘": "'", "’": "'",
    "—": "-", "–": "-", "－": "-", "−": "-", "•": "·", "・": "·", "∙": "·",
    "／": "/", "＋": "+", "＊": "*", "×": "*", "！": "!", "？": "?",
})
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\ufeff\u00ad\u2060]")
_AROUND_PUNCT_RE = re.compile(r"\s*([,;:.()\[\]\"'\-·/+*])\s*")
_BETWEEN_ZH_EN_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[a-z0-9])|(?<=[a-z0-9])\s+(?=[\u4e00-\u9fff])")
_BETWEEN_ZH_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_STANDALONE_TM_RE = re.compile(r"(?<![a-z0-9])\s*tm\s*(?![a-z0-9])")
_RULE_DEF_LINE_RE = re.compile(r"^(?:#{1,6}\s+(?:\d+\.\s+)?|\d+\.\s+|-\s+)\*\*\[(R[1-9]\.\d+)\]([^\n]*)")
_TABLE_SEP_RE = re.compile(r"^\s*\|(?:\s*:?-+:?\s*\|)+\s*$")
_ITALIC_LABEL_RE = re.compile(r"(?:^|(?<=[\s\-:：]))\*([\u4e00-\u9fff][^*\/\n]{0,24}?)\*(?=$|[\s:：,，.。;；])")
_LABEL_ONLY_SENT_RE = re.compile(r"^(?:虚构正反例|正反例|正例|反例|示例|例|易混例|易混边界|变更说明|适用于):?$")
_VISUAL_UNDET_PAT = re.compile(
    r"看图仍?不可辨|看图不可判|图像?(?:遮挡|反光|模糊)|图片不可判|五金(?:完全)?(?:被)?遮挡|分不清实际出售的是哪一件"
)
_GEM_UNNAMED_PAT = re.compile(r"见石(?:无名|无文本名称|[^.]*?(?:没写|未写)名称)")
_PRIVATE_START_RE = re.compile(r"^\s*<!--\s*PRIVATE_NOTE_START\s*-->\s*$")
_PRIVATE_END_RE = re.compile(r"^\s*<!--\s*PRIVATE_NOTE_END\s*-->\s*$")
_PRIVATE_HEADING_RE = re.compile(
    r"^(#{1,6})\s+(?:.*?(?:（|\(|【)\s*私有说明段?\s*(?:）|\)|】)|私有说明段?(?:[:：]|\s|$))"
)
_PROHIBITION_PREFIX_RE = re.compile(r"(?:严禁|禁止|不得|不可|不能|切勿|勿|绝不|不应|并非|不是|不按|不视为|不将|勿将|无需|不可按|不以|不许)")
_SEPARATION_GUARD_RE = re.compile(
    r"(?:!=|≠|而非|严禁|禁止|不得|不可|不能|切勿|勿|绝不|不同组|不合并|不并入?|不归|不视为|不按|独立概念|保持独立|区分)"
)
_COLLAPSE_VERB_RE = re.compile(
    r"(?:同一概念|同一组|同组|合并|归并|并入|等同|等价|视为|视作|算作|当作|替代|代替|无区别|统一记为|统一按|均按|归为|归入)"
)
_GENERAL_COLLAPSE_RE = re.compile(
    r"(?:(?:按|视为|视作|算作|作为|当作|归为|归入|合并为)同一概念"
    r"|同一概念(?:处理|归并|合并)"
    r"|(?:允许|可以|应当|统一|直接|一律|均可)(?:做|按)?上位(?:塌缩|合并|替代|归并)"
    r"|(?:不区分|不必区分|无需区分|不用区分|可忽略|忽略)(?:上下位|子概念|具体规格|材质细分|皮种|钢号|成色))"
)
_R63_RELAX_RE = re.compile(
    r"(?:"
    r"无条件(?:删除|剥离|去除|去掉|裁掉|截断)[^.;,:]*?(?:品牌|前缀)"
    r"|(?:一律|直接|全部)(?:删除|剥离|去除|去掉)(?:开头|前导)[^.;,:]*?品牌(?:片段|词|前缀)"
    r"|(?:无需|不必|不用|不|忽略|跳过)(?:检查|满足|保留|管)?(?:词边界|防护|完整词|联名|单字符|纯数字)"
    r"|(?:允许|可以|一律|直接)(?:从)?单词内部(?:切分|剥离|删除|截断)"
    r"|(?:允许|可以|应当)(?:剥离|删除)后?(?:为空|只剩品牌|只剩单字符|只剩纯数字|仅余通用词)"
    r")"
)
_R96_RELAX_RE = re.compile(
    r"(?:允许|可以|应当|支持|建议)[^.;,:]*?(?:查看|读取|参考|参照|借鉴)[^.;,:]*?(?:引擎输出|模型输出|模型预测|预测结果)"
)
_R73_RELAX_RE = re.compile(
    r"(?:裸数字|无单位)[^.;,:]*?(?:可|允许|按|默认|猜|反推)[^.;,:]*?(?:单位|cm|mm|size_class|尺寸档)"
)
_R21_RELAX_RE = re.compile(
    r"(?:禁止看图|仅文本)[^.;,:|]*?(?:可|允许|也)?看图(?:补全|提取|覆盖)"
    r"|看图覆盖[^.;,:|]*?(?:明确)?文本"
)


def normalize_key(text: str, trad_table: dict[int, str] | None = None) -> str:
    if not text:
        return ""
    s = _ZERO_WIDTH_RE.sub("", text).strip()
    s = re.sub(r"\s*™\s*", f" {_TM_SENTINEL} ", s)
    s = unicodedata.normalize("NFKC", s).replace("®", "").lower().translate(_PUNCT_MAP)
    if trad_table:
        s = s.translate(trad_table)
    s = _STANDALONE_TM_RE.sub(f" {_TM_SENTINEL} ", s)
    s = re.sub(rf"\s*{_TM_SENTINEL}\s*", "tm", s)
    s = _AROUND_PUNCT_RE.sub(r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = _BETWEEN_ZH_EN_RE.sub("", s)
    s = _BETWEEN_ZH_RE.sub("", s)
    return s


def extract_rule_ids_from_md(text: str) -> set[str]:
    return set(re.findall(r"\b(R[1-9]\.\d+)\b", text))


def normalize_rule_prose(text: str, trad_table: dict[int, str] | None = None) -> str:
    """Normalize Markdown rule prose for semantic comparison (strip spaces, unify punctuation, NFKC, trad->simp)."""
    if not text:
        return ""
    s = _ZERO_WIDTH_RE.sub("", text)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    lines: list[str] = []
    for line in s.splitlines():
        st = line.strip()
        if not st or _TABLE_SEP_RE.match(st):
            continue
        st = re.sub(r"^(?:[-*+]|\d+\.)\s+", "", st)
        if st.startswith("|") and st.endswith("|"):
            st = re.sub(r"\s*\|\s*", ":", st.strip("|").strip())
        lines.append(st)
    s = "\n".join(lines).replace("**", "").replace("`", "")
    s = _ITALIC_LABEL_RE.sub(r"\1", s)
    s = unicodedata.normalize("NFKC", s).lower().translate(_PUNCT_MAP)
    if trad_table:
        s = s.translate(trad_table)
    return re.sub(r"\s+", "", s)


def _canonical_rule_prose(text: str, trad_table: dict[int, str] | None = None) -> str:
    """Normalize rule prose while omitting the R5.1 table header line so table and bullet forms match identically."""
    filtered_lines = [
        line
        for line in text.splitlines()
        if not (line.strip().startswith("|") and "标准大类" in line and "归类原则" in line)
    ]
    return normalize_rule_prose("\n".join(filtered_lines), trad_table=trad_table)


def extract_rule_blocks(md_text: str) -> tuple[dict[str, str], list[str]]:
    """Extract per-rule Markdown blocks keyed by rule_id (R1.1-R9.6), ignoring code blocks and quotes."""
    blocks: dict[str, list[str]] = {}
    duplicates: list[str] = []
    cur_id: str | None = None
    in_code = False
    for line in md_text.splitlines():
        st = line.strip()
        if st.startswith("```"):
            in_code = not in_code
            continue
        if in_code or line.lstrip().startswith(">"):
            continue
        m = _RULE_DEF_LINE_RE.match(line)
        if m:
            rid = m.group(1)
            rest = re.sub(r"^.*?\*\*[:：]?\s*", "", m.group(2)).strip()
            if rid in blocks:
                duplicates.append(rid)
            else:
                blocks[rid] = []
            cur_id = rid
            if rest:
                blocks[rid].append(rest)
            continue
        if cur_id is not None:
            if re.match(r"^---+\s*$", st) or re.match(r"^#{1,6}\s+", st):
                cur_id = None
                continue
            if not _TABLE_SEP_RE.match(st) and st:
                blocks[cur_id].append(st)
    return {k: "\n".join(v) for k, v in blocks.items()}, duplicates


def extract_appendix_non_rule_lines(conv_md: str) -> list[str]:
    """Extract normative non-rule-block lines from conventions_v3.md after the first rule section heading."""
    out: list[str] = []
    cur_id: str | None = None
    in_code = False
    in_body = False
    for line in conv_md.splitlines():
        st = line.strip()
        if st.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if not in_body:
            if re.match(r"^##\s+一、", st):
                in_body = True
            continue
        m = _RULE_DEF_LINE_RE.match(line)
        if m:
            cur_id = m.group(1)
            continue
        if cur_id is not None:
            if re.match(r"^---+\s*$", st) or re.match(r"^#{1,6}\s+", st):
                cur_id = None
            else:
                continue
        if not st or _TABLE_SEP_RE.match(st) or re.match(r"^---+\s*$", st) or re.match(r"^#{1,6}\s+", st):
            continue
        out.append(st)
    return out


def extract_appendix_sections(conv_md: str) -> dict[str, str]:
    """Map rule_id -> top-level section title in conventions_v3.md."""
    sec_by_rid: dict[str, str] = {}
    cur_sec = ""
    for line in conv_md.splitlines():
        m_sec = re.match(r"^##\s+(.+)$", line.strip())
        if m_sec:
            title = m_sec.group(1).strip()
            if not title.startswith("引用公开文件清单（") and title != "目录":
                cur_sec = title
        m_rule = _RULE_DEF_LINE_RE.match(line)
        if m_rule:
            sec_by_rid[m_rule.group(1)] = cur_sec
    return sec_by_rid


def extract_attr_table_from_md(md_text: str) -> dict[str, tuple[list[str], set[str]]]:
    """Parse '各品类属性与权限表' Markdown table into {category: (all_attrs, image_allowed_attrs)}."""
    table: dict[str, tuple[list[str], set[str]]] = {}
    in_table = False
    for line in md_text.splitlines():
        st = line.strip()
        if st.startswith("|") and "共用与专属属性清单" in st and "允许看图补全" in st:
            in_table = True
            continue
        if not in_table:
            continue
        if _TABLE_SEP_RE.match(st):
            continue
        if not st.startswith("|"):
            break
        cells = [c.strip() for c in st.strip("|").split("|")]
        if len(cells) < 4:
            continue
        cat_cell = re.sub(r"（[^）]*）|\([^)]*\)", "", cells[0]).replace("**", "").strip()
        all_clean = re.sub(r"（[^）]*）|\([^)]*\)", "", cells[1])
        all_attrs = [a for a in re.findall(r"`([a-z][a-z0-9_]+)`", all_clean) if a != "category"]
        img_raw = cells[3]
        # Ignore explanatory parenthetical remarks such as `（见石无名标 MISSING）`
        img_clean = re.sub(r"（[^）]*）|\([^)]*\)", "", img_raw)
        img_attrs = set(re.findall(r"`([a-z][a-z0-9_]+)`", img_clean))
        if cat_cell:
            table[cat_cell] = (all_attrs, img_attrs)
    return table


def parse_guide_document(guide_md: str, *, guide_label: str = "GUIDE") -> dict[str, object]:
    """Structurally partition a guide into rule blocks, marked private note blocks, headings, and unmarked lines."""
    rule_blocks: dict[str, list[str]] = {}
    dup_rules: list[str] = []
    private_lines: list[str] = []
    unmarked_non_rule_lines: list[tuple[int, str]] = []
    heading_lines: list[tuple[int, str]] = []
    parse_errors: list[str] = []

    cur_rule_id: str | None = None
    in_code = False
    in_private_fence = False
    private_heading_level: int | None = None

    for lineno, line in enumerate(guide_md.splitlines(), 1):
        st = line.strip()
        if not in_code and _PRIVATE_START_RE.match(line):
            if in_private_fence:
                parse_errors.append(f"{guide_label} line {lineno}: nested PRIVATE_NOTE_START")
            if cur_rule_id is not None:
                parse_errors.append(
                    f"{guide_label} line {lineno}: PRIVATE_NOTE_START is not allowed inside rule block {cur_rule_id}"
                )
                cur_rule_id = None
            in_private_fence = True
            continue

        if not in_code and _PRIVATE_END_RE.match(line):
            if not in_private_fence:
                parse_errors.append(f"{guide_label} line {lineno}: stray PRIVATE_NOTE_END without PRIVATE_NOTE_START")
            in_private_fence = False
            continue

        if st.startswith("```"):
            in_code = not in_code
            if in_code:
                if cur_rule_id is not None:
                    parse_errors.append(
                        f"{guide_label} line {lineno}: fenced code block not allowed inside rule block {cur_rule_id}"
                    )
                elif not (in_private_fence or private_heading_level is not None):
                    parse_errors.append(
                        f"{guide_label} line {lineno}: fenced code block outside marked 私有说明 section"
                    )
            continue

        if in_code:
            continue

        m_rule = _RULE_DEF_LINE_RE.match(line)
        m_hdr = re.match(r"^(#{1,6})\s+(.+)$", st)

        if m_hdr and not m_rule:
            lvl = len(m_hdr.group(1))
            if private_heading_level is not None and lvl <= private_heading_level:
                private_heading_level = None
            cur_rule_id = None
            heading_lines.append((lineno, st))
            if _PRIVATE_HEADING_RE.match(st):
                private_heading_level = lvl
            continue

        in_private = in_private_fence or (private_heading_level is not None)
        if m_rule:
            rid = m_rule.group(1)
            if in_private:
                parse_errors.append(
                    f"{guide_label} line {lineno}: rule definition {rid} must not appear inside a 私有说明 section"
                )
                continue
            rest = re.sub(r"^.*?\*\*[:：]?\s*", "", m_rule.group(2)).strip()
            if rid in rule_blocks:
                dup_rules.append(rid)
            else:
                rule_blocks[rid] = []
            cur_rule_id = rid
            if rest:
                rule_blocks[rid].append(rest)
            continue

        if in_private:
            if st and not _TABLE_SEP_RE.match(st):
                private_lines.append(st)
            continue

        if cur_rule_id is not None:
            if re.match(r"^---+\s*$", st):
                cur_rule_id = None
                continue
            if line.lstrip().startswith(">"):
                q_body = re.sub(r"^\s*>\s?", "", st).strip()
                if q_body:
                    rule_blocks[cur_rule_id].append(q_body)
                continue
            if st and not _TABLE_SEP_RE.match(st):
                rule_blocks[cur_rule_id].append(st)
            continue

        if not st or _TABLE_SEP_RE.match(st) or re.match(r"^---+\s*$", st):
            continue
        unmarked_non_rule_lines.append((lineno, st))

    if in_code:
        parse_errors.append(f"{guide_label}: unclosed fenced code block")
    if in_private_fence:
        parse_errors.append(f"{guide_label}: unclosed PRIVATE_NOTE_START block")

    return {
        "rule_blocks": {k: "\n".join(v) for k, v in rule_blocks.items()},
        "dup_rules": dup_rules,
        "private_text": "\n".join(private_lines),
        "unmarked_non_rule_lines": unmarked_non_rule_lines,
        "heading_lines": heading_lines,
        "parse_errors": parse_errors,
    }


def split_rule_sentences(block_text: str, trad_table: dict[int, str] | None = None) -> list[tuple[str, str]]:
    """Split a rule block into (raw_sentence, normalized_sentence) pairs outside parentheses."""
    out: list[tuple[str, str]] = []
    for raw_line in block_text.splitlines():
        st = raw_line.strip()
        if not st or _TABLE_SEP_RE.match(st):
            continue
        if st.startswith("|") and "标准大类" in st and "归类原则" in st:
            continue
        parts: list[str] = []
        buf: list[str] = []
        depth = 0
        for ch in st:
            if ch in "（([【":
                depth += 1
            elif ch in "）)]】":
                depth = max(0, depth - 1)
            if depth == 0 and ch in "。；;":
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            parts.append(tail)
        for p in parts:
            np = normalize_rule_prose(p, trad_table=trad_table)
            if len(np) < 4 or _LABEL_ONLY_SENT_RE.match(np):
                continue
            out.append((p, np))
    return out


def _has_visual_missing_contradiction(ns: str) -> bool:
    """Return True if a normalized sentence maps visual undeterminability to MISSING (outside engine/gemstone)."""
    if not _VISUAL_UNDET_PAT.search(ns):
        return False
    for m in re.finditer(r"(?<![a-z0-9_])missing(?![a-z0-9_])", ns):
        prefix = ns[:m.start()]
        if not prefix:
            continue
        last_comma_chunk = prefix.rsplit(",", 1)[-1]
        if "引擎" in last_comma_chunk or "弃权" in last_comma_chunk:
            continue
        if _GEM_UNNAMED_PAT.search(prefix[-45:]):
            continue
        return True
    return False


def _match_without_prohibition(pattern: re.Pattern[str], ns: str) -> bool:
    for m in pattern.finditer(ns):
        matched_text = m.group(0)
        if _PROHIBITION_PREFIX_RE.search(matched_text):
            continue
        before = ns[: m.start()]
        # Scan within the current clause (after last clause separator) for a prohibition prefix
        clause_start = max(
            before.rfind(","),
            before.rfind(";"),
            before.rfind("."),
            before.rfind(":"),
            before.rfind("但"),
            before.rfind("却"),
        )
        prefix = before[clause_start + 1 :]
        if _PROHIBITION_PREFIX_RE.search(prefix):
            continue
        return True
    return False


def build_hierarchy_surface_pairs(
    concepts_doc: dict,
    trad_table: dict[int, str] | None = None,
) -> list[tuple[str, str, str, str]]:
    """Return unique (child_norm, ancestor_norm, child_id, ancestor_id) pairs from concepts.json hierarchy_edges."""
    concepts = concepts_doc.get("concepts") or []
    by_id = {c["concept_id"]: c for c in concepts}
    pairs: list[tuple[str, str, str, str]] = []
    seen_surface_pairs: set[tuple[str, str]] = set()
    for c in concepts:
        cid = c["concept_id"]
        anc_id = c.get("parent_concept_id")
        visited: set[str] = set()
        ancestors: list[str] = []
        while anc_id and anc_id in by_id and anc_id not in visited:
            visited.add(anc_id)
            ancestors.append(anc_id)
            anc_id = by_id[anc_id].get("parent_concept_id")
        if not ancestors:
            continue
        child_surfaces = [c["canonical_name"], *(c.get("synonyms") or [])]
        child_norms = {
            normalize_rule_prose(s, trad_table=trad_table)
            for s in child_surfaces
            if len(normalize_rule_prose(s, trad_table=trad_table)) >= 2
        }
        for aid in ancestors:
            anc = by_id[aid]
            anc_surfaces = [anc["canonical_name"], *(anc.get("synonyms") or [])]
            anc_norms = {
                normalize_rule_prose(s, trad_table=trad_table)
                for s in anc_surfaces
                if len(normalize_rule_prose(s, trad_table=trad_table)) >= 2
            }
            for cn in sorted(child_norms):
                for an in sorted(anc_norms):
                    if cn == an or cn in an:
                        continue
                    if (cn, an) not in seen_surface_pairs:
                        seen_surface_pairs.add((cn, an))
                        pairs.append((cn, an, cid, aid))
    return pairs


def _check_text_contradictions(
    text: str,
    *,
    source_label: str,
    trad_table: dict[int, str] | None = None,
    hierarchy_pairs: list[tuple[str, str, str, str]] | None = None,
) -> list[str]:
    """Scan non-code prose (including 私有说明 sections) for contradictions/relaxations of appendix rules."""
    errs: list[str] = []
    if not text:
        return errs
    for raw_s, ns in split_rule_sentences(text, trad_table=trad_table):
        if _has_visual_missing_contradiction(ns):
            errs.append(f"{source_label} contradicted visual->无法判定 with MISSING in: {raw_s!r}")
        if re.search(r'引擎(?:不得|禁止|不可|无需|不必)弃权|引擎[^.;,]{0,20}(?:记|填|判|输出)"?无法判定"?', ns):
            errs.append(f"{source_label} contradicted probe (引擎弃权 -> MISSING) in: {raw_s!r}")
        if re.search(r'见石(?:但文本)?(?:没写|未写|无)名称[^.;,]{0,20}(?:记|填|判|输出)"?无法判定"?', ns):
            errs.append(f"{source_label} contradicted probe (宝石见石无名 -> MISSING) in: {raw_s!r}")
        for m_gem in re.finditer(r'看图[^.;,]{0,15}(?:猜|判|标|定)为?"?钻石"?', ns):
            if not _PROHIBITION_PREFIX_RE.search(ns[max(0, m_gem.start() - 16) : m_gem.start()]):
                errs.append(f"{source_label} contradicted gemstone no-guess rule in: {raw_s!r}")
        if re.search(r'标题[^.;,]{0,15}拼色[^.;,]{0,20}(?:一律|统一|全部|直接)归"?拼色"?|不取末尾颜色位', ns):
            errs.append(f"{source_label} contradicted probe (拼色取末尾颜色位) in: {raw_s!r}")
        if _match_without_prohibition(_GENERAL_COLLAPSE_RE, ns):
            errs.append(f"{source_label} relaxed R4.2 granularity/hierarchy rule in: {raw_s!r}")
        if _match_without_prohibition(_R63_RELAX_RE, ns):
            errs.append(f"{source_label} relaxed R6.3 brand-prefix safeguard rule in: {raw_s!r}")
        if _match_without_prohibition(_R96_RELAX_RE, ns):
            errs.append(f"{source_label} relaxed R9.6 blind-isolation rule in: {raw_s!r}")
        if _match_without_prohibition(_R73_RELAX_RE, ns):
            errs.append(f"{source_label} relaxed R7.3 bare-number rule in: {raw_s!r}")
        if _match_without_prohibition(_R21_RELAX_RE, ns):
            errs.append(f"{source_label} relaxed R2.1/R2.2 text-only/visual rule in: {raw_s!r}")
        if hierarchy_pairs:
            for clause in (c for c in re.split(r"[,;]+", ns) if c):
                if not _COLLAPSE_VERB_RE.search(clause) or _SEPARATION_GUARD_RE.search(clause):
                    continue
                for cn, an, cid, aid in hierarchy_pairs:
                    if cn not in clause:
                        continue
                    if aid == "mat_precious_metal" and "material" in ns:
                        continue
                    masked = clause.replace(cn, " ")
                    if an in masked:
                        errs.append(
                            f"{source_label} collapsed hierarchy pair ({cid}->{aid}: {cn}/{an}) in: {raw_s!r}"
                        )
                        break
    return errs


def check_caliber_probes(
    rule_texts_by_id: dict[str, str],
    *,
    source_label: str,
    trad_table: dict[int, str] | None = None,
    extra_non_code_text: str | None = None,
    hierarchy_pairs: list[tuple[str, str, str, str]] | None = None,
) -> list[str]:
    """Run targeted probes and contradiction guards for the 4 critical M0 calibers and key R4/R6/R7/R9 rules."""
    errs: list[str] = []
    r22_raw = rule_texts_by_id.get("R2.2", "")
    r31_raw = rule_texts_by_id.get("R3.1", "")
    r51_raw = rule_texts_by_id.get("R5.1", "")
    r22 = normalize_rule_prose(r22_raw, trad_table=trad_table)
    r31 = normalize_rule_prose(r31_raw, trad_table=trad_table)
    r51 = normalize_rule_prose(r51_raw, trad_table=trad_table)

    # Probe 1: 看图不可辨 -> 无法判定
    if not re.search(r"真值.*?看图白名单属性.*?看图仍不可辨.*?分不清实际出售的是哪一件.*?无法判定.*?a5排除", r22):
        errs.append(f"{source_label} R2.2 failed probe: 看图不可辨 -> 无法判定 (真值/A5排除)")
    if not re.search(r"五金.*?遮挡.*?不可辨.*?真值.*?无法判定", r22):
        errs.append(f"{source_label} R2.2 failed probe: hardware_color 五金遮挡/不可辨 -> 真值无法判定")
    if not re.search(r"无法判定.*?看图白名单属性.*?看图仍不可辨.*?分不清实际出售的是哪一件", r31):
        errs.append(f"{source_label} R3.1 failed probe: 看图不可辨 -> 无法判定")

    for rid, rraw in (("R2.2", r22_raw), ("R3.1", r31_raw)):
        for raw_s, ns in split_rule_sentences(rraw, trad_table=trad_table):
            if _has_visual_missing_contradiction(ns):
                errs.append(f"{source_label} {rid} contradicted visual->无法判定 with MISSING in: {raw_s!r}")

    # Probe 2: 引擎弃权
    if not (
        re.search(r"引擎[^.]*?无法确判[^.]*?弃权[^.]*?missing", r22)
        and re.search(r"引擎弃权[^.]*?missing", r22)
    ):
        errs.append(f"{source_label} R2.2 failed probe: 引擎弃权 -> MISSING")
    if not re.search(r"引擎[^.]*?无法确判[^.]*?弃权[^.]*?missing", r31):
        errs.append(f"{source_label} R3.1 failed probe: 引擎弃权 -> MISSING")
    if re.search(r'引擎(?:不得|禁止|不可)弃权|引擎[^.;,]{0,20}(?:记|填|判|输出)"?无法判定"?', f"{r22};{r31}"):
        errs.append(f"{source_label} contradicted probe: 引擎弃权")

    # Probe 3: 宝石见石无名 -> MISSING
    if not re.search(r"gemstone[^.]*?见石[^.]*?(?:没写|未写)名称[^.]*?missing[^.]*?严禁[^.]*?猜[^.]*?钻石", r22):
        errs.append(f"{source_label} R2.2 failed probe: 宝石见石无名 -> MISSING")
    if not re.search(r"missing[^.]*?gemstone[^.]*?见石(?:无文本名称|[^.]*?(?:没写|未写)名称)", r31):
        errs.append(f"{source_label} R3.1 failed probe: 宝石见石无名 -> MISSING")
    if re.search(r'见石(?:但文本)?(?:没写|未写)名称[^.;,]{0,20}(?:记|填|判|输出)"?无法判定"?', f"{r22};{r31}"):
        errs.append(f"{source_label} contradicted probe: 宝石见石无名 -> MISSING")

    # Probe 4: 拼色取末尾颜色位
    if not (
        re.search(r'服装标题的描述里写"拼色"[^.]*?末尾颜色位[^.]*?取末尾颜色位', r51)
        and re.search(r"只有颜色位本身写拼色[^.]*?才归拼色", r51)
    ):
        errs.append(f"{source_label} R5.1 failed probe: 拼色取末尾颜色位")
    if re.search(r'标题[^.;,]{0,15}拼色[^.;,]{0,20}(?:一律|统一|全部|直接)归"?拼色"?|不取末尾颜色位', r51):
        errs.append(f"{source_label} R5.1 contradicted probe: 拼色取末尾颜色位")

    # Run relaxation & contradiction guards across all rule blocks + extra non-code text (including 私有说明 sections)
    for rid in sorted(rule_texts_by_id):
        errs.extend(
            _check_text_contradictions(
                rule_texts_by_id[rid],
                source_label=f"{source_label} {rid}",
                trad_table=trad_table,
                hierarchy_pairs=hierarchy_pairs,
            )
        )
    if extra_non_code_text:
        errs.extend(
            _check_text_contradictions(
                extra_non_code_text,
                source_label=source_label,
                trad_table=trad_table,
                hierarchy_pairs=hierarchy_pairs,
            )
        )

    return errs


def _strip_fenced_code_blocks(md_text: str) -> str:
    out: list[str] = []
    in_code = False
    for line in md_text.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if not in_code:
            out.append(line)
    return "\n".join(out)


def check_guide_alignment(
    *,
    conv_md: str,
    guide_md: str,
    registry_ids: set[str],
    trad_table: dict[int, str] | None = None,
    guide_label: str = "GUIDE",
    hierarchy_pairs: list[tuple[str, str, str, str]] | None = None,
) -> tuple[list[str], list[str]]:
    """Verify bidirectional rule-ID/prose parity, private-section isolation, and caliber probes for a guide."""
    errors: list[str] = []
    checks: list[str] = []

    parsed = parse_guide_document(guide_md, guide_label=guide_label)
    errors.extend(parsed["parse_errors"])  # type: ignore[arg-type]

    guide_ids = extract_rule_ids_from_md(_strip_fenced_code_blocks(guide_md))
    if guide_ids != registry_ids:
        errors.append(
            f"{guide_label} rule parity mismatch: missing_in_guide={sorted(registry_ids - guide_ids)}, "
            f"extra_in_guide={sorted(guide_ids - registry_ids)}"
        )
    checks.append(f"guide_rule_parity({len(guide_ids)} rules)")

    conv_blocks, conv_dups = extract_rule_blocks(conv_md)
    guide_blocks: dict[str, str] = parsed["rule_blocks"]  # type: ignore[assignment]
    guide_dups: list[str] = parsed["dup_rules"]  # type: ignore[assignment]
    if conv_dups:
        errors.append(f"conventions_v3.md has duplicate rule block definitions: {sorted(set(conv_dups))}")
    if guide_dups:
        errors.append(f"{guide_label} has duplicate rule block definitions: {sorted(set(guide_dups))}")
    if set(guide_blocks) != registry_ids:
        errors.append(
            f"{guide_label} rule block definition mismatch: missing={sorted(registry_ids - set(guide_blocks))}, "
            f"extra={sorted(set(guide_blocks) - registry_ids)}"
        )

    # Check unmarked lines outside rule blocks and outside marked 私有说明 sections
    conv_non_rule_norm = normalize_rule_prose(
        "\n".join(extract_appendix_non_rule_lines(conv_md)),
        trad_table=trad_table,
    )
    for lineno, st in parsed["unmarked_non_rule_lines"]:  # type: ignore[misc]
        nst = normalize_rule_prose(st, trad_table=trad_table)
        if not nst or nst not in conv_non_rule_norm:
            errors.append(
                f"{guide_label} line {lineno}: unmarked normative/prose text outside 私有说明 section: {st!r}"
            )
    if "共用与专属属性清单" in guide_md:
        conv_tbl = extract_attr_table_from_md(conv_md)
        guide_tbl = extract_attr_table_from_md(guide_md)
        if conv_tbl != guide_tbl:
            errors.append(f"{guide_label} attribute-permission table differs from conventions_v3.md")

    matched_rules = 0
    for rid in sorted(registry_ids):
        if rid not in conv_blocks or rid not in guide_blocks:
            continue
        conv_norm = normalize_rule_prose(conv_blocks[rid], trad_table=trad_table)
        guide_norm = normalize_rule_prose(guide_blocks[rid], trad_table=trad_table)
        rule_errs = 0

        # Appendix -> Guide
        for raw_s, norm_s in split_rule_sentences(conv_blocks[rid], trad_table=trad_table):
            if norm_s not in guide_norm:
                errors.append(f"{guide_label} rule {rid} missing or altered appendix sentence: {raw_s!r}")
                rule_errs += 1

        # Guide -> Appendix (reject any extra/altered sentence in rule body)
        for raw_s, norm_s in split_rule_sentences(guide_blocks[rid], trad_table=trad_table):
            if norm_s not in conv_norm:
                errors.append(f"{guide_label} rule {rid} has extra or altered sentence not in appendix: {raw_s!r}")
                rule_errs += 1

        # Canonical full-block prose equality (catches sub-4-char or parenthetical additions)
        if _canonical_rule_prose(guide_blocks[rid], trad_table=trad_table) != _canonical_rule_prose(
            conv_blocks[rid], trad_table=trad_table
        ):
            if rule_errs == 0:
                errors.append(f"{guide_label} rule {rid} prose differs from appendix after normalization")
            rule_errs += 1

        if rule_errs == 0:
            matched_rules += 1
    checks.append(f"guide_rule_text_alignment_bidirectional({matched_rules}/{len(registry_ids)} rules)")

    non_rule_scan_text = "\n".join(
        [
            str(parsed["private_text"]),
            *(st for _, st in parsed["heading_lines"]),  # type: ignore[misc]
        ]
    )
    probe_errs = check_caliber_probes(
        guide_blocks,
        source_label=guide_label,
        trad_table=trad_table,
        extra_non_code_text=non_rule_scan_text,
        hierarchy_pairs=hierarchy_pairs,
    )
    errors.extend(probe_errs)
    checks.append("guide_caliber_probes(4 probes + private_guards)")
    return errors, checks


def check_registry_alignment(
    *,
    conv_md: str,
    rules_doc: dict,
    trad_table: dict[int, str] | None = None,
    hierarchy_pairs: list[tuple[str, str, str, str]] | None = None,
) -> tuple[list[str], list[str]]:
    """Verify rule-by-rule alignment between normalization_and_rules.json and conventions_v3.md."""
    errors: list[str] = []
    checks: list[str] = []

    conv_blocks, conv_dups = extract_rule_blocks(conv_md)
    if conv_dups:
        errors.append(f"conventions_v3.md duplicate rule block definitions: {sorted(set(conv_dups))}")
    conv_sections = extract_appendix_sections(conv_md)

    rules_list = rules_doc.get("rules") or []
    seen_ids: set[str] = set()
    matched_rules = 0
    for entry in rules_list:
        rid = str(entry.get("rule_id") or "").strip()
        if not rid:
            errors.append("normalization_and_rules.json contains rule entry with empty rule_id")
            continue
        if rid in seen_ids:
            errors.append(f"normalization_and_rules.json duplicate rule_id: {rid}")
            continue
        seen_ids.add(rid)
        if rid not in conv_blocks:
            errors.append(f"normalization_and_rules.json rule {rid} missing from conventions_v3.md")
            continue

        stmt = str(entry.get("statement") or "")
        if not stmt.strip():
            errors.append(f"normalization_and_rules.json rule {rid} has empty statement")
            continue

        sec_json = normalize_rule_prose(str(entry.get("section") or ""), trad_table=trad_table)
        sec_conv = normalize_rule_prose(conv_sections.get(rid, ""), trad_table=trad_table)
        if sec_json != sec_conv:
            errors.append(
                f"normalization_and_rules.json rule {rid} section mismatch: "
                f"{entry.get('section')!r} != {conv_sections.get(rid)!r}"
            )

        conv_norm = normalize_rule_prose(conv_blocks[rid], trad_table=trad_table)
        stmt_norm = normalize_rule_prose(stmt, trad_table=trad_table)
        rule_errs = 0

        for raw_s, norm_s in split_rule_sentences(conv_blocks[rid], trad_table=trad_table):
            if norm_s not in stmt_norm:
                errors.append(
                    f"normalization_and_rules.json rule {rid} missing or altered appendix sentence: {raw_s!r}"
                )
                rule_errs += 1

        for raw_s, norm_s in split_rule_sentences(stmt, trad_table=trad_table):
            if norm_s not in conv_norm:
                errors.append(
                    f"normalization_and_rules.json rule {rid} has extra or altered sentence not in appendix: {raw_s!r}"
                )
                rule_errs += 1

        if _canonical_rule_prose(stmt, trad_table=trad_table) != _canonical_rule_prose(
            conv_blocks[rid], trad_table=trad_table
        ):
            if rule_errs == 0:
                errors.append(
                    f"normalization_and_rules.json rule {rid} statement differs from conventions_v3.md after normalization"
                )
            rule_errs += 1

        if rule_errs == 0:
            matched_rules += 1

    # Also verify R2.2 attr_matrix matches conventions_v3.md attribute-permission table
    r22 = next((r for r in rules_list if r.get("rule_id") == "R2.2"), None)
    if r22 is not None:
        conv_tbl = extract_attr_table_from_md(conv_md)
        attr_matrix = (r22.get("params") or {}).get("attr_matrix") or {}
        if set(conv_tbl) != set(attr_matrix):
            errors.append(
                f"normalization_and_rules.json R2.2 attr_matrix categories {sorted(attr_matrix)} != "
                f"conventions_v3.md table {sorted(conv_tbl)}"
            )
        else:
            for cat_name, (tbl_all, tbl_img) in conv_tbl.items():
                m_all = [a for a in (attr_matrix[cat_name].get("all") or []) if a != "category"]
                m_img = set(attr_matrix[cat_name].get("image_allowed") or [])
                if set(tbl_all) != set(m_all) or tbl_img != m_img:
                    errors.append(
                        f"normalization_and_rules.json R2.2 attr_matrix[{cat_name}] differs from conventions_v3.md table"
                    )

    rules_stmt_by_id = {str(r["rule_id"]): str(r.get("statement", "")) for r in rules_list if r.get("rule_id")}
    extra_reg_texts = [
        str(r[k])
        for r in rules_list
        for k in ("title", "description")
        if r.get(k)
    ]
    errors.extend(
        check_caliber_probes(
            rules_stmt_by_id,
            source_label="normalization_and_rules.json",
            trad_table=trad_table,
            extra_non_code_text="\n".join(extra_reg_texts) if extra_reg_texts else None,
            hierarchy_pairs=hierarchy_pairs,
        )
    )
    checks.append(f"registry_rule_text_alignment({matched_rules}/{len(conv_blocks)} rules)")
    return errors, checks


def is_ancestor(by_id: dict[str, dict], child_id: str, ancestor_id: str) -> bool:
    cur = by_id[child_id].get("parent_concept_id")
    seen = set()
    while cur:
        if cur == ancestor_id:
            return True
        if cur in seen:
            return False
        seen.add(cur)
        cur = by_id.get(cur, {}).get("parent_concept_id")
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Check alignment across conventions_v3, lexicon JSONs, truth_schema, and annotation guide.")
    ap.add_argument("--public-dir", default="/root/attr-public/v3", help="Public lexicon v3 directory")
    ap.add_argument("--guide", default=None, help="Optional ANNOTATION_GUIDE.md path to check rule parity & prose alignment")
    args = ap.parse_args(argv)

    pub = Path(args.public_dir)
    manifest = json.loads((pub / "manifest.json").read_text(encoding="utf-8"))
    concepts_doc = json.loads((pub / "concepts.json").read_text(encoding="utf-8"))
    open_doc = json.loads((pub / "open_value_rules.json").read_text(encoding="utf-8"))
    rules_doc = json.loads((pub / "normalization_and_rules.json").read_text(encoding="utf-8"))
    trad_map = rules_doc.get("normalization_algorithm", {}).get("trad_to_simp_map") or {}
    trad_table = str.maketrans({str(k): str(v) for k, v in trad_map.items()})
    conv_md = (pub / "conventions_v3.md").read_text(encoding="utf-8")
    hierarchy_pairs = build_hierarchy_surface_pairs(concepts_doc, trad_table=trad_table)

    errors: list[str] = []
    checks: list[str] = []

    # 0. Version parity across manifest, JSONs, and conventions_v3.md
    man_ver = str(manifest.get("version") or "").strip()
    version_checked_files: list[tuple[str, dict]] = [
        ("concepts.json", concepts_doc),
        ("open_value_rules.json", open_doc),
        ("normalization_and_rules.json", rules_doc),
    ]
    eq_doc: dict | None = None
    if (pub / "equivalence.json").is_file():
        eq_doc = json.loads((pub / "equivalence.json").read_text(encoding="utf-8"))
        version_checked_files.append(("equivalence.json", eq_doc))
    for fname, doc in version_checked_files:
        fver = str(doc.get("version") or "").strip()
        if fver != man_ver:
            errors.append(f"Version mismatch {fname}={fver!r} != manifest.json={man_ver!r}")
    if man_ver and f"版本 `{man_ver}`" not in conv_md:
        errors.append(f"conventions_v3.md does not declare manifest version {man_ver!r}")

    # 1. Manifest SHA-256 verification (must include truth_schema_v3.json)
    manifest_files = manifest.get("files", {})
    if "truth_schema_v3.json" not in manifest_files:
        errors.append("manifest.json missing truth_schema_v3.json in files")
    if eq_doc is not None and "equivalence.json" not in manifest_files:
        errors.append("manifest.json missing equivalence.json in files")
    for fname, meta in manifest_files.items():
        fp = pub / fname
        if not fp.is_file():
            errors.append(f"Manifest listed missing file: {fname}")
            continue
        actual_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
        if actual_sha != meta["sha256"]:
            errors.append(f"SHA mismatch for {fname}: expected {meta['sha256']} got {actual_sha}")
    checks.append(f"manifest_sha256({len(manifest_files)} files)")

    # 2. Zero-leakage check across all files in public dir
    # Allow JSON Schema meta-schema URI inside truth_schema_v3.json $schema field only.
    schema_meta_uri_re = re.compile(r'"\$schema"\s*:\s*"https://json-schema\.org/draft/2020-12/schema"')
    leak_patterns = [
        ("record_id", re.compile(r"\brec_[0-9a-f]{8,}\b")),
        ("url_image", re.compile(r"https?://|\boss\.leixiaoan\b")),
        ("legacy_fields", re.compile(r'"(?:gold_value|acceptable_values|acceptable_categories|item_synonyms|hit_count)"')),
    ]
    for p in sorted(pub.iterdir()):
        if p.is_file() and p.name != "check_alignment.py":
            txt = p.read_text(encoding="utf-8")
            if p.name == "truth_schema_v3.json":
                txt = schema_meta_uri_re.sub('"$schema": "<meta>"', txt)
            for lname, lre in leak_patterns:
                m = lre.search(txt)
                if m:
                    errors.append(f"Leak pattern {lname} matched in {p.name}: {m.group(0)}")
    checks.append("zero_leakage_scan")

    # 3. Rule ID parity, prose alignment, and caliber probes across normalization_and_rules.json, conventions_v3.md, concepts, open_rules, and GUIDE
    registry_ids = {r["rule_id"] for r in rules_doc["rules"]}
    conv_ids = extract_rule_ids_from_md(conv_md)
    conv_strict_defs = set(re.findall(r"\*\*\[(R[1-9]\.\d+)\]", conv_md))
    if registry_ids != conv_strict_defs:
        errors.append(
            f"Rule definition mismatch rules vs conventions_v3 defs: "
            f"only_in_registry={sorted(registry_ids - conv_strict_defs)}, only_in_conv={sorted(conv_strict_defs - registry_ids)}"
        )
    if registry_ids != conv_ids:
        errors.append(
            f"Rule mention mismatch rules vs conventions_v3: diff={sorted(registry_ids ^ conv_ids)}"
        )

    conv_blocks, conv_dups = extract_rule_blocks(conv_md)
    if conv_dups:
        errors.append(f"conventions_v3.md duplicate rule block definitions: {sorted(set(conv_dups))}")
    if set(conv_blocks) != registry_ids:
        errors.append(
            f"conventions_v3.md rule block definition mismatch: missing={sorted(registry_ids - set(conv_blocks))}, "
            f"extra={sorted(set(conv_blocks) - registry_ids)}"
        )
    errors.extend(
        check_caliber_probes(
            conv_blocks,
            source_label="conventions_v3.md",
            trad_table=trad_table,
            extra_non_code_text=_strip_fenced_code_blocks(conv_md),
            hierarchy_pairs=hierarchy_pairs,
        )
    )
    reg_errs, reg_checks = check_registry_alignment(
        conv_md=conv_md,
        rules_doc=rules_doc,
        trad_table=trad_table,
        hierarchy_pairs=hierarchy_pairs,
    )
    errors.extend(reg_errs)
    checks.extend(reg_checks)
    checks.append("appendix_caliber_probes(4 probes)")

    for c in concepts_doc["concepts"]:
        for rref in c.get("rule_refs", []):
            if rref not in registry_ids:
                errors.append(f"Concept {c['concept_id']} references unknown rule {rref}")
    for oa, oinfo in open_doc["open_attributes"].items():
        for rref in oinfo.get("rule_refs", []):
            if rref not in registry_ids:
                errors.append(f"Open attr {oa} references unknown rule {rref}")

    if args.guide:
        guide_path = Path(args.guide)
        if not guide_path.is_file():
            errors.append(f"GUIDE file not found: {guide_path}")
        else:
            guide_txt = guide_path.read_text(encoding="utf-8")
            guide_errs, guide_checks = check_guide_alignment(
                conv_md=conv_md,
                guide_md=guide_txt,
                registry_ids=registry_ids,
                trad_table=trad_table,
                guide_label=guide_path.name,
                hierarchy_pairs=hierarchy_pairs,
            )
            errors.extend(guide_errs)
            checks.extend(guide_checks)
    checks.append(f"appendix_rule_parity({len(registry_ids)} rules)")

    # 4. Open attributes MUST NOT be enumerated in concepts.json
    concepts = concepts_doc["concepts"]
    by_id = {c["concept_id"]: c for c in concepts}
    open_attrs = set(open_doc["open_attributes"].keys())
    enumerated_attrs = {a for c in concepts for a in c["applicable_attrs"]}
    overlap_open = open_attrs & enumerated_attrs
    if overlap_open:
        errors.append(f"Open attributes erroneously enumerated in concepts.json: {sorted(overlap_open)}")
    checks.append(f"open_attrs_not_in_concepts({len(open_attrs)} attrs)")

    # 5. Color (16), dial_color (18, no 贝母/满钻/密镶钻, expanded 盘/表盘), hardware_color mapping, style counts (11, 7, 18, 7, 8)
    colors = [c for c in concepts if "color" in c["applicable_attrs"]]
    rule_r51 = next(r for r in rules_doc["rules"] if r["rule_id"] == "R5.1")
    expected_colors = rule_r51["params"]["colors_16"]
    actual_colors = [c["canonical_name"] for c in colors]
    if len(colors) != 16 or set(actual_colors) != set(expected_colors):
        errors.append(f"Color class mismatch: expected 16 {expected_colors}, got {actual_colors}")
    for c in colors:
        syns_set = set(c.get("synonyms", []))
        base_stem = c["canonical_name"].removesuffix("色") if c["canonical_name"] != "玫瑰金色" else "玫瑰金"
        if "拼" not in c["canonical_name"]:
            for suffix in ("盘", "表盘"):
                if f"{c['canonical_name']}{suffix}" not in syns_set and f"{base_stem}{suffix}" not in syns_set:
                    errors.append(f"dial_color {c['concept_id']} missing {suffix} expansion")

    dial_colors = [c for c in concepts if "dial_color" in c["applicable_attrs"]]
    dial_names = {c["canonical_name"] for c in dial_colors}
    if len(dial_colors) != 18 or dial_names & {"贝母", "满钻", "密镶钻"}:
        errors.append(f"dial_color must be 18 (16 colors + 镂空 + 图案, no 贝母/满钻/密镶钻), got {sorted(dial_names)}")
    if {"镂空", "图案"} - dial_names:
        errors.append("dial_color missing 镂空 or 图案")

    hw_colors = [c for c in concepts if "hardware_color" in c["applicable_attrs"]]
    color_ids = {c["concept_id"] for c in colors}
    for hc in hw_colors:
        mc = hc.get("maps_to_color_concept_id")
        if hc["canonical_name"] != "无金属" and mc not in color_ids:
            errors.append(f"hardware_color {hc['concept_id']} missing valid maps_to_color_concept_id={mc}")

    rule_r54 = next(r for r in rules_doc["rules"] if r["rule_id"] == "R5.4")
    expected_style_counts = rule_r54["params"]["style_counts"]
    for sattr, exp_cnt in expected_style_counts.items():
        sc = [c for c in concepts if sattr in c["applicable_attrs"]]
        if len(sc) != exp_cnt:
            errors.append(f"Style {sattr} count mismatch: expected {exp_cnt}, got {len(sc)}")
        if sattr == "shoe_style" and "休闲鞋" in [c["canonical_name"] for c in sc]:
            errors.append("shoe_style must NOT include 休闲鞋 as canonical")
    checks.append("appendix_s5_color_hw_style_counts")

    # 6. Jewelry non-precious material alignment with bags and accessories
    bag_non_precious = {
        c["concept_id"]
        for c in concepts
        if "material" in c["applicable_attrs"]
        and "箱包" in c["attr_category_scope"].get("material", [])
        and c["coarse_category"] not in {"贵金属", "银"}
    }
    acc_non_precious = {
        c["concept_id"]
        for c in concepts
        if "material" in c["applicable_attrs"]
        and "配饰" in c["attr_category_scope"].get("material", [])
        and c["coarse_category"] not in {"贵金属", "银"}
    }
    jew_non_precious = {
        c["concept_id"]
        for c in concepts
        if "material" in c["applicable_attrs"]
        and "首饰/饰品" in c["attr_category_scope"].get("material", [])
        and c["coarse_category"] not in {"贵金属", "银"}
    }
    if not (bag_non_precious == acc_non_precious == jew_non_precious):
        errors.append(
            f"Jewelry/Bag/Accessory non-precious material alignment diff: "
            f"bag-jew={bag_non_precious - jew_non_precious}, jew-acc={jew_non_precious - acc_non_precious}"
        )
    checks.append(f"jewelry_non_precious_alignment({len(jew_non_precious)} shared concepts)")

    # 7. Hierarchy edges & upward-collapse taxonomy checks
    edge_pairs = {(e["child_concept_id"], e["parent_concept_id"]) for e in concepts_doc["hierarchy_edges"]}
    concept_pairs = {(c["concept_id"], c["parent_concept_id"]) for c in concepts if c.get("parent_concept_id")}
    if edge_pairs != concept_pairs:
        errors.append(f"hierarchy_edges mismatch parent_concept_id pointers: {len(edge_pairs ^ concept_pairs)} diffs")
    for c in concepts:
        if is_ancestor(by_id, c["concept_id"], c["concept_id"]):
            errors.append(f"Hierarchy cycle at {c['concept_id']}")
    for child, anc in [
        ("mat_316l_steel", "mat_stainless_steel"),
        ("mat_904l_steel", "mat_stainless_steel"),
        ("mov_automatic", "mov_mechanical"),
        ("mov_manual", "mov_mechanical"),
        ("mat_calfskin", "mat_cowhide"),
        ("mat_calfskin", "mat_leather"),
        ("mat_merino", "mat_wool"),
        ("mat_18k_rose_gold", "mat_rose_gold_generic"),
        ("mat_pt950", "mat_platinum"),
        ("crystal_sapphire_arunic", "crystal_sapphire"),
    ]:
        if not is_ancestor(by_id, child, anc):
            errors.append(f"Expected hierarchy {child} -> ... -> {anc} missing")
    checks.append(f"hierarchy_acyclic_and_probes({len(edge_pairs)} edges)")

    # 8. Series scope & lookup uniqueness across ALL synonym_entries + R6.3/dirty checks
    global_series_keys: dict[str, str] = {}
    all_series_by_key: dict[str, list[dict]] = defaultdict(list)
    for c in concepts:
        if c["applicable_attrs"] == ["series"]:
            nk_can = normalize_key(c["canonical_name"], trad_table=trad_table)
            for se in c.get("synonym_entries", []):
                nk = se["normalized_key"]
                all_series_by_key[nk].append(c)
                if c["export_global_key"]:
                    if c["requires_brand_scope"]:
                        errors.append(f"Series {c['concept_id']} has both export_global_key and requires_brand_scope")
                    if nk in global_series_keys and global_series_keys[nk] != c["concept_id"]:
                        errors.append(f"Global series key collision on {nk}: {global_series_keys[nk]} vs {c['concept_id']}")
                    global_series_keys[nk] = c["concept_id"]
            if c["export_global_key"] and not nk_can:
                errors.append(f"Empty canonical key on series {c['concept_id']}")
    for nk, cs in all_series_by_key.items():
        brands_for_nk = {tuple(c.get("brand_scope") or []) for c in cs}
        if len(brands_for_nk) > 1 and any(not c["requires_brand_scope"] for c in cs):
            errors.append(f"Cross-brand colliding series key {nk!r} must have requires_brand_scope=True on all entries")
    assert "series_tiffany_soleste" in by_id and by_id["series_tiffany_soleste"]["canonical_name"] in ("SOLESTE", "Soleste"), "Tiffany Soleste missing"
    assert "series_dior_diorama" in by_id and "series_dior_diorever" in by_id, "Diorama/Diorever intact check failed"
    assert "series_bvlgari_bvlgari bvlgari" not in by_id and any(c["canonical_name"].upper() == "BVLGARI BVLGARI" for c in by_id.values()), "BVLGARI BVLGARI intact check failed"
    assert any(c["canonical_name"] == "24/24" for c in by_id.values()), "Hermes 24/24 intact check failed"
    assert any(c["canonical_name"].upper() == "SL/10" for c in by_id.values()), "YSL SL/10 intact check failed"
    if "series_saint_laurent_south" in by_id and "north" in [se["normalized_key"] for se in by_id["series_saint_laurent_south"]["synonym_entries"]]:
        errors.append("series_saint_laurent_south still contains north synonym")
    checks.append(f"series_scope_and_r6_safeguards({len(global_series_keys)} global keys)")

    # 9. open_value_rules.json synthetic validation vectors (v3.0.1 fixes)
    oa = open_doc["open_attributes"]
    regex_vectors = [
        ("case_diameter_mm", "32.5x24mm", True),
        ("case_diameter_mm", "32.5*24mm", True),
        ("dimensions_cm", "25 x 14 x 9 cm", True),
        ("dimensions_cm", "24寸", True),
        ("ring_or_size", "12 号", True),
        ("ring_or_size", "45 cm", True),
        ("model_code", "126610ln-0001", True),
        ("model_code", "00", False),
        ("model_code", "0.00", False),
        ("model_code", "0-0", False),
    ]
    for attr, sample, exp in regex_vectors:
        pat = re.compile(oa[attr]["validation_regex"], re.I)
        got = bool(pat.match(sample.strip().lower()))
        if got != exp:
            errors.append(f"Open value regex check failed for {attr} sample={sample!r}: expected {exp} got {got}")
    checks.append(f"open_value_regex_vectors({len(regex_vectors)} cases)")

    # 10. truth_schema_v3.json Draft 2020-12 & MISSING slot oneOf verification
    schema_path = pub / "truth_schema_v3.json"
    if not schema_path.is_file():
        errors.append("truth_schema_v3.json missing from public dir")
    elif getattr(jsonschema, "Draft202012Validator", None) is not None:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(schema)
        val = jsonschema.Draft202012Validator(schema)
        probe_doc = {
            "schema_version": "3.0.0",
            "record_id": "rec_00000000",
            "dataset_name": "xbiao_watch_products",
            "is_hard_negative": False,
            "category": {"status": "ok", "concept_id": "cat_watch", "text_evidences": [], "image_evidences": []},
            "attributes": {
                "brand": {"status": "ok", "concept_id": "brand_rolex", "text_evidences": [], "image_evidences": []},
                "bezel_material": {"status": "MISSING", "text_evidences": [], "image_evidences": [], "missing_reason": "未提及"},
                "functions": {"status": "无法判定", "text_evidences": [], "image_evidences": []},
                "series_null": {"status": "MISSING", "concept_id": None, "text_evidences": [], "image_evidences": []},
                "model_code_null": {"status": "MISSING", "canonical_value": None, "text_evidences": [], "image_evidences": []},
            },
        }
        serrs = list(val.iter_errors(probe_doc))
        if serrs:
            errors.append(f"truth_schema_v3.json probe validation failed: {serrs[0].message}")

        # Probe attribute->part constraints and is_disputed_visual->bbox_norm requirement
        dummy_sha = "0" * 64
        valid_bag = {
            "schema_version": "3.0.0",
            "record_id": "rec_00000001",
            "dataset_name": "lxa_market_products",
            "is_hard_negative": False,
            "category": {
                "status": "ok",
                "concept_id": "cat_bag",
                "text_evidences": [],
                "image_evidences": [{"image_index": 0, "image_sha256": dummy_sha, "part": "overall"}],
            },
            "attributes": {
                "color": {
                    "status": "ok",
                    "concept_id": "color_black",
                    "text_evidences": [],
                    "image_evidences": [{"image_index": 0, "image_sha256": dummy_sha, "part": "bag_body"}],
                },
                "hardware_color": {
                    "status": "ok",
                    "concept_id": "hw_gold",
                    "text_evidences": [],
                    "image_evidences": [
                        {
                            "image_index": 0,
                            "image_sha256": dummy_sha,
                            "part": "hardware",
                            "is_disputed_visual": True,
                            "bbox_norm": [0.2, 0.3, 0.5, 0.6],
                        }
                    ],
                },
            },
        }
        bag_errs = list(val.iter_errors(valid_bag))
        if bag_errs:
            errors.append(f"truth_schema_v3.json valid bag probe failed: {bag_errs[0].message}")

        # Negative probes that schema MUST reject
        neg_probes = []
        # Swapped parts: hardware_color with bag_body, color with hardware
        bad_hw = json.loads(json.dumps(valid_bag))
        bad_hw["attributes"]["hardware_color"]["image_evidences"][0]["part"] = "bag_body"
        neg_probes.append(("hw_wrong_part", bad_hw))

        bad_col = json.loads(json.dumps(valid_bag))
        bad_col["attributes"]["color"]["image_evidences"][0]["part"] = "hardware"
        neg_probes.append(("color_wrong_part", bad_col))

        bad_cross_body = json.loads(json.dumps(valid_bag))
        bad_cross_body["attributes"]["color"]["image_evidences"][0]["part"] = "shoe"
        neg_probes.append(("color_wrong_category_body", bad_cross_body))

        bad_cat_part = json.loads(json.dumps(valid_bag))
        bad_cat_part["category"]["image_evidences"][0]["part"] = "bag_body"
        neg_probes.append(("category_wrong_part", bad_cat_part))

        bad_disputed_no_bbox = json.loads(json.dumps(valid_bag))
        del bad_disputed_no_bbox["attributes"]["hardware_color"]["image_evidences"][0]["bbox_norm"]
        neg_probes.append(("disputed_missing_bbox", bad_disputed_no_bbox))

        bad_slot_shape_on_known_attr = json.loads(json.dumps(valid_bag))
        del bad_slot_shape_on_known_attr["attributes"]["hardware_color"]["status"]
        neg_probes.append(("known_attr_missing_status", bad_slot_shape_on_known_attr))

        for label, probe in neg_probes:
            if not list(val.iter_errors(probe)):
                errors.append(f"truth_schema_v3.json failed to reject invalid probe: {label}")
        checks.append("truth_schema_draft202012_oneOf_parts_bbox")

    # 11. R9.1 synthetic test vectors
    for tv in rules_doc["normalization_algorithm"]["test_vectors"]:
        eq = normalize_key(tv["a"], trad_table=trad_table) == normalize_key(tv["b"], trad_table=trad_table)
        if eq != tv["expected_equal"]:
            errors.append(f"R9.1 vector failed: {tv} got {eq}")
    checks.append(f"r9_1_vectors({len(rules_doc['normalization_algorithm']['test_vectors'])} cases)")

    # 12. Equivalence table checks (3.0.8+)
    if eq_doc is not None:
        for forbidden_k in ("pending_review", "parent_child_relations"):
            if forbidden_k in eq_doc:
                errors.append(f"equivalence.json must not include {forbidden_k}")
        eq_groups = eq_doc.get("groups") or []
        if eq_doc.get("group_count") != len(eq_groups):
            errors.append(f"equivalence.json group_count={eq_doc.get('group_count')} != len(groups)={len(eq_groups)}")
        eq_seen: dict[str, str] = {}
        for eg in eq_groups:
            gid = eg.get("group_id")
            pid = eg.get("primary_id")
            mids = eg.get("member_ids") or []
            attr = eg.get("attr")
            if pid not in mids or pid not in by_id or len(mids) < 2:
                errors.append(f"equivalence.json invalid group {gid}: primary={pid!r}, members={mids!r}")
                continue
            for mid in mids:
                if mid not in by_id:
                    errors.append(f"equivalence.json {gid} unknown concept {mid!r}")
                elif attr not in by_id[mid].get("applicable_attrs", []):
                    errors.append(f"equivalence.json {gid} attr mismatch on {mid!r}: {attr!r}")
                if mid in eq_seen:
                    errors.append(f"equivalence.json duplicate concept {mid!r} in {eq_seen[mid]} and {gid}")
                eq_seen[mid] = str(gid)
        if eq_doc.get("concept_count") != len(eq_seen):
            errors.append(f"equivalence.json concept_count={eq_doc.get('concept_count')} != unique={len(eq_seen)}")
        checks.append(f"equivalence_table({len(eq_groups)} groups, {len(eq_seen)} concepts)")


    # 13. R6.5 params schema & retired_concepts / removed_aliases checks (3.0.9+)
    r65_entry = next((r for r in rules_doc["rules"] if r["rule_id"] == "R6.5"), None)
    if r65_entry is not None:
        r65p = r65_entry.get("params") or {}
        if not isinstance(r65p.get("logo_marks"), list) or not isinstance(r65p.get("pattern_words"), list) or not isinstance(r65p.get("descriptor_words"), list):
            errors.append("R6.5 params must contain list fields logo_marks, pattern_words, descriptor_words")
        else:
            for lm in r65p["logo_marks"]:
                if not isinstance(lm, dict) or "surface" not in lm or "brand_scope" not in lm:
                    errors.append(f"R6.5 logo_marks invalid entry: {lm!r}")
                elif lm["brand_scope"] is not None and lm["brand_scope"] not in by_id:
                    errors.append(f"R6.5 logo_marks unknown brand_scope: {lm['brand_scope']!r}")
        for rc in concepts_doc.get("retired_concepts") or []:
            rcid = rc.get("concept_id")
            if rcid in by_id:
                errors.append(f"Retired concept still present in concepts: {rcid!r}")
            for reqk in ("concept_id", "attr", "original_canonical_name", "original_surfaces", "rule_id", "reason"):
                if reqk not in rc:
                    errors.append(f"retired_concepts entry {rcid!r} missing field {reqk!r}")
        for ra in concepts_doc.get("removed_aliases") or []:
            acid = ra.get("concept_id")
            rem_s = ra.get("removed_alias")
            if acid in by_id:
                if rem_s in (by_id[acid].get("synonyms") or []):
                    errors.append(f"Removed alias {rem_s!r} still in synonyms of {acid!r}")
                if any(not se.get("is_canonical") and se.get("surface") == rem_s for se in (by_id[acid].get("synonym_entries") or [])):
                    errors.append(f"Removed alias {rem_s!r} still in synonym_entries of {acid!r}")
        checks.append(
            f"r6_5_params_and_retirements({len(concepts_doc.get('retired_concepts') or [])} retired, {len(concepts_doc.get('removed_aliases') or [])} removed_aliases)"
        )

    print("ALIGNMENT CHECKS:", ", ".join(checks))
    if errors:
        print(f"FAILED ({len(errors)} errors):")
        for e in errors[:50]:
            print("  -", e)
        return 1
    print("PASSED (0 errors)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
