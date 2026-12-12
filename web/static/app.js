const weightLabels = {
  margin: "Margin",
  velocity: "Velocity",
  liquidity: "Liquidity",
  turnover: "Turnover",
  depth_competition: "Depth / competition",
  floor_safety: "Floor safety",
  time_of_day: "Time of day",
  momentum: "Momentum",
};

const state = {
  data: null,
  view: null,
  side: "ALL",
  basket: null,
  sort: "score",
  direction: "desc",
  query: "",
  dirty: false,
  editRevision: 0,
  saving: false,
  refreshing: false,
};

const byId = (id) => document.getElementById(id);
const form = byId("settings-form");
const saveButton = byId("save-button");
const settingsMessage = byId("settings-message");
const refreshButton = byId("refresh-button");
const connection = byId("connection");
const errorBanner = byId("error-banner");
const rows = byId("opportunity-rows");
const emptyState = byId("empty-state");
const searchInput = byId("item-search");
const basketTabs = byId("basket-tabs");
const principalField = byId("principal-field");
const principalInput = byId("principal-input");
const sortButtons = document.querySelectorAll(".sort-button");
const unlimitedInput = form.elements.unlimited_capital;
const maxCapitalInput = form.elements.max_capital_per_item;

function buildWeightFields() {
  const container = byId("weight-fields");
  for (const [key, label] of Object.entries(weightLabels)) {
    const wrapper = document.createElement("label");
    const text = document.createElement("span");
    const input = document.createElement("input");
    text.textContent = label;
    input.type = "number";
    input.name = `weight_${key}`;
    input.min = "0";
    input.max = "100";
    input.step = "0.1";
    input.inputMode = "decimal";
    input.required = true;
    input.addEventListener("input", () => {
      markDirty();
      updateWeightTotal();
    });
    wrapper.append(text, input);
    container.append(wrapper);
  }
}

function markDirty() {
  state.dirty = true;
  state.editRevision += 1;
  saveButton.disabled = state.saving;
  settingsMessage.textContent = "";
  settingsMessage.className = "settings-message";
}

function updateWeightTotal() {
  const total = Object.keys(weightLabels).reduce((sum, key) => {
    const value = Number(form.elements[`weight_${key}`].value);
    return sum + (Number.isFinite(value) ? value : 0);
  }, 0);
  const output = byId("weight-total");
  output.textContent = `${Math.round(total)}%`;
  output.classList.toggle("invalid", Math.abs(total - 100) > 0.05);
  return total;
}

function populateConfig(config, force = false) {
  if (!config || (state.dirty && !force)) return;
  for (const key of ["poll_interval_seconds", "display_top_n"]) {
    form.elements[key].value = config.app[key];
  }
  for (const key of [
    "min_volume_24h",
    "min_net_profit_per_unit",
    "min_score",
  ]) {
    form.elements[key].value = config.market[key];
  }
  form.elements.min_flip_roi_pct.value = (config.market.min_flip_roi_pct * 100).toFixed(2);
  form.elements.min_roi_pct.value = config.market.min_roi_pct * 100;
  form.elements.max_spread_pct.value = config.market.max_spread_pct * 100;
  unlimitedInput.checked = config.market.max_capital_per_item === null;
  maxCapitalInput.disabled = unlimitedInput.checked;
  maxCapitalInput.required = !unlimitedInput.checked;
  maxCapitalInput.value = unlimitedInput.checked ? "" : config.market.max_capital_per_item;
  for (const key of Object.keys(weightLabels)) {
    form.elements[`weight_${key}`].value = Number((config.weights[key] * 100).toFixed(4));
  }
  updateWeightTotal();
  state.dirty = false;
  saveButton.disabled = true;
}

function collectConfig() {
  const market = {};
  for (const key of [
    "min_volume_24h",
    "min_net_profit_per_unit",
    "min_score",
  ]) {
    market[key] = Number(form.elements[key].value);
  }
  market.min_flip_roi_pct = Number(form.elements.min_flip_roi_pct.value) / 100;
  market.min_roi_pct = Number(form.elements.min_roi_pct.value) / 100;
  market.max_spread_pct = Number(form.elements.max_spread_pct.value) / 100;
  market.max_capital_per_item = unlimitedInput.checked ? null : Number(maxCapitalInput.value);
  const weights = {};
  for (const key of Object.keys(weightLabels)) {
    weights[key] = Number(form.elements[`weight_${key}`].value) / 100;
  }
  return {
    app: {
      poll_interval_seconds: Number(form.elements.poll_interval_seconds.value),
      display_top_n: Number(form.elements.display_top_n.value),
    },
    market,
    weights,
  };
}

function normalizeWeights() {
  const keys = Object.keys(weightLabels);
  const values = keys.map((key) => Math.max(0, Number(form.elements[`weight_${key}`].value) || 0));
  const total = values.reduce((sum, value) => sum + value, 0);
  const normalized = total > 0 ? values.map((value) => (value / total) * 100) : keys.map(() => 100 / keys.length);
  let allocated = 0;
  keys.forEach((key, index) => {
    const value = index === keys.length - 1 ? 100 - allocated : Math.round(normalized[index] * 100) / 100;
    form.elements[`weight_${key}`].value = value;
    allocated += value;
  });
  markDirty();
  updateWeightTotal();
}

function formatCoins(value) {
  if (!Number.isFinite(value)) return "—";
  const absolute = Math.abs(value);
  if (absolute >= 1_000_000_000) return `${Math.round(value / 1_000_000_000)}B`;
  if (absolute >= 1_000_000) return `${Math.round(value / 1_000_000)}M`;
  if (absolute >= 1_000) return `${Math.round(value / 1_000)}K`;
  return Math.round(value).toLocaleString();
}

function formatPrice(value) {
  if (!Number.isFinite(value)) return "—";
  return new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 }).format(value);
}

function formatPercent(value) {
  if (!Number.isFinite(value)) return "—";
  return `${Math.round(value * 100)}%`;
}

function formatDuration(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  if (seconds >= 3600) {
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.round((seconds % 3600) / 60);
    return minutes ? `${hours}h ${minutes}m` : `${hours}h`;
  }
  if (seconds >= 60) return `${Math.round(seconds / 60)}m`;
  return `${Math.max(1, Math.round(seconds))}s`;
}

function humanizeWarning(value) {
  return value
    .split("_")
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

function scoreClass(value) {
  if (value >= 70) return "score-high";
  if (value >= 45) return "score-mid";
  return "score-low";
}

function updateSortHeaders() {
  sortButtons.forEach((button) => {
    const active = button.dataset.sort === state.sort;
    const header = button.closest("th");
    const arrow = button.querySelector(".sort-arrow");
    header.setAttribute("aria-sort", active ? (state.direction === "asc" ? "ascending" : "descending") : "none");
    button.classList.toggle("active", active);
    arrow.textContent = active ? (state.direction === "asc" ? "↑" : "↓") : "↕";
  });
}

function renderStatus(status, serverTime) {
  byId("market-items").textContent = status.market_items.toLocaleString();
  byId("eligible-items").textContent = status.eligible_items.toLocaleString();
  byId("warming-items").textContent = `${status.warming_items.toLocaleString()} / ${status.market_items.toLocaleString()}`;
  byId("market-eta").textContent = status.baseline === "ready"
    ? "Ready"
    : status.baseline === "waiting"
      ? "Waiting for first poll"
      : `~${formatDuration(status.eta_seconds)}`;
  const serverMs = Date.parse(serverTime || "");
  const ageSeconds = Number.isFinite(status.source_age_seconds) && Number.isFinite(serverMs)
    ? status.source_age_seconds + (Date.now() - serverMs) / 1000
    : status.source_age_seconds;
  byId("snapshot-age").textContent = formatDuration(ageSeconds);
  byId("decision-engine").textContent = status.decisions;
  byId("results-subtitle").textContent = status.state === "waiting"
    ? "Waiting for the first market snapshot."
    : `${status.eligible_items.toLocaleString()} eligible items across ${status.market_items.toLocaleString()} products. Updated ${new Date(status.last_poll_at).toLocaleTimeString()}.`;
  errorBanner.hidden = !status.error;
  errorBanner.textContent = status.error ? `Latest poll failed: ${status.error}. Showing the last successful results.` : "";
  connection.dataset.state = status.error ? "error" : status.state === "live" ? "live" : "connecting";
  connection.textContent = status.error ? "Poll error" : status.state === "live" ? "Live" : "Connecting";
}

function renderOpportunities(data) {
  const source = state.side === "BUY" ? data.buy : state.side === "SELL" ? data.sell : data.recommendations;
  const query = state.query.trim().toLowerCase();
  const filtered = source.filter((item) => {
    const matchesSide = state.side === "ALL" || item.side === state.side;
    const matchesQuery = !query || item.display_name.toLowerCase().includes(query) || item.item_id.toLowerCase().includes(query);
    return matchesSide && matchesQuery;
  });
  rows.replaceChildren();
  const fragment = document.createDocumentFragment();
  const trackedIds = new Set(data.tracked_ids || []);
  for (const item of filtered) {
    const tracked = trackedIds.has(item.item_id);
    const tr = document.createElement("tr");
    if (tracked) tr.className = "is-tracked";
    const starCell = document.createElement("td");
    starCell.className = "star-cell";
    const star = document.createElement("button");
    star.type = "button";
    star.className = `star-button${tracked ? " is-on" : ""}`;
    star.setAttribute("aria-pressed", String(tracked));
    star.title = tracked ? "Stop tracking" : "Track this item";
    star.textContent = tracked ? "★" : "☆";
    star.addEventListener("click", (event) => {
      event.stopPropagation();
      toggleTracked(item.item_id, !tracked);
    });
    starCell.append(star);
    const itemCell = document.createElement("td");
    const name = document.createElement("span");
    name.className = "item-name";
    name.textContent = item.display_name;
    itemCell.append(name);
    if (item.warnings.length) {
      const warning = document.createElement("span");
      warning.className = "item-warning";
      warning.textContent = humanizeWarning(item.warnings[0]);
      warning.title = item.warnings.map(humanizeWarning).join(", ");
      itemCell.append(warning);
    }

    const sideCell = document.createElement("td");
    const side = document.createElement("span");
    side.className = `badge ${item.side === "BUY" ? "badge-buy" : "badge-sell"}`;
    side.textContent = item.side;
    sideCell.append(side);

    const scoreCell = document.createElement("td");
    scoreCell.className = `numeric score ${scoreClass(item.score)}`;
    scoreCell.textContent = Math.round(item.score);

    const qtyCell = document.createElement("td");
    qtyCell.className = "numeric";
    qtyCell.textContent = item.target_units.toLocaleString();

    const entryCell = document.createElement("td");
    entryCell.className = "numeric";
    entryCell.textContent = formatPrice(item.best_bid);

    const exitCell = document.createElement("td");
    exitCell.className = "numeric";
    exitCell.textContent = formatPrice(item.best_ask);

    const capitalCell = document.createElement("td");
    capitalCell.className = "numeric";
    capitalCell.textContent = formatCoins(item.capital_used);

    const profitCell = document.createElement("td");
    profitCell.className = "numeric profit";
    profitCell.textContent = formatCoins(item.net_profit_per_flip);

    const roiCell = document.createElement("td");
    roiCell.className = "numeric";
    roiCell.textContent = formatPercent(item.roi_pct);

    const fillCell = document.createElement("td");
    fillCell.className = "numeric";
    fillCell.textContent = formatDuration(item.turnover_minutes);

    const safetyCell = document.createElement("td");
    safetyCell.className = `safety-${item.liquidity_rating.toLowerCase()}`;
    safetyCell.textContent = item.liquidity_rating;

    tr.append(starCell, itemCell, sideCell, scoreCell, qtyCell, entryCell, exitCell, capitalCell, profitCell, roiCell, fillCell, safetyCell);
    fragment.append(tr);
  }
  rows.append(fragment);

  const waiting = data.status.state === "waiting";
  emptyState.hidden = filtered.length > 0;
  emptyState.querySelector("strong").textContent = waiting
    ? "Waiting for the first market snapshot."
    : query
      ? "No items match this search."
      : "No eligible flips match these thresholds.";
  emptyState.querySelector("span").textContent = waiting
    ? "Live opportunities will appear after the first successful poll."
    : query
      ? "Try a different item name or clear the search."
      : "Lower the minimum profit, volume, ROI, or spread limit in Parameters.";
  updateTableHint();
}

function updateTableHint() {
  const tableWrap = document.querySelector(".table-wrap");
  byId("table-hint").hidden = tableWrap.scrollWidth <= tableWrap.clientWidth;
}

function renderRankList(id, items) {
  const list = byId(id);
  list.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("li");
    empty.className = "rank-empty";
    empty.textContent = "No eligible items yet.";
    list.append(empty);
    return;
  }
  items.forEach((item, index) => {
    const li = document.createElement("li");
    const number = document.createElement("span");
    number.className = "rank-number";
    number.textContent = String(index + 1).padStart(2, "0");
    const copy = document.createElement("span");
    copy.className = "rank-copy";
    const name = document.createElement("strong");
    name.textContent = item.display_name;
    const meta = document.createElement("span");
    meta.textContent = `Net ${formatCoins(item.net_profit_per_flip)} · ${formatDuration(item.turnover_minutes)}`;
    copy.append(name, meta);
    const score = document.createElement("span");
    score.className = "rank-score";
    score.textContent = Math.round(item.score);
    li.append(number, copy, score);
    list.append(li);
  });
}

function renderAlerts(alerts) {
  const list = byId("alert-list");
  list.replaceChildren();
  const entries = alerts.length ? alerts : ["No outbid/undercut alerts this session."];
  for (const alert of entries) {
    const li = document.createElement("li");
    li.textContent = alert;
    list.append(li);
  }
}

function renderTracked(data) {
  const items = data.tracked || [];
  const strip = byId("tracked-strip");
  const list = byId("tracked-list");
  list.replaceChildren();
  if (!items.length) {
    strip.hidden = true;
    return;
  }
  strip.hidden = false;
  for (const item of items) {
    const li = document.createElement("li");
    li.className = "tracked-chip";
    const name = document.createElement("span");
    name.className = "tracked-name";
    name.textContent = item.display_name;
    const meta = document.createElement("span");
    meta.className = "tracked-meta";
    const status = item.eligible ? "" : " · not eligible";
    meta.textContent = `${item.side} ${formatPrice(item.best_bid)} · ${Math.round(item.score)}${status}`;
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "tracked-remove";
    remove.title = "Stop tracking";
    remove.setAttribute("aria-label", `Stop tracking ${item.display_name}`);
    remove.textContent = "×";
    remove.addEventListener("click", () => toggleTracked(item.item_id, false));
    li.append(name, meta, remove);
    list.append(li);
  }
}

async function toggleTracked(itemId, tracked) {
  try {
    const response = await fetch("/api/tracked", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ item_id: itemId, tracked }),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || `Request failed (${response.status})`);
    await refresh();
  } catch (error) {
    showToast(`Could not update tracked items: ${error.message}`, true);
  }
}

function renderBaskets(data) {
  const baskets = data.baskets || {};
  const names = Object.keys(baskets);
  basketTabs.replaceChildren();
  if (!names.length) {
    basketTabs.hidden = true;
    principalField.hidden = true;
    return;
  }
  basketTabs.hidden = false;
  for (const name of names) {
    const basket = baskets[name];
    const button = document.createElement("button");
    button.type = "button";
    button.className = "basket-tab";
    button.setAttribute("role", "tab");
    button.setAttribute("aria-pressed", String(name === state.basket));
    button.textContent = `${basket.label}${basket.horizon ? ` · ${basket.horizon}` : ""}`;
    const count = document.createElement("span");
    count.className = "basket-count";
    count.textContent = basket.eligible_items.toLocaleString();
    button.append(count);
    button.addEventListener("click", () => {
      state.basket = name;
      if (state.data) render(state.data);
    });
    basketTabs.append(button);
  }
  const active = baskets[state.basket];
  const subtitle = byId("results-subtitle");
  if (active && subtitle && data.status.state === "live") {
    const updated = data.status.last_poll_at
      ? new Date(data.status.last_poll_at).toLocaleTimeString()
      : "—";
    subtitle.textContent =
      `${active.eligible_items.toLocaleString()} eligible on the ${active.label.toLowerCase()} board` +
      `${active.horizon ? ` (${active.horizon})` : ""} across ${data.status.market_items.toLocaleString()} products. ` +
      `Updated ${updated}.`;
  }
  // Keep the headline count honest about the board that is actually on screen.
  if (active) {
    byId("eligible-items").textContent = active.eligible_items.toLocaleString();
    principalField.hidden = false;
    if (document.activeElement !== principalInput) {
      principalInput.value = Math.round(active.principal);
    }
  }
}

function activeBasket(data) {
  const baskets = data.baskets || {};
  const names = Object.keys(baskets);
  if (!names.length) return null;
  if (!state.basket || !baskets[state.basket]) {
    state.basket = baskets[data.default_basket] ? data.default_basket : names[0];
  }
  return baskets[state.basket];
}

function render(data) {
  renderStatus(data.status, data.server_time);
  const basket = activeBasket(data);
  renderBaskets(data);
  const view = basket
    ? { ...data, buy: basket.buy, sell: basket.sell, recommendations: basket.recommendations }
    : data;
  state.view = view;
  renderOpportunities(view);
  renderRankList("buy-list", view.buy);
  renderRankList("sell-list", view.sell);
  renderTracked(data);
  renderAlerts(data.alerts);
  populateConfig(data.config);
}

async function refresh() {
  if (state.refreshing) return;
  state.refreshing = true;
  refreshButton.disabled = true;
  sortButtons.forEach((button) => {
    button.disabled = true;
  });
  refreshButton.textContent = "Refreshing…";
  try {
    const endpoint = `/api/state?sort=${encodeURIComponent(state.sort)}&direction=${state.direction}`;
    const response = await fetch(endpoint, { cache: "no-store" });
    if (!response.ok) throw new Error(`Dashboard API returned ${response.status}`);
    state.data = await response.json();
    render(state.data);
  } catch (error) {
    connection.dataset.state = "error";
    connection.textContent = "Disconnected";
    errorBanner.hidden = false;
    errorBanner.textContent = `Could not refresh dashboard: ${error.message}`;
  } finally {
    state.refreshing = false;
    refreshButton.disabled = false;
    sortButtons.forEach((button) => {
      button.disabled = false;
    });
    refreshButton.textContent = "Refresh";
  }
}

async function savePrincipal(basketName, value) {
  try {
    const response = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ baskets: { [basketName]: { principal: value } } }),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || `Save failed (${response.status})`);
    showToast(`${basketName} principal set to ${formatCoins(value)}`);
    await refresh();
  } catch (error) {
    showToast(`Could not save principal: ${error.message}`, true);
  }
}

function showToast(message, isError = false) {
  const toast = byId("toast");
  toast.textContent = message;
  toast.className = `toast${isError ? " error" : ""}`;
  toast.hidden = false;
  window.clearTimeout(showToast.timeout);
  showToast.timeout = window.setTimeout(() => {
    toast.hidden = true;
  }, 4200);
}

form.addEventListener("input", markDirty);
form.addEventListener("change", markDirty);
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!form.reportValidity() || state.saving) return;
  if (Math.abs(updateWeightTotal() - 100) > 0.05) {
    settingsMessage.textContent = "Scoring weights must total 100%. Use Normalize to fix them.";
    settingsMessage.className = "settings-message error";
    return;
  }
  const submittedRevision = state.editRevision;
  state.saving = true;
  saveButton.disabled = true;
  saveButton.textContent = "Saving…";
  settingsMessage.textContent = "Validating and saving…";
  settingsMessage.className = "settings-message";
  try {
    const response = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(collectConfig()),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || payload.detail || `Save failed (${response.status})`);
    if (state.editRevision === submittedRevision) {
      populateConfig(payload.config, true);
      settingsMessage.textContent = "Saved and applied. Changes persist after restart.";
      settingsMessage.className = "settings-message success";
    } else {
      settingsMessage.textContent = "Saved and applied. Newer edits are still unsaved.";
      settingsMessage.className = "settings-message";
    }
    showToast("Parameters saved and applied.");
    await refresh();
  } catch (error) {
    settingsMessage.textContent = error.message;
    settingsMessage.className = "settings-message error";
    showToast(error.message, true);
  } finally {
    state.saving = false;
    saveButton.disabled = !state.dirty;
    saveButton.textContent = "Save";
  }
});

unlimitedInput.addEventListener("change", () => {
  maxCapitalInput.disabled = unlimitedInput.checked;
  maxCapitalInput.required = !unlimitedInput.checked;
});

byId("normalize-button").addEventListener("click", normalizeWeights);
refreshButton.addEventListener("click", refresh);
principalInput.addEventListener("change", () => {
  const value = Math.round(Number(principalInput.value));
  if (!Number.isFinite(value) || value < 1) {
    showToast("Principal must be a positive number", true);
    return;
  }
  if (state.basket) savePrincipal(state.basket, value);
});
principalInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    principalInput.blur();
  }
});
searchInput.addEventListener("input", () => {
  state.query = searchInput.value;
  if (state.view) renderOpportunities(state.view);
});
sortButtons.forEach((button) => {
  button.addEventListener("click", () => {
    const key = button.dataset.sort;
    if (state.sort === key) {
      state.direction = state.direction === "asc" ? "desc" : "asc";
    } else {
      state.sort = key;
      state.direction = ["item", "side", "safety"].includes(key) ? "asc" : "desc";
    }
    updateSortHeaders();
    refresh();
  });
});
document.querySelectorAll("[data-side]").forEach((button) => {
  button.addEventListener("click", () => {
    state.side = button.dataset.side;
    document.querySelectorAll("[data-side]").forEach((candidate) => {
      candidate.setAttribute("aria-pressed", String(candidate === button));
    });
    if (state.view) renderOpportunities(state.view);
  });
});
window.addEventListener("resize", updateTableHint);
window.addEventListener("beforeunload", (event) => {
  if (!state.dirty) return;
  event.preventDefault();
  event.returnValue = "";
});

buildWeightFields();
updateSortHeaders();
refresh();
window.setInterval(refresh, 2000);
