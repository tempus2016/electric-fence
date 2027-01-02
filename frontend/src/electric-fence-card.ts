/**
 * The dashboard card: recent failed logins on any dashboard. What a user may
 * see is decided by the integration; this only draws what it is sent.
 */
import { LitElement, css, html, nothing } from "lit";
import { subscribeCard } from "./api.ts";
import "./components/ef-flag.ts";
import { formatTime, reasonLabel, timeAgo } from "./format.ts";
import { scoreLevel } from "./score.ts";
import { strings } from "./strings.ts";
import { rowStyles } from "./styles.ts";
import { bdiText } from "./text.ts";
import type {
  CardEvent,
  CardItem,
  CardSnapshot,
  HomeAssistant,
  UnsubscribeFunc,
} from "./types.ts";

const TAG = "electric-fence-card";
const DEFAULT_MAX = 5;
const LIMIT = 50;
/** Times read "5 min. ago", so they are drawn again this often. */
const TICK_MS = 60_000;
const PANEL = "/electric-fence/activity?result=failed_or_blocked&range=7d";

interface CardConfig {
  type: string;
  title?: string;
  max?: number;
}

export class ElectricFenceCard extends LitElement {
  static override properties = {
    hass: { attribute: false },
    _config: { state: true },
    _data: { state: true },
    _problem: { state: true },
  };

  declare hass: HomeAssistant | undefined;
  declare _config: CardConfig | undefined;
  declare _data: CardSnapshot | undefined;
  /** Why there is nothing to show: an error code. */
  declare _problem: string;

  /** Goes up on every start and stop, so late answers are ignored. */
  private _run = 0;
  private _subscribed = false;
  private _unsub: UnsubscribeFunc | undefined;
  private _timer: ReturnType<typeof setInterval> | undefined;

  static override styles = [
    rowStyles,
    css`
      ha-card {
        display: block;
        padding: 16px;
        container-type: inline-size;
      }
      h2 {
        margin: 0;
        font-size: var(--ha-font-size-xl, 20px);
        font-weight: var(--ha-font-weight-normal, 400);
        line-height: 1.3;
        overflow-wrap: anywhere;
      }
      p {
        margin: 4px 0 0;
        color: var(--secondary-text-color);
      }
      ul {
        margin: 12px 0 0;
        padding: 0;
        list-style: none;
      }
      li {
        display: flex;
        align-items: center;
        gap: 12px;
        padding: 8px 0;
        border-top: 1px solid var(--divider-color);
      }
      .score {
        flex: none;
        box-sizing: border-box;
        width: 48px;
        padding: 4px 0;
        border: 2px solid var(--divider-color);
        border-radius: var(--ha-border-radius-md, 8px);
        text-align: center;
        line-height: 1.2;
      }
      .score.bad {
        border-color: var(--error-color);
      }
      .score.warn {
        border-color: var(--warning-color);
      }
      .score small {
        display: block;
        color: var(--secondary-text-color);
        font-size: 11px;
      }
      .what {
        flex: 1;
        min-width: 0;
        overflow-wrap: anywhere;
      }
      .what bdi {
        font-weight: var(--ha-font-weight-medium, 500);
      }
      .where bdi {
        font-weight: inherit;
      }
      .where,
      .when {
        color: var(--secondary-text-color);
        font-size: var(--ha-font-size-s, 12px);
      }
      ef-flag {
        margin-inline-end: 4px;
      }
      .when {
        flex: none;
        text-align: end;
      }
      .when span {
        display: block;
      }
      .more {
        display: block;
        padding-top: 12px;
        border-top: 1px solid var(--divider-color);
        color: var(--primary-color);
        text-align: center;
        text-decoration: none;
      }
      .more:focus-visible {
        outline: 2px solid var(--primary-color);
      }
      /* No room beside it: the time goes below, in line with the name. */
      @container (max-width: 300px) {
        li {
          flex-wrap: wrap;
          row-gap: 0;
        }
        .what {
          flex-basis: 60%;
        }
        .when {
          box-sizing: border-box;
          flex-basis: 100%;
          text-align: start;
        }
        .score ~ .when {
          padding-inline-start: 60px;
        }
        .when span {
          display: inline;
        }
        .when span + span::before {
          content: " · ";
        }
      }
    `,
  ];

  constructor() {
    super();
    this._problem = "";
  }

  static getStubConfig(): object {
    return {};
  }

  static getConfigForm() {
    return {
      schema: [
        { name: "title", selector: { text: {} } },
        {
          name: "max",
          selector: { number: { min: 1, max: LIMIT, mode: "box" } },
        },
      ],
      computeLabel: (field: { name: string }): string =>
        strings.card.fields[field.name] ?? field.name,
    };
  }

  setConfig(config: CardConfig): void {
    const max = config.max ?? DEFAULT_MAX;
    if (!Number.isInteger(max) || max < 1 || max > LIMIT) {
      throw new Error(strings.card.badMax);
    }
    this._config = config;
  }

  getCardSize(): number {
    return 5;
  }

  getGridOptions(): object {
    return { columns: 12, min_columns: 6 };
  }

  override connectedCallback(): void {
    super.connectedCallback();
    this._timer = setInterval(() => {
      // A card that lost its place (a restart, a new setting) asks again.
      void this._subscribe();
      this.requestUpdate();
    }, TICK_MS);
    void this._subscribe();
  }

  override disconnectedCallback(): void {
    super.disconnectedCallback();
    clearInterval(this._timer);
    this._run += 1;
    this._subscribed = false;
    const unsub = this._unsub;
    this._unsub = undefined;
    try {
      unsub?.();
    } catch {
      // The server may already have ended it.
    }
  }

  protected override willUpdate(changed: Map<PropertyKey, unknown>): void {
    // `hass` changes all the time; only the first one matters here.
    if (changed.has("hass") && changed.get("hass") === undefined) {
      void this._subscribe();
    }
  }

  private async _subscribe(): Promise<void> {
    if (this._subscribed || this.hass === undefined || !this.isConnected) {
      return;
    }
    this._subscribed = true;
    const run = ++this._run;
    try {
      const unsub = await subscribeCard(this.hass, (event) => {
        if (run === this._run) {
          this._onEvent(event);
        }
      });
      if (run === this._run) {
        this._unsub = unsub;
      } else {
        unsub();
      }
    } catch (err) {
      if (run === this._run) {
        this._lost(
          typeof err === "object" && err !== null && "code" in err
            ? String(err.code)
            : "",
        );
      }
    }
  }

  private _onEvent(event: CardEvent): void {
    if (event.type === "closed") {
      this._lost(event.reason);
      return;
    }
    this._problem = "";
    this._data = event;
  }

  /** Nothing of what was shown stays: the user may no longer see it. */
  private _lost(reason: string): void {
    this._run += 1;
    this._subscribed = false;
    this._unsub = undefined;
    this._data = undefined;
    this._problem = reason === "" ? "unknown" : reason;
  }

  private _score(item: CardItem) {
    const c = strings.card;
    const label = item.score === null ? c.noScore : c.scoreOf(item.score);
    return html`<span
      class="score ${item.score === null ? "" : scoreLevel(item.score)}"
      role="img"
      aria-label=${label}
      title=${label}
      >${item.score ?? "–"}<small>${c.score}</small></span
    >`;
  }

  private _row(item: CardItem, scores: boolean, hass: HomeAssistant) {
    const c = strings.card;
    const where = item.local
      ? strings.countryLocal
      : (item.country_code ?? strings.countryUnknown);
    return html`<li>
      ${scores ? this._score(item) : nothing}
      <div class="what">
        ${item.banned ? html`<span class="tag bad">${c.banned}</span>` : nothing}
        ${
          item.username === null
            ? reasonLabel(item.reason)
            : html`${c.tried} ${bdiText(item.username)}`
        }
        <div class="where">
          ${item.ip === null ? strings.unknownIp : bdiText(item.ip)} ·
          ${
            item.country_code === null
              ? nothing
              : html`<ef-flag .code=${item.country_code}></ef-flag>`
          }${where}
          ${item.reports ? html` · ${c.reports(item.reports)}` : nothing}
        </div>
      </div>
      <div class="when" title=${formatTime(item.ts, hass)}>
        <span>${timeAgo(item.ts, hass.locale.language)}</span>
        ${item.count > 1 ? html`<span>${c.times(item.count)}</span>` : nothing}
      </div>
    </li>`;
  }

  private _content(data: CardSnapshot, max: number, hass: HomeAssistant) {
    const c = strings.card;
    const items = data.items.slice(0, max);
    return html`<p>
        ${c.summary(data.failed_24h, data.addresses_24h)}${
          data.active_bans > 0 ? ` · ${c.bans(data.active_bans)}` : nothing
        }
      </p>
      ${
        items.length === 0
          ? nothing
          : html`<ul>
              ${items.map((item) => this._row(item, data.scores, hass))}
            </ul>`
      }
      ${
        data.admin
          ? html`<a class="more" href=${PANEL} @click=${this._open}
              >${c.more}</a
            >`
          : nothing
      }`;
  }

  /** Go there without loading the page again, as Home Assistant's links do. */
  private _open = (event: MouseEvent): void => {
    if (event.ctrlKey || event.metaKey || event.shiftKey) {
      return;
    }
    event.preventDefault();
    history.pushState(null, "", PANEL);
    window.dispatchEvent(
      new CustomEvent("location-changed", { detail: { replace: false } }),
    );
  };

  protected override render() {
    const { hass, _config: config, _data: data } = this;
    if (config === undefined || hass === undefined) {
      return nothing;
    }
    const c = strings.card;
    return html`<ha-card>
      <h2>${config.title ?? c.title}</h2>
      ${
        data !== undefined
          ? this._content(data, config.max ?? DEFAULT_MAX, hass)
          : html`<p>
              ${
                this._problem === ""
                  ? strings.loading
                  : (c.problems[this._problem] ?? c.problem)
              }
            </p>`
      }
    </ha-card>`;
  }
}

if (customElements.get(TAG) === undefined) {
  customElements.define(TAG, ElectricFenceCard);
  const w = window as Window & { customCards?: object[] };
  (w.customCards ??= []).push({
    type: TAG,
    name: strings.card.name,
    description: strings.card.description,
  });
}
