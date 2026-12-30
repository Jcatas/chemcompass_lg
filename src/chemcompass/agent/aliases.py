"""Request keywords the planner understands.

These are *input data*, not interface text: a chemist may phrase a request in English or
Chinese, and the planner must map either to the same stage. Everything a foreign user sees --
CLI help, errors, docs, tool descriptions, explanations -- is English; this table exists so a
non-English request still lands on the right stage.

Keep this file as the only place with non-ASCII vocabulary, and keep it data-only: no logic,
no messages. ``tests/test_english_only.py`` enforces both.
"""
from __future__ import annotations

#: stage -> words that name it in a request (lower-case; matched as substrings)
STAGE_MENTIONS: dict[str, tuple[str, ...]] = {
    "smiles": ("smiles", "sdf", "structure", "molecule table"),
    "cas": ("cas", "cas number", "pubchem"),
    "suppliers": ("supplier", "suppliers", "buy", "buyable", "purchase", "vendor",
                  "commercial availability", "procure",
                  # Chinese aliases
                  "供应商", "购买", "采购",
                  "能不能买", "可得性"),
    "askcos": ("retro", "retrosynth", "retrosynthesis", "synthesis", "route search", "askcos",
               # Chinese aliases
               "逆合成", "路线搜索"),
    "routes": ("route", "routes", "pathway",
               # Chinese aliases
               "路径"),
    "conditions": ("condition", "conditions", "reaction conditions",
                   # Chinese aliases
                   "条件"),
    "format": ("format", "formatting", "a1",
               # Chinese aliases
               "格式化"),
    "paroutes": ("paroutes", "template", "template match",
                 # Chinese aliases
                 "模板"),
    "selector": ("score", "scoring", "rank", "ranking", "top", "dps", "select",
                 # Chinese aliases
                 "评分", "排序", "选择", "前五"),
}

#: words that make a request "synthesis" rather than "just buy it"
SYNTHESIS_WORDS: tuple[str, ...] = (
    "synthes", "retro", "route", "dps", "score",
    # Chinese aliases
    "路线", "逆合成", "评分",
)

#: words that ask for the structure-input stage alongside suppliers
STRUCTURE_WORDS: tuple[str, ...] = ("smiles", "sdf", "structure",
                                    # Chinese aliases
                                    "结构", "分子表")
