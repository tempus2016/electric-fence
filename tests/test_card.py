"""Tests for the dashboard card."""

from datetime import timedelta
import json
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import (
    ClientSessionGenerator,
    MockHAClientWebSocket,
    WebSocketGenerator,
)

from custom_components.electric_fence import card
from custom_components.electric_fence.models import LoginAttempt, LoginResult
from custom_components.electric_fence.privacy import mask_ip
from custom_components.electric_fence.runtime import Runtime
from custom_components.electric_fence.settings import Settings
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.auth.models import User
from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from tests.helpers import create_hass_user, flush_worker
from tests.test_alerts import settle_loaded
from tests.test_scores import a_score, failed

IP = "203.0.113.7"
NAME = "margaret"
URL = "/electric_fence_static/electric-fence-card.js?v=0.4.0"


def configure(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> Runtime:
    """Change settings as the options form does."""
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    runtime: Runtime = entry.runtime_data
    return runtime


async def store(hass: HomeAssistant, runtime: Runtime, *records: LoginAttempt) -> None:
    """Store attempts as the collectors do."""
    for rec in records:
        runtime.worker.submit(rec)
    await flush_worker(hass)


async def connect(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, user: User
) -> MockHAClientWebSocket:
    """Connect as `user`."""
    token = await hass.auth.async_create_refresh_token(user, "http://127.0.0.1:8123/")
    return await hass_ws_client(hass, hass.auth.async_create_access_token(token))


async def subscribe(client: MockHAClientWebSocket) -> dict[str, Any]:
    """Subscribe and return the first content."""
    await client.send_json_auto_id({"type": "electric_fence/card"})
    answer = await client.receive_json()
    assert answer["success"], answer
    event: dict[str, Any] = (await client.receive_json())["event"]
    assert event["type"] == "snapshot"
    return event


async def refused(client: MockHAClientWebSocket) -> str:
    """Subscribe and return the error code."""
    await client.send_json_auto_id({"type": "electric_fence/card"})
    answer = await client.receive_json()
    assert not answer["success"]
    code: str = answer["error"]["code"]
    return code


async def push(hass: HomeAssistant, seconds: float = card.PUSH_DELAY) -> None:
    """Let the delay before a message pass."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds + 1))
    await settle_loaded(hass)


@pytest.fixture
async def viewer(hass: HomeAssistant) -> User:
    """Return a user without admin rights."""
    return await create_hass_user(hass, "viewer", "pw", admin=False)


@pytest.fixture
async def admin(hass: HomeAssistant) -> User:
    """Return an administrator."""
    return await create_hass_user(hass, "boss", "pw")


@pytest.fixture(autouse=True)
async def websocket(hass: HomeAssistant) -> None:
    """Set up the WebSocket API."""
    assert await async_setup_component(hass, "websocket_api", {})


def module_urls(hass: HomeAssistant) -> list[str]:
    """Return the card's modules on every page."""
    return [u for u in hass.data[DATA_EXTRA_MODULE_URL].urls if "fence-card" in u]


async def test_off_by_default(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    admin: User,
) -> None:
    """Nothing is loaded or answered until the card is turned on."""
    assert not Settings().card_enabled
    assert Settings().card_viewers == ()
    assert module_urls(hass) == []
    client = await connect(hass, hass_ws_client, admin)
    assert await refused(client) == "card_off"


async def test_module_follows_the_setting(
    hass: HomeAssistant, setup_entry: MockConfigEntry
) -> None:
    """The module is on every page only while the card is on and EF is loaded."""
    configure(hass, setup_entry, card_enabled=True)
    await settle_loaded(hass)
    assert module_urls(hass) == [URL]
    # Another change leaves it alone.
    configure(hass, setup_entry, ban_threshold=7)
    await settle_loaded(hass)
    assert module_urls(hass) == [URL]
    configure(hass, setup_entry, card_enabled=False)
    await settle_loaded(hass)
    assert module_urls(hass) == []
    configure(hass, setup_entry, card_enabled=True)
    await settle_loaded(hass)
    assert await hass.config_entries.async_unload(setup_entry.entry_id)
    assert module_urls(hass) == []
    assert await hass.config_entries.async_setup(setup_entry.entry_id)
    assert module_urls(hass) == [URL]


async def test_admin_sees_everything(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    admin: User,
) -> None:
    """An administrator gets the failed and blocked logins in full."""
    runtime = configure(hass, setup_entry, card_enabled=True)
    now = dt_util.utcnow()
    await store(
        hass,
        runtime,
        failed(IP, ts=now - timedelta(days=2), username_typed="old"),
        failed(IP, username_typed=NAME, country_code="NL"),
        failed("192.168.1.9", result=LoginResult.BLOCKED),
        failed(IP, result=LoginResult.SUCCESS, username_typed="fine"),
    )
    event = await subscribe(await connect(hass, hass_ws_client, admin))
    assert event["admin"]
    assert not event["scores"]
    assert (event["failed_24h"], event["addresses_24h"]) == (2, 2)
    assert event["active_bans"] == 0
    assert [(i["username"], i["ip"]) for i in event["items"]] == [
        ("admin", "192.168.1.9"),
        (NAME, IP),
        ("old", IP),
    ]
    blocked, first, _ = event["items"]
    assert blocked["local"]
    assert not first["local"]
    assert first["country_code"] == "NL"
    assert first["score"] is None
    assert set(first) == {
        "id",
        "ts",
        "reason",
        "username",
        "ip",
        "country_code",
        "local",
        "count",
        "banned",
        "score",
        "reports",
    }


async def test_admin_addresses_follow_mask_ips(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    admin: User,
) -> None:
    """Masked in the panel is masked on a dashboard too."""
    runtime = configure(hass, setup_entry, card_enabled=True, mask_ips=True)
    await store(hass, runtime, failed(IP, username_typed=NAME))
    event = await subscribe(await connect(hass, hass_ws_client, admin))
    [item] = event["items"]
    assert (item["username"], item["ip"]) == (NAME, "203.x.x.x")


async def test_viewer_only_when_chosen_and_masked(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    viewer: User,
) -> None:
    """Another user sees nothing until chosen, and then no name or address."""
    runtime = configure(hass, setup_entry, card_enabled=True)
    await store(hass, runtime, failed(IP, username_typed=NAME))
    client = await connect(hass, hass_ws_client, viewer)
    assert await refused(client) == "unauthorized"

    configure(hass, setup_entry, card_viewers=[viewer.id])
    await settle_loaded(hass)
    event = await subscribe(client)
    assert not event["admin"]
    assert event["failed_24h"] == 1
    [item] = event["items"]
    assert (item["username"], item["ip"]) == ("ma•••", "203.x.x.x")
    text = json.dumps(event)
    assert NAME not in text
    assert IP not in text

    # Being chosen opens the card and nothing else.
    for command in ("overview", "logins", "status", "subscribe"):
        await client.send_json_auto_id({"type": f"electric_fence/{command}"})
        answer = await client.receive_json()
        assert answer["error"]["code"] == "unauthorized"


async def test_viewer_is_not_told_that_the_card_is_off(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    viewer: User,
) -> None:
    """A user who was not chosen learns nothing about the settings."""
    client = await connect(hass, hass_ws_client, viewer)
    assert await refused(client) == "unauthorized"


async def test_new_logins_are_pushed_together(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    admin: User,
) -> None:
    """Many attempts make one message, and a good login makes none."""
    runtime = configure(hass, setup_entry, card_enabled=True)
    client = await connect(hass, hass_ws_client, admin)
    assert (await subscribe(client))["items"] == []
    with patch.object(card, "async_snapshot", wraps=card.async_snapshot) as snapshot:
        await store(hass, runtime, failed(IP, result=LoginResult.SUCCESS))
        await push(hass)
        assert snapshot.call_count == 0
        await store(hass, runtime, failed("203.0.113.1"), failed("203.0.113.2"))
        await push(hass)
        assert snapshot.call_count == 1
    event = (await client.receive_json())["event"]
    assert event["addresses_24h"] == 2

    # After unsubscribing nothing is read any more.
    await client.send_json_auto_id({"type": "unsubscribe_events", "subscription": 1})
    assert (await client.receive_json())["success"]
    with patch.object(card, "async_snapshot") as snapshot:
        await store(hass, runtime, failed("203.0.113.3"))
        await push(hass, card.REFRESH_INTERVAL.total_seconds())
        await push(hass, card.REFRESH_INTERVAL.total_seconds())
    assert snapshot.call_count == 0


async def test_ban_is_shown(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    admin: User,
) -> None:
    """A banned address is marked, and the bans are counted."""
    runtime = configure(hass, setup_entry, card_enabled=True, ban_threshold=2)
    client = await connect(hass, hass_ws_client, admin)
    await subscribe(client)
    policy = runtime.ip_policy
    assert policy is not None
    rec = failed(IP)
    for _ in range(2):
        policy.on_attempt(IP, rec.result, rec.reason)
    await settle_loaded(hass)
    await store(hass, runtime, rec, failed("203.0.113.8"))
    await push(hass)
    event = (await client.receive_json())["event"]
    assert event["active_bans"] == 1
    assert {i["ip"]: i["banned"] for i in event["items"]} == {
        IP: True,
        "203.0.113.8": False,
    }


async def test_scores_only_while_on(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    admin: User,
) -> None:
    """A score is on the card while address scores are on."""
    with patch(
        "custom_components.electric_fence.scores.async_check",
        return_value=a_score(87, dt_util.utcnow()),
    ):
        runtime = configure(
            hass,
            setup_entry,
            card_enabled=True,
            abuse_scores=True,
            abuse_api_key="key",
        )
        await store(hass, runtime, failed("8.8.4.4"))
        await settle_loaded(hass)
        await flush_worker(hass)
        await settle_loaded(hass)
        client = await connect(hass, hass_ws_client, admin)
        event = await subscribe(client)
    assert event["scores"]
    [item] = event["items"]
    assert (item["score"], item["reports"]) == (87, 12)
    assert "Example Hosting" not in json.dumps(event)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"card_enabled": False}, "card_off"),
        ({"card_viewers": []}, "unauthorized"),
    ],
)
async def test_settings_end_a_card(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    viewer: User,
    change: dict[str, Any],
    reason: str,
) -> None:
    """Turning it off, or taking a user out, ends the cards that are open."""
    configure(hass, setup_entry, card_enabled=True, card_viewers=[viewer.id])
    client = await connect(hass, hass_ws_client, viewer)
    await subscribe(client)
    configure(hass, setup_entry, **change)
    await settle_loaded(hass)
    await push(hass)
    event = (await client.receive_json())["event"]
    assert event == {"type": "closed", "reason": reason}


async def test_rights_lost_while_reading(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    admin: User,
) -> None:
    """An administrator who stops being one gets no full answer any more."""
    runtime = configure(hass, setup_entry, card_enabled=True)
    client = await connect(hass, hass_ws_client, admin)
    await subscribe(client)
    real = card.async_snapshot

    async def demoted(*args: Any, **kwargs: Any) -> dict[str, Any]:
        snapshot = await real(*args, **kwargs)
        await hass.auth.async_update_user(admin, group_ids=[GROUP_ID_USER])
        return snapshot

    with patch.object(card, "async_snapshot", demoted):
        await store(hass, runtime, failed(IP, username_typed=NAME))
        await push(hass)
    event = (await client.receive_json())["event"]
    assert event == {"type": "closed", "reason": "unauthorized"}
    await hass.auth.async_update_user(admin, group_ids=[GROUP_ID_ADMIN])


async def test_unload_ends_the_card(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    admin: User,
) -> None:
    """A card is told when Electric Fence stops, and may ask again later."""
    configure(hass, setup_entry, card_enabled=True)
    client = await connect(hass, hass_ws_client, admin)
    await subscribe(client)
    assert await hass.config_entries.async_unload(setup_entry.entry_id)
    event = (await client.receive_json())["event"]
    assert event == {"type": "closed", "reason": "not_loaded"}
    assert await refused(client) == "not_loaded"
    assert await hass.config_entries.async_setup(setup_entry.entry_id)
    assert (await subscribe(client))["admin"]


async def test_error_keeps_the_card_going(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    admin: User,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed read is logged without its text, and the next one works."""
    runtime = configure(hass, setup_entry, card_enabled=True)
    client = await connect(hass, hass_ws_client, admin)
    await subscribe(client)
    with patch.object(card, "async_snapshot", side_effect=ValueError(NAME)):
        await store(hass, runtime, failed(IP))
        await push(hass)
    assert "could not update a card: ValueError" in caplog.text
    assert NAME not in caplog.text
    await store(hass, runtime, failed(IP))
    await push(hass)
    event = (await client.receive_json())["event"]
    assert event["failed_24h"] == 2


async def test_diagnostics_count_the_viewers(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    hass_client: ClientSessionGenerator,
    viewer: User,
) -> None:
    """Diagnostics hold how many users were chosen, not who."""
    configure(hass, setup_entry, card_enabled=True, card_viewers=[viewer.id])
    await settle_loaded(hass)
    assert await async_setup_component(hass, "diagnostics", {})
    diag = await get_diagnostics_for_config_entry(hass, hass_client, setup_entry)
    assert diag["settings"]["card_viewers"] == 1
    assert viewer.id not in json.dumps(diag)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("nobody", ()), (None, ()), (["a", 5, None, "b"], ("a", "b"))],
)
def test_bad_viewers_are_left_out(raw: Any, expected: tuple[str, ...]) -> None:
    """A damaged option never gives somebody access."""
    assert Settings.from_options({"card_viewers": raw}).card_viewers == expected


@pytest.mark.parametrize(
    ("ip", "expected"),
    [
        (None, None),
        ("203.0.113.7", "203.x.x.x"),
        ("::ffff:203.0.113.7", "203.x.x.x"),
        ("2001:db8:1:2::5", "2001:db8:x:x:x:x:x:x"),
        ("fe80::1%eth0", "fe80:0:x:x:x:x:x:x"),
        ("not an address", "hidden"),
    ],
)
def test_mask_ip(ip: str | None, expected: str | None) -> None:
    """Only the start of an address is left."""
    assert mask_ip(ip) == expected
