# ai-creative-day

网页试玩平台。Unity、Unreal 接收原工程 ZIP 并由对应构建节点异步构建；Godot 接收开发者在本地导出的 Web 游戏 ZIP，服务端只校验、压缩和发布，不安装也不调用 Godot。只有全部检查通过后，才更新固定试玩链接。

## 首版基线

| 引擎 | 服务端处理路径 | 玩家运行方式 |
|---|---|---|
| Unity 6.3 LTS（`6000.3.x`） | Unity 批处理执行 `BuildPipeline.BuildPlayer`，构建所有启用场景 | 浏览器运行 Web 产物 |
| Godot Web 游戏包 | 校验入口、必需文件和 Wasm 文件头，预压缩后发布；服务端无 Godot 依赖 | 浏览器运行 WebAssembly / WebGL 2 |
| Unreal 5.8.3 | `RunUAT BuildCookRun` 打包 Win64，在构建副本启用 Pixel Streaming 2 | Windows GPU 进程 + WebRTC 串流 |

## 引擎 SDK 包

`packages/engine-sdk` 的包名为 `@ai-creative-day/engine-sdk`。它既提供 Unity/Unreal 构建契约，也提供可直接调用的 Godot Web 游戏包处理能力：`inspectGodotWebPackage`、`verifyGodotWebPackage` 和 `compressWebPackage`。SDK 不导入、不启动 Godot，也没有 Godot npm 依赖。

```ts
import {
  inspectGodotWebPackage,
  verifyGodotWebPackage,
  compressWebPackage,
  type EngineBuildAdapter,
} from "@ai-creative-day/engine-sdk";
```

SDK 使用 npm workspace 管理，可通过 `npm run build:sdk` 独立生成 ESM JavaScript 和类型声明。Node.js 类型仅是开发期依赖，生成的 SDK 运行代码只使用 Node.js 内置模块。

## Godot Web 游戏包

开发者在本地使用 Godot 导出 Web 版本，再将导出目录制成 ZIP。ZIP 根目录或唯一的一层子目录中必须包含：

- `index.html`，且引用 `index.js`
- `index.js`
- `index.wasm`，具有有效的 WebAssembly 文件头
- `index.pck`

建议继续使用 Compatibility 渲染器和单线程 Web 导出。上传 `project.godot` 原工程会返回 `SOURCE_PROJECT_NOT_SUPPORTED`，缺少产物返回 `INVALID_GODOT_WEB_PACKAGE`，无效 Wasm 返回 `INVALID_WASM_BINARY`。服务端不执行 Godot 命令，也不需要导出模板。

## 启动

要求 Node.js 22+。Godot 发布服务仅依赖 Node.js；Unity/Unreal 实际构建节点仍需安装对应引擎、平台模块及 Unreal Win64 编译工具链。

```powershell
npm ci
$env:ADMIN_TOKEN="替换为管理员密钥"
$env:UNITY_PATH="C:\Program Files\Unity\Hub\Editor\6000.3.0f1\Editor\Unity.exe"
$env:UNREAL_UAT_PATH="C:\Program Files\Epic Games\UE_5.8\Engine\Build\BatchFiles\RunUAT.bat"
$env:GAME_ORIGIN="https://games.example.com"
npm run dev
```

生产环境执行 `npm run build` 后使用 `npm start`。`DATA_DIR` 默认为 `data`，`PORT` 默认为 `3000`。应由反向代理提供 HTTPS，并将独立游戏域名转发到本服务。

打开 `/admin` 可上传 ZIP、创建新版本、查看失败阶段和日志。上传 API 仅接受 `Authorization: Bearer <ADMIN_TOKEN>`；管理页中的密钥只保存在当前浏览器会话。

## Unreal GPU 节点

通过 `UNREAL_GPU_NODES_JSON` 配置节点。以下示例假设匹配 UE 5.8 的 Pixel Streaming 2 信令服务已运行：

```powershell
$env:UNREAL_GPU_NODES_JSON='[{"id":"gpu-1","playerUrl":"https://gpu-1.games.example.com/","streamerUrl":"ws://127.0.0.1:8888","readyUrl":"http://127.0.0.1:8080/ready"}]'
```

- `playerUrl`：官方 Pixel Streaming 2 玩家前端地址，应允许被平台玩家页嵌入。
- `streamerUrl`：游戏进程通过 `-PixelStreamingURL` 连接的信令地址。
- `readyUrl`：只有游戏 streamer 已连接并可试玩时才返回 2xx，用于发布前启动检查。
- 节点可选 `signalling.command`、`signalling.args`、`signalling.env`，由服务启动匹配版本的信令进程。
- 默认进程启动器在本地 Windows GPU 节点运行；远程节点可实现同一 `UnrealProcessLauncher` 接口。
- 每节点只分配一个活动会话，满员排队。心跳超时、玩家断开、进程退出都会停止进程并推进队列。

TURN 凭据和 ICE 策略应在匹配版本的 Pixel Streaming 2 信令服务中配置。代码测试不替代站外网络、Symmetric NAT 或 TURN 中继验收。

## 统一管理 API

| 接口 | 用途 |
|---|---|
| `POST /admin/api/projects` | 自动识别并上传 ZIP（Godot 必须为 Web 游戏包） |
| `POST /admin/api/projects/:engine/:projectId/builds` | 上传同引擎的新版本 ZIP |
| `GET /admin/api/projects` | 三引擎工程及固定试玩链接 |
| `GET /admin/api/projects/:engine/:projectId` | 工程详情和构建历史 |
| `GET /admin/api/builds/:engine/:buildId` | 状态、失败阶段和错误码 |
| `GET /admin/api/builds/:engine/:buildId/log` | 完整处理日志 |
| `GET /admin/api/unreal/sessions` | GPU 容量和会话列表 |
| `DELETE /admin/api/unreal/sessions/:sessionId` | 管理员回收会话 |

原有 `/admin/api/godot/*` 接口仍可使用。multipart 文件字段名均为 `file`。

```powershell
curl.exe -H "Authorization: Bearer $env:ADMIN_TOKEN" -F "file=@C:\path\game.zip" http://localhost:3000/admin/api/projects
```

## 试玩入口与存储

- Godot：`/play/godot/:projectId`，重定向到 `/games/godot/:projectId/:buildId/index.html`。
- Unity：`/play/unity/:projectId`，重定向到 `/games/unity/:projectId/:buildId/index.html`。
- Unreal：`/play/unreal/:projectId`，提供开始、排队和心跳页面；会话接口位于 `/api/unreal/*`。
- Web 产物按版本静态发布，提供 Wasm MIME、gzip 预压缩和不可变缓存。
- 上传 ZIP、处理日志、Unreal Win64 包和会话日志均位于私有目录；Unreal 可执行文件不能通过静态 URL 下载。
- 新包校验失败、新构建失败或 Unreal 启动检查失败时，当前试玩指针保持不变。工作节点重启会将未完成任务标记失败，不影响已发布版本。

## 校验与测试

```powershell
npm run typecheck
npm test
npm run build
```

测试覆盖三引擎 ZIP 识别、Godot Web 包与 Wasm 校验、安全解压、Unity/Unreal 命令参数、失败回退、gzip、管理授权、GPU 单会话排队、断开回收及启动失败不发布。

当前没有实际引擎工程或公网 GPU/TURN 环境。Godot 自动化测试使用符合格式的小型 Web 包，不代替真实 Godot 导出游戏的 Chrome/Edge 画面、声音和键鼠验收；Unity/Unreal 真实构建及站外 WebRTC/TURN 验收仍须单独执行。
