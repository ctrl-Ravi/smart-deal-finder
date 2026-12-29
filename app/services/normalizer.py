from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# Filler words stripped when building core match/dedup tokens
STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "the", "and", "or", "for", "with", "from", "to", "in", "on", "at",
        "of", "by", "as", "is", "are", "be", "it", "this", "that", "your", "only",
        "just", "now", "buy", "link", "url", "deal", "deals", "loot", "offer", "offers",
        "hot", "mega", "super", "best", "price", "mrp", "rs", "inr", "off", "discount",
        "flat", "upto", "up", "save", "hurry", "grab", "fast", "limited", "time",
        "today", "code", "coupon", "apply", "check", "here", "click", "shop", "store",
        "amazon", "flipkart", "myntra", "ajio", "croma", "nykaa", "meesho", "jiomart",
        "effective", "final", "bank", "card", "cashback", "free", "delivery", "shipping",
        "original", "list", "was", "new", "pack", "india", "indian", "sale", "live",
        "order", "get", "via", "using", "worth", "starts", "starting", "minimum",
    }
)

# Product tier / variant tokens: conflicting tiers should block false matches
# even when the user writes the base name (e.g. "iPhone 16" must NOT match "iPhone 16 Pro").
TIER_TOKENS: frozenset[str] = frozenset(
    {
        "pro", "max", "plus", "ultra", "mini", "lite", "fe", "se", "air", "neo",
        "ti", "super", "xl", "xxl", "fold", "flip", "promax", "promini",
    }
)

# Product line / series tokens: enforced when the wishlist specifies one
# (e.g. "Samsung 990 EVO" rejects "Samsung 990 PRO"), without blocking generic
# wishlists like "Samsung SSD 1TB" from matching "Samsung 990 EVO SSD 1TB".
SERIES_TOKENS: frozenset[str] = frozenset({"evo", "qvo", "edge", "prime", "turbo", "gt", "studio", "slim", "oled"})

# Accessory guardrail tokens: block ₹299 covers from matching ₹45,000 phones
ACCESSORY_TOKENS: frozenset[str] = frozenset(
    {
        "cover", "covers", "case", "cases", "backcover", "bumper", "tempered",
        "glass", "protector", "screen", "guard", "film", "pouch", "sleeve",
        "skin", "sticker", "strap", "band", "cable", "wire", "cord", "adapter",
        "adaptor", "charger", "mount", "holder", "stand", "enclosure", "dock",
        "caddy", "empty", "replacement", "earpad", "earpads", "cushion", "tips",
        "keycap", "keycaps", "carrying", "shell", "housing", "bezel", "lens",
    }
)

# Curated brand aliases -> canonical lowercase brand name
BRAND_ALIASES: dict[str, str] = {
    "samsung": "samsung",
    "apple": "apple",
    "iphone": "apple",
    "ipad": "apple",
    "macbook": "apple",
    "airpods": "apple",
    "sony": "sony",
    "logitech": "logitech",
    "western digital": "wd",
    "wd": "wd",
    "crucial": "crucial",
    "sandisk": "sandisk",
    "kingston": "kingston",
    "seagate": "seagate",
    "kioxia": "kioxia",
    "boat": "boat",
    "oneplus": "oneplus",
    "realme": "realme",
    "xiaomi": "xiaomi",
    "redmi": "redmi",
    "poco": "poco",
    "iqoo": "iqoo",
    "vivo": "vivo",
    "oppo": "oppo",
    "motorola": "motorola",
    "moto": "motorola",
    "nothing": "nothing",
    "google": "google",
    "pixel": "google",
    "hp": "hp",
    "dell": "dell",
    "lenovo": "lenovo",
    "asus": "asus",
    "acer": "acer",
    "msi": "msi",
    "lg": "lg",
    "philips": "philips",
    "royal enfield": "royal enfield",
    "nike": "nike",
    "adidas": "adidas",
    "puma": "puma",
    "reebok": "reebok",
    "jbl": "jbl",
    "bose": "bose",
    "sennheiser": "sennheiser",
    "noise": "noise",
    "fire-boltt": "fire-boltt",
    "corsair": "corsair",
    "razer": "razer",
    "keychron": "keychron",
    "hyperx": "hyperx",
    "tp-link": "tp-link",
    "d-link": "d-link",
    "anker": "anker",
    "ugreen": "ugreen",
    "portronics": "portronics",
    "ambrane": "ambrane",
    "bajaj": "bajaj",
    "prestige": "prestige",
    "casio": "casio",
    "fossil": "fossil",
    "titan": "titan",
    "fastrack": "fastrack",
}

TRACKING_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "tag", "ref", "ref_", "linkcode", "linkid", "ascsubtag", "psc", "th", "smid",
        "pf_rd_r", "pf_rd_p", "pf_rd_m", "pf_rd_s", "pf_rd_t", "pf_rd_i",
        "pd_rd_r", "pd_rd_w", "pd_rd_wg", "affid", "affextparam1", "affextparam2",
        "gclid", "fbclid", "srsltid", "otracker", "otracker1", "cid", "iid", "ppt",
        "ppn", "ssid", "qh", "marketplace", "sattr", "cmpid", "campaign", "source",
        "medium", "content", "term", "sprefix", "crid", "dib", "dib_tag", "keywords",
        "qid", "sr", "rnid", "aref", "redirect", "social_share",
    }
)

PLATFORM_DOMAINS: list[tuple[str, tuple[str, ...]]] = [
    ("amazon", ("amazon.in", "amazon.com", "amzn.to", "amzn.in", "amzn.eu", "amzn.asia", "a.co", "amazn.ltd", "link.amazon", "amzlinks.in")),
    ("flipkart", ("flipkart.com", "fkrt.it", "fktr.in", "dl.flipkart.com", "fkrt.co", "fkrt.site")),
    ("myntra", ("myntra.com", "myntr.it", "myntr.in")),
    ("ajio", ("ajio.com", "ajiio.in")),
    ("croma", ("croma.com",)),
    ("nykaa", ("nykaa.com", "nykaafashion.com")),
    ("meesho", ("meesho.com",)),
    ("tatacliq", ("tatacliq.com",)),
    ("reliance_digital", ("reliancedigital.in",)),
    ("jiomart", ("jiomart.com",)),
    ("ekaro", ("ekaro.in",)),
]

SHORTENER_DOMAINS: frozenset[str] = frozenset(
    {
        "amzn.to", "amzn.in", "amzn.eu", "amzn.asia", "a.co", "amazn.ltd", "link.amazon", "amzlinks.in",
        "fkrt.it", "fktr.in", "fkrt.co", "fkrt.site",
        "myntr.it", "myntr.in", "ajiio.in",
        "pwap.in", "extp.in", "bitli.in", "bitiy.in", "clnk.in", "wishlink.com", "l.wl.co",
        "ddime.in", "desidime.com",
        "bit.ly", "tinyurl.com", "t.co", "t.ly", "ekaro.in", "cutt.ly", "rb.gy", "is.gd",
    }
)

DIRECT_MERCHANT_DOMAINS: frozenset[str] = frozenset(
    {
        "amazon.in", "amazon.com", "flipkart.com", "myntra.com", "ajio.com",
        "croma.com", "nykaa.com", "nykaafashion.com", "meesho.com",
        "tatacliq.com", "reliancedigital.in", "jiomart.com",
    }
)

COLOR_WORDS: dict[str, str] = {
    "black": "black",
    "white": "white",
    "blue": "blue",
    "green": "green",
    "red": "red",
    "silver": "silver",
    "gold": "gold",
    "grey": "grey",
    "gray": "grey",
    "titanium": "titanium",
    "purple": "purple",
    "pink": "pink",
    "yellow": "yellow",
    "orange": "orange",
    "midnight": "midnight",
    "starlight": "starlight",
    "graphite": "graphite",
    "teal": "teal",
    "ultramarine": "ultramarine",
    "desert": "desert",
}

_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
_UNIT_SPACE_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(tb|gb|mb|kg|gm|g|ml|l|w|wh|mah|hz|ghz|mm|cm|inch|inches)\b", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s\-+./]")
_WS_RE = re.compile(r"\s+")
_ASIN_RE = re.compile(r"/(?:dp|gp/product|gp/aw/d|exec/obidos/asin)/([A-Z0-9]{10})(?:[/?]|$)", re.IGNORECASE)
_FLIPKART_ITM_RE = re.compile(r"/p/(itm[a-z0-9]+)", re.IGNORECASE)
_STORAGE_RE = re.compile(r"\b(\d+(?:\.\d+)?)(tb|gb)\b", re.IGNORECASE)
_RAM_STORAGE_RE = re.compile(r"\b(\d{1,2})\s*(?:gb)?\s*/\s*(\d{2,4})\s*(gb|tb)\b", re.IGNORECASE)
_RAM_LABELED_RE = re.compile(r"\b(\d{1,2})gb\s*ram\b", re.IGNORECASE)
_SWITCH_RE = re.compile(r"\b(red|blue|brown|yellow|green|black|silent|linear|tactile|clicky)\s+switch(?:es)?\b", re.IGNORECASE)
_PRO_MAX_RE = re.compile(r"\bpro\s+max\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def normalize_text(text: str) -> str:
    """Lowercase, normalize units ('1 TB' -> '1tb'), and strip decorative symbols/emojis."""
    if not text:
        return ""
    value = text.lower()
    value = _URL_RE.sub(" ", value)
    value = _UNIT_SPACE_RE.sub(lambda m: f"{m.group(1)}{m.group(2).lower()}", value)
    # Normalize "iPhone 16 Pro Max" -> preserve words cleanly
    value = value.replace("'", "").replace("’", "").replace("&", " and ")
    value = _NON_ALNUM_RE.sub(" ", value)
    value = value.replace("/", " ").replace("+", " plus ")
    value = _WS_RE.sub(" ", value).strip()
    return value


def tokenize(text: str, *, remove_stopwords: bool = True) -> list[str]:
    norm = normalize_text(text)
    tokens = _TOKEN_RE.findall(norm)
    if remove_stopwords:
        return [t for t in tokens if t not in STOPWORDS and (len(t) > 1 or t.isdigit())]
    return tokens


def unique_tokens(text: str, *, remove_stopwords: bool = True) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for tok in tokenize(text, remove_stopwords=remove_stopwords):
        if tok not in seen:
            seen.add(tok)
            result.append(tok)
    return result


def extract_brand(text: str) -> str | None:
    lower = normalize_text(text)
    padded = f" {lower} "
    # Check multi-word brands first
    for alias in sorted(BRAND_ALIASES, key=len, reverse=True):
        if f" {alias} " in padded:
            return BRAND_ALIASES[alias]
    return None


def extract_attributes(text: str) -> dict[str, str]:
    """Extract structured shopping attributes from product text."""
    norm = normalize_text(text)
    attrs: dict[str, str] = {}

    # Check combo like "8/128GB"
    combo = _RAM_STORAGE_RE.search(text)
    if combo:
        attrs["ram"] = f"{combo.group(1)}gb"
        attrs["storage"] = f"{combo.group(2)}{combo.group(3).lower()}"
    else:
        ram_m = _RAM_LABELED_RE.search(norm)
        if ram_m:
            attrs["ram"] = f"{ram_m.group(1)}gb"

    if "storage" not in attrs:
        # Prefer larger unit (TB over GB) when both appear (e.g. RAM 8GB + SSD 1TB)
        matches = [(float(m.group(1)), m.group(2).lower(), f"{m.group(1)}{m.group(2).lower()}") for m in _STORAGE_RE.finditer(norm)]
        if matches:
            ram_val = attrs.get("ram")
            candidates = [c for c in matches if c[2] != ram_val] or matches
            candidates.sort(key=lambda c: c[0] * (1024 if c[1] == "tb" else 1), reverse=True)
            attrs["storage"] = candidates[0][2]

    tokens = set(_TOKEN_RE.findall(norm))
    for word, canonical in COLOR_WORDS.items():
        if word in tokens and "color" not in attrs:
            # Avoid misclassifying "red switch" as color "red"
            if word in {"red", "blue", "brown", "yellow", "green", "black"} and _SWITCH_RE.search(norm):
                continue
            attrs["color"] = canonical
            break

    sw = _SWITCH_RE.search(norm)
    if sw:
        attrs["switch_type"] = sw.group(1).lower()

    return attrs


def extract_tier_tokens(text: str) -> set[str]:
    norm = normalize_text(text)
    tokens = set(_TOKEN_RE.findall(norm))
    found = {t for t in tokens if t in TIER_TOKENS}
    if _PRO_MAX_RE.search(norm):
        found.add("pro")
        found.add("max")
    return found


def extract_series_tokens(text: str) -> set[str]:
    norm = normalize_text(text)
    tokens = set(_TOKEN_RE.findall(norm))
    return {t for t in tokens if t in SERIES_TOKENS}


def extract_model_tokens(text: str) -> set[str]:
    """Tokens containing digits (e.g. '16', '16e', '990', 'g304', 'xm5', '1tb')."""
    tokens = tokenize(text, remove_stopwords=True)
    return {t for t in tokens if any(ch.isdigit() for ch in t)}


def extract_accessory_tokens(text: str) -> set[str]:
    tokens = set(tokenize(text, remove_stopwords=False))
    return {t for t in tokens if t in ACCESSORY_TOKENS}


def infer_category(text: str) -> str | None:
    """Soft category hint (never used as a hard filter)."""
    tokens = set(tokenize(text, remove_stopwords=True))
    if tokens & {"ssd", "nvme", "hdd", "ram", "gpu", "cpu", "motherboard", "monitor", "keyboard", "mouse", "laptop", "router"}:
        return "computers"
    if tokens & {"iphone", "phone", "smartphone", "mobile", "tablet", "ipad", "pixel", "oneplus", "redmi", "realme", "iqoo"}:
        return "mobiles"
    if tokens & {"headphones", "headset", "earbuds", "tws", "speaker", "soundbar", "xm5", "airpods"}:
        return "audio"
    if tokens & {"helmet", "enfield", "bike", "motorcycle", "riding", "glove", "gloves"}:
        return "automotive"
    if tokens & {"shoe", "shoes", "sneaker", "sneakers", "shirt", "tshirt", "jeans", "jacket", "kurta"}:
        return "fashion"
    if tokens & {"watch", "smartwatch", "gshock"}:
        return "watches"
    return None


def detect_platform(url: str | None, fallback_text: str = "") -> str | None:
    if url:
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        for platform, domains in PLATFORM_DOMAINS:
            if any(host == d or host.endswith("." + d) for d in domains):
                return platform

    lower = fallback_text.lower()
    for name in ("amazon", "flipkart", "myntra", "ajio", "croma", "nykaa", "meesho", "jiomart"):
        if re.search(rf"\b{name}\b", lower):
            return name
    return None


def is_shortener_url(url: str | None) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if not host:
        return False
    if any(host == d or host.endswith(f".{d}") for d in SHORTENER_DOMAINS):
        return True
    # Also resolve ANY unknown redirect/shortener domain that is not already a direct store page
    if host in DIRECT_MERCHANT_DOMAINS:
        return False
    return True


def extract_external_product_id(url: str | None, platform: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    if platform == "amazon":
        m = _ASIN_RE.search(parsed.path)
        if m:
            return m.group(1).upper()
    elif platform == "flipkart":
        params = dict(parse_qsl(parsed.query, keep_blank_values=False))
        pid = params.get("pid")
        if pid:
            return pid.upper()
        m = _FLIPKART_ITM_RE.search(parsed.path)
        if m:
            return m.group(1).upper()
    return None


def canonicalize_url(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url.strip())
    if not parsed.scheme or not parsed.netloc:
        return None
    host = parsed.netloc.lower().removeprefix("www.")
    # Keep non-tracking params sorted
    kept = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
    ]
    kept.sort()
    path = parsed.path.rstrip("/") or "/"
    # For Amazon, collapse SEO slug before /dp/ASIN to /dp/ASIN
    if "amazon." in host:
        m = _ASIN_RE.search(path)
        if m:
            path = f"/dp/{m.group(1).upper()}"
            kept = []
    return urlunparse(("https", host, path, "", urlencode(kept), ""))


def compute_raw_hash(raw_text: str) -> str:
    """Hash normalized message text (ignoring URLs, emojis, whitespace) to catch duplicate forwards."""
    norm = normalize_text(raw_text)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def build_dedup_key(
    *,
    platform: str | None,
    external_product_id: str | None,
    canonical_url: str | None,
    brand: str | None,
    normalized_title: str,
) -> str:
    """Deterministic cross-channel key for semantic + price-aware deduplication."""
    if platform and external_product_id:
        return f"{platform}:{external_product_id}"

    if canonical_url and not is_shortener_url(canonical_url):
        digest = hashlib.sha1(canonical_url.encode("utf-8")).hexdigest()[:16]
        return f"url:{digest}"

    core_tokens = sorted(set(tokenize(normalized_title, remove_stopwords=True)))[:8]
    fingerprint_src = f"{brand or 'any'}:{' '.join(core_tokens)}"
    digest = hashlib.sha1(fingerprint_src.encode("utf-8")).hexdigest()[:16]
    return f"title:{brand or 'any'}:{digest}"


def build_model_key(normalized_title: str) -> str | None:
    """Compact identifier of model/variant tokens for debug visibility."""
    models = sorted(extract_model_tokens(normalized_title))
    tiers = sorted(extract_tier_tokens(normalized_title))
    parts = models + tiers
    return " ".join(parts[:6]) if parts else None


def extract_urls(text: str) -> list[str]:
    cleaned: list[str] = []
    for match in _URL_RE.findall(text or ""):
        url = match.rstrip(".,;:!?)]}")
        if url not in cleaned:
            cleaned.append(url)
    return cleaned


def to_dict_safe(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}
