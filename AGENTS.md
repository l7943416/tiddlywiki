# AI Agent 协作规范（`AGENTS.md`）

本仓库为基于 `TiddlyWiki v5.4.1` 的 Node.js 多文件知识库（`wiki/` 目录）。AI Agent 在读写本库时必须遵守以下护栏：

1. **禁止热运行直接写盘冲突**：标准 `npm run dev`（`tiddlywiki wiki --listen`）**不会**监听磁盘外部 `.tid` 变更。修改磁盘 `.tid` 文件前必须先确认本地监听服务已停止，或在服务运行期间改用 HTTP REST API（`/recipes/default/tiddlers/:title`）或 `tiddlywiki-cli`。
2. **保护系统条目**：未经用户明确授权，严禁修改或删除 `wiki/tiddlers/$__*` 系统配置条目或 `wiki/plugins/` 插件源码。
3. **保留正确 `type` 与语法**：
   - WikiText 条目使用 `type: text/vnd.tiddlywiki`（标题用 `!`、粗体用 `''...''`、内链用 `[[标题]]`）；
   - Markdown 条目使用 `type: text/markdown`；
   - 更新已有条目时必须保留原有 `type` 与自定义字段。
4. **AI 生成草稿标记**：由 Agent 自动生成或批量整理的条目建议添加 `agent-inbox` 标签，供人工在浏览器或 `git diff` 中审阅。
5. **发布前验证构建**：修改后执行 `npm run build` 确认 `wiki/output/index.html` 无报错生成，再提交并推送至 `main`。
