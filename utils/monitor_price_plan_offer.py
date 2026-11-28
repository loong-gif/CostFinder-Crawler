from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import re

from utils.monitor_price_plan_common import (
    _PRICE_FIELDS, _Review, _id, _number, _rounded, _service_name_key, _text,
)
from utils.db_write_repair import repaired_item_name, repaired_offer_text
from utils.db_write_rules import has_discount_value, offer_text_problem, stored_item_name_problem
from utils.offer_conditions import _normalize_text, section_context
from utils.offer_scope_filter import short_item_label
from utils.offer_evidence_validator import (
    stated_paid_and_delivered, validate_offer_evidence,
)
from utils.offer_bogo import _item_keys
from utils.offer_price_context import narrow_offer_price_passage, unit_price_context_is_ambiguous
from utils.decision_questions import requires_new_customer
from utils.service_price_guard import infer_explicit_per_unit_price
from utils.promo_offer_items_db import is_blanket_offer_text
from utils.offer_purchase_semantics import service_supported_by_source
from utils.offer_price_normalize import discount_only_price_model



def _resolve_items(offer: dict, services: list[dict], business_id: int) -> list[dict]:
    raw_items = offer.get("items")
    if not isinstance(raw_items, list) or not raw_items or any(not isinstance(i, dict) for i in raw_items):
        raise _Review("missing_or_invalid_items")
    blanket = is_blanket_offer_text(offer.get("offer_raw_text"))
    items = []
    for item in raw_items:
        candidate_name = item.get("service_name")
        invalid_hint = bool(candidate_name and _text(candidate_name) != "others" and not service_supported_by_source(candidate_name, offer.get("source_offer_raw_text", offer.get("offer_raw_text"))))
        if invalid_hint:
            candidate_name = None
        if not candidate_name or _text(candidate_name) == "others":
            candidate_name = item.get("item_name")
        name = str(candidate_name or "").strip()
        if not name:
            raise _Review("missing_item_name")
        area = _text(item.get("service_area"))
        if blanket:
            service_id, stored_name = None, str(item.get("item_name") or name).strip()
            if stored_item_name_problem(stored_name, offer.get("offer_raw_text")):
                # blanket offer 的名称不合格时取原文短标签（与 offers 阶段相同）
                stored_name = short_item_label(offer.get("offer_raw_text"))
        else:
            service_id = item.get("service_id")
            candidates = [s for s in services if s.get("business_id") == business_id]
            if service_id is not None:
                _id(service_id)
                candidates = [s for s in candidates if s.get("service_id") == service_id]
                candidates = [s for s in candidates if _service_name_key(s.get("service_name")) == _service_name_key(name)]
            else:
                candidates = [s for s in candidates if _service_name_key(s.get("service_name")) == _service_name_key(name)]
            candidates = [s for s in candidates if not invalid_hint and service_supported_by_source(s.get("service_name"), offer.get("source_offer_raw_text", offer.get("offer_raw_text")))]
            if area:
                candidates = [s for s in candidates if _text(s.get("service_area")) == area]
            if len(candidates) == 1:
                service_id = candidates[0]["service_id"]
            else:
                # Store the evidenced item without guessing a catalogue FK.
                service_id = None
            # item_name keeps the source title; the catalogue name is only the FK's label.
            stored_name = str(item.get("item_name") or name).strip()
            if stored_item_name_problem(stored_name, offer.get("offer_raw_text")):
                stored_name = repaired_item_name(stored_name)
        quantity = _number(item.get("delivered_units", item.get("quantity")), "delivered_units", positive=True)
        _number(item.get("unit_price"), "unit_price")
        if offer.get("quantity_kind", "fixed") != "fixed":
            quantity = None
        raw_text = str(offer.get("offer_raw_text") or "")
        # 原文里没有写成数量的数字（年份、货号）先清掉，避免在 smallint 上限上翻转失败
        if quantity is not None:
            shown = re.escape(f"{quantity:g}")
            counts = stated_paid_and_delivered(raw_text)
            mentioned = bool(re.search(
                rf"\b{shown}\s*(?:units?|vials?|syringes?|sessions?|treatments?|areas?|items?)\b",
                raw_text, re.I))
            if counts and quantity in (counts[0], counts[1] - counts[0], counts[1]):
                mentioned = True
            if not mentioned:
                quantity = None
        if quantity is not None and (quantity != quantity.to_integral_value() or quantity > 32767):
            raise _Review("unrepresentable_delivered_quantity")
        items.append({"item_name": stored_name, "service_id": service_id,
                      "delivered_units": int(quantity) if quantity is not None else None,
                      "unit_price": None})
    keys = _item_keys(items, offer, raw_items)
    if len(keys) != len(set(keys)):
        raise _Review("duplicate_offer_service")
    return items


_HEADING = re.compile(r"^\s{0,3}(#+)\s")


def _offer_block(offer_raw_text: str, markdown: str) -> str | None:
    """offer 所在的 markdown 区块，用作新客、会员等条件的核验范围；原文在 markdown 中找不到时返回 None。
    有标题时取最近的上方标题到下一个同级或更高级标题之前，并在前面加上各级上层标题
    （页面标题 "New Patient Specials" 下的子标题卡片同样受它限定）；没有标题时取所在段落，
    再加上紧随其后以 * 或 _ 开头的脚注段落。"""
    fragments = [_normalize_text(p) for p in re.split(r"[\n\r|•]+", offer_raw_text)]
    fragments = [f for f in fragments if f]
    if not fragments:
        return None
    lines = markdown.splitlines()
    normalized = [_normalize_text(line) for line in lines]

    def located(start: int) -> bool:
        # 原文的各片段依次出现在 start 起的同一行或其后连续的非空行里（允许中间夹空行）
        position = start
        for fragment in fragments[1:]:
            if fragment in normalized[position]:
                continue
            position += 1
            while position < len(lines) and not normalized[position].strip():
                position += 1
            if position >= len(lines) or fragment not in normalized[position]:
                return False
        return True

    # 多张卡片都以同一行开头（"Botox"）时按完整原文定位；仍有多处匹配就不猜测，交给整页核验
    matches = [i for i in range(len(lines)) if fragments[0] in normalized[i] and located(i)]
    if len(matches) != 1:
        return None
    index = matches[0]
    start = next((i for i in range(index, -1, -1) if _HEADING.match(lines[i])), None)
    if start is not None:
        level = len(_HEADING.match(lines[start])[1])
        end = next((i for i in range(index + 1, len(lines))
                    if (m := _HEADING.match(lines[i])) and len(m[1]) <= level), len(lines))
        ancestors, upper = [], level
        for i in range(start - 1, -1, -1):
            if (m := _HEADING.match(lines[i])) and len(m[1]) < upper:
                ancestors.insert(0, lines[i])
                upper = len(m[1])
        return "\n".join(ancestors + lines[start:end])
    start = index
    while start > 0 and lines[start - 1].strip():
        start -= 1
    end = index + 1
    while True:
        while end < len(lines) and lines[end].strip():
            end += 1
        following = end
        while following < len(lines) and not lines[following].strip():
            following += 1
        if following < len(lines) and lines[following].lstrip().startswith(("*", "_")):
            end = following + 1
        else:
            break
    return "\n".join(lines[start:end])


def _validated_offer(raw: dict, markdown: str, items: list[dict],
                     page_title: str | None = None) -> tuple[dict | None, str | None]:
    candidate = deepcopy(raw)
    candidate["offer_raw_text"] = repaired_offer_text(raw.get("offer_raw_text"))
    for field in _PRICE_FIELDS:
        value = _number(candidate.get(field), field)
        if field == "discount_percent" and value is not None and value > 100:
            raise _Review("invalid_discount_percent")
    conditions = candidate.get("conditions")
    if isinstance(conditions, list):
        candidate["conditions"] = [
            {"requirement": c, "evidence": c} if isinstance(c, str) else c for c in conditions
        ]
    candidate["items"] = []
    for original, resolved in zip(raw["items"], items):
        item = deepcopy(original)
        item["quantity"] = resolved["delivered_units"]
        # Explicit rates still need validation when a percent/amount-only
        # per-unit offer legitimately has no master discount_price.
        if raw.get("price_model") != "per_unit" or raw.get("discount_price") is not None:
            item.pop("unit_price", None)
        candidate["items"].append(item)
    raw_text = str(raw.get("offer_raw_text") or "")
    if (raw.get("discount_price") is not None and unit_price_context_is_ambiguous(raw_text)):
        narrowed = narrow_offer_price_passage(raw_text, markdown, raw.get("discount_price"))
        if narrowed:
            raw = {**raw, "offer_raw_text": narrowed}
            candidate["offer_raw_text"] = narrowed
            raw_text = narrowed
        elif not raw.get("is_package") and len(items) == 1:
            return None, "ambiguous_unit_price_context"
    block = _offer_block(str(raw.get("offer_raw_text") or ""), markdown)
    decision = validate_offer_evidence(candidate, markdown, scope_text=block, section_text=section_context(
        raw.get("offer_raw_text"), markdown, page_title))
    if not decision.accepted:
        return None, decision.reason
    if any(issue.field in _PRICE_FIELDS for issue in decision.issues):
        return None, "unsupported_price_evidence"
    # Unsupported quantity/unit/area fields are written as NULL (the validator already cleared them). Still
    # quarantine an unevidenced item rate (price evidence) and a new-customer flag the page itself mentions.
    unsafe = [issue for issue in decision.issues if issue.field not in _PRICE_FIELDS and not issue.field.endswith(".service_name")]
    if any(issue.field.endswith(".unit_price") for issue in unsafe):
        return None, "unsupported_price_evidence"
    # 区块外的新客字样不足以证明标志，但页面任何位置写了新客限制时不能悄悄清除标志
    if any(issue.field == "is_new_customer_required" for issue in unsafe) and requires_new_customer(markdown):
        return None, "unsupported_scope_or_quantity"
    for issue in unsafe:
        cleared = re.fullmatch(r"items\[(\d+)\]\.quantity", issue.field)
        if cleared and int(cleared.group(1)) < len(items):
            items[int(cleared.group(1))]["delivered_units"] = None
    offer = decision.offer
    model = raw.get("price_model", "total")
    quantity_kind = raw.get("quantity_kind", "fixed")
    if model not in {"total", "per_unit", "from"} or quantity_kind not in {"fixed", "minimum", "variable"}:
        raise _Review("unsupported_price_or_quantity_model")
    for flag in ("is_package", "is_membership_required", "is_new_customer_required"):
        if flag in raw and not isinstance(raw[flag], bool):
            raise _Review(f"invalid_boolean:{flag}")
    # 一个 offer 含多个项目就是套餐
    package = raw.get("is_package", False) or len(items) > 1
    qty = _number(items[0]["delivered_units"], "delivered_units") if len(items) == 1 else None
    if model == "per_unit" and len(items) > 1:
        raise _Review("ambiguous_package_unit_price")
    prices = {field: offer.get(field) for field in _PRICE_FIELDS}
    rate_text = str(raw.get("offer_raw_text") or "")
    explicit_rate = infer_explicit_per_unit_price(rate_text)
    if (prices["discount_price"] is not None and not package and len(items) == 1 and explicit_rate is None
            and infer_explicit_per_unit_price(rate_text, prefer_first=True) is not None):
        return None, "ambiguous_unit_price_context"
    if model == "per_unit" and prices["discount_price"] is not None:
        if explicit_rate is None or abs(Decimal(str(explicit_rate)) - Decimal(str(prices["discount_price"]))) > Decimal(".0001"):
            return None, "per_unit_price_without_stated_rate"
    if model == "total" and prices["discount_price"] is not None and explicit_rate is not None:
        if abs(Decimal(str(explicit_rate))-Decimal(str(prices["discount_price"]))) <= Decimal(".0001"):
            model = "per_unit"
    # 只有折扣金额或百分比的按单位 offer 存为 total，但页面写明并通过核验的单位费率仍写入 item
    stated_per_unit = model == "per_unit"
    model = discount_only_price_model({**prices, "price_model": model, "is_package": package})
    if model == "from" and prices["discount_price"] is None and prices["regular_price"] is None:
        # Percent/amount-only discounts have no starting price to represent.
        model = "total"
    if model == "per_unit" and qty is not None:
        free_counts = stated_paid_and_delivered(str(raw.get("offer_raw_text") or ""))
        if free_counts and qty != free_counts[1]:
            return None, "paid_and_delivered_quantity_conflict"
        paid_qty = free_counts[0] if free_counts else qty
        for field in ("discount_price", "regular_price"):
            value = _number(prices[field], field)
            if value is not None:
                prices[field] = _rounded(value * (paid_qty if field == "discount_price" else qty))
        if prices["discount_amount"] is not None:
            prices["discount_amount"] = _rounded(_number(prices["discount_amount"], "discount_amount") * qty)
    regular = _number(prices["regular_price"], "regular_price")
    discount = _number(prices["discount_price"], "discount_price")
    # 金额互相矛盾时按页面明示的折后价更新：高于折后价的原价不成立，与原价、折后价对不上的节省金额或百分比置空
    if regular is not None and discount is not None and discount > regular:
        regular = None
        prices.update(regular_price=None, discount_amount=None, discount_percent=None)
    if regular is not None and discount is not None:
        amount = _number(prices["discount_amount"], "discount_amount")
        percent = _number(prices["discount_percent"], "discount_percent")
        if (amount is not None and abs(regular-discount-amount) > Decimal(".011")
                or percent is not None and regular > 0 and
                abs((regular-discount)*100/regular-percent) >= Decimal("1")):
            prices.update(discount_amount=None, discount_percent=None)
    if not has_discount_value(prices):
        return None, "no_supported_discount_field"
    for item_index, item in enumerate(items):
        delivered = _number(item["delivered_units"], "delivered_units")
        if not package and discount is not None:
            if delivered is not None:
                item["unit_price"] = _rounded(discount / delivered, "0.0001")
            else:
                item["unit_price"] = float(discount)
        elif not package and stated_per_unit:
            validated = offer["items"][item_index].get("unit_price")
            item["unit_price"] = float(_number(validated, "unit_price")) if validated is not None else None
    master = {**prices, "offer_raw_text": str(offer["offer_raw_text"]).strip(),
              "price_model": model, "is_package": package, "is_active": True,
              "is_membership_required": bool(offer.get("is_membership_required")),
              "is_new_customer_required": bool(offer.get("is_new_customer_required")),
              "conditions": offer["conditions"], "min_items": raw.get("min_items")}
    # 与数据库触发器同口径的结构检查：在这里拒绝单条 offer，不让整个待执行 SQL 文件被数据库回滚
    problems = [offer_text_problem(master["offer_raw_text"], model)]
    problems += [stored_item_name_problem(item["item_name"], master["offer_raw_text"]) for item in items]
    problem = next((p for p in problems if p), None)
    if problem:
        return None, problem
    return master, None


def offer_rejection(raw: dict, markdown: str) -> str | None:
    """文本抽取的 offer 在计划中会被拒绝的原因；能通过校验时返回 None。
    与计划相同：先做购买语义拆分，再对每个拆出的 offer 解析 item（不对应服务目录）并校验。"""
    from utils.offer_purchase_semantics import normalize_purchase_offers
    pieces, reviews = normalize_purchase_offers([raw], markdown)
    if reviews:
        return reviews[0]["reason"]
    for piece in pieces:
        try:
            _, reason = _validated_offer(piece, markdown, _resolve_items(piece, [], None))
        except _Review as exc:
            return str(exc)
        if reason:
            return reason
    return None


def _term_values(master: dict) -> dict:
    # min_items 只用于条款的 min_quantity，不属于 promo_offer_master 的列
    min_items = master.pop("min_items", None)
    conditions = master.get("conditions") or []
    if not isinstance(conditions, list) or any(not isinstance(c, str) for c in conditions):
        raise _Review("invalid_offer_conditions")
    text = " ".join([str(master.get("offer_raw_text") or ""), *conditions])
    unit_pattern = r"(units?|vials?|syringes?|sessions?|treatments?|areas?|items?)"
    minimum = re.search(r"\b(?:minimum|min\.?|at\s+least)\s+(\d+(?:\.\d+)?)\s*" + unit_pattern + r"\b", text, re.I)
    if minimum is None:
        minimum = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:\+|or\s+more)\s*" + unit_pattern + r"\b", text, re.I)
    if minimum is None:
        minimum = re.search(r"\b(\d+(?:\.\d+)?)\s*" + unit_pattern + r"\s*(?:minimum|or\s+more)\b", text, re.I)
    min_quantity = None
    min_unit = None
    if minimum:
        min_quantity = float(Decimal(minimum.group(1)))
        unit = minimum.group(2).lower().rstrip("s")
        min_unit = {"unit":"unit", "vial":"vial", "syringe":"syringe",
                    "session":"session", "treatment":"treatment", "area":"area", "item":"item"}.get(unit)
        if min_unit is None:
            raise _Review("unsupported_minimum_purchase_unit")
    if min_items is not None:
        min_quantity, min_unit = float(min_items), "item"
    one_per = bool(re.search(r"\b(?:one|1)\s+per\s+(?:patient|person|client)\b|"
                             r"\b(?:once|one time|1 time)\s+per\s+(?:patient|person|client)\b", text, re.I))
    return {"raw_terms":conditions, "min_quantity":min_quantity, "min_unit":min_unit,
            "is_one_per_patient":one_per,
            "is_new_customer_required":bool(master.get("is_new_customer_required")),
            "is_membership_required":bool(master.get("is_membership_required"))}
