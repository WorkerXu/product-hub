"""Compile-time precomputed rule indexes for V4 routing, parsing, extraction, and lexicon matching.

Strictly read-only in-memory runtime structures built ONCE per compiled V4 profile bundle
(never mutated back into raw profile dicts, so bundle digests, prompts, and recorded LLM
requests remain bit-for-bit identical to e48fbab). Zero hardcoded domain vocabulary.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Callable, Mapping
import unicodedata

from product_intel.parsers import normalize_alias_key


_SPACE_RE = re.compile(r"\s+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_NON_ALNUM_CJK_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_DIM_MULT_RE = re.compile(r"(?<=[\d\u4e00-\u9fffa-zA-Z])\s*[xX×*＊]\s*(?=\d)")


def _nfkc_clean(val: Any) -> str:
    if val is None:
        return ""
    s = str(val)
    if not s:
        return ""
    if not s.isascii():
        s = unicodedata.normalize("NFKC", s)
    return _SPACE_RE.sub(" ", s).strip()


def _normalize_loose(text: str) -> str:
    s = str(text or "")
    if not s:
        return ""
    if not s.isascii():
        s = unicodedata.normalize("NFKC", s)
    s = s.casefold()
    s = _DIM_MULT_RE.sub("*", s)
    return _NON_ALNUM_CJK_RE.sub("", s)


def _to_decimal(num_str: str) -> Decimal | None:
    clean = str(num_str or "").replace(",", "").strip()
    if not clean:
        return None
    try:
        d = Decimal(clean)
        return d if d.is_finite() else None
    except InvalidOperation:
        return None


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def _compile_re_list(raw: Any, flags: int = re.IGNORECASE) -> tuple[re.Pattern[str], ...]:
    if not raw:
        return ()
    out: list[re.Pattern[str]] = []
    for p in raw:
        ps = str(p).strip() if p is not None else ""
        if ps:
            out.append(re.compile(ps, flags))
    return tuple(out)


def _compile_replace_pairs(raw: Any, flags: int = re.IGNORECASE) -> tuple[tuple[re.Pattern[str], str], ...]:
    if not raw:
        return ()
    out: list[tuple[re.Pattern[str], str]] = []
    for rule in raw:
        if not isinstance(rule, Mapping):
            continue
        pat = str(rule.get("pattern") or "")
        if not pat:
            continue
        repl = str(rule.get("replacement") if rule.get("replacement") is not None else "")
        out.append((re.compile(pat, flags), repl))
    return tuple(out)


def _norm_key_frozenset(raw: Any) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(normalize_alias_key(str(x)) for x in raw if str(x).strip())


def build_combined_fold_fn(
    lexicon: Any | None,
    global_config: Mapping[str, Any] | None,
) -> tuple[dict[int, str] | None, Callable[[Any], str] | None]:
    """Compose lexicon trad_to_simp_map + profile extraTradToSimpMap into one str.maketrans table."""
    lex_map: dict[str, str] = {}
    if lexicon is not None and getattr(lexicon, "trad_to_simp_map", None):
        lex_map = {str(k): str(v) for k, v in lexicon.trad_to_simp_map.items() if len(str(k)) == 1}
    extra_raw = (global_config or {}).get("extraTradToSimpMap")
    extra_map: dict[str, str] = (
        {str(k): str(v) for k, v in extra_raw.items() if len(str(k)) == 1}
        if isinstance(extra_raw, Mapping) and extra_raw
        else {}
    )
    if not lex_map and not extra_map:
        return None, None
    extra_tbl = str.maketrans(extra_map) if extra_map else None
    merged: dict[str, str] = {}
    for k, v in lex_map.items():
        merged[k] = v.translate(extra_tbl) if extra_tbl is not None else v
    for k, v in extra_map.items():
        if k not in merged:
            merged[k] = v
    combined_tbl = str.maketrans(merged)

    def _fold(s: Any) -> str:
        out = str(s or "")
        if not out:
            return out
        return out.translate(combined_tbl)

    return combined_tbl, _fold


# ----------------------------------------------------------------------
# Compiled Lexicon Policy
# ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CompiledCompositeFeatureRule:
    pattern: re.Pattern[str]
    exclude_pattern: re.Pattern[str] | None
    child_label_patterns: tuple[re.Pattern[str], ...]
    fallback_concept_id: str | None


@dataclass(frozen=True, slots=True)
class CompiledCompositePairRule:
    target_concept_id: str
    group_a: frozenset[str]
    group_b: frozenset[str]
    require_pattern: re.Pattern[str] | None


@dataclass(frozen=True, slots=True)
class CompiledLexiconPolicy:
    raw: Mapping[str, Any]
    enable_phrase_resolution: bool
    enable_unique_child_tail_match: bool
    unique_child_tail_min_len: int
    unique_child_tail_min_ascii_len: int
    unique_child_tail_reject_prefix_res: tuple[re.Pattern[str], ...]
    strict_first_item_on_composite: bool
    percent_blend_rule: bool
    strip_parentheticals: bool
    allow_fallback_on_scope_mismatch: bool
    allow_substring_scan: bool
    min_scan_surface_len: int
    prefer_most_specific_among_related: bool
    preserve_matched_surface: bool
    prefer_brand_stripped_lexicon_hit: bool
    try_raw_value_fallback: bool
    try_span_fallback: bool
    prefer_longer_enclosing_surface: bool
    prefer_span_first_listed_on_composite: bool
    max_scan_hits: int
    reject_concept_ids: frozenset[str]
    reject_ancestor_concept_ids: frozenset[str]
    require_ancestor_concept_ids: frozenset[str]
    reject_patterns: tuple[re.Pattern[str], ...]
    pre_normalize_patterns: tuple[tuple[re.Pattern[str], str], ...]
    strip_noise_patterns: tuple[re.Pattern[str], ...]
    negative_prefix_res: tuple[re.Pattern[str], ...]
    negative_suffix_res: tuple[re.Pattern[str], ...]
    multi_distinct_target_concept_id: str
    multi_split_re: re.Pattern[str]
    multi_split_raw: str
    compact_two_token_map: Mapping[str, str] | None
    compact_two_token_exclude: frozenset[str]
    compact_two_token_strip_suffixes: tuple[str, ...]
    detect_concatenated_multi_distinct: bool
    clause_split_re: re.Pattern[str]
    sub_split_re: re.Pattern[str]
    primary_part_res: tuple[re.Pattern[str], ...]
    secondary_part_res: tuple[re.Pattern[str], ...]
    primary_label_strip_re: re.Pattern[str] | None
    priority_rank: Mapping[str, int]
    composite_feature_rules: tuple[CompiledCompositeFeatureRule, ...]
    composite_pair_rules: tuple[CompiledCompositePairRule, ...]
    # Latin/CJK gloss policy
    prefer_latin_over_cjk_gloss_mode: str
    prefer_latin_over_cjk_gloss_always_cats: frozenset[str]
    strip_trailing_cjk_gloss_on_oov: bool
    gloss_strip_suffixes: tuple[tuple[str, str], ...]  # (orig, casefold)
    gloss_sub_match_min_ascii_len: int
    gloss_sub_match_exclude: frozenset[str]


def compile_lexicon_policy(
    policy: Mapping[str, Any] | CompiledLexiconPolicy | None,
    *,
    lexicon: Any | None = None,
    attr_code: str = "",
) -> CompiledLexiconPolicy:
    if isinstance(policy, CompiledLexiconPolicy):
        return policy
    pol = dict(policy or {})
    norm_fn = (
        (lambda x: lexicon.normalize(x, attr_code=attr_code))
        if lexicon is not None
        else (lambda x: normalize_alias_key(str(x)))
    )

    p_raws = [str(p).strip() for p in (pol.get("primaryPartPatterns") or ()) if str(p).strip()]
    primary_label_strip_re = (
        re.compile(r"^(?:" + "|".join(p_raws) + r")(?:\s*[:：]\s*|\s+)", re.IGNORECASE)
        if p_raws
        else None
    )

    compact_map = pol.get("compactTwoTokenMap")
    compact_map_out = dict(compact_map) if isinstance(compact_map, Mapping) else None
    compact_excl = (
        frozenset(norm_fn(str(x)) for x in (pol.get("compactTwoTokenExclude") or ()))
        if compact_map_out is not None
        else frozenset()
    )
    compact_sfxs = tuple(
        norm_fn(str(x))
        for x in (pol.get("compactTwoTokenStripSuffixes") or ())
        if str(x).strip()
    )

    prio_list = [str(c).strip() for c in (pol.get("priorityConceptIds") or ()) if str(c).strip()]
    prio_rank = {cid: idx for idx, cid in enumerate(prio_list)}

    feat_rules: list[CompiledCompositeFeatureRule] = []
    for r in pol.get("compositeFeatureRules") or ():
        if not isinstance(r, Mapping):
            continue
        pat = str(r.get("pattern") or "").strip()
        if not pat:
            continue
        excl = str(r.get("excludePattern") or "").strip()
        fb_cid = str(r["fallbackConceptId"]).strip() if r.get("fallbackConceptId") else None
        feat_rules.append(
            CompiledCompositeFeatureRule(
                pattern=re.compile(pat, re.IGNORECASE),
                exclude_pattern=re.compile(excl, re.IGNORECASE) if excl else None,
                child_label_patterns=_compile_re_list(r.get("childLabelPatterns")),
                fallback_concept_id=fb_cid,
            )
        )

    pair_rules: list[CompiledCompositePairRule] = []
    for r in pol.get("compositePairRules") or ():
        if not isinstance(r, Mapping):
            continue
        tcid = str(r.get("targetConceptId") or "").strip()
        if not tcid:
            continue
        req_pat = str(r.get("requirePattern") or "").strip()
        pair_rules.append(
            CompiledCompositePairRule(
                target_concept_id=tcid,
                group_a=frozenset(str(x) for x in (r.get("groupAConceptIds") or ())),
                group_b=frozenset(str(x) for x in (r.get("groupBConceptIds") or ())),
                require_pattern=re.compile(req_pat, re.IGNORECASE) if req_pat else None,
            )
        )

    gloss_sfxs_raw = sorted(
        dict.fromkeys(str(x).strip() for x in (pol.get("glossStripSuffixes") or ()) if str(x).strip()),
        key=len,
        reverse=True,
    )
    gloss_sfxs = tuple((s, s.casefold()) for s in gloss_sfxs_raw)
    gloss_excl = frozenset(
        norm_fn(str(x))
        for x in (pol.get("glossSubMatchExclude") or ())
        if str(x).strip()
    )

    multi_split_raw = str(pol.get("multiSplitRegex") or r"[/／、,，;；+＋&＆与和及配拼撞]+")
    clause_split_raw = str(pol.get("clauseSplitRegex") or r"[,，;；。\n]+")
    sub_split_raw = str(pol.get("subSplitRegex") or r"[/／、+＋及与和配-]+")

    return CompiledLexiconPolicy(
        raw=pol,
        enable_phrase_resolution=bool(pol.get("enablePhraseResolution", True)),
        enable_unique_child_tail_match=bool(pol.get("enableUniqueChildTailMatch", False)),
        unique_child_tail_min_len=int(pol.get("uniqueChildTailMinLen", 3)),
        unique_child_tail_min_ascii_len=int(pol.get("uniqueChildTailMinAsciiLen", 4)),
        unique_child_tail_reject_prefix_res=_compile_re_list(pol.get("uniqueChildTailRejectPrefixPatterns")),
        strict_first_item_on_composite=bool(pol.get("strictFirstItemOnComposite", False)),
        percent_blend_rule=bool(pol.get("percentBlendRule", False)),
        strip_parentheticals=bool(pol.get("stripParentheticals", False)),
        allow_fallback_on_scope_mismatch=bool(pol.get("allowFallbackOnScopeMismatch", False)),
        allow_substring_scan=bool(pol.get("allowSubstringScan", True)),
        min_scan_surface_len=int(pol.get("minScanSurfaceLen", 2)),
        prefer_most_specific_among_related=bool(pol.get("preferMostSpecificAmongRelated", True)),
        preserve_matched_surface=bool(pol.get("preserveMatchedSurface", False)),
        prefer_brand_stripped_lexicon_hit=bool(pol.get("preferBrandStrippedLexiconHit", True)),
        try_raw_value_fallback=bool(pol.get("tryRawValueFallback", True)),
        try_span_fallback=bool(pol.get("trySpanFallback", True)),
        prefer_longer_enclosing_surface=bool(pol.get("preferLongerEnclosingSurface", False)),
        prefer_span_first_listed_on_composite=bool(pol.get("preferSpanFirstListedOnComposite", False)),
        max_scan_hits=int(pol.get("maxScanHits", 32)),
        reject_concept_ids=frozenset(str(x) for x in (pol.get("rejectConceptIds") or ())),
        reject_ancestor_concept_ids=frozenset(str(x) for x in (pol.get("rejectAncestorConceptIds") or ())),
        require_ancestor_concept_ids=frozenset(str(x) for x in (pol.get("requireAncestorConceptIds") or ())),
        reject_patterns=_compile_re_list(pol.get("rejectPatterns")),
        pre_normalize_patterns=_compile_replace_pairs(pol.get("preNormalizePatterns")),
        strip_noise_patterns=_compile_re_list(pol.get("stripNoisePatterns")),
        negative_prefix_res=_compile_re_list(pol.get("negativePrefixPatterns")),
        negative_suffix_res=_compile_re_list(pol.get("negativeSuffixPatterns")),
        multi_distinct_target_concept_id=str(pol.get("multiDistinctTargetConceptId") or "").strip(),
        multi_split_re=re.compile(multi_split_raw),
        multi_split_raw=multi_split_raw,
        compact_two_token_map=compact_map_out,
        compact_two_token_exclude=compact_excl,
        compact_two_token_strip_suffixes=compact_sfxs,
        detect_concatenated_multi_distinct=bool(pol.get("detectConcatenatedMultiDistinct", False)),
        clause_split_re=re.compile(clause_split_raw),
        sub_split_re=re.compile(sub_split_raw),
        primary_part_res=_compile_re_list(p_raws),
        secondary_part_res=_compile_re_list(pol.get("secondaryPartPatterns")),
        primary_label_strip_re=primary_label_strip_re,
        priority_rank=prio_rank,
        composite_feature_rules=tuple(feat_rules),
        composite_pair_rules=tuple(pair_rules),
        prefer_latin_over_cjk_gloss_mode=str(pol.get("preferLatinOverCjkGlossMode") or "").strip().lower(),
        prefer_latin_over_cjk_gloss_always_cats=frozenset(
            str(c).strip() for c in (pol.get("preferLatinOverCjkGlossAlwaysCategories") or ()) if str(c).strip()
        ),
        strip_trailing_cjk_gloss_on_oov=bool(pol.get("stripTrailingCjkGlossOnOov", False)),
        gloss_strip_suffixes=gloss_sfxs,
        gloss_sub_match_min_ascii_len=int(pol.get("glossSubMatchMinAsciiLen") or 3),
        gloss_sub_match_exclude=gloss_excl,
    )


# ----------------------------------------------------------------------
# Compiled Route Index
# ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CompiledTerminalPatternRule:
    req_cats: frozenset[str]
    fields: tuple[str, ...]
    patterns: tuple[re.Pattern[str], ...]
    exclude_patterns: tuple[re.Pattern[str], ...]
    target_category: str
    reason: str


@dataclass(frozen=True, slots=True)
class CompiledTerminalThresholdRule:
    req_cats: frozenset[str]
    gt_num: float
    conv_map: Mapping[str, float]
    cjk_keys: tuple[str, ...]
    axis_split_re: re.Pattern[str]
    fallback_unit: str
    fields: tuple[str, ...]
    nested_keys: tuple[tuple[str, str], ...]  # (orig_key, normalized_alias_key)
    target_category: str
    reason: str


@dataclass(frozen=True, slots=True)
class CompiledStructuralSignature:
    category: str
    fields: tuple[str, ...]
    nested_spec_keys_norm: tuple[str, ...]
    whole_product_cues_low: tuple[str, ...]
    min_field_hits: int
    min_whole_cue_hits: int


@dataclass(frozen=True, slots=True)
class CompiledBindingMeta:
    dataset_name: str
    text_fields: tuple[str, ...]
    image_fields: tuple[str, ...]
    image_fields_set: frozenset[str]
    ignore_fields: frozenset[str]
    nested_map_fields: frozenset[str]
    labeled_text_fields: frozenset[str]
    desc_fields: tuple[str, ...]
    desc_fields_set: frozenset[str]
    text_ctx_fields: frozenset[str]
    mixed_source_categories: frozenset[str]
    dataset_default_category_hint: str | None
    composite_axis_contracts: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class CompiledRouteIndex:
    fold_table: dict[int, str] | None
    fold_fn: Callable[[Any], str] | None
    terminal_category: str
    target_set: frozenset[str]
    route_hints: tuple[str, ...]
    route_hints_set: frozenset[str]
    source_category_alias_to_cat: Mapping[str, str]
    # Pre-folded & sorted modifier terms (casefold, length) + first-char index
    modifier_ignore_lows: tuple[str, ...]
    modifier_by_first_char: Mapping[str, tuple[tuple[int, str, int], ...]]
    # Pre-cleaned & sorted saleObjectTerms + first-char index
    # Entry: (rank, length, t_low, t_orig, cat, is_ascii_word)
    sale_candidates: tuple[tuple[int, int, str, str, str, bool], ...]
    sale_by_first_char: Mapping[str, tuple[tuple[int, int, str, str, str, bool], ...]]
    series_suffixes_low: tuple[str, ...]
    always_escalate: tuple[tuple[str, str], ...]  # (folded, folded_low)
    standalone_part_cues: tuple[tuple[str, str], ...]
    gift_context_cues: tuple[tuple[str, str], ...]
    direct_terminal_set: frozenset[str]
    override_source_cats: frozenset[str]
    override_source_terms: Mapping[str, frozenset[str]]
    terminal_pattern_overrides: tuple[CompiledTerminalPatternRule, ...]
    terminal_thresholds: tuple[CompiledTerminalThresholdRule, ...]
    structural_signatures: tuple[CompiledStructuralSignature, ...]
    bindings_meta: Mapping[str, CompiledBindingMeta]


def compile_route_index(
    *,
    route_attr: Mapping[str, Any],
    route_config: Mapping[str, Any],
    terminal_category: str,
    target_categories: tuple[str, ...],
    bindings_by_dataset: Mapping[str, Mapping[str, Any]],
    global_config: Mapping[str, Any] | None,
    lexicon: Any | None,
) -> CompiledRouteIndex:
    fold_tbl, fold_fn = build_combined_fold_fn(lexicon, global_config)

    def _fold(text: Any) -> str:
        s = _nfkc_clean(text)
        if not s:
            return s
        return fold_fn(s) if fold_fn is not None else s

    route_hints = tuple(str(h) for h in (route_attr.get("sourceFieldHints") or []) if str(h))
    route_hints_set = frozenset(route_hints)

    alias_to_cat: dict[str, str] = {}
    for cat, vals in (route_config.get("sourceCategoryAliases") or {}).items():
        alias_to_cat[normalize_alias_key(str(cat))] = str(cat)
        for v in vals or []:
            nk = normalize_alias_key(str(v))
            if nk:
                alias_to_cat[nk] = str(cat)

    # Modifier ignore terms: fold -> nfkc_clean -> casefold -> dedupe -> sort longest first
    mod_folded = [_fold(str(s)) for s in (route_config.get("modifierIgnoreTerms") or [])]
    mod_lows = tuple(
        sorted(
            dict.fromkeys(_nfkc_clean(m).casefold() for m in mod_folded if _nfkc_clean(m)),
            key=len,
            reverse=True,
        )
    )
    mod_by_fc: dict[str, list[tuple[int, str, int]]] = defaultdict(list)
    for rank, m_low in enumerate(mod_lows):
        if m_low:
            mod_by_fc[m_low[0]].append((rank, m_low, len(m_low)))
    mod_by_fc_frozen = {k: tuple(v) for k, v in mod_by_fc.items()}

    # Sale object terms: exact parity with _find_non_overlapping_term_matches (nfkc_clean + casefold, sorted (-len, orig))
    raw_cands: list[tuple[int, str, str, str]] = []
    for cat, terms in (route_config.get("saleObjectTerms") or {}).items():
        for t in terms or []:
            tc = _nfkc_clean(t)
            if tc:
                raw_cands.append((len(tc), tc.casefold(), tc, str(cat)))
    raw_cands.sort(key=lambda x: (-x[0], x[2]))

    sale_cands: list[tuple[int, int, str, str, str, bool]] = []
    sale_by_fc: dict[str, list[tuple[int, int, str, str, str, bool]]] = defaultdict(list)
    for rank, (length, t_low, t_orig, cat) in enumerate(raw_cands):
        is_ascii_word = bool(t_low.isascii() and t_low.replace(" ", "").isalnum())
        item = (rank, length, t_low, t_orig, cat, is_ascii_word)
        sale_cands.append(item)
        if t_low:
            sale_by_fc[t_low[0]].append(item)
    sale_by_fc_frozen = {k: tuple(v) for k, v in sale_by_fc.items()}

    series_suffixes_low = tuple(
        _nfkc_clean(_fold(str(s))).casefold()
        for s in (route_config.get("seriesContextSuffixes") or [])
        if _nfkc_clean(_fold(str(s)))
    )

    def _compile_cue_pairs(key: str) -> tuple[tuple[str, str], ...]:
        out: list[tuple[str, str]] = []
        for x in route_config.get(key) or []:
            fx = _fold(x)
            if fx:
                out.append((fx, fx.casefold()))
        return tuple(out)

    always_escalate = _compile_cue_pairs("alwaysEscalateSubstrings")
    standalone_part_cues = _compile_cue_pairs("standalonePartCues")
    gift_context_cues = _compile_cue_pairs("giftContextCues")

    direct_terminal_set = frozenset(
        normalize_alias_key(_fold(str(t)))
        for t in (route_config.get("directTerminalTerms") or [])
        if str(t).strip()
    )
    override_source_cats = frozenset(
        str(c).strip()
        for c in (route_config.get("overrideSourceCategories") or [])
        if str(c).strip()
    )
    override_source_terms = {
        str(cat).strip(): frozenset(
            normalize_alias_key(_fold(str(t)))
            for t in (terms or [])
            if str(t).strip()
        )
        for cat, terms in (route_config.get("overrideSourceTerms") or {}).items()
    }

    # Terminal pattern overrides
    term_pat_rules: list[CompiledTerminalPatternRule] = []
    for rule in route_config.get("terminalFieldPatternOverrides") or []:
        if not isinstance(rule, Mapping):
            continue
        r_fields = tuple(str(f).strip() for f in (rule.get("fields") or []) if str(f).strip())
        pats = _compile_re_list(rule.get("patterns"))
        if not r_fields or not pats:
            continue
        term_pat_rules.append(
            CompiledTerminalPatternRule(
                req_cats=frozenset(str(c).strip() for c in (rule.get("whenSourceOrSignatureCategories") or []) if str(c).strip()),
                fields=r_fields,
                patterns=pats,
                exclude_patterns=_compile_re_list(rule.get("excludePatterns")),
                target_category=str(rule.get("targetCategory") or terminal_category).strip() or terminal_category,
                reason=str(rule.get("reason") or "cpu_terminal_field_pattern"),
            )
        )

    # Terminal threshold overrides
    term_thresh_rules: list[CompiledTerminalThresholdRule] = []
    for rule in route_config.get("terminalFieldThresholds") or []:
        if not isinstance(rule, Mapping) or rule.get("gt") is None:
            continue
        u_conv = rule.get("unitConversions") or {}
        conv_map = {_nfkc_clean(k).casefold(): float(v) for k, v in u_conv.items() if _nfkc_clean(k)}
        if not conv_map:
            continue
        cjk_keys = tuple(sorted((k for k in conv_map if any("\u4e00" <= ch <= "\u9fff" for ch in k)), key=len, reverse=True))
        ascii_keys = sorted((k for k in conv_map if k.isascii()), key=len, reverse=True)
        unit_x_alt = "".join(rf"(?<={re.escape(k)})[xX](?=\s*\d)|" for k in ascii_keys)
        axis_split_re = re.compile(
            rf"\s*(?:[×*＊]|{unit_x_alt}(?<![A-Za-z])[xX](?=\s*(?:\d|[^\d\s,]{{1,4}}\s*[:：=]?\s*\d))|\bby\b)\s*",
            flags=re.IGNORECASE,
        )
        def_u = str(rule.get("defaultUnit") or "").strip()
        req_explicit = bool(rule.get("requireExplicitUnit", not bool(def_u)))
        fallback_u = ""
        if not req_explicit and def_u:
            du = _nfkc_clean(def_u).casefold()
            if du in conv_map:
                fallback_u = du
        term_thresh_rules.append(
            CompiledTerminalThresholdRule(
                req_cats=frozenset(str(c).strip() for c in (rule.get("whenSourceOrSignatureCategories") or []) if str(c).strip()),
                gt_num=float(rule["gt"]),
                conv_map=conv_map,
                cjk_keys=cjk_keys,
                axis_split_re=axis_split_re,
                fallback_unit=fallback_u,
                fields=tuple(str(fk).strip() for fk in (rule.get("fields") or []) if str(fk).strip()),
                nested_keys=tuple((str(nk), normalize_alias_key(str(nk))) for nk in (rule.get("nestedKeys") or [])),
                target_category=str(rule.get("targetCategory") or terminal_category).strip() or terminal_category,
                reason=str(rule.get("reason") or "cpu_terminal_field_threshold"),
            )
        )

    # Branch structural signatures
    struct_sigs: list[CompiledStructuralSignature] = []
    for cat, spec in (route_config.get("branchStructuralSignatures") or {}).items():
        if not isinstance(spec, Mapping):
            continue
        struct_sigs.append(
            CompiledStructuralSignature(
                category=str(cat),
                fields=tuple(str(fk) for fk in (spec.get("fields") or [])),
                nested_spec_keys_norm=tuple(normalize_alias_key(str(nk)) for nk in (spec.get("nestedSpecKeys") or [])),
                whole_product_cues_low=tuple(_nfkc_clean(cue).casefold() for cue in (spec.get("wholeProductCues") or []) if _nfkc_clean(cue)),
                min_field_hits=int(spec.get("minFieldHits", 2)),
                min_whole_cue_hits=int(spec.get("minWholeCueHits", 2)),
            )
        )

    # Bindings metadata
    bindings_meta: dict[str, CompiledBindingMeta] = {}
    for ds, b in bindings_by_dataset.items():
        contracts = b.get("fieldContracts") or {}
        t_fields = tuple(str(f).strip() for f in (b.get("textFields") or []) if str(f).strip())
        i_fields = tuple(str(f).strip() for f in (b.get("imageFields") or []) if str(f).strip())
        desc_fields = tuple(dict.fromkeys(str(f) for f in (contracts.get("descriptiveTextFields") or []) if str(f)))
        labeled = frozenset(str(f) for f in (contracts.get("labeledTextFields") or []) if str(f))
        bindings_meta[str(ds)] = CompiledBindingMeta(
            dataset_name=str(ds),
            text_fields=t_fields,
            image_fields=i_fields,
            image_fields_set=frozenset(i_fields),
            ignore_fields=frozenset(str(f).strip() for f in (contracts.get("ignoreFields") or []) if str(f).strip()),
            nested_map_fields=frozenset(str(f) for f in (contracts.get("nestedMapFields") or []) if str(f)),
            labeled_text_fields=labeled,
            desc_fields=desc_fields,
            desc_fields_set=frozenset(desc_fields),
            text_ctx_fields=frozenset(desc_fields) | labeled,
            mixed_source_categories=_norm_key_frozenset(contracts.get("mixedSourceCategories")),
            dataset_default_category_hint=str(contracts.get("datasetDefaultCategoryHint") or "").strip() or None,
            composite_axis_contracts=contracts.get("compositeAxisContracts") or {},
        )

    return CompiledRouteIndex(
        fold_table=fold_tbl,
        fold_fn=fold_fn,
        terminal_category=terminal_category,
        target_set=frozenset(target_categories),
        route_hints=route_hints,
        route_hints_set=route_hints_set,
        source_category_alias_to_cat=alias_to_cat,
        modifier_ignore_lows=mod_lows,
        modifier_by_first_char=mod_by_fc_frozen,
        sale_candidates=tuple(sale_cands),
        sale_by_first_char=sale_by_fc_frozen,
        series_suffixes_low=series_suffixes_low,
        always_escalate=always_escalate,
        standalone_part_cues=standalone_part_cues,
        gift_context_cues=gift_context_cues,
        direct_terminal_set=direct_terminal_set,
        override_source_cats=override_source_cats,
        override_source_terms=override_source_terms,
        terminal_pattern_overrides=tuple(term_pat_rules),
        terminal_thresholds=tuple(term_thresh_rules),
        structural_signatures=tuple(struct_sigs),
        bindings_meta=bindings_meta,
    )


# ----------------------------------------------------------------------
# Compiled Attribute parseConfig
# ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CompiledCoarseRule:
    category: str
    exact_set: frozenset[str]
    patterns: tuple[re.Pattern[str], ...]
    patterns_longest_first: tuple[re.Pattern[str], ...]


@dataclass(frozen=True, slots=True)
class CompiledNarrativeRule:
    targets: tuple[tuple[str, str], ...]  # (canonical, norm_key_strip_punct)
    patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True, slots=True)
class CompiledCondLocalExclude:
    span_res: tuple[re.Pattern[str], ...]
    prefix_res: tuple[re.Pattern[str], ...]
    suffix_res: tuple[re.Pattern[str], ...]
    prefix_win: int
    suffix_win: int


@dataclass(frozen=True, slots=True)
class CompiledCrossAttrExclusion:
    target_code: str
    only_when_target_non_derived: bool
    skip_span_res: tuple[re.Pattern[str], ...]
    excl_target_span_res: tuple[re.Pattern[str], ...]
    req_target_span_res: tuple[re.Pattern[str], ...]
    or_target_cids: frozenset[str]
    or_target_field_res: tuple[re.Pattern[str], ...]


@dataclass(frozen=True, slots=True)
class CompiledKvTriggerRule:
    key_re: re.Pattern[str] | None
    value_re: re.Pattern[str]
    exclude_value_re: re.Pattern[str] | None
    canonical: str


@dataclass(frozen=True, slots=True)
class CompiledUnitSpec:
    target_unit: str
    unit_conversions: Mapping[str, Decimal]
    unit_conversions_sorted: tuple[tuple[str, Decimal], ...]
    preserve_units_sorted: tuple[tuple[str, str], ...]  # (orig, casefold)
    all_units: tuple[str, ...]
    unit_pat: str
    has_declared_unit_re: re.Pattern[str] | None
    known_unit_re: re.Pattern[str] | None
    trailing_unit_re: re.Pattern[str] | None
    axis_order: tuple[str, ...]
    axis_label_specs: tuple[tuple[str, re.Pattern[str] | None, re.Pattern[str] | None], ...]
    axis_exclude_prefixes: tuple[str, ...]
    min_val: Decimal | None
    max_val: Decimal | None


@dataclass(frozen=True, slots=True)
class CompiledMaskRule:
    attr: str
    only_when_non_derived: bool
    excl_span_res: tuple[re.Pattern[str], ...]
    req_span_res: tuple[re.Pattern[str], ...]
    req_cids: frozenset[str]
    req_vals: frozenset[str]
    skip_pre_res: tuple[re.Pattern[str], ...]


@dataclass(frozen=True, slots=True)
class CompiledMaskConfig:
    mask_regexes: tuple[re.Pattern[str], ...]
    mask_terms_res: tuple[re.Pattern[str], ...]
    mask_extracted_attrs: tuple[str, ...]
    mask_attr_spans_when: tuple[CompiledMaskRule, ...]


@dataclass(frozen=True, slots=True)
class CompiledDelimitedListConfig:
    fields: tuple[str, ...]
    min_valid: int
    dl_policy: CompiledLexiconPolicy
    secondary_item_attrs: tuple[str, ...]
    allow_sec_phrase: bool
    sec_phrase_policy: CompiledLexiconPolicy
    run_re: re.Pattern[str]
    split_re: re.Pattern[str]
    skip_if_derived: bool
    skip_if_structured: bool
    mask_cfg: CompiledMaskConfig


@dataclass(frozen=True, slots=True)
class CompiledFallbackScan:
    raw: Mapping[str, Any]
    passes: tuple[CompiledFallbackScan, ...]
    fields: tuple[str, ...]
    mode: str
    defer_after_primary: bool
    exclude_res: tuple[re.Pattern[str], ...]
    require_match_res: tuple[re.Pattern[str], ...]
    mask_cfg: CompiledMaskConfig
    # terms mode
    terms_compiled: tuple[tuple[str, re.Pattern[str], str | None], ...]  # (orig_term, escaped_folded_re, term_map_val)
    # lexicon_scan mode
    lex_policy: CompiledLexiconPolicy | None
    priority_cids: tuple[str, ...]
    multi_gap_re: re.Pattern[str] | None
    allow_adjacent_concat_multi: bool
    allow_standalone_token_scan: bool
    exclude_standalone_tokens: frozenset[str]
    tok_policy: CompiledLexiconPolicy | None
    # brand_series_scan mode
    min_series_scan_len: int
    min_ascii_series_scan_len: int
    exclude_scan_surfaces: frozenset[str]
    # identifier_scan mode
    token_re: re.Pattern[str] | None
    reject_trailing_ctx_re: re.Pattern[str] | None
    min_scan_len: int
    min_mixed_scan_len: int
    scan_direction: str
    # measure_scan mode
    measure_res: tuple[re.Pattern[str], ...]


@dataclass(frozen=True, slots=True)
class CompiledTrailingSlotOverride:
    fields: tuple[str, ...]
    ignore_exact: frozenset[str]
    ignore_res: tuple[re.Pattern[str], ...]
    trigger_cids: frozenset[str]
    max_scan: int
    lookup_policy: CompiledLexiconPolicy


@dataclass(frozen=True, slots=True)
class CompiledValueContextGate:
    norm_key: str
    patterns: tuple[re.Pattern[str], ...]
    field_patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True, slots=True)
class CompiledAttrParse:
    code: str
    raw_pcfg: Mapping[str, Any]
    lexicon_policy: CompiledLexiconPolicy
    # Common normalized sets & tuples
    allow_negative_values: frozenset[str]
    extra_unknown_sentinels: frozenset[str]
    reject_exact_values: frozenset[str]
    secondary_structured_values: frozenset[str]
    coarse_values: frozenset[str]
    value_map_norm: Mapping[str, str]
    known_atomic_map: Mapping[str, str]
    negative_evidence_tokens_loose: tuple[str, ...]
    nested_key_aliases_norm: tuple[str, ...]
    hint_fields: tuple[str, ...]
    hint_fields_set: frozenset[str]
    strip_trailing_markers: tuple[tuple[str, str], ...]
    strip_suffixes_base: tuple[tuple[str, str], ...]
    strip_suffixes_with_lexicon: tuple[tuple[str, str], ...]
    strip_suffixes_base_by_last: Mapping[str, tuple[tuple[str, str], ...]]
    strip_suffixes_with_lexicon_by_last: Mapping[str, tuple[tuple[str, str], ...]]
    strip_prefixes: tuple[tuple[str, str], ...]
    strip_trailing_cjk_suffixes: tuple[str, ...]
    strip_trailing_tokens: frozenset[str]
    parent_strip_protected_remainders: frozenset[str]
    reject_refinement_values: frozenset[str]
    reject_refinement_suffixes: tuple[str, ...]
    refinement_families_norm: tuple[tuple[str, tuple[tuple[str, str], ...]], ...]  # (head_loose, ((orig, loose), ...))
    extend_attached_modifiers: tuple[tuple[str, str], ...]  # (orig, casefold)
    extend_stop_follows: tuple[str, ...]
    # Precompiled regexes
    pre_normalize_patterns: tuple[tuple[re.Pattern[str], str], ...]
    pre_replace_regexes: tuple[tuple[re.Pattern[str], str], ...]
    replace_regexes: tuple[tuple[re.Pattern[str], str], ...]
    reject_patterns: tuple[re.Pattern[str], ...]
    reject_patterns_text_only: tuple[re.Pattern[str], ...]
    exclude_patterns: tuple[re.Pattern[str], ...]
    exclude_span_patterns: tuple[re.Pattern[str], ...]
    require_span_patterns: tuple[re.Pattern[str], ...]
    include_patterns: tuple[re.Pattern[str], ...]
    valid_patterns: tuple[re.Pattern[str], ...]
    unverifiable_patterns: tuple[re.Pattern[str], ...]
    unverifiable_detect_patterns: tuple[re.Pattern[str], ...]
    strip_prefix_patterns: tuple[re.Pattern[str], ...]
    strip_trailing_cjk_exclude_patterns: tuple[re.Pattern[str], ...]
    exclude_from_coarse_patterns: tuple[re.Pattern[str], ...]
    exclude_record_patterns: tuple[re.Pattern[str], ...]
    exclude_source_field_patterns: tuple[re.Pattern[str], ...]
    require_part_context_patterns: tuple[re.Pattern[str], ...]
    require_part_field_patterns: tuple[re.Pattern[str], ...]
    exclude_local_context_patterns: tuple[re.Pattern[str], ...]
    exclude_local_prefix_patterns: tuple[re.Pattern[str], ...]
    exclude_local_suffix_patterns: tuple[re.Pattern[str], ...]
    bypass_local_exclude_if_span_patterns: tuple[re.Pattern[str], ...]
    conditional_local_excludes: tuple[CompiledCondLocalExclude, ...]
    cross_attr_exclusion: CompiledCrossAttrExclusion | None
    derive_if_missing_block_patterns: tuple[re.Pattern[str], ...]
    coarse_category_rules: tuple[CompiledCoarseRule, ...]
    derive_if_missing_rules: tuple[CompiledCoarseRule, ...]
    narrative_term_rules: tuple[CompiledNarrativeRule, ...]
    title_cue_rules: tuple[CompiledNarrativeRule, ...]
    lexicon_scan_exclude_key_res: tuple[re.Pattern[str], ...]
    lexicon_scan_mask_res: tuple[re.Pattern[str], ...]
    field_kv_trigger_rules: tuple[CompiledKvTriggerRule, ...]
    multi_splitter: re.Pattern[str] | None
    unit_spec: CompiledUnitSpec | None
    preserve_lower_unit_re: re.Pattern[str] | None
    span_unit_suffix_alt: str
    value_context_gates: Mapping[str, CompiledValueContextGate]
    open_strip_prefix_re: re.Pattern[str] | None
    open_strip_trailing_token_re: re.Pattern[str] | None
    # Identifier space-segment extension
    space_segment_re: re.Pattern[str] | None
    space_segment_reject_res: tuple[re.Pattern[str], ...]
    space_segment_reject_words: frozenset[str]
    space_segment_reject_lex_keys: frozenset[str]
    # Pre-resolved lexicon attr norm key sets
    reject_lexicon_attrs_keys: frozenset[str]
    reject_lexicon_concept_attrs_keys: frozenset[str]
    # Series split sub-series config
    split_sub_series_reject_lex_keys: frozenset[str]
    split_sub_series_generic_exclude: frozenset[str]
    split_sub_series_cue_suffixes_norm: tuple[str, ...]
    split_sub_series_skip_prefix_re: re.Pattern[str] | None
    gloss_sfxs_norm_for_series: tuple[str, ...]
    # Sub-configs
    delimited_list_override: CompiledDelimitedListConfig | None
    fallback_scan: CompiledFallbackScan | None
    trailing_slot_override: CompiledTrailingSlotOverride | None
    # Misc scalar flags for fast access
    local_context_win: int
    local_prefix_win: int
    local_suffix_win: int
    part_context_win: int
    check_local_exclude_all_sources: bool
    has_local_exclude_rules: bool
    has_part_or_local_checks: bool
    allow_struct_alpha_re: re.Pattern[str] | None


def _compile_mask_config(
    cfg: Mapping[str, Any],
    fold_fn: Callable[[Any], str] | None,
) -> CompiledMaskConfig:
    mask_regexes = _compile_re_list(cfg.get("maskRegexes"))
    raw_terms = sorted(
        [str(m).strip() for m in (cfg.get("maskTerms") or []) if str(m).strip()],
        key=len,
        reverse=True,
    )
    mask_terms_res = tuple(
        re.compile(re.escape(fold_fn(mt) if fold_fn is not None else mt), re.IGNORECASE)
        for mt in raw_terms
    )
    mask_extracted_attrs = tuple(str(a).strip() for a in (cfg.get("maskExtractedAttrs") or []) if str(a).strip())
    rules: list[CompiledMaskRule] = []
    for mr in cfg.get("maskAttrSpansWhen") or []:
        if not isinstance(mr, Mapping):
            continue
        ma = str(mr.get("attr") or "").strip()
        if not ma:
            continue
        rules.append(
            CompiledMaskRule(
                attr=ma,
                only_when_non_derived=bool(mr.get("onlyWhenNonDerived", True)),
                excl_span_res=_compile_re_list(mr.get("excludeSpanPatterns")),
                req_span_res=_compile_re_list(mr.get("spanPatterns")),
                req_cids=frozenset(str(c).strip() for c in (mr.get("orConceptIds") or []) if str(c).strip()),
                req_vals=frozenset(str(v).strip() for v in (mr.get("orValues") or []) if str(v).strip()),
                skip_pre_res=_compile_re_list(mr.get("skipPrecededByPatterns")),
            )
        )
    return CompiledMaskConfig(
        mask_regexes=mask_regexes,
        mask_terms_res=mask_terms_res,
        mask_extracted_attrs=mask_extracted_attrs,
        mask_attr_spans_when=tuple(rules),
    )


def _compile_coarse_rules(raw: Any) -> tuple[CompiledCoarseRule, ...]:
    out: list[CompiledCoarseRule] = []
    for r in raw or []:
        if not isinstance(r, Mapping):
            continue
        cat = str(r.get("category") or "").strip()
        if not cat:
            continue
        pats_raw = [str(p) for p in (r.get("patterns") or []) if str(p).strip()]
        pats = tuple(re.compile(p, re.IGNORECASE) for p in pats_raw)
        pats_longest = tuple(re.compile(p, re.IGNORECASE) for p in sorted(pats_raw, key=len, reverse=True))
        out.append(
            CompiledCoarseRule(
                category=cat,
                exact_set=_norm_key_frozenset(r.get("exact")),
                patterns=pats,
                patterns_longest_first=pats_longest,
            )
        )
    return tuple(out)


def _compile_narrative_rules(raw: Any) -> tuple[CompiledNarrativeRule, ...]:
    out: list[CompiledNarrativeRule] = []
    for r in raw or []:
        if not isinstance(r, Mapping):
            continue
        canon_list = r.get("canonicals")
        if isinstance(canon_list, list):
            targets = [str(c).strip() for c in canon_list if str(c).strip()]
        else:
            c1 = str(r.get("canonical") or "").strip()
            targets = [c1] if c1 else []
        if not targets:
            continue
        pats = _compile_re_list(r.get("patterns"))
        out.append(
            CompiledNarrativeRule(
                targets=tuple((t, normalize_alias_key(t, strip_punctuation=True)) for t in targets),
                patterns=pats,
            )
        )
    return tuple(out)


def _compile_unit_spec(pcfg: Mapping[str, Any]) -> CompiledUnitSpec | None:
    target_unit = str(pcfg.get("targetUnit") or "").strip()
    raw_conv = pcfg.get("unitConversions") or {}
    preserve_units = {
        unicodedata.normalize("NFKC", str(u)).strip()
        for u in (pcfg.get("preserveUnits") or [])
        if str(u).strip()
    }
    if not target_unit and not raw_conv and not preserve_units:
        return None
    unit_conversions: dict[str, Decimal] = {}
    for k, v in raw_conv.items():
        dv = _to_decimal(str(v))
        if dv is not None:
            unit_conversions[unicodedata.normalize("NFKC", str(k)).strip().casefold()] = dv
    all_units = tuple(
        sorted(
            {
                *[unicodedata.normalize("NFKC", str(k)).strip() for k in raw_conv.keys() if str(k).strip()],
                *preserve_units,
                *([unicodedata.normalize("NFKC", target_unit).strip()] if target_unit else []),
            },
            key=lambda s: (-len(s), s),
        )
    )
    parts: list[str] = []
    for u in all_units:
        if not u:
            continue
        esc = re.escape(u)
        if u.isascii() and u[-1].isalpha():
            parts.append(rf"{esc}(?![A-Za-z])")
        else:
            parts.append(esc)
    unit_pat = "|".join(parts)
    has_decl_re = re.compile(rf"\d+(?:,\d{{3}})*(?:\.\d+)?\s*(?:{unit_pat})", re.IGNORECASE) if unit_pat else None
    known_re = re.compile(rf"(\d+(?:,\d{{3}})*(?:\.\d+)?)\s*({unit_pat})", re.IGNORECASE) if unit_pat else None
    trailing_re = re.compile(rf"({unit_pat})\s*$", re.IGNORECASE) if unit_pat else None

    axis_order = tuple(str(a) for a in (pcfg.get("axisOrder") or []))
    axis_labels = pcfg.get("axisLabels") or {}
    unit_grp = rf"(?:\s*({unit_pat}))?" if unit_pat else r"()"
    axis_label_specs: list[tuple[str, re.Pattern[str] | None, re.Pattern[str] | None]] = []
    if axis_order and isinstance(axis_labels, Mapping) and axis_labels:
        for ak in axis_order:
            labels = [str(x).strip() for x in (axis_labels.get(ak) or []) if str(x).strip()]
            if not labels:
                continue
            cjk_l = [lb for lb in labels if _has_cjk(lb)]
            asc_l = [lb for lb in labels if not _has_cjk(lb)]
            cjk_re = (
                re.compile(
                    rf"({'|'.join(re.escape(lb) for lb in sorted(cjk_l, key=len, reverse=True))})\s*[:：=]?\s*(\d+(?:,\d{{3}})*(?:\.\d+)?){unit_grp}",
                    re.IGNORECASE,
                )
                if cjk_l
                else None
            )
            asc_re = (
                re.compile(
                    rf"(?:^|[\s×xX*＊,，、;/])({'|'.join(re.escape(lb) for lb in sorted(asc_l, key=len, reverse=True))})(?![A-Za-z])\s*[:：=]?\s*(\d+(?:,\d{{3}})*(?:\.\d+)?){unit_grp}",
                    re.IGNORECASE,
                )
                if asc_l
                else None
            )
            axis_label_specs.append((ak, cjk_re, asc_re))

    return CompiledUnitSpec(
        target_unit=target_unit,
        unit_conversions=unit_conversions,
        unit_conversions_sorted=tuple(sorted(unit_conversions.items(), key=lambda kv: (-len(kv[0]), kv[0]))),
        preserve_units_sorted=tuple((pu, pu.casefold()) for pu in sorted(preserve_units, key=lambda s: (-len(s), s))),
        all_units=all_units,
        unit_pat=unit_pat,
        has_declared_unit_re=has_decl_re,
        known_unit_re=known_re,
        trailing_unit_re=trailing_re,
        axis_order=axis_order,
        axis_label_specs=tuple(axis_label_specs),
        axis_exclude_prefixes=tuple(str(p).strip() for p in (pcfg.get("axisExcludePrefixes") or []) if str(p).strip()),
        min_val=_to_decimal(str(pcfg["minValue"])) if pcfg.get("minValue") is not None else None,
        max_val=_to_decimal(str(pcfg["maxValue"])) if pcfg.get("maxValue") is not None else None,
    )


def _compile_fallback_scan(
    fb_cfg: Mapping[str, Any],
    *,
    code: str,
    base_lex_pol: Mapping[str, Any],
    lexicon: Any | None,
    fold_fn: Callable[[Any], str] | None,
) -> CompiledFallbackScan:
    passes_compiled: list[CompiledFallbackScan] = []
    if isinstance(fb_cfg.get("passes"), list) and fb_cfg["passes"]:
        base_cfg = {k: v for k, v in fb_cfg.items() if k != "passes"}
        for pass_cfg in fb_cfg["passes"]:
            if isinstance(pass_cfg, Mapping):
                passes_compiled.append(
                    _compile_fallback_scan(
                        {**base_cfg, **pass_cfg},
                        code=code,
                        base_lex_pol=base_lex_pol,
                        lexicon=lexicon,
                        fold_fn=fold_fn,
                    )
                )

    fb_mode = str(fb_cfg.get("mode") or "coarse_rules").strip().lower()
    mask_cfg = _compile_mask_config(fb_cfg, fold_fn)

    # terms mode
    terms_raw = sorted([str(t).strip() for t in (fb_cfg.get("terms") or []) if str(t).strip()], key=len, reverse=True)
    term_map = fb_cfg.get("termMap") or {}
    terms_compiled = tuple(
        (
            term,
            re.compile(re.escape(fold_fn(term) if fold_fn is not None else term), re.IGNORECASE),
            str(term_map[term]) if term in term_map and term_map[term] else None,
        )
        for term in terms_raw
    )

    # lexicon_scan mode
    lex_policy: CompiledLexiconPolicy | None = None
    tok_policy: CompiledLexiconPolicy | None = None
    multi_gap_re: re.Pattern[str] | None = None
    excl_standalone: frozenset[str] = frozenset()
    if fb_mode == "lexicon_scan":
        lp = dict(base_lex_pol)
        lp.setdefault("minScanSurfaceLen", int(fb_cfg.get("minScanSurfaceLen") or 2))
        if fb_cfg.get("negativePrefixPatterns"):
            lp["negativePrefixPatterns"] = list(
                dict.fromkeys([*(lp.get("negativePrefixPatterns") or ()), *fb_cfg["negativePrefixPatterns"]])
            )
        if fb_cfg.get("negativeSuffixPatterns"):
            lp["negativeSuffixPatterns"] = list(
                dict.fromkeys([*(lp.get("negativeSuffixPatterns") or ()), *fb_cfg["negativeSuffixPatterns"]])
            )
        if fb_cfg.get("rejectConceptIds"):
            lp["rejectConceptIds"] = sorted(set(lp.get("rejectConceptIds") or ()) | set(fb_cfg["rejectConceptIds"]))
        if fb_cfg.get("rejectAncestorConceptIds"):
            lp["rejectAncestorConceptIds"] = sorted(
                set(lp.get("rejectAncestorConceptIds") or ()) | set(fb_cfg["rejectAncestorConceptIds"])
            )
        lex_policy = compile_lexicon_policy(lp, lexicon=lexicon, attr_code=code)
        multi_gap_re = re.compile(
            r"^(?:\s|" + str(lp.get("multiSplitRegex") or r"[/／、,，;；+＋&＆与和及配拼撞]+") + r")+$"
        )
        if fb_cfg.get("allowStandaloneTokenScan"):
            tok_policy = compile_lexicon_policy({**lp, "allowSubstringScan": False}, lexicon=lexicon, attr_code=code)
            if lexicon is not None:
                excl_standalone = frozenset(
                    lexicon.normalize(str(x), attr_code=code)
                    for x in (fb_cfg.get("excludeStandaloneTokens") or [])
                    if str(x).strip()
                )

    excl_scan_surfs = (
        frozenset(
            lexicon.normalize(str(x), attr_code=code)
            for x in (fb_cfg.get("excludeScanSurfaces") or [])
            if str(x).strip()
        )
        if lexicon is not None
        else frozenset()
    )

    tok_re = (
        re.compile(str(fb_cfg.get("tokenRegex") or r"(?<![A-Za-z0-9])([A-Za-z0-9][A-Za-z0-9\-_./]{2,31})(?![A-Za-z0-9])"))
        if fb_mode == "identifier_scan"
        else None
    )
    rej_tail_pat = str(fb_cfg.get("rejectTrailingContextRegex") or "").strip()
    rej_tail_re = re.compile(rej_tail_pat, re.IGNORECASE) if rej_tail_pat else None

    return CompiledFallbackScan(
        raw=fb_cfg,
        passes=tuple(passes_compiled),
        fields=tuple(str(f) for f in (fb_cfg.get("fields") or []) if str(f)),
        mode=fb_mode,
        defer_after_primary=bool(fb_cfg.get("deferAfterPrimary", False)),
        exclude_res=_compile_re_list(fb_cfg.get("excludePatterns")),
        require_match_res=_compile_re_list(fb_cfg.get("requireMatchPatterns")),
        mask_cfg=mask_cfg,
        terms_compiled=terms_compiled,
        lex_policy=lex_policy,
        priority_cids=tuple(str(x) for x in (fb_cfg.get("priorityConceptIds") or []) if str(x)),
        multi_gap_re=multi_gap_re,
        allow_adjacent_concat_multi=bool(fb_cfg.get("allowAdjacentConcatMulti", True)),
        allow_standalone_token_scan=bool(fb_cfg.get("allowStandaloneTokenScan", False)),
        exclude_standalone_tokens=excl_standalone,
        tok_policy=tok_policy,
        min_series_scan_len=int(fb_cfg.get("minSeriesScanLen") or 2),
        min_ascii_series_scan_len=int(fb_cfg.get("minAsciiSeriesScanLen") or 3),
        exclude_scan_surfaces=excl_scan_surfs,
        token_re=tok_re,
        reject_trailing_ctx_re=rej_tail_re,
        min_scan_len=int(fb_cfg.get("minScanLen") or 5),
        min_mixed_scan_len=int(fb_cfg.get("minMixedScanLen") or 4),
        scan_direction=str(fb_cfg.get("scanDirection") or "rtl").strip().lower(),
        measure_res=_compile_re_list(fb_cfg.get("measureRegexes")),
    )


def compile_attr_parse(
    attr: Mapping[str, Any],
    *,
    lexicon: Any | None = None,
    fold_fn: Callable[[Any], str] | None = None,
) -> CompiledAttrParse:
    code = str(attr.get("code") or "")
    pcfg = attr.get("parseConfig") or {}
    raw_lex_pol = dict(pcfg.get("lexiconResolvePolicy") or {})
    lex_policy = compile_lexicon_policy(raw_lex_pol, lexicon=lexicon, attr_code=code)

    raw_vmap = pcfg.get("valueMap") or {}
    val_map_norm = (
        {normalize_alias_key(str(k)): str(v) for k, v in raw_vmap.items() if str(k).strip()}
        if isinstance(raw_vmap, Mapping)
        else {}
    )
    known_atomic_map = {
        normalize_alias_key(str(x)): str(x).strip()
        for x in (pcfg.get("knownAtomicTerms") or [])
        if str(x).strip()
    }

    markers_raw = sorted(
        [str(x).strip() for x in (pcfg.get("stripTrailingMarkers") or []) if str(x).strip()],
        key=len,
        reverse=True,
    )
    base_sfxs = list(dict.fromkeys(str(x).strip() for x in (pcfg.get("stripSuffixes") or []) if str(x).strip()))
    base_sfxs_sorted = tuple((s, s.casefold()) for s in sorted(base_sfxs, key=len, reverse=True))
    extra_sfxs = (
        list(lexicon.attr_raw_surfaces(pcfg.get("stripLexiconSuffixAttrs") or ()))
        if (lexicon is not None and pcfg.get("stripLexiconSuffixAttrs"))
        else []
    )
    merged_sfxs = list(dict.fromkeys([*base_sfxs, *(str(x).strip() for x in extra_sfxs if str(x).strip())]))
    merged_sfxs_sorted = tuple((s, s.casefold()) for s in sorted(merged_sfxs, key=len, reverse=True))

    def _index_by_last_char(pairs: tuple[tuple[str, str], ...]) -> dict[str, tuple[tuple[str, str], ...]]:
        buckets: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for s_orig, s_low in pairs:
            if s_low:
                buckets[s_low[-1]].append((s_orig, s_low))
        return {ch: tuple(items) for ch, items in buckets.items()}

    base_sfxs_by_last = _index_by_last_char(base_sfxs_sorted)
    merged_sfxs_by_last = _index_by_last_char(merged_sfxs_sorted)

    prefixes_sorted = tuple(
        (p, p.casefold())
        for p in sorted(
            [str(x).strip() for x in (pcfg.get("stripPrefixes") or []) if str(x).strip()],
            key=len,
            reverse=True,
        )
    )
    trailing_cjk_sfxs = tuple(
        sorted(
            [str(x).strip() for x in (pcfg.get("stripTrailingCjkSuffixes") or []) if str(x).strip()],
            key=len,
            reverse=True,
        )
    )

    hint_fields = tuple(
        str(h).strip()
        for h in (pcfg.get("preferFieldOrder") or attr.get("sourceFieldHints") or [])
        if str(h).strip()
    )

    # Conditional local excludes
    pre_win = int(pcfg.get("localPrefixWindowChars") or 6)
    suf_win = int(pcfg.get("localSuffixWindowChars") or 8)
    cond_local: list[CompiledCondLocalExclude] = []
    for cond in pcfg.get("conditionalLocalExcludes") or []:
        if not isinstance(cond, Mapping):
            continue
        c_pre = _compile_re_list(cond.get("prefixPatterns"))
        c_suf = _compile_re_list(cond.get("suffixPatterns"))
        if c_pre or c_suf:
            cond_local.append(
                CompiledCondLocalExclude(
                    span_res=_compile_re_list(cond.get("spanPatterns")),
                    prefix_res=c_pre,
                    suffix_res=c_suf,
                    prefix_win=int(cond.get("prefixWindowChars") or pre_win),
                    suffix_win=int(cond.get("suffixWindowChars") or suf_win),
                )
            )

    # Cross-attr span exclusion
    cross_cfg = pcfg.get("excludeIfContainedInAttrSpan")
    cross_compiled: CompiledCrossAttrExclusion | None = None
    if isinstance(cross_cfg, Mapping) and str(cross_cfg.get("attr") or "").strip():
        cross_compiled = CompiledCrossAttrExclusion(
            target_code=str(cross_cfg["attr"]).strip(),
            only_when_target_non_derived=bool(cross_cfg.get("onlyWhenTargetIsNonDerived", True)),
            skip_span_res=_compile_re_list(cross_cfg.get("skipIfSpanMatchesPatterns")),
            excl_target_span_res=_compile_re_list(cross_cfg.get("excludeTargetSpanPatterns")),
            req_target_span_res=_compile_re_list(cross_cfg.get("requireTargetSpanPatterns")),
            or_target_cids=frozenset(str(c).strip() for c in (cross_cfg.get("orTargetConceptIds") or []) if str(c).strip()),
            or_target_field_res=_compile_re_list(cross_cfg.get("orTargetFieldPatterns")),
        )

    # KV trigger rules
    kv_compiled: list[CompiledKvTriggerRule] = []
    for rule in pcfg.get("fieldKvTriggerRules") or []:
        if not isinstance(rule, Mapping):
            continue
        canon = str(rule.get("canonical") or "").strip()
        vpat = str(rule.get("valuePattern") or "").strip()
        if not canon or not vpat:
            continue
        kpat = str(rule.get("keyPattern") or "").strip()
        evpat = str(rule.get("excludeValuePattern") or "").strip()
        kv_compiled.append(
            CompiledKvTriggerRule(
                key_re=re.compile(kpat, re.IGNORECASE) if kpat else None,
                value_re=re.compile(vpat, re.IGNORECASE),
                exclude_value_re=re.compile(evpat, re.IGNORECASE) if evpat else None,
                canonical=canon,
            )
        )

    # Multi-value splitter
    multi_splitter: re.Pattern[str] | None = None
    if attr.get("multiValue") or pcfg.get("splitDelimiters"):
        delims = [str(d) for d in (pcfg.get("splitDelimiters") or ["/", "／", "、", ",", "，", ";", "；", "·"]) if str(d)]
        if bool(pcfg.get("splitOnWhitespace", False)) and " " not in delims:
            delims.append(" ")
        pat = "|".join(re.escape(d) for d in delims)
        multi_splitter = re.compile(rf"\s*(?:{pat})\s*") if pat else None

    # Pattern helper regexes
    preserve_lower = [str(u).strip().lower() for u in (pcfg.get("preserveLowercaseUnits") or []) if str(u).strip()]
    preserve_lower_re = (
        re.compile(rf"(.+?)\s*({'|'.join(re.escape(u) for u in sorted(preserve_lower, key=len, reverse=True))})", re.IGNORECASE)
        if preserve_lower
        else None
    )
    span_unit_sfxs = [str(u).strip() for u in (pcfg.get("spanUnitSuffixes") or []) if str(u).strip()]
    span_unit_alt = "|".join(re.escape(u) for u in sorted(span_unit_sfxs, key=len, reverse=True)) if span_unit_sfxs else ""

    ctx_gates: dict[str, CompiledValueContextGate] = {}
    raw_gates = pcfg.get("valueRequireSpanContext") or {}
    if isinstance(raw_gates, Mapping):
        for gk, gspec in raw_gates.items():
            if isinstance(gspec, Mapping):
                nk = normalize_alias_key(str(gk))
                if nk and nk not in ctx_gates:
                    ctx_gates[nk] = CompiledValueContextGate(
                        norm_key=nk,
                        patterns=_compile_re_list(gspec.get("patterns")),
                        field_patterns=_compile_re_list(gspec.get("orFieldNamePatterns")),
                    )

    open_strip_pre = str(pcfg.get("openStripPrefixRegex") or "").strip()
    open_strip_trail = str(pcfg.get("openStripTrailingTokenRegex") or "").strip()

    # Refinement families
    raw_fams = pcfg.get("refinementFamilies") or {}
    fams_norm: list[tuple[str, tuple[tuple[str, str], ...]]] = []
    if isinstance(raw_fams, Mapping):
        for fh, chs in raw_fams.items():
            fh_l = _normalize_loose(str(fh))
            ch_pairs = tuple(
                (_nfkc_clean(ch), _normalize_loose(str(ch)))
                for ch in (chs or [])
                if _nfkc_clean(ch)
            )
            fams_norm.append((fh_l, ch_pairs))

    # Delimited list override
    dl_raw = pcfg.get("delimitedListOverride")
    dl_compiled: CompiledDelimitedListConfig | None = None
    if isinstance(dl_raw, Mapping):
        delim_pat = str(dl_raw.get("delimiterRegex") or r"[/／,，、+＋]+")
        dl_pol = dict(raw_lex_pol)
        if dl_raw.get("rejectConceptIds"):
            dl_pol["rejectConceptIds"] = sorted(set(dl_pol.get("rejectConceptIds") or ()) | set(dl_raw["rejectConceptIds"]))
        if dl_raw.get("rejectAncestorConceptIds"):
            dl_pol["rejectAncestorConceptIds"] = sorted(
                set(dl_pol.get("rejectAncestorConceptIds") or ()) | set(dl_raw["rejectAncestorConceptIds"])
            )
        dl_compiled = CompiledDelimitedListConfig(
            fields=tuple(str(f) for f in (dl_raw.get("fields") or ["title", "sku_name"]) if str(f)),
            min_valid=int(dl_raw.get("minValidItems") or 2),
            dl_policy=compile_lexicon_policy(dl_pol, lexicon=lexicon, attr_code=code),
            secondary_item_attrs=tuple(str(a).strip() for a in (dl_raw.get("secondaryItemAttrs") or []) if str(a).strip()),
            allow_sec_phrase=bool(dl_raw.get("allowSecondaryItemPhraseMatch", False)),
            sec_phrase_policy=compile_lexicon_policy({"allowSubstringScan": True, "minScanSurfaceLen": 2}, lexicon=lexicon, attr_code=code),
            run_re=re.compile(
                rf"[^\s;；。:：|()（）\[\]【】/／,，、+＋]+(?:\s*(?:{delim_pat})\s*[^\s;；。:：|()（）\[\]【】/／,，、+＋]+)+"
            ),
            split_re=re.compile(delim_pat),
            skip_if_derived=bool(dl_raw.get("skipIfDerived", True)),
            skip_if_structured=bool(dl_raw.get("skipIfStructured", True)),
            mask_cfg=_compile_mask_config(dl_raw, fold_fn),
        )

    # Fallback scan
    fb_raw = pcfg.get("fallbackScan")
    fb_compiled = (
        _compile_fallback_scan(fb_raw, code=code, base_lex_pol=raw_lex_pol, lexicon=lexicon, fold_fn=fold_fn)
        if isinstance(fb_raw, Mapping)
        else None
    )

    # Trailing slot override
    ts_raw = pcfg.get("trailingSlotOverride")
    ts_compiled: CompiledTrailingSlotOverride | None = None
    if isinstance(ts_raw, Mapping):
        ts_compiled = CompiledTrailingSlotOverride(
            fields=tuple(str(f) for f in (ts_raw.get("fields") or ["title"]) if str(f)),
            ignore_exact=_norm_key_frozenset(ts_raw.get("ignoreTrailingTokens")),
            ignore_res=_compile_re_list(ts_raw.get("ignoreTrailingRegexes")),
            trigger_cids=frozenset(str(c).strip() for c in (ts_raw.get("triggerConceptIds") or []) if str(c).strip()),
            max_scan=int(ts_raw.get("maxTrailingTokensScan") or 6),
            lookup_policy=compile_lexicon_policy({**raw_lex_pol, "allowSubstringScan": False}, lexicon=lexicon, attr_code=code),
        )

    # Space-segment extension
    space_seg_re = (
        re.compile(str(pcfg.get("spaceSegmentPattern") or r"^[A-Z0-9]{2,6}$"))
        if pcfg.get("extendSpaceCodeSegments")
        else None
    )
    space_seg_rej_lex = (
        lexicon.attr_norm_keys(pcfg.get("spaceSegmentRejectLexiconAttrs") or ())
        if (lexicon is not None and pcfg.get("spaceSegmentRejectLexiconAttrs"))
        else frozenset()
    )
    rej_lex_keys = (
        lexicon.attr_norm_keys(pcfg.get("rejectLexiconAttrs") or ())
        if (lexicon is not None and pcfg.get("rejectLexiconAttrs"))
        else frozenset()
    )
    rej_lex_concept_keys = (
        lexicon.attr_norm_keys(pcfg.get("rejectLexiconConceptAttrs") or ())
        if (lexicon is not None and pcfg.get("rejectLexiconConceptAttrs"))
        else frozenset()
    )

    split_sub_rej_attrs = pcfg.get("splitSubSeriesRejectLexiconAttrs") or pcfg.get("rejectLexiconAttrs") or ()
    split_sub_rej_lex = (
        lexicon.attr_norm_keys(split_sub_rej_attrs)
        if (lexicon is not None and split_sub_rej_attrs)
        else frozenset()
    )
    split_sub_gen_excl = (
        frozenset(lexicon.normalize(str(x), attr_code=code) for x in (pcfg.get("splitSubSeriesGenericExclude") or []) if str(x).strip())
        if lexicon is not None
        else frozenset()
    )
    split_sub_cue_sfxs = (
        tuple(lexicon.normalize(str(x), attr_code=code) for x in (pcfg.get("splitSubSeriesCueSuffixes") or []) if str(x).strip())
        if lexicon is not None
        else ()
    )
    split_sub_skip_re = (
        re.compile(
            str(
                pcfg.get("splitSubSeriesSkipPrefixRegex")
                or r"^(?:de|du|des|di|da|by|of|for|x|&|\+|and|the|a|an|in|on|at|to|from|par|pour|en|au|aux)\b"
            ),
            re.IGNORECASE,
        )
        if pcfg.get("preferSplitSubSeriesMatch")
        else None
    )
    gloss_sfxs_series = (
        tuple(
            lexicon.normalize(str(x), attr_code=code)
            for x in (raw_lex_pol.get("glossStripSuffixes") or pcfg.get("splitSubSeriesCueSuffixes") or ())
            if str(x).strip()
        )
        if lexicon is not None
        else ()
    )

    excl_record = _compile_re_list(pcfg.get("excludeRecordPatterns"))
    excl_src_field = _compile_re_list(pcfg.get("excludeSourceFieldPatterns"))
    req_part_ctx = _compile_re_list(pcfg.get("requirePartContextPatterns"))
    req_part_fld = _compile_re_list(pcfg.get("requirePartFieldPatterns"))
    excl_local_ctx = _compile_re_list(pcfg.get("excludeLocalContextPatterns"))
    excl_local_pre = _compile_re_list(pcfg.get("excludeLocalPrefixPatterns"))
    excl_local_suf = _compile_re_list(pcfg.get("excludeLocalSuffixPatterns"))
    excl_span = _compile_re_list(pcfg.get("excludeSpanPatterns"))
    bypass_span = _compile_re_list(pcfg.get("bypassLocalExcludeIfSpanPatterns"))
    has_local_excl = bool(excl_local_ctx or excl_local_pre or excl_local_suf or excl_span or cond_local)
    has_any_ctx_check = bool(excl_record or excl_src_field or req_part_ctx or has_local_excl)

    alpha_min = int(pcfg.get("allowAlphaWhenStructuredMinLen") or 6)
    alpha_max = int(pcfg.get("allowAlphaWhenStructuredMaxLen") or 20)
    allow_struct_alpha_re = (
        re.compile(rf"[A-Za-z]{{{alpha_min},{alpha_max}}}")
        if pcfg.get("allowAlphaWhenStructured")
        else None
    )

    ext_mods = sorted(
        [str(m).strip() for m in (pcfg.get("extendAttachedModifiers") or []) if str(m).strip()],
        key=len,
        reverse=True,
    )

    return CompiledAttrParse(
        code=code,
        raw_pcfg=pcfg,
        lexicon_policy=lex_policy,
        allow_negative_values=_norm_key_frozenset(pcfg.get("allowNegativeValues")),
        extra_unknown_sentinels=_norm_key_frozenset(pcfg.get("extraUnknownSentinels")),
        reject_exact_values=_norm_key_frozenset(pcfg.get("rejectExactValues")),
        secondary_structured_values=_norm_key_frozenset(pcfg.get("secondaryStructuredValues")),
        coarse_values=_norm_key_frozenset(pcfg.get("coarseValues")),
        value_map_norm=val_map_norm,
        known_atomic_map=known_atomic_map,
        negative_evidence_tokens_loose=tuple(
            _normalize_loose(str(t))
            for t in (pcfg.get("negativeEvidenceTokens") or [])
            if str(t).strip()
        ),
        nested_key_aliases_norm=tuple(
            normalize_alias_key(str(a))
            for a in (pcfg.get("nestedKeyAliases") or [])
            if str(a).strip()
        ),
        hint_fields=hint_fields,
        hint_fields_set=frozenset(hint_fields),
        strip_trailing_markers=tuple((m, m.casefold()) for m in markers_raw),
        strip_suffixes_base=base_sfxs_sorted,
        strip_suffixes_with_lexicon=merged_sfxs_sorted,
        strip_suffixes_base_by_last=base_sfxs_by_last,
        strip_suffixes_with_lexicon_by_last=merged_sfxs_by_last,
        strip_prefixes=prefixes_sorted,
        strip_trailing_cjk_suffixes=trailing_cjk_sfxs,
        strip_trailing_tokens=frozenset(
            str(t).strip().casefold() for t in (pcfg.get("stripTrailingTokens") or []) if str(t).strip()
        ),
        parent_strip_protected_remainders=_norm_key_frozenset(pcfg.get("parentStripProtectedRemainders")),
        reject_refinement_values=_norm_key_frozenset(pcfg.get("rejectRefinementValues")),
        reject_refinement_suffixes=tuple(
            str(x).strip() for x in (pcfg.get("rejectRefinementSuffixes") or []) if str(x).strip()
        ),
        refinement_families_norm=tuple(fams_norm),
        extend_attached_modifiers=tuple((m, m.casefold()) for m in ext_mods),
        extend_stop_follows=tuple(str(sf).strip() for sf in (pcfg.get("extendStopFollows") or []) if str(sf).strip()),
        pre_normalize_patterns=_compile_replace_pairs(pcfg.get("preNormalizePatterns")),
        pre_replace_regexes=_compile_replace_pairs(pcfg.get("preReplaceRegexes")),
        replace_regexes=_compile_replace_pairs(pcfg.get("replaceRegexes")),
        reject_patterns=_compile_re_list(pcfg.get("rejectPatterns")),
        reject_patterns_text_only=_compile_re_list(pcfg.get("rejectPatternsTextOnly")),
        exclude_patterns=_compile_re_list(pcfg.get("excludePatterns")),
        exclude_span_patterns=excl_span,
        require_span_patterns=_compile_re_list(pcfg.get("requireSpanPatterns")),
        include_patterns=_compile_re_list(pcfg.get("includePatterns")),
        valid_patterns=_compile_re_list(pcfg.get("validPatterns")),
        unverifiable_patterns=_compile_re_list(pcfg.get("unverifiablePatterns")),
        unverifiable_detect_patterns=_compile_re_list(pcfg.get("unverifiableDetectPatterns")),
        strip_prefix_patterns=_compile_re_list(pcfg.get("stripPrefixPatterns")),
        strip_trailing_cjk_exclude_patterns=_compile_re_list(pcfg.get("stripTrailingCjkExcludePatterns")),
        exclude_from_coarse_patterns=_compile_re_list(pcfg.get("excludeFromCoarsePatterns")),
        exclude_record_patterns=excl_record,
        exclude_source_field_patterns=excl_src_field,
        require_part_context_patterns=req_part_ctx,
        require_part_field_patterns=req_part_fld,
        exclude_local_context_patterns=excl_local_ctx,
        exclude_local_prefix_patterns=excl_local_pre,
        exclude_local_suffix_patterns=excl_local_suf,
        bypass_local_exclude_if_span_patterns=bypass_span,
        conditional_local_excludes=tuple(cond_local),
        cross_attr_exclusion=cross_compiled,
        derive_if_missing_block_patterns=_compile_re_list(pcfg.get("deriveIfMissingBlockPatterns")),
        coarse_category_rules=_compile_coarse_rules(pcfg.get("coarseCategoryRules")),
        derive_if_missing_rules=_compile_coarse_rules(pcfg.get("deriveIfMissingRules")),
        narrative_term_rules=_compile_narrative_rules(pcfg.get("narrativeTermRules")),
        title_cue_rules=_compile_narrative_rules(pcfg.get("titleCueRules")),
        lexicon_scan_exclude_key_res=_compile_re_list(pcfg.get("lexiconScanExcludeKeyPatterns")),
        lexicon_scan_mask_res=_compile_re_list(pcfg.get("lexiconScanMaskRegexes")),
        field_kv_trigger_rules=tuple(kv_compiled),
        multi_splitter=multi_splitter,
        unit_spec=_compile_unit_spec(pcfg),
        preserve_lower_unit_re=preserve_lower_re,
        span_unit_suffix_alt=span_unit_alt,
        value_context_gates=ctx_gates,
        open_strip_prefix_re=re.compile(open_strip_pre, re.IGNORECASE) if open_strip_pre else None,
        open_strip_trailing_token_re=re.compile(open_strip_trail, re.IGNORECASE) if open_strip_trail else None,
        space_segment_re=space_seg_re,
        space_segment_reject_res=_compile_re_list(pcfg.get("spaceSegmentRejectPatterns")),
        space_segment_reject_words=frozenset(
            str(w).strip().casefold() for w in (pcfg.get("spaceSegmentRejectWords") or []) if str(w).strip()
        ),
        space_segment_reject_lex_keys=space_seg_rej_lex,
        reject_lexicon_attrs_keys=rej_lex_keys,
        reject_lexicon_concept_attrs_keys=rej_lex_concept_keys,
        split_sub_series_reject_lex_keys=split_sub_rej_lex,
        split_sub_series_generic_exclude=split_sub_gen_excl,
        split_sub_series_cue_suffixes_norm=split_sub_cue_sfxs,
        split_sub_series_skip_prefix_re=split_sub_skip_re,
        gloss_sfxs_norm_for_series=gloss_sfxs_series,
        delimited_list_override=dl_compiled,
        fallback_scan=fb_compiled,
        trailing_slot_override=ts_compiled,
        local_context_win=int(pcfg.get("localContextWindowChars") or 8),
        local_prefix_win=pre_win,
        local_suffix_win=suf_win,
        part_context_win=int(pcfg.get("partContextWindowChars") or 16),
        check_local_exclude_all_sources=bool(pcfg.get("checkLocalExcludeAllSources", False)),
        has_local_exclude_rules=has_local_excl,
        has_part_or_local_checks=has_any_ctx_check,
        allow_struct_alpha_re=allow_struct_alpha_re,
    )
