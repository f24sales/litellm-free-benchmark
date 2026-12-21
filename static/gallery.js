"use strict";
(() => {
  const byId = id => document.getElementById("gallery-" + id);
  const dialog = document.getElementById("gallery");
  const section = document.getElementById("renderings");
  const cards = byId("cards"), slides = byId("slides"), thumbs = byId("thumbs");
  const render = byId("render"), status = byId("freshness");
  const key = item => item.name + "/" + item.cand;
  const path = item => "/api/renderings/" + key(item);
  const imageURL = (item, view) => path(item) + "/" + view.id + "?revision=" + item.revision;
  const date = item => new Date(item.finished).toLocaleString("en-GB",
    {day:"numeric",month:"short",year:"numeric",hour:"2-digit",minute:"2-digit",timeZoneName:"short"});
  let entries = new Map(), current, index = 0, timer, requestId = 0, session = 0;

  async function json(url, method = "GET") {
    const response = await fetch(url, {method, cache:"no-store", signal:AbortSignal.timeout(20000)});
    if (response.status === 401) throw Error("Session expired. Reload to sign in.");
    const body = await response.json();
    if (!response.ok) throw Error(body.detail || "Gallery unavailable.");
    return body;
  }
  function node(tag, value) {
    const element = document.createElement(tag);
    if (value !== undefined) element.textContent = value;
    return element;
  }
  function trigger(item, card) {
    const button = node("button");
    button.type = "button";
    button.className = card ? "gallery-card" : "secondary gallery-open";
    button.setAttribute("aria-label", "See rendering for " + item.cand + " in " + item.name);
    button.setAttribute("aria-haspopup", "dialog");
    if (card) {
      const cover = node("img"), text = node("span");
      cover.loading = "lazy"; cover.alt = ""; cover.src = imageURL(item, item.views[0]);
      const metadata = [item.stage?.replace(/^stage(\d+)\.txt$/, "Stage $1"),item.model].filter(Boolean);
      text.append(node("strong", item.cand), node("small", metadata.join(" · ") || item.name),
        node("small", (item.kind === "export" ? "Export" : "Preview") + " · " + date(item)),
        node("b", item.views.length === 1 ? item.views[0].label + "  ↗" : item.views.length + " views  ↗"));
      button.append(cover, text);
    } else button.textContent = item.views.length ? "See rendering" : "Renderings";
    button.onclick = () => open(entries.get(key(item)));
    return button;
  }
  async function refresh() {
    const id = ++requestId;
    const items = await json("/api/renderings");
    if (id !== requestId) return;
    entries = new Map(items.map(item => [key(item),item]));
    const sets = items.filter(item => item.views.length)
      .sort((a,b) => Date.parse(b.finished) - Date.parse(a.finished));
    section.hidden = !sets.length;
    const projects = new Set(sets.map(item => item.name));
    byId("project").textContent = projects.size === 1 ? sets[0].name : "";
    const revision = JSON.stringify(sets.map(item => [key(item),item.revision]));
    if (cards.dataset.revision !== revision) {
      cards.replaceChildren(...sets.map(item => trigger(item, true)));
      cards.dataset.revision = revision;
    }
    for (const row of document.querySelectorAll("[data-gallery-candidate]")) {
      const item = entries.get(row.dataset.galleryProject + "/" + row.dataset.galleryCandidate);
      const old = row.querySelector(".gallery-open");
      if (!item) old?.remove();
      else if (!old) row.prepend(trigger(item, false));
      else old.textContent = item.views.length ? "See rendering" : "Renderings";
    }
  }
  function show(next) {
    const views = current.views;
    if (!views.length) return;
    index = (next + views.length) % views.length;
    for (let i=0; i<views.length; i++) {
      slides.children[i].hidden = i !== index;
      thumbs.children[i].setAttribute("aria-pressed", String(i === index));
    }
    byId("caption").textContent = views[index].label + " · " + (index+1) + " / " + views.length;
    byId("original").href = imageURL(current, views[index]);
    thumbs.children[index].scrollIntoView({block:"nearest",inline:"nearest"});
  }
  function populate(item, start = 0) {
    current = item;
    byId("context").textContent = item.name;
    byId("name").textContent = item.cand;
    byId("time").textContent = item.finished ? (item.kind === "export" ? "Export" : "Preview") + " · " + date(item) : "";
    byId("caption").textContent = item.views.length ? "" : "No rendering yet";
    for (const id of ["prev","next","thumbs"]) byId(id).hidden = item.views.length < 2;
    byId("original").hidden = byId("frame").hidden = !item.views.length;
    slides.replaceChildren(); thumbs.replaceChildren();
    item.views.forEach((view, i) => {
      const image = node("img"), thumb = node("button"), mini = node("img");
      image.alt = item.cand + " · " + view.label;
      image.draggable = false;
      image.src = mini.src = imageURL(item, view);
      image.onerror = () => { if (image.isConnected) image.alt = "Image unavailable. Reopen the gallery."; };
      mini.alt = ""; thumb.type = "button";
      thumb.append(mini, node("span", view.label));
      thumb.onclick = () => show(i);
      slides.append(image); thumbs.append(thumb);
    });
    show(start);
  }
  async function check(method = "GET") {
    clearTimeout(timer);
    const token = ++session;
    const item = current;
    if (!item?.can_refresh) return;
    if (method === "POST") { byId("close").focus(); render.hidden = true; status.textContent = "Checking saved files…"; }
    try {
      const info = await json(path(item),method);
      if (token !== session) return;
      if (info.revision && info.revision !== item.revision) {
        await refresh();
        if (token !== session) return;
        const latest = entries.get(key(item));
        if (latest) populate(latest, index);
      }
      const busy = info.status === "rendering";
      render.hidden = info.status !== "newer";
      status.classList.toggle("current",info.status === "current");
      status.classList.toggle("busy",busy);
      status.textContent = busy ? "Rendering…" : info.status === "current" ?
        (method === "POST" ? info.message || "Already newest render" : "Newest") :
        info.status === "no_snapshot" ? (info.message || "No saved scene found") :
        info.error || (current.finished ? "From " + date(current) : "Saved scene available");
      byId("time").hidden = info.status === "newer" && !info.error;
    } catch (error) {
      if (token !== session) return;
      status.className = "";
      status.textContent = error.message;
    }
    if (dialog.open) timer = setTimeout(check, status.classList.contains("busy") ? 4000 : 15000);
  }
  function open(item) {
    if (!item) return;
    status.className = ""; status.textContent = item.can_refresh ? "Checking saved files…" : "";
    render.hidden = true; byId("time").hidden = false;
    dialog.showModal();
    populate(item);
    check();
  }
  byId("close").onclick = () => dialog.close();
  byId("prev").onclick = () => show(index-1);
  byId("next").onclick = () => show(index+1);
  render.onclick = () => check("POST");
  dialog.onclose = () => { ++session; clearTimeout(timer); current = null; slides.replaceChildren(); thumbs.replaceChildren(); };
  dialog.onclick = event => {
    const box = dialog.getBoundingClientRect();
    if (event.target === dialog && (event.clientX < box.left || event.clientX > box.right ||
        event.clientY < box.top || event.clientY > box.bottom)) dialog.close();
  };
  dialog.onkeydown = event => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    show(index + (event.key === "ArrowRight" ? 1 : -1));
  };
  let touch;
  slides.addEventListener("touchstart", event => {
    touch = event.touches.length === 1 ? event.touches[0] : null;
  }, {passive:true});
  slides.addEventListener("touchend", event => {
    if (!touch) return;
    const dx = event.changedTouches[0].clientX - touch.clientX;
    const dy = event.changedTouches[0].clientY - touch.clientY;
    touch = null;
    if (Math.abs(dx) > Math.max(42,Math.abs(dy)*1.5)) show(index + (dx < 0 ? 1 : -1));
  }, {passive:true});
  slides.addEventListener("touchcancel", () => {touch = null;});
  // Direct renders can finish before the loop or an agent changes state.
  setInterval(() => {
    if (!document.hidden && !dialog.open) document.dispatchEvent(new Event("gallery:refresh"));
  }, 30000);
  document.addEventListener("gallery:refresh", () => refresh().catch(error => {
    section.hidden = false;
    byId("project").textContent = error.message;
  }));
})();
