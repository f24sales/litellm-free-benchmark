"use strict";
const el = id => document.getElementById(id);
const choiceKey = "f24.benchmark.excludedPlots";
let projects = [], state = {status:"unknown"}, submitting = false, synced = false;
let excluded = new Set(), legacyProjects = null;
try {
  const saved = JSON.parse(localStorage.getItem(choiceKey));
  if (Array.isArray(saved)) excluded = new Set(saved);
  else legacyProjects = JSON.parse(localStorage.getItem("f24.benchmark.projects"));
} catch {}
const plotKey = (project, candidate) => JSON.stringify([project, candidate]);
function remember() {
  try { localStorage.setItem(choiceKey, JSON.stringify([...excluded])); } catch {}
}
function selection() {
  const entries = projects.map(p => [p.name, p.candidates.map(c => c.name)
    .filter(c => !excluded.has(plotKey(p.name, c)))]);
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
function plan() {
  const n = Object.values(selection()).reduce((a,names)=>a+names.length,0);
  const rounds=el("rounds").valueAsNumber, valid=Number.isInteger(rounds)&&rounds>=1&&rounds<=100;
  const total=n*rounds;
  el("plan").textContent = n && valid ? total+" candidate run"+(total===1?"":"s")+", with a private Git commit after each successful run." : "Select a plot and enter 1 to 100 rounds.";
  el("start").disabled=!projects.every(p=>Array.isArray(p.stages)) || !synced || submitting || state.status==="running" || !n || !valid;
}
async function loadProjects() {
  projects=await request("/api/projects");
  if (Array.isArray(legacyProjects)) {
    for (const p of projects) if (!legacyProjects.includes(p.name)) {
      for (const c of p.candidates) excluded.add(plotKey(p.name,c.name));
    }
    legacyProjects = null;
    remember();
  }
  const box=el("projects"), dropdown=el("candidate-project");
  box.replaceChildren(); dropdown.replaceChildren();
  for (const p of projects) {
    const group = document.createElement("div"), heading = document.createElement("label");
    const parent = document.createElement("input"), children = [];
    group.className = "project";
    parent.type = "checkbox";
    heading.append(parent, document.createTextNode(p.name));
    group.append(heading);
    function refresh() {
      const count = children.filter(input => input.checked).length;
      parent.checked = count > 0 && count === children.length;
      parent.indeterminate = count > 0 && count < children.length;
      parent.disabled = children.length === 0;
      plan();
    }
    function choose(input, checked) {
      input.checked = checked;
      const key = plotKey(p.name, input.value);
      if (checked) excluded.delete(key); else excluded.add(key);
    }
    for (const c of p.candidates) {
      const row = document.createElement("label"), input = document.createElement("input");
      input.type = "checkbox"; input.value = c.name; input.checked = !excluded.has(plotKey(p.name,c.name));
      row.className = "plot-choice";
      row.append(input, document.createTextNode(c.name + " · " + c.model));
      children.push(input); group.append(row);
      input.onchange = () => { choose(input,input.checked); remember(); refresh(); };
    }
    parent.onchange = () => {
      for (const input of children) choose(input,parent.checked);
      remember(); refresh();
    };
    refresh();
    box.append(group); dropdown.add(new Option(p.name,p.name));
  }
  if(!projects.length)box.textContent="No projects available.";
  plan();
}
function stageControls() {
  const box = el("stages");
  box.replaceChildren();
  for (const project of projects) {
    for (const candidate of project.candidates) {
      if (!project.stages?.length) continue;
      const row = document.createElement("div");
      row.className = "controls";
      const base = "/api/projects/" + encodeURIComponent(project.name) + "/candidates/" + encodeURIComponent(candidate.name);
      const label = document.createElement("span");
      label.textContent = candidate.name + " · Stage " + candidate.stage;
      row.append(label);
      for (const [symbol, direction] of [["−", -1], ["+", 1]]) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "secondary";
        button.textContent = symbol;
        const next = project.stages[project.stages.indexOf(candidate.stage) + direction];
        button.disabled = !synced || state.status === "running" || next === undefined;
        button.onclick = async () => {
          try {
            await request(base + "/stage", "PUT", {stage: next});
            await loadProjects();
            stageKey = "";
            render(state);
          } catch (error) { el("selection-error").textContent = error.message; }
        };
        row.append(button);
      }
      box.append(row);
    }
  }
}

for (const scope of ["candidate", "loop"]) {
  el("cancel-" + scope).onclick = async () => {
    try {
      render(await request("/api/loop/cancel", "POST", {scope, loop_id: state.id, log_url: state.log_url || null}));
    } catch (error) { el("network").textContent = error.message; }
  };
}
let stageKey = "";
function elapsed(){
  if(!state.started)return "";
  const end=state.finished?Date.parse(state.finished):Date.now();
  const sec=Math.max(0,Math.floor((end-Date.parse(state.started))/1000));
  return Math.floor(sec/60)+"m "+String(sec%60).padStart(2,"0")+"s elapsed";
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
    ["Round " + s.round + "/" + s.rounds, s.project, s.candidate, s.model].filter(Boolean).join(" · ");
  const phase = actions.indexOf(s.phase);
  const completed = s.status === "succeeded";
  const stopped = ["failed", "interrupted"].includes(s.status);
  for (const [i, id] of actionIds.entries()) {
    let label = stopped ? "Skipped" : "Pending";
    if (completed || i < phase) label = "Done";
    else if (i === phase) label = stopped ? s.status : "Running";
    el(id + "-status").textContent = label;
  }
  const result = s.recent?.findLast(r => r.round === s.round && r.candidate === s.candidate && r.path === s.output);
  el("prepare-detail").textContent = [s.project, s.stage].filter(Boolean).join(" · ");
  el("collect-detail").textContent = result ? result.files + " output files" : s.output || "Awaiting output.";
  el("publish-detail").textContent = result ? "Commit " + result.commit : "Awaiting commit.";
  if (stopped && s.detail && phase >= 0 && phase !== 1) el(actionIds[phase] + "-detail").textContent = s.detail;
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
      (s.phase !== "Running Pi" || s.status !== "running" || Date.now() < nextRead))) return;
  pendingEvents = key;
  if (!view.textContent) view.textContent = "Loading events…";
  try {
    const data = await request(url + "?lines=100");
    if (pendingEvents !== key || url !== eventUrl) return;
    view.textContent = data.lines.join("\n") || "No events yet.";
    if (s.status === "failed" && s.phase === "Running Pi" && s.detail) view.textContent += "\n" + s.detail;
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

let lastActivity = "";
function renderLive(s) {
  const panel = el("live-activity");
  panel.hidden = s.status !== "running" || s.phase !== "Running Pi";
  if (panel.hidden) return;
  const events = s.live_events || [];
  const signature = JSON.stringify([s.id, s.log_url, events]);
  const last = events.at(-1);
  if (last) {
    const age = Math.max(0, Math.floor((Date.now() - Date.parse(last.at)) / 1000));
    el("live-age").textContent = age < 60 ? "Last event " + age + "s ago" : "Last event " + Math.floor(age / 60) + "m ago";
  } else {
    el("live-age").textContent = "";
  }
  if (signature === lastActivity) return;
  lastActivity = signature;
  const labels = events.map(event => {
    const time = new Date(event.at).toISOString().slice(11, 19);
    return time + " UTC · " + event.action + " · " + event.status;
  }).reverse();
  el("live-latest").textContent = labels.shift() || "Waiting for a tool event…";
  el("live-list").replaceChildren(...labels.map(label => {
    const row = document.createElement("li");
    row.textContent = label;
    return row;
  }));
}

function render(s) {
  renderLive(s);
  renderActions(s);
  state=s; const running=s.status==="running", idle=s.status==="idle";
  const key = JSON.stringify([projects, running, synced]);
  if (stageKey !== key) { stageKey = key; stageControls(); }
  const upgrading = projects.some(p => !Array.isArray(p.stages));
  if (upgrading && synced) el("network").textContent = "Runner update pending. Controls will be available after this loop.";
  el("cancel-controls").hidden = !running || upgrading;
  el("cancel-candidate").disabled = !!s.cancelling || s.phase !== "Running Pi";
  el("cancel-loop").disabled = s.cancelling === "loop";
  el("wheel").hidden=!(running||submitting);
  el("phase").textContent=({idle:"Ready",succeeded:"Loop completed",failed:"Loop failed",cancelled:"Loop cancelled",finished_with_skips:"Finished with cancelled candidates",interrupted:"Loop interrupted"})[s.status] || s.phase || "Connecting…";
  if (s.cancelling) el("phase").textContent = "Cancelling " + s.cancelling + "…";
  el("phase").className=s.status==="succeeded"?"success":(["failed","interrupted"].includes(s.status)?"error":"");
  el("step").textContent=s.candidate?["Round "+s.round+"/"+s.rounds,s.candidate,s.model,s.stage].filter(Boolean).join(" · "):"";
  const bar=el("progress"); bar.hidden=!s.total; bar.max=s.total||1; bar.value=s.completed||0;
  el("count").textContent=s.total?s.completed+" / "+s.total+" candidate runs complete":"";
  el("elapsed").textContent=elapsed();
  el("detail").textContent=idle?"No loop has been started.":(s.detail ? (s.status==="failed"?s.phase+" · ":"")+s.detail : "")+(s.status==="failed"&&s.output?" Saved at "+s.output:"");
  const results=el("results");results.replaceChildren();
  if(s.recent?.length){const h=document.createElement("h3"),list=document.createElement("ul");h.textContent="Latest results";results.append(h,list);
    for(const item of [...s.recent].reverse()){const li=document.createElement("li"),link=document.createElement("a");
      li.textContent="Round "+item.round+" · "+item.candidate+" · "+item.files+" output file"+(item.files===1?"":"s")+" · ";
      link.textContent=item.commit.slice(0,8);link.href="https://github.com/f24sales/litellm-free-benchmark-private/tree/"+encodeURIComponent(item.commit)+"/"+item.path.split("/").map(encodeURIComponent).join("/");
      li.append(link);list.append(li);}
  }
  plan();
}
let revision=0;
async function poll(){
  const rev=revision;
  try {
    const status = await request("/api/loop");
    if (state.status === "running" && status.status !== "running" ||
        status.status !== "running" && projects.some(p => !Array.isArray(p.stages))) await loadProjects();
    if(rev===revision&&!submitting){synced=true;el("network").textContent="";render(status);}
  }
  catch(e){if(rev===revision){synced=false;el("network").textContent=e.message;plan();}}
  finally {setTimeout(poll, state.status==="running"?1500:4000);}
}
el("loop-form").addEventListener("submit",async e=>{
  e.preventDefault();if(el("start").disabled)return;
  submitting=true;revision++;plan();el("selection-error").textContent="";el("phase").textContent="Submitting…";el("wheel").hidden=false;
  try {const candidates=selection(), names=Object.keys(candidates);
    render(await request("/api/loop","POST",{projects:names,candidates,runs:el("rounds").valueAsNumber,commit:true}));
    if(matchMedia("(max-width:720px)").matches)document.querySelector(".status").scrollIntoView({block:"start"});}
  catch(err){el("selection-error").textContent=err.message; synced=false;}
  finally{submitting=false;revision++;render(state);}
});
el("rounds").addEventListener("input",plan);
el("save").addEventListener("click",async()=>{try{await request("/api/runtime","PUT",{max_containers:+el("maxc").value});el("settings-message").textContent="Settings saved.";}catch(e){el("settings-message").textContent=e.message;}});
el("candidate-form").addEventListener("submit",async e=>{e.preventDefault();const form=e.currentTarget,fields=Object.fromEntries(new FormData(form));try{
  await request("/api/projects/"+encodeURIComponent(el("candidate-project").value)+"/candidates","POST",{...fields,plot:fields.name});await loadProjects();form.reset();el("settings-message").textContent="Candidate saved.";
}catch(err){el("settings-message").textContent=err.message;}});
loadProjects().catch(e=>{el("projects").textContent=e.message;});
request("/health").then(h=>{el("maxc").value=h.runtime.max_containers;}).catch(e=>{el("settings-message").textContent=e.message;});
setInterval(()=>{if(state.status==="running")el("elapsed").textContent=elapsed();},1000);
poll();
