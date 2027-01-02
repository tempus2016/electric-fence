import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import "../src/electric-fence-card.ts";
import { timeAgo } from "../src/format.ts";
import type {
  CardEvent,
  CardItem,
  CardSnapshot,
  HomeAssistant,
} from "../src/types.ts";

type Card = HTMLElement & {
  hass: HomeAssistant;
  setConfig(config: object): void;
  updateComplete: Promise<unknown>;
};

const NOW = Date.parse("2026-10-24T12:00:00+00:00");

const item = (over: Partial<CardItem> = {}): CardItem => ({
  id: 1,
  ts: "2026-10-24T11:55:00+00:00",
  reason: "no_such_user",
  username: "admin",
  ip: "203.0.113.7",
  country_code: "NL",
  local: false,
  count: 1,
  banned: false,
  score: null,
  reports: null,
  ...over,
});

const snapshot = (over: Partial<CardSnapshot> = {}): CardSnapshot => ({
  type: "snapshot",
  admin: true,
  scores: false,
  failed_24h: 3,
  addresses_24h: 2,
  active_bans: 0,
  items: [item()],
  ...over,
});

/** A connection that refuses while `refuse` is set. */
function connection() {
  const state = {
    refuse: undefined as string | undefined,
    push: (() => undefined) as (event: CardEvent) => void,
    asked: [] as string[],
    ended: 0,
  };
  const hass = {
    locale: { language: "en" },
    config: { time_zone: "UTC" },
    connection: {
      subscribeMessage: (
        callback: (event: CardEvent) => void,
        message: { type: string },
      ) => {
        state.asked.push(message.type);
        if (state.refuse !== undefined) {
          return Promise.reject({ code: state.refuse, message: "no" });
        }
        state.push = callback;
        return Promise.resolve(() => {
          state.ended += 1;
        });
      },
    },
  } as unknown as HomeAssistant;
  return { state, hass };
}

async function settle(el: Card): Promise<void> {
  for (let i = 0; i < 8; i += 1) {
    await Promise.resolve();
  }
  await el.updateComplete;
}

async function mount(hass: HomeAssistant, config: object = {}): Promise<Card> {
  const el = document.createElement("electric-fence-card") as Card;
  el.setConfig({ type: "custom:electric-fence-card", ...config });
  document.body.append(el);
  el.hass = hass;
  await settle(el);
  return el;
}

const root = (el: Card) => el.shadowRoot as ShadowRoot;
const text = (el: Card, selector = "ha-card"): string =>
  (root(el).querySelector(selector)?.textContent ?? "")
    .replace(/\s+/g, " ")
    .trim();

beforeEach(() => {
  vi.useFakeTimers({ now: NOW });
});

afterEach(() => {
  document.body.replaceChildren();
  vi.useRealTimers();
});

describe("dashboard card", () => {
  it("is offered in the card picker", () => {
    const cards = (window as unknown as { customCards: { type: string }[] })
      .customCards;
    expect(cards.map((c) => c.type)).toEqual(["electric-fence-card"]);
  });

  it("shows who tried, from where and when", async () => {
    const { state, hass } = connection();
    const el = await mount(hass);
    expect(state.asked).toEqual(["electric_fence/card"]);
    expect(text(el)).toBe("Failed logins Loading…");
    state.push(
      snapshot({
        active_bans: 1,
        items: [
          item({ count: 4, banned: true }),
          item({ id: 2, username: null, ip: null, country_code: null }),
          item({ id: 3, local: true, country_code: null }),
        ],
      }),
    );
    await settle(el);
    expect(text(el, "p")).toBe(
      "3 in the last 24 hours, from 2 addresses · 1 banned now",
    );
    const rows = [...root(el).querySelectorAll("li")].map((li) =>
      li.textContent.replace(/\s+/g, " ").trim(),
    );
    expect(rows[0]).toContain("Banned Tried admin");
    expect(rows[0]).toContain("203.0.113.7 ·");
    expect(rows[0]).toContain("NL");
    expect(rows[0]).toContain("5 min. ago");
    expect(rows[0]).toContain("4 times");
    expect(rows[1]).not.toContain("Tried");
    expect(rows[2]).not.toContain("times");
    expect(root(el).querySelector(".score")).toBeNull();
  });

  it("never draws a username as HTML", async () => {
    const { state, hass } = connection();
    const el = await mount(hass);
    state.push(
      snapshot({ items: [item({ username: "<img src=x>\u202eevil" })] }),
    );
    await settle(el);
    expect(root(el).querySelector("img")).toBeNull();
    expect(text(el, ".what")).toContain("<img src=x>");
    expect(text(el, ".what")).not.toContain("\u202e");
  });

  it("shows scores only while they are on", async () => {
    const { state, hass } = connection();
    const el = await mount(hass);
    state.push(
      snapshot({
        scores: true,
        items: [
          item({ score: 87, reports: 412 }),
          item({ id: 2, score: 30, reports: 1 }),
          item({ id: 3, score: 0, reports: 0 }),
          item({ id: 4 }),
        ],
      }),
    );
    await settle(el);
    const scores = [...root(el).querySelectorAll(".score")];
    expect(scores.map((s) => s.className.trim())).toEqual([
      "score bad",
      "score warn",
      "score",
      "score",
    ]);
    expect(scores.map((s) => s.getAttribute("aria-label"))).toEqual([
      "Abuse score 87 out of 100",
      "Abuse score 30 out of 100",
      "Abuse score 0 out of 100",
      "No abuse score",
    ]);
    expect(text(el)).toContain("412 reports");
    expect(text(el)).toContain("1 report");
    expect(text(el)).not.toContain("0 reports");
  });

  it("follows its own options", async () => {
    const { state, hass } = connection();
    const el = await mount(hass, { title: "Who tried", max: 2 });
    state.push(
      snapshot({ items: [1, 2, 3].map((id) => item({ id })), admin: false }),
    );
    await settle(el);
    expect(text(el, "h2")).toBe("Who tried");
    expect(root(el).querySelectorAll("li")).toHaveLength(2);
    // Only an administrator can open the panel.
    expect(root(el).querySelector("a")).toBeNull();
    for (const max of [0, 51, 1.5, "5"]) {
      expect(() => {
        el.setConfig({ max });
      }).toThrow("max");
    }
  });

  it("opens the panel for an administrator", async () => {
    const { state, hass } = connection();
    const el = await mount(hass);
    state.push(snapshot());
    await settle(el);
    const went = vi.fn();
    window.addEventListener("location-changed", went, { once: true });
    root(el).querySelector("a")?.click();
    expect(went).toHaveBeenCalledOnce();
    expect(location.pathname + location.search).toBe(
      "/electric-fence/activity?result=failed_or_blocked&range=7d",
    );
  });

  it.each([
    ["unauthorized", "You don't have access to the failed logins."],
    ["card_off", "This card is turned off in the Electric Fence settings."],
    ["not_loaded", "Electric Fence is not running."],
    ["unknown_command", "Electric Fence doesn't answer."],
  ])("says why it is empty: %s", async (code, message) => {
    const { state, hass } = connection();
    state.refuse = code;
    const el = await mount(hass);
    expect(text(el, "p")).toBe(message);
  });

  it("drops what it showed when closed, and asks again", async () => {
    const { state, hass } = connection();
    const el = await mount(hass);
    state.push(snapshot());
    await settle(el);
    const old = state.push;
    state.push({ type: "closed", reason: "unauthorized" });
    await settle(el);
    expect(text(el)).not.toContain("203.0.113.7");
    // A message that was still on its way changes nothing.
    old(snapshot());
    await settle(el);
    expect(text(el)).not.toContain("203.0.113.7");

    vi.advanceTimersByTime(60_000);
    await settle(el);
    expect(state.asked).toHaveLength(2);
    state.push(snapshot());
    await settle(el);
    expect(text(el)).toContain("203.0.113.7");
    // One subscription at a time, however often `hass` changes.
    el.hass = { ...hass };
    vi.advanceTimersByTime(60_000);
    await settle(el);
    expect(state.asked).toHaveLength(2);
  });

  it("stops when it leaves the page and starts when it is back", async () => {
    const { state, hass } = connection();
    const el = await mount(hass);
    el.remove();
    expect(state.ended).toBe(1);
    document.body.append(el);
    await settle(el);
    expect(state.asked).toHaveLength(2);
    // Gone before the answer came: still ended.
    el.remove();
    document.body.append(el);
    el.remove();
    await settle(el);
    expect(state.ended).toBe(state.asked.length);
  });

  it("says when nothing happened", async () => {
    const { state, hass } = connection();
    const el = await mount(hass);
    state.push(snapshot({ failed_24h: 0, addresses_24h: 0, items: [] }));
    await settle(el);
    expect(text(el, "p")).toBe("No failed logins in the last 24 hours");
    expect(root(el).querySelector("ul")).toBeNull();
  });
});

describe("timeAgo", () => {
  it.each([
    ["2026-10-24T11:59:50+00:00", "now"],
    ["2026-10-24T11:55:00+00:00", "5 min. ago"],
    ["2026-10-24T09:00:00+00:00", "3 hr. ago"],
    ["2026-10-23T12:00:00+00:00", "yesterday"],
    ["2026-10-20T12:00:00+00:00", "4 days ago"],
    ["nonsense", "nonsense"],
  ])("%s is %s", (iso, expected) => {
    expect(timeAgo(iso, "en", NOW)).toBe(expected);
  });
});
