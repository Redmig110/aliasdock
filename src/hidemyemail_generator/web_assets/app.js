"use strict";

const VIEW_META = {
  dashboard: { title: "概览", eyebrow: "IC-VeilMail" },
  addresses: { title: "地址", eyebrow: "隐藏邮箱管理" },
  inbox: { title: "收件台", eyebrow: "本地邮件与验证码" },
  settings: { title: "设置", eyebrow: "凭据与数据源" },
};

const STATE_LABELS = {
  unused: "可用",
  used: "已用",
  trash: "废弃",
};

const SOURCE_LABELS = {
  generated: "面板生成",
  icloud: "iCloud",
  inbox: "收件箱",
  manual: "手动",
};

const COMPOSE_ATTACHMENT_LIMITS = Object.freeze({
  count: 10,
  perFileBytes: 14 * 1024 * 1024,
  totalBytes: 14 * 1024 * 1024,
});
const COMPOSE_INLINE_IMAGE_TYPES = new Set([
  "image/gif",
  "image/jpeg",
  "image/png",
  "image/webp",
]);
const COMPOSE_ALLOWED_HTML_TAGS = new Set([
  "A",
  "B",
  "BLOCKQUOTE",
  "BR",
  "DIV",
  "EM",
  "I",
  "IMG",
  "LI",
  "OL",
  "P",
  "STRONG",
  "U",
  "UL",
]);
const COMPOSE_DISCARDED_HTML_TAGS = new Set([
  "IFRAME",
  "LINK",
  "MATH",
  "META",
  "OBJECT",
  "SCRIPT",
  "STYLE",
  "SVG",
]);
const COMPOSE_STATEFUL_COMMANDS = new Set([
  "bold",
  "italic",
  "underline",
  "insertUnorderedList",
  "insertOrderedList",
]);
const OUTBOUND_SYNC_RETRY_DELAYS = Object.freeze([1800, 5000]);
const MESSAGE_VIEWER_URL = "/assets/message-viewer.html?v=2.0.0-43";

const state = {
  view: "dashboard",
  generationMode: "reserve",
  region: localStorage.getItem("hme-region") || "global",
  activeAccountId: localStorage.getItem("hme-account-id") || "",
  accounts: [],
  maxAccounts: 5,
  accountSwitching: false,
  accountEpoch: 0,
  accountMutationCount: 0,
  accountCheckRequestId: 0,
  addressFilter: "all",
  addressSearch: "",
  addressLabelEmail: null,
  addressLabelSaving: false,
  messageFilter: "all",
  mailbox: "inbox",
  messageSearch: "",
  messageSearchTimer: null,
  messageLoadRequestId: 0,
  recentMessageLoadRequestId: 0,
  statusLoadRequestId: 0,
  addressLoadRequestId: 0,
  messageLoading: false,
  messageLoadError: false,
  messageDetailRequestId: 0,
  currentMessageDetail: null,
  messageDetailMode: "text",
  messageDetailRemoteImages: false,
  messageDetailRemoteImageCount: 0,
  selectedMessageIds: new Set(),
  addresses: [],
  messages: [],
  recentMessages: [],
  blockedMessageIds: new Set(),
  messageBatchBusy: false,
  inboxSyncing: false,
  inboxEventSource: null,
  inboxPushRefreshTimer: null,
  pendingInboxPushEvent: null,
  outboundMailboxSyncTimer: null,
  outboundMailboxSyncRequestId: 0,
  status: null,
  inboxConfig: {
    configured: false,
    folder: "INBOX",
    sentFolder: "",
    junkFolder: "",
    trashFolder: "Deleted Messages",
  },
  inboxConfigLoadRequestId: 0,
  smtpConfig: { configured: false },
  smtpConfigLoadRequestId: 0,
  smtpSending: false,
  smtpSendRequestId: 0,
  composeTransport: "smtp",
  composeReplyMessageId: null,
  composeReplyDetail: null,
  composeMode: "text",
  composeAttachments: [],
  composeInlineImages: [],
  composeInlineImageReads: 0,
  composeResourceGeneration: 0,
  composeSelectionRange: null,
  composePendingIcloudSend: null,
};

function byId(id) {
  return document.getElementById(id);
}

function sentMailboxConfigured() {
  return Boolean(String(state.inboxConfig.sentFolder || "").trim());
}

function junkMailboxConfigured() {
  return Boolean(String(state.inboxConfig.junkFolder || "").trim());
}

function messageIsSent(row) {
  const sentFolder = String(state.inboxConfig.sentFolder || "").trim();
  return Boolean(
    sentFolder
      && String(row?.folder || "").toLocaleLowerCase() === sentFolder.toLocaleLowerCase(),
  );
}

function messageIsJunk(row) {
  const junkFolder = String(state.inboxConfig.junkFolder || "").trim();
  return Boolean(
    junkFolder
      && String(row?.folder || "").toLocaleLowerCase() === junkFolder.toLocaleLowerCase(),
  );
}

function makeIcon(name) {
  const icon = document.createElement("i");
  icon.dataset.lucide = name;
  icon.setAttribute("aria-hidden", "true");
  return icon;
}

function renderIcons(root = document) {
  if (!window.lucide || typeof window.lucide.createIcons !== "function") {
    return;
  }
  try {
    window.lucide.createIcons({
      root,
      attrs: {
        "aria-hidden": "true",
        "stroke-width": 1.8,
      },
    });
  } catch (_error) {
    window.lucide.createIcons();
  }
}

function setText(id, value, fallback = "0") {
  const element = byId(id);
  if (element) {
    element.textContent = value === null || value === undefined || value === "" ? fallback : String(value);
  }
}

function clearElement(element) {
  while (element.firstChild) {
    element.removeChild(element.firstChild);
  }
}

function createTextElement(tag, className, value) {
  const element = document.createElement(tag);
  if (className) {
    element.className = className;
  }
  element.textContent = value || "";
  return element;
}

function formatTime(value) {
  if (!value) {
    return "-";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

function formatFullTime(value) {
  if (!value) {
    return "-";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).format(date);
}

async function api(path, options = {}) {
  const method = options.method || "GET";
  const mutation = !new Set(["GET", "HEAD"]).has(method.toUpperCase());
  const accountTransition = options.accountTransition === true;
  if (mutation && state.accountSwitching && !accountTransition) {
    const error = new Error("账户正在切换，请稍后重试");
    error.code = "account_switch_in_progress";
    throw error;
  }
  const request = {
    method,
    headers: { Accept: "application/json" },
  };
  if (state.activeAccountId) {
    request.headers["X-IC-VeilMail-Account"] = state.activeAccountId;
  }
  if (options.body !== undefined) {
    request.headers["Content-Type"] = "application/json";
    request.body = JSON.stringify(options.body);
  }
  const trackMutation = mutation && !accountTransition;
  if (trackMutation) {
    state.accountMutationCount += 1;
    renderAccountControls();
  }
  try {
    const response = await fetch(path, request);
    let payload;
    try {
      payload = await response.json();
    } catch (_error) {
      throw new Error(`本地服务返回了无效响应 (${response.status})`);
    }
    if (!response.ok || !payload.ok) {
      const error = new Error(payload?.error?.message || `请求失败 (${response.status})`);
      error.code = payload?.error?.code || "";
      error.status = response.status;
      throw error;
    }
    return payload.data;
  } finally {
    if (trackMutation) {
      state.accountMutationCount = Math.max(0, state.accountMutationCount - 1);
      renderAccountControls();
    }
  }
}

function setBusy(button, busy) {
  if (!button) {
    return;
  }
  button.disabled = busy;
  button.classList.toggle("is-loading", busy);
  button.setAttribute("aria-busy", String(busy));
}

function toast(title, message, type = "success") {
  const region = byId("toast-region");
  const item = document.createElement("div");
  const stateClass = type === "error"
    ? " is-error"
    : type === "warning" ? " is-warning" : "";
  item.className = `toast${stateClass}`;
  item.setAttribute("role", type === "error" ? "alert" : "status");
  item.appendChild(makeIcon(type === "success" ? "circle-check" : "circle-alert"));

  const copy = document.createElement("div");
  copy.appendChild(createTextElement("strong", "", title));
  copy.appendChild(createTextElement("span", "", message));
  item.appendChild(copy);
  region.appendChild(item);
  renderIcons(item);

  window.setTimeout(() => {
    item.remove();
  }, type === "error" ? 6500 : 4200);
}

async function withBusy(button, operation) {
  setBusy(button, true);
  try {
    return await operation();
  } catch (error) {
    toast("操作未完成", error.message, "error");
    throw error;
  } finally {
    setBusy(button, false);
  }
}

async function copyText(value, label = "内容") {
  try {
    await navigator.clipboard.writeText(value);
  } catch (_error) {
    const textarea = document.createElement("textarea");
    textarea.value = value;
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    document.body.appendChild(textarea);
    textarea.select();
    document.execCommand("copy");
    textarea.remove();
  }
  toast("已复制", `${label}已写入剪贴板`);
}

function makeCopyButton(value, label) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "copy-button";
  button.title = `复制${label}`;
  button.setAttribute("aria-label", `复制${label}`);
  button.appendChild(makeIcon("copy"));
  button.addEventListener("click", () => copyText(value, label));
  return button;
}

function setView(view) {
  if (!VIEW_META[view]) {
    return;
  }
  state.view = view;
  document.querySelectorAll("[data-view-panel]").forEach((panel) => {
    panel.hidden = panel.dataset.viewPanel !== view;
  });
  document.querySelectorAll("[data-view]").forEach((button) => {
    const active = button.dataset.view === view;
    button.classList.toggle("is-active", active);
    if (active) {
      button.setAttribute("aria-current", "page");
    } else {
      button.removeAttribute("aria-current");
    }
  });
  setText("view-title", VIEW_META[view].title, "");
  setText("view-eyebrow", VIEW_META[view].eyebrow, "");
  byId("main-content").focus({ preventScroll: true });
  window.scrollTo({ top: 0, behavior: "smooth" });

  if (view === "addresses") {
    loadAddresses().catch(() => {});
  } else if (view === "inbox") {
    loadMessages().catch(() => {});
  } else if (view === "settings") {
    Promise.all([loadInboxConfig(), loadSmtpConfig()]).catch(() => {});
  }
}

function applyRegion(region, { persist = true } = {}) {
  state.region = region === "china" ? "china" : "global";
  if (persist) {
    localStorage.setItem("hme-region", state.region);
  }
  document.querySelectorAll("[data-region]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.region === state.region));
  });
}

function activeAccount() {
  return state.accounts.find((account) => account.id === state.activeAccountId) || null;
}

function captureAccountContext() {
  return { accountId: state.activeAccountId, epoch: state.accountEpoch };
}

function isCurrentAccountContext(context) {
  return context.accountId === state.activeAccountId && context.epoch === state.accountEpoch;
}

function accountControlsBusy() {
  return state.accountSwitching || state.accountMutationCount > 0 || state.smtpSending;
}

function applyAccountsSnapshot(snapshot) {
  if (!snapshot) {
    return;
  }
  state.accounts = Array.isArray(snapshot.accounts) ? snapshot.accounts : [];
  state.maxAccounts = Number(snapshot.maxAccounts) || 5;
  state.activeAccountId = snapshot.activeId || state.accounts[0]?.id || "";
  if (state.activeAccountId) {
    localStorage.setItem("hme-account-id", state.activeAccountId);
  } else {
    localStorage.removeItem("hme-account-id");
  }
  renderAccountControls();
}

function renderAccountControls() {
  const select = byId("icloud-account-select");
  if (!select) {
    return;
  }
  clearElement(select);
  state.accounts.forEach((account) => {
    const option = document.createElement("option");
    option.value = account.id;
    option.textContent = account.appleId
      ? `${account.label} · ${account.appleId}`
      : account.label;
    select.appendChild(option);
  });
  select.value = state.activeAccountId;
  const busy = accountControlsBusy();
  select.disabled = busy || state.accounts.length === 0;
  byId("manage-accounts-button").disabled = busy;

  const account = activeAccount();
  if (!account) {
    return;
  }
  setText("account-edit-title", account.label, "当前账户");
  setText(
    "account-manager-count",
    `${state.accounts.length} / ${state.maxAccounts}`,
    "0 / 5",
  );
  byId("account-edit-label").value = account.label;
  byId("account-edit-region").value = account.region;
  byId("account-edit-label").disabled = busy;
  byId("account-edit-region").disabled = busy;
  byId("account-save-button").disabled = busy;
  byId("account-delete-button").hidden = Boolean(account.protected);
  byId("account-delete-button").disabled = busy;

  const atLimit = state.accounts.length >= state.maxAccounts;
  byId("account-create-label").disabled = atLimit || busy;
  byId("account-create-region").disabled = atLimit || busy;
  byId("account-create-button").disabled = atLimit || busy;
  byId("account-create-button").title = atLimit ? "已达到 5 个账户上限" : "添加账户";
}

function applyTheme(theme) {
  const resolved = theme === "dark" ? "dark" : "light";
  document.documentElement.dataset.theme = resolved;
  localStorage.setItem("hme-theme", resolved);
  const button = byId("theme-toggle");
  if (button) {
    const targetTheme = resolved === "dark" ? "浅色" : "深色";
    clearElement(button);
    button.appendChild(makeIcon(resolved === "dark" ? "sun" : "moon"));
    const label = createTextElement("span", "theme-toggle-label", `切换为${targetTheme}`);
    label.id = "theme-toggle-label";
    button.appendChild(label);
    button.title = `切换到${targetTheme}模式`;
    button.setAttribute("aria-label", `切换为${targetTheme}`);
    renderIcons(button);
  }
  const themeColor = document.querySelector('meta[name="theme-color"]');
  if (themeColor) {
    themeColor.content = resolved === "dark" ? "#151719" : "#f4f6f8";
  }
}

function initialTheme() {
  const saved = localStorage.getItem("hme-theme");
  if (saved === "light" || saved === "dark") {
    return saved;
  }
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

async function loadStatus() {
  let requestId = ++state.statusLoadRequestId;
  const requestedAccountId = state.activeAccountId;
  let recoveredDeletedAccount = false;
  let data;
  try {
    data = await api("/api/status");
  } catch (error) {
    if (error.code !== "account_not_found" || !state.activeAccountId) {
      throw error;
    }
    if (
      requestId !== state.statusLoadRequestId
      || requestedAccountId !== state.activeAccountId
    ) {
      return state.status;
    }
    resetAccountScopedState();
    state.activeAccountId = "";
    localStorage.removeItem("hme-account-id");
    requestId = ++state.statusLoadRequestId;
    data = await api("/api/status");
    recoveredDeletedAccount = true;
  }
  if (requestId !== state.statusLoadRequestId) {
    return state.status;
  }
  state.status = data;
  applyAccountsSnapshot(data.accounts);
  applyRegion(data.region);
  renderStatus();
  if (recoveredDeletedAccount) {
    const results = await Promise.allSettled([
      loadAddresses(),
      loadMessages(),
      loadRecentMessages(),
      loadInboxConfig(),
      loadSmtpConfig(),
    ]);
    connectInboxEvents();
    const failure = results.find((result) => result.status === "rejected");
    if (failure) {
      toast(
        "账户数据加载失败",
        failure.reason?.message || "请稍后重试",
        "error",
      );
    }
  }
  return data;
}

function renderStatus() {
  if (!state.status) {
    return;
  }
  const {
    counts,
    cookie,
    inbox,
    inboxPush = { status: "disabled", connected: false },
    smtp = { configured: false },
  } = state.status;
  state.smtpConfig = smtp;
  setText("metric-addresses", counts.addresses);
  setText("metric-unused", counts.unused);
  setText("metric-messages", counts.messages);
  setText("metric-codes", counts.codes);

  byId("cookie-banner").hidden = cookie.configured;
  const chip = byId("cookie-state-chip");
  chip.classList.toggle("is-configured", cookie.configured);
  chip.querySelector("span").textContent = cookie.configured ? "Cookie 已配置" : "Cookie 未配置";

  const cookieStatus = byId("settings-cookie-status");
  cookieStatus.textContent = cookie.configured ? "已配置" : "未配置";
  cookieStatus.classList.toggle("is-configured", cookie.configured);

  const inboxStatus = byId("settings-inbox-status");
  inboxStatus.textContent = inbox.configured ? "已配置" : "未配置";
  inboxStatus.classList.toggle("is-configured", inbox.configured);

  const smtpStatus = byId("settings-smtp-status");
  smtpStatus.textContent = smtp.configured ? "已配置" : smtp.invalid ? "配置无效" : "未配置";
  smtpStatus.classList.toggle("is-configured", smtp.configured);
  renderInboxPushStatus(inboxPush);
  updateComposeAvailability();
}

function renderInboxPushStatus(push = {}) {
  const element = byId("inbox-push-status");
  if (!element) {
    return;
  }
  const status = push.status || "disabled";
  const labels = {
    starting: "启动监听",
    connecting: "连接中",
    connected: state.mailbox === "inbox" ? "实时收信" : "收件箱实时",
    reconnecting: "等待重连",
    unsupported: "不支持推送",
    unconfigured: "等待配置",
    stopped: "监听已停止",
    disabled: "推送已关闭",
    inactive: "账户未激活",
  };
  element.querySelector("span:last-child").textContent = labels[status] || "连接异常";
  element.classList.toggle("is-ready", status === "connected");
  element.classList.toggle(
    "is-warning",
    ["starting", "connecting", "reconnecting"].includes(status),
  );
  element.classList.toggle(
    "is-error",
    ["unsupported", "error", "stopped"].includes(status),
  );
  element.title = push.lastError
    ? `IMAP 实时收信：${push.lastError}`
    : `IMAP 实时收信：${labels[status] || status}`;
}

function resetAccountScopedState() {
  state.accountEpoch += 1;
  state.statusLoadRequestId += 1;
  state.addressLoadRequestId += 1;
  state.messageLoadRequestId += 1;
  state.recentMessageLoadRequestId += 1;
  state.messageDetailRequestId += 1;
  state.inboxConfigLoadRequestId += 1;
  state.smtpConfigLoadRequestId += 1;
  state.smtpSendRequestId += 1;
  state.accountCheckRequestId += 1;
  state.outboundMailboxSyncRequestId += 1;
  window.clearTimeout(state.messageSearchTimer);
  window.clearTimeout(state.inboxPushRefreshTimer);
  window.clearTimeout(state.outboundMailboxSyncTimer);
  state.pendingInboxPushEvent = null;
  state.inboxEventSource?.close();
  state.inboxEventSource = null;
  state.addresses = [];
  state.messages = [];
  state.recentMessages = [];
  state.selectedMessageIds.clear();
  state.blockedMessageIds.clear();
  state.currentMessageDetail = null;
  state.messageLoading = false;
  state.messageLoadError = false;
  state.status = null;
  state.inboxConfig = {
    configured: false,
    folder: "INBOX",
    sentFolder: "",
    junkFolder: "",
    trashFolder: "Deleted Messages",
  };
  state.smtpConfig = { configured: false };
  state.composePendingIcloudSend = null;

  byId("cookie-form").reset();
  byId("inbox-config-form").reset();
  byId("smtp-config-form").reset();
  setText("account-apple-id", "尚未检查");
  setText("account-name", "-");
  setText("account-region", "-");
  setText("account-maildomain", "-");
  setText("metric-addresses", 0);
  setText("metric-unused", 0);
  setText("metric-messages", 0);
  setText("metric-codes", 0);
  renderAddresses();
  renderRecentAddresses();
  renderMessages();
  renderCodes();
  renderRecentCodes();
  resetGeneratedOutput();
  resetComposeForm();
  closeCompose();

  ["address-label-dialog", "message-detail-dialog", "icloud-send-confirm-dialog"]
    .forEach((id) => {
      const dialog = byId(id);
      if (dialog?.open && typeof dialog.close === "function") {
        dialog.close();
      }
    });
}

async function reloadActiveAccount() {
  const results = await Promise.allSettled([
    loadStatus(),
    loadAddresses(),
    loadMessages(),
    loadRecentMessages(),
    loadInboxConfig(),
    loadSmtpConfig(),
  ]);
  connectInboxEvents();
  const failure = results.find((result) => result.status === "rejected");
  if (failure) {
    throw failure.reason;
  }
}

async function switchAccount(accountId) {
  if (
    accountControlsBusy()
    || !accountId
    || accountId === state.activeAccountId
  ) {
    renderAccountControls();
    return;
  }
  const previousId = state.activeAccountId;
  let activated = false;
  state.accountSwitching = true;
  renderAccountControls();
  try {
    const result = await api("/api/accounts/active", {
      method: "PUT",
      body: { id: accountId },
      accountTransition: true,
    });
    activated = true;
    applyAccountsSnapshot(result);
    applyRegion(activeAccount()?.region || "global");
    resetAccountScopedState();
    await reloadActiveAccount();
    toast("账户已切换", activeAccount()?.label || "iCloud 账户");
  } catch (error) {
    if (!activated) {
      state.activeAccountId = previousId;
      localStorage.setItem("hme-account-id", previousId);
      toast("账户切换失败", error.message, "error");
    } else {
      toast("账户数据加载失败", error.message, "error");
    }
  } finally {
    state.accountSwitching = false;
    renderAccountControls();
  }
}

async function handleRegionChange(region) {
  if (accountControlsBusy() || !state.activeAccountId || region === state.region) {
    return;
  }
  const context = captureAccountContext();
  const previousRegion = state.region;
  applyRegion(region);
  try {
    const result = await api(`/api/accounts/${encodeURIComponent(context.accountId)}`, {
      method: "PATCH",
      body: { region: state.region },
    });
    if (!isCurrentAccountContext(context)) {
      return;
    }
    applyAccountsSnapshot(result);
    if (state.status) {
      state.status.region = state.region;
    }
  } catch (error) {
    applyRegion(previousRegion);
    toast("区域更新失败", error.message, "error");
  }
}

function openAccountManager() {
  renderAccountControls();
  const dialog = byId("account-manager-dialog");
  if (typeof dialog.showModal === "function") {
    if (!dialog.open) {
      dialog.showModal();
    }
  } else {
    dialog.setAttribute("open", "");
  }
  window.requestAnimationFrame(() => {
    byId("account-edit-label").focus();
    byId("account-edit-label").select();
  });
}

function closeAccountManager() {
  const dialog = byId("account-manager-dialog");
  if (dialog.open && typeof dialog.close === "function") {
    dialog.close();
  } else {
    dialog.removeAttribute("open");
  }
}

async function handleAccountEdit(event) {
  event.preventDefault();
  if (!state.activeAccountId) {
    return;
  }
  const context = captureAccountContext();
  const accountId = context.accountId;
  const button = byId("account-save-button");
  try {
    const result = await withBusy(button, () => api(
      `/api/accounts/${encodeURIComponent(accountId)}`,
      {
        method: "PATCH",
        body: {
          label: byId("account-edit-label").value.trim(),
          region: byId("account-edit-region").value,
        },
      },
    ));
    if (!isCurrentAccountContext(context)) {
      return;
    }
    applyAccountsSnapshot(result);
    applyRegion(activeAccount()?.region || state.region);
    if (state.status) {
      state.status.region = state.region;
    }
    toast("账户设置已保存", activeAccount()?.label || "当前账户");
  } catch (_error) {
    // withBusy reports the error.
  } finally {
    renderAccountControls();
  }
}

async function handleAccountCreate(event) {
  event.preventDefault();
  if (accountControlsBusy()) {
    return;
  }
  const button = byId("account-create-button");
  state.accountSwitching = true;
  renderAccountControls();
  try {
    const result = await withBusy(button, () => api("/api/accounts", {
      method: "POST",
      body: {
        label: byId("account-create-label").value.trim(),
        region: byId("account-create-region").value,
      },
      accountTransition: true,
    }));
    applyAccountsSnapshot(result);
    applyRegion(result.account.region);
    resetAccountScopedState();
    byId("account-create-form").reset();
    try {
      await reloadActiveAccount();
    } catch (error) {
      toast("账户已添加，数据加载失败", error.message, "error");
    }
    toast("账户已添加", result.account.label);
  } catch (_error) {
    // withBusy reports the error.
  } finally {
    state.accountSwitching = false;
    renderAccountControls();
  }
}

async function handleAccountDelete() {
  const account = activeAccount();
  if (!account || account.protected) {
    return;
  }
  const confirmed = await confirmAction(
    `永久删除“${account.label}”及其本地地址、邮件和凭据？该操作无法撤销。`,
    "删除账户",
  );
  if (!confirmed) {
    return;
  }
  if (accountControlsBusy() || account.id !== state.activeAccountId) {
    renderAccountControls();
    return;
  }
  const button = byId("account-delete-button");
  state.accountSwitching = true;
  renderAccountControls();
  try {
    const result = await withBusy(button, () => api(
      `/api/accounts/${encodeURIComponent(account.id)}`,
      { method: "DELETE", accountTransition: true },
    ));
    applyAccountsSnapshot(result);
    applyRegion(activeAccount()?.region || "global");
    resetAccountScopedState();
    try {
      await reloadActiveAccount();
    } catch (error) {
      toast("账户已删除，数据加载失败", error.message, "error");
    }
    toast("账户已删除", account.label);
  } catch (_error) {
    // withBusy reports the error.
  } finally {
    state.accountSwitching = false;
    renderAccountControls();
  }
}

async function loadAddresses() {
  const requestId = ++state.addressLoadRequestId;
  const data = await api("/api/addresses?limit=500");
  if (requestId !== state.addressLoadRequestId) {
    return state.addresses;
  }
  state.addresses = data.items || [];
  renderAddresses();
  renderRecentAddresses();
  return state.addresses;
}

function filteredAddresses() {
  const query = state.addressSearch.trim().toLowerCase();
  return state.addresses.filter((row) => {
    if (state.addressFilter !== "all" && row.state !== state.addressFilter) {
      return false;
    }
    if (!query) {
      return true;
    }
    return `${row.email || ""} ${row.label || ""}`.toLowerCase().includes(query);
  });
}

function makeCell(label, child) {
  const cell = document.createElement("td");
  cell.dataset.label = label;
  if (typeof child === "string") {
    cell.textContent = child;
  } else if (child) {
    cell.appendChild(child);
  }
  return cell;
}


function resetAddressLabelEditor() {
  state.addressLabelEmail = null;
  byId("address-label-form").reset();
  byId("address-label-input").setCustomValidity("");
  setText("address-label-address", "-", "-");
}

function closeAddressLabelEditor() {
  if (state.addressLabelSaving) {
    return;
  }
  const dialog = byId("address-label-dialog");
  if (typeof dialog.close === "function" && dialog.open) {
    dialog.close();
  } else {
    dialog.removeAttribute("open");
    resetAddressLabelEditor();
  }
}

function setAddressLabelSaving(saving, scope = null) {
  state.addressLabelSaving = saving;
  const form = byId("address-label-form");
  const localButton = byId("address-label-local-button");
  const cloudButton = byId("address-label-save-button");
  form.setAttribute("aria-busy", String(saving));
  byId("address-label-input").disabled = saving;
  byId("address-label-close-button").disabled = saving;
  byId("address-label-cancel-button").disabled = saving;
  setBusy(localButton, saving && scope === "local");
  setBusy(cloudButton, saving && scope === "icloud");
  if (saving) {
    localButton.disabled = true;
    cloudButton.disabled = true;
  }
}

function openAddressLabelEditor(row) {
  state.addressLabelEmail = row.email;
  setText("address-label-address", row.email, "-");
  const input = byId("address-label-input");
  input.value = row.label || "";
  input.setCustomValidity("");
  const dialog = byId("address-label-dialog");
  if (typeof dialog.showModal === "function") {
    if (!dialog.open) {
      dialog.showModal();
    }
  } else {
    dialog.setAttribute("open", "");
  }
  window.requestAnimationFrame(() => {
    input.focus();
    input.select();
  });
}

async function saveAddressLabel(scope) {
  const email = state.addressLabelEmail;
  if (!email || state.addressLabelSaving) {
    return;
  }
  const input = byId("address-label-input");
  const label = input.value.trim();
  input.setCustomValidity("");
  if (scope === "icloud" && !label) {
    input.setCustomValidity("同步到 iCloud 的标签不能为空");
    input.reportValidity();
    return;
  }
  let result;
  setAddressLabelSaving(true, scope);
  try {
    const path = scope === "icloud"
      ? "/api/icloud/addresses/label"
      : "/api/addresses/label";
    const body = scope === "icloud"
      ? { email, label, region: state.region }
      : { email, label };
    result = await api(path, {
      method: "PATCH",
      body,
    });
  } catch (error) {
    toast(
      scope === "icloud" ? "iCloud 标签更新失败" : "本地标签更新失败",
      error.message,
      "error",
    );
    return;
  } finally {
    setAddressLabelSaving(false);
  }

  const row = state.addresses.find((item) => item.email === email);
  if (row) {
    Object.assign(row, result);
  }
  closeAddressLabelEditor();
  renderAddresses();
  renderRecentAddresses();
  toast(
    scope === "icloud" ? "iCloud 标签已更新" : "本地标签已更新",
    label || "已清空标签",
  );
}

function handleAddressLabelSave(event) {
  event.preventDefault();
  saveAddressLabel("icloud");
}

function handleAddressLabelLocalSave() {
  saveAddressLabel("local");
}

function makeAddressLabelButton(row) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "address-label-button";
  button.title = `修改 ${row.email} 的标签`;
  button.setAttribute("aria-label", button.title);
  button.appendChild(createTextElement("span", "", row.label || "无标签"));
  button.appendChild(makeIcon("pencil"));
  button.addEventListener("click", () => openAddressLabelEditor(row));
  return button;
}

async function updateAddressState(row, select, nextState) {
  const previousState = row.state;
  if (nextState === previousState) {
    return;
  }
  if (nextState === "trash") {
    const confirmed = await confirmAction(`将 ${row.email} 标记为废弃？`);
    if (!confirmed) {
      select.value = previousState;
      return;
    }
  }
  select.disabled = true;
  try {
    await api("/api/addresses/state", {
      method: "PATCH",
      body: { email: row.email, state: nextState },
    });
    row.state = nextState;
    toast("状态已更新", `${row.email} · ${STATE_LABELS[nextState]}`);
    renderAddresses();
    renderRecentAddresses();
    await loadStatus();
  } catch (error) {
    select.value = previousState;
    toast("状态更新失败", error.message, "error");
  } finally {
    select.disabled = false;
  }
}

async function deleteAddress(row, button) {
  const cloudAddress = row.source === "icloud" || row.source === "generated";
  const message = cloudAddress
    ? `永久删除 ${row.email}？该地址将从 iCloud 移除，且无法撤销。`
    : `从本地记录中删除 ${row.email}？该操作无法撤销。`;
  if (!await confirmAction(message)) {
    return;
  }

  button.disabled = true;
  try {
    const result = await api("/api/addresses", {
      method: "DELETE",
      body: { email: row.email, region: state.region },
    });
    state.addresses = state.addresses.filter((item) => item.email !== row.email);
    toast(
      result.scope === "icloud" ? "iCloud 地址已删除" : "本地记录已删除",
      row.email,
    );
    renderAddresses();
    renderRecentAddresses();
    await loadStatus();
  } catch (error) {
    toast("删除失败", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

function makeAddressActions(row) {
  const actions = document.createElement("div");
  actions.className = "row-actions";
  actions.appendChild(makeCopyButton(row.email, "邮箱地址"));
  if (row.state === "trash") {
    const deleteButton = document.createElement("button");
    deleteButton.type = "button";
    deleteButton.className = "copy-button delete-button";
    deleteButton.title = "永久删除";
    deleteButton.setAttribute("aria-label", `永久删除 ${row.email}`);
    deleteButton.appendChild(makeIcon("trash-2"));
    deleteButton.addEventListener("click", () => deleteAddress(row, deleteButton));
    actions.appendChild(deleteButton);
  }
  return actions;
}

function renderAddresses() {
  const body = byId("addresses-body");
  const empty = byId("addresses-empty");
  const rows = filteredAddresses();
  clearElement(body);
  empty.hidden = rows.length > 0;

  rows.forEach((row) => {
    const tableRow = document.createElement("tr");
    const email = createTextElement("code", "cell-primary", row.email);
    tableRow.appendChild(makeCell("邮箱地址", email));
    tableRow.appendChild(makeCell("标签", makeAddressLabelButton(row)));
    tableRow.appendChild(makeCell("来源", createTextElement("span", "cell-secondary", SOURCE_LABELS[row.source] || row.source || "-")));
    tableRow.appendChild(makeCell("更新时间", createTextElement("time", "cell-secondary", formatTime(row.updated_at))));

    const select = document.createElement("select");
    select.className = "state-select";
    select.name = "address-state";
    select.setAttribute("aria-label", `更新 ${row.email} 的状态`);
    Object.entries(STATE_LABELS).forEach(([value, label]) => {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = label;
      select.appendChild(option);
    });
    select.value = row.state;
    select.addEventListener("change", () => updateAddressState(row, select, select.value));
    tableRow.appendChild(makeCell("状态", select));
    tableRow.appendChild(makeCell("操作", makeAddressActions(row)));
    body.appendChild(tableRow);
  });
  renderIcons(body);
}

function renderRecentAddresses() {
  const container = byId("recent-addresses");
  clearElement(container);
  const rows = state.addresses.slice(0, 4);
  if (!rows.length) {
    container.appendChild(createTextElement("div", "empty-state compact-empty", "暂无本地地址"));
    return;
  }
  rows.forEach((row) => {
    const item = document.createElement("div");
    item.className = "compact-row";
    const main = document.createElement("div");
    main.className = "compact-row-main";
    main.appendChild(createTextElement("code", "", row.email));
    main.appendChild(createTextElement("span", "", row.label || SOURCE_LABELS[row.source] || "无标签"));
    item.appendChild(main);
    item.appendChild(createTextElement("span", "state-badge", STATE_LABELS[row.state] || row.state));
    container.appendChild(item);
  });
}

async function loadMessages({
  preserveSelection = false,
  preserveExisting = false,
} = {}) {
  const requestId = ++state.messageLoadRequestId;
  const previousMessages = state.messages;
  const previousBlockedMessageIds = state.blockedMessageIds;
  const previousSelectedMessageIds = new Set(state.selectedMessageIds);
  const params = new URLSearchParams({ limit: "500" });
  params.set("box", state.mailbox);
  if (state.messageSearch) {
    params.set("q", state.messageSearch);
  }
  if (state.messageFilter === "codes") {
    params.set("codes", "true");
  }
  state.messageLoading = true;
  state.messageLoadError = false;
  if (!preserveExisting) {
    state.messages = [];
  }
  if (!preserveSelection) {
    state.selectedMessageIds.clear();
  }
  renderMessages();
  renderCodes();
  try {
    const data = await api(`/api/messages?${params.toString()}`);
    if (requestId !== state.messageLoadRequestId) {
      return state.messages;
    }
    state.messageLoading = false;
    state.messages = data.items || [];
    state.blockedMessageIds = new Set(
      state.messages
        .filter((row) => messageOperationNeedsResolution(row))
        .map((row) => row.id),
    );
    const selectableIds = new Set(
      state.messages
        .filter(
          (row) => !state.blockedMessageIds.has(row.id)
            && !messageOperationIsActive(row),
        )
        .map((row) => row.id),
    );
    state.selectedMessageIds = preserveSelection
      ? new Set(
        [...previousSelectedMessageIds].filter((messageId) => selectableIds.has(messageId)),
      )
      : new Set();
    renderMessages();
    renderCodes();
    return state.messages;
  } catch (error) {
    if (requestId !== state.messageLoadRequestId) {
      return state.messages;
    }
    state.messageLoading = false;
    state.messageLoadError = true;
    state.messages = preserveExisting ? previousMessages : [];
    state.selectedMessageIds = preserveSelection
      ? previousSelectedMessageIds
      : new Set();
    state.blockedMessageIds = preserveExisting
      ? previousBlockedMessageIds
      : new Set();
    renderMessages();
    renderCodes();
    throw error;
  }
}

async function loadRecentMessages() {
  const requestId = ++state.recentMessageLoadRequestId;
  const data = await api("/api/messages?limit=4&codes=true&box=inbox");
  if (requestId !== state.recentMessageLoadRequestId) {
    return state.recentMessages;
  }
  state.recentMessages = data.items || [];
  renderRecentCodes();
  return state.recentMessages;
}

function visibleMessages() {
  return state.messageFilter === "codes"
    ? state.messages.filter((row) => row.code)
    : state.messages;
}

function messageIsInTrash(row) {
  const currentFolder = String(row.folder || "").toLocaleLowerCase();
  const trashFolder = String(state.inboxConfig.trashFolder || "Deleted Messages")
    .toLocaleLowerCase();
  return currentFolder === trashFolder;
}

function messageOperationIsActive(row) {
  return Number(row.operation_lease_until || 0) > Date.now() / 1000;
}

function messageOperationNeedsResolution(row) {
  return row.operation_action === "trash"
    && ["copying", "copy_unknown"].includes(row.operation_state)
    && !messageOperationIsActive(row);
}

function messageOperationHasResolutionMetadata(row) {
  return Boolean(
    row.operation_destination_folder
    && row.operation_updated_at,
  );
}

function messageSupportsAction(row, action) {
  if (messageOperationIsActive(row) || messageOperationNeedsResolution(row)) {
    return false;
  }
  if (row.operation_action && row.operation_action !== action) {
    return false;
  }
  return action !== "trash" || row.operation_action === "trash" || !messageIsInTrash(row);
}

function makeMessageSelection(row) {
  const label = document.createElement("label");
  label.className = "message-select-control";
  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.className = "selection-checkbox message-row-checkbox";
  checkbox.dataset.messageId = String(row.id);
  checkbox.checked = state.selectedMessageIds.has(row.id);
  checkbox.disabled = state.messageBatchBusy
    || state.inboxSyncing
    || state.messageLoading
    || messageOperationIsActive(row)
    || state.blockedMessageIds.has(row.id);
  checkbox.setAttribute(
    "aria-label",
    `选择邮件：${row.subject || row.sender || formatTime(row.received_at)}`,
  );
  checkbox.addEventListener("change", () => {
    if (checkbox.checked) {
      state.selectedMessageIds.add(row.id);
    } else {
      state.selectedMessageIds.delete(row.id);
    }
    updateMessageSelectionUi();
  });
  label.appendChild(checkbox);
  return label;
}

function updateMessageSelectionUi() {
  const mutationBusy = state.messageBatchBusy || state.inboxSyncing;
  const rowBusy = mutationBusy || state.messageLoading;
  const selectableRows = visibleMessages().filter(
    (row) => !state.blockedMessageIds.has(row.id) && !messageOperationIsActive(row),
  );
  const selectedRows = selectableRows.filter((row) => state.selectedMessageIds.has(row.id));
  const trashEligibleRows = selectedRows.filter((row) => messageSupportsAction(row, "trash"));
  const permanentEligibleRows = selectedRows.filter(
    (row) => messageSupportsAction(row, "permanent"),
  );
  document.querySelectorAll("[data-select-all-messages]").forEach((selectAll) => {
    selectAll.checked = selectableRows.length > 0
      && selectedRows.length === selectableRows.length;
    selectAll.indeterminate = selectedRows.length > 0
      && selectedRows.length < selectableRows.length;
    selectAll.disabled = rowBusy || selectableRows.length === 0;
  });
  setText("selected-message-count", selectedRows.length, "0");
  byId("message-batch-actions").hidden = selectedRows.length === 0;
  byId("batch-trash-button").disabled = rowBusy || trashEligibleRows.length === 0;
  byId("batch-permanent-button").disabled = rowBusy
    || permanentEligibleRows.length === 0;
  byId("message-search").disabled = mutationBusy;
  byId("sync-inbox-button").disabled = rowBusy;
  document.querySelectorAll("[data-message-filter]").forEach((button) => {
    button.disabled = mutationBusy
      || (state.mailbox === "sent" && button.dataset.messageFilter === "codes");
  });
  document.querySelectorAll("[data-mailbox]").forEach((button) => {
    const sentUnavailable = button.dataset.mailbox === "sent"
      && !sentMailboxConfigured();
    const junkUnavailable = button.dataset.mailbox === "junk"
      && !junkMailboxConfigured();
    button.disabled = mutationBusy || sentUnavailable || junkUnavailable;
    if (sentUnavailable) {
      button.title = "在设置中填写已发送文件夹后启用";
    } else if (junkUnavailable) {
      button.title = "在设置中填写垃圾邮件文件夹后启用";
    } else {
      button.title = "";
    }
  });
  document.querySelectorAll(".message-row-checkbox").forEach((checkbox) => {
    const messageId = Number(checkbox.dataset.messageId);
    const row = state.messages.find((message) => message.id === messageId);
    checkbox.disabled = rowBusy
      || state.blockedMessageIds.has(messageId)
      || (row ? messageOperationIsActive(row) : false);
  });
  document.querySelectorAll(".message-actions button").forEach((button) => {
    button.disabled = rowBusy || button.dataset.operationActive === "true";
  });
}

function toggleAllVisibleMessages(checked) {
  if (state.messageBatchBusy || state.inboxSyncing || state.messageLoading) {
    return;
  }
  visibleMessages().forEach((row) => {
    if (state.blockedMessageIds.has(row.id) || messageOperationIsActive(row)) {
      return;
    }
    if (checked) {
      state.selectedMessageIds.add(row.id);
    } else {
      state.selectedMessageIds.delete(row.id);
    }
  });
  renderMessages();
}

function makeMessageActionButton(icon, label, accessibleLabel, className, handler) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = `copy-button ${className}`;
  button.title = label;
  button.setAttribute("aria-label", accessibleLabel);
  button.appendChild(makeIcon(icon));
  button.addEventListener("click", handler);
  return button;
}

function focusMessageAction(messageId, action) {
  const selector = [
    `.message-actions button[data-message-id="${messageId}"]`,
    `[data-message-action="${action}"]`,
  ].join("");
  const target = document.querySelector(selector);
  const focusTarget = target && !target.disabled
    ? target
    : byId("sync-inbox-button");
  focusTarget?.focus();
}

function applyMessageDeletion(row, title) {
  const deletedIndex = state.messages.findIndex((messageRow) => messageRow.id === row.id);
  state.blockedMessageIds.delete(row.id);
  state.selectedMessageIds.delete(row.id);
  state.messages = state.messages.filter((messageRow) => messageRow.id !== row.id);
  state.recentMessages = state.recentMessages.filter(
    (messageRow) => messageRow.id !== row.id,
  );
  renderMessages();
  renderCodes();
  renderRecentCodes();
  const remainingRows = [...byId("messages-body").querySelectorAll("tr")];
  const nextRow = remainingRows[Math.min(deletedIndex, remainingRows.length - 1)];
  (nextRow?.querySelector(".message-actions button") || byId("sync-inbox-button"))?.focus();
  toast(title, row.subject || "(无主题)");
  loadStatus().catch((error) => toast("状态刷新失败", error.message, "error"));
}

async function reconcileMessageDelete(row, action, error, focusAfterLoad = true) {
  const reconcileCodes = new Set([
    "message_not_found",
    "message_reference_stale",
    "message_operation_in_progress",
    "message_operation_conflict",
    "message_operation_unknown",
    "message_delete_failed",
  ]);
  if (error.code === "message_operation_unknown") {
    state.blockedMessageIds.add(row.id);
    state.selectedMessageIds.delete(row.id);
  }
  if (!error.code || reconcileCodes.has(error.code)) {
    try {
      await api("/api/inbox/sync", {
        method: "POST",
        body: { limit: 200 },
      });
    } catch (_error) {
      // The local cache is still reloaded below when IMAP is temporarily unavailable.
    }
  }

  let messagesReloaded = false;
  try {
    await loadMessages({ preserveSelection: true, preserveExisting: true });
    messagesReloaded = true;
  } catch (_error) {
    // Keep the current row in place if the cache cannot be reloaded.
  }
  try {
    await loadStatus();
  } catch (_error) {
    // The delete result remains visible even if the status summary cannot refresh.
  }
  if (messagesReloaded && focusAfterLoad) {
    focusMessageAction(
      row.id,
      error.code === "message_operation_unknown" ? "resolve" : action,
    );
  }
  return messagesReloaded;
}

async function deleteMessage(row, action, actions) {
  if (state.messageBatchBusy || state.inboxSyncing || state.messageLoading) {
    return;
  }
  const subject = row.subject || "(无主题)";
  const permanent = action === "permanent";
  const message = permanent
    ? `永久删除“${subject}”？该邮件将从服务器移除且无法恢复。`
    : `确定将“${subject}”移到服务器废纸篓？`;
  const confirmed = await confirmAction(message, permanent ? "永久删除" : "移到废纸篓");
  if (!confirmed) {
    return;
  }

  const buttons = [...actions.querySelectorAll("button")];
  buttons.forEach((button) => setBusy(button, true));
  try {
    await api("/api/messages", {
      method: "DELETE",
      body: { id: row.id, action },
    });
    applyMessageDeletion(
      row,
      permanent ? "邮件已永久删除" : "邮件已移到废纸篓",
    );
  } catch (error) {
    toast(permanent ? "永久删除失败" : "移动失败", error.message, "error");
    const reconciled = await reconcileMessageDelete(row, action, error);
    if (!reconciled) {
      buttons.forEach((button) => setBusy(button, false));
    }
  }
}

async function batchDeleteMessages(action) {
  if (state.messageBatchBusy || state.inboxSyncing || state.messageLoading) {
    return;
  }
  const selectedRows = visibleMessages().filter(
    (row) => state.selectedMessageIds.has(row.id),
  );
  const rows = selectedRows.filter((row) => messageSupportsAction(row, action));
  const skippedRows = selectedRows.length - rows.length;
  if (!rows.length) {
    if (selectedRows.length) {
      toast("无法执行批量操作", "所选邮件已有其他待处理操作或不适用于此操作", "error");
    }
    return;
  }
  const permanent = action === "permanent";
  const skippedNotice = skippedRows
    ? `，另有 ${skippedRows} 封不适用或有其他待处理操作`
    : "";
  const message = permanent
    ? `永久删除选中的 ${rows.length} 封邮件？这些邮件将从服务器移除且无法恢复。`
    : `将选中的 ${rows.length} 封邮件移到服务器废纸篓${skippedNotice}？`;
  const confirmed = await confirmAction(
    message,
    permanent ? "永久删除" : "移到废纸篓",
  );
  if (!confirmed) {
    return;
  }

  const batchButtons = [byId("batch-trash-button"), byId("batch-permanent-button")];
  state.messageBatchBusy = true;
  updateMessageSelectionUi();
  batchButtons.forEach((button) => setBusy(button, true));
  const completedIds = new Set();
  let failure = null;
  try {
    for (const row of rows) {
      try {
        await api("/api/messages", {
          method: "DELETE",
          body: { id: row.id, action },
        });
        completedIds.add(row.id);
      } catch (error) {
        failure = { row, error };
        break;
      }
    }

    completedIds.forEach((messageId) => {
      state.selectedMessageIds.delete(messageId);
      state.blockedMessageIds.delete(messageId);
    });
    if (completedIds.size) {
      state.messages = state.messages.filter((row) => !completedIds.has(row.id));
      state.recentMessages = state.recentMessages.filter(
        (row) => !completedIds.has(row.id),
      );
      renderMessages();
      renderCodes();
      renderRecentCodes();
    }

    if (failure) {
      toast(
        permanent ? "批量永久删除已停止" : "批量移动已停止",
        `已完成 ${completedIds.size} 封；${failure.error.message}`,
        "error",
      );
      await reconcileMessageDelete(failure.row, action, failure.error, false);
    } else {
      toast(
        permanent ? "批量永久删除完成" : "批量移动完成",
        `已处理 ${completedIds.size} 封邮件${skippedNotice}`,
      );
      loadStatus().catch((error) => toast("状态刷新失败", error.message, "error"));
    }
  } finally {
    state.messageBatchBusy = false;
    batchButtons.forEach((button) => setBusy(button, false));
    updateMessageSelectionUi();
    if (failure) {
      focusMessageAction(
        failure.row.id,
        failure.error.code === "message_operation_unknown" ? "resolve" : action,
      );
    } else {
      (byId("message-search") || byId("sync-inbox-button"))?.focus();
    }
  }
}

function requestMessageResolution(row) {
  const dialog = byId("message-resolution-dialog");
  const subject = row.subject || "(无主题)";
  const trashFolder = row.operation_destination_folder
    || state.inboxConfig.trashFolder
    || "Deleted Messages";
  setText(
    "message-resolution-text",
    `请先在服务器邮箱的“${trashFolder}”中检查“${subject}”，再选择检查结果。`,
  );
  if (!dialog || typeof dialog.showModal !== "function") {
    toast("浏览器不支持此操作", "请使用最新版 Chrome 或 Edge", "error");
    return Promise.resolve(null);
  }
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => {
      resolve(["copied", "not_copied"].includes(dialog.returnValue)
        ? dialog.returnValue
        : null);
    }, { once: true });
    dialog.showModal();
  });
}

async function resolveMessageMove(row, actions) {
  if (state.messageBatchBusy || state.inboxSyncing || state.messageLoading) {
    return;
  }
  if (!messageOperationHasResolutionMetadata(row)) {
    toast("邮件状态待刷新", "同步收件箱后再处理未确认的移动", "error");
    return;
  }
  const resolution = await requestMessageResolution(row);
  if (!resolution) {
    return;
  }
  const buttons = [...actions.querySelectorAll("button")];
  buttons.forEach((button) => setBusy(button, true));
  try {
    await api("/api/messages/resolve", {
      method: "POST",
      body: {
        id: row.id,
        resolution,
        destinationFolder: row.operation_destination_folder,
        operationUpdatedAt: row.operation_updated_at,
      },
    });
    applyMessageDeletion(row, "邮件已移到废纸篓");
  } catch (error) {
    toast("处理未确认移动失败", error.message, "error");
    const reconciled = await reconcileMessageDelete(row, "resolve", error);
    if (!reconciled) {
      buttons.forEach((button) => setBusy(button, false));
    }
  }
}

function makeMessageActions(row) {
  const actions = document.createElement("div");
  actions.className = "row-actions message-actions";
  const targetLabel = row.subject || row.sender || `邮件 ${formatTime(row.received_at)}`;
  const blocked = state.blockedMessageIds.has(row.id);

  if (messageOperationIsActive(row)) {
    const activeButton = makeMessageActionButton(
      "loader-circle",
      "邮件操作处理中",
      `“${targetLabel}”正在执行邮件操作`,
      "resolve-message-button",
      () => {},
    );
    activeButton.dataset.messageId = String(row.id);
    activeButton.dataset.messageAction = row.operation_action || "pending";
    activeButton.dataset.operationActive = "true";
    activeButton.disabled = true;
    actions.appendChild(activeButton);
    return actions;
  }

  if (blocked) {
    if (!messageOperationHasResolutionMetadata(row)) {
      const refreshButton = makeMessageActionButton(
        "refresh-cw",
        "邮件状态待刷新",
        `“${targetLabel}”的邮件状态待刷新`,
        "resolve-message-button",
        () => {},
      );
      refreshButton.dataset.messageId = String(row.id);
      refreshButton.dataset.messageAction = "refresh";
      refreshButton.dataset.operationActive = "true";
      refreshButton.disabled = true;
      actions.appendChild(refreshButton);
      return actions;
    }
    const resolveButton = makeMessageActionButton(
      "circle-help",
      "处理未确认的移动",
      `处理“${targetLabel}”未确认的移动结果`,
      "resolve-message-button",
      () => resolveMessageMove(row, actions),
    );
    resolveButton.dataset.messageId = String(row.id);
    resolveButton.dataset.messageAction = "resolve";
    actions.appendChild(resolveButton);
    return actions;
  }

  if (!messageIsSent(row) && row.hme_address && row.sender) {
    const replyButton = makeMessageActionButton(
      "reply",
      "回复",
      `使用隐藏地址回复“${targetLabel}”`,
      "reply-message-button",
      () => openReplyFromRow(row),
    );
    replyButton.dataset.messageId = String(row.id);
    replyButton.dataset.messageAction = "reply";
    actions.appendChild(replyButton);
  }

  if (row.operation_action === "trash" || (!row.operation_action && !messageIsInTrash(row))) {
    const trashButton = makeMessageActionButton(
      "archive-x",
      "移到废纸篓",
      `将“${targetLabel}”移到废纸篓`,
      "trash-message-button",
      () => deleteMessage(row, "trash", actions),
    );
    trashButton.dataset.messageId = String(row.id);
    trashButton.dataset.messageAction = "trash";
    actions.appendChild(trashButton);
  }
  if (!row.operation_action || row.operation_action === "permanent") {
    const permanentButton = makeMessageActionButton(
      "trash-2",
      "永久删除",
      `永久删除“${targetLabel}”`,
      "delete-button",
      () => deleteMessage(row, "permanent", actions),
    );
    permanentButton.dataset.messageId = String(row.id);
    permanentButton.dataset.messageAction = "permanent";
    actions.appendChild(permanentButton);
  }
  return actions;
}

function closeMessageDetail() {
  state.messageDetailRequestId += 1;
  state.currentMessageDetail = null;
  state.messageDetailMode = "text";
  resetMessageDetailRemoteImages();
  clearMessageDetailHtml();
  const dialog = byId("message-detail-dialog");
  if (typeof dialog.close === "function" && dialog.open) {
    dialog.close();
  } else {
    dialog.removeAttribute("open");
  }
}

function clearMessageDetailHtml() {
  byId("message-detail-html").removeAttribute("src");
}

function currentMessageDetailRenderKey() {
  const messageId = state.currentMessageDetail?.id || "none";
  const imageMode = state.messageDetailRemoteImages ? "remote" : "private";
  return `${messageId}:${imageMode}`;
}

function renderMessageDetailImageControl() {
  const button = byId("message-detail-images-button");
  const showControl = state.messageDetailMode === "html"
    && state.messageDetailRemoteImageCount > 0;
  button.hidden = !showControl;
  button.setAttribute("aria-pressed", String(state.messageDetailRemoteImages));
  button.setAttribute(
    "aria-label",
    state.messageDetailRemoteImages
      ? "隐藏当前邮件中的远程图片"
      : "显示当前邮件中的远程图片",
  );
  button.title = state.messageDetailRemoteImages
    ? "隐藏当前邮件中的远程图片"
    : "加载当前邮件中的远程图片；发件方可能获知图片已打开";
  setText(
    "message-detail-images-label",
    state.messageDetailRemoteImages ? "隐藏图片" : "显示图片",
    "显示图片",
  );
}

function resetMessageDetailRemoteImages() {
  state.messageDetailRemoteImages = false;
  state.messageDetailRemoteImageCount = 0;
  renderMessageDetailImageControl();
}

function handleMessageDetailViewerMessage(event) {
  const htmlView = byId("message-detail-html");
  if (
    event.source !== htmlView.contentWindow
    || event.origin !== "null"
  ) {
    return;
  }

  if (event.data?.type === "ic-veilmail:viewer-ready") {
    if (state.messageDetailMode !== "html" || !state.currentMessageDetail?.body_html) {
      return;
    }
    event.source.postMessage(
      {
        type: "ic-veilmail:render-message",
        html: state.currentMessageDetail.body_html,
        allowRemoteImages: state.messageDetailRemoteImages,
        imageProxyBase: `/api/messages/${encodeURIComponent(state.currentMessageDetail.id)}/image?account=${encodeURIComponent(state.activeAccountId)}`,
        renderKey: currentMessageDetailRenderKey(),
      },
      "*",
    );
    return;
  }

  if (
    event.data?.type === "ic-veilmail:viewer-rendered"
    && event.data.renderKey === currentMessageDetailRenderKey()
  ) {
    const imageCount = Number(event.data.remoteImageCount);
    state.messageDetailRemoteImageCount = Number.isFinite(imageCount)
      ? Math.max(0, imageCount)
      : 0;
    renderMessageDetailImageControl();
  }
}

function setMessageDetailMode(mode) {
  const detail = state.currentMessageDetail;
  const hasHtml = Boolean(detail?.body_html?.trim());
  const nextMode = mode === "html" && hasHtml ? "html" : "text";
  const htmlView = byId("message-detail-html");
  const textView = byId("message-detail-body");
  const htmlButton = byId("message-detail-view-html");
  const textButton = byId("message-detail-view-text");

  state.messageDetailMode = nextMode;
  htmlButton.disabled = !hasHtml;
  htmlButton.setAttribute("aria-pressed", String(nextMode === "html"));
  textButton.setAttribute("aria-pressed", String(nextMode === "text"));
  htmlView.hidden = nextMode !== "html";
  textView.hidden = nextMode !== "text";
  renderMessageDetailImageControl();
  clearMessageDetailHtml();
  if (nextMode === "html") {
    htmlView.src = state.messageDetailRemoteImages
      ? `${MESSAGE_VIEWER_URL}&remote=1`
      : MESSAGE_VIEWER_URL;
  }
}

function populateMessageDetail(row, { loading = false } = {}) {
  const sentMailbox = messageIsSent(row);
  const junkMailbox = messageIsJunk(row);
  setText("message-detail-title", row.subject || "(无主题)", "(无主题)");
  setText("message-detail-sender-label", sentMailbox ? "邮件头发件人" : "发件人");
  setText("message-detail-sender", row.sender || "-", "-");
  setText("message-detail-recipients", row.recipients || "-", "-");
  setText("message-detail-address-label", sentMailbox ? "隐私发件地址" : "隐藏邮箱");
  setText("message-detail-time-label", sentMailbox ? "发送时间" : "接收时间");
  setText(
    "message-detail-address",
    sentMailbox ? row.hme_address || "未识别" : row.hme_address || "-",
    "-",
  );
  setText("message-detail-time", formatFullTime(row.received_at), "-");

  const code = row.code || "";
  byId("message-detail-code-row").hidden = !code;
  setText("message-detail-code", code || "-", "-");
  byId("message-detail-copy-code").disabled = !code;

  const body = loading ? "正在加载正文..." : (row.body || "(无正文)");
  setText("message-detail-body", body, "(无正文)");
  byId("message-detail-copy-body").disabled = loading || !row.body;
  const detailNote = byId("message-detail-note");
  detailNote.textContent = sentMailbox
    ? "这封旧邮件目前只有本地摘要，再次同步邮件后可补全正文。"
    : junkMailbox
      ? "这封旧邮件目前只有本地摘要，再次同步垃圾邮件后可补全正文。"
      : "这封旧邮件目前只有本地摘要，再次同步收件箱后可补全正文。";
  detailNote.hidden = loading || row.body_complete !== false;
  const replyButton = byId("message-detail-reply-button");
  replyButton.disabled = loading || !row.can_reply_via_hme;
  replyButton.title = row.can_reply_via_hme
    ? "使用原隐藏地址回复"
    : "这封邮件没有可用的隐藏地址回复路由";
  state.currentMessageDetail = loading ? null : row;
  resetMessageDetailRemoteImages();
  setMessageDetailMode(!loading && row.body_html ? "html" : "text");
}

async function openMessageDetail(row) {
  const dialog = byId("message-detail-dialog");
  const requestId = state.messageDetailRequestId + 1;
  state.messageDetailRequestId = requestId;
  populateMessageDetail(row, { loading: true });
  if (typeof dialog.showModal === "function") {
    if (!dialog.open) {
      dialog.showModal();
    }
  } else {
    dialog.setAttribute("open", "");
  }

  try {
    const detail = await api(`/api/messages/${encodeURIComponent(row.id)}`);
    if (requestId !== state.messageDetailRequestId || !dialog.open) {
      return;
    }
    populateMessageDetail(detail);
  } catch (error) {
    if (requestId !== state.messageDetailRequestId || !dialog.open) {
      return;
    }
    setText("message-detail-body", `正文加载失败：${error.message}`, "正文加载失败");
    state.currentMessageDetail = null;
    setMessageDetailMode("text");
    byId("message-detail-copy-body").disabled = true;
    byId("message-detail-note").hidden = true;
    toast("邮件详情加载失败", error.message, "error");
  }
}

async function openReplyFromRow(row) {
  const context = captureAccountContext();
  try {
    const detail = await api(`/api/messages/${encodeURIComponent(row.id)}`);
    if (!isCurrentAccountContext(context)) {
      return;
    }
    openReplyCompose(detail);
  } catch (error) {
    if (isCurrentAccountContext(context)) {
      toast("无法回复邮件", error.message, "error");
    }
  }
}

function renderMessages() {
  const body = byId("messages-body");
  const empty = byId("messages-empty");
  const rows = visibleMessages();
  const sentMailbox = state.mailbox === "sent";
  const junkMailbox = state.mailbox === "junk";
  byId("code-strip").hidden = sentMailbox;
  setText("message-address-heading", sentMailbox ? "发件身份" : "隐藏邮箱");
  setText("message-contact-heading", sentMailbox ? "收件人" : "发件人");
  byId("messages-table").setAttribute(
    "aria-label",
    sentMailbox
      ? "本地已发送邮件"
      : junkMailbox
        ? "本地垃圾邮件"
        : "本地收件箱邮件",
  );
  byId("message-search").placeholder = sentMailbox
    ? "搜索收件人、主题或正文"
    : "搜索发件人、主题或邮箱";
  clearElement(body);
  empty.hidden = rows.length > 0;
  if (!rows.length) {
    if (state.messageLoading) {
      setText("messages-empty-title", "正在加载邮件");
      setText("messages-empty-detail", "请稍候");
    } else if (state.messageLoadError) {
      setText("messages-empty-title", "邮件加载失败");
      setText("messages-empty-detail", "检查本地服务后重试");
    } else if (state.messageSearch) {
      setText("messages-empty-title", "没有匹配的邮件");
      setText("messages-empty-detail", "尝试其他发件人、主题、邮箱或正文关键词");
    } else if (state.messageFilter === "codes") {
      setText("messages-empty-title", "暂无验证码邮件");
      setText("messages-empty-detail", "切换到全部邮件或同步邮件");
    } else {
      setText(
        "messages-empty-title",
        sentMailbox ? "暂无已发送邮件" : junkMailbox ? "垃圾邮件为空" : "本地收件箱为空",
      );
      setText(
        "messages-empty-detail",
        sentMailbox
          ? "同步邮件后显示服务器已发送文件夹"
          : junkMailbox
            ? "同步邮件后显示服务器垃圾邮件文件夹"
            : "配置 IMAP 后同步邮件",
      );
    }
  }

  rows.forEach((row) => {
    const tableRow = document.createElement("tr");
    tableRow.className = "message-table-row";
    tableRow.addEventListener("click", (event) => {
      if (event.target.closest?.("button, input, label, a, select")) {
        return;
      }
      openMessageDetail(row);
    });
    tableRow.appendChild(makeCell("选择", makeMessageSelection(row)));
    tableRow.appendChild(makeCell("时间", createTextElement("time", "cell-secondary", formatTime(row.received_at))));
    tableRow.appendChild(makeCell(
      sentMailbox ? "发件身份" : "隐藏邮箱",
      createTextElement("code", "cell-primary", row.hme_address || row.sender || "-"),
    ));
    tableRow.appendChild(makeCell(
      sentMailbox ? "收件人" : "发件人",
      createTextElement(
        "span",
        "cell-secondary",
        sentMailbox ? row.recipients || "-" : row.sender || "-",
      ),
    ));

    const subject = document.createElement("button");
    subject.type = "button";
    subject.className = "message-subject-button cell-primary";
    subject.textContent = row.subject || "(无主题)";
    subject.title = `打开邮件：${row.subject || "(无主题)"}`;
    subject.setAttribute("aria-label", subject.title);
    subject.addEventListener("click", (event) => {
      event.stopPropagation();
      openMessageDetail(row);
    });
    tableRow.appendChild(makeCell("主题", subject));

    const codeCell = document.createElement("div");
    if (row.code) {
      codeCell.className = "message-code-cell";
      codeCell.appendChild(createTextElement("code", "message-code", row.code));
      codeCell.appendChild(makeCopyButton(row.code, "验证码"));
    } else {
      codeCell.textContent = "-";
    }
    tableRow.appendChild(makeCell("验证码", codeCell));
    tableRow.appendChild(makeCell("操作", makeMessageActions(row)));
    body.appendChild(tableRow);
  });
  renderIcons(body);
  updateMessageSelectionUi();
}

function renderCodes() {
  const container = byId("code-grid");
  clearElement(container);
  const rows = state.messages.filter((row) => row.code).slice(0, 8);
  setText("codes-count", `${rows.length} 条`, "0 条");
  if (!rows.length) {
    const empty = createTextElement("div", "empty-state compact-empty", "暂无可复制验证码");
    container.appendChild(empty);
    return;
  }
  rows.forEach((row) => {
    const item = document.createElement("article");
    item.className = "code-item";
    const main = document.createElement("div");
    main.className = "code-item-main";
    main.appendChild(createTextElement("code", "", row.code));
    main.appendChild(createTextElement("span", "", row.subject || row.sender || "验证码邮件"));
    item.appendChild(main);
    item.appendChild(makeCopyButton(row.code, "验证码"));
    container.appendChild(item);
  });
  renderIcons(container);
}

function renderRecentCodes() {
  const container = byId("recent-codes");
  clearElement(container);
  const rows = state.recentMessages.filter((row) => row.code).slice(0, 4);
  if (!rows.length) {
    container.appendChild(createTextElement("div", "empty-state compact-empty", "暂无验证码"));
    return;
  }
  rows.forEach((row) => {
    const item = document.createElement("div");
    item.className = "compact-row";
    const main = document.createElement("div");
    main.className = "compact-row-main";
    main.appendChild(createTextElement("strong", "", row.subject || "验证码邮件"));
    main.appendChild(createTextElement("span", "", row.sender || formatTime(row.received_at)));
    item.appendChild(main);
    const code = createTextElement("button", "text-button compact-code", row.code);
    code.type = "button";
    code.title = "复制验证码";
    code.addEventListener("click", () => copyText(row.code, "验证码"));
    item.appendChild(code);
    container.appendChild(item);
  });
}

function resetGeneratedOutput() {
  const output = byId("generation-output");
  clearElement(output);
  const empty = document.createElement("div");
  empty.className = "empty-state compact-empty";
  empty.appendChild(makeIcon("mail-plus"));
  empty.appendChild(createTextElement("strong", "", "等待生成"));
  empty.appendChild(createTextElement("span", "", "新地址将出现在这里"));
  output.appendChild(empty);
  renderIcons(output);
}

function renderGenerated(result) {
  const output = byId("generation-output");
  clearElement(output);
  const list = document.createElement("div");
  list.className = "generated-list";
  const routes = Array.isArray(result.routes) ? result.routes : [];
  const generatedItems = routes.length
    ? routes
    : result.emails.map((email) => ({ email }));
  generatedItems.forEach((route) => {
    const email = route.email;
    const item = document.createElement("div");
    item.className = "generated-item";
    const reused = route.reusedExistingAddress === true;
    item.appendChild(makeIcon(reused ? "rotate-ccw" : "circle-check"));
    if (route.recipient) {
      item.classList.add("has-route");
      if (reused) {
        item.classList.add("is-reused");
      }
      const content = document.createElement("div");
      content.className = "generated-item-content";
      content.appendChild(createTextElement("code", "", email));
      content.appendChild(createTextElement(
        "span",
        "generated-route-recipient",
        `路由：${route.recipient}`,
      ));
      item.appendChild(content);
      item.appendChild(createTextElement(
        "span",
        "generated-route-state",
        reused ? "复用" : "新建",
      ));
    } else {
      item.appendChild(createTextElement("code", "", email));
    }
    item.appendChild(makeCopyButton(email, "邮箱地址"));
    list.appendChild(item);
  });
  output.appendChild(list);
  renderIcons(output);
}

function setGenerationMode(mode) {
  if (!["reserve", "mail-route"].includes(mode)) {
    return;
  }
  state.generationMode = mode;
  const mailRouteMode = mode === "mail-route";
  byId("generate-mode-reserve").setAttribute("aria-pressed", String(!mailRouteMode));
  byId("generate-mode-mail-route").setAttribute("aria-pressed", String(mailRouteMode));
  byId("generate-recipient-field").hidden = !mailRouteMode;
  byId("generate-recipient").required = mailRouteMode;
  setText(
    "generate-button-label",
    mailRouteMode ? "建立发件路由" : "生成并保留",
  );
  const icon = byId("generate-button").querySelector("[data-lucide]");
  icon.dataset.lucide = mailRouteMode ? "route" : "plus";
  renderIcons(byId("generate-button"));
}

async function handleGenerate(event) {
  event.preventDefault();
  const context = captureAccountContext();
  const button = byId("generate-button");
  const label = byId("generate-label").value.trim();
  const count = Number.parseInt(byId("generate-count").value, 10);
  const mailRouteMode = state.generationMode === "mail-route";
  const endpoint = mailRouteMode ? "/api/generate/mail-routes" : "/api/generate";
  const body = { label, count, region: state.region };
  if (mailRouteMode) {
    body.recipient = byId("generate-recipient").value.trim();
  }
  try {
    const result = await withBusy(button, () => api(endpoint, {
      method: "POST",
      body,
    }));
    if (!isCurrentAccountContext(context)) {
      return;
    }
    renderGenerated(result);
    if (mailRouteMode) {
      const routes = Array.isArray(result.routes) ? result.routes : [];
      const reused = routes.filter((route) => route.reusedExistingAddress).length;
      const created = routes.length - reused;
      toast(
        reused ? "发件路由已处理" : "发件路由已建立",
        `新建 ${created} 个，复用 ${reused} 个隐藏地址`,
        reused ? "warning" : "success",
      );
    } else {
      toast("生成完成", `成功保留 ${result.generated} 个地址`);
    }
    if (result.failures.length) {
      toast("部分请求失败", `${result.failures.length} 个地址未完成`, "error");
    }
    await Promise.all([loadStatus(), loadAddresses()]);
  } catch (_error) {
    // withBusy reports the error.
  }
}

async function handleCloudSync() {
  const button = byId("sync-icloud-button");
  try {
    const result = await withBusy(button, () => api("/api/icloud/sync", {
      method: "POST",
      body: { region: state.region },
    }));
    const matched = Number(result.sentRoutesMatched || 0);
    toast(
      "iCloud 同步完成",
      matched
        ? `已处理 ${result.synced} 个地址，并识别 ${matched} 封隐私发件邮件`
        : `已处理 ${result.synced} 个地址`,
    );
    await Promise.all([loadStatus(), loadAddresses(), loadMessages()]);
  } catch (_error) {
    // withBusy reports the error.
  }
}

async function handleInboxSync() {
  if (state.messageBatchBusy || state.inboxSyncing || state.messageLoading) {
    return;
  }
  const button = byId("sync-inbox-button");
  state.inboxSyncing = true;
  updateMessageSelectionUi();
  try {
    const result = await withBusy(button, () => api("/api/inbox/sync", {
      method: "POST",
      body: { limit: 100 },
    }));
    state.selectedMessageIds.clear();
    const syncErrors = [
      result.sentError ? `已发送：${result.sentError}` : "",
      result.junkError ? `垃圾邮件：${result.junkError}` : "",
    ].filter(Boolean);
    if (syncErrors.length) {
      toast(
        "部分邮箱同步失败",
        syncErrors.join("；"),
        "warning",
      );
    } else {
      toast(
        "邮件同步完成",
        `收件箱新增 ${result.inboxInserted || 0} 封，已发送新增 ${result.sentInserted || 0} 封，垃圾邮件新增 ${result.junkInserted || 0} 封`,
      );
    }
    const refreshResults = await Promise.allSettled([
      loadStatus(),
      loadMessages(),
      loadRecentMessages(),
      loadAddresses(),
    ]);
    const refreshFailure = refreshResults.find((result) => result.status === "rejected");
    if (refreshFailure) {
      toast(
        "同步后部分数据刷新失败",
        refreshFailure.reason?.message || "请稍后重试",
        "error",
      );
    }
  } catch (_error) {
    // withBusy reports the error.
  } finally {
    state.inboxSyncing = false;
    updateMessageSelectionUi();
  }
}

function parseInboxEvent(event) {
  try {
    return JSON.parse(event.data);
  } catch (_error) {
    return null;
  }
}

function scheduleInboxPushRefresh(event) {
  const previous = state.pendingInboxPushEvent;
  state.pendingInboxPushEvent = {
    ...previous,
    ...event,
    inserted: Number(previous?.inserted || 0) + Number(event?.inserted || 0),
  };
  window.clearTimeout(state.inboxPushRefreshTimer);
  state.inboxPushRefreshTimer = window.setTimeout(refreshInboxFromPush, 180);
}

async function refreshInboxFromPush() {
  const context = captureAccountContext();
  if (state.messageBatchBusy || state.inboxSyncing || state.messageLoading) {
    state.inboxPushRefreshTimer = window.setTimeout(refreshInboxFromPush, 800);
    return;
  }

  const event = state.pendingInboxPushEvent;
  state.pendingInboxPushEvent = null;
  if (event?.accountId && event.accountId !== context.accountId) {
    return;
  }
  const results = await Promise.allSettled([
    loadStatus(),
    loadMessages({ preserveSelection: true, preserveExisting: true }),
    loadRecentMessages(),
    loadAddresses(),
  ]);
  if (!isCurrentAccountContext(context)) {
    return;
  }
  const failure = results.find((result) => result.status === "rejected");
  if (failure) {
    toast(
      "新邮件刷新失败",
      failure.reason?.message || "请稍后重试",
      "error",
    );
  } else if (event?.reason === "idle" && Number(event.inserted || 0) > 0) {
    toast("收到新邮件", `已自动同步 ${event.inserted} 封邮件`);
  }
  if (state.pendingInboxPushEvent) {
    window.clearTimeout(state.inboxPushRefreshTimer);
    state.inboxPushRefreshTimer = window.setTimeout(refreshInboxFromPush, 180);
  }
}

function connectInboxEvents() {
  if (!("EventSource" in window)) {
    renderInboxPushStatus({
      status: "unsupported",
      lastError: "当前浏览器不支持实时事件",
    });
    return;
  }
  state.inboxEventSource?.close();
  const accountId = state.activeAccountId;
  const eventPath = accountId
    ? `/api/events?account=${encodeURIComponent(accountId)}`
    : "/api/events";
  const eventSource = new EventSource(eventPath);
  state.inboxEventSource = eventSource;
  const isCurrentSource = (payload = null) => (
    state.inboxEventSource === eventSource
    && state.activeAccountId === accountId
    && (!payload?.accountId || payload.accountId === accountId)
  );
  eventSource.addEventListener("inbox_status", (event) => {
    const payload = parseInboxEvent(event);
    if (!payload || !isCurrentSource(payload)) {
      return;
    }
    if (state.status) {
      state.status.inboxPush = {
        ...(state.status.inboxPush || {}),
        ...payload,
      };
    }
    renderInboxPushStatus(payload);
  });
  eventSource.addEventListener("inbox_updated", (event) => {
    const payload = parseInboxEvent(event);
    if (payload && isCurrentSource(payload)) {
      scheduleInboxPushRefresh(payload);
    }
  });
  eventSource.onerror = () => {
    if (!isCurrentSource()) {
      return;
    }
    const current = state.status?.inboxPush;
    if (current?.status === "connected") {
      renderInboxPushStatus({
        ...current,
        status: "reconnecting",
        lastError: "页面事件通道正在重连",
      });
    }
  };
}

async function handleCookieSave(event) {
  event.preventDefault();
  const button = byId("save-cookie-button");
  const content = byId("cookie-content").value.trim();
  try {
    await withBusy(button, () => api("/api/cookie", {
      method: "PUT",
      body: { content, region: state.region },
    }));
    byId("cookie-content").value = "";
    toast("Cookie 已保存", "本地凭据文件已更新");
    await loadStatus();
  } catch (_error) {
    // withBusy reports the error.
  }
}

async function handleCookieCapture() {
  const button = byId("capture-cookie-button");
  try {
    await withBusy(button, () => api("/api/cookie/capture", {
      method: "POST",
      body: { region: state.region },
    }));
    toast("Cookie 已捕获", "浏览器凭据已保存到本机");
    await loadStatus();
  } catch (_error) {
    // withBusy reports the error.
  }
}

async function handleAccountCheck() {
  const button = byId("check-account-button");
  const requestId = ++state.accountCheckRequestId;
  try {
    const account = await withBusy(button, () => api("/api/account/check", {
      method: "POST",
      body: { region: state.region },
    }));
    if (requestId !== state.accountCheckRequestId) {
      return;
    }
    setText("account-apple-id", account.appleId, "未知");
    setText("account-name", account.name, "未知");
    setText("account-region", account.region === "china" ? "中国大陆" : "全球", "-");
    setText("account-maildomain", account.maildomain, "默认");
    toast("账户检查完成", account.available ? "Hide My Email 可用" : "未检测到 Hide My Email 权限");
    await loadStatus();
  } catch (_error) {
    // withBusy reports the error.
  }
}

async function loadInboxConfig() {
  const requestId = ++state.inboxConfigLoadRequestId;
  const config = await api("/api/inbox/config");
  if (requestId !== state.inboxConfigLoadRequestId) {
    return state.inboxConfig;
  }
  state.inboxConfig = {
    configured: Boolean(config.configured),
    folder: config.folder || "INBOX",
    sentFolder: typeof config.sentFolder === "string" ? config.sentFolder : "",
    junkFolder: typeof config.junkFolder === "string" ? config.junkFolder : "",
    trashFolder: config.trashFolder || "Deleted Messages",
  };
  if (
    (state.mailbox === "sent" && !sentMailboxConfigured())
    || (state.mailbox === "junk" && !junkMailboxConfigured())
  ) {
    state.mailbox = "inbox";
    state.messageFilter = "all";
    state.selectedMessageIds.clear();
  }
  document.querySelectorAll("[data-mailbox]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.mailbox === state.mailbox));
  });
  byId("imap-sent-folder").value = state.inboxConfig.sentFolder;
  byId("imap-junk-folder").value = state.inboxConfig.junkFolder;
  byId("imap-trash-folder").value = state.inboxConfig.trashFolder;
  if (!config.configured) {
    byId("inbox-config-form").reset();
    byId("imap-port").value = "993";
    byId("imap-folder").value = "INBOX";
    byId("imap-sent-folder").value = "";
    byId("imap-junk-folder").value = "";
    byId("imap-trash-folder").value = "Deleted Messages";
    byId("imap-username").placeholder = "";
    renderMessages();
    return config;
  }
  byId("imap-host").value = config.host || "";
  byId("imap-port").value = config.port || 993;
  byId("imap-username").value = "";
  byId("imap-username").placeholder = config.account || "已保存账户";
  byId("imap-folder").value = config.folder || "INBOX";
  byId("imap-ssl").checked = Boolean(config.useSsl);
  renderMessages();
  return config;
}

async function handleInboxConfigSave(event) {
  event.preventDefault();
  const button = byId("save-inbox-button");
  const body = {
    host: byId("imap-host").value.trim(),
    port: Number.parseInt(byId("imap-port").value, 10),
    username: byId("imap-username").value.trim(),
    password: byId("imap-password").value,
    folder: byId("imap-folder").value.trim(),
    sentFolder: byId("imap-sent-folder").value.trim(),
    junkFolder: byId("imap-junk-folder").value.trim(),
    trashFolder: byId("imap-trash-folder").value.trim(),
    useSsl: byId("imap-ssl").checked,
  };
  try {
    await withBusy(button, () => api("/api/inbox/config", { method: "PUT", body }));
    byId("imap-password").value = "";
    toast("IMAP 已保存", "本地收件台配置已更新");
    await Promise.all([loadStatus(), loadInboxConfig()]);
    await Promise.all([loadMessages(), loadRecentMessages()]);
  } catch (_error) {
    // withBusy reports the error.
  }
}

function icloudComposeAvailable() {
  return Boolean(state.status?.cookie?.configured && state.status?.cookie?.authorized);
}

function preferredComposeTransport() {
  if (state.smtpConfig?.configured) {
    return "smtp";
  }
  return icloudComposeAvailable() ? "icloud" : "smtp";
}

function setComposeTransport(transport, { force = false } = {}) {
  if (transport !== "smtp" && transport !== "icloud") {
    return false;
  }
  const available = transport === "smtp"
    ? Boolean(state.smtpConfig?.configured)
    : icloudComposeAvailable();
  if (!available && !force) {
    toast(
      transport === "smtp" ? "SMTP 尚未配置" : "iCloud Cookie 不可用",
      transport === "smtp" ? "请先保存 SMTP 发件账户" : "请重新获取 iCloud 登录态",
      "error",
    );
    return false;
  }
  if (
    transport === "icloud"
    && !force
    && (state.composeInlineImages.length || state.composeInlineImageReads)
  ) {
    toast("无法切换发件通道", "请等待正文图片读取完成并移除图片", "error");
    return false;
  }

  if (state.composeTransport !== transport) {
    state.composeResourceGeneration += 1;
  }
  state.composeTransport = transport;
  const hiddenMode = transport === "icloud";
  const replyLocked = Boolean(state.composeReplyMessageId);
  byId("compose-transport-smtp").setAttribute("aria-pressed", String(!hiddenMode));
  byId("compose-transport-icloud").setAttribute("aria-pressed", String(hiddenMode));
  setText("compose-transport-icloud", replyLocked ? "隐藏回复" : "自动隐藏");
  byId("compose-transport-icloud").title = replyLocked
    ? "使用原邮件绑定的隐藏地址回复"
    : "按收件人创建或复用隐藏地址";
  byId("compose-transport-smtp").disabled = (
    state.smtpSending || replyLocked || !state.smtpConfig?.configured
  );
  byId("compose-transport-icloud").disabled = (
    state.smtpSending || replyLocked || !icloudComposeAvailable()
  );
  byId("compose-copy-fields").hidden = hiddenMode;
  byId("smtp-cc").disabled = state.smtpSending || hiddenMode;
  byId("smtp-bcc").disabled = state.smtpSending || hiddenMode;
  byId("compose-attachments").hidden = false;
  byId("compose-inline-image-button").hidden = hiddenMode;
  byId("compose-inline-image-input").disabled = state.smtpSending || hiddenMode;
  byId("smtp-to").readOnly = replyLocked;
  setText("compose-kicker", hiddenMode ? "ICLOUD HIDE MY EMAIL" : "SMTP OUTBOX");
  setText("compose-title", replyLocked ? "回复邮件" : "写邮件");
  setText(
    "compose-sender-label",
    hiddenMode ? (replyLocked ? "原隐藏地址" : "发件规则") : "发件账户",
  );
  setText(
    "compose-sender-account",
    hiddenMode
      ? (state.composeReplyDetail?.hme_address || "发送时由 Apple 创建或复用")
      : state.smtpConfig?.account,
    hiddenMode ? "发送时由 Apple 创建或复用" : "未配置",
  );
  renderComposeAttachments();
  return true;
}

function updateComposeAvailability() {
  const hasTransport = Boolean(state.smtpConfig?.configured || icloudComposeAvailable());
  document.querySelectorAll("[data-open-compose]").forEach((button) => {
    button.title = hasTransport ? "写邮件" : "请先配置 SMTP 或 iCloud Cookie";
  });
  const currentAvailable = state.composeTransport === "smtp"
    ? Boolean(state.smtpConfig?.configured)
    : icloudComposeAvailable();
  setComposeTransport(
    currentAvailable ? state.composeTransport : preferredComposeTransport(),
    { force: true },
  );
}

async function loadSmtpConfig() {
  const requestId = ++state.smtpConfigLoadRequestId;
  const config = await api("/api/smtp/config");
  if (requestId !== state.smtpConfigLoadRequestId) {
    return state.smtpConfig;
  }
  state.smtpConfig = config;
  if (config.configured) {
    byId("smtp-host").value = config.host || "smtp.mail.me.com";
    byId("smtp-port").value = config.port || 587;
    byId("smtp-username").value = "";
    byId("smtp-username").placeholder = config.account || "已保存账户";
    byId("smtp-security").value = config.security || "starttls";
  } else {
    byId("smtp-config-form").reset();
    byId("smtp-host").value = "smtp.mail.me.com";
    byId("smtp-port").value = "587";
    byId("smtp-username").placeholder = "";
    byId("smtp-security").value = "starttls";
  }
  updateComposeAvailability();
  return config;
}

function smtpConfigFormBody() {
  return {
    host: byId("smtp-host").value.trim(),
    port: Number.parseInt(byId("smtp-port").value, 10),
    username: byId("smtp-username").value.trim(),
    password: byId("smtp-password").value,
    security: byId("smtp-security").value,
  };
}

async function handleSmtpConfigSave(event) {
  event.preventDefault();
  const button = byId("save-smtp-button");
  const body = smtpConfigFormBody();
  try {
    await withBusy(button, () => api("/api/smtp/config", { method: "PUT", body }));
    byId("smtp-password").value = "";
    toast("SMTP 已保存", "本地发件配置已更新");
    await Promise.all([loadStatus(), loadSmtpConfig()]);
  } catch (_error) {
    // withBusy reports the error.
  }
}

async function handleSmtpCheck() {
  if (!byId("smtp-config-form").reportValidity()) {
    return;
  }
  const button = byId("check-smtp-button");
  try {
    await withBusy(button, () => api("/api/smtp/check", {
      method: "POST",
      body: smtpConfigFormBody(),
    }));
    toast("SMTP 连接正常", "账户认证已通过");
  } catch (_error) {
    // withBusy reports the error.
  }
}

function formatComposeBytes(bytes) {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  const units = ["KB", "MB"];
  const unitIndex = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)) - 1, 1);
  const value = bytes / (1024 ** (unitIndex + 1));
  return `${new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 }).format(value)} ${units[unitIndex]}`;
}

function composeAttachmentKey(file) {
  return `${file.name}\u0000${file.size}\u0000${file.lastModified}`;
}

function composeResourceFiles() {
  return [
    ...state.composeAttachments,
    ...state.composeInlineImages.map((image) => image.file),
  ];
}

function composeResourceBytes() {
  return composeResourceFiles().reduce((total, file) => total + file.size, 0);
}

function renderComposeAttachments() {
  const files = state.composeAttachments;
  const resourceCount = files.length + state.composeInlineImages.length;
  const hiddenMode = state.composeTransport === "icloud";
  setText(
    "compose-attachment-summary",
    hiddenMode
      ? `${files.length} / ${COMPOSE_ATTACHMENT_LIMITS.count} 个 · ${formatComposeBytes(composeResourceBytes())} / ${formatComposeBytes(COMPOSE_ATTACHMENT_LIMITS.totalBytes)}`
      : `${resourceCount} / ${COMPOSE_ATTACHMENT_LIMITS.count} 个 · 正文图片 ${state.composeInlineImages.length} · ${formatComposeBytes(composeResourceBytes())} / ${formatComposeBytes(COMPOSE_ATTACHMENT_LIMITS.totalBytes)}`,
  );

  const list = byId("compose-attachment-list");
  list.replaceChildren();
  list.hidden = files.length === 0;
  files.forEach((file, index) => {
    const item = document.createElement("li");
    item.className = "compose-attachment-item";

    const icon = document.createElement("span");
    icon.className = "compose-attachment-icon";
    icon.append(makeIcon("file"));

    const details = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = file.name;
    name.title = file.name;
    const meta = document.createElement("small");
    meta.textContent = `${file.type || "application/octet-stream"} · ${formatComposeBytes(file.size)}`;
    details.append(name, meta);

    const remove = document.createElement("button");
    remove.className = "compose-attachment-remove";
    remove.type = "button";
    remove.dataset.attachmentIndex = String(index);
    remove.title = `移除 ${file.name}`;
    remove.setAttribute("aria-label", `移除附件 ${file.name}`);
    remove.disabled = state.smtpSending;
    remove.append(makeIcon("x"));
    item.append(icon, details, remove);
    list.append(item);
  });
  renderIcons(list);
}

function addComposeAttachments(selectedFiles) {
  if (state.smtpSending) {
    return;
  }
  const knownFiles = new Set(composeResourceFiles().map(composeAttachmentKey));
  let totalBytes = composeResourceBytes();
  let rejection = "";

  for (const file of selectedFiles) {
    if (knownFiles.has(composeAttachmentKey(file))) {
      continue;
    }
    if (
      state.composeAttachments.length + state.composeInlineImages.length
      >= COMPOSE_ATTACHMENT_LIMITS.count
    ) {
      rejection = `每封邮件最多添加 ${COMPOSE_ATTACHMENT_LIMITS.count} 个文件`;
      break;
    }
    if (file.size > COMPOSE_ATTACHMENT_LIMITS.perFileBytes) {
      rejection = `${file.name} 超过 ${formatComposeBytes(COMPOSE_ATTACHMENT_LIMITS.perFileBytes)} 单文件限制`;
      continue;
    }
    if (totalBytes + file.size > COMPOSE_ATTACHMENT_LIMITS.totalBytes) {
      rejection = `附件总大小不能超过 ${formatComposeBytes(COMPOSE_ATTACHMENT_LIMITS.totalBytes)}`;
      break;
    }
    state.composeAttachments.push(file);
    knownFiles.add(composeAttachmentKey(file));
    totalBytes += file.size;
  }

  renderComposeAttachments();
  if (rejection) {
    toast("附件未添加", rejection, "error");
  }
}

function handleComposeAttachmentInput(event) {
  if (state.smtpSending) {
    event.target.value = "";
    return;
  }
  addComposeAttachments(Array.from(event.target.files || []));
  event.target.value = "";
}

function handleComposeAttachmentRemove(event) {
  const button = event.target.closest("[data-attachment-index]");
  if (!button || state.smtpSending) {
    return;
  }
  const index = Number.parseInt(button.dataset.attachmentIndex, 10);
  if (!Number.isInteger(index) || index < 0 || index >= state.composeAttachments.length) {
    return;
  }
  state.composeAttachments.splice(index, 1);
  renderComposeAttachments();
}

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener("load", () => {
      const result = String(reader.result || "");
      if (!result.startsWith("data:")) {
        reject(new Error(`无法读取文件 ${file.name}`));
        return;
      }
      resolve(result);
    });
    reader.addEventListener("error", () => reject(new Error(`无法读取文件 ${file.name}`)));
    reader.readAsDataURL(file);
  });
}

async function readFileAsBase64(file) {
  const dataUrl = await readFileAsDataUrl(file);
  const separator = dataUrl.indexOf(",");
  if (separator < 0) {
    throw new Error(`无法读取文件 ${file.name}`);
  }
  return dataUrl.slice(separator + 1);
}

async function serializeComposeAttachments(files = state.composeAttachments) {
  return Promise.all(files.map(async (file) => ({
    name: file.name,
    type: file.type || "application/octet-stream",
    data: await readFileAsBase64(file),
  })));
}

function createComposeContentId() {
  const token = typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `image-${token}@ic-veilmail.local`;
}

function saveComposeSelection() {
  const editor = byId("compose-rich-body");
  const selection = window.getSelection();
  if (!selection?.rangeCount || !editor.contains(selection.anchorNode)) {
    return;
  }
  state.composeSelectionRange = selection.getRangeAt(0).cloneRange();
}

function composeInsertionRange() {
  const editor = byId("compose-rich-body");
  const saved = state.composeSelectionRange;
  if (saved && editor.contains(saved.commonAncestorContainer)) {
    return saved.cloneRange();
  }
  const range = document.createRange();
  range.selectNodeContents(editor);
  range.collapse(false);
  return range;
}

function createComposeInlineImageNode(image) {
  const figure = document.createElement("figure");
  figure.className = "compose-inline-image";
  figure.dataset.inlineImageId = image.contentId;
  figure.contentEditable = "false";

  const preview = document.createElement("img");
  preview.src = image.previewUrl;
  preview.alt = image.file.name;
  preview.draggable = false;

  const caption = document.createElement("figcaption");
  const name = document.createElement("span");
  name.textContent = image.file.name;
  name.title = image.file.name;
  const size = document.createElement("small");
  size.textContent = formatComposeBytes(image.file.size);
  caption.append(name, size);

  const remove = document.createElement("button");
  remove.className = "compose-inline-image-remove";
  remove.type = "button";
  remove.dataset.inlineImageRemove = image.contentId;
  remove.title = `移除正文图片 ${image.file.name}`;
  remove.setAttribute("aria-label", `移除正文图片 ${image.file.name}`);
  remove.append(makeIcon("x"));

  figure.append(preview, caption, remove);
  return figure;
}

function insertComposeInlineImage(image) {
  const editor = byId("compose-rich-body");
  const range = composeInsertionRange();
  const figure = createComposeInlineImageNode(image);
  const spacer = document.createElement("p");
  spacer.append(document.createElement("br"));
  const fragment = document.createDocumentFragment();
  fragment.append(figure, spacer);
  range.deleteContents();
  range.insertNode(fragment);

  const nextRange = document.createRange();
  nextRange.setStart(spacer, 0);
  nextRange.collapse(true);
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(nextRange);
  state.composeSelectionRange = nextRange.cloneRange();
  editor.focus({ preventScroll: true });
  renderIcons(figure);
}

function removeComposeInlineImage(contentId, { removeNode = true } = {}) {
  const index = state.composeInlineImages.findIndex(
    (image) => image.contentId === contentId,
  );
  if (index < 0) {
    return;
  }
  state.composeInlineImages.splice(index, 1);
  if (removeNode) {
    const node = Array.from(
      byId("compose-rich-body").querySelectorAll("[data-inline-image-id]"),
    ).find((candidate) => candidate.dataset.inlineImageId === contentId);
    node?.remove();
  }
  renderComposeAttachments();
}

function reconcileComposeInlineImages() {
  const visibleIds = new Set(
    Array.from(
      byId("compose-rich-body").querySelectorAll("[data-inline-image-id]"),
    ).map((node) => node.dataset.inlineImageId),
  );
  state.composeInlineImages
    .filter((image) => !visibleIds.has(image.contentId))
    .forEach((image) => removeComposeInlineImage(image.contentId, { removeNode: false }));
}

function releaseComposeInlineImages() {
  state.composeInlineImages = [];
}

function convertComposeInlineImagesToAttachments() {
  if (!state.composeInlineImages.length) {
    return;
  }
  const knownFiles = new Set(state.composeAttachments.map(composeAttachmentKey));
  state.composeInlineImages.forEach((image) => {
    const key = composeAttachmentKey(image.file);
    if (!knownFiles.has(key)) {
      state.composeAttachments.push(image.file);
      knownFiles.add(key);
    }
  });
  releaseComposeInlineImages();
  byId("compose-rich-body").querySelectorAll("[data-inline-image-id]").forEach(
    (node) => node.remove(),
  );
  renderComposeAttachments();
  toast("正文图片已转为附件", "纯文本模式不支持行内图片");
}

async function addComposeInlineImages(selectedFiles) {
  if (state.smtpSending || state.composeTransport !== "smtp") {
    return;
  }
  const generation = state.composeResourceGeneration;
  state.composeInlineImageReads += 1;
  const knownFiles = new Set(composeResourceFiles().map(composeAttachmentKey));
  let totalBytes = composeResourceBytes();
  let rejection = "";

  try {
    for (const file of selectedFiles) {
      const contentType = String(file.type || "").toLowerCase();
      if (!COMPOSE_INLINE_IMAGE_TYPES.has(contentType)) {
        rejection ||= `${file.name} 不是受支持的正文图片`;
        continue;
      }
      if (knownFiles.has(composeAttachmentKey(file))) {
        continue;
      }
      if (
        state.composeAttachments.length + state.composeInlineImages.length
        >= COMPOSE_ATTACHMENT_LIMITS.count
      ) {
        rejection = `每封邮件最多添加 ${COMPOSE_ATTACHMENT_LIMITS.count} 个文件`;
        break;
      }
      if (file.size > COMPOSE_ATTACHMENT_LIMITS.perFileBytes) {
        rejection ||= `${file.name} 超过 ${formatComposeBytes(COMPOSE_ATTACHMENT_LIMITS.perFileBytes)} 单文件限制`;
        continue;
      }
      if (totalBytes + file.size > COMPOSE_ATTACHMENT_LIMITS.totalBytes) {
        rejection = `附件与正文图片总大小不能超过 ${formatComposeBytes(COMPOSE_ATTACHMENT_LIMITS.totalBytes)}`;
        break;
      }

      let previewUrl;
      try {
        previewUrl = await readFileAsDataUrl(file);
      } catch (error) {
        rejection ||= error.message;
        continue;
      }
      if (
        state.smtpSending
        || generation !== state.composeResourceGeneration
        || state.composeTransport !== "smtp"
        || state.composeMode !== "html"
      ) {
        return;
      }
      const image = {
        base64Data: previewUrl.slice(previewUrl.indexOf(",") + 1),
        contentId: createComposeContentId(),
        file,
        previewUrl,
      };
      state.composeInlineImages.push(image);
      knownFiles.add(composeAttachmentKey(file));
      totalBytes += file.size;
      insertComposeInlineImage(image);
    }
  } finally {
    state.composeInlineImageReads = Math.max(0, state.composeInlineImageReads - 1);
  }

  renderComposeAttachments();
  if (rejection) {
    toast("正文图片未插入", rejection, "error");
  }
}

function handleComposeInlineImageInput(event) {
  const files = Array.from(event.target.files || []);
  event.target.value = "";
  if (state.smtpSending) {
    return;
  }
  void addComposeInlineImages(files);
}

function handleComposeInlineImageRemove(event) {
  const button = event.target.closest("[data-inline-image-remove]");
  if (!button || state.smtpSending) {
    return;
  }
  removeComposeInlineImage(button.dataset.inlineImageRemove);
  byId("compose-rich-body").focus({ preventScroll: true });
}

function handleComposeEditorPaste(event) {
  const files = Array.from(event.clipboardData?.files || []);
  const images = files.filter((file) => file.type.startsWith("image/"));
  if (!images.length) {
    return;
  }
  event.preventDefault();
  if (state.smtpSending) {
    return;
  }
  if (state.composeTransport === "icloud") {
    addComposeAttachments(images);
    return;
  }
  saveComposeSelection();
  void addComposeInlineImages(images);
}

function handleComposeEditorDragOver(event) {
  if (!Array.from(event.dataTransfer?.types || []).includes("Files")) {
    return;
  }
  event.preventDefault();
  if (state.smtpSending) {
    event.dataTransfer.dropEffect = "none";
    return;
  }
  event.dataTransfer.dropEffect = "copy";
  byId("compose-rich-body").classList.add("is-dragging");
}

function handleComposeEditorDragLeave(event) {
  const editor = byId("compose-rich-body");
  if (!event.relatedTarget || !editor.contains(event.relatedTarget)) {
    editor.classList.remove("is-dragging");
  }
}

function handleComposeEditorDrop(event) {
  const files = Array.from(event.dataTransfer?.files || []);
  if (!files.length) {
    return;
  }
  event.preventDefault();
  const editor = byId("compose-rich-body");
  editor.classList.remove("is-dragging");
  if (state.smtpSending) {
    return;
  }
  if (state.composeTransport === "icloud") {
    addComposeAttachments(files);
    return;
  }
  const range = document.caretRangeFromPoint?.(event.clientX, event.clientY);
  if (range && editor.contains(range.commonAncestorContainer)) {
    state.composeSelectionRange = range.cloneRange();
  } else {
    saveComposeSelection();
  }
  void addComposeInlineImages(files);
}

function serializeComposeInlineImages() {
  return state.composeInlineImages.map((image) => ({
    name: image.file.name,
    type: image.file.type,
    contentId: image.contentId,
    data: image.base64Data,
  }));
}

function plainTextToComposeHtml(value) {
  const container = document.createElement("div");
  container.textContent = value;
  return container.innerHTML.replace(/\r\n|\r|\n/g, "<br>");
}

function normalizeComposeLink(value) {
  const trimmed = String(value || "").trim();
  if (!trimmed) {
    return "";
  }
  const candidate = /^[a-z][a-z0-9+.-]*:/i.test(trimmed) ? trimmed : `https://${trimmed}`;
  try {
    const url = new URL(candidate);
    return ["http:", "https:", "mailto:"].includes(url.protocol) ? url.href : "";
  } catch (_error) {
    return "";
  }
}

function sanitizeComposeHtml() {
  const template = document.createElement("template");
  template.innerHTML = byId("compose-rich-body").innerHTML;
  const imagesById = new Map(
    state.composeInlineImages.map((image) => [image.contentId, image]),
  );

  template.content.querySelectorAll("figure[data-inline-image-id]").forEach((figure) => {
    const image = imagesById.get(figure.dataset.inlineImageId);
    if (!image) {
      figure.remove();
      return;
    }
    const outgoingImage = document.createElement("img");
    outgoingImage.dataset.inlineImageId = image.contentId;
    figure.replaceWith(outgoingImage);
  });

  const cleanNode = (node) => {
    if (node.nodeType === Node.COMMENT_NODE) {
      node.remove();
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) {
      return;
    }
    if (COMPOSE_DISCARDED_HTML_TAGS.has(node.tagName)) {
      node.remove();
      return;
    }
    if (!COMPOSE_ALLOWED_HTML_TAGS.has(node.tagName)) {
      Array.from(node.childNodes).forEach(cleanNode);
      node.replaceWith(...Array.from(node.childNodes));
      return;
    }

    if (node.tagName === "IMG") {
      const image = imagesById.get(node.dataset.inlineImageId);
      Array.from(node.attributes).forEach((attribute) => node.removeAttribute(attribute.name));
      if (!image) {
        node.remove();
        return;
      }
      node.setAttribute("src", `cid:${image.contentId}`);
      node.setAttribute("alt", image.file.name);
      node.setAttribute(
        "style",
        "display:block;max-width:100%;height:auto;margin:12px 0;",
      );
      return;
    }

    const href = node.tagName === "A" ? normalizeComposeLink(node.getAttribute("href")) : "";
    Array.from(node.attributes).forEach((attribute) => node.removeAttribute(attribute.name));
    if (href) {
      node.setAttribute("href", href);
    }
    Array.from(node.childNodes).forEach(cleanNode);
  };

  Array.from(template.content.childNodes).forEach(cleanNode);
  return template.innerHTML;
}

function composeRichPlainText() {
  return byId("compose-rich-body").innerText.replace(/\u00a0/g, " ");
}

function updateComposeToolbarState() {
  const editor = byId("compose-rich-body");
  const selection = window.getSelection();
  const selectionInsideEditor = selection?.anchorNode && editor.contains(selection.anchorNode);
  document.querySelectorAll("[data-compose-command]").forEach((button) => {
    const command = button.dataset.composeCommand;
    if (!COMPOSE_STATEFUL_COMMANDS.has(command)) {
      return;
    }
    let active = false;
    if (selectionInsideEditor) {
      try {
        active = document.queryCommandState(command);
      } catch (_error) {
        active = false;
      }
    }
    button.setAttribute("aria-pressed", String(active));
  });
}

function setComposeMode(mode, { sync = true } = {}) {
  if (!new Set(["text", "html"]).has(mode)) {
    return;
  }
  const previousMode = state.composeMode;
  const textarea = byId("smtp-body");
  const editor = byId("compose-rich-body");
  if (sync && previousMode !== mode) {
    state.composeResourceGeneration += 1;
    if (mode === "html") {
      editor.innerHTML = plainTextToComposeHtml(textarea.value);
    } else {
      textarea.value = composeRichPlainText();
      convertComposeInlineImagesToAttachments();
    }
  }

  state.composeMode = mode;
  const richMode = mode === "html";
  textarea.hidden = richMode;
  textarea.required = !richMode;
  editor.hidden = !richMode;
  editor.setAttribute("contenteditable", String(richMode && !state.smtpSending));
  byId("compose-format-toolbar").hidden = !richMode;
  byId("compose-mode-text").setAttribute("aria-pressed", String(!richMode));
  byId("compose-mode-html").setAttribute("aria-pressed", String(richMode));
  byId("compose-body-error").hidden = true;
  state.composeSelectionRange = null;
  updateComposeToolbarState();
}

function executeComposeCommand(button) {
  const command = button.dataset.composeCommand;
  const editor = byId("compose-rich-body");
  editor.focus();
  let value = button.dataset.composeValue || null;
  if (command === "createLink") {
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed || !editor.contains(selection.anchorNode)) {
      toast("无法插入链接", "请先选中需要添加链接的文字", "error");
      return;
    }
    const requested = window.prompt("链接地址", "https://");
    if (requested === null) {
      return;
    }
    value = normalizeComposeLink(requested);
    if (!value) {
      toast("链接无效", "仅支持 HTTP、HTTPS 或 mailto 链接", "error");
      return;
    }
  }
  document.execCommand(command, false, value);
  editor.focus();
  updateComposeToolbarState();
}

function resetComposeForm() {
  state.composeResourceGeneration += 1;
  closeIcloudSendConfirmation();
  byId("compose-form").reset();
  releaseComposeInlineImages();
  byId("compose-rich-body").replaceChildren();
  state.composeAttachments = [];
  state.composeSelectionRange = null;
  state.composeReplyMessageId = null;
  state.composeReplyDetail = null;
  byId("smtp-to").readOnly = false;
  setComposeMode("text", { sync: false });
  renderComposeAttachments();
  setComposeTransport(preferredComposeTransport(), { force: true });
}

function openCompose() {
  if (!state.smtpConfig?.configured && !icloudComposeAvailable()) {
    setView("settings");
    toast("尚无可用发件通道", "请配置 SMTP 或重新获取 iCloud Cookie", "error");
    window.setTimeout(() => {
      byId("settings-cookie-status").closest(".settings-section").scrollIntoView({
        behavior: "smooth",
        block: "start",
      });
      byId("cookie-content").focus({ preventScroll: true });
    }, 0);
    return;
  }
  if (state.composeReplyMessageId) {
    resetComposeForm();
  }
  updateComposeAvailability();
  const dialog = byId("compose-dialog");
  if (typeof dialog.showModal === "function") {
    dialog.showModal();
  } else {
    dialog.setAttribute("open", "");
  }
  byId("smtp-to").focus();
}

function replySubject(subject) {
  const value = subject || "(无主题)";
  return /^(?:re|回复)\s*[:：]/i.test(value) ? value : `Re: ${value}`;
}

function quotedReplyBody(detail) {
  const lines = String(detail.body || detail.body_preview || "")
    .replace(/\r\n/g, "\n")
    .replace(/\r/g, "\n")
    .split("\n")
    .map((line) => `> ${line}`)
    .join("\n");
  const header = [
    "--- 原邮件 ---",
    `发件人：${detail.sender || "-"}`,
    `时间：${formatFullTime(detail.received_at)}`,
    `主题：${detail.subject || "(无主题)"}`,
  ].join("\n");
  return `\n\n\n${header}\n${lines}`;
}

function openReplyCompose(detail) {
  if (!detail?.can_reply_via_hme || !detail.reply_recipient) {
    toast("无法回复邮件", "这封邮件没有可用的隐藏地址回复路由", "error");
    return;
  }
  if (!icloudComposeAvailable()) {
    setView("settings");
    toast("iCloud Cookie 不可用", "重新获取登录态后即可使用隐藏地址回复", "error");
    return;
  }
  closeMessageDetail();
  resetComposeForm();
  state.composeReplyMessageId = detail.id;
  state.composeReplyDetail = detail;
  setComposeTransport("icloud", { force: true });
  byId("smtp-to").value = detail.reply_recipient;
  byId("smtp-subject").value = replySubject(detail.subject);
  byId("smtp-body").value = quotedReplyBody(detail);

  const dialog = byId("compose-dialog");
  if (typeof dialog.showModal === "function") {
    dialog.showModal();
  } else {
    dialog.setAttribute("open", "");
  }
  byId("smtp-body").focus();
  byId("smtp-body").setSelectionRange(0, 0);
}

function closeCompose() {
  if (state.smtpSending) {
    return;
  }
  closeIcloudSendConfirmation();
  const dialog = byId("compose-dialog");
  if (typeof dialog.close === "function") {
    dialog.close();
  } else {
    dialog.removeAttribute("open");
  }
}

function setComposeSending(sending) {
  state.smtpSending = sending;
  renderAccountControls();
  const form = byId("compose-form");
  form.setAttribute("aria-busy", String(sending));
  form.querySelectorAll("input, textarea, button, select").forEach((control) => {
    control.disabled = sending;
  });
  byId("compose-rich-body").setAttribute(
    "contenteditable",
    String(!sending && state.composeMode === "html"),
  );
  byId("compose-rich-body").classList.remove("is-dragging");
  byId("send-email-button").classList.toggle("is-loading", sending);
  const confirmationForm = byId("icloud-send-confirm-form");
  confirmationForm.setAttribute("aria-busy", String(sending));
  byId("icloud-send-back-button").disabled = sending;
  setBusy(
    byId("icloud-send-confirm-button"),
    sending && byId("icloud-send-confirm-dialog").open,
  );
  setComposeTransport(state.composeTransport, { force: true });
}

function clearIcloudSendConfirmation() {
  state.composePendingIcloudSend = null;
  setText("icloud-send-confirm-address", "-", "-");
  setText("icloud-send-confirm-recipient", "-", "-");
  setText("icloud-send-confirm-attachments", "无", "无");
  setText("icloud-send-route-state", "Apple 已匹配发件地址");
}

function closeIcloudSendConfirmation() {
  const dialog = byId("icloud-send-confirm-dialog");
  if (dialog?.open) {
    if (typeof dialog.close === "function") {
      dialog.close();
    } else {
      dialog.removeAttribute("open");
    }
  }
  clearIcloudSendConfirmation();
}

function showIcloudSendConfirmation(body, preview, attachmentFiles) {
  const attachments = [...attachmentFiles];
  state.composePendingIcloudSend = { attachments, body, preview };
  setText("icloud-send-confirm-address", preview.sender, "-");
  setText("icloud-send-confirm-recipient", preview.recipient, "-");
  const attachmentBytes = attachments.reduce((total, file) => total + file.size, 0);
  const attachmentSummary = attachments.length
    ? `${attachments.length} 个 · ${formatComposeBytes(attachmentBytes)}`
    : "无";
  setText("icloud-send-confirm-attachments", attachmentSummary, "无");
  setText(
    "icloud-send-route-state",
    preview.reusedExistingAddress
      ? "将复用该收件人的已有地址"
      : "已为该收件人创建新地址",
  );
  const dialog = byId("icloud-send-confirm-dialog");
  if (typeof dialog.showModal === "function") {
    dialog.showModal();
    byId("icloud-send-confirm-button").focus();
    return;
  }
  const confirmed = window.confirm(
    `隐藏发件地址：${preview.sender}\n收件人：${preview.recipient}\n附件：${attachmentSummary}\n\n确认发送？`,
  );
  if (confirmed) {
    handleIcloudSendConfirmation(new Event("submit"));
  } else {
    clearIcloudSendConfirmation();
  }
}

async function previewIcloudSend(body, attachmentFiles) {
  const context = captureAccountContext();
  const requestId = ++state.smtpSendRequestId;
  let preview;
  setComposeSending(true);
  try {
    preview = await api("/api/icloud/mail/preview", {
      method: "POST",
      body: {
        to: body.to,
        replyMessageId: body.replyMessageId,
        region: body.region,
      },
    });
  } catch (error) {
    if (isCurrentAccountContext(context)) {
      toast("无法确认隐藏地址", error.message, "error");
    }
    return false;
  } finally {
    if (requestId === state.smtpSendRequestId) {
      setComposeSending(false);
    }
  }
  if (
    requestId !== state.smtpSendRequestId
    || !isCurrentAccountContext(context)
  ) {
    return false;
  }
  showIcloudSendConfirmation(body, preview, attachmentFiles);
  return true;
}

function queueOutboundMailboxSync(requestId, attempt, delay) {
  window.clearTimeout(state.outboundMailboxSyncTimer);
  state.outboundMailboxSyncTimer = window.setTimeout(() => {
    runOutboundMailboxSync(requestId, attempt);
  }, delay);
}

async function runOutboundMailboxSync(requestId, attempt, busyRetries = 0) {
  if (
    requestId !== state.outboundMailboxSyncRequestId
    || !state.inboxConfig?.configured
  ) {
    return;
  }
  if (state.inboxSyncing || state.messageBatchBusy || state.messageLoading) {
    if (busyRetries < 15) {
      state.outboundMailboxSyncTimer = window.setTimeout(() => {
        runOutboundMailboxSync(requestId, attempt, busyRetries + 1);
      }, 800);
    }
    return;
  }

  state.inboxSyncing = true;
  updateMessageSelectionUi();
  let syncResult = null;
  let syncFailed = false;
  try {
    syncResult = await api("/api/inbox/sync", {
      method: "POST",
      body: { limit: 100 },
    });
    await Promise.all([
      loadStatus(),
      loadMessages({ preserveSelection: true, preserveExisting: true }),
      loadRecentMessages(),
    ]);
  } catch (error) {
    syncFailed = true;
    if (attempt + 1 >= OUTBOUND_SYNC_RETRY_DELAYS.length) {
      toast(
        "邮件已发送，列表刷新延迟",
        error.message || "后台会继续自动同步",
        "warning",
      );
    }
  } finally {
    state.inboxSyncing = false;
    updateMessageSelectionUi();
  }

  const sentCopyMissing = sentMailboxConfigured()
    && Number(syncResult?.sentInserted || 0) === 0;
  if (
    requestId === state.outboundMailboxSyncRequestId
    && attempt + 1 < OUTBOUND_SYNC_RETRY_DELAYS.length
    && (syncFailed || sentCopyMissing)
  ) {
    queueOutboundMailboxSync(
      requestId,
      attempt + 1,
      OUTBOUND_SYNC_RETRY_DELAYS[attempt + 1],
    );
  }
}

function scheduleOutboundMailboxSync() {
  if (!state.inboxConfig?.configured) {
    return;
  }
  const requestId = ++state.outboundMailboxSyncRequestId;
  queueOutboundMailboxSync(requestId, 0, OUTBOUND_SYNC_RETRY_DELAYS[0]);
}

async function submitComposeMessage(
  body,
  { attachmentFiles = state.composeAttachments, transport, preview = null },
) {
  const context = captureAccountContext();
  const requestId = ++state.smtpSendRequestId;
  let result;
  setComposeSending(true);
  try {
    body.attachments = await serializeComposeAttachments(attachmentFiles);
    if (transport === "smtp") {
      const richMode = state.composeMode === "html";
      const inlineImages = richMode ? await serializeComposeInlineImages() : [];
      if (richMode) {
        body.inlineImages = inlineImages;
      }
    }
    if (!isCurrentAccountContext(context)) {
      return false;
    }
    const endpoint = transport === "icloud"
      ? "/api/icloud/mail/send"
      : "/api/smtp/send";
    result = await api(endpoint, {
      method: "POST",
      body,
    });
  } catch (error) {
    if (isCurrentAccountContext(context)) {
      toast("操作未完成", error.message, "error");
      if (error.code === "icloud_sender_changed") {
        closeIcloudSendConfirmation();
      }
    }
    return false;
  } finally {
    if (requestId === state.smtpSendRequestId) {
      setComposeSending(false);
    }
  }
  if (
    requestId !== state.smtpSendRequestId
    || !isCurrentAccountContext(context)
  ) {
    return false;
  }
  if (transport === "smtp" && result.rejected) {
    const rejected = Array.isArray(result.rejectedAddresses)
      ? result.rejectedAddresses
      : [];
    const listed = rejected.slice(0, 3).join("、");
    const remainder = rejected.length > 3 ? ` 等 ${rejected.length} 个地址` : "";
    const detail = listed
      ? `未接受：${listed}${remainder}`
      : `${result.rejected} 个地址未被 SMTP 接受`;
    toast(
      "邮件部分发送成功",
      `已接受 ${result.accepted} 个地址；${detail}。草稿已保留`,
      "error",
    );
    return false;
  }

  const reusedExistingAddress = preview?.reusedExistingAddress
    ?? result.reusedExistingAddress;
  resetComposeForm();
  closeCompose();
  scheduleOutboundMailboxSync();
  if (result.transport === "icloud") {
    loadAddresses().catch((error) => toast("地址列表未刷新", error.message, "error"));
    loadStatus().catch((error) => toast("状态未刷新", error.message, "error"));
    if (!result.addressRecorded) {
      toast(
        "邮件已发送，本地记录失败",
        `${result.sender || "隐藏地址"} 未写入本地地址列表，请同步 iCloud 地址`,
        "warning",
      );
    } else if (reusedExistingAddress) {
      toast("已复用隐藏地址", `已通过 ${result.sender} 发出`);
    } else {
      toast("已创建隐藏地址并发送", `${result.sender}，并已加入地址列表`);
    }
  } else {
    toast("邮件已提交", `SMTP 已接受 ${result.accepted} 个收件地址`);
  }
  return true;
}

async function handleIcloudSendConfirmation(event) {
  event.preventDefault();
  if (state.smtpSending || !state.composePendingIcloudSend) {
    return;
  }
  const { attachments, body, preview } = state.composePendingIcloudSend;
  const attachmentsUnchanged = attachments.length === state.composeAttachments.length
    && attachments.every((file, index) => file === state.composeAttachments[index]);
  if (
    state.composeInlineImageReads
    || state.composeInlineImages.length
    || !attachmentsUnchanged
  ) {
    closeIcloudSendConfirmation();
    toast("邮件内容已变化", "请移除正文图片并重新确认附件", "error");
    return;
  }
  await submitComposeMessage(
    { ...body, expectedSender: preview.sender },
    { attachmentFiles: attachments, transport: "icloud", preview },
  );
}

async function handleComposeSend(event) {
  event.preventDefault();
  if (state.composeInlineImageReads) {
    toast("图片仍在处理中", "读取完成后再发送", "error");
    return;
  }
  const richMode = state.composeMode === "html";
  if (richMode) {
    reconcileComposeInlineImages();
  }
  if (
    state.composeTransport === "icloud"
    && state.composeInlineImages.length
  ) {
    toast("隐藏地址暂不支持正文图片", "移除正文图片后再发送，或改用 SMTP", "error");
    return;
  }
  const plainBody = richMode ? composeRichPlainText() : byId("smtp-body").value;
  if (!plainBody.trim()) {
    byId("compose-body-error").hidden = false;
    (richMode ? byId("compose-rich-body") : byId("smtp-body")).focus();
    return;
  }
  byId("compose-body-error").hidden = true;
  const smtpMode = state.composeTransport === "smtp";
  const body = {
    to: byId("smtp-to").value.trim(),
    cc: smtpMode ? byId("smtp-cc").value.trim() : "",
    bcc: smtpMode ? byId("smtp-bcc").value.trim() : "",
    subject: byId("smtp-subject").value.trim(),
    body: plainBody,
  };
  if (richMode) {
    body.htmlBody = sanitizeComposeHtml();
  }
  if (state.composeReplyMessageId) {
    body.replyMessageId = state.composeReplyMessageId;
  }
  body.region = state.region;
  if (state.composeTransport === "icloud") {
    await previewIcloudSend(body, [...state.composeAttachments]);
    return;
  }
  await submitComposeMessage(body, { transport: "smtp" });
}

function handleSmtpSecurityChange() {
  const security = byId("smtp-security").value;
  const port = byId("smtp-port");
  if (security === "ssl" && Number(port.value) === 587) {
    port.value = "465";
  } else if (security === "starttls" && Number(port.value) === 465) {
    port.value = "587";
  }
}

async function handleExport() {
  const button = byId("export-button");
  try {
    const result = await withBusy(button, () => api("/api/export", {
      method: "POST",
      body: {},
    }));
    result.files.forEach((file, index) => {
      window.setTimeout(() => {
        const link = document.createElement("a");
        link.href = file.url;
        link.download = file.filename;
        document.body.appendChild(link);
        link.click();
        link.remove();
      }, index * 180);
    });
    toast("导出完成", "地址与邮件 CSV 已生成");
  } catch (_error) {
    // withBusy reports the error.
  }
}

function confirmAction(message, confirmLabel = "确认") {
  const dialog = byId("confirm-dialog");
  setText("confirm-message", message, "确认继续此操作？");
  setText("confirm-submit-button", confirmLabel, "确认");
  if (!dialog || typeof dialog.showModal !== "function") {
    return Promise.resolve(window.confirm(message));
  }
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
    dialog.showModal();
  });
}

function bindNavigation() {
  document.querySelectorAll("[data-view]").forEach((button) => {
    button.addEventListener("click", () => setView(button.dataset.view));
  });
  document.querySelectorAll("[data-go-view]").forEach((button) => {
    button.addEventListener("click", () => setView(button.dataset.goView));
  });
}

function bindFilters() {
  document.querySelectorAll("[data-state]").forEach((button) => {
    button.addEventListener("click", () => {
      state.addressFilter = button.dataset.state;
      document.querySelectorAll("[data-state]").forEach((item) => {
        item.setAttribute("aria-pressed", String(item === button));
      });
      renderAddresses();
    });
  });
  byId("address-search").addEventListener("input", (event) => {
    state.addressSearch = event.target.value;
    renderAddresses();
  });
  document.querySelectorAll("[data-mailbox]").forEach((button) => {
    button.addEventListener("click", () => {
      if (state.messageBatchBusy || state.inboxSyncing) {
        return;
      }
      if (button.dataset.mailbox === "sent" && !sentMailboxConfigured()) {
        return;
      }
      if (button.dataset.mailbox === "junk" && !junkMailboxConfigured()) {
        return;
      }
      state.mailbox = button.dataset.mailbox;
      if (state.mailbox === "sent") {
        state.messageFilter = "all";
      }
      state.selectedMessageIds.clear();
      document.querySelectorAll("[data-mailbox]").forEach((item) => {
        item.setAttribute("aria-pressed", String(item === button));
      });
      document.querySelectorAll("[data-message-filter]").forEach((item) => {
        const selected = item.dataset.messageFilter === state.messageFilter;
        item.setAttribute("aria-pressed", String(selected));
        item.disabled = state.mailbox === "sent"
          && item.dataset.messageFilter === "codes";
      });
      renderInboxPushStatus(state.status?.inboxPush);
      window.clearTimeout(state.messageSearchTimer);
      loadMessages().catch((error) => toast("邮箱切换失败", error.message, "error"));
    });
  });
  document.querySelectorAll("[data-message-filter]").forEach((button) => {
    button.addEventListener("click", () => {
      if (state.messageBatchBusy || state.inboxSyncing) {
        return;
      }
      state.messageFilter = button.dataset.messageFilter;
      state.selectedMessageIds.clear();
      document.querySelectorAll("[data-message-filter]").forEach((item) => {
        item.setAttribute("aria-pressed", String(item === button));
      });
      window.clearTimeout(state.messageSearchTimer);
      loadMessages().catch((error) => toast("邮件筛选失败", error.message, "error"));
    });
  });
  byId("message-search").addEventListener("input", (event) => {
    state.messageSearch = event.target.value.trim();
    state.messageLoadRequestId += 1;
    state.messageLoading = true;
    state.messageLoadError = false;
    state.messages = [];
    state.selectedMessageIds.clear();
    state.blockedMessageIds.clear();
    renderMessages();
    renderCodes();
    window.clearTimeout(state.messageSearchTimer);
    state.messageSearchTimer = window.setTimeout(() => {
      loadMessages().catch((error) => toast("邮件搜索失败", error.message, "error"));
    }, 250);
  });
}

function bindActions() {
  byId("icloud-account-select").addEventListener("change", (event) => {
    switchAccount(event.target.value);
  });
  byId("manage-accounts-button").addEventListener("click", openAccountManager);
  byId("account-manager-close-button").addEventListener("click", closeAccountManager);
  byId("account-edit-form").addEventListener("submit", handleAccountEdit);
  byId("account-create-form").addEventListener("submit", handleAccountCreate);
  byId("account-delete-button").addEventListener("click", handleAccountDelete);
  byId("account-manager-dialog").addEventListener("cancel", (event) => {
    if (state.accountSwitching) {
      event.preventDefault();
    }
  });
  byId("generate-mode-reserve").addEventListener("click", () => {
    setGenerationMode("reserve");
  });
  byId("generate-mode-mail-route").addEventListener("click", () => {
    setGenerationMode("mail-route");
  });
  byId("generate-form").addEventListener("submit", handleGenerate);
  byId("sync-icloud-button").addEventListener("click", handleCloudSync);
  byId("sync-inbox-button").addEventListener("click", handleInboxSync);
  document.querySelectorAll("[data-select-all-messages]").forEach((selectAll) => {
    selectAll.addEventListener("change", (event) => {
      toggleAllVisibleMessages(event.target.checked);
    });
  });
  byId("batch-trash-button").addEventListener("click", () => {
    batchDeleteMessages("trash");
  });
  byId("batch-permanent-button").addEventListener("click", () => {
    batchDeleteMessages("permanent");
  });
  byId("cookie-form").addEventListener("submit", handleCookieSave);
  byId("capture-cookie-button").addEventListener("click", handleCookieCapture);
  byId("check-account-button").addEventListener("click", handleAccountCheck);
  byId("address-label-form").addEventListener("submit", handleAddressLabelSave);
  byId("address-label-local-button").addEventListener("click", handleAddressLabelLocalSave);
  byId("address-label-close-button").addEventListener("click", closeAddressLabelEditor);
  byId("address-label-cancel-button").addEventListener("click", closeAddressLabelEditor);
  byId("address-label-dialog").addEventListener("cancel", (event) => {
    if (state.addressLabelSaving) {
      event.preventDefault();
    }
  });
  byId("address-label-dialog").addEventListener("close", resetAddressLabelEditor);
  byId("inbox-config-form").addEventListener("submit", handleInboxConfigSave);
  byId("smtp-config-form").addEventListener("submit", handleSmtpConfigSave);
  byId("check-smtp-button").addEventListener("click", handleSmtpCheck);
  byId("smtp-security").addEventListener("change", handleSmtpSecurityChange);
  byId("compose-form").addEventListener("submit", handleComposeSend);
  byId("icloud-send-confirm-form").addEventListener(
    "submit",
    handleIcloudSendConfirmation,
  );
  byId("icloud-send-back-button").addEventListener(
    "click",
    closeIcloudSendConfirmation,
  );
  byId("icloud-send-confirm-dialog").addEventListener("cancel", (event) => {
    if (state.smtpSending) {
      event.preventDefault();
    }
  });
  byId("icloud-send-confirm-dialog").addEventListener(
    "close",
    clearIcloudSendConfirmation,
  );
  byId("compose-close-button").addEventListener("click", closeCompose);
  byId("compose-cancel-button").addEventListener("click", closeCompose);
  byId("compose-transport-smtp").addEventListener("click", () => {
    setComposeTransport("smtp");
  });
  byId("compose-transport-icloud").addEventListener("click", () => {
    setComposeTransport("icloud");
  });
  byId("compose-mode-text").addEventListener("click", () => setComposeMode("text"));
  byId("compose-mode-html").addEventListener("click", () => setComposeMode("html"));
  byId("compose-inline-image-button").addEventListener("mousedown", (event) => {
    event.preventDefault();
    saveComposeSelection();
  });
  byId("compose-inline-image-button").addEventListener("click", () => {
    byId("compose-inline-image-input").click();
  });
  byId("compose-inline-image-input").addEventListener(
    "change",
    handleComposeInlineImageInput,
  );
  byId("compose-add-attachment").addEventListener("click", () => {
    byId("compose-attachment-input").click();
  });
  byId("compose-attachment-input").addEventListener("change", handleComposeAttachmentInput);
  byId("compose-attachment-list").addEventListener("click", handleComposeAttachmentRemove);
  byId("smtp-body").addEventListener("input", () => {
    byId("compose-body-error").hidden = true;
  });
  byId("compose-rich-body").addEventListener("input", () => {
    byId("compose-body-error").hidden = true;
    reconcileComposeInlineImages();
    saveComposeSelection();
    updateComposeToolbarState();
  });
  byId("compose-rich-body").addEventListener("click", handleComposeInlineImageRemove);
  byId("compose-rich-body").addEventListener("paste", handleComposeEditorPaste);
  byId("compose-rich-body").addEventListener("dragover", handleComposeEditorDragOver);
  byId("compose-rich-body").addEventListener("dragleave", handleComposeEditorDragLeave);
  byId("compose-rich-body").addEventListener("drop", handleComposeEditorDrop);
  byId("compose-rich-body").addEventListener("keyup", () => {
    saveComposeSelection();
    updateComposeToolbarState();
  });
  byId("compose-rich-body").addEventListener("mouseup", () => {
    saveComposeSelection();
    updateComposeToolbarState();
  });
  document.querySelectorAll("[data-compose-command]").forEach((button) => {
    button.addEventListener("mousedown", (event) => event.preventDefault());
    button.addEventListener("click", () => executeComposeCommand(button));
  });
  document.addEventListener("selectionchange", () => {
    saveComposeSelection();
    updateComposeToolbarState();
  });
  byId("compose-dialog").addEventListener("cancel", (event) => {
    if (state.smtpSending) {
      event.preventDefault();
    }
  });
  byId("message-detail-close-button").addEventListener("click", closeMessageDetail);
  byId("message-detail-dialog").addEventListener("close", () => {
    state.messageDetailRequestId += 1;
    state.currentMessageDetail = null;
    state.messageDetailMode = "text";
    resetMessageDetailRemoteImages();
    clearMessageDetailHtml();
  });
  byId("message-detail-images-button").addEventListener("click", () => {
    if (state.messageDetailMode !== "html" || state.messageDetailRemoteImageCount < 1) {
      return;
    }
    state.messageDetailRemoteImages = !state.messageDetailRemoteImages;
    renderMessageDetailImageControl();
    setMessageDetailMode("html");
    if (state.messageDetailRemoteImages) {
      toast("已显示远程图片", "发件方可能获知图片已打开", "info");
    }
  });
  byId("message-detail-view-html").addEventListener("click", () => {
    setMessageDetailMode("html");
  });
  byId("message-detail-view-text").addEventListener("click", () => {
    setMessageDetailMode("text");
  });
  window.addEventListener("message", handleMessageDetailViewerMessage);
  byId("message-detail-copy-code").addEventListener("click", () => {
    copyText(byId("message-detail-code").textContent, "验证码");
  });
  byId("message-detail-copy-body").addEventListener("click", () => {
    copyText(state.currentMessageDetail?.body || "", "邮件正文");
  });
  byId("message-detail-reply-button").addEventListener("click", () => {
    if (state.currentMessageDetail) {
      openReplyCompose(state.currentMessageDetail);
    }
  });
  document.querySelectorAll("[data-open-compose]").forEach((button) => {
    button.addEventListener("click", () => openCompose());
  });
  setGenerationMode("reserve");
  setComposeMode("text", { sync: false });
  renderComposeAttachments();
  byId("export-button").addEventListener("click", handleExport);
  byId("theme-toggle").addEventListener("click", () => {
    applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
  });
  document.querySelectorAll("[data-region]").forEach((button) => {
    button.addEventListener("click", () => handleRegionChange(button.dataset.region));
  });
}

async function initialize() {
  try {
    applyTheme(initialTheme());
    applyRegion(state.region);
    bindNavigation();
    bindFilters();
    bindActions();
    renderIcons();

    const statusResults = await Promise.allSettled([loadStatus()]);
    const scopedResults = statusResults[0].status === "fulfilled"
      ? await Promise.allSettled([
        loadAddresses(),
        loadMessages(),
        loadRecentMessages(),
        loadInboxConfig(),
        loadSmtpConfig(),
      ])
      : [];
    const results = [...statusResults, ...scopedResults];
    const failure = results.find((result) => result.status === "rejected");
    if (failure) {
      byId("service-status").classList.remove("is-ready");
      byId("service-status").querySelector("span:last-child").textContent = "本地服务异常";
      toast("初始化未完成", failure.reason.message, "error");
    }
    connectInboxEvents();
  } finally {
    document.documentElement.classList.remove("app-loading");
  }
}

document.addEventListener("DOMContentLoaded", initialize);
window.addEventListener("beforeunload", () => state.inboxEventSource?.close());
