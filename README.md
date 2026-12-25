# AI 漫剧本地平台

依据 `AI漫剧平台-V1核心设计文档` 从零实现的本地个人漫剧生产工作台。

## V1 能力

- 小说分析与可编辑剧本
- 角色、场景、物品提取与提示词
- 素材参考图生成与多版本管理
- 从小说或剧本提取分镜
- 分镜图像提示词、视频提示词与负向提示词
- 关键帧与单镜视频生成、多版本、上传替换和导出
- Text / Image / Video Provider 配置
- 持久化任务、批量部分成功、失败重试与异步视频恢复
- 无外部密钥时可用 Mock Provider 完整验收

V1 核心：小说分析 → 剧本 → 素材 → 分镜关键帧/视频。
V1.1 起扩展：章节级配音（支持逐句与整镜 Edge TTS / HTTP TTS）、字幕生成、BGM 叠加及支持部分镜头合成（`allow_partial`）与转场淡入淡出（`crossfade`）的最终成片合成。

## 平台支持

| 平台 | 状态 | 说明 |
|------|------|------|
| Windows 10/11 | ✅ 完全支持 | 推荐平台，所有功能可用 |

## 运行前提

- Windows PowerShell 5.1 或 PowerShell 7
- Python 3.11
- **Node.js 20.x LTS（推荐）或 22.x**
  - 验证版本：`node --version`（应显示 v20.x.x 或 v22.x.x）
  - 下载地址：https://nodejs.org/
- FFmpeg 与 ffprobe 已加入 `PATH`（Mock 视频生成与可播放性校验需要）

## 快速开始

### Windows 一键启动

```powershell
cd D:\LyProject\Other\ai-comic-platform
.\setup.ps1
.\build.ps1
```

首次安装和构建后，双击根目录的 `一键启动.cmd`。以后每次双击都会先安全停止
本项目之前启动的进程，再运行数据库迁移并启动新的生产进程，健康检查通过后打开浏览器。

命令行等价操作：

```powershell
cd D:\LyProject\Other\ai-comic-platform
.\start.ps1
# 或在自动化环境中禁止打开浏览器
.\restart.ps1 -NoBrowser

# 停止本项目受控进程
.\stop.ps1
```

## 开发运行

```powershell
cd D:\LyProject\Other\ai-comic-platform
.\start-dev.ps1
```

浏览器访问 `http://127.0.0.1:3000`，运行 `.\stop.ps1` 同时停止前后端。

## 验证

```powershell
cd D:\LyProject\Other\ai-comic-platform
# 已包含后端 ruff/pytest 与前端 lint/test/build/test:e2e
.\check.ps1
```

## 安全说明

本平台为**本地单机使用**设计，后端 API **没有任何鉴权与访问控制**。因此：

- 请勿将后端端口（默认 `127.0.0.1:8012`）暴露到局域网或公网；
- `APP_HOST` 保持默认的 `127.0.0.1`，不要改成 `0.0.0.0`；
- 如需在局域网/公网访问，必须自行在平台前加一层带鉴权的反向代理，并配合
  网络隔离（防火墙白名单 / VPN），不要直接开放端口。

平台已做的默认防护（**不等同于鉴权**，不能替代上述网络隔离）：

- 默认拒绝 Provider 的 `base_url` 指向内网/回环/保留地址，并逐跳校验 30x
  重定向目标，防止无鉴权的「接口配置」被当作内网探测原语；确需连接
  Ollama、ComfyUI 等本机或指定内网服务时，可在「平台设置」页打开
  「允许连接本地/内网 Provider」并按需维护**内网 Host 白名单**，或设置 `APP_PROVIDER_ALLOW_PRIVATE_HOSTS=1`。
- Provider 返回的下载地址与连接测试目标同样做内网拦截，连接测试仅允许
  `GET`/`HEAD` 且不允许关闭 TLS 校验。

## 数据与密钥

- 结构化数据：`workspace/platform.db`
- 项目媒体根目录：在”平台设置”页选择，默认 `workspace/projects/`
- 新建项目：`<项目媒体根目录>/<项目名>/`，同名时自动追加 ` (2)`、` (3)`
- API Key（含 Provider 密钥与 ImgBB 图床 Key）推荐在”接口配置”或”平台设置”页直接填写，平台使用 Windows DPAPI 加密保存，重启后仍可用
- 数据库只保存 API Key 密文，不保存明文；接口列表和详情不会返回明文

### 兼容旧配置

已有旧 Provider 仍兼容从项目 `.env` 读取 `TEXT_API_KEY`、`IMAGE_OPENAI_API_KEY`、
`VIDEO_VOLC_API_KEY` 等环境变量。修改旧 Provider 的 `.env` 后需要重启平台；
密钥不要填写到 Provider 参数或自定义请求头中。

### 项目存储

如需改到其他磁盘，可在”平台设置”页点击”选择目录”，无需重启平台；也可在尚未通过
页面保存设置时使用 `.env` 中的 `APP_PROJECTS_DIR=D:/AIComicProjects` 作为**示例值**。
如不设置 `APP_PROJECTS_DIR`，平台默认使用 `workspace/projects/`，仅在页面保存选择后
才会切换到自定义路径。
请使用专用且较短的项目目录，不要指向磁盘根目录、平台源码或已有资料目录。
新目录只影响之后创建的项目，已有项目继续使用各自原目录，平台不会自动迁移历史素材。

新建”项目1”后会自动创建并分类保存媒体：

```text
workspace/projects/项目1/
├── 角色/
├── 物品/
├── 场景/
└── 第01章-第一章/
    ├── 分镜图/
    └── 分镜视频/
```

## 核心代码结构

- 后端分镜服务：`backend/app/services/shot_service.py`（门面）+ `backend/app/services/shot_parts/`（`crud.py`、`prompts.py`、`extraction.py`、`asset_binding.py`、`review.py`）
- 后端媒体服务：`backend/app/services/media_service.py`（门面）+ `backend/app/services/media_parts/`（`references.py`、`queue.py`、`versions.py`、`handlers.py`）
- 前端工作台与公共组件：`frontend/src/pages/`（含 `writing/`、`shots/`、`custom-shots/` 模块化子文件）、`frontend/src/components/confirm-modal.tsx`、`frontend/src/lib/batch-toast.ts`

## 文档

- [提示词模板说明](backend/app/prompts/templates/README.md) - 素材与分镜提示词模板与渲染规范
- [测试指南](backend/tests/README.md) - 测试环境配置

## 故障排查

### 端口占用

如果启动失败，检查端口占用：

```powershell
# 查看占用端口的进程
netstat -ano | findstr :8012
netstat -ano | findstr :3000

# 结束进程（将 PID 替换为实际值）
taskkill /PID <PID> /F
```

### FFmpeg 未找到

1. 下载 FFmpeg: https://ffmpeg.org/download.html
2. 解压到 `C:\ffmpeg`
3. 添加 `C:\ffmpeg\bin` 到系统 PATH

### 数据库迁移失败

```bash
# 删除数据库重新初始化（会丢失数据）
rm workspace/platform.db

# 重新运行迁移
cd backend
alembic upgrade head
```

## 许可证

见 [LICENSE](LICENSE) 文件。
