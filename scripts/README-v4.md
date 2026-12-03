# 美股小盘烟蒂股筛选 V4.1

Python 3.9+。估值日使用已结束的美股交易日。命令从项目根目录运行。

```sh
python3 -B scripts/daily_scan.py --as-of 2026-12-01 --scan-dir scans/2026-12-01-full --top 20
python3 -B scripts/screen.py scans/2026-12-01-full/worksheets_auto.json
python3 -B -m unittest discover -s tests -v
```

新建股池用 `daily_scan.py --as-of YYYY-MM-DD --live`，SEC 请求头来自 `SEC_USER_AGENT`。已有股池时用 `--fetch-filings` 补公告，或用 `--bulk-generation` 从固定归档重建。

跨期追踪时，在日常命令末尾加 `--prev-scan 上期目录`。日报开头会按 CIK 列出新进、退出、档位和排雷变化，以及两期估值日之间新增的 8-K Item 2.01、3.01、5.02。上期目录保留 `daily_candidates.md` 和 `tier3_filtered.json` 可获得完整比较。同目录重放可用于校验。

2026-12-01 的[五家公司原件尽调](../scans/2026-12-01-full/deep_dive_memo.md)与[四家公司情景底稿](../scans/2026-12-01-full/deep_worksheets.json)按当期原件单独编制。可用 `python3 -B scripts/screen.py scans/2026-12-01-full/deep_worksheets.json` 重算。

A/B 使用清算模板，期后 Item 2.01 暂停试算。C 列示年化 FCF 收益率与净现金占市值比例。D 跟踪出售和清算证据，收购和方向混杂的事项留作复核。自动资产底稿保持 `not_human_verified`。

旧版多份 Markdown 已由 `daily_candidates.md` 取代。已有历史产物可直接查阅，新的自动底稿在 `worksheets_auto.json`。手工估值仍用 `screen.py` 和版本 1 工作表。

2026年12月1日的[普通股终选名单](../scans/2026-12-01-full/final_shortlist.md)涵盖日报20家公司。[后续15家核查](../scans/2026-12-01-full/remaining_15_deep_dive.md)附SEC原件及内部人交易索引。以研究人员记录的理由、风险和截至日期的来源生成终选报告时，程序验证当期日报的CIK、公司覆盖、重复项和原件链接。报告可独立重算。

```sh
python3 -B scripts/screen.py scans/2026-12-01-full/full_review_worksheets.json
python3 -B scripts/review_shortlist.py --scan-dir scans/2026-12-01-full
```

全排雷池终审使用 [396家排雷输入](../scans/2026-12-01-full/review_risk_pool.json)。从原始三层结果重新导出该输入可运行下列命令。本期终审核查45家排雷通过和21家轻度警示，逐家依据见[新增46家报告](../scans/2026-12-01-full/expanded_deep_review.md)。

```sh
python3 -B scripts/review_shortlist.py --scan-dir scans/2026-12-01-full --export-risk-pool
python3 -B scripts/review_shortlist.py --scan-dir scans/2026-12-01-full
python3 -B scripts/screen.py scans/2026-12-01-full/expanded_asset_worksheets.json
```
