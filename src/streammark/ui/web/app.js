"use strict";

const state = {
  snapshot: null,
  searchTimer: null,
  refreshTimer: null,
  toastTimer: null,
};

const routes = {
  transmissao: { title: "Transmissão", eyebrow: "VISÃO GERAL" },
  biblioteca: { title: "Biblioteca", eyebrow: "SEUS MOMENTOS" },
  configuracoes: { title: "Configurações", eyebrow: "PREFERÊNCIAS" },
  detalhe: { title: "Momentos registrados", eyebrow: "BIBLIOTECA" },
};

const byId = (id) => document.getElementById(id);
let lastNotice;
let snapshotSequence = 0;
let editingMarker;
let twitchFlow = 0;
let twitchConnected = false;
let preferenceWrites = Promise.resolve();
let detectedSteamApp = null;
const exportSelection = new Set();
let selectionMode = false;
let detailMomentIds = [];
let pendingDeletion = [];
let deletingMoments = false;

const captureMessages = {
  steam_achievement_saved: "Conquista Steam registrada.",
  saved: "Momento salvo.", obs_unavailable: "OBS indisponível.",
  not_streaming: "Nenhuma transmissão ativa.", obs_reconnecting: "OBS em reconexão.",
  persistence_failed: "Falha ao salvar o momento.", internal_error: "Falha na captura.",
  queue_full: "Fila de captura cheia.", stopped: "Captura indisponível.",
  hotkey_error: "Não foi possível registrar o atalho global.",
  settings_error: "Configurações indisponíveis. Foram carregados os padrões.",
};

function desktopAction(action, payload = {}) {
  return api(`/api/actions/${action}`, {
    method: "POST",
    headers: { "X-StreamMark-Request": "desktop", "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

function download(content, type, extension) {
  const url = URL.createObjectURL(new Blob([content], { type }));
  const link = element("a");
  link.href = url;
  link.download = `streammark-momentos.${extension}`;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 60000);
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function formatDuration(milliseconds) {
  const totalSeconds = Math.max(0, Math.floor((milliseconds || 0) / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  return [hours, minutes, seconds].map((value) => String(value).padStart(2, "0")).join(":");
}

function formatDate(value, options = {}) {
  if (!value) return "Sem registro";
  return new Intl.DateTimeFormat("pt-BR", {
    day: "2-digit",
    month: options.long ? "long" : "short",
    year: "numeric",
    hour: options.dateOnly ? undefined : "2-digit",
    minute: options.dateOnly ? undefined : "2-digit",
    second: !options.dateOnly && options.seconds ? "2-digit" : undefined,
  }).format(new Date(value));
}

function plural(count, singular, multiple) {
  return `${count} ${count === 1 ? singular : multiple}`;
}

function statusLabel(service, status) {
  const serviceName = { obs: "OBS", twitch: "Twitch", steam: "Steam" }[service];
  const ending = service === "obs" ? "o" : "a";
  const labels = {
    connected: `${serviceName} conectad${ending}`,
    connecting: "Conectando…",
    backoff: "Reconectando…",
    stale: "Cache desatualizado",
    auth_required: "Twitch: autorizar",
    keyring_unavailable: "Twitch: cofre indisponível",
    disconnected: `${serviceName} desconectad${ending}`,
  };
  return labels[status] || labels.disconnected;
}

function setConnection(id, service, status) {
  const target = byId(id);
  target.classList.toggle("is-connected", status === "connected");
  const warning = ["connecting", "backoff", "stale", "auth_required", "keyring_unavailable"];
  target.classList.toggle("is-warning", warning.includes(status));
  target.lastChild.textContent = statusLabel(service, status);
}

const steamCoverRequests = new Map();

function coverNode(url, name, className = "game-cover-placeholder", steamAppId = null) {
  const placeholder = element("div", className);
  placeholder.append(element("span", "", (name || "?").slice(0, 1).toUpperCase()));
  const twitchCover = url?.replaceAll("{width}", "285").replaceAll("{height}", "380");
  const steamCover = steamAppId
    ? `https://cdn.cloudflare.steamstatic.com/steam/apps/${steamAppId}/library_600x900.jpg`
    : null;
  if (!twitchCover && !steamCover) return placeholder;

  const image = document.createElement("img");
  image.alt = `Capa de ${name}`;
  image.loading = "lazy";
  image.referrerPolicy = "no-referrer";
  let triedSteamCover = !twitchCover || !steamCover;
  let triedStore = !steamAppId;
  image.addEventListener("error", async () => {
    if (!triedSteamCover) {
      triedSteamCover = true;
      image.src = steamCover;
      return;
    }
    if (!triedStore) {
      triedStore = true;
      if (!steamCoverRequests.has(steamAppId)) {
        steamCoverRequests.set(steamAppId, api(`/api/steam-cover/${steamAppId}`)
          .then(({ url }) => url)
          .catch(() => {
            setTimeout(() => steamCoverRequests.delete(steamAppId), 60000);
            return null;
          }));
      }
      const storeCover = await steamCoverRequests.get(steamAppId);
      if (storeCover) {
        image.src = storeCover;
        return;
      }
    }
    image.replaceWith(placeholder);
  });
  image.src = twitchCover || steamCover;
  return image;
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    signal: AbortSignal.timeout(15000),
    headers: { Accept: "application/json", ...(options.headers || {}) },
    cache: "no-store",
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error || `Falha HTTP ${response.status}`);
  return payload;
}

async function loadSnapshot(search = "") {
  const sequence = ++snapshotSequence;
  byId("refresh-button").classList.add("is-spinning");
  try {
    const suffix = search ? `?search=${encodeURIComponent(search)}` : "";
    const snapshot = await api(`/api/snapshot${suffix}`);
    if (sequence === snapshotSequence) {
      state.snapshot = snapshot;
      renderSnapshot(snapshot);
    }
  } catch (error) {
    if (sequence === snapshotSequence) showToast(`Não foi possível atualizar: ${error.message}`, true);
  } finally {
    if (sequence === snapshotSequence) {
      byId("refresh-button").classList.remove("is-spinning");
      byId("loading-screen").classList.add("is-hidden");
    }
  }
}

function renderSnapshot(snapshot) {
  const notice = snapshot.notification;
  if (notice && notice.id !== lastNotice) {
    lastNotice = notice.id;
    if (captureMessages[notice.status]) {
      showToast(captureMessages[notice.status], notice.status !== "saved");
    }
    if (["saved", "steam_achievement_saved"].includes(notice.status)) {
      const [route, identifier] = window.location.hash.slice(1).split("/");
      if (["jogo", "live"].includes(route)) openDetail(route, identifier);
    }
  }
  byId("app-version").textContent = `${snapshot.app.name} ${snapshot.app.version}`;
  setConnection("obs-status", "obs", snapshot.connections.obs);
  setConnection("twitch-status", "twitch", snapshot.connections.twitch);
  setConnection("steam-status", "steam", snapshot.connections.steam);

  renderTransmission(snapshot.stream);
  renderLibrary(snapshot.library);
}

function renderTransmission(stream) {
  const game = stream.game;
  const tracking = byId("steam-tracking-status");
  const mapping = byId("steam-link-current-game");
  tracking.hidden = !stream.steam_automatic;
  mapping.hidden = !stream.steam_automatic || !game || Boolean(stream.steam_app_id);
  if (game) mapping.href = `#jogo/${game.id}`;
  if (!stream.steam_app_id && game) {
    tracking.textContent = "O StreamMark tenta vincular o jogo aberto na Steam. Se os títulos forem diferentes ou a atividade estiver oculta, confirme o vínculo manualmente.";
  } else if (!stream.active) {
    tracking.textContent = "Conquistas Steam em espera. Inicie a transmissão no OBS.";
  } else if (!game) {
    tracking.textContent = "Conquistas Steam em espera. Selecione o jogo nas Configurações.";
  } else {
    const activity = stream.steam_tracking;
    const status = activity?.checked_at
      ? `Última consulta Steam bem-sucedida em ${formatDate(activity.checked_at)}.`
      : "Aguardando a primeira consulta Steam bem-sucedida para este jogo.";
    const saved = activity?.last_detected_at
      ? ` Última conquista registrada em ${formatDate(activity.last_detected_at)} (${formatDuration(activity.last_duration_ms)} na transmissão).`
      : "";
    tracking.textContent = status + saved;
  }
  const active = Boolean(stream.active);
  byId("live-badge").classList.toggle("is-live", active);
  byId("live-badge").lastChild.textContent = active ? "AO VIVO" : "OFFLINE";
  byId("session-label").textContent = stream.started_at
    ? `Sessão iniciada em ${formatDate(stream.started_at)}`
    : "Nenhuma transmissão ativa";
  byId("current-game").textContent = game ? game.name : active ? "Jogo não identificado" : "Pronto para a próxima live";
  byId("current-description").textContent = active
    ? "Use o botão ou o atalho global para guardar este instante."
    : "Conecte o OBS para começar a marcar os melhores momentos.";
  byId("stream-duration").textContent = formatDuration(stream.duration_ms);
  byId("hotkey-label").textContent = stream.hotkey;
  const captureButton = byId("capture-button");
  captureButton.disabled = !stream.can_capture;
  captureButton.querySelector("small").textContent = stream.can_capture
    ? "Salva somente após confirmação"
    : "Disponível durante a transmissão";

  const cover = byId("current-cover");
  cover.replaceChildren();
  if (game) cover.append(coverNode(game.cover_url, game.name, "cover-placeholder", stream.steam_app_id));
  else {
    const placeholder = element("div", "cover-placeholder");
    placeholder.append(element("span", "", "—"));
    cover.append(placeholder);
  }

  byId("session-count").textContent = plural(stream.moment_count, "registro", "registros");
  const moments = byId("session-moments");
  moments.replaceChildren();
  if (!stream.moments.length) {
    const empty = element("div", "empty-state compact-empty");
    const icon = element("span", "empty-icon", "+");
    const copy = element("div");
    copy.append(element("strong", "", "Nenhum momento nesta sessão"));
    copy.append(element("p", "", "Os registros confirmados aparecerão aqui automaticamente."));
    empty.append(icon, copy);
    moments.append(empty);
    return;
  }
  stream.moments.slice(0, 8).forEach((moment) => moments.append(momentRow(moment, moment.game_name)));
}

function momentRow(moment, gameName) {
  const row = element("div", "moment-row");
  row.append(element("span", "moment-time", formatDuration(moment.obs_duration_ms)));
  const copy = element("div", "moment-copy");
  copy.append(element("strong", "", moment.note || gameName || "Jogo desconhecido"));
  if (moment.note) {
    copy.append(element("span", "", gameName || "Jogo desconhecido"));
  }
  copy.append(element("span", "", `Registrado em ${formatDate(moment.created_at)}`));
  for (const achievement of moment.steam_achievements || []) {
    copy.append(element("span", "", `🏆 Steam · ${achievement.display_name || achievement.api_name}`));
  }
  if (moment.origin === "steam_achievement") {
    copy.append(element("span", "", "Minutagem estimada"));
  }
  row.append(copy);
  const sourceNames = { twitch_cache: "Twitch", manual: "Manual", unknown: "Pendente" };
  row.append(element("span", "moment-source", sourceNames[moment.game_source] || "Local"));
  const button = element("button", "secondary-button copy-time", "Copiar");
  const timestamp = formatDuration(moment.obs_duration_ms);
  button.type = "button";
  button.setAttribute("aria-label", `Copiar timestamp ${timestamp}`);
  button.addEventListener("click", () => copyText(timestamp, "Timestamp copiado."));
  row.append(button);
  return row;
}

function libraryMomentRow(moment, gameName) {
  const row = element("div", "moment-row exportable-moment");
  const timestamp = formatDuration(moment.obs_duration_ms);
  const achievements = moment.steam_achievements || [];
  const isAchievement = moment.origin === "steam_achievement" || achievements.length > 0;
  const title = achievements.map((achievement) => achievement.display_name || achievement.api_name)
    .join(" · ") || moment.note || (isAchievement ? "Conquista Steam" : "Marcação manual");
  const selection = element("input", "export-checkbox");
  selection.type = "checkbox";
  selection.dataset.momentId = moment.id;
  selection.checked = exportSelection.has(moment.id);
  selection.setAttribute("aria-label", `Selecionar ${title} em ${timestamp}`);
  selection.onchange = () => {
    if (selection.checked) exportSelection.add(moment.id);
    else exportSelection.delete(moment.id);
    renderExportSelection();
  };
  const mark = element("div", "library-moment-mark");
  const svgNamespace = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(svgNamespace, "svg");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("role", "img");
  icon.setAttribute("aria-label", isAchievement ? "Conquista" : "Marcador manual");
  if (isAchievement) icon.classList.add("is-achievement");
  const shape = document.createElementNS(svgNamespace, "path");
  shape.setAttribute("d", isAchievement
    ? "M8 3h8v6a4 4 0 0 1-8 0V3ZM8 5H4v2a4 4 0 0 0 4 4m8-6h4v2a4 4 0 0 1-4 4M12 13v8m-4 0h8"
    : "M6 4h12v16l-6-4-6 4V4Z");
  icon.append(shape);
  mark.append(icon, element("span", "moment-time", timestamp));
  const copy = element("div", "moment-copy");
  copy.append(element("strong", "", title),
    element("span", "library-moment-game", gameName || "Jogo desconhecido"),
    element("span", "", `Registrado em ${formatDate(moment.created_at, { seconds: true })}`));
  const edit = element("button", "secondary-button", "Editar");
  edit.type = "button";
  edit.onclick = () => editMarker(moment);
  const remove = element("button", "secondary-button", "Excluir");
  remove.type = "button";
  remove.onclick = () => confirmMomentDeletion([moment.id]);
  row.append(selection, mark, copy, edit, remove);
  return row;
}

async function copyText(value, confirmation) {
  try {
    await navigator.clipboard.writeText(value);
    showToast(confirmation);
  } catch {
    showToast("Não foi possível acessar a área de transferência.", true);
  }
}

function csvCell(value) {
  const text = String(value);
  const safeText = /^[\s]*[=+@-]/.test(text) ? `'${text}` : text;
  return `"${safeText.replaceAll('"', '""')}"`;
}

function renderLibrary(library) {
  const byLive = byId("library-group").value === "live";
  const entries = byLive ? library.lives : library.games;
  const grid = byId("game-grid");
  grid.replaceChildren();
  byId("library-search").closest("label").hidden = byLive;
  byId("game-total").textContent = entries.length;
  byId("library-total-label").textContent = byLive ? "lives registradas" : "jogos catalogados";
  byId("library-empty").classList.toggle("is-visible", entries.length === 0);
  entries.forEach((entry) => grid.append(byLive ? liveCard(entry) : gameCard(entry)));
}

function liveCard(live) {
  const card = element("a", "game-card broadcast-card");
  card.href = `#live/${live.id}`;
  const copy = element("div", "game-card-copy");
  copy.append(element("h2", "", `Live de ${formatDate(live.started_at)}`));
  const status = live.status === "active" ? "Em andamento" : "Encerrada";
  copy.append(element("span", "", `${plural(live.marker_count, "momento", "momentos")} · ${status}`));
  card.append(copy);
  return card;
}

function gameCard(game) {
  const card = element("article", "game-card");
  card.tabIndex = 0;
  card.setAttribute("role", "button");
  card.setAttribute("aria-label", `Abrir ${game.name}`);
  const cover = element("div", "game-cover");
  cover.append(coverNode(game.cover_url, game.name, undefined, game.steam_app_id));
  const copy = element("div", "game-card-copy");
  copy.append(element("h2", "", game.name));
  const metadata = element("div", "game-meta");
  metadata.append(element("strong", "", plural(game.marker_count, "momento", "momentos")));
  metadata.append(element("span", "", game.last_marker_at ? formatDate(game.last_marker_at, { dateOnly: true }) : "Sem registros"));
  copy.append(metadata);
  card.append(cover, copy);
  const open = () => { window.location.hash = `jogo/${game.id}`; };
  card.addEventListener("click", open);
  card.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      open();
    }
  });
  return card;
}

async function openDetail(route, identifier) {
  try {
    const resource = route === "live" ? "lives" : "games";
    const detail = await api(`/api/${resource}/${encodeURIComponent(identifier)}`);
    if (window.location.hash !== `#${route}/${identifier}`) return;
    if (route === "live") renderLiveDetail(detail);
    else renderDetail(detail);
  } catch (error) {
    if (window.location.hash === `#${route}/${identifier}`) showToast(error.message, true);
  }
}

function saveMomentsCsv(entries) {
  const rows = entries.map(({ gameName, moment }) => [
    gameName || "Jogo desconhecido",
    new Date(moment.created_at).toLocaleDateString("pt-BR"),
    formatDuration(moment.obs_duration_ms),
    moment.stream_id,
    moment.origin,
    JSON.stringify(moment.steam_achievements || []),
  ].map(csvCell).join(","));
  download("\ufeff" + ["game,date,timestamp,session,origin,steam_achievements", ...rows].join("\r\n"), "text/csv", "csv");
}

async function openMomentsText(group, id, markerIds = null) {
  try {
    await preferenceWrites;
    await desktopAction("open-moments-txt", { group, id, marker_ids: markerIds });
  } catch (error) {
    showToast(error.message, true);
  }
}

function bindExports(group, id, entries) {
  detailMomentIds = entries.map(({ moment }) => moment.id);
  const available = new Set(detailMomentIds);
  for (const selected of exportSelection) {
    if (!available.has(selected)) exportSelection.delete(selected);
  }
  renderExportSelection();
  const csv = byId("save-csv");
  const txt = byId("open-txt");
  csv.disabled = entries.length === 0;
  csv.onclick = () => saveMomentsCsv(exportSelection.size
    ? entries.filter(({ moment }) => exportSelection.has(moment.id)) : entries);
  txt.onclick = () => {
    if (exportSelection.size) openMomentsText(group, id, [...exportSelection]);
  };
}

function renderExportSelection() {
  const count = exportSelection.size;
  const toggle = byId("select-items");
  toggle.disabled = detailMomentIds.length === 0;
  toggle.textContent = selectionMode ? "Cancelar" : "Selecionar Itens";
  toggle.setAttribute("aria-pressed", String(selectionMode));
  byId("session-groups").classList.toggle("selection-mode", selectionMode);
  byId("selection-actions").hidden = !selectionMode;
  byId("select-all-items").textContent = count > 0 && count === detailMomentIds.length
    ? "Remover tudo" : "Selecionar tudo";
  byId("open-txt").disabled = count === 0;
  byId("delete-selected").disabled = count === 0 || deletingMoments;
  byId("export-selection-status").textContent = selectionMode && count
    ? plural(count, "momento selecionado", "momentos selecionados") : "";
  byId("session-groups").querySelectorAll(".export-checkbox").forEach((checkbox) => {
    checkbox.checked = exportSelection.has(checkbox.dataset.momentId);
  });
}

function confirmMomentDeletion(ids) {
  if (deletingMoments || !ids.length) return;
  const dialog = byId("delete-dialog");
  if (dialog.open) return;
  pendingDeletion = ids;
  dialog.returnValue = "";
  byId("delete-dialog-message").textContent = ids.length === 1
    ? "Excluir este momento permanentemente?"
    : `Excluir permanentemente os ${ids.length} momentos selecionados?`;
  dialog.showModal();
}

function renderLiveDetail(live) {
  byId("detail-title").textContent = `Live de ${formatDate(live.started_at)}`;
  byId("detail-summary").textContent = plural(live.marker_count, "momento", "momentos");
  byId("detail-cover").hidden = true;
  byId("steam-game-mapping").hidden = true;
  bindExports("live", live.id, live.groups.flatMap((group) =>
    group.moments.map((moment) => ({ gameName: group.game_name, moment }))));
  const groups = byId("session-groups");
  groups.replaceChildren();
  live.groups.forEach((entry) => {
    const group = element("section", "session-group");
    const header = element("div", "session-group-header");
    header.append(element("strong", "", entry.game_name),
      element("span", "", plural(entry.moments.length, "momento", "momentos")));
    group.append(header);
    entry.moments.forEach((moment) => group.append(libraryMomentRow(moment, entry.game_name)));
    groups.append(group);
  });
}

function renderDetail(detail) {
  const mapping = byId("steam-game-mapping");
  mapping.hidden = detail.game.is_unknown;
  mapping.dataset.gameId = detail.game.id;
  byId("steam-game-status").textContent = detail.pending_steam
    ? `${detail.pending_steam} conquista(s) sem minutagem ou associação confirmada.` : "";
  bindExports("game", detail.game.id, detail.sessions.flatMap((session) =>
    session.moments.map((moment) => ({ gameName: detail.game.name, moment }))));
  byId("detail-title").textContent = detail.game.name;
  byId("detail-summary").textContent = `${plural(detail.marker_count, "momento", "momentos")} em ${plural(detail.sessions.length, "transmissão", "transmissões")}`;
  const cover = byId("detail-cover");
  cover.hidden = false;
  cover.replaceChildren(coverNode(detail.game.cover_url, detail.game.name, undefined, detail.steam_app_id));
  const groups = byId("session-groups");
  groups.replaceChildren();
  detail.sessions.forEach((session) => {
    const group = element("section", "session-group");
    const header = element("div", "session-group-header");
    const copy = element("div");
    copy.append(element("strong", "", `Transmissão de ${formatDate(session.started_at, { long: true, dateOnly: true })}`));
    copy.append(element("span", "", session.status === "active" ? "Sessão em andamento" : "Sessão encerrada"));
    header.append(copy, element("span", "", plural(session.moments.length, "momento", "momentos")));
    group.append(header);
    session.moments.forEach((moment) => group.append(libraryMomentRow(moment, detail.game.name)));
    groups.append(group);
  });
}

function navigate() {
  const raw = window.location.hash.replace(/^#/, "") || "transmissao";
  const [resource, identifier] = raw.split("/");
  const route = ["jogo", "live"].includes(resource) && identifier ? "detalhe" : raw;
  const selected = routes[route] ? route : "transmissao";
  document.querySelectorAll(".view").forEach((view) => view.classList.remove("is-visible"));
  byId(`view-${selected}`).classList.add("is-visible");
  document.querySelectorAll(".nav-item").forEach((item) => item.classList.toggle("is-active", item.dataset.route === selected));
  byId("page-title").textContent = routes[selected].title;
  byId("page-eyebrow").textContent = routes[selected].eyebrow;
  document.querySelector(".sidebar").classList.remove("is-open");
  byId("mobile-menu").setAttribute("aria-expanded", "false");
  if (selected === "detalhe") {
    byId("save-csv").disabled = true;
    exportSelection.clear();
    detailMomentIds = [];
    selectionMode = false;
    renderExportSelection();
    byId("detail-title").textContent = "Carregando…";
    byId("detail-summary").textContent = "";
    byId("detail-cover").replaceChildren();
    byId("session-groups").replaceChildren();
    byId("steam-game-mapping").hidden = true;
    byId("steam-confirm-app").disabled = true;
    detectedSteamApp = null;
    openDetail(resource, identifier);
  }
  if (selected === "configuracoes") loadPreferences();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

async function captureMoment() {
  const button = byId("capture-button");
  button.disabled = true;
  try {
    const result = await api("/api/capture", {
      method: "POST",
      headers: { "X-StreamMark-Request": "capture" },
    });
    if (result.status === "queued") showToast("Captura enfileirada.");
    window.setTimeout(() => loadSnapshot(byId("library-search").value), 500);
  } catch (error) {
    showToast(error.message, true);
  } finally {
    button.disabled = !state.snapshot?.stream?.can_capture;
  }
}

function showToast(message, isError = false) {
  const toast = byId("toast");
  toast.querySelector("p").textContent = message;
  toast.classList.toggle("is-error", isError);
  toast.classList.add("is-visible");
  window.clearTimeout(state.toastTimer);
  state.toastTimer = window.setTimeout(() => toast.classList.remove("is-visible"), 4000);
}

function bindEvents() {
  bindDesktopActions();
  window.addEventListener("hashchange", navigate);
  byId("refresh-button").addEventListener("click", () => loadSnapshot(byId("library-search").value));
  byId("capture-button").addEventListener("click", captureMoment);
  byId("detail-back").addEventListener("click", () => { window.location.hash = "biblioteca"; });
  byId("select-items").addEventListener("click", () => {
    selectionMode = !selectionMode;
    if (!selectionMode) exportSelection.clear();
    renderExportSelection();
  });
  byId("select-all-items").addEventListener("click", () => {
    const allSelected = exportSelection.size === detailMomentIds.length;
    exportSelection.clear();
    if (!allSelected) detailMomentIds.forEach((id) => exportSelection.add(id));
    renderExportSelection();
  });
  byId("delete-selected").addEventListener("click", () => confirmMomentDeletion([...exportSelection]));
  byId("delete-dialog").addEventListener("close", async (event) => {
    const ids = pendingDeletion;
    pendingDeletion = [];
    if (event.currentTarget.returnValue !== "delete") return;
    deletingMoments = true;
    renderExportSelection();
    try {
      await changeMarker("delete-markers", { ids });
    } finally {
      deletingMoments = false;
      renderExportSelection();
    }
  });
  byId("txt-template-help").addEventListener("click", () => byId("txt-template-dialog").showModal());
  byId("library-group").addEventListener("change", () => {
    if (state.snapshot) renderLibrary(state.snapshot.library);
  });
  byId("mobile-menu").addEventListener("click", () => {
    const sidebar = document.querySelector(".sidebar");
    const open = sidebar.classList.toggle("is-open");
    byId("mobile-menu").setAttribute("aria-expanded", String(open));
  });
  byId("library-search").addEventListener("input", (event) => {
    window.clearTimeout(state.searchTimer);
    state.searchTimer = window.setTimeout(() => loadSnapshot(event.target.value), 220);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") document.querySelector(".sidebar").classList.remove("is-open");
  });
}

function gameOptions(select, games, defaultLabel) {
  select.replaceChildren(new Option(defaultLabel, ""));
  games.filter((game) => !game.is_unknown).forEach((game) => {
    select.add(new Option(game.name, game.id));
  });
}

async function loadPreferences() {
  await preferenceWrites;
  try {
    const preferences = await desktopAction("preferences");
    const form = byId("preferences");
    for (const [key, value] of Object.entries(preferences)) {
      const field = form.elements.namedItem(key);
      if (!field) continue;
      if (field.type === "checkbox") field.checked = value;
      else field.value = value;
    }
    form.querySelectorAll("fieldset:disabled").forEach((fieldset) => { fieldset.disabled = false; });
  } catch (error) {
    showToast(error.message, true);
  }
  try {
    const [steam, automatic] = await Promise.all([
      desktopAction("steam-account"), desktopAction("steam-automatic-status"),
    ]);
    const checkbox = byId("steam-automatic");
    if (!checkbox.dataset.saving) {
      checkbox.checked = automatic.enabled;
      checkbox.disabled = false;
    }
    if (!byId("steam-login").disabled) {
      byId("steam-login-status").textContent = steam.connected ? "Conta Steam conectada." : "";
    }
  } catch (error) {
    showToast(error.message, true);
  }
  const flow = twitchFlow;
  try {
    const twitch = await desktopAction("twitch-account");
    if (flow === twitchFlow) setTwitchConnected(twitch.connected);
  } catch (error) {
    byId("device-auth").textContent = error.message;
  } finally {
    if (flow === twitchFlow) byId("twitch-connect").disabled = false;
  }
}

function setTwitchConnected(connected) {
  twitchConnected = connected;
  byId("twitch-connect").textContent = connected ? "Desconectar com a Twitch" : "Conectar com a Twitch";
}

async function showConnectionSetup() {
  let status;
  try {
    status = await desktopAction("setup-status");
  } catch {
    return;
  }
  const fields = byId("preferences").querySelectorAll("fieldset[data-integration]");
  const missing = ["steam", "twitch", "obs"].filter((key) => !status[key]);
  if (!missing.length) return;
  const full = missing.length === 3;
  byId("connection-setup-title").textContent = full
    ? "Bem vindo!" : "É necessário atualizar as conexões do aplicativo";
  byId("connection-setup-subtitle").hidden = !full;
  fields.forEach((field) => { field.hidden = !missing.includes(field.dataset.integration); });
  byId("connection-setup-fields").append(byId("preferences"));
  byId("test-obs").textContent = "Conectar e salvar";
  byId("connection-setup").showModal();
  await loadPreferences();
  if (status.steam_needs_key && byId("connection-setup").open && !byId("steam-login").disabled) {
    showMissingSteamKey();
  }
}

function showMissingSteamKey() {
  byId("steam-login-status").textContent =
    "Conta vinculada. Configure a chave Steam Web API para concluir a conexão.";
}

function completeSetupStep(integration) {
  const dialog = byId("connection-setup");
  if (!dialog.open) return;
  const form = byId("preferences");
  form.querySelector(`[data-integration="${integration}"]`).hidden = true;
  if (!form.querySelector("fieldset[data-integration]:not([hidden])")) dialog.close();
}

async function editMarker(moment) {
  try {
    const snapshot = await api("/api/snapshot");
    const form = byId("marker-form");
    gameOptions(form.elements.game_id, snapshot.game_options, "Jogo desconhecido");
    editingMarker = moment.id;
    form.elements.note.value = moment.note || "";
    form.elements.game_id.value = moment.game_id || "";
    if (!byId("marker-dialog").open) byId("marker-dialog").showModal();
  } catch (error) {
    showToast(error.message, true);
  }
}

async function changeMarker(action, payload) {
  const detailHash = window.location.hash;
  try {
    const result = await desktopAction(action, payload);
    if (action === "delete-markers") {
      showToast(result.deleted === 1 ? "Momento excluído." : `${result.deleted} momentos excluídos.`);
    } else {
      byId("marker-dialog").close();
      showToast("Momento atualizado.");
    }
    await loadSnapshot(byId("library-search").value);
    if (window.location.hash !== detailHash) return;
    const [route, identifier] = detailHash.slice(1).split("/");
    const library = (await api("/api/snapshot")).library;
    const entries = route === "live" ? library.lives : library.games;
    if (window.location.hash !== detailHash) return;
    if (identifier && entries.some((entry) => entry.id === identifier)) {
      await openDetail(route, identifier);
    } else {
      window.location.hash = "biblioteca";
    }
  } catch (error) {
    showToast(error.message, true);
  }
}

function pollTwitch(flow, interval) {
  window.setTimeout(async () => {
    if (flow !== twitchFlow) return;
    try {
      const result = await desktopAction("twitch-poll");
      if (flow !== twitchFlow) return;
      if (["pending", "slow_down"].includes(result.status)) pollTwitch(flow, result.interval);
      else {
        setTwitchConnected(result.status === "granted");
        byId("device-auth").textContent = twitchConnected
          ? "Twitch conectada." : "Autorização encerrada. Solicite outro código.";
        if (twitchConnected) completeSetupStep("twitch");
      }
    } catch (error) {
      byId("device-auth").textContent = error.message;
    }
  }, interval * 1000);
}

function bindDesktopActions() {
  byId("steam-detect-app").addEventListener("click", async (event) => {
    const button = event.target;
    const form = byId("steam-game-mapping");
    const gameId = form.dataset.gameId;
    const status = byId("steam-game-status");
    const confirm = byId("steam-confirm-app");
    confirm.disabled = true;
    detectedSteamApp = null;
    button.disabled = true;
    status.textContent = "Consultando a atividade na Steam…";
    try {
      const result = await desktopAction("steam-current-app");
      if (form.hidden || form.dataset.gameId !== gameId) return;
      if (result.error) {
        status.textContent = result.error;
        return;
      }
      detectedSteamApp = result.app_id;
      confirm.disabled = false;
      status.textContent = result.name
        ? `Detectado: ${result.name}. Confirme se é o jogo da transmissão.`
        : "Jogo detectado. Confira se corresponde ao jogo da transmissão.";
    } catch (error) {
      if (!form.hidden && form.dataset.gameId === gameId) status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  byId("steam-game-mapping").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target;
    if (!detectedSteamApp) return;
    const gameId = form.dataset.gameId;
    const confirm = byId("steam-confirm-app");
    confirm.disabled = true;
    try {
      await desktopAction("steam-map-game", {
        game_id: gameId,
        app_id: detectedSteamApp,
      });
      if (!form.hidden && form.dataset.gameId === gameId) {
        detectedSteamApp = null;
        byId("steam-game-status").textContent = "Vínculo Steam salvo.";
      }
    } catch (error) {
      if (!form.hidden && form.dataset.gameId === gameId) {
        confirm.disabled = false;
        byId("steam-game-status").textContent = error.message;
      }
    }
  });
  byId("steam-automatic").addEventListener("change", async (event) => {
    const checkbox = event.target;
    const enabled = checkbox.checked;
    checkbox.disabled = true;
    checkbox.dataset.saving = "true";
    try {
      const result = await desktopAction("steam-automatic", { enabled });
      checkbox.checked = result.enabled;
      showToast("Configuração salva.");
    } catch (error) {
      checkbox.checked = !enabled;
      showToast(error.message, true);
    } finally {
      delete checkbox.dataset.saving;
      checkbox.disabled = false;
    }
  });
  const steamLogin = byId("steam-login");
  const steamLoginStatus = byId("steam-login-status");
  async function checkSteamLogin() {
    try {
      const result = await desktopAction("steam-login-status");
      if (["pending", "verifying"].includes(result.status)) {
        window.setTimeout(checkSteamLogin, 1000);
        return;
      }
      if (result.status === "connected") {
        steamLoginStatus.textContent = "Conta Steam conectada e salva.";
        setConnection("steam-status", "steam", "connected");
        if (byId("connection-setup").open) {
          const setup = await desktopAction("setup-status");
          if (setup.steam) completeSetupStep("steam");
          else showMissingSteamKey();
        }
      } else if (result.status === "storage_failed") {
        steamLoginStatus.textContent = "Conta confirmada, mas não foi possível salvar a conexão localmente.";
      } else {
        steamLoginStatus.textContent = "Login não confirmado. Clique em Entrar com a Steam para tentar novamente.";
      }
    } catch (error) {
      steamLoginStatus.textContent = error.message;
    }
    steamLogin.disabled = false;
  }
  steamLogin.addEventListener("click", async () => {
    steamLogin.disabled = true;
    steamLoginStatus.textContent = "Conclua o login no navegador.";
    try {
      await desktopAction("steam-login-start");
      window.setTimeout(checkSteamLogin, 1000);
    } catch (error) {
      steamLoginStatus.textContent = error.message;
      steamLogin.disabled = false;
    }
  });
  const form = byId("preferences");
  const settingsResult = byId("settings-result");
  form.addEventListener("submit", (event) => event.preventDefault());
  form.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && event.target.matches('input:not([type="checkbox"])')) {
      event.preventDefault();
      event.target.blur();
    }
  });
  form.addEventListener("change", (event) => {
    if (byId("connection-setup").open) return;
    const field = event.target;
    if (!field.name || !field.reportValidity()) return;
    if (field.name === "clear_password" && !field.checked) return;
    if (field.name === "password" && !field.value) return;
    const name = field.name === "clear_password" ? "password" : field.name;
    const value = field.name === "clear_password" ? ""
      : field.type === "checkbox" ? field.checked
      : field.type === "number" ? field.valueAsNumber : field.value;
    preferenceWrites = preferenceWrites.then(async () => {
      try {
        const result = await desktopAction("save-preferences", { [name]: value });
        if (name === "password") {
          if (form.elements.password.value === value) form.elements.password.value = "";
          form.elements.clear_password.checked = false;
        }
        showToast(result.restart_required
          ? "Configuração salva. Reinicie para aplicar alterações no OBS ou no atalho."
          : "Configuração salva.");
      } catch (error) {
        showToast(error.message, true);
      }
    });
  });
  byId("test-obs").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    const setup = byId("connection-setup").open;
    const { obs_host, obs_port, password, clear_password } = form.elements;
    if (!obs_host.reportValidity() || !obs_port.reportValidity()) return;
    const payload = { obs_host: obs_host.value, obs_port: obs_port.valueAsNumber };
    if (clear_password.checked) payload.password = "";
    else if (password.value) payload.password = password.value;
    settingsResult.textContent = "Testando conexão…";
    button.disabled = true;
    try {
      await preferenceWrites;
      const result = await desktopAction(setup ? "setup-obs" : "test-obs", payload);
      settingsResult.textContent = result.active ? "OBS conectado. Live ativa." : "OBS conectado. Sem live ativa.";
      if (setup) {
        password.value = "";
        clear_password.checked = false;
        completeSetupStep("obs");
        loadSnapshot();
      }
    } catch (error) {
      settingsResult.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  byId("obs-setup-help").addEventListener("click", () => byId("obs-help-dialog").showModal());
  byId("defer-connection-setup").addEventListener("click", () => byId("connection-setup").close());
  byId("connection-setup").addEventListener("close", () => {
    const form = byId("preferences");
    form.elements.password.value = "";
    form.elements.clear_password.checked = false;
    form.querySelectorAll("fieldset[data-integration]").forEach((field) => { field.hidden = false; });
    byId("test-obs").textContent = "Testar conexão";
    byId("view-configuracoes").append(form);
    if (window.location.hash === "#configuracoes") loadPreferences();
  });
  byId("twitch-connect").addEventListener("click", async (event) => {
    const flow = ++twitchFlow;
    const button = event.currentTarget;
    button.disabled = true;
    byId("twitch-setup").hidden = true;
    try {
      if (twitchConnected) {
        await desktopAction("twitch-logout");
        setTwitchConnected(false);
        byId("device-auth").textContent = "Twitch desconectada.";
        return;
      }
      byId("device-auth").textContent = "Preparando autorização…";
      const device = await desktopAction("twitch-start");
      if (flow !== twitchFlow) return;
      if (!device.configured) {
        byId("device-auth").textContent = "Falta o Client ID público do StreamMark. Siga os passos abaixo para configurar esta instalação.";
        byId("twitch-setup").hidden = false;
        return;
      }
      const link = element("a", "secondary-button", "Reabrir autorização");
      link.href = device.url;
      byId("device-auth").replaceChildren(`Autorize no navegador. Código: ${device.code} `, link);
      pollTwitch(flow, device.interval);
    } catch (error) {
      byId("device-auth").textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  byId("copy-twitch-setup").addEventListener("click", () => {
    copyText(byId("twitch-setup-command").textContent, "Comandos copiados.");
  });
  byId("marker-form").addEventListener("submit", (event) => {
    event.preventDefault();
    changeMarker("edit-marker", { id: editingMarker, ...Object.fromEntries(new FormData(event.target)) });
  });
  byId("cancel-marker").addEventListener("click", () => byId("marker-dialog").close());
}

async function start() {
  bindEvents();
  navigate();
  await loadSnapshot();
  showConnectionSetup();
  state.refreshTimer = window.setInterval(() => {
    if (!document.hidden && !byId("refresh-button").classList.contains("is-spinning")) {
      loadSnapshot(byId("library-search").value);
    }
  }, 5000);
}

start();
