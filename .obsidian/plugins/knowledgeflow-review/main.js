const { ItemView, Modal, Notice, Plugin, setIcon } = require("obsidian");
const { execFile } = require("child_process");
const path = require("path");

const VIEW_TYPE = "knowledgeflow-dashboard";

function runKbCli(vaultPath, command, args = []) {
  return new Promise((resolve, reject) => {
    const windows = process.platform === "win32";
    const executable = windows ? "powershell.exe" : "/bin/bash";
    const executableArgs = windows
      ? ["-NoProfile", "-NonInteractive", "-File", path.join(vaultPath, "kb.ps1"), command, ...args]
      : [path.join(vaultPath, "kb.sh"), command, ...args];
    const env = { ...process.env, PYTHONUTF8: "1", KNOWLEDGEFLOW_TRIGGER: "obsidian-manual" };
    if (process.platform === "darwin") {
      env.PATH = ["/opt/homebrew/bin", "/usr/local/bin", env.PATH || "/usr/bin:/bin"].join(":");
    }
    execFile(executable, executableArgs, {
      cwd: vaultPath,
      timeout: 180000,
      maxBuffer: 4 * 1024 * 1024,
      env,
    }, (error, stdout, stderr) => {
      const output = (stdout || "").trim();
      // The CLI returns a report even when a source failed or validation found errors.
      const hasRunReport = command === "run" && [1, 2].includes(error?.code) && output.startsWith("{");
      if (error && !hasRunReport) {
        reject(new Error((stderr || output || error.message).trim().split(/\r?\n/).at(-1).slice(0, 320)));
        return;
      }
      resolve(output);
    });
  });
}

class KnowledgeSearchModal extends Modal {
  constructor(plugin) {
    super(plugin.app);
    this.plugin = plugin;
  }

  onOpen() {
    const { contentEl } = this;
    contentEl.addClass("kf-modal");
    contentEl.createEl("h3", { text: "KnowledgeFlow 双语混合检索 (BM25 + 同义桥)" });
    const row = contentEl.createDiv({ cls: "kf-modal-row" });
    const input = row.createEl("input", {
      attr: { type: "text", placeholder: "输入中英文关键词或缩写，例如：碳关税 / CBAM / RAG / ADR" },
    });
    const btn = row.createEl("button", { text: "检索", cls: "mod-cta" });
    const resultEl = contentEl.createDiv({ cls: "kf-modal-results" });

    const execute = async () => {
      const q = (input.value || "").trim();
      if (!q || btn.disabled) return;
      btn.disabled = true;
      resultEl.empty();
      resultEl.createEl("p", { text: "正在跨库检索并校准可信等级…" });
      try {
        const raw = await runKbCli(this.plugin.vaultPath(), "search", ["--limit", "10", "--json", "--", q]);
        const payload = JSON.parse(raw);
        const results = Array.isArray(payload.results) ? payload.results : [];
        resultEl.empty();
        if (!results.length) {
          resultEl.createEl("p", { text: "未检索到匹配笔记。" });
          return;
        }
        const ul = resultEl.createEl("ul");
        for (const item of results) {
          const li = ul.createEl("li");
          const link = li.createEl("a", { text: item.title_zh || item.title || item.source, href: "#" });
          link.addEventListener("click", (evt) => {
            evt.preventDefault();
            this.close();
            this.app.workspace.openLinkText(item.source, "", false);
          });
          const badges = (item.quality_labels || []).join(" / ") || item.status;
          li.createSpan({ text: ` [${badges} · ${item.score}]` });
          const excerpt = item.summary_zh || item.summary || item.snippet;
          if (excerpt) li.createEl("div", { text: excerpt.slice(0, 140), cls: "kf-modal-snippet" });
        }
      } catch (err) {
        resultEl.empty();
        resultEl.createEl("p", { text: `检索失败：${err.message}` });
      } finally {
        btn.disabled = false;
      }
    };

    btn.addEventListener("click", execute);
    input.addEventListener("keydown", (evt) => { if (evt.key === "Enter") execute(); });
    setTimeout(() => input.focus(), 20);
  }

  onClose() { this.contentEl.empty(); }
}

class ProposalChallengeModal extends Modal {
  constructor(plugin) {
    super(plugin.app);
    this.plugin = plugin;
  }

  onOpen() {
    const { contentEl } = this;
    contentEl.addClass("kf-modal");
    contentEl.createEl("h3", { text: "方案红队对抗质询 (Knowledge Challenge)" });
    contentEl.createEl("p", { text: "输入方案设想、技术选型或合规假设，自动匹配历史 ADR、合规红线与待核验警示：" });
    const textarea = contentEl.createEl("textarea", {
      attr: { rows: "4", placeholder: "例如：准备将未复核草稿直接接入 RAG 检索并用于 CBAM 财务核算" },
    });
    textarea.style.width = "100%";
    textarea.style.marginBottom = "10px";
    const btn = contentEl.createEl("button", { text: "执行对抗质询", cls: "mod-cta" });
    const resultEl = contentEl.createDiv({ cls: "kf-modal-results" });

    btn.addEventListener("click", async () => {
      if (btn.disabled) return;
      const proposal = (textarea.value || "").trim();
      if (!proposal) {
        new Notice("请先输入方案描述");
        return;
      }
      btn.disabled = true;
      resultEl.empty();
      resultEl.createEl("p", { text: "正在扫描 ADR、合规边界与风险条目…" });
      try {
        const raw = await runKbCli(this.plugin.vaultPath(), "challenge", ["--json", "--", proposal]);
        const payload = JSON.parse(raw);
        const items = Array.isArray(payload.items) ? payload.items : [];
        resultEl.empty();
        if (!items.length) {
          resultEl.createEl("p", { text: "未检测到直接冲突的 ADR 或高风险警示。" });
          return;
        }
        const grouped = new Map();
        for (const item of items) {
          const bucket = item.bucket || "风险与约束提示";
          if (!grouped.has(bucket)) grouped.set(bucket, []);
          grouped.get(bucket).push(item);
        }
        for (const [bucket, groupItems] of grouped.entries()) {
          resultEl.createEl("h4", { text: `${bucket} (${groupItems.length})` });
          const ul = resultEl.createEl("ul");
          for (const item of groupItems) {
            const li = ul.createEl("li");
            const link = li.createEl("a", { text: item.title || item.source, href: "#" });
            link.addEventListener("click", (evt) => {
              evt.preventDefault();
              this.close();
              this.app.workspace.openLinkText(item.source, "", false);
            });
            const hits = Array.isArray(item.matched_terms) && item.matched_terms.length
              ? ` [命中: ${item.matched_terms.slice(0, 4).join(", ")}]`
              : "";
            li.createSpan({ text: `${hits}${item.summary ? ` — ${item.summary.slice(0, 110)}` : ""}` });
          }
        }
      } catch (err) {
        resultEl.empty();
        resultEl.createEl("p", { text: `对抗质询失败：${err.message}` });
      } finally {
        btn.disabled = false;
      }
    });
  }

  onClose() { this.contentEl.empty(); }
}

class CandidateModal extends Modal {
  constructor(plugin, view, title, source = "") {
    super(plugin.app);
    this.plugin = plugin;
    this.filter = view;
    this.heading = title;
    this.source = source;
  }

  async onOpen() {
    this.contentEl.createEl("h3", { text: this.heading });
    this.results = this.contentEl.createDiv({ cls: "kf-modal-results" });
    await this.showPage(0);
  }

  async showPage(offset) {
    this.results.empty();
    this.results.createEl("p", { text: "正在读取候选记录…" });
    try {
      const args = ["--view", this.filter, "--offset", String(offset)];
      if (this.source) args.push("--source", this.source);
      const page = JSON.parse(await runKbCli(this.plugin.vaultPath(), "review", args));
      this.results.empty();
      if (!page.count) {
        this.results.createEl("p", { text: "当前筛选下没有候选记录。" });
        return;
      }
      const end = offset + page.results.length;
      this.results.createEl("p", { text: `第 ${offset + 1}–${end} 条，共 ${page.count} 条` });
      const list = this.results.createEl("ol", { attr: { start: String(offset + 1) } });
      for (const row of page.results) {
        const li = list.createEl("li");
        if (row.path) {
          const link = li.createEl("a", { text: row.title, href: "#" });
          link.addEventListener("click", event => {
            event.preventDefault();
            this.close();
            this.app.workspace.openLinkText(row.path, "", false);
          });
        } else if (/^https?:\/\//i.test(row.url)) {
          li.createEl("a", { text: row.title, href: row.url, attr: { target: "_blank", rel: "noopener noreferrer" } });
        } else {
          li.createSpan({ text: row.title });
        }
        const state = { published: "已入库", rejected: "已过滤", pending: "待处理", requeued: "待重试" };
        li.createEl("div", { text: `${row.source} · ${state[row.status] || row.status} · ${row.score} 分`, cls: "kf-modal-snippet" });
      }
      if (offset) this.results.createEl("button", { text: "上一页" }).addEventListener("click", () => this.showPage(Math.max(0, offset - 20)));
      if (end < page.count) this.results.createEl("button", { text: "下一页" }).addEventListener("click", () => this.showPage(end));
    } catch (error) {
      this.results.empty();
      this.results.createEl("p", { text: `候选记录读取失败：${error.message}` });
    }
  }

  onClose() { this.contentEl.empty(); }
}

class KnowledgeFlowView extends ItemView {
  constructor(leaf, plugin) {
    super(leaf);
    this.plugin = plugin;
    this.busy = false;
  }

  getViewType() { return VIEW_TYPE; }
  getDisplayText() { return "KnowledgeFlow"; }
  getIcon() { return "rss"; }

  async onOpen() { await this.render(); }

  async readStatus() {
    try {
      const raw = await this.app.vault.adapter.read(".knowledgeflow/data/status.json");
      const status = JSON.parse(raw);
      if (!status || !Number.isInteger(status.candidates)) throw new Error("invalid status");
      if (status.source_errors && status.source_check && !Array.isArray(status.source_check.errors)) {
        // Older dashboard snapshots only included counts.
        for (const file of ["sync_online_latest.json", "sync_latest.json"]) {
          try {
            const report = JSON.parse(await this.app.vault.adapter.read(`.knowledgeflow/data/${file}`));
            if (!report.offline && report.ran_at === status.source_check.checked_at && Array.isArray(report.results)) {
              status.source_check.errors = report.results.filter(row => row.status === "error");
              break;
            }
          } catch (_) { /* The previous format may have no separate online report. */ }
        }
      }
      this.lastStatus = status;
      return status;
    } catch (_) {
      return { ...this.lastStatus, unavailable: true };
    }
  }

  button(parent, label, icon, action, primary = false) {
    const button = parent.createEl("button", { cls: primary ? "kf-button kf-primary" : "kf-button" });
    setIcon(button.createSpan({ cls: "kf-button-icon" }), icon);
    button.createSpan({ text: label });
    button.disabled = this.busy;
    button.addEventListener("click", action);
    return button;
  }

  async render() {
    const status = await this.readStatus();
    const root = this.contentEl;
    root.empty();
    root.addClass("knowledgeflow-view");
    const hero = root.createDiv({ cls: "kf-hero" });
    hero.createEl("div", { text: "KNOWLEDGEFLOW 2.0", cls: "kf-eyebrow" });
    hero.createEl("h1", { text: "AI 原生知识工作台" });
    hero.createEl("p", { text: "固定来源筛选、非枢纽热缓存、双语混合检索与方案红队对抗质询。" });

    const actions = hero.createDiv({ cls: "kf-actions" });
    this.button(actions, this.busy ? "正在运行…" : "联网更新", "play", () => this.runPipeline(), true);
    this.button(actions, "离线整理", "database", () => this.runPipeline(true));
    this.button(actions, "混合检索", "search", () => new KnowledgeSearchModal(this.plugin).open());
    this.button(actions, "方案对抗质询", "shield-alert", () => new ProposalChallengeModal(this.plugin).open());
    this.button(actions, "热启动上下文", "cpu", () => this.openPath("00-导航/01-智能体热启动上下文.md"));
    this.button(actions, "多维台账 (.base)", "table", () => this.openPath("00-导航/知识台账.base"));
    this.button(actions, "打开收件箱", "inbox", () => this.openInbox());
    this.button(actions, "刷新", "refresh-cw", () => this.render());

    const review = (filter, title, source = "") => new CandidateModal(this.plugin, filter, title, source).open();
    this.button(actions, "今日入库", "calendar", () => review("today", "今日首次入库"));
    this.button(actions, "高分待抽检", "list-checks", () => review("priority", "高分待抽检（75 分及以上）"));
    if (status.unavailable) {
      root.createEl("p", { text: this.lastStatus ? "状态暂不可读，显示上次结果。" : "暂无可读取的运行报告。", cls: "kf-status-note" });
    }

    const grid = root.createDiv({ cls: "kf-stats" });
    const sourceCheck = status.source_check;
    const cards = [
      ["候选总数", status.candidates ?? "—", "inbox"],
      ["待处理", status.pending ?? "—", "clock-3"],
      ["已入库", status.published ?? "—", "file-check-2"],
      ["已过滤", status.rejected ?? "—", "shield-x"],
      ["来源异常", sourceCheck && sourceCheck.state !== "unchecked" ? status.source_errors : "—", "triangle-alert"],
    ];
    for (const [label, value, icon] of cards) {
      const card = grid.createDiv({ cls: "kf-stat" });
      setIcon(card.createSpan({ cls: "kf-stat-icon" }), icon);
      card.createEl("strong", { text: String(value) });
      card.createEl("span", { text: label });
    }

    if (Number.isFinite(sourceCheck?.duration_ms)) {
      const details = root.createEl("details", { cls: "kf-panel" });
      details.createEl("summary", { text: `最近联网采集用时 ${(sourceCheck.duration_ms / 1000).toFixed(1)} 秒` });
      for (const row of sourceCheck.slowest_fetches || []) {
        details.createEl("p", { text: `${row.title || row.source_id} · 列表读取 ${(row.fetch_ms / 1000).toFixed(1)} 秒` });
      }
    }

    if (sourceCheck?.errors?.length) {
      const details = root.createEl("details", { cls: "kf-panel kf-errors" });
      details.createEl("summary", { text: `查看 ${sourceCheck.errors.length} 个异常来源` });
      for (const issue of sourceCheck.errors) {
        const row = details.createDiv();
        row.createEl("strong", { text: issue.title || issue.source_id });
        row.createEl("p", { text: issue.error || "未记录错误原因" });
        this.button(row, "查看历史条目", "list", () => review("all", issue.title || issue.source_id, issue.source_id));
      }
    }

    const guide = root.createDiv({ cls: "kf-panel" });
    guide.createEl("h2", { text: "架构边界与闭环规则" });
    const list = guide.createEl("ol");
    list.createEl("li", { text: "只抓取配置中启用的固定来源，人工删除后经由 decisions.jsonl 永久防回流。" });
    list.createEl("li", { text: "草稿 (draft) 严格隔离于主检索外；待核验与自动来源卡携带证据边界提示。" });
    list.createEl("li", { text: "热缓存自动排除目录/MOC/模板枢纽，支持 Agent 1 次读取全库核心。" });
    list.createEl("li", { text: "新方案落地前可通过“方案对抗质询”匹配 ADR 与风控红线。" });
    if (sourceCheck?.checked_at && sourceCheck.state !== "unchecked") {
      const checkedAt = new Date(sourceCheck.checked_at).toLocaleString();
      guide.createEl("small", { text: `最近联网检查 ${checkedAt} · ${sourceCheck.sources} 个来源` });
    } else {
      guide.createEl("small", { text: "尚无联网检查记录" });
    }
    if (sourceCheck?.latest_mode === "offline") guide.createEl("small", { text: "最近一次为离线整理" });
    if (status.deferred_candidates > 0) {
      guide.createEl("small", { text: `待续采 ${status.deferred_candidates} 条 · 下轮联网优先处理` });
    }
  }

  async runPipeline(offline = false) {
    if (this.busy) return;
    this.busy = true;
    try {
      await this.render();
      new Notice(offline ? "KnowledgeFlow 开始离线整理" : "KnowledgeFlow 开始联网更新");
      const report = JSON.parse(await runKbCli(this.plugin.vaultPath(), "run", offline ? ["--offline"] : []));
      const issues = [];
      if (report.sync.source_errors) issues.push(`${report.sync.source_errors} 个来源异常`);
      if (!report.health.healthy) issues.push(`${report.health.metadata_errors.length} 项笔记检查异常`);
      const summary = `新增 ${report.sync.new_candidates} 个候选，入库 ${report.promote.promoted} 篇`;
      new Notice(issues.length ? `${summary} · ${issues.join("、")}` : summary, 10000);
    } catch (error) {
      console.error("KnowledgeFlow failed", error);
      new Notice(`运行失败：${error.message}`, 10000);
    } finally {
      this.busy = false;
      await this.render();
    }
  }

  async openPath(relPath) {
    await this.app.workspace.openLinkText(relPath.replace(/\.md$/, ""), "", false);
  }

  async openInbox() {
    const status = await this.readStatus();
    await this.openPath(status.inbox_note || "20-知识流入/00-流水线收件箱.md");
  }
}

module.exports = class KnowledgeFlowPlugin extends Plugin {
  vaultPath() {
    const adapter = this.app.vault.adapter;
    if (!adapter.getBasePath) throw new Error("当前存储适配器不支持本地命令");
    return adapter.getBasePath();
  }

  async onload() {
    this.registerView(VIEW_TYPE, (leaf) => new KnowledgeFlowView(leaf, this));
    this.addRibbonIcon("rss", "KnowledgeFlow 操作台", () => this.activateView());
    this.addCommand({ id: "open-dashboard", name: "打开知识流入操作台", callback: () => this.activateView() });
    this.addCommand({ id: "open-hot-cache", name: "打开智能体热启动上下文 (Hot Cache)", callback: () => this.app.workspace.openLinkText("00-导航/01-智能体热启动上下文", "", false) });
    this.addCommand({ id: "open-knowledge-base", name: "打开多维知识台账 (.base)", callback: () => this.app.workspace.openLinkText("00-导航/知识台账.base", "", false) });
    this.addCommand({ id: "quick-search", name: "智能双语混合检索 (BM25 + Synonym)", callback: () => new KnowledgeSearchModal(this).open() });
    this.addCommand({ id: "challenge-proposal", name: "方案红队对抗质询 (Knowledge Challenge)", callback: () => new ProposalChallengeModal(this).open() });
    this.addCommand({
      id: "run-pipeline",
      name: "运行完整流水线",
      callback: async () => {
        await this.activateView();
        const leaves = this.app.workspace.getLeavesOfType(VIEW_TYPE);
        if (leaves[0] && leaves[0].view.runPipeline) await leaves[0].view.runPipeline();
      },
    });
  }

  async activateView() {
    let leaf = this.app.workspace.getLeavesOfType(VIEW_TYPE)[0];
    if (!leaf) {
      leaf = this.app.workspace.getRightLeaf(false);
      await leaf.setViewState({ type: VIEW_TYPE, active: true });
    }
    this.app.workspace.revealLeaf(leaf);
  }

  onunload() { this.app.workspace.detachLeavesOfType(VIEW_TYPE); }
};
