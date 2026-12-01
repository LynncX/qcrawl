"use strict";
const $ = id => document.getElementById(id);
const state = {groups: [], jobs: [], group: null, view: "archive", next: null, request: 0};
const labels = {refresh:"刷新群目录", crawl:"续抓", backfill:"补抓历史", doctor:"环境检查", "delete-archive":"删除归档"};
const statuses = {queued:"排队中", running:"运行中", done:"已完成", failed:"失败", uncertain:"未确认"};
const terminal = j => !["queued","running"].includes(j.status);
const format = value => value ? new Date(value).toLocaleString("zh-CN", {hour12:false}) : "—";
function node(tag, text, style) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (style) el.className = style;
  return el;
}
async function api(path, body) {
  const response = await fetch(path, body ? {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)} : {});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "请求失败");
  return data;
}
function error(exc) {
  $("alert").textContent = exc ? exc.message : "";
  $("alert").hidden = !exc;
}
function safe(fn) { return (...args) => Promise.resolve().then(() => fn(...args)).catch(error); }

let width = Number(localStorage.getItem("qcrawl.sidebar.width")) || 265;
let collapsed = localStorage.getItem("qcrawl.sidebar.closed") === "true";
const resizer = $("resize");
function resize(value) {
  width = Math.round(Math.min(420, Math.max(180, value)));
  $("layout").style.setProperty("--side", width + "px");
  resizer.setAttribute("aria-valuemin", "180");
  resizer.setAttribute("aria-valuemax", "420");
  resizer.setAttribute("aria-valuenow", String(width));
}
function sidebar() {
  $("layout").classList.toggle("closed", collapsed);
  $("sidebar").inert = collapsed;
  resizer.tabIndex = collapsed ? -1 : 0;
  $("toggle").setAttribute("aria-expanded", String(!collapsed));
  $("toggle").setAttribute("aria-label", collapsed ? "展开侧栏" : "折叠侧栏");
}
resize(width);
sidebar();
$("toggle").onclick = () => {
  collapsed = !collapsed;
  localStorage.setItem("qcrawl.sidebar.closed", String(collapsed));
  sidebar();
};
resizer.onpointerdown = e => {
  if (e.button !== 0) return;
  e.preventDefault();
  resizer.setPointerCapture(e.pointerId);
  document.body.classList.add("dragging");
};
resizer.onpointermove = e => {
  if (resizer.hasPointerCapture(e.pointerId)) resize(e.clientX - $("layout").getBoundingClientRect().left);
};
resizer.onlostpointercapture = () => {
  document.body.classList.remove("dragging");
  localStorage.setItem("qcrawl.sidebar.width", String(width));
};
resizer.onkeydown = e => {
  const value = {ArrowLeft:width-12, ArrowRight:width+12, Home:180, End:420}[e.key];
  if (value === undefined) return;
  e.preventDefault();
  resize(value);
  localStorage.setItem("qcrawl.sidebar.width", String(width));
};

function show(view) {
  state.view = view;
  for (const name of ["archive","jobs","settings"]) $(name).hidden = name !== view;
  for (const button of document.querySelectorAll("[data-view]")) {
    if (button.dataset.view === view) button.setAttribute("aria-current","page");
    else button.removeAttribute("aria-current");
  }
}
function renderGroups() {
  const term = $("group-filter").value.toLowerCase().trim();
  const rows = state.groups.filter(g => [g.name,g.id,g.display_name || ""].some(v => v.toLowerCase().includes(term)));
  const fragment = document.createDocumentFragment();
  for (const group of rows) {
    const button = node("button", group.display_name || group.name, "group");
    button.title = group.name;
    button.append(node("span", group.id + (group.whitelisted ? " · 白名单" : "")));
    if (state.group === group.id) button.setAttribute("aria-current","true");
    button.onclick = safe(() => select(group.id));
    fragment.append(button);
  }
  $("groups").replaceChildren(fragment);
  if (!rows.length) $("groups").append(node("p", term ? "没有匹配的群" : "暂无缓存目录", "muted"));
}
function renderHeader() {
  if (!state.group) return;
  const group = state.groups.find(g => g.id === state.group);
  const last = state.jobs.find(j => j.group_id === state.group && j.finished);
  const deletion = state.jobs.find(j => j.group_id === state.group && j.status === "done" &&
    j.kind === "delete-archive");
  const top = group?.count && state.jobs.find(j => j.group_id === state.group && j.status === "done" &&
    (!deletion || j.id > deletion.id) &&
    j.detail === "已到 QQ 当前可见历史顶部");
  $("group-title").textContent = group?.display_name || group?.name || state.group;
  $("group-meta").textContent = "群号 " + state.group + " · 已归档 " + (group?.count || 0) + " 条" +
    (group?.unmerged_count ? " · 待对齐 " + group.unmerged_count + " 个片段" : "") +
    (last ? " · 最近任务 " + format(last.finished) : "");
  $("coverage").textContent = top ? "已到 QQ 当前可见历史顶部" : "未确认历史顶部";
  $("backfill").disabled = !(group?.count);
  $("export").hidden = !(group?.count);
  const busy = state.jobs.some(j => j.group_id === state.group && !terminal(j));
  $("export-unmerged").hidden = !(group?.unmerged_count);
  $("export-unmerged").href = "/api/export?unmerged=1&group=" + encodeURIComponent(state.group);
  $("delete-archive").hidden = !(group?.count || group?.unmerged_count);
  $("delete-archive").disabled = busy;
  $("export").href = "/api/export?group=" + encodeURIComponent(state.group);
}
async function loadGroups() {
  const data = await api("/api/groups");
  state.groups = data.groups;
  $("refresh").title = data.cached_at ? "缓存更新于 " + format(data.cached_at) : "还没有目录缓存";
  renderGroups();
  renderHeader();
}
function tab(chat) {
  $("chat-tab").setAttribute("aria-pressed", String(chat));
  $("analysis-tab").setAttribute("aria-pressed", String(!chat));
  $("chat").hidden = !chat;
  $("analysis").hidden = chat;
}
async function select(id) {
  state.group = id;
  show("archive");
  error(null);
  renderGroups();
  renderHeader();
  $("welcome").hidden = true;
  for (const el of ["actions","coverage","tabs"]) $(el).hidden = false;
  $("message-filter").value = "";
  tab(true);
  await loadMessages();
}
function message(row) {
  const article = node("article", undefined, "msg");
  const name = row.sender || "未知发送者";
  const avatar = node("span", row.sender ? Array.from(name)[0] : "·", "avatar");
  avatar.setAttribute("aria-hidden","true");
  const content = node("div");
  const header = node("header");
  header.append(node("strong",name), node("time", row.timestamp_label || ""));
  content.append(header, node("p", row.text || (row.unsupported ? "此消息的内容不可读" : "无正文"), "text"));
  const types = {file:"文件", image:"图片"};
  if (row.attachments?.length) content.append(node("span", row.attachments.map(a => types[a] || a).join(" · ") + " · 仅归档可读信息","tag"));
  article.append(avatar,content);
  return article;
}
async function loadMessages(older = false) {
  if (!state.group) return;
  const request = ++state.request;
  const q = new URLSearchParams({group:state.group,q:$("message-filter").value.trim()});
  if (older && state.next !== null) q.set("before",state.next);
  $("older").disabled = true;
  if (!older) {
    $("older").hidden = true;
    $("messages").replaceChildren(node("p","正在读取归档…","empty"));
  }
  try {
    const data = await api("/api/messages?" + q);
    if (request !== state.request) return;
    state.next = data.next;
    $("older").hidden = data.next === null;
    const items = data.items.map(message);
    if (older) $("messages").prepend(...items);
    else $("messages").replaceChildren(...(items.length ? items : [node("p", q.get("q") ?
      "没有匹配的消息" : "这个群还没有归档消息。可点击「续抓」开始。","empty")]));
  } finally {
    if (request === state.request) $("older").disabled = false;
  }
}
function renderJobs() {
  const list = state.jobs.map(j => {
    const item = node("article",undefined,"job");
    const head = node("header");
    head.append(node("strong", labels[j.kind] + " · " + statuses[j.status]), node("time",format(j.finished || j.started || j.created)));
    item.append(head);
    if (j.group_id) {
      const group = state.groups.find(g => g.id === j.group_id);
      item.append(node("p", (group?.name || "群号") + " " + j.group_id,"muted"));
    }
    if (j.count !== null && j.count !== undefined) item.append(node("p","新增 " + j.count + " 条"));
    if (j.detail) item.append(node("p",j.detail));
    return item;
  });
  $("job-list").replaceChildren(...(list.length ? list : [node("p","暂无任务","empty")]));
  const latest = state.jobs.find(j => j.status === "running") || state.jobs[0];
  const queued = state.jobs.filter(j => j.status === "queued").length;
  const text = latest ? labels[latest.kind] + " · " + statuses[latest.status] +
    (latest.count == null ? "" : " · 新增 " + latest.count + " 条") + (queued ? " · 排队 " + queued : "") : "暂无任务";
  if ($("task-status").textContent !== text) $("task-status").textContent = text;
}
let polling = false;
async function poll() {
  if (polling) return;
  polling = true;
  try {
    const known = new Set(state.jobs.filter(terminal).map(j => j.id));
    state.jobs = await api("/api/jobs");
    renderJobs();
    renderHeader();
    const changed = state.jobs.filter(j => terminal(j) && !known.has(j.id));
    if (changed.some(j => j.status === "uncertain" || (j.status === "done" && j.kind !== "doctor"))) await loadGroups();
    if (changed.some(j => j.status === "done" && j.group_id === state.group && (j.count > 0 || j.kind === "delete-archive"))) await loadMessages();
  } finally { polling = false; }
}
async function submit(kind) {
  error(null);
  await api("/api/jobs", {kind, group_id:state.group});
  await poll();
}
$("delete-archive").onclick = safe(async () => {
  const gid = state.group;
  const name = $("group-title").textContent;
  if (!window.confirm(`删除「${name}」（${gid}）的全部本地归档？此操作无法撤销，不会删除 QQ 中的消息。`)) return;
  error(null);
  await api("/api/jobs", {kind:"delete-archive", group_id:gid, confirm_group_id:gid});
  await poll();
});
async function loadConfig() {
  const data = await api("/api/config");
  const names = {path:"配置路径",exists:"配置文件",groups:"白名单",archive_dir:"归档目录",
    group_cache:"缓存文件",directory_delay_ms:"目录操作间隔（毫秒）",group_cache_ttl_seconds:"缓存有效期（秒）"};
  $("config").replaceChildren(...Object.entries(names).flatMap(([k,v]) => [
    node("dt",v),node("dd",k === "exists" ? (data[k] ? "存在" : "未创建，使用默认值") :
      Array.isArray(data[k]) ? (data[k].join("、") || "未配置") : data[k])
  ]));
}
for (const button of document.querySelectorAll("[data-view]")) button.onclick = safe(async () => {
  show(button.dataset.view);
  if (state.view === "settings") await loadConfig();
});
$("group-filter").oninput = renderGroups;
$("group-form").onsubmit = safe(async e => {e.preventDefault(); await select($("group-id").value.trim());});
$("message-filter").oninput = () => {
  clearTimeout(state.searchTimer);
  state.searchTimer = setTimeout(safe(() => loadMessages()), 250);
};
$("older").onclick = safe(() => loadMessages(true));
$("chat-tab").onclick = () => tab(true);
$("analysis-tab").onclick = () => tab(false);
$("show-jobs").onclick = () => show("jobs");
$("reload").onclick = safe(loadConfig);
for (const id of ["crawl","backfill","refresh","doctor"]) $(id).onclick = safe(() => submit(id));
safe(async () => {await loadGroups(); await poll();})();
setInterval(safe(poll), 1800);
