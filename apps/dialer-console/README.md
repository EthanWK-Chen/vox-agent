# 拨号与字幕控制台（dialer-console）

拨号与字幕控制台使用 Vite、React、TypeScript、Mantine 与 LiveKit Client SDK。点击“模拟外呼”后，控制台获取麦克风并调用 `POST /api/calls/start`，使用返回的凭证加入 LiveKit 房间。

## 本地启动

使用 Node.js 22.12+ 和 npm，在仓库根目录执行以下命令。也可以用 `make dialer-console` 启动已安装依赖的控制台。

```powershell
npm --prefix apps/dialer-console ci
npm --prefix apps/dialer-console run dev
```

打开 `http://127.0.0.1:5173`。Vite 将 `/api` 请求转发到 `http://127.0.0.1:8080`，浏览器使用 `call-control` 返回的 `livekitUrl` 直连 LiveKit。完整启动顺序见[根 README 的四端联调](../../README.md#四端联调)。当前分支可联调入房、静音和挂断，开场白、双向字幕和语音打断需要 Issue #3 的 Worker 运行。

## 通话操作

- 展开“话术设置”可临时输入开场问候语和系统提示词，留空字段使用服务端默认值。
- 点击“模拟外呼”并授权麦克风后，通话开始计时。通话中可以静音或恢复麦克风上行，连接中或通话中均可挂断。
- 若浏览器阻止远端语音自动播放，点击“播放远端语音”。实时字幕按发送方分左右显示，同一片段随流式结果更新。
- 如果麦克风授权失败，请检查浏览器站点权限。如果通话控制请求失败，请确认 `call-control` 在 `127.0.0.1:8080` 监听。

运行 `npm --prefix apps/dialer-console run build` 进行 TypeScript 检查和生产构建，产物位于 `apps/dialer-console/dist/`。部署静态产物时，需要在同一站点转发 `/api`，并使用 HTTPS 或本机地址以启用浏览器麦克风。
