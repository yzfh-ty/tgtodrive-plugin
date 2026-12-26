# TgtoDrive 插件开发工作区

本工作区用于开发可导入 **TgtoDrive（tgto123）「实用工具 → 我的插件」** 的 Python 插件。

## 目录结构

```text
tgtodrive-plugin/
├── docs/                      # 官方开发文档与接口规范
│   ├── 开发指南.md             # 插件协议、表单/UI 组件、影视站点接入、定时任务与 HTTP 接口说明
│   ├── 提示词.md               # 容器实际环境信息、已装依赖列表、开发与发布约束
│   └── tgto-openapi.json      # 当前实例导出的 OpenAPI 3.0.3 完整规范（279 个接口）
├── examples/                  # 官方可导入插件示例
│   ├── tgto-text-helper.py    # 单文件插件示例（内嵌 PLUGIN_MANIFEST）
│   └── tgto-text-helper.zip   # 多文件 ZIP 插件包示例（plugin.json + plugin.py + README.md）
├── plugins/                   # 待开发的自定义插件目录
├── .gitignore
└── README.md
```

## 目标运行环境速览

以下信息提取自 [docs/提示词.md](docs/提示词.md)（来自当前容器实时导出）：

- **运行环境**：Linux (`aarch64`) / Python `3.13.18`
- **容器内置命令**：`ffmpeg`、`ffprobe`、`node`、`curl`、`ping`
- **常用已装依赖**：`requests`、`httpx`、`aiohttp`、`curl_cffi`、`beautifulsoup4`、`lxml`、`pillow`、`opencv-python`、`PyYAML`、`cryptography`、`p115client`、`p123client`、`Telethon`、`pyTelegramBotAPI` 等（完整列表见 [docs/提示词.md](docs/提示词.md)）
- **核心规范要点**：
  - 入口需提供同步函数 `run(params, context)`；若接入影视探索站点，需在清单声明 `media_sources` 并实现 `search_resources(query, params, context)`。
  - 单文件插件使用顶层字面量 `PLUGIN_MANIFEST`；多文件/带资源插件打包为 `.zip` 等受支持压缩包（根目录含 `plugin.json`、`plugin.py`）。
  - 持久数据写入 `context["data_dir"]`，只读随包资源从 `context["plugin_dir"]` 读取。
  - 调用项目 OpenAPI 使用环境变量 `TGTO_OPENAPI_BASE_URL` 与 `TGTO_OPENAPI_TOKEN`（`Authorization: Bearer <TOKEN>`），切勿硬编码或打包任何凭据。
