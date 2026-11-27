"use strict";

const byId = id => document.getElementById(id);
const project = byId("project");
const monthInput = byId("month");
const refresh = byId("refresh");
const operatingSystem = byId("catalog-os");
const marketFilter = byId("catalog-market");
const countryFilter = byId("catalog-country");
const timeZone = "America/Los_Angeles";
const dateFormat = new Intl.DateTimeFormat("ru-RU", {dateStyle: "medium", timeStyle: "short", timeZone: "UTC"});
const monthFormat = new Intl.DateTimeFormat("ru-RU", {year: "numeric", month: "long", timeZone: "UTC"});
const dayFormat = new Intl.DateTimeFormat("ru-RU", {day: "numeric", month: "short", timeZone: "UTC"});
const completionFormat = new Intl.DateTimeFormat("ru-RU", {day: "numeric", month: "short", timeZone});
const numberFormat = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 6});
const moneyFormat = new Intl.NumberFormat("ru-RU", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const statusText = {
  requested: "Принята", allocating: "Выделяется", resource_ready: "Готова", ready: "Готова",
  preempted: "Вытеснена", failed: "Ошибка", deleting: "Удаляется", deleted: "Удалена", partial: "Частично готова",
};
const eventText = {
  requested: "Заявка принята", resource_ready: "VM готова", preempted: "Spot VM вытеснена",
  failed: "Ошибка аренды", deleted: "Ресурсы освобождены",
};
const marketText = {spot: "Spot", standard: "Обычная VM"};
const actions = {insert: "Создание VM", "delete-vm": "Удаление VM", "delete-disk": "Удаление диска"};
const operationState = {planned: "Запланирована", sending: "Отправляется", pending: "В работе", done: "Завершена", error: "Ошибка"};
const chargeNames = {disk: "Диск", ipv4: "IPv4", ipv6: "IPv6"};
const pagesByName = {overview: "Сейчас", history: "История", catalog: "Тарифы"};
const date = value => value ? dateFormat.format(new Date(value)) + " UTC" : "—";
const monthName = value => monthFormat.format(new Date(value + "-01T12:00:00Z"));
const dayName = value => dayFormat.format(new Date(value + "T12:00:00Z"));
const usd = value => value == null ? "Нет оценки" : "$" + numberFormat.format(Number(value));
const summaryUsd = value => Number(value) >= 0.01 ? "$" + moneyFormat.format(Number(value)) : usd(value);
const hours = value => numberFormat.format(value) + " ч";

let snapshot;
let view;
let historyReport = false;
let leaseTab = "work";
let pages = {leases: 1, groups: 1};
let activeRequest;
let requestedProject = new URLSearchParams(location.search).get("project") || "";

function currentMonth() {
  const parts = new Intl.DateTimeFormat("en", {year: "numeric", month: "2-digit", timeZone}).formatToParts();
  const month = Object.fromEntries(parts.map(part => [part.type, part.value]));
  return month.year + "-" + month.month;
}

function validMonth(value) {
  return /^(?:19[7-9][0-9]|[2-9][0-9]{3})-(?:0[1-9]|1[0-2])$/.test(value) && value <= currentMonth();
}

function stepMonth(offset) {
  const value = new Date(monthInput.value + "-01T12:00:00Z");
  value.setUTCMonth(value.getUTCMonth() + offset);
  selectMonth(value.toISOString().slice(0, 7));
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function setText(id, value) {
  byId(id).textContent = value;
}

function trafficSize(bytes) {
  if (bytes == null) return "Нет данных";
  for (const [name, unit] of [["GiB", 1024 ** 3], ["MiB", 1024 ** 2], ["KiB", 1024], ["байт", 1]]) {
    if (bytes >= unit || unit === 1) return numberFormat.format(bytes / unit) + " " + name;
  }
}

function trafficCost(usage) {
  if (usage.estimated_usd != null) return usd(usage.estimated_usd);
  if (usage.upper_estimate_usd != null) return usd(usage.upper_estimate_usd) + " по верхней ставке";
  return usd(null);
}

function detail(list, label, value) {
  if (value == null || value === "") return;
  const field = element("div");
  field.append(element("dt", label), element("dd", value));
  list.append(field);
}

function more(className, summary, fill) {
  const details = element("details", null, className);
  const list = element("dl", null, "detail-grid");
  details.append(summary, list);
  details.addEventListener("toggle", () => {
    if (details.open && !list.hasChildNodes()) fill(list);
  });
  return details;
}

function phase(phaseName) {
  return element("span", statusText[phaseName] || phaseName, "phase " + phaseName);
}

function pair(primary, secondary, className = "record-name") {
  const node = element("span", null, className);
  node.append(element("strong", primary));
  if (secondary) node.append(element("span", secondary, "secondary"));
  return node;
}

function list(id, items, empty, builder) {
  byId(id).replaceChildren(...(items.length ? items.map(builder) : [element("p", empty, "empty")]));
}

function chargeDetails(fields, charges) {
  let compute = 0;
  for (const charge of charges) {
    const name = charge.item === "compute" ? ["CPU", "RAM"][compute++] : chargeNames[charge.item] || charge.item;
    detail(fields, name, [usd(charge.amount), charge.source, date(charge.observed_at)].join(" · "));
  }
}

function periodDetails(fields, period) {
  if (!period) return;
  detail(fields, "Оценка за " + hours(period.duration_hours), usd(period.total_usd));
  const traffic = period.charges.find(charge => charge.item === "traffic");
  if (traffic) {
    const volume = period.egress_gib == null ? "Объём неизвестен" : numberFormat.format(period.egress_gib) + " GiB";
    detail(fields, "Исходящий трафик по плану", [volume, usd(traffic.amount), traffic.source].join(" · "));
  }
}

function leaseCard(lease) {
  const title = lease.comment || lease.template_id || lease.id;
  const location = lease.resource.zone || lease.location.zone || lease.location.region || "—";
  const context = [lease.machine_type, marketText[lease.market]].filter(Boolean).join(" · ");
  const plan = lease.estimate?.period;
  const summary = element("summary");
  const right = lease.phase === "deleted"
    ? pair(completionFormat.format(new Date(lease.updated_at)), "Освобождена", "record-amount")
    : pair(plan ? usd(plan.total_usd) : lease.hourly_usd == null ? "—" : usd(lease.hourly_usd) + "/ч",
      plan ? "По плану" : null, "record-amount amount");
  summary.append(pair(title, lease.project), phase(lease.phase), pair(location, context, "record-context"), right);
  return more("record", summary, fields => {
    detail(fields, "ID аренды", lease.id);
    detail(fields, "Комментарий", lease.comment);
    detail(fields, "Назначение и шаблон", [lease.purpose, lease.template_id].filter(Boolean).join(" · "));
    detail(fields, "Тестовый журнал", lease.journal);
    detail(fields, "Группа", lease.group_id);
    detail(fields, lease.phase === "deleted" ? "Освобождена" : "Обновлено", date(lease.updated_at));
    detail(fields, "Окончание аренды", lease.expires_at ? date(lease.expires_at) : "Без таймера");
    detail(fields, "Состояние очистки", lease.cleanup_pending ? "Очистка ожидается" : null);
    detail(fields, "Ошибка", lease.error_code);
    detail(fields, "Образ", lease.image);
    const archive = lease.estimate?.image_transfer;
    detail(fields, "Стартовый архив", lease.archive_bytes != null ? numberFormat.format(lease.archive_bytes) + " байт" : archive?.basis);
    if (archive) detail(fields, "Историческая оценка источника архива", [usd(archive.amount), archive.source].filter(Boolean).join(" · "));
    detail(fields, "Сеть", [lease.network.family, lease.network.tier?.toUpperCase()].filter(Boolean).join(" · "));
    detail(fields, "IPv4", lease.resource.addresses.ipv4);
    detail(fields, "IPv6", lease.resource.addresses.ipv6);
    detail(fields, "ID VM", lease.resource.instance_id);
    detail(fields, "ID диска", lease.resource.disk_id);
    detail(fields, "Почасовая оценка при создании", lease.hourly_usd == null ? null : usd(lease.hourly_usd) + "/ч");
    chargeDetails(fields, lease.estimate?.hourly || []);
    periodDetails(fields, plan);
    if (lease.traffic) {
      detail(fields, "Входящий за месяц", trafficSize(lease.traffic.ingress_bytes));
      detail(fields, "Исходящий за месяц", trafficSize(lease.traffic.egress_bytes));
      detail(fields, "Оценка исходящего", trafficCost(lease.traffic));
    }
    for (const op of lease.operations) {
      detail(fields, actions[op.action] || op.action, [operationState[op.state] || op.state, op.operation || op.request_id].join(" · "));
    }
  });
}

function groupCard(group) {
  const counts = Object.entries(group.members_by_phase);
  const total = counts.reduce((sum, [, count]) => sum + count, 0);
  const summary = element("summary");
  const right = group.completed_at
    ? pair(completionFormat.format(new Date(group.completed_at)), "Завершена", "record-amount")
    : pair(group.period ? usd(group.period.total_usd) : "—", group.period ? "По плану" : null, "record-amount amount");
  summary.append(pair(group.id.slice(0, 8), group.project), phase(group.phase), pair(total + " VM", null, "record-context"), right);
  return more("record", summary, fields => {
    detail(fields, "ID группы", group.id);
    detail(fields, "Режим", {partial: "Допускается частичная готовность", all_or_cleanup: "Очистить группу при сбое"}[group.mode] || group.mode);
    detail(fields, group.completed_at ? "Завершена" : "Обновлено", date(group.completed_at || group.updated_at));
    if (group.period) detail(fields, "Оценка за " + hours(group.period.duration_hours), usd(group.period.total_usd));
    for (const [state, count] of counts) detail(fields, statusText[state] || state, count);
  });
}

function policyCard(policy) {
  const summary = element("summary");
  summary.append(pair(policy.id, policy.gcp_project), element("span", policy.quota_used + " / " + policy.quota, "amount"),
    pair(usd(policy.max_hourly_usd) + "/ч", "Лимит", "record-context"),
    pair("До " + hours(policy.max_hours), null, "record-amount amount"));
  return more("record", summary, fields => {
    detail(fields, "Платный режим", policy.paid_enabled ? "Разрешён" : "Выключен");
    detail(fields, "Срок по умолчанию", policy.default_ttl_seconds ? hours(policy.default_ttl_seconds / 3600) : null);
    detail(fields, "Типы VM", policy.markets.map(market => marketText[market] || market).join(", "));
    detail(fields, "Сетевой тариф", policy.tiers.join(", "));
    detail(fields, "Регионы", policy.regions.join(", "));
    detail(fields, "Шаблоны", policy.templates.join(", "));
  });
}

function tariffCard(option) {
  const article = element("article", null, "panel tariff-card");
  const title = element("header", null, "tariff-head");
  title.append(element("h3", option.geo.country + " · " + option.geo.zone), phase(option.market === "spot" ? "Spot" : "Обычная"));
  const network = option.network.family.toUpperCase() + " · " + option.network.tier.toUpperCase() + " Tier";
  const capacity = {unknown: "Наличие при заказе", available: "Доступна", unavailable: "Недоступна"};
  const egress = option.egress?.amount == null ? "Нет ставки исходящего" : "Исходящий " + usd(option.egress.amount) + "/GiB";
  const summary = element("summary", "Состав тарифа");
  const details = more("tariff-detail", summary, fields => {
    detail(fields, "Проект", option.project);
    detail(fields, "Подсеть", option.subnet);
    detail(fields, "Шаблон", option.template_id);
    detail(fields, "Образ", option.image);
    detail(fields, "Стартовый архив", option.archive_bytes == null ? null : numberFormat.format(option.archive_bytes) + " байт");
    detail(fields, "Ёмкость", capacity[option.capacity]);
    detail(fields, "Проверка", {full_path: "Полный цикл", preflight: "Проверено на чтение"}[option.evidence]);
    chargeDetails(fields, option.charges);
    if (option.egress) detail(fields, "Ставка исходящего", [egress, option.egress.source, date(option.egress.observed_at)].join(" · "));
  });
  article.append(title, element("p", [option.machine_type, option.os_label].filter(Boolean).join(" · "), "muted"),
    element("p", usd(option.hourly_usd) + (option.hourly_usd == null ? "" : "/ч"), "tariff-price amount"),
    element("p", network, "muted"), element("p", egress, "muted"), details);
  return article;
}

function chart(activity) {
  const target = byId("activity-chart");
  const days = activity.days;
  const peak = Math.max(0, ...days.flatMap(day => [day.requested, day.deleted]));
  if (!peak) {
    target.replaceChildren(element("p", "За этот месяц заявок и освобождений нет.", "chart-empty"));
    return;
  }
  const plot = element("div", null, "chart-plot");
  for (const day of days) {
    const column = element("div", null, "chart-day");
    if (day.requested || day.deleted) {
      const label = dayName(day.day) + " · Заявки " + day.requested + " · Освобождения " + day.deleted;
      column.title = label;
      column.setAttribute("role", "img");
      column.setAttribute("aria-label", label);
      column.tabIndex = 0;
    } else {
      column.setAttribute("aria-hidden", "true");
    }
    for (const [name, count] of [["requested", day.requested], ["released", day.deleted]]) {
      const bar = element("span", null, "bar " + name);
      bar.style.height = (100 * count / peak) + "%";
      column.append(bar);
    }
    plot.append(column);
  }
  const dates = element("div", null, "chart-dates");
  const labels = new Set([days[0], days[Math.floor(days.length / 2)], days[days.length - 1]]);
  dates.append(...[...labels].map(day => element("span", dayName(day.day))));
  target.replaceChildren(plot, dates);
}

function renderCurrent(data) {
  const missing = data.test_ledgers_unavailable;
  const active = data.totals.reserved + data.current.test_reserved;
  setText("now-total", missing ? "≥" + active : active);
  setText("now-ready", data.current.ready);
  setText("now-progress", data.current.in_progress);
  setText("now-cleanup", data.totals.cleanup);
  setText("now-tests", missing ? "≥" + data.current.test_reserved : data.current.test_reserved);
  const warning = byId("current-ledger-warning");
  warning.hidden = !missing;
  warning.textContent = "Недоступно тестовых журналов: " + missing;
}

function renderReport(data) {
  const {period, traffic} = data;
  const price = period.resources;
  const testPrice = period.test_resources;
  const usage = traffic || {};
  setText("metric-requested", period.activity.totals.requested);
  setText("metric-deleted", period.activity.totals.deleted);
  setText("metric-resources", summaryUsd(price.usd));
  const coverage = price.estimated < price.leases ? "Неполная оценка" : "Оценка по журналу";
  setText("metric-resource-note", testPrice.leases ? coverage + " · Тесты " + usd(testPrice.usd) : coverage);
  setText("metric-egress", summaryUsd(usage.estimated_usd ?? usage.upper_estimate_usd));
  setText("metric-egress-note", usage.estimated_usd != null ? "Оценка с бесплатным объёмом" :
    usage.upper_estimate_usd != null ? "Оценка по верхней ставке" : "Нет оценки за период");
  setText("traffic-in", trafficSize(usage.ingress_bytes));
  setText("traffic-out", trafficSize(usage.egress_bytes));
  const observed = usage.measured_through ? "Замеры до " + date(usage.measured_through) +
    " · Исходящий: " + usage.measured_egress + " из " + usage.leases + " аренд" : "За этот месяц замеров нет.";
  setText("traffic-observed", usage.access_denied ? observed + " · Отказ Cloud Monitoring" : observed);
  setText("resource-coverage", "Рабочие ресурсы: оценено " + price.estimated + " из " + price.leases +
    ". Расчёт использует время операций и ставки при заказе. Счёт Google может отличаться.");
  setText("test-cost", testPrice.leases ? "Тестовые VM, диски и IP: " + usd(testPrice.usd) +
    " · оценено " + testPrice.estimated + " из " + testPrice.leases : "");
  byId("test-cost").hidden = !testPrice.leases;
  setText("egress-basis", "Трафик рабочего журнала. Верхняя ставка применяется до учёта бесплатного объёма.");
  setText("activity-period", monthName(period.month) + " · Google Billing");
  chart(period.activity);
  const events = byId("events");
  if (!period.activity.recent.length) {
    events.replaceChildren(element("li", "Событий за этот месяц нет.", "empty"));
  } else {
    events.replaceChildren(...period.activity.recent.map(event => {
      const line = element("li", null, "event");
      const name = element("span");
      name.append(element("span", eventText[event.phase], "event-label"),
        element("span", [event.owner, event.zone, event.comment || event.lease.slice(0, 8)].filter(Boolean).join(" · "), "secondary"));
      const dot = element("i", null, "event-dot " + event.phase);
      dot.setAttribute("aria-hidden", "true");
      line.append(dot, name, element("time", date(event.observed), "event-time"));
      return line;
    }));
  }
}

function paginate(kind, id, page) {
  const target = byId(id);
  const count = Math.max(1, Math.ceil(page.total / page.size));
  if (count === 1 && page.number === 1) {
    target.replaceChildren();
    return;
  }
  const button = (text, number, disabled) => {
    const control = element("button", text);
    control.type = "button";
    control.disabled = disabled;
    control.addEventListener("click", () => { pages[kind] = number; load(); });
    return control;
  };
  target.replaceChildren(button("Назад", page.number - 1, page.number <= 1),
    element("span", page.number + " из " + count, "muted"), button("Далее", page.number + 1, page.number >= count));
}

function renderLeases(data) {
  setText("work-count", data.lease_page.total);
  setText("test-count", data.test_leases.length);
  setText("groups-count", data.group_page.total);
  const warning = byId("test-leases-status");
  warning.hidden = !data.test_ledgers_unavailable;
  warning.textContent = "Тестовых журналов недоступно: " + data.test_ledgers_unavailable;
  const archive = view === "history";
  const empty = !data.lease_page.total && !data.test_leases.length && !data.group_page.total && !data.test_ledgers_unavailable;
  byId("lease-kind").hidden = empty;
  if (empty) selectLeaseTab("work");
  const emptyWork = archive ? "За этот месяц завершённых рабочих аренд нет." : "Рабочих аренд в работе нет.";
  const emptyAll = archive ? "За этот месяц завершённых аренд нет." : "Сейчас аренд в работе нет.";
  list("lease-rows", data.lease_page.items, empty ? emptyAll : emptyWork, leaseCard);
  list("test-lease-rows", data.test_leases, archive ? "За этот месяц завершённых тестов нет." : "Тестовых аренд в работе нет.", leaseCard);
  list("group-rows", data.group_page.items, archive ? "За этот месяц завершённых групп нет." : "Групп в работе нет.", groupCard);
  paginate("leases", "lease-pagination", data.lease_page);
  paginate("groups", "group-pagination", data.group_page);
}

function selectOptions(control, values, empty, selected) {
  const option = (value, label) => new Option(label, value);
  control.replaceChildren(option("", empty), ...values.map(([value, label]) => option(value, label)));
  control.value = values.some(([value]) => value === selected) ? selected : "";
}

function renderCatalog(data) {
  const systems = new Map(data.options.filter(option => option.os).map(option => [option.os, option.os_label || option.os]));
  const choices = [...systems].sort((a, b) => a[1].localeCompare(b[1], "ru"));
  selectOptions(operatingSystem, choices, "Все ОС", operatingSystem.value);
  byId("catalog-os-label").hidden = !choices.length;
  const countries = [...new Set(data.options.map(option => option.geo.country))].sort();
  selectOptions(countryFilter, countries.map(country => [country, country]), "Все страны", countryFilter.value);
  byId("catalog-country-label").hidden = countries.length < 2;
  const options = data.options.filter(option =>
    (!countryFilter.value || option.geo.country === countryFilter.value) &&
    (!operatingSystem.value || option.os === operatingSystem.value) &&
    (!marketFilter.value || option.market === marketFilter.value));
  options.sort((a, b) => (a.hourly_usd == null ? Infinity : Number(a.hourly_usd)) -
    (b.hourly_usd == null ? Infinity : Number(b.hourly_usd)));
  setText("catalog-count", "Конфигураций: " + options.length);
  list("catalog-rows", options, "Нет конфигураций для выбранных фильтров.", tariffCard);
  list("project-rows", data.projects, "У проекта нет действующей политики.", policyCard);
}

function updateSubtitle() {
  byId("page-subtitle").hidden = !view || view === "overview";
  setText("page-subtitle", view === "catalog" ? "Доступные конфигурации и текущие ставки" : monthName(monthInput.value));
}

function selectPage() {
  const hash = location.hash.slice(1);
  if (hash === "main" && view) return;
  if (hash === "groups") selectLeaseTab("groups");
  const previous = view;
  view = hash === "report" ? "history" : hash === "projects" ? "catalog" : Object.hasOwn(pagesByName, hash) ? hash : "overview";
  historyReport = hash === "report";
  setText("page-title", pagesByName[view]);
  byId("period-filter").hidden = view !== "history";
  byId("history-report").hidden = !historyReport;
  byId("leases").hidden = view === "catalog" || historyReport;
  byId("lease-title").hidden = view === "history";
  setText("lease-title", view === "history" ? "Завершённые за месяц" : "Текущие аренды");
  setText("month-label", historyReport ? "Месяц отчёта" : "Месяц завершения");
  updateSubtitle();
  for (const section of document.querySelectorAll("[data-view]")) section.hidden = section.id !== view;
  for (const link of document.querySelectorAll("[data-page]")) {
    if (link.dataset.page === view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  for (const link of document.querySelectorAll("[data-history-page]")) {
    if ((link.dataset.historyPage === "report") === historyReport) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (previous && (previous === "history") !== (view === "history")) {
    pages = {leases: 1, groups: 1};
    byId("dashboard").hidden = true;
    load();
  }
  window.scrollTo(0, 0);
}

function selectLeaseTab(tab) {
  leaseTab = tab;
  for (const button of document.querySelectorAll("[data-lease-tab]")) {
    button.setAttribute("aria-pressed", String(button.dataset.leaseTab === leaseTab));
  }
  for (const section of document.querySelectorAll("[data-lease-list]")) section.hidden = section.dataset.leaseList !== leaseTab;
}

function reflectFilters() {
  byId("previous-month").disabled = monthInput.value === monthInput.min;
  byId("next-month").disabled = monthInput.value >= monthInput.max;
  const query = new URLSearchParams({month: monthInput.value});
  if (requestedProject) query.set("project", requestedProject);
  history.replaceState(null, "", "?" + query + location.hash);
  updateSubtitle();
}

function selectMonth(value) {
  if (!validMonth(value)) {
    monthInput.value = snapshot?.period.month || currentMonth();
    return;
  }
  monthInput.value = value;
  pages = {leases: 1, groups: 1};
  byId("dashboard").hidden = true;
  reflectFilters();
  load();
}

function render(data) {
  snapshot = data;
  selectOptions(project, data.projects_available.map(name => [name, name]), "Все проекты", requestedProject);
  const provider = data.provider.configured === "gce" ? "Google Compute Engine" : "Симулятор";
  setText("provider", provider);
  renderCurrent(data);
  if (view === "history") renderReport(data);
  renderLeases(data);
  renderCatalog(data);
  byId("dashboard").hidden = false;
  setText("notice", "Обновлено " + date(data.updated_at));
}

async function load() {
  activeRequest?.abort();
  const request = new AbortController();
  activeRequest = request;
  refresh.disabled = true;
  const notice = byId("notice");
  notice.classList.remove("error");
  setText("notice", "Загрузка данных…");
  const query = new URLSearchParams({...pages, view: view === "history" ? "history" : "current"});
  if (view === "history") query.set("month", monthInput.value);
  if (requestedProject) query.set("project", requestedProject);
  try {
    const response = await fetch("/lease-admin/api/overview?" + query, {signal: request.signal, cache: "no-store"});
    if (response.status === 400 && requestedProject && !snapshot) {
      requestedProject = "";
      reflectFilters();
      return load();
    }
    if (!response.ok) throw new Error(response.status);
    const data = await response.json();
    if (activeRequest === request) render(data);
  } catch (error) {
    if (activeRequest === request && error.name !== "AbortError") {
      notice.textContent = "Данные не обновились. Проверьте подключение и повторите запрос.";
      notice.classList.add("error");
      byId("dashboard").hidden = true;
    }
  } finally {
    if (activeRequest === request) refresh.disabled = false;
  }
}

const initialMonth = new URLSearchParams(location.search).get("month");
monthInput.max = currentMonth();
monthInput.value = validMonth(initialMonth || "") ? initialMonth : currentMonth();
refresh.addEventListener("click", () => {
  monthInput.max = currentMonth();
  reflectFilters();
  load();
});
monthInput.addEventListener("change", () => selectMonth(monthInput.value));
byId("previous-month").addEventListener("click", () => stepMonth(-1));
byId("next-month").addEventListener("click", () => stepMonth(1));
for (const control of [operatingSystem, marketFilter, countryFilter]) {
  control.addEventListener("change", () => { if (snapshot) renderCatalog(snapshot); });
}
project.addEventListener("change", () => {
  requestedProject = project.value;
  pages = {leases: 1, groups: 1};
  reflectFilters();
  load();
});
for (const button of document.querySelectorAll("[data-lease-tab]")) {
  button.addEventListener("click", () => selectLeaseTab(button.dataset.leaseTab));
}
for (const link of document.querySelectorAll("[data-page], [data-history-page], .brand")) {
  link.addEventListener("click", event => {
    if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (link.hash !== location.hash) history.pushState(null, "", location.search + link.hash);
    selectPage();
  });
}
window.addEventListener("hashchange", selectPage);
window.addEventListener("popstate", selectPage);
reflectFilters();
selectPage();
load();
