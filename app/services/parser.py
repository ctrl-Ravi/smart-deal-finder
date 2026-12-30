from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from app.services.normalizer import (
    build_dedup_key,
    build_model_key,
    canonicalize_url,
    compute_raw_hash,
    detect_platform,
    extract_attributes,
    extract_brand,
    extract_external_product_id,
    extract_urls,
    infer_category,
    normalize_text,
)

# Match Indian rupee prices like "₹4,299", "Rs. 1,29,999/-", "INR 4299"
_CURRENCY_PRICE_RE = re.compile(
    r"(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d{1,2})?)(?:\s*/-)?",
    re.IGNORECASE,
)
_BARE_PRICE_LABEL_RE = re.compile(
    r"(?:deal\s*price|effective\s*price|offer\s*price|loot\s*price|final\s*price|starts?\s*@?|under|below|price|@)\s*[:\-]?\s*(?:₹|rs\.?|inr)?\s*([\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_DISCOUNT_PCT_RE = re.compile(
    r"\b(\d{1,2}(?:\.\d{1,2})?)\s*%\s*(?:off|discount|cashback)\b",
    re.IGNORECASE,
)

_STRONG_DEAL_PRICE_HINTS = (
    "effective price",
    "deal price",
    "offer price",
    "loot price",
    "final price",
    "at just",
    "just @",
    "now @",
    "buy @",
    "starts @",
    "starting @",
    "starting at",
    "@ ₹",
    "@ rs",
    "@ ",
)
_MRP_HINTS = ("mrp", "original price", "list price", "regular price", "actual price", "was ")
_IGNORE_PRICE_HINTS = (
    "coupon", "cashback", "instant discount", "bank off", "save ", "flat ",
    "/mo", "per month", "emi", "off on ", "off with ", "extra off", "voucher",
)
_EXPIRED_RE = re.compile(
    r"\b(?:expired|out\s*of\s*stock|oos|sold\s*out|deal\s*over|price\s*increased|now\s*over)\b",
    re.IGNORECASE,
)
_HEADER_NOISE_RE = re.compile(
    r"^(?:[\W_]+|(?:hot|mega|loot|deal|offer|alert|flash|steal|grab|buy|urgent)\b[\s:!|\-–—]*)+",
    re.IGNORECASE,
)
_LINK_ONLY_LINE_RE = re.compile(
    r"^(?:(?:amazon|flipkart|myntra|ajio|croma|deal|buy|shop|order|grab|check)?\s*(?:link|url|here)?\s*[:\-]?\s*)?https?://\S+\s*$",
    re.IGNORECASE,
)
_PRICE_LINE_RE = re.compile(
    r"^(?:mrp|original\s*price|list\s*price|deal\s*price|effective\s*price|offer\s*price|loot\s*price|final\s*price|price|coupon|discount|save|flat|bank\s*offer)\b",
    re.IGNORECASE,
)


@dataclass
class ParsedDeal:
    raw_text: str
    raw_hash: str
    product_name: str
    normalized_title: str
    brand: str | None
    model_key: str | None
    category: str | None
    attributes: dict[str, Any] = field(default_factory=dict)
    price: Decimal | None = None
    original_price: Decimal | None = None
    discount_percent: Decimal | None = None
    currency: str = "INR"
    merchant_platform: str | None = None
    raw_url: str | None = None
    canonical_url: str | None = None
    external_product_id: str | None = None
    dedup_key: str = ""
    is_expired: bool = False
    parse_status: str = "ok"
    parse_confidence: Decimal = Decimal("1.00")


def _to_decimal(num_str: str) -> Decimal | None:
    cleaned = num_str.replace(",", "").strip()
    if not cleaned:
        return None
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return None
    if val <= 0 or val > Decimal("99999999"):
        return None
    return val.quantize(Decimal("0.01"))


def _extract_prices(text: str) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Return (deal_price, original_price, discount_percent) using line-level priority ranking."""
    deal_candidates: list[tuple[int, Decimal]] = []  # (priority_score, amount)
    mrp_candidates: list[Decimal] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()

        is_mrp_line = any(h in low for h in _MRP_HINTS)
        has_strong_deal = any(h in low for h in _STRONG_DEAL_PRICE_HINTS)
        has_ignore = any(h in low for h in _IGNORE_PRICE_HINTS)

        # Skip pure coupon/EMI/cashback discount lines (unless it explicitly gives effective price too)
        if has_ignore and not has_strong_deal:
            continue

        # Capture labeled amounts even when symbol omitted ("Deal Price: 4299")
        labeled_matches = list(_BARE_PRICE_LABEL_RE.finditer(line))
        curr_matches = list(_CURRENCY_PRICE_RE.finditer(line))

        if is_mrp_line and not has_strong_deal:
            for m in curr_matches or labeled_matches:
                val = _to_decimal(m.group(1))
                if val is not None:
                    mrp_candidates.append(val)
            continue

        # Inline mixed line e.g. "Samsung SSD ₹4,299 (MRP ₹8,999)"
        if curr_matches:
            for m in curr_matches:
                val = _to_decimal(m.group(1))
                if val is None:
                    continue
                prefix = low[max(0, m.start() - 18) : m.start()]
                suffix = low[m.end() : m.end() + 14]
                if any(h in prefix for h in _MRP_HINTS):
                    mrp_candidates.append(val)
                elif any(h in suffix for h in ("off", "cashback", "coupon", "/mo", "emi")):
                    continue
                elif any(h in prefix for h in _IGNORE_PRICE_HINTS) and not any(
                    h in prefix for h in _STRONG_DEAL_PRICE_HINTS
                ):
                    continue
                else:
                    priority = 100 if has_strong_deal else (80 if "price" in low else 60)
                    deal_candidates.append((priority, val))
        elif labeled_matches:
            for m in labeled_matches:
                val = _to_decimal(m.group(1))
                if val is not None:
                    priority = 95 if has_strong_deal else 75
                    deal_candidates.append((priority, val))

    price: Decimal | None = None
    original_price: Decimal | None = max(mrp_candidates) if mrp_candidates else None

    if deal_candidates:
        # Highest priority first; on tie pick lowest plausible final price
        deal_candidates.sort(key=lambda item: (-item[0], item[1]))
        price = deal_candidates[0][1]

    # Guard against MRP accidentally captured as price when a second lower price exists
    if price is not None and original_price is not None and original_price < price:
        original_price = None

    discount_percent: Decimal | None = None
    if price is not None and original_price is not None and original_price > price:
        pct = ((original_price - price) / original_price) * Decimal("100")
        discount_percent = pct.quantize(Decimal("0.01"))
    else:
        pct_match = _DISCOUNT_PCT_RE.search(text)
        if pct_match:
            try:
                pct_val = Decimal(pct_match.group(1))
                if Decimal("0") < pct_val < Decimal("100"):
                    discount_percent = pct_val.quantize(Decimal("0.01"))
            except InvalidOperation:
                pass

    return price, original_price, discount_percent


def _extract_product_name(text: str) -> str:
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _LINK_ONLY_LINE_RE.match(line):
            continue
        if _PRICE_LINE_RE.match(line):
            continue
        # Remove inline URLs and trailing price annotations from header line
        cleaned = re.sub(r"https?://\S+", "", line).strip()
        cleaned = re.sub(r"\s*[|\-–—:]\s*(?:₹|rs\.?|inr|@).*$", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = re.sub(r"\s*(?:@|at\s+just|at)\s*(?:₹|rs\.?|inr)\s*[\d,]+.*$", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = re.sub(r"\s*(?:@|at\s+just)\s*[\d,]+.*$", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = _HEADER_NOISE_RE.sub("", cleaned).strip(" -–—:|*•")
        if len(cleaned) >= 3:
            return cleaned[:295]

    # Fallback: strip URLs from whole text
    fallback = re.sub(r"https?://\S+", " ", text)
    fallback = re.sub(r"\s+", " ", fallback).strip(" -–—:|*•")
    return (fallback[:295] or "Unknown Product")


def parse_deal_message(
    raw_text: str,
    *,
    override_product_name: str | None = None,
    override_price: Decimal | None = None,
    override_original_price: Decimal | None = None,
    override_discount_percent: Decimal | None = None,
    override_brand: str | None = None,
    override_category: str | None = None,
    override_platform: str | None = None,
    override_url: str | None = None,
    default_platform: str | None = None,
) -> ParsedDeal:
    """Parse raw Telegram deal text into a normalized, dedup-ready structure."""
    urls = extract_urls(raw_text)
    raw_url = override_url or (urls[0] if urls else None)
    canonical_url = canonicalize_url(raw_url)
    merchant_platform = (
        override_platform.lower()
        if override_platform
        else (detect_platform(raw_url, raw_text) or (default_platform.lower() if default_platform else None))
    )
    external_id = extract_external_product_id(canonical_url or raw_url, merchant_platform)

    parsed_price, parsed_orig, parsed_disc = _extract_prices(raw_text)
    price = override_price.quantize(Decimal("0.01")) if override_price is not None else parsed_price
    original_price = (
        override_original_price.quantize(Decimal("0.01"))
        if override_original_price is not None
        else parsed_orig
    )
    discount_percent = (
        override_discount_percent.quantize(Decimal("0.01"))
        if override_discount_percent is not None
        else parsed_disc
    )
    if discount_percent is None and price is not None and original_price is not None and original_price > price:
        discount_percent = (((original_price - price) / original_price) * Decimal("100")).quantize(Decimal("0.01"))

    product_name = (override_product_name or _extract_product_name(raw_text)).strip()
    normalized_title = normalize_text(product_name)
    brand = override_brand.lower() if override_brand else extract_brand(product_name) or extract_brand(raw_text)
    category = override_category.lower() if override_category else infer_category(product_name)
    attributes = extract_attributes(product_name)
    # Enrich missing attributes from full message text without overwriting title attributes
    for key, val in extract_attributes(raw_text).items():
        attributes.setdefault(key, val)

    model_key = build_model_key(normalized_title)
    raw_hash = compute_raw_hash(raw_text)
    dedup_key = build_dedup_key(
        platform=merchant_platform,
        external_product_id=external_id,
        canonical_url=canonical_url,
        brand=brand,
        normalized_title=normalized_title,
    )

    is_expired = bool(_EXPIRED_RE.search(raw_text))

    confidence = Decimal("0.40")
    if product_name and product_name != "Unknown Product":
        confidence += Decimal("0.20")
    if price is not None:
        confidence += Decimal("0.25")
    if raw_url is not None:
        confidence += Decimal("0.10")
    if external_id is not None:
        confidence += Decimal("0.05")
    confidence = min(confidence, Decimal("1.00"))

    if is_expired:
        parse_status = "expired"
    elif price is None:
        parse_status = "no_price"
    elif raw_url is None:
        parse_status = "partial"
    else:
        parse_status = "ok"

    return ParsedDeal(
        raw_text=raw_text,
        raw_hash=raw_hash,
        product_name=product_name,
        normalized_title=normalized_title,
        brand=brand,
        model_key=model_key,
        category=category,
        attributes=attributes,
        price=price,
        original_price=original_price,
        discount_percent=discount_percent,
        currency="INR",
        merchant_platform=merchant_platform,
        raw_url=raw_url,
        canonical_url=canonical_url,
        external_product_id=external_id,
        dedup_key=dedup_key,
        is_expired=is_expired,
        parse_status=parse_status,
        parse_confidence=confidence,
    )
