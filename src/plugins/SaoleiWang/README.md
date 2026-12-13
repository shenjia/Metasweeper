# SaoleiWang - 扫雷网录像上传插件

链接 [扫雷网（saolei.wang）](https://saolei.wang) 账户；标准模式公平胜局**新收集
BV / 新 PB / 破纪录（3BV/s、STNB）**时，自动把本局 evf 录像原样上传，结果弹窗
回显（上传行为可在插件设置中改为逐次询问）；可选开启**旁观**：每局结束后
自动上传录像供粉丝在线观看（看后销毁不保存），并在游戏主窗口右下角实时显示
旁观人数与名单。

## 使用

1. 在插件管理器中打开「SaoleiWang」标签页，点击 **连接扫雷网账号**。
   - 走**设备授权流**（无需复制粘贴令牌，插件不经手密码）：插件向雷网
     发起授权请求并打开系统浏览器跳到授权页，用户在**雷网自己的页面**
     点「允许」，插件自动轮询拿到 90 天有效期的 Bearer token；
   - 令牌与用户 ID 存放在插件数据目录
     `data/plugin_data/SaoleiWangPlugin/credentials.json`，请勿外传
     （等同于 90 天登录态）。
2. 正常游戏。当一局满足以下全部条件时按触发类型处理
   （本地纪录按「级别 + 3BV」分桶记 Time / 3BV/s / STNB 三维度，
   STNB 公式与雷网 `replay-core.ts` 胜局口径逐项对齐）：
   - 标准模式（mode=0）——无猜等模式雷网暂不收录，不触发；
   - `is_official` 且 `is_fair`（正式、公平：局中没有用空格看概率等辅助）；
   - 初级 / 中级 / 高级（自定义难度不触发）；
   - 胜局。
3. **上传设置**：插件面板内「上传设置」区可直接切换（即时生效并保存），
   也可在「插件列表右键 → 设置…」对话框中调整：
   - 自动上传新BV录像（默认开）：首次完成某 BV 直接上传；
   - 自动上传新PB录像（默认开）：创本 BV 用时最快（Time 维度）直接上传；
   - 自动上传纪录录像（默认开）：创本 BV 的 3BV/s 或 STNB 纪录
     （雷网排行维度）直接上传；
   - 非纪录录像弹窗确认是否上传（默认关）：普通胜局也询问；
   - 上传成功后打开录像页（默认关）：取上传响应的 videoId 直开 `/video/<ID>` 详情页；响应无 ID 时回落站点首页。
   自动开关关闭时回退为弹窗询问。
4. 录像（`GameFinishedEvent.raw_data`，evf4）在后台线程原样上传到
   `/api/public/v1/upload`（multipart，Bearer token 鉴权）。
   站点会做完整校验（大小 ≤500KB、md5 去重、模式、完成度、软件版本、
   签名注册等），失败原因会原样弹出；成功后透传雷网侧 firstBv/pbBv 判定。

## 旁观设置（默认关闭）

面板「旁观设置」区分两个开关，与上面的成绩上传**完全独立**（练习语义）：

- **允许旁观**（默认关）：每局终局（完成 win 或踩雷 fail）后自动把完整
  evf 原样 `POST /api/watch/upload?gameId=<局终微秒时间戳>`
  （octet-stream，Bearer token）。雷网侧重放校验后**暂存围观**：
  在线练习列表 / 旁观 feed 复用网页在线练习同一套机制，粉丝可实时观看；
  **看后销毁不保存**——不入 `video` 表、不参与排行，24 小时轮转、
  每人 ≤20 条；胜局计活跃值（初级 1 / 中级 4 / 高级 10，同 gameId
  重试只计一次）；5 分钟没收到新录像自动从练习列表退场。
  上传全程静默（不打断游戏），失败只记插件日志。
- **显示旁观状态**（默认关）：每 30 秒轮询 `GET /api/watch/list`
  （Bearer token，返回名单「中文名(军衔)」+ 各自已旁观分钟数）。
  有人旁观时经 `PluginOverlayCommand` 在**游戏主窗口右下角**显示
  「N 人旁观」浮层，鼠标悬停浮层可看气泡：旁观者名单与观看时长。
  **首次使用需授权**：插件管理器「设置 → 控制授权配置」中把
  「插件浮层显示」授权给 SaoleiWang（纯显示命令，不影响棋盘与成绩）。

## 本地数据

| 文件 | 内容 |
|------|------|
| `credentials.json` | Bearer token、uid、用户名、过期时间（90 天，过期后重新点连接） |
| `records.json` | `{version: 3, levels: {级别: {BV: {time,3bvs,stnb}}}}`（三维度破纪录判定基线；v2 旧文件自动迁移） |

## 合作方 key（X-Api-Key）

公开端点要求合作方 key：插件发起连接与上传时自动携带。key 在雷网
管理后台创建（明文仅创建时回显一次），**不进仓库**（`api_key.txt`
已 gitignore），按以下优先级读取：

1. 环境变量 `SAOLEIWANG_API_KEY`；
2. 插件包目录 `src/plugins/SaoleiWang/api_key.txt`（打包分发时注入）；
3. 插件数据目录 `data/plugin_data/SaoleiWangPlugin/api_key.txt`
   （用户自行放置，单行文本）。

「来自元扫雷」来源标记走双通道：upload 的 from_site 直接取 key 的
`api_key.id`；授权签发时也会把 app 名写入 `user_token.partner`
（审计与兜底）。

## 设备授权流协议（与雷网 `connect_session` 表对应）

```
插件                                    雷网
 │ POST /api/public/v1/connect/start ──→ 生成高熵 code（只存 sha256）
 │ ←── {code, authorize_url, expires_in, interval}
 │ webbrowser.open(authorize_url)
 │        用户浏览器登录态点「允许」 ────→ status 0→1 + 写 uid
 │ GET /api/public/v1/connect/poll ─────→（每 interval 秒）
 │ ←── {status: pending} …
 │ ←── {status: authorized, token, uid, username, expires_in}
 │（token 明文仅此一次；服务端原子标记已消费，重放得 consumed）
```

注意：破纪录判定基于**本地**纪录。换电脑/清数据后首局胜利会视为「首次
收集」再次弹窗；直接关掉弹窗即可，不影响站点数据（上传响应还会以服务端
结果纠正本地基线漂移）。

## 已知限制

- 授权 90 天过期（`/connect` 页签发口径；过期重新点连接即可）；
- 上传走雷网统一限流：普通用户每 7 天 100 盘、低信任账号 24 小时 5 盘、
  合作方接口按 key 限速（`api_key.rate_per_min`）；
- 同一录像（md5 相同）重复上传会被拒；
- evf 内的「玩家标识」在站点首次上传时会注册为该账号的录像签名，建议把
  元扫雷的玩家标识设为雷网用户名，避免标识被他人先注册导致 403。
