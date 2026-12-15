# StockSelect
基于价值面的选股

[打开 A 股与港股通选股工作台](https://frankfish0806.github.io/StockSelect/)

网页可按市场、股票代码和筛选状态查询，提供逐年财务及分红明细、筛选结果 CSV 导出。股息率使用每个自然年的现金分红总额除以最近交易日的总市值，最近三个完整自然年均须达到中国十年期国债收益率加 3 个百分点。

公开网页读取 `docs/snapshot.json`，并显示快照时间。「刷新快照」重新读取已经发布的数据。更新行情时，可在本机选股工作台同步数据，再使用新生成的 `行情快照.json` 更新 `docs/snapshot.json` 并提交到 `main`。

GitHub Pages 发布源为 `main` 分支的 `/docs`。
