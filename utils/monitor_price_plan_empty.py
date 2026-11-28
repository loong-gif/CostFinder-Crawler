from __future__ import annotations

from utils.decision_questions import offer_kinds
from utils.monitor_price_plan_common import OFFERS, PROMOTIONS, _text

# 不作为 offer 收录的内容：会员档与会员权益、礼品卡与积分项目。页面上仍保留时随页面一起停用。
# 会员专享的治疗优惠（is_membership_required）仍是 offer，只按决策模型判定的种类区分，不看标志位
NOT_OFFER_KINDS = {"membership_plan", "membership_term_offer", "non_service_target", "gift_card_offer"}


def _not_offer_quotes(active_offers: list[dict], page: str, expired_quotes) -> set[str]:
    """仍出现在页面上的现有 offer 中，决策模型判为不作为 offer 收录的原文。"""
    undecided = {quote: str(offer.get("offer_raw_text")) for offer in active_offers
                 if (quote := _text(offer.get("offer_raw_text"))) and quote not in expired_quotes and quote in page}
    if not undecided:
        return set()
    kinds = offer_kinds([(raw, None) for raw in undecided.values()])
    return {quote for quote, kind in zip(undecided, kinds) if kind in NOT_OFFER_KINDS}


def without_offers_verified(evidence: dict, markdown: str, active_offers: list[dict],
                            page_expired_matches: list, expired_quotes=frozenset()) -> bool:
    """页面没有当前优惠：证据完整，且现有 active offer 的原文不在页面上、属于已过期活动，或不作为 offer 收录。"""
    if not (evidence.get("complete") is True and evidence.get("all_offers_extracted") is True
            and evidence.get("accessible") is True and evidence.get("image_review_complete") is True):
        return False
    if page_expired_matches:
        return True
    page = _text(markdown)
    if any(not _text(o.get("offer_raw_text")) for o in active_offers):
        return False
    not_offers = _not_offer_quotes(active_offers, page, expired_quotes)
    return all(quote in expired_quotes or quote not in page or quote in not_offers
               for quote in (_text(o.get("offer_raw_text")) for o in active_offers))


def deactivate_missing(emit, offers, promotions, *, complete, empty_verified, matched, selected, expired):
    """证据完整时停用消失的记录。仅证实活动过期时，停用范围限于对应活动。"""
    if complete:
        for offer in offers:
            if (offer.get("is_active") is True and offer["id"] not in matched
                    and (expired is None or offer["promotion_id"] in expired)):
                emit(OFFERS, {"is_active": False}, offer)
        for promotion in promotions:
            if (promotion.get("is_active") is True and promotion["promotion_id"] not in selected
                    and (expired is None or promotion["promotion_id"] in expired)):
                emit(PROMOTIONS, {"is_active": False}, promotion)
    elif empty_verified:
        for table, rows in ((OFFERS, offers), (PROMOTIONS, promotions)):
            for row in rows:
                if row.get("is_active") is True:
                    emit(table, {"is_active": False}, row)
