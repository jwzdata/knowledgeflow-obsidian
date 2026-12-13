# 运行与调度指南

这份指南把生产环境中验证过的运行约束抽成通用部署方式。核心流水线仍然可以只用命令行运行；调度器只是外层触发器，不拥有知识状态。

## 推荐执行顺序

```bash
./kb.sh run --retry-rejected
./kb.sh health
```

`--retry-rejected` 只会重试最新决策为 `rejected` 且详情页补抓成功的候选。重试先写入一条 `requeued` 审计记录，再写入最终的 `published` 或 `rejected` 决策；因此可以安全地重复运行，也不会让人工删除的页面重新出现。

如果要验证安装而不访问网络：

```bash
./kb.sh run --offline
./kb.sh health
```

离线整理处理本地已有候选并更新收件箱和热缓存。对已启用详情补抓的来源，候选仅因摘要过短而未达门槛时，会留在待处理列表，上报在 `promote.awaiting_detail` 中。重复离线整理只保留一条待补抓记录。下次联网执行 `run` 时会重新读取详情，补抓暂时失败的候选继续保留。即使同时传入 `--retry-rejected`，也会跳过详情页补抓。最近一次联网结果单独保存在 `.knowledgeflow/data/sync_online_latest.json`，离线整理后，收件箱仍会显示最近一次联网检查的时间和异常数。

`policy.source_fetch_workers` 控制同时读取来源列表的数量，默认 4，允许 1 到 8，设为 1 可串行运行。同一主机的列表依次读取，候选按配置顺序去重和写入。联网报告的 `duration_ms` 记录采集阶段用时，含详情补抓与候选处理。各来源的 `fetch_ms` 只计列表读取和解析时间。离线运行的 `sources_checked` 为 0。

联网采集逐行读取历史候选 ID。发现新候选时，先把原账本和新增记录写入同目录临时文件，写入完成后一并替换。离线采集跳过候选账本扫描，后续本地筛选仍会读取已有候选。

达到 `policy.max_items_per_source` 后，本轮扫描范围内剩余的新条目进入 `.knowledgeflow/data/deferred_sources.json`。下一次联网同步先处理积压，再处理新返回的条目。积压条目已经保存在本地，订阅轮转或暂时不可访问时仍可处理。收件箱显示「待续采」条数。

检索会索引笔记属性 `title_zh` 和 `summary_zh` 中的已有译文。包含英文词或数字的查询按完整词命中数优先排序，同档继续使用原有 BM25 和可信度评分。

来源检查和笔记检查分别报告结果。`sync` 或 `run` 遇到来源失败时会输出 JSON 并以退出码 `2` 结束，已抓到的候选仍可正常处理。`health` 或 `run` 发现笔记属性问题时以退出码 `1` 结束。桌面操作台通过「联网更新」或「离线整理」执行相同流程。

## macOS LaunchAgent

将下面模板保存为 `~/Library/LaunchAgents/com.knowledgeflow.sync.plist`，把 `/ABS/PATH/TO/knowledgeflow-obsidian` 替换成仓库绝对路径：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.knowledgeflow.sync</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>/ABS/PATH/TO/knowledgeflow-obsidian/kb.sh</string>
    <string>run</string>
    <string>--retry-rejected</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/ABS/PATH/TO/knowledgeflow-obsidian</string>
  <key>RunAtLoad</key>
  <false/>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>3</integer><key>Minute</key><integer>0</integer></dict>
  <key>ThrottleInterval</key>
  <integer>3600</integer>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>KNOWLEDGEFLOW_TRIGGER</key>
    <string>scheduled</string>
    <key>PYTHONDONTWRITEBYTECODE</key>
    <string>1</string>
    <key>PYTHONUTF8</key>
    <string>1</string>
  </dict>
  <!-- 日志放在云盘/文件提供商目录之外，避免 macOS 启动前沙箱拒绝打开重定向文件。 -->
  <key>StandardOutPath</key>
  <string>/Users/REPLACE_ME/Library/Logs/knowledgeflow.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/REPLACE_ME/Library/Logs/knowledgeflow_error.log</string>
</dict>
</plist>
```

加载、启用和手动验证：

```bash
mkdir -p "$HOME/Library/Logs"
launchctl bootout "gui/$(id -u)/com.knowledgeflow.sync" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.knowledgeflow.sync.plist"
launchctl enable "gui/$(id -u)/com.knowledgeflow.sync"
launchctl kickstart -k "gui/$(id -u)/com.knowledgeflow.sync"
launchctl print "gui/$(id -u)/com.knowledgeflow.sync" | rg 'state =|runs =|last exit code'
```

预期结果是最近一次退出码为 `0`。如果看到 `EX_CONFIG` 或 `Operation not permitted`，优先检查 `StandardOutPath`、`StandardErrorPath` 是否仍指向 iCloud/CloudDrive/其他文件提供商目录。

## 运行数据与公开仓库

`.knowledgeflow/data/` 是运行时账本，包含候选、决策和来源异常记录，默认被 `.gitignore` 排除。公开仓库只提交配置模板、示例笔记、代码和文档；不要提交个人来源地址、私有订阅、真实候选内容或 API 密钥。

模型综合不是抓取和决策的前置条件。没有模型密钥时，应生成明确标记的自动证据草稿或隔离提案，不能把它们伪装成已核验的正式知识页。

## 触发日志

`run`、`sync` 和正式 `promote` 获得运行锁后，在 `.knowledgeflow/data/trigger_log.jsonl` 追加启动记录。可以用 `tail -n 10 .knowledgeflow/data/trigger_log.jsonl` 查看。每条包含 UTC 启动时间、命令、入口标签、执行 PID、父 PID、调用进程名称及是否离线。进程名按系统可见信息记录，无法读取时仍保留父 PID。

- Obsidian 按钮和命令面板标记为 `obsidian-manual`。
- 独立调度器可传入 `KNOWLEDGEFLOW_TRIGGER=scheduled`。没有入口标签的调用归为 `external`。
- 启动记录用于追溯进程和入口。运行结果仍看各阶段报告。

## 健康检查建议

至少关注以下指标：

- `source_check.state == "ok"`，且最近联网检查时间符合预期。首次联网前，状态为 `unchecked`；
- `health.healthy == true`，自动文章的 `candidate_id`、`sources`、`review_status` 和 `verification` 字段完整；
- `requeued` 只作为审计事件，不应被质量检查器当成未知决策；
- 自动来源卡的路由率和吸收率持续提升，长期未路由卡片应进入主题治理，而不是无限堆积在收件箱。
