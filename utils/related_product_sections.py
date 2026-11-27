# 商品页「Related products / You may also like」区块不是本商品的促销文案，抽取与核验都不引用。
from __future__ import annotations

import re

_RELATED = re.compile(
    r"^(#{1,6}\s*)?(related products|you may also like|you might also like|"
    r"recommended(?:\s+(?:for you|products))?|customers? also (?:bought|viewed)|"
    r"similar products|more products?)\s*$",
    re.I,
)
_NEXT_HEADING = re.compile(r"^(#{1,6}\s+)\S")


def without_related_product_sections(text: str) -> str:
    """去掉推荐商品、相关商品区块，只保留本商品主文案。"""
    lines = str(text or "").splitlines()
    kept: list[str] = []
    skipping = False
    heading_level = 0
    for line in lines:
        match = _RELATED.match(line.strip())
        if match:
            skipping = True
            hashes = match.group(1) or ""
            heading_level = hashes.count("#")
            continue
        if skipping:
            nxt = _NEXT_HEADING.match(line.strip())
            if nxt and (heading_level == 0 or nxt.group(1).count("#") <= heading_level):
                skipping = False
            elif heading_level == 0 and nxt:
                skipping = False
        if not skipping:
            kept.append(line)
    return "\n".join(kept)
