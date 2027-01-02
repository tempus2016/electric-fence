"""The dashboard card: the recent failed logins, on any dashboard.

Off unless the user turns it on. Administrators see it, and the users chosen
in the settings, who only get masked names and addresses. Who may see it is
decided here, never in the browser, and again before every message.
"""

from datetime import datetime, timedelta
from ipaddress import ip_network
import logging
from typing import Any

import probatio

from homeassistant.auth.models import User
from homeassistant.components import frontend, websocket_api
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import SIGNAL_SETTINGS_UPDATED
from .geo.base import classify_ip
from .models import ChangeKind, LoginAttempt, LoginResult, Record, UserExists
from .panel import PANEL_URL
from .privacy import mask_ip, mask_username
from .protection.network import normalise_ip
from .runtime import Runtime
from .settings import Settings
from .shapes import iso
from .storage import FAILED_OR_BLOCKED, FenceStore, LoginFilter, LoginRow
from .websocket_api import (
    DATA_SUBSCRIPTIONS,
    ERR_NOT_LOADED,
    async_fill_scores,
    loaded_entry,
)

_LOGGER = logging.getLogger(__name__)

CARD_ELEMENT = "electric-fence-card"
ERR_CARD_OFF = "card_off"
MAX_ROWS = 50
WINDOW = timedelta(hours=24)
# Many attempts at once make one message.
PUSH_DELAY = 1.0
# The numbers of the last 24 hours go down without anything happening.
REFRESH_INTERVAL = timedelta(minutes=10)


@callback
def async_sync_card(hass: HomeAssistant, version: str, *, enabled: bool) -> None:
    """Load the card's module on every page, or no longer."""
    url = f"{PANEL_URL}/{CARD_ELEMENT}.js?v={version}"
    if enabled == (url in hass.data[frontend.DATA_EXTRA_MODULE_URL].urls):
        return
    if enabled:
        frontend.add_extra_js_url(hass, url)
    else:
        frontend.remove_extra_js_url(hass, url)


def refusal(settings: Settings, user: User) -> str | None:
    """Return why a user may not see the card, None when they may."""
    if not user.is_active or not (user.is_admin or user.id in settings.card_viewers):
        return websocket_api.ERR_UNAUTHORIZED
    return None if settings.card_enabled else ERR_CARD_OFF


def _query(store: FenceStore, since: datetime) -> tuple[list[LoginRow], int, int]:
    rows = store.query_logins(LoginFilter(result=FAILED_OR_BLOCKED), limit=MAX_ROWS)
    failed = store.count_failed_since(since, include_blocked=True)
    return rows, failed, store.count_failed_ips_since(since)


async def async_snapshot(
    hass: HomeAssistant, runtime: Runtime, *, admin: bool
) -> dict[str, Any]:
    """Return a CardSnapshot (see `shapes.py`), masked unless `admin`."""
    rows, failed, addresses = await hass.async_add_executor_job(
        _query, runtime.store, dt_util.utcnow() - WINDOW
    )
    active = runtime.bans.active() if runtime.bans is not None else []
    banned = [ip_network(str(view.ip), strict=False) for view in active]
    masked = not admin or runtime.settings.mask_ips
    full: list[dict[str, Any]] = [{"ip": row.ip, "score": None} for row in rows]
    await async_fill_scores(hass, runtime, full)
    items = []
    for row, extra in zip(rows, full, strict=True):
        addr = normalise_ip(row.ip)
        # Named one by one, so nothing new reaches a viewer by accident.
        score = extra["score"]
        items.append(
            {
                "id": row.id,
                "ts": iso(row.ts),
                "reason": str(row.reason),
                "username": row.username_typed
                if admin
                else mask_username(row.username_typed, UserExists.UNKNOWN)[0],
                "ip": mask_ip(row.ip) if masked else row.ip,
                "country_code": row.country_code,
                "local": classify_ip(row.ip)[1] is not None,
                "count": row.count,
                "banned": addr is not None and any(addr in net for net in banned),
                "score": score["score"] if score else None,
                "reports": score["reports"] if score else None,
            }
        )
    scores = runtime.scores
    return {
        "type": "snapshot",
        "admin": admin,
        "scores": scores is not None and scores.enabled,
        "failed_24h": failed,
        "addresses_24h": addresses,
        "active_bans": len(active),
        "items": items,
    }


class _Subscription:
    """Keeps one card up to date until it goes or may no longer see it."""

    def __init__(
        self,
        hass: HomeAssistant,
        runtime: Runtime,
        connection: websocket_api.ActiveConnection,
        msg_id: int,
    ) -> None:
        self._hass = hass
        self._runtime = runtime
        self._connection = connection
        self._msg_id = msg_id
        self._unsubs: list[CALLBACK_TYPE] = []
        self._unsub_push: CALLBACK_TYPE | None = None
        self._closed = False
        self._sending = False

    @callback
    def start(self, closers: set[CALLBACK_TYPE]) -> None:
        """Listen to what changes the card."""
        runtime = self._runtime
        closers.add(self._on_unload)
        self._unsubs = [
            lambda: closers.discard(self._on_unload),
            runtime.worker.add_listener(self._on_record),
            async_dispatcher_connect(
                self._hass, SIGNAL_SETTINGS_UPDATED, self._schedule
            ),
            async_track_time_interval(
                self._hass,
                self._on_interval,
                REFRESH_INTERVAL,
                name="electric_fence card",
                cancel_on_shutdown=True,
            ),
        ]
        if runtime.scores is not None:
            self._unsubs.append(
                runtime.scores.add_listener(lambda _ip, _score: self._schedule())
            )

    @callback
    def close(self) -> None:
        """Stop. Safe to call twice."""
        self._closed = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []
        if self._unsub_push is not None:
            self._unsub_push()
            self._unsub_push = None

    @callback
    def _end(self, reason: str) -> None:
        """Stop from this side and tell the card why."""
        self.close()
        self._connection.subscriptions.pop(self._msg_id, None)
        self._send({"type": "closed", "reason": reason})

    def _send(self, event: dict[str, Any]) -> None:
        self._connection.send_message(websocket_api.event_message(self._msg_id, event))

    @callback
    def _on_unload(self) -> None:
        self._end(ERR_NOT_LOADED)

    @callback
    def _on_record(self, rec: Record) -> None:
        if isinstance(rec, LoginAttempt):
            wanted = rec.result is not LoginResult.SUCCESS
        else:
            wanted = rec.kind is ChangeKind.IP_BAN
        if wanted:
            self._schedule()

    @callback
    def _on_interval(self, _now: datetime) -> None:
        self._schedule()

    @callback
    def _schedule(self) -> None:
        if self._closed or self._unsub_push is not None:
            return
        self._unsub_push = async_call_later(
            self._hass,
            PUSH_DELAY,
            HassJob(self._async_due, "electric_fence card", cancel_on_shutdown=True),
        )

    async def _async_due(self, _now: datetime) -> None:
        self._unsub_push = None
        if self._sending:
            # A slow read must not let an older answer overtake a newer one.
            self._schedule()
            return
        await self.async_push()

    async def async_push(self) -> None:
        """Send the current state, if the user may still see it."""
        user = self._connection.user
        self._sending = True
        try:
            if self._refused(user):
                return
            admin = user.is_admin
            snapshot = await async_snapshot(self._hass, self._runtime, admin=admin)
            # The rights may have changed while the database was read.
            if self._closed or self._refused(user) or (admin and not user.is_admin):
                return
            self._send(snapshot)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Electric Fence could not update a card: %s", type(err).__name__
            )
        finally:
            self._sending = False

    def _refused(self, user: User) -> bool:
        if (reason := refusal(self._runtime.settings, user)) is None:
            return False
        if not self._closed:
            self._end(reason)
        return True


@websocket_api.websocket_command({probatio.Required("type"): "electric_fence/card"})
@websocket_api.async_response
async def ws_card(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Send the card's content now and after each change."""
    msg_id: int = msg["id"]
    if (entry := loaded_entry(hass)) is None:
        connection.send_error(msg_id, ERR_NOT_LOADED, "Electric Fence is not loaded")
        return
    runtime = entry.runtime_data
    if (reason := refusal(runtime.settings, connection.user)) is not None:
        connection.send_error(msg_id, reason, "The card is not available")
        return
    subscription = _Subscription(hass, runtime, connection, msg_id)
    subscription.start(
        hass.data.setdefault(DATA_SUBSCRIPTIONS, {}).setdefault(entry.entry_id, set())
    )
    connection.subscriptions[msg_id] = subscription.close
    connection.send_result(msg_id)
    await subscription.async_push()
