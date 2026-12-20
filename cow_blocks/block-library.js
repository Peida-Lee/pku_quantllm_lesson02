/* Searchable palette and declarative "My Blocks" editor. */
"use strict";
(() => {
  const byId = id => document.getElementById(id);
  const storageKey = "xiaoniu.block-library.v1";
  const classes = {
    data: "t-portfolio", time: "t-horizon", cost: "t-fees",
    liquidity: "t-scenario-thin", restrictions: "t-scenario-blocked",
    stress: "t-scenario-cost", capacity: "t-participation", custom: "t-custom"
  };
  const catalog = new Map();
  let saved = new Map();
  let categories = {starter: "入门流程", custom: "我的积木"};
  let limits = {definitions: 40, workspace: 96, steps: 16};
  let refresh, workspaceBlocks, starterCount, ready, availability = false;
  let originalId = null, draftSteps = [], busy = false, libraryRevision = 0;

  const example = {
    id: "slow-exit", title: "小牛的低冲击退出", description: "设定参与率，再加入成交量减半的情景",
    inputs: [{id: "pace", label: "每日参与率", default: 5}],
    steps: [
      {block: "set_participation", values: {pct: {input: "pace"}}},
      {block: "volume_50", values: {}}
    ]
  };

  function pack(blocks) {
    return {format: "cow-block-pack", version: 1, blocks};
  }

  async function request(path, body) {
    const res = await fetch(path, body === undefined ? {} : {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
    });
    const json = await res.json();
    if (!res.ok) throw new Error(json.error || "积木服务暂时不可用");
    return json;
  }

  async function normalize(document) {
    return (await request("/api/block-pack", document)).blocks;
  }

  function status(message, error = false) {
    const output = byId("libraryStatus");
    output.textContent = message;
    output.classList.toggle("library-error", error);
  }

  function canonical(value) {
    if (Array.isArray(value)) return value.map(canonical);
    if (value === null || typeof value !== "object") return value;
    return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical(value[key])]));
  }

  function persist(next) {
    if (next.size > limits.definitions) throw new Error(`库中最多保存 ${limits.definitions} 个自定义积木`);
    localStorage.setItem(storageKey, JSON.stringify(pack([...next.values()].map(row => row.definition))));
    saved = next;
    libraryRevision++;
    redraw();
  }

  async function merge(document) {
    const rows = await normalize(document);
    const next = new Map(saved);
    let count = 0;
    for (const row of rows) {
      const definition = row.definition;
      const previous = next.get(definition.id);
      if (previous) {
        if (JSON.stringify(canonical(previous.definition)) !== JSON.stringify(canonical(definition))) {
          throw new Error(`“${definition.title}”的标识 ${definition.id} 与库中积木冲突，请修改文件中的 id 后重试`);
        }
      } else {
        count++;
        next.set(definition.id, row);
      }
    }
    if (count) persist(next);
    byId("libraryCategory").value = "custom";
    byId("librarySearch").value = "";
    redraw();
    status(count ? `已导入 ${count} 个积木` : "该积木已在库中");
  }

  function option(value, label) {
    const item = document.createElement("option");
    item.value = value;
    item.textContent = label;
    return item;
  }

  function redraw() {
    const select = byId("libraryCategory");
    const previous = select.value || "starter";
    const counts = Object.fromEntries(Object.keys(categories).map(key => [key, 0]));
    counts.starter = starterCount;
    counts.custom = saved.size;
    for (const row of catalog.values()) counts[row.category]++;
    select.replaceChildren(option("all", `全部分类（${starterCount + catalog.size + saved.size}）`),
      ...Object.entries(categories).map(([key, label]) => option(key, `${label}（${counts[key]}）`)));
    select.value = previous;
    byId("libraryExport").disabled = !saved.size;
    refresh();
  }

  function init(options) {
    ({refresh, workspaceBlocks, starterCount} = options);
    byId("libraryCategory").addEventListener("change", refresh);
    byId("librarySearch").addEventListener("input", () => {
      const select = byId("libraryCategory");
      if (byId("librarySearch").value.trim() && select.value === "starter") select.value = "all";
      refresh();
    });
    byId("libraryNew").addEventListener("click", () => openEditor());
    byId("libraryImport").addEventListener("click", () => byId("fileBlockPack").click());
    byId("fileBlockPack").addEventListener("change", async event => {
      const file = event.target.files[0];
      event.target.value = "";
      if (!file) return;
      try {
        if (file.size > 1024 * 1024) throw new Error("积木包须小于 1 MB");
        await merge(JSON.parse((await file.text()).replace(/^\uFEFF/, "")));
      } catch (error) {
        status(`导入失败。 ${error.message}`, true);
      }
    });
    byId("libraryExample").addEventListener("click", () =>
      merge(pack([example])).catch(error => status(error.message, true)));
    byId("libraryExport").addEventListener("click", () =>
      options.download("xiaoniu-block-pack.json", JSON.stringify(pack([...saved.values()].map(row => row.definition)), null, 2),
        "application/json;charset=utf-8"));
    byId("editorSearch").addEventListener("input", populateEditorCatalog);
    byId("editorAdd").addEventListener("click", () => {
      const key = byId("editorCatalog").value;
      if (!key || draftSteps.length >= limits.steps) return;
      draftSteps.push(newStep(key));
      renderSteps();
      const last = byId("editorSteps").lastElementChild;
      (last.querySelector("input,select") || last.querySelector("button")).focus();
    });
    byId("editorFromWorkspace").addEventListener("click", () => {
      const rows = workspaceBlocks().filter(row => row.type === "catalog" && catalog.has(row.key));
      if (rows.length + draftSteps.length > limits.steps) {
        byId("editorError").textContent = `每块最多 ${limits.steps} 个动作，请先减少动作数。`;
        return;
      }
      draftSteps.push(...rows.map(row => newStep(row.key, row.values)));
      renderSteps();
    });
    byId("editorCancel").addEventListener("click", () => byId("blockEditor").close());
    byId("blockEditor").addEventListener("cancel", event => { if (busy) event.preventDefault(); });
    byId("editorForm").addEventListener("submit", saveEditor);
    redraw();
    ready = (async () => {
      try {
        const data = await request("/api/catalog");
        categories = data.categories;
        limits = data.limits;
        for (const row of data.blocks) catalog.set(row.key, row);
        availability = true;
        byId("libraryNew").disabled = false;
        byId("libraryImport").disabled = false;
        byId("libraryExample").disabled = false;
        const snapshot = localStorage.getItem(storageKey);
        const revision = libraryRevision;
        if (snapshot) {
          const document = JSON.parse(snapshot);
          const rows = document.blocks?.length === 0 ? [] : await normalize(document);
          if (revision === libraryRevision) saved = new Map(rows.map(row => [row.definition.id, row]));
        }
      } catch (error) {
        status(availability ? `未能读取已保存的积木。 ${error.message}` : "扩展积木库加载失败，请检查本地服务后刷新页面。", true);
      }
      redraw();
    })();
  }

  function palette(starters) {
    const category = byId("libraryCategory").value;
    const terms = byId("librarySearch").value.toLocaleLowerCase().trim().split(/\s+/).filter(Boolean);
    const entries = [
      ...starters.map(row => ({...row, category: "starter"})),
      ...[...catalog.values()].map(row => ({
        key: `catalog:${row.key}`, category: row.category, group: categories[row.category],
        type: "catalog", cls: classes[row.category], title: row.title, desc: row.description, row
      })),
      ...[...saved.values()].map(row => ({
        key: `custom:${row.definition.id}`, category: "custom", group: categories.custom,
        type: "custom", cls: classes.custom, title: row.definition.title, desc: row.definition.description,
        row
      }))
    ];
    // The catalog is registered in execution order. Group the palette in display order.
    const ordered = Object.keys(categories).flatMap(key => entries.filter(entry => entry.category === key));
    return ordered.filter(entry => (category === "all" || category === entry.category) &&
      terms.every(term => `${entry.title} ${entry.desc} ${entry.group} ${entry.key}`.toLocaleLowerCase().includes(term)));
  }

  function lookup(key) {
    const [type, id] = key.split(":");
    if (type === "catalog") return catalog.get(id);
    if (type === "custom") return saved.get(id);
    return undefined;
  }

  function fromRow(type, row, values = {}) {
    const fields = Object.fromEntries(Object.entries(row.fields).map(([key, spec]) =>
      [key, Object.hasOwn(values, key) ? values[key] : spec.default]));
    return type === "catalog"
      ? {type, key: row.key, fields, specs: row.fields}
      : {type, definition: structuredClone(row.definition), fields, specs: row.fields};
  }

  function make(key) {
    const row = lookup(key);
    return row ? fromRow(key.split(":")[0], row) : null;
  }

  async function restore(rows) {
    const expanded = rows.filter(row => row?.type === "catalog" || row?.type === "custom");
    if (!expanded.length) return new Map();
    await ready;
    if (!availability) throw new Error("扩展积木库暂未就绪");
    await request("/api/validate-workspace", {blocks: rows});
    // Each workspace instance retains its own version, even when IDs match.
    const definitions = new Map();
    for (const row of expanded) {
      if (row.type === "custom") {
        const key = JSON.stringify(canonical(row.definition));
        if (!definitions.has(key)) definitions.set(key, row.definition);
      }
    }
    const normalized = new Map();
    const entries = [...definitions];
    for (let offset = 0; offset < entries.length; offset += limits.definitions) {
      const batch = entries.slice(offset, offset + limits.definitions);
      // Temporary distinct IDs let different snapshots share a validation request.
      const validated = await normalize(pack(batch.map(([, definition], i) => ({...definition, id: `snapshot-${i}`}))));
      validated.forEach((row, i) => {
        row.definition.id = batch[i][1].id;
        normalized.set(batch[i][0], row);
      });
    }
    return new Map(expanded.map(row => [
      row, fromRow(row.type, row.type === "catalog" ? catalog.get(row.key)
        : normalized.get(JSON.stringify(canonical(row.definition))), row.values)
    ]));
  }

  function meta(block) {
    const row = catalog.get(block.key);
    if (block.type === "catalog") return {
      title: row.title, cls: classes[row.category], tag: categories[row.category], note: row.description
    };
    return {title: block.definition.title, cls: classes.custom, tag: categories.custom, note: block.definition.description};
  }

  function scenarioCount(block) {
    if (block.type === "catalog") return Number(catalog.get(block.key)?.kind === "scenario");
    return block.definition.steps.filter(step => catalog.get(step.block)?.kind === "scenario").length;
  }

  function input(spec, value, changed) {
    const control = document.createElement(spec.kind === "choice" ? "select" : "input");
    if (spec.kind === "choice") {
      for (const [id, label] of Object.entries(spec.options)) control.append(option(id, label));
    } else if (spec.kind === "boolean") {
      control.type = "checkbox";
      control.checked = value === true;
    } else if (["integer", "number"].includes(spec.kind)) {
      control.type = "number";
      control.min = spec.min;
      control.max = spec.max;
      control.step = "any";
    } else {
      control.type = "text";
      control.maxLength = ["symbols", "days"].includes(spec.kind) ? 1000 : 80;
      if (spec.kind === "symbols") control.placeholder = "如 000001, 600000";
      if (spec.kind === "days") control.placeholder = "如 1, 3, 5";
    }
    if (spec.kind !== "boolean") control.value = value ?? "";
    control.required = Boolean(spec.required);
    control.addEventListener("input", () => {
      const raw = control.value;
      if (spec.kind === "boolean") changed(control.checked);
      else changed(raw);
    });
    return control;
  }

  function fieldError(spec, value) {
    if (spec.kind === "number" || spec.kind === "integer") {
      const n = Number(value);
      if (value === "" || value === null || !Number.isFinite(n)) return `${spec.label}须为数字`;
      if (n < spec.min || n > spec.max) return `${spec.label}须在 ${spec.min} 至 ${spec.max} 之间`;
      if (spec.kind === "integer" && !Number.isInteger(n)) return `${spec.label}须为整数`;
    }
    if (spec.required && typeof value === "string" && !value.trim()) return `${spec.label}不能为空`;
    return "";
  }

  function customActions(id) {
    const panel = document.createElement("div");
    panel.className = "library-actions custom-actions";
    const edit = button("编辑", () => openEditor(id));
    const remove = button("删除", () => {
      if (!confirm(`从我的积木中删除“${saved.get(id).definition.title}”？`)) return;
      try {
        const next = new Map(saved);
        next.delete(id);
        persist(next);
        status("已从库中删除积木");
      } catch (error) {
        status(error.message, true);
      }
    });
    edit.setAttribute("aria-label", `编辑${saved.get(id).definition.title}`);
    remove.setAttribute("aria-label", `从库中删除${saved.get(id).definition.title}`);
    panel.append(edit, remove);
    return panel;
  }

  function button(label, action) {
    const control = document.createElement("button");
    control.type = "button";
    control.className = "library-button";
    control.textContent = label;
    control.addEventListener("click", action);
    return control;
  }

  function newStep(code, values = {}) {
    const entry = catalog.get(code);
    return {block: code, fields: Object.fromEntries(Object.entries(entry.fields).map(([key, spec]) =>
      [key, {value: values[key] ?? spec.default, exposed: false, label: spec.label,
        binding: `p-${crypto.randomUUID()}`}]))};
  }

  function openEditor(id = null) {
    originalId = id;
    const definition = saved.get(id)?.definition;
    byId("editorHeading").textContent = definition ? "编辑积木" : "新建积木";
    byId("editorName").value = definition?.title || "";
    byId("editorDescription").value = definition?.description || "";
    byId("editorError").textContent = "";
    byId("editorSearch").value = "";
    draftSteps = definition ? definition.steps.map(step => {
      const draft = newStep(step.block, step.values);
      for (const [key, value] of Object.entries(step.values)) {
        if (value && typeof value === "object") {
          const param = definition.inputs.find(item => item.id === value.input);
          draft.fields[key] = {value: param.default, label: param.label, exposed: true, binding: param.id};
        }
      }
      return draft;
    }) : [];
    populateEditorCatalog();
    renderSteps();
    byId("blockEditor").showModal();
  }

  function populateEditorCatalog() {
    const select = byId("editorCatalog");
    const previous = select.value;
    const terms = byId("editorSearch").value.toLocaleLowerCase().trim().split(/\s+/).filter(Boolean);
    select.replaceChildren();
    for (const [key, label] of Object.entries(categories)) {
      const rows = [...catalog.values()].filter(row => row.category === key &&
        terms.every(term => `${row.title} ${label} ${row.key}`.toLocaleLowerCase().includes(term)));
      if (!rows.length) continue;
      const group = document.createElement("optgroup");
      group.label = label;
      group.append(...rows.map(row => option(row.key, row.title)));
      select.append(group);
    }
    if (!select.options.length) select.append(option("", "没有匹配的动作"));
    if ([...select.options].some(row => row.value === previous)) select.value = previous;
    byId("editorAdd").disabled = !select.value || draftSteps.length >= limits.steps;
  }

  function renderSteps() {
    const list = byId("editorSteps");
    list.replaceChildren();
    byId("editorAdd").disabled = !byId("editorCatalog").value || draftSteps.length >= limits.steps;
    byId("editorFromWorkspace").disabled = !workspaceBlocks().some(row => row.type === "catalog");
    draftSteps.forEach((step, index) => {
      const entry = catalog.get(step.block);
      const item = document.createElement("li");
      const head = document.createElement("div");
      head.className = "editor-step-head";
      const title = document.createElement("strong");
      title.textContent = entry.title;
      const move = delta => {
        draftSteps.splice(index, 1);
        draftSteps.splice(index + delta, 0, step);
        renderSteps();
      };
      const up = button("上移", () => move(-1));
      const down = button("下移", () => move(1));
      up.disabled = index === 0;
      down.disabled = index === draftSteps.length - 1;
      head.append(title, up, down, button("移除", () => { draftSteps.splice(index, 1); renderSteps(); }));
      item.append(head);
      for (const [key, spec] of Object.entries(entry.fields)) {
        const field = step.fields[key];
        const row = document.createElement("div");
        row.className = "editor-field";
        const label = document.createElement("label");
        const control = input(spec, field.value, value => {
          updateBinding(field, "value", value);
        });
        label.append(spec.unit ? `${spec.label}（${spec.unit}）` : spec.label, control);
        const expose = document.createElement("label");
        const toggle = document.createElement("input");
        toggle.type = "checkbox";
        toggle.checked = field.exposed;
        toggle.setAttribute("aria-label", `开放${spec.label}参数`);
        const alias = document.createElement("input");
        alias.maxLength = 32;
        alias.value = field.label;
        alias.setAttribute("aria-label", `${spec.label}在积木上的参数名称`);
        alias.hidden = !field.exposed;
        field.control = control;
        field.alias = alias;
        alias.addEventListener("input", () => updateBinding(field, "label", alias.value));
        toggle.addEventListener("change", () => {
          field.exposed = toggle.checked;
          alias.hidden = !field.exposed;
        });
        expose.append(toggle, "在积木上可调");
        row.append(label, expose, alias);
        item.append(row);
      }
      list.append(item);
    });
  }

  function updateBinding(field, property, value) {
    field[property] = value;
    if (!field.binding) return;
    for (const step of draftSteps) {
      for (const peer of Object.values(step.fields)) {
        if (peer === field || peer.binding !== field.binding) continue;
        peer[property] = value;
        if (property === "label") peer.alias.value = value;
        else if (peer.control.type === "checkbox") peer.control.checked = value;
        else peer.control.value = value;
      }
    }
  }

  async function saveEditor(event) {
    event.preventDefault();
    if (busy) return;
    const errorBox = byId("editorError");
    errorBox.textContent = "";
    if (!draftSteps.length) {
      errorBox.textContent = "请先添加至少一个动作。";
      return;
    }
    const inputs = new Map();
    const steps = draftSteps.map(step => ({
      block: step.block,
      values: Object.fromEntries(Object.entries(step.fields).map(([key, field]) => {
        if (!field.exposed) return [key, field.value];
        const id = field.binding;
        inputs.set(id, {id, label: field.label, default: field.value});
        return [key, {input: id}];
      }))
    }));
    const id = originalId || `user-${crypto.randomUUID()}`;
    const definition = {id, title: byId("editorName").value, description: byId("editorDescription").value,
      inputs: [...inputs.values()], steps};
    busy = true;
    byId("editorSave").disabled = true;
    byId("editorCancel").disabled = true;
    try {
      const [row] = await normalize(pack([definition]));
      const next = new Map(saved);
      next.set(id, row);
      persist(next);
      byId("libraryCategory").value = "custom";
      byId("librarySearch").value = "";
      redraw();
      byId("blockEditor").close();
      byId("libraryNew").focus();
      status(`已保存“${row.definition.title}”`);
    } catch (error) {
      errorBox.textContent = error.message;
    } finally {
      busy = false;
      byId("editorSave").disabled = false;
      byId("editorCancel").disabled = false;
    }
  }

  window.CowLibrary = {init, palette, make, meta, scenarioCount, input, fieldError, customActions, restore,
    workspaceLimit: () => limits.workspace};
})();
