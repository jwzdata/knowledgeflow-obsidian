const assert = require("assert");
const Module = require("module");
const path = require("path");
const notices = [];
const cliCalls = [];
const modals = [];
class Element {
  constructor(tag = "div", options = {}) {
    this.tag = tag;
    this.label = options.text;
    this.children = [];
    this.events = {};
  }
  createEl(tag, options) {
    const node = new Element(tag, options);
    this.children.push(node);
    return node;
  }
  createDiv(opts) { return this.createEl("div", opts); }
  createSpan(opts) { return this.createEl("span", opts); }
  addClass() {}
  empty() { this.children = []; }
  addEventListener(type, callback) { this.events[type] = callback; }
  find(label) {
    if (this.label === label) return this;
    for (const child of this.children) {
      const found = child.find(label);
      if (found) return found;
    }
  }
  button(label) {
    if (this.tag === "button" && this.find(label)) return this;
    for (const child of this.children) {
      const found = child.button(label);
      if (found) return found;
    }
  }
}

class PluginStub {
  constructor(app) {
    this.app = app;
    this.commands = [];
    this.views = [];
  }
  registerView(type, factory) { this.views.push({ type, factory }); }
  addRibbonIcon() {}
  addCommand(cmd) { this.commands.push(cmd); }
}

class ModalStub {
  constructor(app) { this.app = app; this.contentEl = new Element(); }
  open() { modals.push(this); return this.onOpen(); }
  close() { this.onClose(); }
}

class ItemViewStub {
  constructor(leaf) { this.leaf = leaf; this.app = leaf.app; this.contentEl = new Element(); }
}

const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "obsidian") {
    return {
      ItemView: ItemViewStub,
      Modal: ModalStub,
      Notice: function (message) { notices.push(message); },
      Plugin: PluginStub,
      setIcon: function () {},
    };
  }
  if (request === "child_process") {
    return {
      execFile(executable, args, options, callback) {
        cliCalls.push({ executable, args, options });
        if (args.includes("review")) {
          const row = { title: "公开测试条目", path: "Research/note.md", source: "Source", status: "published", score: 85 };
          callback(null, JSON.stringify({ count: 1, offset: 0, results: [row] }), "");
          return;
        }
        const offline = args.includes("--offline");
        const source_errors = offline ? 0 : 1;
        const report = {
          sync: { source_errors, new_candidates: 1 },
          promote: { promoted: 1 },
          health: { healthy: true },
        };
        callback(offline ? null : { code: 2 }, JSON.stringify(report), "");
      },
    };
  }
  return originalLoad.call(this, request, parent, isMain);
};

async function main() {
  const pluginPath = path.resolve(__dirname, "../.obsidian/plugins/knowledgeflow-review/main.js");
  const KnowledgeFlowPlugin = require(pluginPath);
  const opened = [];
  const app = {
    vault: { adapter: { getBasePath: () => path.resolve(__dirname, "..") } },
    workspace: {
      getLeavesOfType: () => [],
      getRightLeaf: () => ({ setViewState: async () => {} }),
      revealLeaf: () => {},
      openLinkText: async (target) => { opened.push(target); },
    },
  };
  const plugin = new KnowledgeFlowPlugin(app);
  await plugin.onload();

  const ids = plugin.commands.map((c) => c.id);
  for (const required of ["open-dashboard", "open-hot-cache", "open-knowledge-base", "quick-search", "challenge-proposal", "run-pipeline"]) {
    assert(ids.includes(required), `Missing required command: ${required}`);
  }
  plugin.commands.find((c) => c.id === "open-hot-cache").callback();
  plugin.commands.find((c) => c.id === "open-knowledge-base").callback();
  assert(opened.includes("00-导航/01-智能体热启动上下文"), "Hot cache command should open hot cache note");
  assert(opened.includes("00-导航/知识台账.base"), "Base ledger command should open .base file");
  const view = plugin.views[0].factory({ app });
  const online = { ran_at: "2026-01-01", results: [{ status: "error", source_id: "test", title: "Test Source", error: "timeout" }] };
  const legacy = { candidates: 1, source_errors: 1, source_check: { state: "error", checked_at: online.ran_at } };
  app.vault.adapter.read = async file => JSON.stringify(file.endsWith("/status.json") ? legacy : online);
  await view.render();
  assert(view.contentEl.find("timeout"));
  legacy.source_check.duration_ms = 12340;
  legacy.source_check.slowest_fetches = [{ title: "Test Source", fetch_ms: 2010 }];
  await view.render();
  assert(view.contentEl.find("最近联网采集用时 12.3 秒"));
  assert(view.contentEl.find("Test Source · 列表读取 2.0 秒"));
  for (const [button, args] of [["今日入库", ["--view", "today"]], ["高分待抽检", ["--view", "priority"]], ["查看历史条目", ["--source", "test"]]]) {
    await view.contentEl.button(button).events.click();
    const call = cliCalls.at(-1);
    assert(call.args.includes("review"));
    assert.equal(call.args[call.args.indexOf(args[0]) + 1], args[1]);
    const link = modals.at(-1).contentEl.find("公开测试条目");
    link.events.click({ preventDefault() {} });
    assert.equal(opened.at(-1), "Research/note.md");
  }
  app.vault.adapter.read = async () => "{";
  await view.render();
  assert(view.contentEl.find("状态暂不可读，显示上次结果。"));
  assert(view.contentEl.find("timeout"));
  cliCalls.length = 0;
  view.render = async () => {};
  await view.runPipeline(true);
  assert(cliCalls[0].args.includes("--offline"));
  assert.equal(cliCalls[0].options.env.KNOWLEDGEFLOW_TRIGGER, "obsidian-manual");
  assert(notices.at(-1).includes("入库 1 篇"));
  await view.runPipeline();
  assert(!cliCalls[1].args.includes("--offline"));
  assert.equal(cliCalls[1].options.env.KNOWLEDGEFLOW_TRIGGER, "obsidian-manual");
  assert(notices.at(-1).includes("1 个来源异常"));
  assert.equal(view.busy, false);
  if (process.platform === "darwin") {
    assert(cliCalls[0].options.env.PATH.split(":").includes("/opt/homebrew/bin"));
  }
  console.log("knowledgeflow plugin smoke test: OK");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
