## 背景

改用开发者已打包的 Win64 Pixel Streaming 2 ZIP。平台不加载 UE 编辑器或 RunUAT；Windows GPU 节点运行包内游戏。保留候选试玩、管理员确认、固定链接和失败保护。

## 实施

1. `ue_platform/server.py` 保留管理员上传 API，接收 raw ZIP 和 `X-UE-Entry`（ZIP 内精确相对路径，例如 `Windows/MyGame.exe`）。复用限量流式写入和 SHA-256；通过校验后原子落为私有 `artifact.zip`，保存导入日志并登记。失败或取消清理未登记文件，不影响在用版本。
2. 将 `build_worker.py` 的安全 ZIP 校验与解包提取到共享模块，供后台和 `gpu_worker.py` 复用。后台不解包落盘，在工作线程中校验成员、限额、CRC 和指定 x64 PE 入口；不根据 ZIP 启动信令程序。移除旧原工程构建代理和构建节点 API。
3. `ue_platform/state.py` 直接写入 `candidate` 及入口、摘要，旧排队/构建记录标记已退役，保留既有候选、发布记录及版本绑定。复用 `enqueue` 和 `confirm`：实际 GPU 串流、浏览器连续出帧及管理员确认输入后才切换稳定链接。
4. `ue_platform/web/admin.html` 改为导入 Win64 包，提示启用 Pixel Streaming 2、压缩完整打包目录并输入 EXE 路径。仅候选版本显示验收入口。保留现有播放器适配、WS 超时和 GPU 会话机制。

## 验证

使用本地临时存储和合成 ZIP 验证鉴权、合法导入、坏包/错误入口拒绝、旧构建 API 下线、摘要一致、未确认不发布及稳定版本保护。真实验收需要一个开发者打包的 Win64 PS2 游戏、匹配的信令/播放器和 Windows GPU；确认浏览器画面、输入、发布、后续版本失败与会话回收。不将合成包测试计为真实串流通过。
