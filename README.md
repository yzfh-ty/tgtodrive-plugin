# TgtoDrive 插件开发工作区

本工作区用于集中开发、校验与打包可导入 **TgtoDrive（tgto123）「实用工具 → 我的插件」** 的多个 Python 插件。

## 目录结构

```text
tgtodrive-plugin/
├── docs/                           # 官方开发文档与接口规范
│   ├── 开发指南.md                  # 插件协议、表单/UI 组件、影视站点接入、定时任务与 HTTP 接口说明
│   ├── 提示词.md                    # 容器实际环境信息、已装依赖列表、开发与发布约束
│   └── tgto-openapi.json           # 当前实例导出的 OpenAPI 3.0.3 完整规范（279 个接口）
├── examples/                       # 官方可导入插件示例
│   ├── tgto-text-helper.py         # 单文件插件示例（内嵌 PLUGIN_MANIFEST）
│   └── tgto-text-helper.zip        # 多文件 ZIP 插件包示例
├── plugins/                        # 自定义多插件源码目录（按插件 id 分目录）
│   └── tg-user-bot/                # 普通用户与管理员共用 Telegram 交互与入库通知机器人
├── scripts/
│   └── pack_plugin.py              # 统一插件协议校验与 ZIP 打包脚本
├── tests/                          # 自动化单元测试
├── dist/                           # 打包产物（已 gitignore，不提交到仓库）
├── .gitignore
└── README.md
```

## 常用开发命令

```bash
# 运行单元测试
python -m unittest discover -s tests -v

# 校验并打包全部插件到 dist/
python scripts/pack_plugin.py --all

# 仅打包单个插件
python scripts/pack_plugin.py plugins/tg-user-bot
```

## 目标运行环境速览

以下信息提取自 [docs/提示词.md](docs/提示词.md)（来自当前容器实时导出）：

- **运行环境**：Linux (`aarch64`) / Python `3.13.18`
- **容器内置命令**：`ffmpeg`、`ffprobe`、`node`、`curl`、`ping`
- **常用已装依赖**：`requests`、`httpx`、`aiohttp`、`curl_cffi`、`beautifulsoup4`、`lxml`、`pillow`、`opencv-python`、`PyYAML`、`cryptography`、`p115client`、`p123client`、`Telethon`、`pyTelegramBotAPI` 等
- **安全约束**：严禁将真实 Bot Token、OpenAPI Token、Cookie 或 `settings.json` 提交到 Git 或打进插件包。
