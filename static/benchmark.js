"use strict";
const el = id => document.getElementById(id);
function confirmAction(title, detail, accept, back) {
  const dialog = el("confirm-action");
  if (dialog.open) return Promise.resolve(false);
  el("confirm-title").textContent = title;
  el("confirm-detail").textContent = detail;
  el("confirm-accept").textContent = accept;
  el("confirm-back").textContent = back;
  dialog.returnValue = "";
  return new Promise(resolve => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "accept"), {once:true});
    dialog.showModal();
    el("confirm-back").focus();
  });
}

const choiceKey = "f24.benchmark.excludedPlots";
const failureKey = "f24.benchmark.dismissedFailures";
let dismissed = new Map();
let projects = [], state = {status:"unknown"}, submitting = false, synced = false;
let excluded = new Set(), legacyProjects = null;
try {
  dismissed = new Map(JSON.parse(localStorage.getItem(failureKey)) || []);
  const saved = JSON.parse(localStorage.getItem(choiceKey));
  if (Array.isArray(saved)) excluded = new Set(saved);
  else legacyProjects = JSON.parse(localStorage.getItem("f24.benchmark.projects"));
} catch {}
const plotKey = (project, candidate) => JSON.stringify([project, candidate]);
function remember() {
  try {
    localStorage.setItem(choiceKey, JSON.stringify([...excluded]));
    localStorage.setItem(failureKey, JSON.stringify([...dismissed]));
  } catch {}
}
function isDirect(project, candidate, loop = state) {
  return loop.direct_runs?.some(job => job.candidate === candidate && (!job.project || job.project === project));
}
function assignedModel(candidate, stage = candidate.stage) {
  return candidate.stage_model?.[stage] || candidate.model;
}
function selection() {
  const entries = projects.map(p => [p.name, p.candidates
    .filter(c => c.enabled !== false && assignedModel(c) && !excluded.has(plotKey(p.name, c.name)) && !isDirect(p.name,c.name))
    .map(c => c.name)]);
  return Object.fromEntries(entries.filter(([, names]) => names.length));
}
async function request(path, method = "GET", data) {
  const options = {method, cache:"no-store", signal:AbortSignal.timeout(20000)};
  if (data !== undefined) {
    options.headers = {"Content-Type":"application/json"};
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  if (response.status === 401) throw Error("Session expired. Reload to sign in.");
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw Error(typeof body.detail === "string" ? body.detail : "Request failed (HTTP " + response.status + ").");
  return body;
}
const promptDialog = el("project-prompt");
let promptRequest = 0;
async function openProjectPrompt(project) {
  const id = ++promptRequest;
  const path = "/api/projects/" + encodeURIComponent(project.name) + "/prompt";
  el("prompt-project").textContent = project.display_name || project.name;
  el("prompt-error").textContent = "";
  el("prompt-text").value = "";
  el("prompt-text").disabled = el("save-prompt").disabled = true;
  el("prompt-vars").value = "";
  el("prompt-vars").disabled = el("save-vars").disabled = true;
  promptDialog.showModal();
  try {
    const saved = await request(path);
    if (id !== promptRequest || !promptDialog.open) return;
    el("prompt-text").value = saved.text;
    el("prompt-text").disabled = el("save-prompt").disabled = false;
    const vars = el("prompt-vars");
    let stored = JSON.stringify(saved.variables, null, 2);
    vars.value = stored;
    vars.disabled = el("save-vars").disabled = false;
    el("save-vars").onclick = async () => {
      el("save-vars").disabled = true;
      try {
        const updated = await request(path + "/variables", "PUT",
          {variables: JSON.parse(vars.value), expected: saved.env_revision});
        if (id !== promptRequest) return;
        saved.env_revision = updated.env_revision;
        vars.value = stored = JSON.stringify(updated.variables, null, 2);
        el("prompt-error").textContent = "Variables saved.";
      } catch (error) {
        if (id === promptRequest) el("prompt-error").textContent = error.message;
      } finally {
        if (id === promptRequest) el("save-vars").disabled = false;
      }
    };
    el("project-prompt-form").onsubmit = async event => {
      event.preventDefault();
      if (vars.value !== stored) {
        el("prompt-error").textContent = "Save your variable changes first.";
        return;
      }
      el("save-prompt").disabled = true;
      try {
        await request(path, "PUT", {text: el("prompt-text").value, expected: saved.revision});
        if (id === promptRequest && promptDialog.open) {
          promptDialog.close();
          el("settings-message").textContent = "Project prompt saved.";
        }
      } catch (error) {
        if (id === promptRequest) {
          el("prompt-error").textContent = error.message;
          el("save-prompt").disabled = false;
        }
      }
    };
  } catch (error) {
    if (id === promptRequest) el("prompt-error").textContent = error.message;
  }
}
el("close-prompt").onclick = () => promptDialog.close();
let selectedMode = "loop", savingMode = false;
function sharedSequences(selected) {
  let common;
  for (const project of projects) {
    if (!Object.hasOwn(selected, project.name)) continue;
    const names = selected[project.name];
    const plots = project.candidates.filter(c => names.includes(c.name));
    const available = (project.stages || []).filter(stage => stage >= 0 && stage <= 99 &&
      plots.every(c => !c.checked_stages?.includes(stage) && c.planned_stages.includes(stage) && assignedModel(c, stage)));
    common = common ? common.filter(stage => available.includes(stage)) : available;
  }
  const ranges = [];
  for (const stage of (common || []).sort((a,b) => a-b)) {
    const previous = ranges.at(-1);
    if (previous && stage === previous.last + 1) previous.last = stage;
    else ranges.push({first:stage, last:stage});
  }
  return ranges.filter(r => r.first < r.last);
}
let previousRanges = "";
function plan() {
  const selected = selection();
  const n = Object.values(selected).reduce((a,names)=>a+names.length,0);
  const active = state.status === "running";
  const span = active ? state.stage_range : null;
  const ranges = state.status !== "unknown" && !active && selectedMode === "loop" ? sharedSequences(selected) : [];
  const checkbox = el("sequence");
  el("sequence-option").hidden = checkbox.disabled = !ranges.length;
  if (checkbox.disabled) checkbox.checked = false;
  const contains = r => r.first <= el("first-stage").valueAsNumber &&
    el("first-stage").valueAsNumber < el("last-stage").valueAsNumber &&
    el("last-stage").valueAsNumber <= r.last;
  // Only reset an incompatible range when the available stages change, never during typing.
  const rangeKey = JSON.stringify(ranges);
  if (span || (ranges.length && rangeKey !== previousRanges && !ranges.some(contains))) {
    const range = span || ranges.reduce((a,b) => b.last-b.first > a.last-a.first ? b : a);
    el("first-stage").value = range.first;
    el("last-stage").value = range.last;
  }
  previousRanges = rangeKey;
  const sequence = !!span || checkbox.checked;
  for (const edge of ["first", "last"]) {
    el(edge+"-control").hidden = !sequence;
    el(edge+"-stage").disabled = active || !sequence;
  }
  const first = el("first-stage").valueAsNumber, last = el("last-stage").valueAsNumber;
  const rounds = sequence ? last-first+1 : el("rounds").valueAsNumber;
  const valid = selectedMode !== "loop" || (Number.isInteger(rounds) && rounds >= 1 && rounds <= 100 &&
    (!sequence || (Number.isInteger(first) && (!!span || ranges.some(contains)))));
  const total=selectedMode === "once" ? n : n*rounds;
  el("plan").textContent = n && valid ? total+" candidate run"+(total===1?"":"s")+", with a private Git commit after each successful run." : "Select a plot and enter 1 to 100 rounds.";
  if (sequence) el("plan").textContent = valid && n
    ? total+" runs · Each plot advances from stage "+first+" to "+last+" on successive turns."
    : "Choose consecutive stages within " + ranges.map(r => r.first+"–"+r.last).join(" or ") + ".";
  if (selectedMode === "infinite" && n) el("plan").textContent = "Repeat the selected candidates until stopped.";
  const running = state.status === "running";
  const noSelection = !running && n === 0;
  if (noSelection) el("plan").textContent = "Select at least one candidate to start.";
  el("mode-help").hidden = !running;
  const finishing = running && state.total != null && state.total <= (state.position || 0);
  el("mode-help").textContent = finishing
    ? "Active runs will finish and publish their results. No more runs are scheduled."
    : "One run completes the round. Finish active runs skips all waiting turns.";
  el("finish-active").hidden = !running || !state.mode;
  el("finish-active").disabled = finishing || savingMode || !synced || !!state.cancelling;
  el("plan").hidden = running;
  el("turns-control").hidden = sequence || selectedMode !== "loop";
  el("rounds").disabled = noSelection || sequence || selectedMode !== "loop" || savingMode;
  el("wheel").hidden = !running && !submitting;
  el("start-label").textContent = submitting ? "Starting…" : running ? "Running…" : "Start";
  el("cancel-loop").hidden = !running;
  for (const radio of document.querySelectorAll(".run-modes input")) {
    radio.checked = !noSelection && radio.value === selectedMode;
    radio.disabled = noSelection || !!span || !synced || submitting || savingMode || (running && (!state.mode || !!state.cancelling));
  }
  el("start").disabled=!projects.every(p=>Array.isArray(p.stages)) || !synced || submitting || state.status==="running" || !n || !valid;
}
const expanded = new Set();
const expandedBefore = new Set();
let dialogProject;
let dialogVersion = 0;
const dialog = el("new-plot");
const form = el("plot-form");
function fillSelect(input, values, preferred) {
  input.replaceChildren(...values.map(v => new Option(v,v)));
  if (values.includes(preferred)) input.value = preferred;
}
function locationPicker(host, maps, current, onPick) {
  host.replaceChildren();
  if (!maps?.length) return () => ({});
  const group = document.createElement("div");
  group.className = "form-pair location-picker";
  function field(text) {
    const label = document.createElement("label"), input = document.createElement("select");
    label.append(text, input);
    group.append(label);
    return input;
  }
  const map = field("Map"), plot = field("Plot");
  const currentMap = current?.map_id || maps[0].id;
  for (const item of maps) {
    const option = new Option(item.name, item.id);
    option.disabled = !item.plots.length && !(current && currentMap === item.id);
    map.append(option);
  }
  map.value = current ? currentMap : (maps.find(m => m.plots.length)?.id || maps[0].id);
  function updatePlots() {
    const values = [...maps.find(m => m.id === map.value).plots];
    if (current && currentMap === map.value) values.unshift(current.plot);
    fillSelect(plot, values);
    if (!current) {
      plot.prepend(new Option("Select plot", "", true, true));
      plot.required = true;
      plot.value = "";
    }
    onPick?.(plot.value);
  }
  map.onchange = updatePlots;
  plot.onchange = () => onPick?.(plot.value);
  updatePlots();
  host.append(group);
  return () => current && currentMap === map.value && current.plot === plot.value
    ? {} : {map_id:map.value, plot:plot.value};
}
let newLocation = () => ({});
async function addPlot(project) {
  const version = ++dialogVersion;
  dialogProject = project;
  form.reset();
  el("new-location").replaceChildren();
  newLocation = () => ({});
  el("plot-title").textContent = "Add candidate";
  el("plot-project").textContent = project.display_name || project.name;
  el("plot-error").textContent = "";
  form.elements.profile.replaceChildren();
  el("create-plot").disabled = true;
  dialog.showModal();
  try {
    const options = await request("/api/projects/"+encodeURIComponent(project.name)+"/plot-options");
    if (version !== dialogVersion) return;
    const nameField = form.elements.name;
    const mapped = !!options.maps?.length;
    const replacement = document.createElement(mapped || options.areas === null ? "input" : "select");
    replacement.name = "name";
    replacement.required = true;
    if (mapped || options.areas === null) {
      replacement.pattern = "[a-zA-Z0-9][a-zA-Z0-9_-]*";
      replacement.maxLength = 64;
    } else {
      fillSelect(replacement, options.areas);
    }
    nameField.replaceWith(replacement);
    if (mapped) {
      let suggested = "";
      newLocation = locationPicker(el("new-location"), options.maps, null, plot => {
        if (!replacement.value || replacement.value === suggested) {
          suggested = plot;
          for (let n = 2; project.candidates.some(c => c.name === suggested); n++) suggested = plot + "_" + n;
          replacement.value = suggested;
        }
      });
    }
    if (mapped ? !options.maps.some(m => m.plots.length) : options.areas?.length === 0)
      throw Error("No free plots in this project.");
    const templates = options.profiles.filter(p => p.template);
    const profiles = templates.length ? templates : options.profiles;
    const profile = form.elements.profile;
    fillSelect(profile, profiles.map(p => p.name));
    if (profiles.length > 1) profile.prepend(new Option("Select profile", "", true, true));
    if (!profiles.length || !project.stages.includes(0)) throw Error("This project needs an installed profile and a stage 0 prompt.");
    el("create-plot").disabled = false;
  } catch (error) { if(version === dialogVersion) el("plot-error").textContent = error.message; }
}
el("close-plot").onclick = () => dialog.close();
dialog.onclose = () => { dialogVersion++; };
form.onsubmit = async event => {
  event.preventDefault();
  const project = dialogProject, body = Object.fromEntries(new FormData(form));
  Object.assign(body, newLocation());
  el("create-plot").disabled = true;
  try {
    await request("/api/projects/"+encodeURIComponent(project.name)+"/plots","POST",body);
    excluded.delete(plotKey(project.name,body.name));
    remember(); expanded.add(project.name);
    dialog.close();
    await loadProjects();
    render(state);
    const updated = projects.find(p => p.name === project.name);
    const candidate = updated?.candidates.find(c => c.name === body.name);
    if (candidate) await openStagePlan(updated, candidate);
  } catch (error) { el("plot-error").textContent = error.message; el("create-plot").disabled = false; }
};
const planDialog = el("stage-plan");
el("close-plan").onclick = () => planDialog.close();
function updateCandidateSwitch(project, candidate, loop) {
  const button = el("candidate-enabled");
  const enabled = candidate.enabled !== false;
  const occupied = !enabled && candidate.map_id && !project.maps?.some(m =>
    m.id === candidate.map_id && m.plots.includes(candidate.plot));
  const busy = [...(loop.active_runs || []), ...(loop.direct_runs || [])].some(job =>
    job.project === project.name && job.candidate === candidate.name);
  button.setAttribute("aria-checked", String(enabled));
  button.disabled = !!(occupied || busy || button.dataset.saving);
  el("enabled-note").textContent = busy ? "Finish or cancel the current run first." :
    occupied ? "This plot is assigned to another candidate. Release it before enabling this candidate." :
    enabled ? "Switch off to release the plot and remove queued turns. Settings and files are kept." :
    "Disabled. Switch on to reclaim the plot. This will not start a run.";
  el("stage-editor").hidden = !enabled;
}
function markStageRuns(loop) {
  const job = [...(loop.active_runs || []), ...(loop.direct_runs || [])].find(item => item.project === planDialog.dataset.project && item.candidate === planDialog.dataset.candidate);
  const status = job ? {...loop, ...job} : loop;
  if (!planDialog.open) return;
  const project = projects.find(p => p.name === planDialog.dataset.project);
  const candidate = project?.candidates.find(c => c.name === planDialog.dataset.candidate);
  if (candidate) updateCandidateSwitch(project, candidate, loop);
  const executing = status.status === "running" && ["Running Pi", "Running Vibe", "Running Hermes"].includes(status.phase)
    && status.project === planDialog.dataset.project && status.candidate === planDialog.dataset.candidate;
  for (const field of el("stage-plan-rows").children) {
    const actual = executing && status.stage === "stage" + field.dataset.stage + ".txt";
    const next = field.dataset.stage === planDialog.dataset.next;
    const activeStage = executing ? Number(/^stage(\d+)\.txt$/.exec(status.stage)?.[1]) : 0;
    field.querySelector(".remove-stage").disabled = Number(field.dataset.stage) <= Math.max(1, activeStage || 0);
    field.classList.toggle("actual-run", actual);
    field.classList.toggle("next-run", next);
    field.querySelector(".actual-label").hidden = !actual;
    field.querySelector(".next-label").hidden = !next;
  }
}
function agentName(job) {
  return ({pi:"Pi", vibe:"Vibe", hermes:"Hermes"})[job.platform] ||
    (job.phase === "Running Vibe" ? "Vibe" : job.phase === "Running Hermes" ? "Hermes" : "Pi");
}
async function openStagePlan(project, candidate) {
  const rows = el("stage-plan-rows"), save = el("save-plan"), error = el("stage-plan-error");
  rows.replaceChildren();
  el("stage-next").disabled = true;
  el("selected-stage").textContent = "";
  planDialog.dataset.project = project.name;
  planDialog.dataset.candidate = candidate.name;
  planDialog.dataset.next = String(candidate.stage);
  error.textContent = "";
  el("plan-location").replaceChildren();
  el("stage-plan-project").textContent = (project.display_name || project.name) + " / " + candidate.name;
  save.disabled = true;
  planDialog.showModal();
  const path = "/api/projects/" + encodeURIComponent(project.name);
  const button = el("candidate-enabled");
  el("enabled-error").textContent = "";
  updateCandidateSwitch(project, candidate, state);
  button.onclick = async () => {
    const enabled = button.getAttribute("aria-checked") !== "true";
    button.disabled = true;
    button.dataset.saving = "true";
    try {
      await request(path + "/candidates/" + encodeURIComponent(candidate.name) + "/enabled", "PUT", {enabled});
      planDialog.close();
      await loadProjects();
      render(state);
    } catch (e) {
      el("enabled-error").textContent = e.message;
    } finally {
      delete button.dataset.saving;
      markStageRuns(state);
    }
  };
  if (candidate.enabled === false) return;
  try {
    const {profiles, maps} = await request(path + "/plot-options");
    if (planDialog.dataset.project !== project.name || planDialog.dataset.candidate !== candidate.name) return;
    const locationChoice = locationPicker(el("plan-location"), maps, candidate);
    const profile = profiles.find(p => !p.template && p.name === candidate.name);
    if (!profile) throw Error("Pi profile unavailable");
    const controls = [];
    const stages = [...candidate.planned_stages];
    const original = new Set(stages);
    function choice(c) {
      const [platform, mode] = c.platform.value.split(":");
      return {platform, blender_mcp:mode === "mcp", access:c.access.value, model:c.model.value || null, thinking:c.thinking.value || null};
    }
    function addStage(stage, previous) {
      const field = document.createElement("fieldset"), legend = document.createElement("legend");
      field.dataset.stage = String(stage);
      const actual = document.createElement("span"), next = document.createElement("span");
      actual.className = "actual-label"; actual.textContent = "Actual run:"; actual.hidden = true;
      next.className = "next-label"; next.textContent = "Next run:"; next.hidden = true;
      const start = document.createElement("input"), label = document.createElement("label");
      start.type = "radio";
      start.name = "starting_stage";
      start.value = String(stage);
      start.setAttribute("aria-label", "Start at Stage " + stage);
      start.onchange = () => selectStart(stage);
      label.append(start, "Stage " + stage);
      legend.append(actual, next, label);
      field.onclick = event => {
        if (!event.target.closest("button, label, input, select")) selectStart(stage);
      };
      const remove = document.createElement("button");
      remove.type = "button"; remove.className = "remove-stage"; remove.textContent = "×";
      remove.setAttribute("aria-label", "Remove Stage " + stage);
      remove.onclick = async () => {
        if (!await confirmAction("Remove Stage " + stage + "?", "This changes the plan for " + candidate.name + " when you save stages.", "Remove stage", "Keep stage") || remove.disabled) return;
        const pos = stages.indexOf(stage);
        stages.splice(pos, 1);
        controls.splice(pos, 1);
        field.remove();
        if (stage === starting) selectStart(stages[Math.max(0, pos - 1)]);
        el("stage-next").focus();
      };
      legend.append(remove);
      field.append(legend);
      function select(label, options, value) {
        const wrapper = document.createElement("label"), input = document.createElement("select");
        wrapper.append(label, input);
        for (const [id, title] of options) input.add(new Option(title, id));
        if (value && !options.some(([id]) => id === value)) input.add(new Option(value + " (unavailable)", value));
        input.value = value || "";
        field.append(wrapper);
        return input;
      }
      const modes = [];
      for (const agent of Object.keys(profile.images)) {
        const client = profile.blender_mcp?.[agent];
        const label = agentName({platform:agent});
        if (!client?.required) modes.push([agent, label + " · Direct"]);
        if (client && stage >= client.from_stage) modes.push([agent + ":mcp", label + " · Blender MCP"]);
      }
      const unassigned = !assignedModel(candidate, stage);
      if (unassigned) modes.unshift(["", "Select agent"]);
      const initial = (candidate.stage_platform?.[stage] || (unassigned ? "" : "pi")) + (candidate.stage_blender_mcp?.[stage] ? ":mcp" : "");
      const platform = select("Agent / connection", modes, previous?.platform.value || initial);
      const agent = () => platform.value.split(":")[0];
      const hint = document.createElement("small");
      hint.className = "stage-client";
      function updateClient() {
        const mcp = platform.value.endsWith(":mcp");
        const image = profile.images[agent()]?.split("/").pop();
        const valid = platform.value && modes.some(([value]) => value === platform.value);
        platform.setCustomValidity(valid ? "" : "Select an installed agent for this stage.");
        hint.textContent = !platform.value ? "" : !valid ? "Client unavailable" : [
          image, mcp ? (agent() === "hermes" ? "Isolated Hermes client · shared scene" : "Pi tools · shared scene") : ""
        ].filter(Boolean).join(" · ");
        hint.classList.toggle("using-mcp", mcp);
      }
      updateClient();
      const access = select("Access", [], "");
      function refreshAccess(previous) {
        const ids = Object.keys(profile.access[agent()] || {});
        access.replaceChildren(...ids.map(id => new Option(profile.access[agent()]?.[id].label, id)));
        if (unassigned && ids.length > 1) access.prepend(new Option("Select access", "", true, true));
        access.required = ids.length > 1;
        access.parentElement.hidden = ids.length < 2;
        field.classList.toggle("multiple-access", ids.length > 1);
        if (ids.includes(previous)) access.value = previous;
      }
      refreshAccess(previous?.access.value || candidate.stage_access?.[stage] || candidate.default_access);
      const model = select("Model", [], "");
      function refreshModels(previous, initial = false) {
        const ids = profile.access[agent()]?.[access.value]?.models || [];
        model.replaceChildren();
        const inherits = ids.includes(candidate.model);
        if (!candidate.model) model.add(new Option("Select model", ""));
        model.required = !candidate.model;
        model.disabled = !access.value;
        if (inherits) model.add(new Option("Use default · " + candidate.model, ""));
        for (const id of ids) model.add(new Option(id, id));
        if (previous && ids.includes(previous)) model.value = previous;
        if (access.value && (!ids.length || (initial && previous && !ids.includes(previous)))) {
          const unavailable = new Option(previous ? previous + " (unavailable)" : "No models available", "");
          unavailable.disabled = true;
          model.add(unavailable);
          unavailable.selected = true;
        }
        model.setCustomValidity(!ids.length || model.selectedOptions[0]?.disabled ? "Select an available model." : "");
      }
      refreshModels(previous?.model.value ?? candidate.stage_model?.[stage], true);

      model.onchange = () => model.setCustomValidity("");
      const thinking = select("Thinking", [["", "Use default · " + (candidate.thinking || "model default")],
        ...["off","minimal","low","medium","high","xhigh","max"].map(t => [t,t])], previous?.thinking.value ?? candidate.stage_thinking?.[stage]);
      function refreshThinking(previous) {
        const allowed = profile.access[agent()]?.[access.value]?.thinking;
        const levels = allowed || ["","off","minimal","low","medium","high","xhigh","max"];
        thinking.replaceChildren(...levels.map(t => new Option(t || "Use default · " + (candidate.thinking || "model default"),t)));
        thinking.value = levels.includes(previous) ? previous : (allowed?.includes("medium") ? "medium" : levels[0]);
      }
      refreshThinking(thinking.value);
      access.onchange = () => { refreshModels(model.value); refreshThinking(thinking.value); };
      field.append(hint);
      platform.onchange = () => { updateClient(); refreshAccess(access.value); access.onchange(); };
      const pos = stages.indexOf(stage);
      rows.insertBefore(field, rows.children[pos] || null);
      const control = {stage, platform, access, model, thinking};
      control.initial = previous ? null : JSON.stringify(choice(control));
      controls.splice(pos, 0, control);
    }
    for (const stage of stages) addStage(stage);
    let starting = candidate.stage;
    function selectStart(stage) {
      starting = stage;
      planDialog.dataset.next = String(stage);
      rows.querySelector('input[value="' + stage + '"]').checked = true;
      el("selected-stage").textContent = "Starting: Stage " + stage +
        (project.stages.includes(stage) ? "" : " · needs stage" + stage + ".txt");
      markStageRuns(state);
    }
    const add = el("stage-next");
    add.disabled = false;
    add.onclick = () => {
      // Fill gaps left by removed stages before extending the plan.
      let stage = 0;
      while (stages[stage] === stage) stage++;
      stages.splice(stage, 0, stage);
      addStage(stage, controls[stage - 1]);
      markStageRuns(state);
      rows.children[stage].scrollIntoView({block:"nearest"});
    };
    selectStart(starting);
    save.disabled = false;
    if (state.status === "running" || isDirect(project.name, candidate.name)) error.textContent = "Changes apply when this candidate next starts.";
    const form = el("stage-plan-form");
    // Unused stages can reference retired models. Only validate rows being saved.
    form.noValidate = true;
    form.onsubmit = async event => {
      event.preventDefault();
      const changes = controls.filter(c => (c.stage === starting && assignedModel(candidate, c.stage)) ||
        JSON.stringify(choice(c)) !== c.initial);
      if (changes.some(c => !c.platform.reportValidity() || !c.access.reportValidity() || !c.model.reportValidity())) return;
      save.disabled = true;
      const settings = Object.fromEntries(changes.map(c => [c.stage, choice(c)]));
      try {
        const removed = [...original].filter(n => !stages.includes(n));
        await request(path + "/candidates/" + encodeURIComponent(candidate.name) + "/stage-plan", "PUT", {...locationChoice(), stages:settings, starting_stage:starting, ...(removed.length ? {removed_stages:removed} : {})});
        await loadProjects();
        planDialog.close();
      } catch (e) { error.textContent = e.message; save.disabled = false; }
    };
  } catch (e) { error.textContent = e.message; }
}
function stageSelect(project,candidate) {
  const select = document.createElement("select");
  select.className = "stage-select";
  select.setAttribute("aria-label", candidate.name + " stage");
  for (const stage of candidate.planned_stages)
    select.add(new Option("Stage "+stage+(project.stages?.includes(stage) ? "" : " · prompt pending"),stage));
  select.value = String(candidate.stage);
  select.disabled = !synced || candidate.enabled === false;
  select.onchange = async () => {
    select.disabled = true;
    try {
      await request("/api/projects/"+encodeURIComponent(project.name)+"/candidates/"+encodeURIComponent(candidate.name)+"/stage","PUT",{stage:Number(select.value)});
      candidate.stage = Number(select.value);
      await loadProjects();
    } catch (error) {
      select.value = String(candidate.stage);
      el("selection-error").textContent = error.message;
    } finally { select.disabled = !synced || candidate.enabled === false; }
  };
  return select;
}
const pendingCandidates = new Set();
let selectionLoop, waitingDraft = null;
function singleRound(loop) {
  return loop.status === "running" && loop.mode === "once" && loop.rounds === 1 && Array.isArray(loop.queue);
}
function waitingKeys(loop) {
  return loop.queue.slice(loop.position || 0).map(([p,c]) => plotKey(p,c));
}
function syncLoopSelection(loop) {
  const running = loop.status === "running" && Array.isArray(loop.queue);
  const id = running ? loop.id : null;
  if (selectionLoop !== id || !singleRound(loop)) waitingDraft = null;
  if (selectionLoop !== id || singleRound(loop)) pendingCandidates.clear();
  selectionLoop = id;
  const single = singleRound(loop);
  const enrolled = new Set((single ? loop.queue.slice(0,loop.position || 0) : loop.queue || []).map(([p,c]) => plotKey(p,c)));
  const paused = new Map((loop.deselected || []).map(item => [plotKey(item.project,item.candidate), item.event]));
  const waiting = single ? waitingDraft || new Set(waitingKeys(loop)) : pendingCandidates;
  if (single) for (const key of enrolled) waiting.delete(key);
  for (const input of document.querySelectorAll(".plot-label input")) {
    const key = plotKey(input.dataset.project, input.value);
    if (input.closest(".candidate-off")) {
      pendingCandidates.delete(key);
      waiting.delete(key);
      input.checked = false;
      input.disabled = true;
      continue;
    }
    const failure = paused.get(key);
    if (failure && dismissed.get(key) !== failure) {
      excluded.add(key);
      dismissed.set(key, failure);
      waiting.delete(key);
      remember();
    }
    if (enrolled.has(key)) {
      pendingCandidates.delete(key);
      if (dismissed.delete(key)) {
        excluded.delete(key);
        remember();
      }
    }
    const direct = isDirect(input.dataset.project, input.value, loop);
    const unassigned = input.dataset.unassigned === "true";
    input.checked = direct || (running && enrolled.has(key)) || (!unassigned && (running ? waiting.has(key) : !excluded.has(key)));
    input.disabled = direct || unassigned || (running && enrolled.has(key));
    input.closest(".plot-label").querySelector(".direct-note").hidden = !direct;
    input.closest(".plot-label").querySelector(".paused-note").hidden = !failure || input.checked;
  }
  for (const card of document.querySelectorAll(".project-card")) card.refreshCount();
}

async function loadProjects(latest) {
  projects = latest || await request("/api/projects");
  if (Array.isArray(legacyProjects)) {
    for (const p of projects) if (!legacyProjects.includes(p.name)) {
      for (const c of p.candidates) excluded.add(plotKey(p.name,c.name));
    }
    legacyProjects = null; remember();
  }
  const box = el("projects");
  box.replaceChildren();
  for (const p of projects) {
    const group = document.createElement("section"), head = document.createElement("div");
    const parent = document.createElement("input"), toggle = document.createElement("button");
    const title = document.createElement("b"), count = document.createElement("small");
    const body = document.createElement("div"), children = [];
    group.className = "project-card"; head.className = "project-head"; body.className = "project-body";
    parent.type = "checkbox"; parent.setAttribute("aria-label","Select all candidates in "+p.name);
    toggle.type = "button"; toggle.className = "project-toggle";
    title.textContent = p.display_name || p.name;
    title.title = p.name;
    toggle.append(title,count);
    body.id = "candidates-"+p.name; toggle.setAttribute("aria-controls",body.id);
    function disclose(open) {
      if (open) expanded.add(p.name); else expanded.delete(p.name);
      body.hidden = !open; toggle.setAttribute("aria-expanded",String(open));
    }
    toggle.onclick = () => disclose(body.hidden);
    const summary = (p.maps || []).flatMap(map => {
      const plots = p.candidates.filter(c => c.enabled !== false && c.map_id === map.id).map(c => c.plot).sort();
      if (!plots.length) return [];
      const numbers = plots.map(id => /^plot_(\d+)$/.exec(id)?.[1]);
      const contiguous = numbers.every((n, i) => n && Number(n) === Number(numbers[0]) + i);
      const label = contiguous && plots.length > 1 ? "Plots " + numbers[0] + "–" + numbers.at(-1) : plots.join(", ");
      return [map.name + ": " + label];
    });
    function refresh() {
      const n = children.filter(input => input.checked).length;
      parent.checked = n > 0 && n === children.length;
      parent.indeterminate = n > 0 && n < children.length;
      parent.disabled = !children.some(input => !input.disabled);
      const free = p.maps?.reduce((total, map) => total + map.plots.length, 0);
      count.textContent = !children.length && free ? free + (free === 1 ? " free plot" : " free plots")
        : [...summary, n + " / " + children.length + " selected"].join(" · ");
    }
    group.refreshCount = refresh;
    function choose(input,checked) {
      if (input.disabled) return;
      input.checked = checked;
      if (checked) input.closest(".plot-label").querySelector(".paused-note").hidden = true;
      const key = plotKey(p.name,input.value);
      if (singleRound(state)) {
        waitingDraft ??= new Set(waitingKeys(state));
        if (checked) waitingDraft.add(key); else waitingDraft.delete(key);
      } else if (selectionLoop) {
        if (checked) pendingCandidates.add(key); else pendingCandidates.delete(key);
      } else if (checked) excluded.delete(key); else excluded.add(key);
    }
    parent.onchange = () => {
      for (const input of children) choose(input,parent.checked);
      disclose(parent.checked); remember(); refresh(); capacityControls(); plan();
    };
    head.append(parent,toggle);
    for (const c of p.candidates) {
      const row = document.createElement("div"), label = document.createElement("label");
      const input = document.createElement("input"), text = document.createElement("span");
      const name = document.createElement("b"), model = document.createElement("small");
      row.className = c.enabled === false ? "plot-row candidate-off" : "plot-row";
      label.className = "plot-label";
      input.type = "checkbox"; input.value = c.name; input.dataset.project = p.name; input.checked = !excluded.has(plotKey(p.name,c.name));
      const map = p.maps?.find(m => m.id === c.map_id) || p.maps?.[0];
      name.textContent = map ? map.name + ": " + c.plot + (c.name === c.plot ? "" : " · " + c.name) : c.name;
      input.dataset.unassigned = String(!assignedModel(c));
      model.textContent = (assignedModel(c) || "Select a model in Stage settings") + (c.stage_blender_mcp?.[c.stage] ?
        " · " + agentName({platform:c.stage_platform?.[c.stage]}) + " · Blender MCP" : ""); text.append(name,model);
      const dataStatus = document.createElement("small");
      dataStatus.className = "data-status" + (c.data_available ? " present" : "");
      dataStatus.textContent = c.data_available ? "/data available" : "/data missing";
      const paused = document.createElement("small");
      paused.className = "paused-note";
      paused.hidden = true;
      paused.textContent = "Stopped · Select to retry";
      const direct = document.createElement("small");
      direct.className = "direct-note";
      direct.textContent = "Running separately · API";
      direct.hidden = true;
      text.append(dataStatus, paused, direct);
      if (c.enabled !== false) children.push(input);
      input.onchange = () => { choose(input,input.checked); remember(); refresh(); capacityControls(); plan(); };
      label.append(input,text); row.append(label);
      if (p.stages?.length) row.append(stageSelect(p,c));
      const edit = document.createElement("button");
      edit.type = "button"; edit.className = "secondary"; edit.textContent = "Stage settings";
      edit.onclick = () => openStagePlan(p,c);
      const actions = document.createElement("div");
      actions.className = "plot-actions";
      actions.dataset.galleryProject = p.name;
      actions.dataset.galleryCandidate = c.name;
      if (c.enabled === false) {
        const note = document.createElement("small");
        note.className = "disabled-note";
        note.textContent = "Disabled";
        actions.append(note);
      }
      actions.append(edit);
      row.append(actions);
      body.append(row);
    }
    const footer = document.createElement("div");
    footer.className = "project-actions";
    body.append(footer);
    const add = document.createElement("button");
    add.type = "button"; add.className = "add-plot"; add.textContent = "+ Add candidate";
    const full = p.maps?.length && !p.maps.some(m => m.plots.length);
    if (full) {
      const note = document.createElement("small");
      note.textContent = "All plots assigned";
      footer.append(note);
    } else {
      add.onclick = () => addPlot(p);
      footer.append(add);
    }
    const checker = document.createElement("button");
    checker.type = "button";
    checker.className = "secondary";
    checker.textContent = "Checker";
    checker.onclick = () => openChecker(p);
    footer.append(checker);
    if (p.has_prompt) {
      const editPrompt = document.createElement("button");
      editPrompt.type = "button";
      editPrompt.className = "secondary";
      editPrompt.textContent = "Project prompt";
      editPrompt.onclick = () => openProjectPrompt(p);
      footer.append(editPrompt);
    }
    refresh();
    if (!expandedBefore.has(p.name)) {
      expandedBefore.add(p.name);
      if (projects.length === 1 || !children.length) expanded.add(p.name);
    }
    disclose(expanded.has(p.name)); group.append(head,body); box.append(group);
  }
  document.dispatchEvent(new Event("gallery:refresh"));
  syncLoopSelection(state);
  if (!projects.length) box.textContent = "No projects available.";
  plan();
}

async function selectMode(mode, finish = false) {
  if (savingMode) return;
  if (!finish && mode === "loop" && !el("rounds").disabled && !el("rounds").reportValidity()) return;
  selectedMode = mode;
  if (state.status !== "running") { plan(); return; }
  const id = state.id;
  savingMode = true;
  revision++;
  plan();
  el("selection-error").textContent = "";
  try {
    const updated = await request("/api/loop/mode", "PUT", {loop_id:id, mode,
      runs:finish ? 0 : mode === "loop" ? el("rounds").valueAsNumber : 1, remaining:true});
    if (state.id === id) {
      // The write response carries scheduling state only. The poll owns live activity.
      state = {...state, mode:updated.mode, total:updated.total, position:updated.position, rounds:updated.rounds};
      if (finish) el("rounds").value = 0;
      render(state);
    }
  } catch (error) {
    selectedMode = state.mode;
    el("selection-error").textContent = error.message;
  } finally { savingMode = false; revision++; plan(); }
}
for (const radio of document.querySelectorAll(".run-modes input")) {
  radio.onchange = () => selectMode(radio.value);
}
el("rounds").onchange = () => {
  if (state.status === "running" && selectedMode === "loop") selectMode("loop");
};
el("finish-active").onclick = () => selectMode("loop", true);
el("cancel-loop").onclick = async () => {
  const {id, log_url, candidate, round} = state;
  const detail = state.active_runs?.length > 1 ? "Stop all active runs and cancel all remaining turns in this loop." : candidate ? "Stop " + candidate + " and cancel all remaining turns in this loop." : "Stop this loop and cancel all remaining turns.";
  if (!await confirmAction("Cancel this run?", detail, "Cancel run", "Keep running")) return;
  if (state.status !== "running" || state.id !== id || state.round !== round || state.log_url !== log_url) {
    el("network").textContent = "The run changed while the dialog was open.";
    return;
  }
  try {
    render(await request("/api/loop/cancel", "POST", {scope:"loop", loop_id:id, log_url:log_url || null}));
  } catch (error) { el("network").textContent = error.message; }
};

let monitoredStart = NaN, monitoredEnd = null, monitoredDirect = false;
el("cancel-direct").onclick = async () => {
  const job = state.direct_runs?.find(item => item.log_url === monitored);
  if (!job?.can_cancel_direct || !await confirmAction("Cancel this run?",
      "Stop " + job.candidate + " only. Other candidates will keep running.", "Cancel run", "Keep running")) return;
  if (!state.direct_runs?.some(item => item.log_url === job.log_url)) return;
  try {
    await request("/api/loop/cancel","POST",{scope:"direct",loop_id:"direct",log_url:job.log_url});
  } catch (error) { el("selection-error").textContent = error.message; }
};
function candidateStart(run) {
  const prepared = Date.parse(run.step_started);
  // A run adopted during a rolling upgrade can have an earlier launch log.
  const stamp = /-(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z\.log$/.exec(run.log_url || "");
  if (stamp) {
    const launch = Date.parse(stamp[1]+"-"+stamp[2]+"-"+stamp[3]+"T"+stamp[4]+":"+stamp[5]+":"+stamp[6]+"Z");
    if (!Number.isFinite(prepared) || launch + 1000 <= prepared) return launch;
  }
  return prepared;
}
function elapsed(start, end){
  if (!Number.isFinite(start) || !Number.isFinite(end)) return "";
  const sec = Math.max(0, Math.floor((end - start) / 1000));
  return Math.floor(sec/60)+"m "+String(sec%60).padStart(2,"0")+"s elapsed";
}
function updateTimers() {
  const end = state.finished ? Date.parse(state.finished) : Date.now();
  el("elapsed").textContent = elapsed(monitoredStart, monitoredDirect ? Date.now() : monitoredEnd ?? end);
  const duration = elapsed(Date.parse(state.started), end);
  const total = el("loop-elapsed");
  total.hidden = state.status !== "running" || !duration;
  total.textContent = total.hidden ? "" : "Total loop time · " + duration;
}
const actions = ["Preparing", "Running Pi", "Collecting output", "Publishing to GitHub"];
const actionIds = ["prepare", "pi", "collect", "publish"];
let currentRun = "", eventUrl = "", loadedEvents = "", pendingEvents = "", nextRead = 0;

function renderActions(s) {
  const panel = el("current-run");
  panel.hidden = !s.candidate;
  const run = JSON.stringify([s.id, s.round, s.project, s.candidate]);
  if (currentRun !== run) {
    currentRun = run;
    loadedEvents = "";
    nextRead = 0;
    el("pi-events").textContent = "";
  }
  if (panel.hidden) return;
  eventUrl = s.log_url || "";
  el("current-run-title").textContent =
    [s.direct ? "API run" : "Round " + s.round + "/" + (s.mode === "infinite" ? "∞" : s.rounds), s.project, s.candidate, s.model].filter(Boolean).join(" · ");
  const failedRun = s.failed_runs?.find(job => job.slot === s.slot);
  const lastPhase = failedRun?.phase || s.phase;
  const step = ["Prepare renderer", "Start container", "Preview", "Load scene", "Connect Blender MCP"].includes(lastPhase) ? "Preparing"
    : ["Run Vibe", "Run Pi", "Run Hermes", "Running Vibe", "Running Hermes"].includes(lastPhase) ? "Running Pi"
    : ["Render export", "Container cleanup"].includes(lastPhase) ? "Collecting output" : lastPhase;
  const phase = actions.indexOf(step);
  const completed = s.status === "succeeded";
  const stopped = ["failed", "interrupted"].includes(s.status);
  for (const [i, id] of actionIds.entries()) {
    el(id + "-status").closest("details").hidden = !!s.direct && i > 1;
    let label = stopped ? (phase < 0 ? "Unknown" : "Skipped") : "Pending";
    if (completed || i < phase) label = "Done";
    else if (i === phase) label = stopped ? s.status : "Running";
    el(id + "-status").textContent = label;
  }
  const result = s.recent?.findLast(r => r.round === s.round && r.candidate === s.candidate && r.path === s.output);
  el("prepare-detail").textContent = [s.project, s.stage].filter(Boolean).join(" · ");
  el("collect-detail").textContent = result ? result.files + " output files" : s.output || "Awaiting output.";
  el("publish-detail").textContent = result ? "Commit " + result.commit : "Awaiting commit.";
  if (stopped && s.detail && phase >= 0 && phase !== 1) el(actionIds[phase] + "-detail").textContent = failedRun?.detail || s.detail;
  refreshEvents(s);
}

async function refreshEvents(s = state) {
  if (document.hidden || el("current-run").hidden || !el("current-run").open || !el("pi-action").open) return;
  const view = el("pi-events");
  if (!eventUrl) {
    view.textContent = "Waiting for Pi to start.";
    return;
  }
  const url = eventUrl;
  const key = JSON.stringify([currentRun, url, s.status, s.phase]);
  if (pendingEvents === key || (loadedEvents === key &&
      (!["Running Pi","Running Vibe","Running Hermes"].includes(s.phase) || s.status !== "running" || Date.now() < nextRead))) return;
  pendingEvents = key;
  if (!view.textContent) view.textContent = "Loading events…";
  try {
    const data = await request(url + "?lines=100");
    if (pendingEvents !== key || url !== eventUrl) return;
    view.textContent = data.lines.join("\n") || "No events yet.";
    if (s.status === "failed" && ["Running Pi","Running Vibe","Running Hermes"].includes(s.phase) && s.detail) view.textContent += "\n" + s.detail;
    loadedEvents = key;
    nextRead = Date.now() + 5000;
  } catch (error) {
    if (pendingEvents === key && url === eventUrl) view.textContent = error.message;
  } finally {
    if (pendingEvents === key) pendingEvents = "";
  }
}

for (const id of ["current-run", "pi-action"]) el(id).addEventListener("toggle", () => refreshEvents());
document.addEventListener("visibilitychange", () => refreshEvents());

function eventRows(events) {
  return events.map(event => {
    const row = document.createElement("li");
    row.textContent = new Date(event.at).toISOString().slice(11, 19) + " UTC · " + event.action + " · " + event.status;
    return row;
  }).reverse();
}
let lastActivity = "", activityView = "";
function renderLive(s) {
  const panel = el("live-activity");
  const collecting = s.phase === "Collecting output", publishing = s.phase === "Publishing to GitHub";
  panel.hidden = s.status !== "running" || !(collecting || publishing || ["Running Pi","Running Vibe","Running Hermes"].includes(s.phase));
  if (panel.hidden) return;
  const events = s.live_events || [];
  const progress = s.render_view ? "Rendering · " + s.render_view
    : collecting ? s.collection_progress || "Agent finished. Preparing the output snapshot."
    : publishing ? "Saving the snapshot to GitHub." : "";
  const signature = JSON.stringify([s.id, s.log_url, progress, events]);
  const last = events.at(-1);
  if (last) {
    const age = Math.max(0, Math.floor((Date.now() - Date.parse(last.at)) / 1000));
    el("live-age").textContent = age < 60 ? "Last event " + age + "s ago" : "Last event " + Math.floor(age / 60) + "m ago";
  } else {
    el("live-age").textContent = "";
  }
  if (signature === lastActivity) return;
  lastActivity = signature;
  const view = JSON.stringify([s.id, s.log_url, !!progress]);
  const history = el("activity-history");
  if (activityView !== view) {
    history.open = !progress;
    activityView = view;
  }
  const rows = eventRows(events);
  el("live-latest").textContent = progress || rows.shift()?.textContent || "Waiting for a tool event…";
  history.hidden = !rows.length;
  el("live-list").replaceChildren(...rows);
}

let monitored = "", runListSignature = "", runHistory = [], historyDue = 0, pastKey = "";
const outcomes = {finished:"✅ Finished", failed:"❌ Failed", incomplete:"⚪ Incomplete", running:"🔵 Running"};
function runTime(item) {
  const ms = item.status === "running" ? candidateStart(item) : Date.parse(item.started);
  return Number.isFinite(ms) ? new Date(ms).toISOString().slice(0,19).replace("T"," ") + " UTC" : "";
}
el("monitor-select").onchange = event => {
  monitored = event.target.value;
  render(state);
};
function monitor(loop) {
  const key = job => job.log_url || loop.id + ":" + job.slot;
  const active = [...(loop.status === "running" ? loop.active_runs || [] : []), ...(loop.direct_runs || [])];
  const records = new Map(runHistory.map(item => [item.log_url, item]));
  const jobs = active.map(job => ({...records.get(job.log_url), ...job, status:"running"}));
  for (const job of jobs) records.delete(job.log_url);
  for (const job of loop.failed_runs || []) {
    if (job.log_url) records.set(job.log_url, {...records.get(job.log_url), ...job, status:"failed"});
  }
  jobs.push(...[...records.values()].filter(item => item.status !== "running"));
  // Keep the newest launch first, including API runs and repeated plots.
  const started = job => Date.parse(job.started) || candidateStart(job) || 0;
  jobs.sort((a, b) => started(b) - started(a) || (b.slot || 0) - (a.slot || 0));
  const picker = el("monitor-select");
  el("monitor-picker").hidden = !jobs.length;
  const signature = JSON.stringify(jobs.map(j => [key(j), j.status, j.round, j.started, j.model, j.direct]));
  if (signature !== runListSignature) {
    // A status update or a history refresh must preserve manual selection.
    const first = jobs[0];
    if (first && !Array.from(picker.options).some(option => option.value === key(first)
        || (first.status === "running" && !first.direct && option.value === loop.id + ":" + first.slot))) {
      monitored = key(first);
    }
    runListSignature = signature;
    picker.replaceChildren(...jobs.map(item => {
      const label = [outcomes[item.status], item.candidate, runTime(item),
                     item.direct ? "API run" : item.round && "Round " + item.round, item.model].filter(Boolean).join(" · ");
      const option = new Option(label, key(item));
      option.dataset.result = item.status;
      return option;
    }));
  }
  const job = jobs.find(job => key(job) === monitored) || jobs[0];
  if (!job) return loop;
  monitored = key(job);
  picker.value = monitored;
  picker.dataset.result = job.status;
  if (job.direct && job.status === "running") return {...job, id:job.log_url};
  return job.status === "running" ? {...loop, live_events:[], ...job} : {...job, archived:true};
}

let auditKey = "", auditFinished = false, auditOffset, auditPrev, auditNext, auditRequest = 0, auditDue = 0;
async function loadAudit(offset) {
  if (!auditKey) return;
  const serial = ++auditRequest;
  const query = offset == null ? "" : "&offset=" + offset;
  auditDue = Date.now() + 4000;
  try {
    const page = await request("/api/runs/" + encodeURIComponent(auditKey) + "/audit?limit=50" + query);
    if (serial !== auditRequest) return;
    const info = page.summary;
    showChecker(info);
    const summary = [
      info.partial && "Partial history", info.platform, info.blender_mcp && "Blender MCP", info.access, info.model, info.thinking, info.stage,
      info.exit_code != null && "Exit " + info.exit_code,
      info.duration_s != null && info.duration_s + " s",
      info.tool_calls && info.tool_calls + " tool calls", info.failed_phase, info.last_error, info.last_http_code && "HTTP " + info.last_http_code,
      info.commit && "Commit " + info.commit.slice(0,12),
      info.prompt_sha256 && "Prompt " + info.prompt_sha256.slice(0,12)
    ].filter(Boolean);
    el("audit-meta").textContent = summary.join(" · ");
    const rows = page.events.map(event => {
      const row = document.createElement("li");
      const time = document.createElement("time");
      time.dateTime = event.at;
      time.title = event.at;
      time.textContent = new Date(event.at).toISOString().slice(11,19) + " UTC";
      const text = document.createElement("span");
      text.textContent = [event.action, event.status, event.tool, event.error_type,
        event.duration_ms != null && event.duration_ms + " ms", event.code != null && "Exit " + event.code,
        event.time_source === "exit" && "Exit timestamp"]
        .filter(Boolean).join(" · ");
      if (event.files) text.append(document.createElement("br"), event.files.join("\n"));
      row.dataset.status = event.status;
      row.append(time, text);
      return row;
    });
    el("audit-events").replaceChildren(...rows.reverse());
    auditPrev = page.previous_offset;
    auditNext = page.next_offset;
    el("audit-prev").disabled = auditPrev == null;
    el("audit-next").disabled = auditNext == null && auditOffset == null;
    el("audit-range").textContent = page.total ? (page.offset + 1) + "–" +
      (page.offset + page.events.length) + " of " + page.total : "No events yet";
  } catch (error) {
    if (serial === auditRequest) el("audit-range").textContent = error.message;
  }
}
function selectAudit(job) {
  const id = job.run_id || (job.log_url || "").split("/").pop().replace(/\.log$/, "");
  const section = el("audit");
  section.hidden = !id || (job.archived && !job.audit_url);
  const finished = !!job.archived || job.exit_code != null;
  if (auditKey !== id || finished !== auditFinished) {
    auditFinished = finished;
    auditRequest++;
    auditKey = id;
    auditOffset = undefined;
    auditDue = 0;
    el("audit-meta").textContent = "";
    showChecker({});
    el("audit-events").replaceChildren();
    el("audit-range").textContent = "Loading…";
    el("audit-prev").disabled = el("audit-next").disabled = true;
  }
  if ((section.open || !auditDue || job.phase === "Checking delivery") &&
      !section.hidden && auditOffset == null && Date.now() >= auditDue) loadAudit();
}
el("audit").ontoggle = () => { if (el("audit").open) loadAudit(auditOffset); };
el("audit-prev").onclick = () => loadAudit(auditOffset = auditPrev);
el("audit-next").onclick = () => loadAudit(auditOffset = auditNext ?? undefined);
el("audit-latest").onclick = () => loadAudit(auditOffset = undefined);

function showPastRun(job) {
  const key = job.archived ? JSON.stringify([job.log_url, job.status, job.exit_code, job.partial,
    job.failed_phase, job.last_error, job.last_http_code, job.commit, job.output]) : "";
  el("past-run").hidden = !key;
  if (pastKey === key) return;
  pastKey = key;
  if (!key) return;
  const files = el("past-files");
  files.hidden = !job.output;
  if (job.output) files.href = "https://github.com/f24sales/litellm-free-benchmark-private/tree/main/" +
    job.output.split("/").map(encodeURIComponent).join("/");
  const events = el("past-events");
  if (job.audit_url) {
    events.textContent = [job.exit_code != null && "Exit " + job.exit_code, job.partial && "Partial history",
      job.failed_phase, job.status === "failed" && job.last_error,
      job.status === "failed" && job.last_http_code && "HTTP " + job.last_http_code,
      job.commit && "Commit " + job.commit.slice(0,12)].filter(Boolean).join(" · ") || "See Run audit below.";
    return;
  }
  events.textContent = "Loading run events…";
  request(job.log_url).then(data => {
    if (key === pastKey) events.textContent = data.lines.join("\n") || "No events recorded.";
  }).catch(error => { if (key === pastKey) events.textContent = error.message; });
}

function render(loop) {
  if (loop.direct_runs === undefined) loop.direct_runs = state.direct_runs || [];
  const s = monitor(loop);
  monitoredStart = s.archived ? Date.parse(s.started) : s.status === "running" && s.candidate ? candidateStart(s) : Date.parse(s.started);
  monitoredEnd = s.archived ? Date.parse(s.finished) : null;
  monitoredDirect = !!s.direct && !s.archived;
  el("cancel-direct").hidden = !monitoredDirect || !s.can_cancel_direct;
  selectAudit(s);
  showPastRun(s);
  markStageRuns(loop);
  el("agent-action-label").textContent = "Run " + agentName(s) + (s.blender_mcp ? " · Blender MCP" : "");
  renderLive(s);
  renderActions(s.archived ? {} : s);
  if (loop.status === "running" && loop.mode) {
    if (loop.id !== state.id || state.status !== "running" ||
        (document.activeElement !== el("rounds") && !savingMode && loop.mode === "loop")) {
      el("rounds").value = loop.mode === "loop"
        ? Math.max(0, Math.min(100, loop.total - (loop.position || 0))) : 1;
    }
    selectedMode = loop.mode;
  }
  state=loop; syncLoopSelection(loop); capacityControls(); const running=loop.status==="running", idle=s.status==="idle";
  for (const select of document.querySelectorAll(".stage-select")) select.disabled = !synced || !!select.closest(".candidate-off");
  const upgrading = projects.some(p => !Array.isArray(p.stages));
  el("rounds").min = running ? 0 : 1;
  if (!running && el("rounds").value === "0") el("rounds").value = 1;
  el("rounds-label").textContent = running ? "Additional turns" : "Rounds";
  if (upgrading && synced) el("network").textContent = "Runner update pending. Controls will be available after this loop.";
  el("cancel-loop").disabled = loop.cancelling === "loop";
  el("wheel").hidden=!(running||submitting);
  el("phase").textContent=({idle:"Ready",succeeded:"Loop completed",failed:"Loop failed",cancelled:"Loop cancelled",finished_with_skips:"Finished with skipped candidates",interrupted:"Loop interrupted"})[s.status] || s.phase || "Connecting…";
  const agentFinished = s.status === "running" && ["Collecting output", "Publishing to GitHub"].includes(s.phase);
  if (agentFinished) el("phase").textContent = "✅ " + agentName(s) + " finished";
  if (s.cancelling) el("phase").textContent = "Cancelling " + s.cancelling + "…";
  el("phase").className=(s.status==="succeeded" || (agentFinished && !s.cancelling))?"success":(["failed","interrupted"].includes(s.status)?"error":"");
  el("step").textContent=s.candidate?[s.direct ? "API run" : "Round "+s.round+"/"+(s.mode === "infinite" ? "∞" : s.rounds),s.candidate,s.model,s.stage].filter(Boolean).join(" · "):"";
  if (s.archived) {
    el("phase").textContent = outcomes[s.status];
    el("phase").className = s.status === "finished" ? "success" : s.status === "failed" ? "error" : "";
    el("step").textContent = [s.project, s.candidate, s.stage, s.model, runTime(s)].filter(Boolean).join(" · ");
  } else if (s.render_view) {
    el("phase").textContent = "Rendering · " + s.render_view;
  }
  const bar=el("progress"); bar.hidden=!loop.total; bar.max=loop.total||1; bar.value=loop.completed||0;
  el("count").textContent=loop.total ? loop.completed+" / "+loop.total+" candidate runs complete" : "";
  if (running && loop.mode) {
    const remaining = loop.mode === "infinite" ? "∞" : Math.max(0, loop.total - (loop.position || 0));
    el("count").textContent = loop.completed + " completed · " + remaining + " remaining after this run";
  }
  if (s.direct || s.archived) {
    bar.hidden = true;
    el("count").textContent = s.direct && !s.archived ? "Standalone run" : "";
  }
  updateTimers();
  el("detail").textContent=idle?"No loop has been started.":(s.detail ? (s.status==="failed"?s.phase+" · ":"")+s.detail : "")+(s.status==="failed"&&s.output?" Saved at "+s.output:"");
  if (s.archived) el("detail").textContent = s.detail || "";
  if (s.status === "failed" && s.failed_runs?.length) {
    el("detail").textContent = s.failed_runs.map(job => {
      const agent = agentName(job);
      const finished = ["Collecting output", "Publishing to GitHub"].includes(job.phase) ? agent + " finished. " : "";
      return job.candidate + " · " + finished + job.phase + " failed. " + job.detail;
    }).join("\n");
  } else if (s.recovered_at) {
    el("detail").textContent = "Run results were recovered and published after the original Git push failed.";
  }
  const results=el("results");
  const openHistory = new Set([...results.querySelectorAll("details[open]")].map(d => d.dataset.path));
  results.replaceChildren();
  if(s.recent?.length){const h=document.createElement("h3"),list=document.createElement("ul");h.textContent="Latest results";results.append(h,list);
    for(const item of [...s.recent].reverse()){const li=document.createElement("li"),link=document.createElement("a");
      li.textContent="Round "+item.round+" · "+item.candidate+" · "+item.files+" output file"+(item.files===1?"":"s")+" · ";
      link.textContent=item.commit.slice(0,8);link.href="https://github.com/f24sales/litellm-free-benchmark-private/tree/"+encodeURIComponent(item.commit)+"/"+item.path.split("/").map(encodeURIComponent).join("/");
      li.append(link);
      if (item.events?.length) {
        const details=document.createElement("details"), summary=document.createElement("summary"), steps=document.createElement("ol");
        details.dataset.path=item.path; details.open=openHistory.has(item.path);
        summary.textContent="Recent steps"; steps.append(...eventRows(item.events));
        details.append(summary,steps); li.append(details);
      }
      list.append(li);}
  }
  plan();
}
let revision=0;
async function poll(){
  const rev=revision;
  try {
    const map = await request("/api/loop?map=true");
    if (rev !== revision || submitting || savingMode) return;
    const status = map.loop ? {...map.loop, direct_runs:map.runs.filter(run => run.direct)} : map;
    if (map.setup) {
      savedCapacity = map.setup.runtime.max_containers;
      if (JSON.stringify(projects) !== JSON.stringify(map.setup.projects)) await loadProjects(map.setup.projects);
    }
    const changed = status.direct_runs?.map(job => job.log_url).join() !== state.direct_runs?.map(job => job.log_url).join();
    if (changed) document.dispatchEvent(new Event("gallery:refresh"));
    if (changed || Date.now() >= historyDue || status.id !== state.id || status.status !== state.status ||
        status.active_runs?.length !== state.active_runs?.length || status.completed !== state.completed) {
      try {
        runHistory = (await request("/api/logs?history=true&lines=1")).runs || [];
        historyDue = Date.now() + (status.status === "running" || status.direct_runs?.length ? 6000 : 30000);
      } catch { historyDue = Date.now() + 4000; }
    }
    if (status.status === "running" && status.completed !== state.completed)
      document.dispatchEvent(new Event("gallery:refresh"));
    if (state.status === "running" && status.status !== "running" ||
        status.status !== "running" && projects.some(p => !Array.isArray(p.stages))) await loadProjects();
    if(rev===revision&&!submitting&&!savingMode){synced=true;el("network").textContent="";render(status);}
  }
  catch(e){if(rev===revision){synced=false;el("network").textContent=e.message;plan();}}
  finally {setTimeout(poll, state.status==="running" || state.direct_runs?.length ? 1500 : 4000);}
}
el("loop-form").addEventListener("submit",async e=>{
  e.preventDefault();if(el("start").disabled)return;
  submitting=true;revision++;plan();el("selection-error").textContent="";el("phase").textContent="Submitting…";el("wheel").hidden=false;
  try {const candidates=selection(), names=Object.keys(candidates);
    const sequence = selectedMode === "loop" && el("sequence").checked;
    const stage_range = sequence ? {first:el("first-stage").valueAsNumber,last:el("last-stage").valueAsNumber} : undefined;
    render(await request("/api/loop","POST",{projects:names,candidates,mode:selectedMode,stage_range,
      runs:sequence ? stage_range.last-stage_range.first+1 : selectedMode === "loop" ? el("rounds").valueAsNumber : 1,
      scheme:el("scheme").checked,commit:true}));
}
  catch(err){el("selection-error").textContent=err.message; synced=false;}
  finally{submitting=false;revision++;render(state);}
});
for (const id of ["rounds","sequence","first-stage","last-stage"]) el(id).addEventListener("input",plan);
let savedCapacity = null, capacityPending = false, draftTarget = null, capacityLoop;
function activeRunCount() {
  return state.active_runs?.length ?? (state.candidate ? 1 : 0);
}
function capacityControls() {
  const running = state.status === "running";
  const loopId = running ? state.id : null;
  if (capacityLoop !== loopId) {
    draftTarget = null;
    capacityLoop = loopId;
  }
  if (state.capacity) savedCapacity = state.capacity.default ?? state.capacity.current;
  const active = activeRunCount() + (state.direct_runs?.length || 0);
  const single = singleRound(state);
  const scheduled = single ? waitingKeys(state) : [];
  const waiting = single && waitingDraft ? [...waitingDraft] : scheduled;
  const changed = single ? JSON.stringify(scheduled) !== JSON.stringify(waiting)
    : running && state.mode === "infinite" && pendingCandidates.size > 0;
  const baseline = running ? (single ? Math.max(1, Math.min(state.capacity?.current ?? savedCapacity ?? 1, active + scheduled.length)) : active) : savedCapacity ?? 1;
  const floor = running ? Math.max(1, active) : Math.max(1, state.direct_runs?.length || 0);
  const queued = Math.max(0, (state.capacity?.maximum ?? 0) - (savedCapacity ?? 0));
  const ceiling = single ? Math.max(floor, Math.min(100, active + waiting.length)) : running ? Math.min(100, active + queued + pendingCandidates.size) : 100;
  const target = Math.min(ceiling, Math.max(floor, draftTarget ?? baseline));
  draftTarget = target === baseline ? null : target;
  el("capacity-label").textContent = running ? "Parallel runs" : "Parallel run limit";
  el("maxc").value = target;
  const selected = (single ? waiting : [...pendingCandidates]).map(k => JSON.parse(k)[1]);
  el("capacity-status").textContent = running ? active + " active" +
    (selected.length ? (single ? " · Next: " : " · Selected to join: ") + selected.join(", ") : "") +
    (changed ? " · Unsaved selection" : "") : state.direct_runs?.length ? state.direct_runs.length + " active via API" : "";
  el("capacity-down").disabled = !savedCapacity || target <= floor || capacityPending;
  el("capacity-up").disabled = !savedCapacity || target >= ceiling || capacityPending;
  el("save").disabled = !savedCapacity || (target === baseline && !changed) || capacityPending || (running && !!state.cancelling);
}
for (const [id, delta] of [["capacity-up", 1], ["capacity-down", -1]]) {
  el(id).onclick = () => { draftTarget = Number(el("maxc").value) + delta; capacityControls(); };
}
el("save").onclick = async () => {
  const target = Number(el("maxc").value);
  const running = state.status === "running";
  const single = singleRound(state);
  const maximum = running && !single ? Math.max(savedCapacity, target) : target;
  const additions = running ? [...pendingCandidates]
    .slice(0, state.mode === "infinite" ? pendingCandidates.size : target - activeRunCount() - (state.direct_runs?.length || 0))
    .map(k => JSON.parse(k)) : [];
  capacityPending = true;
  capacityControls();
  try {
    const change = {max_containers:maximum, loop_id:state.id, additions};
    if (single) change.waiting = [...(waitingDraft || waitingKeys(state))].map(k => JSON.parse(k));
    const offer = await request("/api/runtime", "PUT", {...change, preview:true});
    const names = offer.jobs.map(([project,candidate]) => project + " / " + candidate);
    const count = names.length;
    const detail = count ? "This will start " + count + " new run" + (count === 1 ? "" : "s") + " now. " + names.join(", ")
      : "This will start 0 new runs now.";
    const later = (single ? change.waiting : change.additions).filter(([p,c]) =>
      !offer.jobs.some(([project,candidate]) => project === p && candidate === c)).map(([,c]) => c);
    const removed = single ? offer.previous_queue.slice(offer.position).filter(([p,c]) =>
      !change.waiting.some(([project,candidate]) => project === p && candidate === c)) : [];
    const message = detail + (later.length ? " Waiting: " + later.join(", ") + "." : "") +
      (removed.length ? " Remove from queue: " + removed.map(([,c]) => c).join(", ") + "." : "");
    if (!await confirmAction(single ? "Save this round?" : change.additions.length ? "Add selected candidates?" : "Set parallel runs to " + maximum + "?", message, "Save", "Go back")) return;
    const result = await request("/api/runtime", "PUT", {...change, expected:offer});
    draftTarget = null;
    if (single) {
      waitingDraft = null;
      revision++;
      render(await request("/api/loop"));
      el("settings-message").textContent = count ? "Starting " + names.join(", ") + "." : "Candidate queue saved.";
      return;
    }
    savedCapacity = result.max_containers;
    if (change.additions.length) render(await request("/api/loop"));
    if (state.capacity) state.capacity = {...state.capacity, current:savedCapacity};
    el("settings-message").textContent = running ? (count ? "Starting " + names.join(", ") + "." : "Candidate queue saved.") : "Parallel run limit set to " + savedCapacity + ".";
  } catch (error) { el("settings-message").textContent = error.message; }
  finally { capacityPending = false; capacityControls(); }
};
loadProjects().catch(e=>{el("projects").textContent=e.message;});
request("/health").then(h=>{savedCapacity=h.runtime.max_containers;el("maxc").value=savedCapacity;capacityControls();}).catch(e=>{el("settings-message").textContent=e.message;});
setInterval(() => { if (state.status === "running" || monitoredDirect) updateTimers(); }, 1000);
poll();

const checkerDialog = el("checker-dialog");
let checkerRequest = 0;
el("close-checker").onclick = () => checkerDialog.close();

function setupJudge(config, choices) {
  const agent = el("checker-platform"), access = el("checker-access");
  const model = el("checker-model"), thinking = el("checker-thinking");
  const enabled = el("checker-enabled"), availability = el("checker-availability");
  const current = () => choices[access.value];
  const agents = [...new Set(choices.map(c => c.platform))];
  agent.replaceChildren(...agents.map(id => new Option(({pi:"Pi", vibe:"Vibe", hermes:"Hermes"})[id] || id, id)));
  if (agents.includes(config.platform)) agent.value = config.platform;
  function showModels(initial) {
    const row = current();
    model.replaceChildren(new Option("Select a vision model", ""));
    for (const id of row?.models || []) model.add(new Option(id, id));
    const levels = row?.thinking || ["off", "minimal", "low", "medium", "high", "xhigh", "max"];
    thinking.replaceChildren(new Option("Model default", ""), ...levels.map(t => new Option(t, t)));
    if (initial && config.model && row?.models.includes(config.model)) {
      model.value = config.model;
      thinking.value = config.thinking === "none" ? "off" : config.thinking || "";
    }
    availability.textContent = !choices.length ? "No verified vision model is available for this project." :
      !row ? "Select an API access. Interactive sign-ins are unavailable for judging." :
      "Only verified vision models are listed. Each vote uses a fresh request without builder history.";
    model.required = enabled.checked;
    access.required = enabled.checked;
  }
  function showAccess(initial) {
    const rows = choices.filter(c => c.platform === agent.value);
    access.replaceChildren(new Option("Select access", ""));
    for (const row of rows) {
      const duplicate = rows.some(c => c !== row && c.label === row.label);
      access.add(new Option(row.label + (duplicate ? " · " + row.profile : ""), String(choices.indexOf(row))));
    }
    const match = rows.find(c => c.profile === config.profile && c.access === config.access);
    if (initial && match && agent.value === config.platform) access.value = String(choices.indexOf(match));
    else if (rows.length === 1 && !(initial && config.model)) access.selectedIndex = 1;
    showModels(initial);
    if (initial && config.model && !model.value) {
      availability.textContent = "Saved selection unavailable · " + config.model + ". Choose a verified vision model to enable the judge.";
    }
  }
  agent.onchange = () => showAccess(false);
  access.onchange = () => showModels(false);
  enabled.onchange = () => { model.required = access.required = enabled.checked; };
  showAccess(true);
  const decision = el("checker-decision"), rounds = el("checker-rounds");
  decision.value = config.decision;
  decision.onchange = rounds.onchange = () => {
    const rule = decision.value === "strict" ? "Require a clear gain with no important regression." :
      "Allow minor tradeoffs outside the stage objective. Broken or missing parts still count.";
    el("checker-rule").textContent = rule + (rounds.value === "2" ?
      " The new build must win both votes. A split or tie keeps the previous build." :
      " A tie keeps the previous build.");
  };
  decision.onchange();
  el("checker-include").checked = config.include_stage_prompt;
  el("checker-instructions").value = config.instructions;
  return () => {
    if (current() && model.value) {
      const {profile, platform, access} = current();
      Object.assign(config, {profile, platform, access, model:model.value, thinking:thinking.value || null});
    }
    config.include_stage_prompt = el("checker-include").checked;
    config.instructions = el("checker-instructions").value.trim();
    config.decision = decision.value;
  };
}

async function openChecker(project) {
  const serial = ++checkerRequest;
  const path = "/api/projects/" + encodeURIComponent(project.name) + "/checker";
  const fields = el("checker-fields");
  const error = el("checker-error");
  error.textContent = "";
  fields.disabled = true;
  el("checker-project").textContent = project.display_name || project.name;
  el("checker-form").reset();
  fields.hidden = true;
  error.textContent = "Loading vision models…";
  el("checker-criteria").replaceChildren();
  checkerDialog.showModal();
  try {
    const {config, revision, choices} = await request(path);
    if (serial !== checkerRequest || !checkerDialog.open) return;
    fields.hidden = false;
    error.textContent = "";
    const numbers = ["rounds", "min_changed_blocks", "max_rejects_in_row", "timeout_seconds"];
    el("checker-enabled").checked = config.enabled;
    for (const key of numbers) el("checker-" + key).value = config[key];
    const saveJudge = setupJudge(config, choices);
    for (const key of ["candidates", "stages"]) el("checker-" + key).value = JSON.stringify(config[key], null, 2);
    const stages = new Set([...(project.stages || []).map(String), ...Object.keys(config.criteria)]);
    for (const stage of [...stages].sort((a,b) => a-b)) {
      const label = document.createElement("label");
      const field = document.createElement("textarea");
      field.rows = 2;
      field.maxLength = 4000;
      field.dataset.stage = stage;
      field.placeholder = "Optional guidance for this stage";
      field.value = config.criteria[stage] || "";
      label.append("Stage " + stage, field);
      el("checker-criteria").append(label);
    }
    fields.disabled = false;
    el("checker-form").onsubmit = async event => {
      event.preventDefault();
      fields.disabled = true;
      error.textContent = "";
      try {
        config.enabled = el("checker-enabled").checked;
        saveJudge();
        for (const key of numbers) config[key] = Number(el("checker-" + key).value);
        for (const key of ["candidates", "stages"]) config[key] = JSON.parse(el("checker-" + key).value);
        config.criteria = {};
        for (const field of el("checker-criteria").querySelectorAll("textarea")) {
          if (field.value.trim()) config.criteria[field.dataset.stage] = field.value.trim();
        }
        await request(path, "PUT", {expected:revision, config});
        if (serial === checkerRequest) {
          checkerDialog.close();
          el("settings-message").textContent = "Checker settings saved for future runs.";
        }
      } catch (e) {
        if (serial === checkerRequest) {
          fields.disabled = false;
          error.textContent = e.message;
        }
      }
    };
  } catch (e) {
    if (serial === checkerRequest) error.textContent = e.message;
  }
}

function showChecker(info) {
  const result = info.checker;
  el("checker-result").hidden = !result;
  if (!result) {
    el("recheck-message").textContent = "";
    return;
  }
  el("checker-status").textContent = ["Checker", result.status.replace("_", " "),
    result.answers?.length && result.model, result.answers?.length && result.thinking].filter(Boolean).join(" · ");
  el("checker-reason").textContent = result.reason;
  el("checker-task").textContent = result.task ? "Next task · " + result.task : "";
  const retry = el("recheck");
  retry.hidden = !result.pending;
  retry.disabled = false;
  retry.onclick = async () => {
    retry.disabled = true;
    const path = "/api/projects/" + encodeURIComponent(info.project) + "/candidates/" +
      encodeURIComponent(info.candidate) + "/checker/" + encodeURIComponent(result.run_id) + "/recheck";
    try {
      const job = await request(path, "POST");
      if (auditKey === result.run_id) el("recheck-message").textContent = "Re-check started · " + job.run_id;
    } catch (e) {
      if (auditKey === result.run_id) {
        el("recheck-message").textContent = e.message;
        retry.disabled = false;
      }
    }
  };
}
