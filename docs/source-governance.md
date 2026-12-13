# 来源治理

固定来源不是“永远可信”，而是“责任主体明确、可持续观察、可审计”。建议每季度复核一次来源白名单。

## 分级建议

- **A 级**：政府、监管机构、标准组织、原始统计发布者；默认权威性 100。
- **B 级**：同行评审入口、大学、信誉良好的研究机构；默认权威性 82。
- **C 级**：企业官方博客与专业媒体；默认权威性 65，建议提高入库门槛。

## 新增来源检查表

- 发布主体能否明确追责；
- RSS/Atom 地址是否公开且长期稳定；
- 是否给出发布日期、原文链接和有信息量的摘要；
- 是否大量发布营销、转载或无正文链接内容；
- 使用条款是否允许订阅和个人归档；
- 是否与主题目录存在明确映射；
- 最近 30 天的误入率是否可接受。

如果来源的 RSS/Atom 摘要经常为空，但条目包含可访问的官方详情页，可设置 `"kind": "html"` / `"html_detail"` 或 `"detail_fallback": true`。详情页补抓是证据补全，不代表站点已完成事实核验；应同时观察 `detail_fallbacks`、`detail_failures` 和重试后的人工抽检误入率。HTML 列表页本身需要单独的站点适配器，不应假设通用 RSS 解析器可以直接处理。

## 维护方式

来源异常不会中止其他来源。查看 `20-知识流入/00-流水线收件箱.md` 的异常数，必要时将来源的 `active` 改为 `false`。不要通过关闭 TLS 校验来“修复”来源。

对于 arXiv、媒体聚合等覆盖面很宽的订阅，设置 `"require_keyword": true`。这会在自动入库门禁中强制至少命中一个主题关键词，避免仅因来源等级较高而误入边缘内容。

## 选用公开订阅

从 [生产来源包](../examples/production-source-pack.json) 选取所需对象，按 `id` 合并到 `.knowledgeflow/config.json` 的 `sources` 数组。新增订阅默认映射到示例库已有的主题。每条配置的 `max_items_per_run` 为 2，全局限额更低时取全局值。已解析且超额的条目排队等待后续联网轮次。

| 订阅 | 收录范围 |
|---|---|
| 国家金融监督管理总局（`nfra-news`） | 监管动态栏目，按文章编号去重，按需读取官方正文并保留发布日期和原文链接 |
| 全国标准信息公共服务平台 | GB/T 36344 的标准版本、状态及发布、实施日期 |
| 巨潮资讯（江西铜业、铜陵有色两个独立配置） | 按证券代码筛选套期保值公告、内控评价报告和年报，链接到对应公告附件 |
| Google Cloud | 事故更新中单独标出的复盘报告 |
| METR | RSS 中博客与研究笔记的条目 |
| ClinicalTrials.gov | 淋巴瘤 PET/CT 研究登记，日期取最近一次登记更新，摘要保留是否已发布结果 |
| 力拓 | 季度运营回顾中的生产表工作簿 |

金融监管总局订阅使用来源包中的 `topic_keywords` 筛选金融、银行及保险相关内容。该字段适用于只指定一个主题的来源，配置后使用这组词匹配该来源。正文读取失败或编号不一致时，条目保留在续采队列中，下次联网重试。

## 按需查询结构化数据

| `--source` | 数据口径 |
|---|---|
| `worldbank-iron-ore-62` | 世界银行 Pink Sheet 中自 2008 年 12 月起的 62% Fe 中国到岸月价，保留美元/干吨定义、列头原单位和工作表单元格 |
| `sse-cdfi-iron-freight` | 上海航运交易所丹皮尔—青岛、图巴朗—青岛航线，保留统计日期、美元/吨、货量规格及原表 |
| `cftc-cot-copper` | COMEX Copper #1 的期货分类持仓，保存最近 12 个报告期的总持仓、管理基金多头和空头，单位为手 |

```bash
./kb.sh dataset-sync --source cftc-cot-copper
./kb.sh dataset-query --source cftc-cot-copper --series open_interest_all --limit 3
```

`dataset-sync` 成功后切换本地快照。原始证据与历史版本位于 `.knowledgeflow/data/datasets/<来源 ID>/versions/`。通过 `dataset-query --period YYYY-MM` 可在当前快照中按月份筛选。每条观测附来源 URL、实际统计期间、采集时间、单位和原件定位。常规 `run` 只处理订阅。

## 人工查询入口

| 入口 | 查询用途 |
|---|---|
| [海关统计](https://stats.customs.gov.cn/) | 按商品编码、月份和贸易伙伴核对进出口统计 |
| [Pilbara Ports](https://www.pilbaraports.com.au/ports/port-of-port-hedland/about-port-of-hedland/port-statistics-and-reports) | 查黑德兰港月度装运及目的地 |
| [中国政府采购网](https://www.ccgp.gov.cn/) | 核对采购意向、招标与成交公告 |
| [人民法院案例库](https://rmfyalk.court.gov.cn/view/list.html) | 按案由、关键词核对案例原文 |
| [中国哲学书电子化计划](https://ctext.org/zhs) | 核对古籍篇章及版本 |
