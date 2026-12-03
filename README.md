# 美股小盘烟蒂股扫描器 V3

此仓库发布 V3 更新文件。将 `scripts/` 和 `tests/` 中的更新覆盖到本地 V2 项目再运行。按美股交易日日终筛查，采用未复权常规收盘价与当时已披露股数。Python 3.9+，仅需标准库。

## 日常使用

在项目根目录运行以下命令。估值日使用已经结束的美股交易日，SEC 请求头填写实际姓名和联系邮箱。

```sh
export SEC_USER_AGENT="Your Name you@example.com"
python3 -B scripts/daily_scan.py --as-of 2026-12-01 --live --top 20
```

首次扫描会同步 SEC 批量数据并读取市场行情。若已有对应日期的第 1 至 3 层文件，可用下列命令重建名单和估值底稿。补抓 SEC 8-K 原件时加 `--fetch-filings`。

```sh
python3 -B scripts/daily_scan.py --as-of 2026-12-01 --scan-dir scans/2026-12-01-full --top 20
python3 -B scripts/screen.py scans/2026-12-01-full/worksheets_auto.json
python3 -B -m unittest discover -s tests -v
```

`daily_candidates.md` 提供分档、估值、行业、财报变动及 8-K 原件。D 档以 Item 2.01 原件中的资产处置或清算文字为准。原件缺失时会列申报链接和覆盖缺口。`worksheets_auto.json` 可独立交给 `screen.py`。工作表保留原始文件哈希、估值假设和待核问题。新日期无需手写 `final_review.json`。

## 模板假设

现金与短投用 100%／95%，应收用 75%／50%，存货用 50%／25%，其余流动资产用 30%／10%，厂房设备用 40%／20%。已辨认无形资产和未辨认非流动余额按零回收。负债全额扣除。增量税、处置成本、等待期现金消耗和其他索偿按文件内的情景规则暂估。所有结果均标记 `not_human_verified`。

完整扫描结果在本地生成，SEC 与行情缓存由在线入口获取。
