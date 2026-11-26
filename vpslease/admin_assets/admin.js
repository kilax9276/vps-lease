"use strict";

const byId = id => document.getElementById(id);
const project = byId("project");
const refresh = byId("refresh");
const operatingSystem = byId("catalog-os");
let catalogOptions = [];
const statusText = {
  requested: "Принята", allocating: "Выделяется", resource_ready: "Готова", ready: "Готова",
  preempted: "Вытеснена", failed: "Ошибка", deleting: "Удаляется", deleted: "Удалена", partial: "Частично готова",
};
const actions = {insert: "Создание VM", "delete-vm": "Удаление VM", "delete-disk": "Удаление диска"};
const operationState = {planned: "Запланирована", sending: "Отправляется", pending: "В работе", done: "Завершена", error: "Ошибка"};
const chargeNames = {disk: "Диск", ipv4: "IPv4", ipv6: "IPv6"};
const dateFormat = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "medium", timeStyle: "short", timeZone: "UTC",
});
const numberFormat = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 6});
const date = value => value ? `${dateFormat.format(new Date(value))} UTC` : "—";
const usd = value => value === null || value === undefined ? "Нет оценки" : `$${numberFormat.format(Number(value))}`;
function trafficCost(usage) {
  if (usage.estimated_usd != null) return usd(usage.estimated_usd);
  if (usage.upper_estimate_usd != null) return `${usd(usage.upper_estimate_usd)} по верхней ставке`;
  return usd(null);
}
const periodTotal = period => period.total_usd === null ? "Неполная оценка" : usd(period.total_usd);
const hours = value => `${numberFormat.format(value)} ч`;
function trafficSize(bytes) {
  if (bytes === null || bytes === undefined) return "Нет данных";
  for (const [unit, divisor] of [["GiB", 1024 ** 3], ["MiB", 1024 ** 2], ["KiB", 1024], ["байт", 1]]) {
    if (bytes >= divisor || divisor === 1) return `${numberFormat.format(bytes / divisor)} ${unit}`;
  }
}
const archiveSize = value => Number.isFinite(value) ? `${numberFormat.format(value)} байт` : null;
let pages = {leases: 1, groups: 1};
let activeRequest;

function element(tag, text, className) {
  const result = document.createElement(tag);
  if (text !== null && text !== undefined) result.textContent = text;
  if (className) result.className = className;
  return result;
}

function cell(primary, secondary, className) {
  const result = element("td", primary, className);
  if (secondary) result.append(element("span", secondary, "secondary"));
  return result;
}

function detail(parent, description, value) {
  if (!value) return;
  parent.append(element("dt", description), element("dd", value));
}

function description(primary, fill) {
  const details = element("details");
  const summary = element("summary", primary);
  const list = element("dl");
  fill(list);
  details.append(summary, list);
  return details;
}

function phaseCell(phase, subtitle) {
  const result = cell(null, null);
  result.append(element("span", statusText[phase] || phase, `phase ${phase}`));
  if (subtitle) result.append(element("span", subtitle, "secondary"));
  return result;
}

function row(...cells) {
  const result = element("tr");
  result.append(...cells);
  return result;
}

function table(id, items, width, message, builder) {
  const target = byId(id);
  if (items.length) {
    target.replaceChildren(...items.map(builder));
  } else {
    const empty = element("td", message, "empty");
    empty.colSpan = width;
    target.replaceChildren(row(empty));
  }
}

function leaseRow(lease) {
  const item = cell(null, null);
  item.append(description(lease.id, list => {
    detail(list, "Тестовый журнал", lease.journal);
    detail(list, "Комментарий", lease.comment);
    detail(list, "Профиль использования", lease.purpose);
    detail(list, "Группа", lease.group_id);
    detail(list, "Образ загрузочного диска", lease.image);
    const archive = lease.estimate?.image_transfer;
    detail(list, "Стартовый архив, ориентир", archiveSize(lease.archive_bytes) ?? archive?.basis);
    if (archive) {
      detail(list, "Историческая оценка источника архива", [usd(archive.amount), archive.source].filter(Boolean).join(" · "));
    }
    detail(list, "Числовой ID VM", lease.resource.instance_id);
    detail(list, "Числовой ID диска", lease.resource.disk_id);
    detail(list, "IPv4", lease.resource.addresses.ipv4);
    detail(list, "IPv6", lease.resource.addresses.ipv6);
    detail(list, "Оценка при создании", lease.hourly_usd !== null ? `${usd(lease.hourly_usd)}/ч` : null);
    chargeDetails(list, lease.estimate?.hourly || []);
    periodDetails(list, lease.estimate?.period);
    if (lease.traffic) {
      detail(list, "Получено из интернета", trafficSize(lease.traffic.ingress_bytes));
      detail(list, "Отправлено в интернет", trafficSize(lease.traffic.egress_bytes));
      detail(list, "Исходящий трафик за месяц", trafficCost(lease.traffic));
    }
    for (const op of lease.operations) {
      detail(list, actions[op.action] || op.action,
        [operationState[op.state] || op.state, op.operation || `requestId ${op.request_id}`].join(" · "));
    }
  }), element("span", lease.project, "secondary"));
  item.querySelector("summary").classList.add("mono");
  const issue = [lease.cleanup_pending ? "Очистка ожидается" : null, lease.error_code].filter(Boolean).join(" · ");
  const location = lease.resource.zone || lease.location.zone || lease.location.region || "—";
  const shape = [lease.machine_type, lease.market].filter(Boolean).join(" · ");
  const period = lease.estimate?.period;
  return row(item, phaseCell(lease.phase, issue), cell(location, lease.location.country, "mono"),
    cell(lease.comment || lease.template_id || "—", lease.comment ? [lease.template_id, shape].filter(Boolean).join(" · ") : shape, "lease-profile"),
    period ? cell(periodTotal(period), hours(period.duration_hours), "amount") : cell("—"),
    cell(lease.expires_at ? date(lease.expires_at) : (lease.purpose ? "Без таймера" : "—"), null, "nowrap"),
    cell(date(lease.updated_at), null, "nowrap"));
}

function groupRow(group) {
  const counts = Object.entries(group.members_by_phase);
  const participants = counts.reduce((sum, [, count]) => sum + count, 0);
  const breakdown = counts.map(([phase, count]) => `${statusText[phase] || phase} ${count}`).join(" · ");
  const period = group.period;
  return row(cell(group.id, group.project, "mono"), phaseCell(group.phase, null),
    cell(group.mode || "—", null, "mono"), cell(participants, breakdown),
    period ? cell(periodTotal(period), hours(period.duration_hours), "amount") : cell("—"),
    cell(date(group.updated_at), null, "nowrap"));
}

function projectRow(policy, provider) {
  const payment = provider === "simulator" ? "Симуляция" : policy.paid_enabled ? "Оплата разрешена" : "Оплата запрещена";
  return row(cell(policy.id, [policy.gcp_project, payment].filter(Boolean).join(" · ")),
    cell(`${policy.quota_used} / ${policy.quota}`, "Занято / лимит", "amount"),
    cell(usd(policy.max_hourly_usd), null, "amount"),
    cell(`До ${numberFormat.format(policy.max_hours)} ч`, policy.default_ttl_seconds
      ? `По умолчанию ${numberFormat.format(policy.default_ttl_seconds / 3600)} ч`
      : "Тестовые аренды ограничены по умолчанию"),
    cell([policy.markets.join(", "), policy.tiers.join(", ")].filter(Boolean).join(" · "),
      [...policy.regions, ...policy.templates].join(", ")));
}

function chargeDetails(list, charges) {
  let compute = 0;
  for (const charge of charges) {
    const name = charge.item === "compute" ? ["CPU", "RAM"][compute++] : chargeNames[charge.item] || charge.item;
    detail(list, name, [usd(charge.amount), charge.source, date(charge.observed_at)].join(" · "));
  }
}

function periodDetails(list, period) {
  if (!period) return;
  const traffic = period.charges.find(charge => charge.item === "traffic");
  const volume = period.egress_gib === null ? "Объём неизвестен" : `${numberFormat.format(period.egress_gib)} GiB`;
  detail(list, "Исходящий трафик по плану", [volume, usd(traffic.amount), traffic.source, date(traffic.observed_at)].join(" · "));
}

function optionRow(option) {
  const amount = cell(null, null, "amount");
  amount.append(description(usd(option.hourly_usd), list => {
    if (option.os_label) detail(list, "Операционная система", option.os_label);
    detail(list, "Образ загрузочного диска", option.image);
    detail(list, "Стартовый архив, ориентир", archiveSize(option.archive_bytes));
    chargeDetails(list, option.charges);
    if (option.egress) {
      const rate = option.egress.amount === undefined ? "Нет оценки" : `${usd(option.egress.amount)} / GiB`;
      detail(list, "Исходящий трафик", [rate, option.egress.source, date(option.egress.observed_at)].join(" · "));
    }
  }));
  const capacity = {unknown: "Проверяется при заказе", available: "Доступна", unavailable: "Недоступна"};
  const evidence = {full_path: "Полный цикл проверен", preflight: "Проверено на чтение"};
  return row(cell(`${option.geo.country} · ${option.geo.zone}`, option.subnet),
    cell(option.machine_type, [option.os_label, option.template_id, option.project].filter(Boolean).join(" · ")),
    cell(option.market, `${option.network.family} · ${option.network.tier.toUpperCase()}`),
    cell(capacity[option.capacity] || option.capacity, evidence[option.evidence]), amount);
}

function renderCatalog() {
  const selection = operatingSystem.value;
  const choices = new Map(catalogOptions.filter(option => option.os).map(option => [option.os, option.os_label]));
  const all = element("option", "Все ОС");
  all.value = "";
  const names = [...choices].sort((a, b) => a[1].localeCompare(b[1], "ru"));
  operatingSystem.replaceChildren(all, ...names.map(([id, name]) => {
    const option = element("option", name);
    option.value = id;
    return option;
  }));
  operatingSystem.value = choices.has(selection) ? selection : "";
  byId("catalog-os-label").hidden = choices.size === 0;
  const options = catalogOptions.filter(o => !operatingSystem.value || o.os === operatingSystem.value);
  byId("catalog-count").textContent = `${options.length} вариантов`;
  table("catalog-rows", options, 5, "Для проекта нет разрешённых вариантов.", optionRow);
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
    element("span", `${page.number} из ${count}`, "muted"), button("Далее", page.number + 1, page.number >= count));
}

function render(data) {
  const value = project.value;
  project.replaceChildren(element("option", "Все проекты"), ...data.projects_available.map(id => element("option", id)));
  project.options[0].value = "";
  project.value = value;
  const provider = data.provider.configured;
  const providerLabel = provider === "gce" ? "Google Compute Engine" : "Симулятор";
  const providerDetails = provider === "gce" ? (data.provider.paid_enabled ? "Платный режим настроен" : "Платный режим закрыт") : "Синтетические цены";
  const mismatch = provider !== data.provider.ledger ? "Режим журнала отличается от конфигурации" : null;
  byId("provider").textContent = [providerLabel, providerDetails, mismatch].filter(Boolean).join(" · ");
  for (const name of ["reserved", "cleanup", "leases", "groups"]) byId(`metric-${name}`).textContent = data.totals[name];
  byId("leases-count").textContent = data.lease_page.total;
  byId("groups-count").textContent = data.group_page.total;
  byId("catalog-note").textContent = "Оценка в час включает VM, диск и адреса. Исходящий интернет-трафик показан отдельно.";
  byId("traffic-summary").hidden = !data.traffic;
  if (data.traffic) {
    const usage = data.traffic;
    byId("traffic-month").textContent = usage.month;
    byId("traffic-in").textContent = trafficSize(usage.ingress_bytes);
    byId("traffic-out").textContent = trafficSize(usage.egress_bytes);
    byId("traffic-cost").textContent = trafficCost(usage);
    const coverage = usage.measured_through
      ? `Данные до ${date(usage.measured_through)}. Аренд с измерениями входящего ${usage.measured_ingress} из ${usage.leases}, исходящего ${usage.measured_egress} из ${usage.leases}.`
      : "Измерения Google Cloud Monitoring ещё недоступны.";
    byId("traffic-observed").textContent = usage.access_denied ? `${coverage} Cloud Monitoring вернул отказ доступа.` : coverage;
  }
  const testLeases = data.test_leases ?? [];
  const unavailable = data.test_ledgers_unavailable ?? 0;
  byId("test-leases").hidden = !testLeases.length && !unavailable;
  const testStatus = byId("test-leases-status");
  testStatus.hidden = !unavailable;
  testStatus.textContent = `Тестовых журналов недоступно: ${unavailable}`;
  table("test-lease-rows", testLeases, 7, "Нет доступных записей тестовых аренд.", leaseRow);
  table("lease-rows", data.lease_page.items, 7, "На этой странице пока нет аренд.", leaseRow);
  table("group-rows", data.group_page.items, 6, "На этой странице пока нет групп.", groupRow);
  table("project-rows", data.projects, 5, "Проекты не заданы.", p => projectRow(p, provider));
  catalogOptions = data.options;
  renderCatalog();
  paginate("leases", "lease-pagination", data.lease_page);
  paginate("groups", "group-pagination", data.group_page);
  byId("dashboard").hidden = false;
  byId("notice").textContent = `Снимок ${date(data.updated_at)} · Только чтение`;
}

async function load() {
  activeRequest?.abort();
  const request = new AbortController();
  activeRequest = request;
  refresh.disabled = true;
  const notice = byId("notice");
  notice.classList.remove("error");
  const query = new URLSearchParams(pages);
  if (project.value) query.set("project", project.value);
  try {
    const response = await fetch(`/lease-admin/api/overview?${query}`, {signal: request.signal, cache: "no-store"});
    if (!response.ok) throw new Error(response.status);
    render(await response.json());
  } catch (error) {
    if (error.name !== "AbortError") {
      notice.textContent = "Снимок недоступен. Повторите обновление или проверьте сеанс администратора.";
      notice.classList.add("error");
    }
  } finally {
    if (activeRequest === request) refresh.disabled = false;
  }
}

refresh.addEventListener("click", load);
operatingSystem.addEventListener("change", renderCatalog);
project.addEventListener("change", () => { pages = {leases: 1, groups: 1}; load(); });
load();
