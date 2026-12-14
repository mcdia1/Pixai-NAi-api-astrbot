const bridge = window.AstrBotPluginView ?? window.AstrBotPluginPage;
const $ = (selector) => document.querySelector(selector);
const settingsForm = $("#settings");
const searchForm = $("#search");
const saveButton = $("#save");
const modelInput = settingsForm.elements.namedItem("default_model");
const rows = {
  model: $("#models"),
  lora: $("#loras"),
  group: $("#groups"),
};
const rowFields = {
  model: [
    ["alias", "别名"], ["version_id", "模型版本 ID"],
  ],
  lora: [
    ["alias", "别名"], ["version_id", "LoRA 版本 ID"],
    ["weight", "权重"], ["trigger_words", "自定义触发词"],
  ],
  group: [
    ["alias", "组合名"], ["members", "LoRA 别名（逗号分隔）"],
  ],
};
const textFields = ["default_model", "default_aspect_ratio", "default_size", "cost_unit_name"];
const numberFields = ["width", "height", "batch_size", "poll_interval", "video_poll_interval",
  "task_timeout", "max_concurrent", "max_queue"];
const videoTextFields = ["model", "mode", "audio_language", "delivery"];

let revision = null;
let searchParams = null;
let searchRequest = 0;

function report(message, error = false) {
  const node = $("#status");
  node.textContent = message;
  node.hidden = !message;
  node.classList.toggle("error", error);
}

function toList(text) {
  return text.split(/[，,]/u).map((alias) => alias.trim()).filter(Boolean);
}

function button(label, handler) {
  const node = document.createElement("button");
  node.type = "button";
  node.textContent = label;
  node.addEventListener("click", handler);
  return node;
}

function valueOfRow(row, key) {
  return row.querySelector(`[data-field="${key}"]`).value.trim();
}

function addRow(kind, values = {}, focus = false) {
  const row = document.createElement("div");
  row.className = "row";
  for (const [key, label] of rowFields[kind]) {
    const wrapper = document.createElement("label");
    const input = document.createElement("input");
    wrapper.append(document.createTextNode(label));
    input.dataset.field = key;
    input.value = values[key] ?? (key === "weight" ? "0.8" : "");
    if (key === "weight") {
      input.type = "number";
      input.min = "0";
      input.max = "1";
      input.step = "any";
      input.required = true;
    } else if (key === "version_id") {
      input.inputMode = "numeric";
      input.pattern = "[0-9]{1,32}";
      input.required = true;
    } else if (key === "alias") {
      input.maxLength = 32;
      input.required = true;
    } else if (key === "trigger_words") {
      input.maxLength = 1024;
    }
    wrapper.append(input);
    row.append(wrapper);
  }
  const controls = document.createElement("div");
  controls.className = "row-actions";
  if (kind === "model") {
    controls.append(button("设为默认", () => {
      const version = row.querySelector('[data-field="version_id"]');
      if (version.reportValidity()) modelInput.value = version.value;
    }));
  }
  controls.append(button("删除", () => row.remove()));
  row.append(controls);
  rows[kind].append(row);
  if (focus) row.querySelector("input").focus();
  return row;
}

function readMap(container, valueKey, transform) {
  const entries = [...container.children].map((row) => [
    valueOfRow(row, "alias"),
    transform(valueOfRow(row, valueKey)),
  ]);
  if (new Set(entries.map(([key]) => key)).size !== entries.length) {
    throw new Error("模型预设或 LoRA 组合存在重复别名。");
  }
  return Object.fromEntries(entries);
}

function collectSettings() {
  const elements = settingsForm.elements;
  const data = Object.fromEntries(textFields.map((key) => [key, elements.namedItem(key).value.trim()]));
  for (const key of numberFields) data[key] = Number(elements.namedItem(key).value);
  data.show_cost = elements.namedItem("show_cost").checked;
  data.model_presets = readMap(rows.model, "version_id", (value) => value);
  data.lora_presets = [...rows.lora.children].map((row) => ({
    alias: valueOfRow(row, "alias"),
    version_id: valueOfRow(row, "version_id"),
    weight: Number(valueOfRow(row, "weight")),
    trigger_words: valueOfRow(row, "trigger_words"),
  }));
  data.default_loras = toList(elements.namedItem("default_loras").value);
  data.lora_groups = readMap(rows.group, "members", toList);
  data.video = Object.fromEntries(videoTextFields.map((key) => [key, elements.namedItem(`video.${key}`).value]));
  data.video.duration = Number(elements.namedItem("video.duration").value);
  data.video.generate_audio = elements.namedItem("video.generate_audio").checked;
  data.video.mixed_message = elements.namedItem("video.mixed_message").checked;
  return data;
}

function fillSelect(name, items) {
  settingsForm.elements.namedItem(name).replaceChildren(...items.map((item) => new Option(item, item)));
}

function render(data) {
  const settings = data.settings;
  fillSelect("default_aspect_ratio", data.options.ratios);
  fillSelect("default_size", data.options.sizes);
  const elements = settingsForm.elements;
  for (const key of [...textFields, ...numberFields]) {
    elements.namedItem(key).value = settings[key];
  }
  for (const key of [...videoTextFields, "duration"]) {
    elements.namedItem(`video.${key}`).value = settings.video[key];
  }
  for (const key of ["generate_audio", "mixed_message"]) {
    elements.namedItem(`video.${key}`).checked = settings.video[key] === true;
  }
  elements.namedItem("show_cost").checked = settings.show_cost === true;
  elements.namedItem("default_loras").value = settings.default_loras.join(", ");
  for (const container of Object.values(rows)) container.replaceChildren();
  for (const [alias, version_id] of Object.entries(settings.model_presets)) {
    addRow("model", { alias, version_id });
  }
  for (const item of settings.lora_presets) addRow("lora", item);
  for (const [alias, members] of Object.entries(settings.lora_groups)) {
    addRow("group", { alias, members: members.join(", ") });
  }
  const keyStatus = data.has_key ? "API Key 已配置" : "请在 AstrBot 插件配置中填写 API Key";
  const reserved = data.reserved ?? "不可用";
  $("#connection").textContent = `${keyStatus} · 处理中 ${data.active} · 本地等待 ${data.queued} · 远端名额 ${reserved}/10`;
  $("#workspace").hidden = false;
  $("#validation").textContent = "";
  revision = data.revision;
}

async function load() {
  const reload = $("#reload");
  reload.disabled = true;
  saveButton.disabled = true;
  try {
    if (!bridge || typeof bridge.ready !== "function" || typeof bridge.apiGet !== "function") {
      throw new Error("请从 AstrBot 的插件详情页打开此管理页面。");
    }
    await bridge.ready();
    // [待验证] 官方插件视图文档确认 apiPost(endpoint, body)。宿主缺少该方法时，
    // 继续使用 AstrBot 自带的插件配置表单保存。
    if (typeof bridge.apiPost !== "function") {
      throw new Error("当前 AstrBot 未提供插件页面写入 API，请使用插件配置表单。");
    }
    render(await bridge.apiGet("settings"));
    report("");
  } catch (error) {
    report(error.message, true);
    if (revision === null) $("#connection").textContent = "管理页连接失败";
  } finally {
    reload.disabled = false;
    saveButton.disabled = revision === null;
  }
}

settingsForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  saveButton.disabled = true;
  $("#reload").disabled = true;
  try {
    const settings = collectSettings();
    const result = await bridge.apiPost("settings", { settings, revision });
    revision = result.revision;
    report("配置已保存。");
  } catch (error) {
    report(error.message, true);
  } finally {
    saveButton.disabled = false;
    $("#reload").disabled = false;
  }
});

$("#validate").addEventListener("click", async (event) => {
  if (!settingsForm.reportValidity()) return;
  const control = event.currentTarget;
  const status = $("#validation");
  control.disabled = true;
  status.classList.remove("error");
  status.textContent = "正在查询 PixAI…";
  try {
    const result = await bridge.apiPost("validate", { settings: collectSettings() });
    const all = Object.entries(result.compatibility);
    const incompatible = all.filter(([, ok]) => ok === false).map(([alias]) => alias);
    const unknown = all.filter(([, ok]) => ok === null).map(([alias]) => alias);
    const messages = [`主模型 ${result.model_type || "底模未知"}`];
    if (incompatible.length) messages.push(`底模不匹配 ${incompatible.join("、")}`);
    if (unknown.length) messages.push(`待确认 ${unknown.join("、")}`);
    status.textContent = messages.join(" · ");
    status.classList.toggle("error", incompatible.length > 0);
  } catch (error) {
    status.textContent = error.message;
    status.classList.add("error");
  } finally {
    control.disabled = false;
  }
});

function renderResults(result, params) {
  const results = $("#results");
  results.replaceChildren();
  for (const item of result.items) {
    const row = document.createElement("article");
    row.className = "result";
    const heading = document.createElement("strong");
    const detail = document.createElement("p");
    const controls = document.createElement("div");
    controls.className = "actions";
    detail.className = "muted";
    heading.textContent = item.title;
    const baseWarning = item.compatible === false
      ? " · 最新版本与默认底模不匹配"
      : "";
    detail.textContent = [item.version_id, item.model_type].filter(Boolean).join(" · ") + baseWarning;
    if (params.kind === "MODEL") {
      controls.append(
        button("设为默认", () => { modelInput.value = item.version_id; }),
        button("加入预设", () => addRow("model", { version_id: item.version_id }, true)),
      );
    } else {
      const add = button("加入 LoRA", () => addRow("lora", { version_id: item.version_id }, true));
      add.disabled = item.compatible === false;
      controls.append(add);
    }
    row.append(heading, detail, controls);
    results.append(row);
  }
  $("#search-status").textContent = result.items.length ? (result.base_type || "") : "没有找到可加入的版本。";
  $("#pagination").hidden = !result.has_more && params.offset === 0;
  $("#prev").disabled = params.offset === 0;
  $("#next").disabled = !result.has_more || params.offset >= 1000;
}

async function runSearch(params) {
  const id = ++searchRequest;
  $("#search-status").classList.remove("error");
  $("#search-status").textContent = "搜索中…";
  try {
    const result = await bridge.apiGet("search", params);
    if (id !== searchRequest) return;
    searchParams = params;
    renderResults(result, params);
  } catch (error) {
    if (id !== searchRequest) return;
    $("#search-status").classList.add("error");
    $("#search-status").textContent = error.message;
    $("#results").replaceChildren();
    $("#pagination").hidden = true;
  }
}

searchForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const values = new FormData(searchForm);
  runSearch({
    kind: values.get("kind"),
    keyword: values.get("keyword").trim(),
    model: modelInput.value.trim(),
    offset: 0,
  });
});
$("#prev").addEventListener("click", () => runSearch({ ...searchParams, offset: Math.max(0, searchParams.offset - 10) }));
$("#next").addEventListener("click", () => runSearch({ ...searchParams, offset: searchParams.offset + 10 }));
for (const kind of Object.keys(rows)) {
  $(`#add-${kind}`).addEventListener("click", () => addRow(kind, {}, true));
}
$("#reload").addEventListener("click", load);
await load();
