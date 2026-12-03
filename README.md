# 美股小盘烟蒂股筛选

[2026年12月1日终审名单](scans/2026-12-01-full/final_shortlist.md)覆盖全部66家通过既定排雷或轻度警示门槛的公司。逐家列明业务、折价原因、最大风险、复核条件和 SEC 原件。本期正式入选 0 家、观察 19 家、排除 47 家。

[新增46家研究与核算](scans/2026-12-01-full/expanded_deep_review.md) · [新增公司财务勾稽表](scans/2026-12-01-full/expanded_review_metrics.csv) · [首轮5家](scans/2026-12-01-full/deep_dive_memo.md) · [原15家](scans/2026-12-01-full/remaining_15_deep_dive.md) · [当日日报](scans/2026-12-01-full/daily_candidates.md)

Python 3.9+，从仓库根目录执行。

```sh
python3 -B -m unittest discover -s tests -v
python3 -B scripts/review_shortlist.py --scan-dir scans/2026-12-01-full
python3 -B scripts/screen.py scans/2026-12-01-full/expanded_asset_worksheets.json
python3 -B scripts/screen.py scans/2026-12-01-full/full_review_worksheets.json
```

[扫描器、市场建池及跨期比较](scripts/README-v4.md)。仓库附估值研究输入和截至时点的原件索引。离线重跑全市场建池另需本地 SEC 与行情缓存。
