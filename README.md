# 美股小盘烟蒂股筛选 · Cigar Butt Screener

**简体中文** · [English](README.en.md)

一套用 Python 和 SEC 披露研究美股小盘股的工具。它把估值日的股价和已公开的财报配在一起，筛出市值可能低于可变现资产价值的公司，再用处置成本、现金消耗和优先索偿检验折价能否经受压力情景。每个候选都可以追溯到相应的申报原件、行情口径和估值底稿。

## 筛选什么

| 线索 | 核查重点 |
| --- | --- |
| 净流动资产折价（NCAV） | 扣除全部负债及其他优先索偿后，普通股市值是否不超过净流动资产值的三分之二 |
| 净现金覆盖 | 扣除债务，并考虑现金用途限制和经营消耗后，有多少现金可能归普通股股东 |
| 上市持股折价 | 按对应股类的市价估算持股价值，再核对质押、税费和母公司负担 |
| 资产出售与清算 | 从公告核对交易进度、所得款项、债权顺位及普通股可分配金额 |

四类线索独立检查。初筛用于安排复核顺序，研究结论取决于原件核查和压力估值。

## 从一份历史报告开始

2026 年 12 月 1 日的终审覆盖 66 家公司，正式入选 0 家、观察 19 家、排除 47 家。报告逐家记录折价来源、主要风险和会改变结论的证据。

- [终审名单与公司结论](scans/2026-12-01-full/final_shortlist.md)
- [新增 46 家的原件与核算](scans/2026-12-01-full/expanded_deep_review.md) · [财务勾稽表](scans/2026-12-01-full/expanded_review_metrics.csv)
- [首轮 5 家尽调](scans/2026-12-01-full/deep_dive_memo.md) · [其余 15 家首轮复核](scans/2026-12-01-full/remaining_15_deep_dive.md) · [当日日报](scans/2026-12-01-full/daily_candidates.md)

## 本地复算

使用 Python 3.9 或更高版本，脚本仅依赖标准库。从仓库根目录运行以下命令，可离线验算估值、重建终审报告并运行测试。

```sh
python3 -B scripts/screen.py scans/2026-12-01-full/expanded_asset_worksheets.json
python3 -B scripts/screen.py scans/2026-12-01-full/full_review_worksheets.json
python3 -B scripts/review_shortlist.py --scan-dir scans/2026-12-01-full
python3 -B -m unittest discover -s tests -v
```

发起新一期全市场扫描时，选择一个已结束的美股交易日，运行 `python3 -B scripts/daily_scan.py --as-of YYYY-MM-DD --live`。在线取数需要在 `SEC_USER_AGENT` 中填写真实姓名和联系邮箱，并准备可访问的行情数据。离线重跑全市场建池需要本地 SEC 批量快照和行情缓存。 [扫描器、市场建池与跨期比较](scripts/README-v4.md)

## 参与贡献

欢迎报告问题、提出建议或提交改进。 [贡献指南](CONTRIBUTING.md#简体中文)

## 许可证

项目代码和原创文档采用 [MIT 许可证](LICENSE)。第三方行情与申报文件按各自来源的适用条款使用。
