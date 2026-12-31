from __future__ import annotations

from decimal import Decimal

from sqlalchemy.orm import Session

from app.db.models import Deal
from app.services.matcher import match_deal_against_wishlists
from app.services.parser import parse_deal_message
from app.services.telegram import (
    clear_bot_state,
    extract_natural_wishlist,
    get_or_create_telegram_user,
    handle_wishlist_bot_message,
    handle_wishlist_callback,
)


def test_extract_natural_wishlist_parses_price_hint():
    prod, price = extract_natural_wishlist("iPhone 16 under 45000")
    assert prod == "iPhone 16"
    assert price == Decimal("45000")

    prod2, price2 = extract_natural_wishlist("Samsung SSD 1TB below ₹5,000")
    assert prod2 == "Samsung SSD 1TB"
    assert price2 == Decimal("5000")

    prod3, price3 = extract_natural_wishlist("coffee")
    assert prod3 == "coffee"
    assert price3 is None


def test_free_text_prompts_confirm_and_yes_adds_wishlist(db_session: Session):
    clear_bot_state()
    prompt = handle_wishlist_bot_message(
        db_session,
        telegram_user_id="3001",
        username="ravi",
        display_name="Ravi",
        text="Samsung SSD 1TB under 5000",
    )
    assert "Do you want to add" in prompt.text
    assert "Samsung SSD 1TB" in prompt.text
    assert "5,000" in prompt.text
    yes_data = prompt.reply_markup["inline_keyboard"][0][0]["callback_data"]
    assert yes_data.startswith("cf:yes:")

    added = handle_wishlist_callback(
        db_session,
        telegram_user_id="3001",
        username="ravi",
        display_name="Ravi",
        data=yes_data,
    )
    assert "Wishlist Added Successfully" in added.text


def test_free_text_set_max_price_flow(db_session: Session):
    clear_bot_state()
    prompt = handle_wishlist_bot_message(
        db_session,
        telegram_user_id="3002",
        username="priya",
        display_name="Priya",
        text="Sony XM5",
    )
    price_btn = prompt.reply_markup["inline_keyboard"][0][1]["callback_data"]
    ask_price = handle_wishlist_callback(
        db_session,
        telegram_user_id="3002",
        username="priya",
        display_name="Priya",
        data=price_btn,
    )
    assert "Enter maximum price" in ask_price.text

    saved = handle_wishlist_bot_message(
        db_session,
        telegram_user_id="3002",
        username="priya",
        display_name="Priya",
        text="₹22,000",
    )
    assert "Wishlist Added Successfully" in saved.text
    assert "22,000" in saved.text


def test_all_unique_deals_mode_matches_unique_but_skips_dupes_and_expired(db_session: Session):
    clear_bot_state()
    user = get_or_create_telegram_user(db_session, telegram_user_id="4001", username="allbuyer")
    assert user.receive_all_deals is False

    # Toggle ON via inline menu callback
    toggled = handle_wishlist_callback(
        db_session,
        telegram_user_id="4001",
        username="allbuyer",
        display_name="All",
        data="menu:toggle_all",
    )
    assert "ON" in toggled.text
    db_session.refresh(user)
    assert user.receive_all_deals is True

    p = parse_deal_message("Prestige Kettle ₹599\nhttps://www.amazon.in/dp/B0KETTLE1")
    unique_deal = Deal(
        raw_text=p.raw_text, raw_hash=p.raw_hash, product_name=p.product_name,
        normalized_title=p.normalized_title, brand=p.brand, price=p.price,
        merchant_platform=p.merchant_platform, raw_url=p.raw_url,
        dedup_key=p.dedup_key, is_duplicate=False, is_expired=False,
    )
    matches = match_deal_against_wishlists(db_session, unique_deal)
    assert len(matches) == 1
    assert matches[0].match_reason == "all_unique_deals_mode"

    # Duplicate deal MUST NOT trigger
    dup_deal = Deal(
        raw_text=p.raw_text, raw_hash=p.raw_hash, product_name=p.product_name,
        normalized_title=p.normalized_title, brand=p.brand, price=p.price,
        merchant_platform=p.merchant_platform, raw_url=p.raw_url,
        dedup_key=p.dedup_key, is_duplicate=True, is_expired=False,
    )
    assert match_deal_against_wishlists(db_session, dup_deal) == []

    # Expired deal MUST NOT trigger
    exp_deal = Deal(
        raw_text=p.raw_text, raw_hash=p.raw_hash, product_name=p.product_name,
        normalized_title=p.normalized_title, brand=p.brand, price=p.price,
        merchant_platform=p.merchant_platform, raw_url=p.raw_url,
        dedup_key=p.dedup_key, is_duplicate=False, is_expired=True,
    )
    assert match_deal_against_wishlists(db_session, exp_deal) == []

    # Random chat spam (no URL / no price / no platform) MUST NOT trigger All Unique Deals!
    spam_deal = Deal(
        raw_text="random spam message @de_dzz",
        raw_hash="spamhash",
        product_name="random spam message",
        normalized_title="random spam message",
        brand=None,
        price=None,
        merchant_platform=None,
        raw_url=None,
        dedup_key="spam:1",
        is_duplicate=False,
        is_expired=False,
    )
    assert match_deal_against_wishlists(db_session, spam_deal) == []


def test_global_wishlist_bot_replace_and_blacklist_filters(client):
    import json
    import httpx
    import respx

    admin_h = {"X-API-Key": "test-admin-key"}
    # Save global Wishlist Bot filters (no destination channel needed!)
    put_res = client.put(
        "/api/v1/admin/wishlist-filters",
        headers=admin_h,
        json={
            "replace_rules": {"@Apnabudgetdeals": "@TopDealsFinders"},
            "blacklist_phrases": ["Loot Deals sirf"],
            "footer_text": "Join @TopDealsFinders",
        },
    )
    assert put_res.status_code == 200
    assert client.get("/api/v1/admin/wishlist-filters", headers=admin_h).json()["replace_rules"]["@Apnabudgetdeals"] == "@TopDealsFinders"

    # Register user + wishlist
    u = client.post(
        "/api/v1/users",
        headers={"X-API-Key": "test-bot-key"},
        json={"display_name": "K", "channel_type": "telegram", "external_id": "5551"},
    ).json()
    client.post(
        "/api/v1/wishlists",
        headers={"X-API-Key": "test-bot-key"},
        json={"user_id": u["id"], "product_name": "coffee"},
    )

    with respx.mock:
        respx.post("https://ekaro-api.affiliaters.in/api/converter/public").mock(
            return_value=httpx.Response(200, json={"success": 1, "data": "https://myntr.it/CLEAN1"})
        )
        send_route = respx.post("https://api.telegram.org/bot456:WISHLIST/sendMessage").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        client.post(
            "/api/v1/ingest/deals",
            headers={"X-API-Key": "test-ingest-key"},
            json={
                "raw_text": (
                    "Tata Coffee 200g ₹317\n"
                    "https://www.amazon.in/dp/B0COF999\n"
                    "Shared by @Apnabudgetdeals\n"
                    "Loot Deals sirf promo line"
                ),
                "dispatch_now": True,
            },
        )
        assert send_route.call_count == 1
        sent_text = json.loads(send_route.calls[0].request.content)["text"]
        assert "@TopDealsFinders" in sent_text
        assert "@Apnabudgetdeals" not in sent_text
        assert "Loot Deals sirf" not in sent_text
        assert "Join @TopDealsFinders" in sent_text


def test_new_user_start_gets_welcome_message_and_returning_gets_menu(db_session):
    clear_bot_state()
    first = handle_wishlist_bot_message(
        db_session,
        telegram_user_id="777888",
        username="neha",
        display_name="Neha Sharma",
        text="/start",
    )
    assert "Welcome to TopDealsFinder Wishlist Bot, Neha!" in first.text
    assert first.reply_markup is not None

    second = handle_wishlist_bot_message(
        db_session,
        telegram_user_id="777888",
        username="neha",
        display_name="Neha Sharma",
        text="/start",
    )
    assert "Smart Deal Finder Menu" in second.text


def test_all_unique_deals_skips_unconverted_link_on_wishlist_bot(client, test_settings):
    import httpx
    import respx

    test_settings.enable_shortlink_resolver = False
    admin_h = {"X-API-Key": "test-admin-key"}
    u = client.post(
        "/api/v1/users",
        headers={"X-API-Key": "test-bot-key"},
        json={"display_name": "K", "channel_type": "telegram", "external_id": "88991"},
    ).json()
    client.patch(
        f"/api/v1/users/{u['id']}/preferences",
        headers=admin_h,
        json={"receive_all_deals": True},
    )

    with respx.mock:
        respx.post("https://ekaro-api.affiliaters.in/api/converter/public").mock(
            return_value=httpx.Response(400, json={"error": 1, "message": "not available"})
        )
        respx.post("https://app-api.affiliaters.in/api/converter/public").mock(
            return_value=httpx.Response(400, json={"error": 1, "message": "not available"})
        )
        res = client.post(
            "/api/v1/ingest/deals",
            headers={"X-API-Key": "test-ingest-key"},
            json={
                "raw_text": "Klook Year End Sale starting at ₹999\nGrab deal : https://ddime.in/icAh",
                "dispatch_now": True,
            },
        )
    assert res.status_code == 200
    notifs = client.get("/api/v1/notifications", headers=admin_h).json()
    user_notifs = [n for n in notifs if n["user_id"] == u["id"]]
    assert len(user_notifs) == 1
    assert user_notifs[0]["status"] == "skipped"
    assert "unconverted_link" in (user_notifs[0]["error_message"] or "")


def test_legacy_earnkaro_reply_keyboard_buttons_work_and_clear_keyboard(db_session: Session):
    clear_bot_state()
    r_add = handle_wishlist_bot_message(
        db_session, telegram_user_id="5001", username="olduser", display_name="Old", text="Add Products"
    )
    assert "Send the product name" in r_add.text
    assert r_add.remove_legacy_keyboard is True

    r_see = handle_wishlist_bot_message(
        db_session, telegram_user_id="5001", username="olduser", display_name="Old", text="See Products"
    )
    assert r_see.remove_legacy_keyboard is True

    r_del = handle_wishlist_bot_message(
        db_session, telegram_user_id="5001", username="olduser", display_name="Old", text="Delete All Products"
    )
    assert r_del.remove_legacy_keyboard is True

    r_off = handle_wishlist_bot_message(
        db_session, telegram_user_id="5001", username="olduser", display_name="Old", text="Turn Off Notification"
    )
    assert "paused" in r_off.text.lower()
    assert r_off.remove_legacy_keyboard is True

    r_menu = handle_wishlist_bot_message(
        db_session, telegram_user_id="5001", username="olduser", display_name="Old", text="/menu"
    )
    assert r_menu.remove_legacy_keyboard is True
