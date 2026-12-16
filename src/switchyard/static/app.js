const ui = {
  banner: document.getElementById("banner"),
  live: document.getElementById("live"),
  auto: document.getElementById("auto"),
  statEvents: document.getElementById("stat-events"),
  statDelivered: document.getElementById("stat-delivered"),
  statPending: document.getElementById("stat-pending"),
  statDead: document.getElementById("stat-dead"),
  routesBody: document.getElementById("routes-body"),
  eventsBody: document.getElementById("events-body"),
  deliveriesBody: document.getElementById("deliveries-body"),
  dlqBody: document.getElementById("dlq-body"),
  dlqReason: document.getElementById("dlq-reason"),
  deliveryStatus: document.getElementById("delivery-status"),
  drawer: document.getElementById("drawer"),
  drawerTitle: document.getElementById("drawer-title"),
  drawerBody: document.getElementById("drawer-body"),
  drawerStatus: document.getElementById("drawer-status"),
  drawerClose: document.getElementById("drawer-close"),
  replay: document.getElementById("replay"),
  lookupForm: document.getElementById("lookup-form"),
  lookupQuery: document.getElementById("lookup-query"),
  lookupResults: document.getElementById("lookup-results"),
  statRejected: document.getElementById("stat-rejected"),
  themeToggle: document.getElementById("theme-toggle"),
  themeColor: document.getElementById("theme-color")
};

let currentDeadLetter = null;
let refreshTimer = null;
let detailRequest = 0;
let dashboardRequest = 0;
let deliveryRequest = 0;
let lookupOffset = 0;
let lookupText = "";
let drawerTriggerKey = null;

const pageRegions = document.querySelectorAll(".masthead, .shell, .footer");

function cell(text, className) {
  const td = document.createElement("td");
  if (className) td.className = className;
  td.textContent = text === null || text === undefined ? "" : String(text);
  return td;
}

function pill(text, kind) {
  const span = document.createElement("span");
  span.className = "pill " + kind;
  span.textContent = text;
  return span;
}

function relative(epoch) {
  if (!epoch) return "never";
  const seconds = Math.round(Date.now() / 1000 - Number(epoch));
  if (seconds < 5) return "just now";
  if (seconds < 60) return seconds + "s ago";
  if (seconds < 3600) return Math.round(seconds / 60) + "m ago";
  if (seconds < 86400) return Math.round(seconds / 3600) + "h ago";
  return Math.round(seconds / 86400) + "d ago";
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  try {
    localStorage.setItem("switchyard.theme", theme);
  } catch (error) {}
  const day = theme === "day";
  if (ui.themeColor) ui.themeColor.content = day ? "#D8CDB7" : "#030705";
  if (ui.themeToggle) {
    ui.themeToggle.setAttribute("aria-pressed", day ? "true" : "false");
    ui.themeToggle.setAttribute(
      "aria-label",
      day ? "Switch to night theme" : "Switch to day theme"
    );
  }
}

function wireTheme() {
  if (!ui.themeToggle) return;
  ui.themeToggle.addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "day" ? "night" : "day";
    applyTheme(next);
  });
  applyTheme(document.documentElement.dataset.theme === "day" ? "day" : "night");
}

wireTheme();

function plural(count, singular) {
  return count + " " + singular + (count === 1 ? "" : "s");
}

function showBanner(message) {
  if (!message) {
    ui.banner.hidden = true;
    ui.banner.textContent = "";
    return;
  }
  ui.banner.hidden = false;
  ui.banner.textContent = message;
}

async function getJSON(url, options) {
  const response = await fetch(url, options);
  if (!response.ok) {
    let detail = "HTTP " + response.status;
    try {
      const problem = await response.json();
      if (problem.detail) detail = String(problem.detail);
    } catch (ignored) {}
    throw new Error(detail);
  }
  return response.json();
}

function renderStats(stats) {
  ui.statEvents.textContent = stats.events;
  ui.statDelivered.textContent = stats.deliveries.delivered || 0;
  ui.statPending.textContent = stats.deliveries.pending || 0;
  ui.statDead.textContent = stats.dead_letters;
  ui.statRejected.textContent = (stats.rejections && stats.rejections.total) || 0;
}

function renderRoutes(routes) {
  ui.routesBody.replaceChildren();
  if (!routes.length) {
    ui.routesBody.appendChild(
      Object.assign(document.createElement("tr"), {
        innerHTML: '<td colspan="4" class="empty">No routes configured.</td>'
      })
    );
    return;
  }
  routes.forEach((route) => {
    const row = document.createElement("tr");
    row.appendChild(cell(route.id, "mono"));
    row.appendChild(cell(route.event, "mono"));
    row.appendChild(cell(route.destination, "mono"));
    const assayCell = document.createElement("td");
    assayCell.appendChild(
      route.validates_with_assay ? pill("assay", "assay") : document.createTextNode("-")
    );
    row.appendChild(assayCell);
    ui.routesBody.appendChild(row);
  });
}

function renderEvents(events) {
  ui.eventsBody.replaceChildren();
  if (!events.length) {
    const row = document.createElement("tr");
    const td = cell("No events yet. Send a signed webhook.", "empty");
    td.colSpan = 6;
    row.appendChild(td);
    ui.eventsBody.appendChild(row);
    return;
  }
  events.forEach((event) => {
    const row = document.createElement("tr");
    row.appendChild(cell(event.id, "mono"));
    row.appendChild(cell(event.event, "mono"));
    row.appendChild(cell(event.delivery, "mono"));
    row.appendChild(cell(relative(event.received_at)));
    row.appendChild(cell(event.routes, "mono"));
    const status = document.createElement("td");
    const counts = document.createElement("div");
    counts.className = "counts";
    if (event.delivered) counts.appendChild(pill(event.delivered + " delivered", "delivered"));
    if (event.pending) counts.appendChild(pill(event.pending + " pending", "pending"));
    if (event.dead) counts.appendChild(pill(event.dead + " dead", "dead"));
    if (!event.routes) counts.appendChild(document.createTextNode("no route"));
    status.appendChild(counts);
    row.appendChild(status);
    ui.eventsBody.appendChild(row);
  });
}

function renderDeliveries(deliveries) {
  ui.deliveriesBody.replaceChildren();
  if (!deliveries.length) {
    const row = document.createElement("tr");
    const td = cell("No deliveries for this filter.", "empty");
    td.colSpan = 6;
    row.appendChild(td);
    ui.deliveriesBody.appendChild(row);
    return;
  }
  deliveries.forEach((delivery) => {
    const row = document.createElement("tr");
    row.appendChild(cell(delivery.id, "mono"));
    row.appendChild(cell(delivery.event, "mono"));
    row.appendChild(cell(delivery.route_id, "mono"));
    const status = document.createElement("td");
    status.appendChild(pill(delivery.status, delivery.status));
    row.appendChild(status);
    row.appendChild(cell(delivery.attempts, "mono"));
    row.appendChild(cell(delivery.last_error || "-", "mono"));
    ui.deliveriesBody.appendChild(row);
  });
}

function renderDlq(letters) {
  const focusedKey =
    document.activeElement && ui.dlqBody.contains(document.activeElement)
      ? document.activeElement.dataset.rowKey
      : null;
  ui.dlqBody.replaceChildren();
  if (!letters.length) {
    const row = document.createElement("tr");
    const td = cell("No dead letters. Nothing is stuck.", "empty");
    td.colSpan = 6;
    row.appendChild(td);
    ui.dlqBody.appendChild(row);
    return;
  }
  letters.forEach((letter) => {
    const row = document.createElement("tr");
    row.className = "clickable";
    row.tabIndex = 0;
    row.dataset.rowKey = "dlq-" + letter.id;
    const activate = () => openDeadLetter(letter.id, row.dataset.rowKey);
    row.addEventListener("click", activate);
    row.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        activate();
      }
    });
    row.appendChild(cell(letter.id, "mono"));
    row.appendChild(cell(letter.reason, "mono"));
    row.appendChild(cell(letter.route_id, "mono"));
    row.appendChild(cell(letter.event_id, "mono"));
    row.appendChild(cell(relative(letter.created_at)));
    const groups = Number(letter.group_count || 0);
    const errors = Number(letter.error_count || 0);
    const summary = letter.group_count === undefined
      ? "none"
      : (groups ? plural(groups, "group") + ", " : "") + plural(errors, "error");
    row.appendChild(cell(summary, "mono"));
    ui.dlqBody.appendChild(row);
  });
  if (focusedKey) {
    const replacement = ui.dlqBody.querySelector(
      '[data-row-key="' + CSS.escape(focusedKey) + '"]'
    );
    if (replacement) replacement.focus({ preventScroll: true });
  }
}

async function loadDeliveries() {
  const sequence = ++deliveryRequest;
  const status = ui.deliveryStatus.value;
  const query = status ? "?status=" + encodeURIComponent(status) : "";
  const data = await getJSON("/ui/deliveries" + query);
  if (sequence !== deliveryRequest) return;
  renderDeliveries(data.deliveries);
}

async function loadAll() {
  const sequence = ++dashboardRequest;
  const reason = ui.dlqReason.value;
  try {
    const [stats, routes, events, dlq] = await Promise.all([
      getJSON("/ui/stats"),
      getJSON("/ui/routes"),
      getJSON("/ui/events"),
      getJSON("/dlq?limit=50" + (reason ? "&reason=" + encodeURIComponent(reason) : ""))
    ]);
    if (sequence !== dashboardRequest) return;
    renderStats(stats);
    renderRoutes(routes.routes);
    renderEvents(events.events);
    renderDlq(dlq.dead_letters);
    await loadDeliveries();
    if (sequence === dashboardRequest) showBanner("");
  } catch (error) {
    if (sequence === dashboardRequest) showBanner("Could not refresh: " + error.message);
  }
}

async function loadLookup(offset = 0) {
  if (!lookupText) {
    ui.lookupResults.replaceChildren();
    return;
  }
  try {
    const data = await getJSON(
      "/ui/lookup?q=" +
        encodeURIComponent(lookupText) +
        "&limit=20&offset=" +
        Math.max(0, offset)
    );
    lookupOffset = data.offset;
    renderLookup(data);
  } catch (error) {
    showBanner("Could not look up: " + error.message);
  }
}

function lookupItem(text, actionLabel, action) {
  const row = document.createElement("div");
  row.className = "lookup-row";
  const label = document.createElement("span");
  label.textContent = text;
  row.appendChild(label);
  if (actionLabel && action) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "link";
    button.textContent = actionLabel;
    button.addEventListener("click", action);
    row.appendChild(button);
  }
  return row;
}

function lookupSection(title, rows) {
  const section = document.createElement("div");
  section.className = "lookup-section";
  const heading = document.createElement("h3");
  heading.textContent = title;
  section.appendChild(heading);
  if (!rows.length) {
    const note = document.createElement("p");
    note.className = "subtle";
    note.textContent = "No matches.";
    section.appendChild(note);
  } else {
    rows.forEach((row) => section.appendChild(row));
  }
  return section;
}

function renderLookup(data) {
  ui.lookupResults.replaceChildren();
  const eventRows = data.events.map((event) =>
    lookupItem(
      "Event #" +
        event.id +
        " · " +
        event.event +
        " · " +
        event.delivery +
        " · " +
        relative(event.received_at)
    )
  );
  const deliveryRows = data.deliveries.map((delivery) =>
    lookupItem(
      "Delivery #" +
        delivery.id +
        " · " +
        delivery.delivery +
        " · " +
        delivery.route_id +
        " · " +
        delivery.status +
        " · " +
        delivery.attempts +
        " attempts",
      "Resend",
      () => resendDeliveryById(delivery.id)
    )
  );
  const deadRows = data.dead_letters.map((letter) =>
    lookupItem(
      "Dead letter #" +
        letter.id +
        " · " +
        letter.reason +
        " · " +
        letter.route_id +
        " · event " +
        letter.event_id +
        " · " +
        (letter.attempts || 0) +
        " attempts",
      "Open",
      () => openDeadLetter(letter.id)
    )
  );
  ui.lookupResults.appendChild(lookupSection("Events", eventRows));
  ui.lookupResults.appendChild(lookupSection("Deliveries", deliveryRows));
  ui.lookupResults.appendChild(lookupSection("Dead letters", deadRows));
  const more =
    data.offset > 0 ||
    data.has_more.events ||
    data.has_more.deliveries ||
    data.has_more.dead_letters;
  if (more) {
    const pager = document.createElement("div");
    pager.className = "lookup-pager";
    if (data.offset > 0) {
      const previous = document.createElement("button");
      previous.type = "button";
      previous.className = "link";
      previous.textContent = "Previous";
      previous.addEventListener("click", () => loadLookup(Math.max(0, data.offset - data.limit)));
      pager.appendChild(previous);
    }
    if (data.has_more.events || data.has_more.deliveries || data.has_more.dead_letters) {
      const next = document.createElement("button");
      next.type = "button";
      next.className = "link";
      next.textContent = "Next";
      next.addEventListener("click", () => loadLookup(data.offset + data.limit));
      pager.appendChild(next);
    }
    ui.lookupResults.appendChild(pager);
  }
}

async function resendDeliveryById(deliveryId) {
  if (!window.confirm("Resend delivery #" + deliveryId + "?")) return;
  try {
    const result = await getJSON("/deliveries/" + deliveryId + "/resend", {
      method: "POST",
      headers: { "X-Requested-With": "switchyard" }
    });
    showBanner("Queued as delivery #" + result.delivery_id + ".");
    await loadLookup(lookupOffset);
  } catch (error) {
    showBanner("Could not resend: " + error.message);
  }
}

function metaItem(term, value) {
  const box = document.createElement("div");
  const dt = document.createElement("dt");
  dt.textContent = term;
  const dd = document.createElement("dd");
  dd.textContent = value === null || value === undefined ? "-" : String(value);
  box.append(dt, dd);
  return box;
}

function reportSection(report) {
  const section = document.createElement("section");
  if (!report) {
    const note = document.createElement("p");
    note.className = "subtle";
    note.textContent = "No Assay report. This was a delivery or route failure.";
    section.appendChild(note);
    return section;
  }
  const heading = document.createElement("h3");
  heading.textContent = "Assay report";
  section.appendChild(heading);
  const groups = report.groups || [];
  if (!groups.length) {
    const note = document.createElement("p");
    note.className = "subtle";
    note.textContent = "The report has no groups.";
    section.appendChild(note);
    return section;
  }
  groups.forEach((group) => {
    const card = document.createElement("div");
    card.className = "report-group";
    const path = document.createElement("div");
    path.className = "path";
    path.textContent = group.path;
    card.appendChild(path);
    const message = document.createElement("p");
    message.textContent = group.message;
    card.appendChild(message);
    if (group.hint) {
      const hint = document.createElement("p");
      hint.className = "hint";
      hint.textContent = "hint: " + group.hint;
      card.appendChild(hint);
    }
    if (group.sample_values && group.sample_values.length) {
      const samples = document.createElement("p");
      samples.className = "samples";
      samples.textContent = "e.g. " + group.sample_values.join(", ");
      card.appendChild(samples);
    }
    section.appendChild(card);
  });
  return section;
}

function replaySection(replays) {
  const section = document.createElement("section");
  const heading = document.createElement("h3");
  heading.textContent = "Replay history";
  section.appendChild(heading);
  if (!replays || !replays.length) {
    const note = document.createElement("p");
    note.className = "subtle";
    note.textContent = "This dead letter has not been replayed.";
    section.appendChild(note);
    return section;
  }
  const list = document.createElement("ul");
  list.className = "replay-history";
  replays.forEach((row) => {
    const item = document.createElement("li");
    item.textContent =
      "Delivery #" +
      row.delivery_id +
      " · " +
      (row.status || "queued") +
      (row.attempts ? " · " + row.attempts + " attempts" : "") +
      " · " +
      new Date(row.created_at * 1000).toLocaleString();
    list.appendChild(item);
  });
  section.appendChild(list);
  return section;
}

function preBlock(title, text) {
  const section = document.createElement("section");
  const heading = document.createElement("h3");
  heading.textContent = title;
  const pre = document.createElement("pre");
  pre.textContent = text;
  section.append(heading, pre);
  return section;
}

async function openDeadLetter(id, triggerKey = null) {
  const requestId = ++detailRequest;
  drawerTriggerKey = triggerKey;
  currentDeadLetter = null;
  ui.drawer.hidden = false;
  for (const region of pageRegions) region.inert = true;
  ui.drawerTitle.textContent = "Dead letter #" + id;
  ui.drawerBody.replaceChildren();
  ui.drawerStatus.textContent = "Loading...";
  ui.replay.disabled = true;
  ui.drawerClose.focus();
  try {
    const letter = await getJSON("/dlq/" + id);
    if (requestId !== detailRequest) return;
    currentDeadLetter = letter;
    const meta = document.createElement("dl");
    meta.className = "meta";
    meta.append(
      metaItem("Reason", letter.reason),
      metaItem("Error", letter.error || "none"),
      metaItem("Attempts", letter.attempts ?? 0),
      metaItem("Route", letter.route_id),
      metaItem("Event", letter.event_id),
      metaItem("Destination", letter.destination),
      metaItem("Created", new Date(letter.created_at * 1000).toLocaleString())
    );
    ui.drawerBody.appendChild(meta);
    ui.drawerBody.appendChild(reportSection(letter.report));
    ui.drawerBody.appendChild(replaySection(letter.replays));
    ui.drawerBody.appendChild(preBlock("Delivery body", letter.body));
    ui.drawerBody.appendChild(preBlock("Original payload", letter.payload));
    ui.drawerStatus.textContent = "";
    ui.replay.disabled = false;
  } catch (error) {
    if (requestId !== detailRequest) return;
    ui.drawerStatus.textContent = "Could not load: " + error.message;
  }
}

function closeDrawer() {
  detailRequest += 1;
  ui.drawer.hidden = true;
  for (const region of pageRegions) region.inert = false;
  currentDeadLetter = null;
  ui.replay.disabled = false;
  ui.drawerStatus.textContent = "";
  if (drawerTriggerKey) {
    const row = ui.dlqBody.querySelector(
      '[data-row-key="' + CSS.escape(drawerTriggerKey) + '"]'
    );
    if (row) row.focus({ preventScroll: true });
    drawerTriggerKey = null;
  }
}

async function replay() {
  if (!currentDeadLetter) return;
  if (
    !window.confirm(
      "Replay dead letter #" +
        currentDeadLetter.id +
        " to " +
        currentDeadLetter.destination +
        "?"
    )
  ) {
    return;
  }
  ui.replay.disabled = true;
  ui.drawerStatus.textContent = "Replaying...";
  try {
    const result = await getJSON("/dlq/" + currentDeadLetter.id + "/replay", {
      method: "POST",
      headers: { "X-Requested-With": "switchyard" }
    });
    ui.drawerStatus.textContent =
      "Queued as delivery #" + result.delivery_id + ". Re-validated before sending.";
    await loadAll();
  } catch (error) {
    ui.drawerStatus.textContent = "Replay failed: " + error.message;
    ui.replay.disabled = false;
  }
}

function schedule() {
  if (refreshTimer) clearInterval(refreshTimer);
  refreshTimer = setInterval(() => {
    const active = ui.auto.checked;
    ui.live.classList.toggle("paused", !active);
    ui.live.textContent = active ? "live" : "paused";
    if (active && ui.drawer.hidden) loadAll();
  }, 5000);
}

ui.auto.addEventListener("change", () => {
  ui.live.classList.toggle("paused", !ui.auto.checked);
  ui.live.textContent = ui.auto.checked ? "live" : "paused";
  if (ui.auto.checked) loadAll();
});

ui.deliveryStatus.addEventListener("change", () => {
  loadDeliveries().catch((error) => showBanner("Could not load deliveries: " + error.message));
});

ui.dlqReason.addEventListener("change", () => {
  loadAll();
});

ui.drawerClose.addEventListener("click", closeDrawer);
ui.replay.addEventListener("click", replay);
ui.lookupForm.addEventListener("submit", (event) => {
  event.preventDefault();
  lookupText = ui.lookupQuery.value.trim();
  lookupOffset = 0;
  loadLookup(0);
});
document.addEventListener("keydown", (event) => {
  if (ui.drawer.hidden) return;
  if (event.key === "Escape") {
    closeDrawer();
    return;
  }
  if (event.key !== "Tab") return;
  const focusable = Array.from(
    ui.drawer.querySelectorAll(
      "button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), " +
        "textarea:not([disabled]), [tabindex]:not([tabindex='-1'])"
    )
  ).filter((item) => item.offsetParent !== null);
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
});

loadAll().then(() => {
  const dead = new URLSearchParams(window.location.search).get("dead");
  if (dead) openDeadLetter(Number(dead));
});
schedule();
