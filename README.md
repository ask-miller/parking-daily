# parking-daily（全国停车政策与动态每日聚合早报）

零大模型 API、基于 GitHub Actions + GitHub Pages 的静态停车行业早报阅读器。

## 功能特点
- 每天北京时间 08:00 自动抓取并更新 `data.json`（保留手动触发按钮 `workflow_dispatch`）
- 全国平等展示，不偏重大城市，覆盖三四线及县城动态
- 支持浏览器本地 `localStorage` **标星收藏**与**已读状态**
- 招投标 / 中标公告独立分流为底部**可折叠区块**
