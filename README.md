# 美股小盘烟蒂股筛选

[2026年12月1日正式终选名单、观察公司与逐家理由](scans/2026-12-01-full/final_shortlist.md)

本期原件复核覆盖20家公司。可查阅[日报](scans/2026-12-01-full/daily_candidates.md)、[首批五家](scans/2026-12-01-full/deep_dive_memo.md)、[其余十五家](scans/2026-12-01-full/remaining_15_deep_dive.md)及[估值验算](scans/2026-12-01-full/full_review_validation.json)。市场报价取未复权常规收盘价。所有计算假设都保留在研究底稿中。

使用 Python 3.9 或更高版本，从仓库根目录执行。

```sh
python3 -B -m unittest discover -s tests -v
python3 -B scripts/screen.py scans/2026-12-01-full/full_review_worksheets.json
python3 -B scripts/review_shortlist.py --scan-dir scans/2026-12-01-full
```

[扫描器及跨期比较用法](scripts/README-v4.md)。本次发布包含终审对应的行情凭据及SEC链接。重新建池可按说明启动实时扫描；离线重跑全市场筛选另需本地SEC与行情批量缓存。
