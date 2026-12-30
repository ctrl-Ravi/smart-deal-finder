from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from rapidfuzz import fuzz
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.db.models import Deal, User, Wishlist
from app.services.normalizer import (
    extract_accessory_tokens,
    extract_brand,
    extract_model_tokens,
    extract_series_tokens,
    extract_tier_tokens,
    normalize_text,
    unique_tokens,
)


@dataclass(frozen=True)
class MatchEvaluation:
    wishlist_id: int | None
    user_id: int
    matched: bool
    score: Decimal
    match_reason: str
    reject_reason: str | None = None


def retrieve_candidate_wishlists(db: Session, deal: Deal) -> list[Wishlist]:
    """
    SQL candidate retrieval (never hard-filters by category so missing/misclassified
    categories never silently drop valid deals).
    """
    stmt = (
        select(Wishlist)
        .join(User, Wishlist.user_id == User.id)
        .where(
            Wishlist.is_active.is_(True),
            User.is_active.is_(True),
            User.notifications_paused.is_(False),
        )
    )

    if deal.price is not None:
        stmt = stmt.where(
            or_(Wishlist.max_price.is_(None), Wishlist.max_price >= deal.price),
            or_(Wishlist.min_price.is_(None), Wishlist.min_price <= deal.price),
        )
    else:
        # Don't spam unpriced deals to wishlists that demand a max price cap
        stmt = stmt.where(Wishlist.max_price.is_(None))

    if deal.brand:
        stmt = stmt.where(or_(Wishlist.brand.is_(None), Wishlist.brand == deal.brand))

    return list(db.execute(stmt).scalars().all())


def evaluate_wishlist_match(wishlist: Wishlist, deal: Deal) -> MatchEvaluation:
    """
    Hybrid evaluation:
      1. Hard validation gates (override any similarity score)
      2. Weighted RapidFuzz + token + brand + model + category + attribute score
    """
    def _reject(reason: str, score: float = 0.0) -> MatchEvaluation:
        return MatchEvaluation(
            wishlist_id=wishlist.id,
            user_id=wishlist.user_id,
            matched=False,
            score=Decimal(f"{score:.2f}"),
            match_reason="",
            reject_reason=reason,
        )

    # Gate 1: expired deals
    if deal.is_expired:
        return _reject("deal_expired")

    # Gate 2: price bounds
    if wishlist.max_price is not None:
        if deal.price is None:
            return _reject("deal_price_missing")
        if deal.price > wishlist.max_price:
            return _reject(f"price_above_max:{deal.price}>{wishlist.max_price}")

    if wishlist.min_price is not None:
        if deal.price is None or deal.price < wishlist.min_price:
            return _reject(f"price_below_min:{deal.price}<{wishlist.min_price}")

    # Gate 3: minimum discount %
    if wishlist.min_discount_percent is not None:
        if deal.discount_percent is None:
            return _reject("discount_missing")
        if deal.discount_percent < wishlist.min_discount_percent:
            return _reject(f"discount_below_min:{deal.discount_percent}<{wishlist.min_discount_percent}")

    # Gate 4: preferred platforms
    preferred = [p.lower() for p in (wishlist.preferred_platforms or []) if p]
    if preferred:
        if not deal.merchant_platform or deal.merchant_platform.lower() not in preferred:
            return _reject(f"platform_mismatch:{deal.merchant_platform}_not_in_{preferred}")

    deal_norm = deal.normalized_title or normalize_text(deal.product_name)
    wish_norm = wishlist.normalized_name or normalize_text(wishlist.product_name)
    deal_tokens = set(unique_tokens(deal_norm, remove_stopwords=True))
    wish_tokens = set(wishlist.required_tokens or unique_tokens(wish_norm, remove_stopwords=True))

    # Gate 5: brand check
    wish_brand = (wishlist.brand or extract_brand(wish_norm) or "").lower() or None
    deal_brand = (deal.brand or extract_brand(deal_norm) or "").lower() or None
    if wish_brand and deal_brand and wish_brand != deal_brand:
        return _reject(f"brand_mismatch:{deal_brand}!={wish_brand}")

    # Gate 6: user exclude tokens
    excludes = {normalize_text(t) for t in (wishlist.exclude_tokens or []) if t.strip()}
    raw_deal_tokens = set(unique_tokens(deal_norm, remove_stopwords=False))
    hit_excludes = sorted(t for t in excludes if t in raw_deal_tokens or (len(t.split()) > 1 and t in deal_norm))
    if hit_excludes:
        return _reject(f"excluded_token:{hit_excludes}")

    # Gate 7: accessory guardrail (block covers/cases/glass unless user wants accessories)
    wish_accessories = extract_accessory_tokens(wish_norm)
    deal_accessories = extract_accessory_tokens(deal_norm)
    if not wishlist.allow_accessories and not wish_accessories and deal_accessories:
        return _reject(f"accessory_blocked:{sorted(deal_accessories)}")

    # Gate 8: tier / variant conflict guardrail (e.g. iPhone 16 vs iPhone 16 Pro, 990 EVO vs 990 PRO)
    wish_tiers = extract_tier_tokens(wish_norm)
    deal_tiers = extract_tier_tokens(deal_norm)
    unexpected_tiers = sorted(deal_tiers - wish_tiers)
    missing_tiers = sorted(wish_tiers - deal_tiers)
    if unexpected_tiers:
        return _reject(f"variant_conflict_extra:{unexpected_tiers}")
    if missing_tiers:
        return _reject(f"variant_conflict_missing:{missing_tiers}")

    # Series guardrail: enforce when the wishlist explicitly names a line/series (e.g. "990 EVO")
    wish_series = extract_series_tokens(wish_norm)
    deal_series = extract_series_tokens(deal_norm)
    if wish_series:
        missing_series = sorted(wish_series - deal_series)
        if missing_series:
            return _reject(f"series_conflict_missing:{missing_series}")
        extra_series = sorted(deal_series - wish_series)
        if extra_series:
            return _reject(f"series_conflict_extra:{extra_series}")

    # Gate 9: exact model/capacity digit tokens (e.g. '16' vs '16e', '1tb' vs '512gb', '990' vs '980')
    wish_models = extract_model_tokens(wish_norm)
    missing_models = sorted(wish_models - deal_tokens)
    if missing_models:
        return _reject(f"model_token_missing:{missing_models}")

    # Gate 10: structured attributes (storage, ram, color, switch_type)
    wish_attrs: dict[str, Any] = wishlist.attributes or {}
    deal_attrs: dict[str, Any] = deal.attributes or {}
    attr_matched = 0
    attr_total = len(wish_attrs)
    attr_notes: list[str] = []
    for key, expected in wish_attrs.items():
        if not expected:
            attr_total -= 1
            continue
        exp_val = str(expected).lower().strip()
        actual = deal_attrs.get(key)
        if actual is None:
            if wishlist.strict_attributes:
                return _reject(f"attribute_missing:{key}={exp_val}")
            attr_notes.append(f"{key}:unspecified")
        elif str(actual).lower().strip() != exp_val:
            return _reject(f"attribute_mismatch:{key}:{actual}!={exp_val}")
        else:
            attr_matched += 1
            attr_notes.append(f"{key}={exp_val}")

    # Required non-model token coverage (prevent unrelated high fuzzy scores)
    non_model_wish = wish_tokens - wish_models
    if non_model_wish:
        covered = len(non_model_wish & deal_tokens)
        token_recall = covered / len(non_model_wish)
    else:
        token_recall = 1.0 if wish_models else 0.0

    # Blend RapidFuzz scores (avoid relying on token_set_ratio alone)
    token_set = fuzz.token_set_ratio(wish_norm, deal_norm)
    token_sort = fuzz.token_sort_ratio(wish_norm, deal_norm)
    product_sim = (0.55 * token_set) + (0.45 * token_sort)

    # Require reasonable keyword recall OR strong blended similarity
    threshold = float(wishlist.fuzzy_threshold or 78)
    if token_recall < 0.60 and product_sim < threshold:
        return _reject(
            f"low_similarity:sim={product_sim:.1f}<{threshold:.0f},recall={token_recall:.2f}",
            score=product_sim * 0.35,
        )
    if token_recall < 0.50:
        return _reject(
            f"low_token_recall:{token_recall:.2f}",
            score=product_sim * 0.35,
        )

    # Weighted score (0-100):
    # Product similarity 35%, Brand 15%, Model/variant 25%, Category 10%, Attributes 15%
    product_component = 35.0 * (max(product_sim / 100.0, token_recall) if token_recall >= 0.99 else product_sim / 100.0)

    if wish_brand:
        brand_component = 15.0 if deal_brand == wish_brand else 7.5
    else:
        brand_component = 12.0 if deal_brand else 10.0

    if wish_models or wish_tiers:
        model_component = 25.0  # passed exact model & tier gates
    else:
        model_component = 25.0 * token_recall

    if wishlist.category and deal.category:
        category_component = 10.0 if wishlist.category.lower() == deal.category.lower() else 3.0
    else:
        category_component = 6.0  # soft neutral when unspecified

    if attr_total > 0:
        attr_component = 15.0 * (attr_matched / attr_total) + (
            4.5 * ((attr_total - attr_matched) / attr_total) if not wishlist.strict_attributes else 0.0
        )
        attr_component = min(15.0, attr_component)
    else:
        attr_component = 15.0

    total_score = min(100.0, product_component + brand_component + model_component + category_component + attr_component)

    # Gate 11: final confidence threshold when tokens didn't match 100%
    if token_recall < 1.0 and total_score < threshold:
        return _reject(f"weighted_score_low:{total_score:.1f}<{threshold:.0f}", score=total_score)

    reasons: list[str] = [
        f"tokens={sorted(wish_tokens & deal_tokens)}",
        f"sim={product_sim:.0f}",
        f"score={total_score:.1f}",
    ]
    if deal.price is not None and wishlist.max_price is not None:
        reasons.append(f"price={deal.price}<={wishlist.max_price}")
    if deal.discount_percent is not None and wishlist.min_discount_percent is not None:
        reasons.append(f"discount={deal.discount_percent}%>={wishlist.min_discount_percent}%")
    if deal.is_price_drop:
        reasons.append("price_drop")
    if attr_notes:
        reasons.append(f"attrs=[{','.join(attr_notes)}]")

    return MatchEvaluation(
        wishlist_id=wishlist.id,
        user_id=wishlist.user_id,
        matched=True,
        score=Decimal(f"{total_score:.2f}"),
        match_reason="; ".join(reasons),
        reject_reason=None,
    )


def match_deal_against_wishlists(db: Session, deal: Deal) -> list[MatchEvaluation]:
    """
    Returns at most ONE MatchEvaluation per user:
      1. Highest-scoring matching wishlist, OR
      2. For active non-paused users subscribed to receive_all_deals (unique non-expired deals).
    """
    candidates = retrieve_candidate_wishlists(db, deal)
    best_per_user: dict[int, MatchEvaluation] = {}

    for wishlist in candidates:
        ev = evaluate_wishlist_match(wishlist, deal)
        if not ev.matched:
            continue
        existing = best_per_user.get(ev.user_id)
        if existing is None or ev.score > existing.score:
            best_per_user[ev.user_id] = ev

    # Include users opted into "All Unique Deals" — strict quality gate:
    # ONLY real shopping deals (must have a non-social URL + price/discount/recognized store), never random chat spam!
    from app.services.forwarder import _NON_DEAL_DOMAINS

    raw_url_low = (deal.raw_url or "").lower()
    is_real_deal = bool(
        deal.raw_url
        and not any(dom in raw_url_low for dom in _NON_DEAL_DOMAINS)
        and (
            deal.merchant_platform is not None
            or deal.price is not None
            or deal.discount_percent is not None
        )
    )
    if not deal.is_expired and not deal.is_duplicate and is_real_deal:
        all_deal_users = db.execute(
            select(User).where(
                User.is_active.is_(True),
                User.notifications_paused.is_(False),
                User.receive_all_deals.is_(True),
            )
        ).scalars().all()
        for user in all_deal_users:
            if user.id in best_per_user:
                continue
            allowed_plats = [str(p).lower().strip() for p in (user.all_deals_platforms or []) if str(p).strip()]
            if allowed_plats:
                deal_plat = (deal.merchant_platform or "").lower().strip()
                if deal_plat not in allowed_plats:
                    continue
            best_per_user[user.id] = MatchEvaluation(
                wishlist_id=None,
                user_id=user.id,
                matched=True,
                score=Decimal("100.00"),
                match_reason="all_unique_deals_mode",
                reject_reason=None,
            )

    results = list(best_per_user.values())
    results.sort(key=lambda r: r.score, reverse=True)
    return results
