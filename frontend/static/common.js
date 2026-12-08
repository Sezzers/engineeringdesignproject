
async function api(url, options = {}) {
  const opts = { ...options };
  if (opts.json !== undefined) {
    opts.method = opts.method || "POST";
    opts.headers = { "Content-Type": "application/json" };
    opts.body = JSON.stringify(opts.json);
    delete opts.json;
  }
  const response = await fetch(url, opts);
  if (response.status === 401) { window.location.href = "/login"; throw new Error("Not signed in"); }
  let data = null;
  try { data = await response.json(); } catch (e) { }
  if (!response.ok) throw new Error((data && data.error) || "Something went wrong.");
  return data;
}

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  Object.assign(node, props);
  for (const c of children) node.append(c);
  return node;
}

function showMessage(box, text, kind) {
  box.textContent = text;
  box.className = "msg " + (kind || "");
}

function localToday(offsetDays = 0) {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
}

function limitDateInput(input, min, max) {
  input.min = min;
  if (max) input.max = max;
  input.addEventListener("change", () => {
    if (input.value && input.value < input.min) input.value = input.min;
    if (input.max && input.value > input.max) input.value = input.max;
  });
}

function statusBadge(status) {
  const labels = { pending: "Pending", approved: "Approved", rejected: "Rejected" };
  return el("span", { className: "badge " + status, textContent: labels[status] || status });
}

function formatSize(bytes) {
  return bytes < 1024 * 1024 ? Math.round(bytes / 1024) + " KB" : (bytes / 1048576).toFixed(1) + " MB";
}

function renderTable(container, caption, headers, rows) {
  container.replaceChildren();
  const captionId = "cap-" + Math.random().toString(36).slice(2, 8);
  const table = el("table", {});
  table.append(el("caption", { id: captionId, className: "visually-hidden", textContent: caption }));
  table.append(el("thead", {}, el("tr", {}, ...headers.map(h => el("th", { scope: "col", textContent: h })))));
  const body = el("tbody", {});
  for (const row of rows) {
    const tr = el("tr", {});
    row.forEach((cell, i) => {
      const node = i === 0 ? el("th", { scope: "row" }) : el("td", {});
      if (i > 0) node.dataset.label = headers[i];
      node.append(cell);
      tr.append(node);
    });
    body.append(tr);
  }
  table.append(body);
  const wrapper = el("div", { className: "table-wrapper", tabIndex: 0 }, table);
  wrapper.setAttribute("role", "region");
  wrapper.setAttribute("aria-labelledby", captionId);
  container.append(wrapper);
}

async function renderFiles(container, appointmentId) {
  container.replaceChildren();
  const list = await api("/api/appointments/" + appointmentId + "/files");
  const msg = el("div", { className: "msg", role: "status" });

  for (const f of list) {
    container.append(el("div", { className: "file-item" },
      el("a", { href: "/api/files/" + f.id + "/download", textContent: f.original_name }),
      el("span", { className: "meta", textContent: formatSize(f.size_bytes) + " \u00B7 " + f.uploader_name + " \u00B7 " + f.uploaded_at })));
  }
  if (list.length === 0) container.append(el("div", { className: "muted", textContent: "No files yet." }));

  const inputId = "file-" + appointmentId;
  const label = el("label", { className: "visually-hidden", htmlFor: inputId, textContent: "Choose a PDF file to upload" });
  const input = el("input", { type: "file", id: inputId, accept: "application/pdf,.pdf" });
  const button = el("button", { textContent: "Upload PDF", type: "button", className: "small" });
  button.onclick = async () => {
    if (!input.files.length) { showMessage(msg, "Please choose a PDF file.", "error"); return; }
    const body = new FormData();
    body.append("file", input.files[0]);
    button.disabled = true;
    try {
      await api("/api/appointments/" + appointmentId + "/files", { method: "POST", body });
      await renderFiles(container, appointmentId);
    } catch (err) {
      showMessage(msg, err.message, "error");
    } finally {
      button.disabled = false;
    }
  };
  container.append(el("div", { className: "row" }, label, input, button), msg);
}

function setupTopbar(me) {
  const name = document.getElementById("user-name");
  if (name) name.textContent = me.full_name;
}

async function setupLogout() {
  document.getElementById("logout").onclick = async () => {
    await fetch("/api/auth/logout", { method: "POST" });
    window.location.href = "/login";
  };
}
