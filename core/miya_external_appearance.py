"""Opt-in adapter bridge. Delivers scoped appearance choices to the local desktop."""

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from core.miya_picture_intent import PictureTurn

if TYPE_CHECKING:
    from core.web_api.miya_creative import MiyaCreative

from core.miya_appearance_intent import AppearanceTurn, WINDOW_ACTIONS

logger = logging.getLogger(__name__)

SOURCE_KEY = re.compile(r"[a-z][a-z0-9_]{0,47}")
LEASE_TTL = 6.0
EVENT_TTL = 4.0
# Includes reply generation and adapter acceptance. The live lease and event have their own short TTLs.
TURN_TTL = 180.0
SWITCH_INTERVAL = 15.0


def authorized(platform: str, sender: str) -> bool:
    from core.unified_permission import get_permission_engine

    return get_permission_engine().is_primary_owner_sender(platform, sender)


@dataclass
class SharedPicture:
    key: str
    image: Path
    platform: str
    sender: str
    expires: float
    announced: bool = False


@dataclass
class Lease:
    key: str
    expressions: tuple[str, ...]
    expires: float
    last_switch: float = float("-inf")
    event: tuple[float, str, str, dict[str, str]] | None = None
    managed: bool = False
    visible: bool = True
    allow_external: bool = True
    issued: int = 0
    delivered: int = 0
    picture: SharedPicture | None = None
    creative_key: str | None = None


@dataclass
class Capture:
    lease: Lease
    platform: str
    sender: str
    expires: float
    turn: AppearanceTurn
    sequence: int
    picture: PictureTurn | None = None


@dataclass
class ExternalAppearanceReceipt:
    """A trusted adapter can offer a receipt path without choosing eligibility."""

    upstream_id: str
    capture: Capture | None = field(default=None, init=False)

    def accepted(self) -> None:
        capture, self.capture = self.capture, None
        external_appearance.accepted(capture)


class ExternalAppearance:
    def __init__(self, allow=authorized, now=time.monotonic):
        self.allow = allow
        self.now = now
        self.lease: Lease | None = None
        self.seen: dict[tuple[str, str, str], float] = {}
        self.last_source: str | None = None
        self.creative: MiyaCreative | None = None

    def poll(self, key: str, expressions: list[str], *, managed=False, visible=True, allow_external=True,
             creative_key: str | None = None) -> dict | None:
        now = self.now()
        available = tuple(dict.fromkeys(expressions))
        old = self.lease
        creative_key = creative_key if managed else None
        if (not old or old.key != key or now >= old.expires
                or (available, managed, visible, allow_external, creative_key) != (
                    old.expressions, old.managed, old.visible, old.allow_external, old.creative_key)):
            self.lease = Lease(key, available, now + LEASE_TTL, managed=managed, visible=visible,
                               allow_external=allow_external, creative_key=creative_key)
            if old and now < old.expires and creative_key and old.creative_key == creative_key:
                self.lease.picture = old.picture
        lease = self.lease
        lease.expires = now + LEASE_TTL
        event, lease.event = lease.event, None
        if event:
            expires, platform, sender, choice = event
            if now < expires and self._permitted(lease, platform, sender):
                return {"platform": platform, **choice}
        picture = lease.picture
        if picture:
            if now >= picture.expires or not self._permitted(lease, picture.platform, picture.sender):
                lease.picture = None
            else:
                picture.announced = True
                return {"platform": picture.platform, "picture": picture.key}
        return None

    def take_picture(self, key: str, creative_key: str) -> Path | None:
        lease = self.lease
        if not lease or self.now() >= lease.expires or lease.creative_key != creative_key:
            return None
        picture = lease.picture
        if (not picture or not picture.announced or picture.key != key or self.now() >= picture.expires
                or not self._permitted(lease, picture.platform, picture.sender)):
            return None
        lease.picture = None
        return picture.image

    def _permitted(self, lease: Lease, platform: str, sender: str) -> bool:
        if platform == "desktop":
            return lease.managed
        return lease.allow_external and self.allow(platform, sender)

    def prepare_desktop(self, session_id: str, user_id: str, input_id: str) -> Capture | None:
        """Only the local chat route may call this, after validating display-receipt scope."""
        now = self.now()
        lease = self.lease
        if not lease or not lease.managed or now >= lease.expires:
            return None
        turn = AppearanceTurn(session_id, user_id, input_id, lease.expressions + ("base",),
                              managed=True, visible=lease.visible)
        capture = self._capture(lease, "desktop", user_id, now, turn)
        if lease.creative_key and self.creative:
            capture.picture = self.creative.managed_turn(session_id, user_id, input_id, platform="desktop", sender=user_id)
        return capture

    def prepare(self, platform: str, sender: str, upstream_id: str, correlation_id: str, *,
                message_type: str, group_id: str, has_media: bool) -> Capture | None:
        now = self.now()
        lease = self.lease
        if (not lease or now >= lease.expires or (not lease.managed and now - lease.last_switch < SWITCH_INTERVAL)
                or message_type != "private" or group_id or has_media or not correlation_id
                or platform == "desktop" or not SOURCE_KEY.fullmatch(platform)
                or not sender or len(sender) > 256 or not upstream_id or len(upstream_id) > 256
                or not self._permitted(lease, platform, sender)):
            return None
        key = (platform, sender, upstream_id)
        self.seen = {item: expires for item, expires in self.seen.items() if now < expires}
        if key in self.seen or len(self.seen) >= 256:
            return None
        self.seen[key] = now + 600
        turn = AppearanceTurn("", sender, correlation_id, lease.expressions + ("base",), platform=platform,
                              managed=lease.managed, visible=lease.visible)
        capture = self._capture(lease, platform, sender, now, turn)
        if lease.creative_key and self.creative:
            from core.unified_permission import get_permission_engine
            from core.web_api.desktop_access import resolve_chat_user

            desktop_id = get_permission_engine().primary_owner_desktop_id(platform, sender)
            if desktop_id:
                capture.picture = self.creative.managed_turn(
                    "", str(resolve_chat_user(desktop_id)), correlation_id, platform=platform, sender=sender,
                )
        return capture

    @staticmethod
    def _capture(lease: Lease, platform: str, sender: str, now: float, turn: AppearanceTurn) -> Capture:
        lease.issued += 1
        return Capture(lease, platform, sender, now + TURN_TTL, turn, lease.issued)

    def accepted(self, capture: Capture | None):
        """Called only after a particular adapter reports complete API acceptance."""
        if capture is None:
            return
        expression, action = capture.turn.chosen, capture.turn.action
        lease = capture.lease
        now = self.now()
        if action != "hide" and capture.picture and self.creative and lease.creative_key:
            picture, capture.picture = capture.picture, None
            if lease is self.lease and now < min(capture.expires, lease.expires) and self._permitted(lease, capture.platform, capture.sender):
                creative_key = lease.creative_key

                def share(image: Path) -> bool:
                    current = self.lease
                    now = self.now()
                    if (current and current.creative_key == creative_key and now < current.expires
                            and self._permitted(current, capture.platform, capture.sender)):
                        current.picture = SharedPicture(uuid4().hex, image, capture.platform, capture.sender, now + 15)
                        return True
                    return False

                self.creative.start_managed(picture, share)
        choice = {}
        if action is not None:
            if not lease.managed or action not in WINDOW_ACTIONS:
                return
            choice["action"] = action
        if expression is not None:
            if expression not in lease.expressions + ("base",) or action not in (None, "show"):
                return
            choice["expression"] = expression
        if not choice:
            return
        now = self.now()
        if lease is not self.lease or now >= lease.expires:
            rejection = "lease_changed_or_expired"
        elif now >= capture.expires:
            rejection = "turn_expired"
        elif capture.sequence <= lease.delivered:
            rejection = "already_delivered_or_superseded"
        elif action is None and now - lease.last_switch < SWITCH_INTERVAL:
            rejection = "switch_cooldown"
        elif not self._permitted(lease, capture.platform, capture.sender):
            rejection = "permission_changed"
        else:
            lease.delivered = capture.sequence
            lease.event = (now + EVENT_TTL, capture.platform, capture.sender, choice)
            lease.last_switch = now
            self.last_source = capture.platform
            logger.info("[形象小窗] 回复已接受，动作已入队 | platform=%s | seconds=%.2f",
                        capture.platform, now - (capture.expires - TURN_TTL))
            return
        logger.info("[形象小窗] 回复已接受，动作未入队 | platform=%s | reason=%s | seconds=%.2f",
                    capture.platform, rejection, now - (capture.expires - TURN_TTL))

    def status(self) -> dict[str, object]:
        return {
            "identity_policy": "primary_owner",
            "window_connected": bool(self.lease and self.now() < self.lease.expires),
            "last_source": self.last_source,
        }


external_appearance = ExternalAppearance()
