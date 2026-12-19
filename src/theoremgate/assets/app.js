"use strict";
const $ = id => document.getElementById(id);
let token = "", identity = null, selected = null, knowledge = null, brief = null, currentContext = null;
const leases = new Map();
const contextReceipts = new Map();
let activeView = "work";
const notice = message => { $("notice").textContent = message; };
function safeExternalUrl(raw) {
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}
async function api(path, body) {
  const response = await fetch(path, {method: body ? "POST" : "GET", cache: "no-store",
    headers: {"Authorization": `Bearer ${token}`, ...(body ? {"Content-Type": "application/json"} : {})},
    ...(body ? {body: JSON.stringify(body)} : {})});
  const text = await response.text();
  let data = null;
  try { data = text ? JSON.parse(text) : {}; } catch { data = null; }
  if (!response.ok) throw new Error(typeof data?.detail === "string" ? data.detail : `Request failed (HTTP ${response.status}).`);
  if (data === null) throw new Error("Server returned an unexpected non-JSON response.");
  return data;
}
const teamPath = () => `/v1/teams/${encodeURIComponent($("team").value)}/tasks`;
function element(tag, text, className) { const node = document.createElement(tag); node.textContent = text; if (className) node.className = className; return node; }
function tagPills(tags) {
  const box = element("div", "", "taglist");
  for (const tag of tags) box.append(element("span", tag, `tag ${tag.startsWith("claude:") ? "claude" : ""}`));
  return box;
}
const canWrite = () => ["worker", "admin"].includes(identity.role);
const canReview = () => ["reviewer", "admin"].includes(identity.role);
function setupTheoremGateUI() {
  const workspace = $("workspace"), nav = document.createElement("nav");
  nav.className = "view-nav"; nav.setAttribute("aria-label", "TheoremGate views");
  for (const [key, label] of [["work", "My work"], ["systems", "Systems"], ["changes", "Shared changes"], ["knowledge", "Knowledge"]]) {
    const button = element("button", label, "view-tab"); button.type = "button"; button.dataset.view = key;
    button.onclick = () => setView(key); nav.append(button);
  }
  workspace.prepend(nav);
  for (const panel of workspace.querySelectorAll(":scope > .panel")) {
    if (["detail", "catalog-detail", "catalog-editor", "knowledge-detail", "knowledge-editor"].includes(panel.id)) { panel.dataset.conditional = "true"; panel.dataset.view = panel.id.startsWith("catalog") ? "systems" : panel.id.startsWith("knowledge") ? "knowledge" : "work"; continue; }
    const heading = panel.querySelector("h2")?.textContent || "";
    panel.dataset.view = heading.includes("Source") ? "systems" : heading.includes("knowledge") || heading.includes("Knowledge") ? "knowledge" : "work";
  }
  const shared = document.createElement("section"); shared.id = "shared-changes"; shared.className = "panel"; shared.dataset.view = "changes"; shared.hidden = true;
  shared.innerHTML = `<div class="section-heading"><h2>Shared changes</h2><button id="change-new" class="secondary" type="button">New change</button></div><p class="muted">Describe how a change is consumed across product generations. Implementation follows linked tasks. Compatibility records identify tested revision pairs; release references report external observations.</p><div id="changes-list" class="tasks"></div><form id="change-form" class="grid" hidden><label>Title<input id="change-title" required maxlength="200"></label><label>Human owner<input id="change-owner" required maxlength="80"></label><div id="change-targets" class="target-editor"></div><button type="button" id="change-add-target" class="secondary">Add target</button><button type="submit">Save shared change</button></form><div id="change-matrix" class="matrix"></div>`;
  workspace.insertBefore(shared, $("detail"));
  $("change-new").onclick = () => { $("change-form").hidden = false; $("change-form").reset(); delete $("change-form").dataset.id; delete $("change-form").dataset.version; $("change-targets").replaceChildren(); addTargetEditor(); };
  $("change-add-target").onclick = () => addTargetEditor(); $("change-form").onsubmit = event => { event.preventDefault(); run(saveChange); };
  setView("work");
}
function setView(view) {
  document.querySelectorAll("#workspace > [data-conditional]").forEach(node => {
    if (node.dataset.view === activeView) node.dataset.open = String(!node.hidden);
    node.hidden = node.dataset.view !== view || node.dataset.open !== "true";
  });
  document.querySelectorAll("#workspace > [data-view]:not([data-conditional])").forEach(node => { node.hidden = node.dataset.view !== view; });
  document.querySelectorAll(".view-tab").forEach(button => { button.classList.toggle("active", button.dataset.view === view); button.setAttribute("aria-current", button.dataset.view === view ? "page" : "false"); });
  activeView = view;
  if (view === "changes" && identity) run(refreshChanges);
}
function addTargetEditor(value = {}) {
  const row = document.createElement("fieldset"); row.className = "target-row";
  row.innerHTML = `<legend>Target</legend><label>Product<select data-field="product"><option value="legacy">legacy</option><option value="current">current</option><option value="shared">Shared</option></select></label><label>Repository<input data-field="repository" required></label><label>Supported version<input data-field="supported_version" value="current" required></label><label>Consumption<select data-field="consumption"><option>adapter</option><option>package</option><option>service</option><option>code_port</option></select></label><label>Disposition<select data-field="disposition"><option>required</option><option>not_applicable</option><option>deferred</option></select></label><label>Reason<input data-field="reason"></label><label>Task ID (optional)<input data-field="task_id"></label><button type="button" class="secondary remove-target">Remove target</button>`;
  for (const input of row.querySelectorAll("[data-field]")) if (value[input.dataset.field] != null) input.value = value[input.dataset.field];
  row.querySelector(".remove-target").onclick = () => row.remove(); $("change-targets").append(row);
}
async function refreshChanges() {
  const data = await api(`/v1/teams/${encodeURIComponent($("team").value)}/changes`); const box = $("changes-list"); box.replaceChildren();
  if (!data.changes?.length) box.append(element("p", "No shared changes yet.", "empty"));
  for (const change of data.changes || []) { const row = element("div", "", "task"); row.append(element("div", `${change.title} · ${change.owner}`), element("button", "Open", "secondary")); row.lastChild.onclick = () => run(() => showChange(change.id)); box.append(row); }
}
async function showChange(id) { const change = await api(`/v1/teams/${encodeURIComponent($("team").value)}/changes/${encodeURIComponent(id)}`); $("change-form").hidden = false; $("change-title").value = change.title; $("change-owner").value = change.owner; $("change-targets").replaceChildren(); (change.targets || []).forEach(addTargetEditor); $("change-form").dataset.id = id; $("change-form").dataset.version = change.version; renderMatrix(change.matrix || []); }
function renderMatrix(matrix) { const box = $("change-matrix"); box.replaceChildren(); for (const row of matrix) { const item = element("div", "", "matrix-row"); item.append(element("strong", `${row.product} · ${row.repository}`), element("span", `${row.implementation_ready ? "implementation ready" : "implementation incomplete"} · ${row.compatibility_ready ? "compatibility ready" : "compatibility incomplete"} · release ${row.release || "unreported"}`)); box.append(item); } }
async function saveChange() { const targets = [...$("change-targets").children].map(row => Object.fromEntries([...row.querySelectorAll("[data-field]")].map(input => [input.dataset.field, input.value || undefined]))); const body = {content: {title: $("change-title").value, owner: $("change-owner").value, targets}}; const form = $("change-form"); const saved = form.dataset.id ? await api(`/v1/teams/${encodeURIComponent($("team").value)}/changes/${form.dataset.id}`, {...body, expected_version: Number(form.dataset.version)}) : await api(`/v1/teams/${encodeURIComponent($("team").value)}/changes`, body); form.dataset.id = saved.id; form.dataset.version = saved.version; renderMatrix(saved.matrix || []); notice("Shared change saved."); await refreshChanges(); }
async function refresh() {
  const query = new URLSearchParams();
  if ($("filter-tag").value.trim()) query.set("tag", $("filter-tag").value.trim());
  if ($("filter-state").value) query.set("state", $("filter-state").value);
  const {tasks} = await api(`${teamPath()}${query.toString() ? "?" + query : ""}`);
  const metrics = await api(`/v1/teams/${encodeURIComponent($("team").value)}/metrics`);
  $("total").textContent = metrics.tasks;
  $("active").textContent = metrics.by_state.claimed || 0;
  $("verified").textContent = metrics.by_state.ready_for_review || 0;
  $("approved").textContent = metrics.by_state.approved || 0;
  $("ai-ready").textContent = metrics.claude.ready;
  $("first-pass").textContent = metrics.verification.first_pass_rate === null ? "–" : `${Math.round(metrics.verification.first_pass_rate * 100)}%`;
  $("tasks").replaceChildren();
  if (!tasks.length) $("tasks").append(element("p", "No matching tasks. Create one, use /theoremgate in Slack, or let Claude Code create one through MCP.", "empty"));
  for (const task of tasks) {
    const row = element("div", "", "task"), copy = element("div", "");
    copy.append(element("strong", `[${task.priority || "P2"}] ${task.title}`), element("small", `${task.repository} · v${task.version} · owner ${task.owner || "–"} · ${task.claimed_by ? `${task.claimed_by}${task.claimed_by_kind === "agent" ? " (AI)" : ""}` : "unclaimed"}`), tagPills(task.tags));
    const actions = element("div", ""); actions.append(element("span", task.state.replaceAll("_", " "), `pill ${task.state}`));
    const button = element("button", "Open", "secondary"); button.onclick = () => run(() => show(task.id)); actions.append(button);
    row.append(copy, actions); $("tasks").append(row);
  }
  await refreshKnowledge();
  await refreshCatalog();
}

async function refreshTeams() {
  const {teams} = await api("/v1/teams");
  $("teams-list").replaceChildren();
  for (const team of teams) {
    const row = element("div", "", "task"), copy = element("div", "");
    copy.append(element("strong", team.display_name), element("small", `${team.id}${team.track ? " · " + team.track : ""}`));
    if (team.description) copy.append(element("p", team.description));
    row.append(copy); $("teams-list").append(row);
  }
}

const catalogPath = () => "/v1/catalog";
let catalogEntry = null;
function clearCatalog() {
  catalogEntry = null;
  $("catalog-detail").hidden = true; $("catalog-editor").hidden = true;
  $("catalog-list").replaceChildren(); $("catalog-form").reset();
}
async function refreshCatalog() {
  const data = await api(`${catalogPath()}?q=${encodeURIComponent($("catalog-query").value)}`);
  if (!identity) return;
  $("catalog-list").replaceChildren();
  $("catalog-new").hidden = !canWrite();
  if (!data.entries.length) $("catalog-list").append(element("p", "No matching services yet. Add the first one your team owns.", "empty"));
  for (const entry of data.entries) {
    const row = element("div", "", "task"), copy = element("div", "");
    copy.append(element("strong", entry.name), element("small", `${entry.owner_team} · ${entry.generation} · ${entry.effective_status}${entry.track ? " · " + entry.track : ""}`), element("p", entry.description || ""));
    const open = element("button", "Open", "secondary"); open.onclick = () => run(() => showCatalogEntry(entry.id));
    row.append(copy, open); $("catalog-list").append(row);
  }
}
async function showCatalogEntry(id) {
  const entry = await api(`${catalogPath()}/${encodeURIComponent(id)}`);
  catalogEntry = entry; $("catalog-editor").hidden = true; $("catalog-detail").hidden = false;
  $("catalog-heading").textContent = entry.name;
  $("catalog-meta").textContent = `${entry.id} · ${entry.owner_team} · ${entry.generation} · ${entry.effective_status} · version ${entry.version}`;
  $("catalog-description").textContent = entry.description || "No description yet.";
  $("catalog-links").replaceChildren();
  if (entry.ado?.repository_url) { const safe = safeExternalUrl(entry.ado.repository_url); if (safe) { const a = element("a", "Azure DevOps repository", "tag"); a.href = safe; a.target = "_blank"; a.rel = "noopener noreferrer"; $("catalog-links").append(a); } }
  for (const link of entry.links || []) { const safe = safeExternalUrl(link.url); if (safe) { const a = element("a", link.label || link.url, "tag"); a.href = safe; a.target = "_blank"; a.rel = "noopener noreferrer"; $("catalog-links").append(a); } }
  $("catalog-edit").hidden = !(identity.role === "admin" || identity.teams.includes(entry.owner_team));
}
function editCatalogEntry(entry) {
  catalogEntry = entry; $("catalog-detail").hidden = true; $("catalog-editor").hidden = false;
  $("catalog-name").value = entry?.name || ""; $("catalog-owner-team").value = entry?.owner_team || $("team").value;
  $("catalog-kind").value = entry?.kind || "repository"; $("catalog-generation").value = entry?.generation || "current";
  $("catalog-track").value = entry?.track || ""; $("catalog-description-input").value = entry?.description || "";
  $("catalog-ado-url").value = entry?.ado?.repository_url || ""; $("catalog-tags").value = (entry?.tags || []).join(", ");
  $("catalog-status").value = entry?.status || "draft"; $("catalog-source").value = entry?.source_note || "";
}
$("catalog-search").onsubmit = event => { event.preventDefault(); run(refreshCatalog); };
$("catalog-new").onclick = () => editCatalogEntry(null);
$("catalog-edit").onclick = () => editCatalogEntry(catalogEntry);
$("catalog-close").onclick = () => { $("catalog-detail").hidden = true; catalogEntry = null; };
$("catalog-cancel").onclick = () => { $("catalog-editor").hidden = true; catalogEntry = null; };
$("catalog-form").onsubmit = event => { event.preventDefault(); run(async () => {
  const body = {
    name: $("catalog-name").value, owner_team: $("catalog-owner-team").value,
    kind: $("catalog-kind").value, generation: $("catalog-generation").value,
    track: $("catalog-track").value || null, description: $("catalog-description-input").value,
    ado: $("catalog-ado-url").value ? {repository_url: $("catalog-ado-url").value} : null,
    tags: $("catalog-tags").value.split(",").map(t => t.trim()).filter(Boolean),
    status: $("catalog-status").value, source_note: $("catalog-source").value,
  };
  const path = catalogEntry ? `${catalogPath()}/${catalogEntry.id}` : catalogPath();
  if (catalogEntry) body.expected_version = catalogEntry.version;
  if (catalogEntry) body.relationships = catalogEntry.relationships;
  const result = await api(path, body); await refreshCatalog(); await showCatalogEntry(result.id);
  notice("Catalog entry saved. Visible to every team.");
}); };

const knowledgePath = () => `/v1/teams/${encodeURIComponent($("team").value)}/knowledge`;
function clearKnowledge() {
  knowledge = null;
  $("knowledge-detail").hidden = true; $("knowledge-editor").hidden = true;
  $("knowledge-list").replaceChildren(); $("knowledge-form").reset();
  $("knowledge-content").textContent = ""; $("knowledge-history").textContent = "";
  $("knowledge-source").textContent = ""; $("knowledge-meta").textContent = "";
}
async function refreshKnowledge() {
  const team = $("team").value;
  const data = await api(`${knowledgePath()}?q=${encodeURIComponent($("knowledge-query").value)}`);
  if (!identity || team !== $("team").value) return;
  $("knowledge-list").replaceChildren();
  $("knowledge-new").hidden = !canWrite();
  if (!data.documents.length) $("knowledge-list").append(element("p", "No matching knowledge yet. Start with a shared working agreement.", "empty"));
  for (const document of data.documents) {
    const row = element("div", "", "task"), copy = element("div", "");
    copy.append(element("strong", document.title), element("small", `${document.kind} · ${document.status} · v${document.version}`), element("p", document.excerpt));
    const open = element("button", "Read", "secondary"); open.onclick = () => run(() => showKnowledge(document.id));
    row.append(copy, open); $("knowledge-list").append(row);
  }
}
async function showKnowledge(id) {
  const team = $("team").value;
  const record = await api(`${knowledgePath()}/${encodeURIComponent(id)}`);
  if (!identity || team !== $("team").value) return;
  knowledge = record; $("knowledge-editor").hidden = true; $("knowledge-detail").hidden = false;
  $("knowledge-heading").textContent = record.title;
  $("knowledge-meta").textContent = `${record.kind} · ${record.status} · version ${record.version} · ${record.actor}`;
  $("knowledge-content").textContent = record.content;
  $("knowledge-source").textContent = record.source_note || "No source note supplied.";
  $("knowledge-history").textContent = record.history.map(h => `Version ${h.version} · ${h.status} · ${h.actor}\n${h.title}\n${h.content}\nSource: ${h.source_note}`).join("\n\n");
  $("knowledge-edit").hidden = !(identity.role === "admin" || (identity.role === "worker" && record.status === "draft"));
}
function editKnowledge(record) {
  knowledge = record; $("knowledge-detail").hidden = true; $("knowledge-editor").hidden = false;
  $("knowledge-title").value = record?.title || ""; $("knowledge-kind").value = record?.kind || "standard";
  $("knowledge-body").value = record?.content || ""; $("knowledge-source-input").value = record?.source_note || "";
  $("knowledge-status").value = record?.status || "draft"; $("knowledge-status").disabled = identity.role !== "admin";
}
$("knowledge-search").onsubmit = event => {event.preventDefault(); run(refreshKnowledge);};
$("knowledge-new").onclick = () => editKnowledge(null);
$("knowledge-edit").onclick = () => editKnowledge(knowledge);
$("knowledge-close").onclick = () => {$("knowledge-detail").hidden = true; knowledge = null;};
$("knowledge-cancel").onclick = () => {$("knowledge-editor").hidden = true; knowledge = null;};
$("knowledge-form").onsubmit = event => {event.preventDefault(); run(async () => {
  const body = {title: $("knowledge-title").value, kind: $("knowledge-kind").value,
    content: $("knowledge-body").value, source_note: $("knowledge-source-input").value, status: $("knowledge-status").value};
  const path = knowledge ? `${knowledgePath()}/${knowledge.id}` : knowledgePath();
  if (knowledge) body.expected_version = knowledge.version;
  if (knowledge) { body.provenance = knowledge.provenance; body.visibility = knowledge.visibility; }
  const result = await api(path, body); await refreshKnowledge(); await showKnowledge(result.id);
  notice("Knowledge saved. Published records are available to AI clients.");
});};

function renderNotes(notes) {
  $("notes").replaceChildren();
  if (!notes.length) $("notes").append(element("p", "No notes yet. Workers and AI agents post progress, questions and handoffs here.", "empty"));
  for (const note of notes) {
    const row = element("div", "", "note");
    row.append(element("small", `${new Date(note.at * 1000).toLocaleString()} · ${note.actor} · ${note.kind}`), element("p", note.text));
    $("notes").append(row);
  }
}
async function show(id) {
  selected = await api(`${teamPath()}/${encodeURIComponent(id)}`);
  brief = await api(`${teamPath()}/${encodeURIComponent(id)}/brief`);
  $("detail").hidden = false; $("detail-title").textContent = selected.title;
  const claimer = selected.claimed_by ? ` · claimed by ${selected.claimed_by}${selected.claimed_by_kind === "agent" ? " (AI worker)" : ""}` : "";
  $("detail-meta").textContent = `${selected.id} · ${selected.priority || "P2"} · owner ${selected.owner || "–"} · ${selected.state.replaceAll("_", " ")} · version ${selected.version} · ${selected.repository} @ ${selected.base_revision.slice(0, 12)}${claimer}${selected.archived ? " · archived" : ""}`;
  $("detail-tags").replaceChildren(tagPills(selected.tags));
  $("detail-links").replaceChildren();
  for (const link of selected.links || []) {
    const safe = safeExternalUrl(link.url);
    if (!safe) continue;
    const a = element("a", link.label || link.url, "tag"); a.href = safe; a.target = "_blank"; a.rel = "noopener noreferrer";
    $("detail-links").append(a);
  }
  $("detail-priority").value = selected.priority || "P2";
  $("detail-owner").value = selected.owner || "";
  $("detail-acceptance").value = (selected.acceptance || []).join("\n");
  $("brief-mention").textContent = brief.slack_mention; $("brief-prompt").textContent = brief.prompt;
  renderNotes(selected.notes);
  await loadTaskContext(id);
  $("detail-content").textContent = JSON.stringify({base_revision: selected.base_revision, submitted_revision: selected.revision,
    required_checks: selected.required_checks, claimed_by: selected.claimed_by, lease_expires_at: selected.lease_expires_at,
    evidence: selected.evidence, review: selected.review, events: selected.events, summary: selected.summary, release_authorized: false}, null, 2);
  $("detail-actions").replaceChildren();
  const expired = selected.state === "claimed" && selected.lease_expires_at * 1000 <= Date.now();
  if (canWrite() && (["open", "blocked"].includes(selected.state) || expired)) {
    const claim = element("button", "Claim task"); claim.onclick = () => run(async () => {
      const result = await api(`${teamPath()}/${selected.id}/claim`, {expected_version: selected.version});
      leases.set(result.id, result.lease_token); await show(result.id); await refresh();
    }); $("detail-actions").append(claim);
  }
  if (canWrite()) {
    const toggle = selected.tags.includes("claude:ready") ? ["Remove claude:ready", {remove: ["claude:ready"]}] : ["Mark claude:ready", {add: ["claude:ready"]}];
    const tagButton = element("button", toggle[0], "secondary"); tagButton.onclick = () => run(async () => {
      await api(`${teamPath()}/${selected.id}/tags`, {expected_version: selected.version, ...toggle[1]}); await show(selected.id); await refresh();
    }); $("detail-actions").append(tagButton);
  }
  if (canWrite() && selected.state === "claimed" && (identity.role === "admin" || identity.actor === selected.owner)) {
    const release = element("button", "Release stuck claim", "secondary"); release.onclick = () => run(async () => {
      await api(`${teamPath()}/${selected.id}/release`, {expected_version: selected.version}); await show(selected.id); await refresh();
    }); $("detail-actions").append(release);
  }
  if (canWrite()) {
    const archiveLabel = selected.archived ? "Unarchive" : "Archive";
    const archive = element("button", archiveLabel, "secondary"); archive.onclick = () => run(async () => {
      await api(`${teamPath()}/${selected.id}/archive`, {expected_version: selected.version, archived: !selected.archived}); await show(selected.id); await refresh();
    }); $("detail-actions").append(archive);
  }
  $("details-form").hidden = !canWrite();
  $("note-form").hidden = identity.role === "reader";
  $("review-form").hidden = !(canReview() && selected.state === "ready_for_review");
  $("submit-form").hidden = !(canWrite() && selected.state === "claimed" && leases.has(id));
  if (!$("submit-form").hidden) {
    const renew = element("button", "Renew lease", "secondary"); renew.onclick = () => run(async () => {
      await api(`${teamPath()}/${selected.id}/heartbeat`, {expected_version: selected.version, lease_token: leases.get(selected.id)});
      await show(selected.id);
    }); $("detail-actions").append(renew);
  }
}
function contextPanel() {
  if ($("context-panel")) return $("context-panel");
  const panel = document.createElement("section"); panel.id = "context-panel"; panel.className = "context-panel";
  panel.innerHTML = `<div class="section-heading"><h3>Context and continuation</h3><div><button id="context-save" class="secondary" type="button">Save context receipt</button><button id="work-item-refresh" class="secondary" type="button">Refresh work item</button></div></div><p id="context-status" class="muted">Context has not been loaded.</p><div id="context-content"></div><div id="environment-content"></div><div id="attempts-content"></div><div id="handovers-content"></div><button id="handover-open" class="secondary" type="button">Add structured handover</button><form id="handover-form" class="grid" hidden><label>Revision<input id="handover-revision" required pattern="[a-f0-9]{40}|[a-f0-9]{64}"></label><label>Recovery PR or branch URL<input id="handover-url" required type="url"></label><label>Completed work<textarea id="handover-completed" required rows="2"></textarea></label><label>Remaining steps<textarea id="handover-remaining" required rows="2"></textarea></label><label>Blockers<textarea id="handover-blockers" rows="2"></textarea></label><label>Decisions<textarea id="handover-decisions" rows="2"></textarea></label><label>Next action<textarea id="handover-next" required rows="2"></textarea></label><label><input id="handover-release" type="checkbox"> Save and release claim</label><button type="submit">Save structured handover</button></form><div class="resume-box"><label>Resume assessment: observed commit<input id="resume-revision" pattern="[a-f0-9]{40}|[a-f0-9]{64}"></label><button id="resume-check" class="secondary" type="button">Assess resume</button><p id="resume-result" class="muted"></p></div>`;
  $("detail").insertBefore(panel, $("brief-box"));
  $("context-save").onclick = () => run(async () => { const result = await api(`${teamPath()}/${selected.id}/contexts`, {}); contextReceipts.set(selected.id, result); renderContext(result); notice("Context receipt saved."); });
  $("work-item-refresh").onclick = () => run(async () => { const result = await api(`${teamPath()}/${selected.id}/work-item/refresh`, {}); await loadTaskContext(selected.id); notice(`Work item: ${result.freshness}${result.error ? " · " + result.error : ""}`); });
  $("handover-open").onclick = () => { $("handover-form").hidden = false; $("handover-revision").value = selected.revision || selected.base_revision; };
  $("resume-check").onclick = () => run(async () => { const result = await api(`${teamPath()}/${selected.id}/resume`, {observed_revision: $("resume-revision").value}); $("resume-result").textContent = `${result.ready ? "Context matches — claim separately to continue." : "Resolve before continuing: " + result.warnings.join(", ")} Next: ${result.next_action}. This assessment does not verify your checkout.`; });
  $("handover-form").onsubmit = event => { event.preventDefault(); run(saveHandover); };
  return panel;
}
function renderContext(context) {
  currentContext = context;
  const saved = contextReceipts.get(selected.id);
  $("context-status").textContent = `${saved ? "Saved receipt " + saved.id : "Current context — save a receipt before handing over"} · ${context.warnings?.length ? "warnings require review" : "reference loaded"}`;
  $("context-content").replaceChildren(element("p", `Required checks: ${(context.mandatory?.required_checks || []).join(", ") || "unavailable"}`), element("p", context.mandatory?.guidance || "No additional repository guidance."), element("p", `Warnings: ${(context.warnings || []).join(", ") || "none"}`));
  for (const source of context.knowledge || []) { const section = element("details", ""); section.append(element("summary", `${source.title || source.id} · v${source.version}`), element("pre", source.content || "Reference unavailable.")); $("context-content").append(section); }
  const env = context.environment;
  $("environment-content").replaceChildren(element("h4", "Environment profile"), element("p", env?.digest ? `${env.profile.id} v${env.profile.version} · ${env.profile.os}` : "Environment profile unavailable"));
  for (const key of ["build", "test", "start", "limitations"]) $("environment-content").append(element("p", `${key}: ${(env?.profile?.[key] || []).join("; ") || "not specified"}`));
  $("context-save").disabled = !canWrite(); $("work-item-refresh").disabled = !canWrite();
  $("handover-open").disabled = !canWrite() || !leases.has(selected.id);
}
function renderTimeline(target, title, items) {
  target.replaceChildren(element("h4", title));
  for (const item of items || []) { const row = element("div", "", "timeline-row"); row.append(element("strong", `${item.outcome || "handover"} · ${item.actor || item.claimed_by || "unknown"}`), element("p", item.revision || "No submitted revision")); if (item.next_action) row.append(element("p", `Next: ${item.next_action}`)); if (item.recovery_url) row.append(element("p", `Recover: ${item.recovery_url}`)); for (const field of ["completed", "remaining", "blockers", "decisions"]) if (item[field]?.length) row.append(element("p", `${field}: ${item[field].join("; ")}`)); target.append(row); }
  if (!items?.length) target.append(element("p", `No ${title.toLowerCase()} recorded yet.`, "muted"));
}
async function loadTaskContext(id) {
  contextPanel();
  try {
    const [context, attempts, handovers, history] = await Promise.all([api(`${teamPath()}/${id}/context`), api(`${teamPath()}/${id}/attempts`), api(`${teamPath()}/${id}/handovers`), api(`${teamPath()}/${id}/contexts`)]);
    if (!selected || selected.id !== id) return;
    if (!contextReceipts.has(id) && history.items?.length) contextReceipts.set(id, await api(`${teamPath()}/${id}/contexts/${history.items[0].id}`));
    renderContext(context); renderTimeline($("attempts-content"), "Attempts timeline", attempts.items); renderTimeline($("handovers-content"), "Handovers timeline", handovers.items);
  } catch (error) { $("context-status").textContent = `Context incomplete: ${error.message}`; }
}
async function saveHandover() {
  const receipt = contextReceipts.get(selected.id);
  if (!receipt) throw new Error("Save a context receipt before recording the handover.");
  const lines = id => $(id).value.split("\n").map(value => value.trim()).filter(Boolean);
  const content = {revision: $("handover-revision").value, recovery_url: $("handover-url").value, completed: lines("handover-completed"), remaining: lines("handover-remaining"), blockers: lines("handover-blockers"), decisions: lines("handover-decisions"), next_action: $("handover-next").value, context_id: receipt.id};
  if (receipt.environment?.digest) content.environment_digest = receipt.environment.digest;
  await api(`${teamPath()}/${selected.id}/handovers`, {expected_version: selected.version, lease_token: leases.get(selected.id) || "", content, release_claim: $("handover-release").checked});
  if ($("handover-release").checked) leases.delete(selected.id);
  $("handover-form").hidden = true; await show(selected.id); await refresh(); notice("Structured handover saved.");
}
async function copyText(text, label) {
  try { await navigator.clipboard.writeText(text); notice(`${label} copied to the clipboard.`); }
  catch { notice("Clipboard unavailable. Select the text below and copy it manually."); }
}
$("copy-mention").onclick = () => copyText(brief.slack_mention, "Claude Tag mention");
$("copy-brief").onclick = () => copyText(brief.prompt, "Brief");
$("note-form").onsubmit = event => { event.preventDefault(); run(async () => {
  await api(`${teamPath()}/${selected.id}/notes`, {kind: $("note-kind").value, text: $("note-text").value});
  $("note-text").value = ""; await show(selected.id);
}); };
async function review(decision) {
  const task = await api(`${teamPath()}/${selected.id}/review`, {expected_version: selected.version, decision, comment: $("review-comment").value});
  $("review-comment").value = ""; await show(task.id); await refresh();
  notice(decision === "approved" ? "Review recorded as approved. Release still follows normal branch policy." : "Changes requested. The task is open for another round.");
}
$("approve").onclick = () => run(() => review("approved"));
$("request-changes").onclick = () => run(() => review("changes_requested"));
$("details-form").onsubmit = event => { event.preventDefault(); run(async () => {
  const acceptance = $("detail-acceptance").value.split("\n").map(s => s.trim()).filter(Boolean);
  const add_links = $("detail-link-url").value.trim()
    ? [{kind: $("detail-link-kind").value, url: $("detail-link-url").value.trim()}] : [];
  await api(`${teamPath()}/${selected.id}/details`, {expected_version: selected.version,
    priority: $("detail-priority").value, owner: $("detail-owner").value.trim() || null, add_links, acceptance});
  $("detail-link-url").value = ""; await show(selected.id); await refresh();
  notice("Task details saved.");
}); };
async function run(action) { notice(""); try { await action(); } catch (error) { notice(error.message); } }
setupTheoremGateUI();
$("login-form").onsubmit = event => { event.preventDefault(); run(async () => {
  token = $("token").value; identity = await api("/v1/me"); $("token").value = "";
  $("team").replaceChildren(...identity.teams.map(team => {const option = element("option", team); option.value = team; return option;}));
  const {repositories} = await api("/v1/repositories");
  $("repository").replaceChildren(...Object.keys(repositories).map(name => {const option = element("option", name); option.value = name; return option;}));
  $("identity").textContent = `${identity.actor} · ${identity.role}${identity.kind === "agent" ? " · AI identity" : ""}`;
  $("create-box").hidden = !canWrite();
  $("login").hidden = true; $("workspace").hidden = false; await refreshTeams(); await refresh();
}); };
$("create-form").onsubmit = event => { event.preventDefault(); run(async () => {
  const tags = $("tags").value.split(",").map(t => t.trim()).filter(Boolean);
  if ($("claude-tag").value) tags.push($("claude-tag").value);
  const task = await api(teamPath(), {title: $("title").value, repository: $("repository").value,
    base_revision: $("base-revision").value.trim(), tags, priority: $("priority").value});
  $("create-form").reset(); await refresh(); await show(task.id);
}); };
$("submit-form").onsubmit = event => { event.preventDefault(); run(async () => {
  const task = await api(`${teamPath()}/${selected.id}/submit`, {expected_version: selected.version,
    lease_token: leases.get(selected.id), revision: $("revision").value.trim(), summary: $("summary").value});
  leases.delete(task.id); $("submit-form").reset(); await show(task.id); await refresh();
}); };
$("filter-form").onsubmit = event => { event.preventDefault(); run(refresh); };
$("refresh").onclick = () => run(refresh);
$("team").onchange = () => {selected = null; currentContext = null; $("detail").hidden = true; $("shared-changes").hidden = true; $("changes-list").replaceChildren(); $("change-form").hidden = true; $("change-matrix").replaceChildren(); clearKnowledge(); run(refresh);};
$("close-detail").onclick = () => {$("detail").hidden = true; selected = null;};
$("team").addEventListener("change", () => { contextReceipts.clear(); clearCatalog(); setView("work"); });
$("disconnect").addEventListener("click", () => { contextReceipts.clear(); setView("work"); });
$("disconnect").onclick = () => {token = ""; identity = null; selected = null; brief = null; currentContext = null; leases.clear(); clearKnowledge(); clearCatalog(); $("teams-list").replaceChildren(); $("tasks").replaceChildren(); $("detail-content").textContent = ""; $("changes-list").replaceChildren(); $("change-form").hidden = true; $("change-matrix").replaceChildren(); $("workspace").hidden = true; $("detail").hidden = true; $("shared-changes").hidden = true; $("login").hidden = false; notice("");};
