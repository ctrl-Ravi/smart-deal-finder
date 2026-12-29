from app.db.base import Base
from app.db.models import AppSetting, Deal, ForwardRule, Notification, Source, UrlCache, User, UserIdentity, Wishlist

__all__ = ["Base", "AppSetting", "User", "UserIdentity", "Source", "Wishlist", "Deal", "Notification", "ForwardRule", "UrlCache"]
