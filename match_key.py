"""Native-name normalisation for matching.

    display name : brackets removed -> Simplified (OpenCC t2s, only if Chinese) -> NFKC,
                   spaces kept. Written to the output as simplified_chinese_name.
    match key    : built from the display name (internal only, never written)
        1. remove percentage tags (90%, 12.5%)
        2. keep only the Chinese characters (Latin letters, digits, special
           characters and spaces are dropped)
        3. Chinese left            -> that is the key            (kind "chinese")
           nothing left            -> English-only name: spaces removed,
                                      upper-cased                 (kind "english")
        4. a Chinese key made only of legal-form words (有限公司, 集团, ...) is
           not matched                                            (kind "generic")

    ETERNAL GREAT INTERNATIONAL LIMITED (长宏国际有限公司) -> 长宏国际有限公司
    湖南湘投国际投资有限公司(90%)                            -> 湖南湘投国际投资有限公司
"""
import re

import pandas as pd

from src.code.text_utils import has_cjk, is_blank, normalise_width, to_simplified

# every bracket type, half- and full-width
_BRACKETS = re.compile(r"[()（）\[\]［］【】{}｛｝〔〕〖〗《》〈〉<>＜＞「」『』]")
_PERCENT = re.compile(r"\d+(?:\.\d+)?\s*[%％]")
_NOT_CJK = re.compile(r"[^㐀-鿿]+")
_CONTENT = re.compile(r"[0-9A-Za-z]")

# legal-form words: a Chinese key made only of these is too generic to match
_LEGAL_WORDS = [
    "股份有限公司", "有限责任公司", "有限合伙企业", "有限公司", "股份公司", "集团公司",
    "合伙企业", "有限合伙", "分公司", "总公司", "子公司", "控股", "集团", "公司",
    "企业", "有限", "股份", "责任", "分厂", "总厂", "工厂", "厂", "分", "总",
]
_GENERIC = re.compile("^(?:" + "|".join(sorted(map(re.escape, _LEGAL_WORDS), key=len, reverse=True)) + ")+$")


def remove_brackets(text: str) -> str:
    return _BRACKETS.sub("", text)


def display_name(native):
    """Native name -> simplified_chinese_name (spaces kept)."""
    if is_blank(native):
        return pd.NA
    text = remove_brackets(str(native))
    if has_cjk(text):
        text = to_simplified(text)
    # NFKC can turn some characters into brackets (e.g. ⑴ -> (1)), so strip again
    text = normalise_width(remove_brackets(normalise_width(text)))
    return text or pd.NA


def make_key(display):
    """simplified_chinese_name -> (key, kind). kind: chinese / english / generic / blank.
    key is None unless kind is chinese or english."""
    if is_blank(display):
        return None, "blank"
    text = _PERCENT.sub("", str(display))
    chinese = _NOT_CJK.sub("", text)
    if chinese:
        if _GENERIC.match(chinese):
            return None, "generic"
        return chinese, "chinese"
    english = re.sub(r"\s+", "", str(display)).upper()
    if _CONTENT.search(english):
        return english, "english"
    return None, "blank"


def match_key(display):
    """Key only (None when the name is not matched)."""
    return make_key(display)[0]
    
