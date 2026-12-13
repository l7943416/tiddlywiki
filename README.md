# TiddlyWiki 知识库（Node.js + GitHub Pages）

- **在线地址**：https://l7943416.github.io/tiddlywiki/
- **核心版本**：`TiddlyWiki v5.4.1`（Node.js `>= 20`）
- **预装插件**：官方 `zh-Hans` 简体中文语言包、官方 `markdown` 与 `highlight` 插件、`Relink v2.6.2` + `Relink Markdown v2.6.0`

## 目录结构

- `wiki/tiddlywiki.info`：核心配置、官方插件与构建目标定义
- `wiki/tiddlers/`：纯文本 `.tid` 条目目录（天然支持 Git Diff 与 AI Agent 管理）
- `wiki/plugins/`：本地内置的 `Relink` 与 `Relink Markdown` 插件
- `.github/workflows/deploy.yml`：推送 `main` 后自动构建并发布至 GitHub Pages

## 常用命令

```bash
# 安装依赖
npm install

# 本地启动编辑服务（默认 http://127.0.0.1:8080）
npm run dev

# 本地构建单文件交互 HTML（产物在 wiki/output/index.html）
npm run build

# 可选：重新从本地 obsidian-vault 增量全量同步 Markdown 与热区图片
npm run sync:obsidian

# 可选：重新从本地 TrendRadar 同步全部热门话题日报、深度议题与全平台热榜
npm run sync:trendradar

# 可选：构建 SEO 静态页集合
npm run build:static
```
