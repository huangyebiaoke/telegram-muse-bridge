# telegram-muse-bridge

**把 Muse（Meta 的个人 AI 助理）接进 Telegram。**

架构对标 [wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)
（微信 iLink 版）：长轮询拉消息 → 主人白名单过滤 → pending 队列落盘 →
worker 合并连发、生成回复 → 带幂等键发送。纯 Python 3.10+ 标准库，
零第三方依赖。

Telegram 侧走官方 Bot API：你在 @BotFather 建一个机器人，把 token 交给桥，
Muse 就能在 Telegram 里实时收发消息，也能主动给你推送提醒。

## 在 Muse 里快速部署

把这句话发给你的 Muse：

```
帮我用 https://github.com/huangyebiaoke/telegram-muse-bridge 把 Telegram 接入你
```

它会按仓库根目录的 [`AGENTS.md`](AGENTS.md) 自己完成部署，你只需要
在 @BotFather 建机器人、把 token 通过安全方式交给它，并在绑定窗口内
给机器人发第一条消息。

## 特性

- **官方 Bot API，长轮询** — `getUpdates` 长轮询，延迟秒级；429 按
  `retry_after` 退避，网络错误指数退避
- **主人白名单（代码层强制）** — 只有 `owner.json` 名单内的账号能唤醒
  机器人；名单外消息在 poll 阶段直接丢弃、不入队不唤醒，发信人只记进
  `unknown_senders.json` 待批名单；没绑定时默认拒绝所有人
- **绑定窗口** — 部署时开启 10 分钟窗口，第一个私聊机器人的账号成为
  Owner 并收到欢迎消息；窗口只在部署当场开，不要无人值守
- **主人说了算** — 待批名单里的人想放行，主人在 Telegram 里确认即可
  （agent 发确认选项按钮，点确认后用 `telegram.py approve <user_id>`
  写入白名单）；陌生人自己的消息永远进不了队列，更没法把自己
  "聊进"白名单。删除数据、更新桥代码等要紧事同样在 Telegram 里
  按钮确认，不用绕回主聊天
- **连发消息合并** — 回复发出前复查 pending 队列，有新消息就合并成
  一轮、按最新上下文回，只回一条（worker 契约，见
  `examples/muse-hook/WORKER_PROMPT.md`）
- **发送防重复** — 发送账本按调用方 `--key` 幂等；结果不明（请求发出
  后网络断了）的发送记为 `uncertain`，绝不自动重试——盲目重试等于
  对方收到两条。空正文、以 `--` 开头的正文直接拒绝（防标志滑进正文）
- **入站去重** — 按 `update_id` / `(chat_id, message_id)` 过滤并落盘，
  同一条消息不会被回复两遍；offset 只在队列落盘成功后才提交，崩溃
  只会重投、不会丢消息
- **媒体收发** — 图片/文件/视频 multipart 上传；入站媒体自动下载到
  `data/media/`（20MB 上限，超限标记 failed）；语音条保留音频文件
  路径（不内置转写）
- **引用还原** — 回复引用消息时，队列条目带 `reply_to_text` 原文
- **长消息分段** — 超过 4096 字符自动按段落/空格切分发送
- **确认选项按钮** — `send --option "好" --option "不用"` 发内联键盘
  按钮，用户点一下即可；点击以 `kind=callback` 条目入队，`text` 就是
  选中的选项，worker 当作打字回复处理（标签即 callback_data，限
  64 字节）；陌生人点按钮同样被白名单丢弃
- **自动"正在输入"** — 消息一落队 poll 就自动点亮 typing，worker
  组织回复期间刷新（Telegram 无 stop，约 5 秒自动熄灭）
- **主动推送** — `proactive` 直接推给 Owner
- **告警闭环** — hook 对 401（token 失效）、持续轮询失败（≥10 分钟）
  发告警唤醒（每小时至多一次），恢复后报平安
- **health 自检** — token 是否就位、绑定状态、队列积压、最近轮询错误，
  退出码 0/1/2 可直接接监控；`--offline` 跳过在线探活
- **token 不落日志** — token 只从环境变量或 `data/token`（chmod 600）
  读取，错误信息和 URL 里一律打码

## 架构

```
Telegram ──> Bot API ──getUpdates 长轮询──> telegram.py poll
                                                │ 白名单过滤、去重、落盘
                                                ▼
                                        pending 队列 ──> worker (Muse)
                                                │ 合并连发、生成回复
                                                ▼
                                        telegram.py send ──> Telegram
主动推送：任意程序 ──> telegram.py proactive ──> Owner
```

两种驱动二选一：

| 方式 | 适合 | 入口 |
| --- | --- | --- |
| Muse hook | Muse 运行时（生产推荐） | `examples/muse-hook/telegram-watch.sh` |
| 独立守护进程 | 任何服务器/VPS（只拉消息落盘） | `telegram.py daemon` |

注意：`daemon` 只负责轮询落盘，不回消息；回复由 worker 完成。
hook 与 daemon 不要同时跑（会抢同一批更新）。

## 快速开始

```bash
# 1. 在 Telegram 里找 @BotFather，/newbot 建机器人，拿到 token
# 2. 把 token 放好（二选一，文件方式注意权限）
export TELEGRAM_BOT_TOKEN='<token>'
# 或：mkdir -p data && printf %s '<token>' > data/token && chmod 600 data/token

export TELEGRAM_BRIDGE_DATA_DIR=~/telegram-bridge-data
export TELEGRAM_HOOK_STATE_DIR=~/hooks/state

# 3. 绑定主人（必需）：开启 10 分钟窗口，然后给机器人发任意一条私聊消息
python3 telegram.py bind --delete-webhook

# 4. 起轮询
python3 telegram.py poll            # 拉一轮
python3 telegram.py daemon          # 或常驻轮询落盘

# 5. 发消息 / 主动推送
printf %s '你好' | python3 telegram.py send <chat_id> - --key test-1
printf %s '提醒：开会了' | python3 telegram.py proactive --key remind-1
```

命令速查：

```bash
python3 telegram.py bind [--window 600] [--delete-webhook]  # 绑定主人
python3 telegram.py poll [--timeout 25]                     # 拉一轮（JSON 摘要）
python3 telegram.py daemon                                  # 常驻轮询
python3 telegram.py send <chat_id> - --key K                # 发文本（stdin）
python3 telegram.py send-photo <chat_id> <路径> [--key K]   # 发图片
python3 telegram.py send-file <chat_id> <路径> [--key K]    # 发文件
python3 telegram.py send-video <chat_id> <路径> [--key K]   # 发视频
python3 telegram.py typing <chat_id> start|stop             # 正在输入
python3 telegram.py proactive - --key K                     # 主动推送给 Owner
python3 telegram.py fetch-media                             # 补下载队列里的媒体
python3 telegram.py health [--offline]                      # 自检（退出码 0/1/2）
python3 telegram.py approve <user_id>                       # 放行待批发信人（主人确认后）
python3 telegram.py unknown                                 # 列待批名单
python3 telegram.py append-chatlog                          # 追加对话记录（stdin）
python3 telegram.py stats                                   # 本地快照（不联网）
```

环境变量：

| 变量 | 说明 | 默认 |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | bot token（优先于 token 文件） | — |
| `TELEGRAM_BRIDGE_DATA_DIR` | 数据目录（owner/账本/媒体/token 文件） | `./data` |
| `TELEGRAM_HOOK_STATE_DIR` | pending 队列目录 | 同数据目录 |
| `TELEGRAM_MEDIA_MAX_BYTES` | 入站媒体下载上限 | 20MB |

数据目录必须落在 VM 替换后仍保留的位置（例如 home 目录下）：
发送账本、去重历史、pending 队列都在里面，丢了它们就丢了防重复能力。

## 已知限制（先说丑话）

- **只能收到发给机器人的消息** — 看不到你的其他 Telegram 聊天、
  联系人；Bot API 里没有这些端点。群里默认还有隐私模式，机器人只能
  看到命令和 @ 它的消息（可在 BotFather 里关，但本桥按私聊设计）。
- **入站媒体 20MB 上限** — Bot API `getFile` 的官方限制，超限文件
  标记 `failed`，不会下载。
- **语音不转写** — 语音条保存为 .ogg 文件路径，转写交给 worker 的
  其他工具。
- **typing 没有 stop** — Telegram 的指示约 5 秒自动熄灭，长回复需
  周期性刷新。
- **send 不校验收件人** — 本地 CLI 调用者即被信任主体（须持有本机
  shell 与 token），`send`/`proactive` 不做收件人白名单校验；不要把
  这些命令暴露给非本地调用方。
- **token 泄露等于机器人被接管** — token 等同密码：只进环境变量或
  chmod 600 的文件，永远不要提交、不要发到聊天里；泄露了去
  BotFather `/revoke` 换新的。

## 安全说明

`data/token` 是**登录凭证**，等同于密码：只留在本地，已写进
`.gitignore`，**永远不要提交、不要分享**。聊天记录、待批名单同理。

**主人白名单（代码层强制）**：`data/owner.json` 的 `owner_ids` 是唯一
能唤醒机器人的发信人名单（`owner_id` 是主号，主动推送发给它）。
名单外的消息在 poll 阶段就被丢弃：不入队、不唤醒、媒体不下载；
发信人的 ID 只会记进 `data/unknown_senders.json` 待你人工确认添加。
没配 `owner.json` 时**默认拒绝所有人**，先用 `bind` 完成绑定。
绑定窗口只在部署时当场开启、限时 10 分钟——不要无人值守地开着窗口。

## 测试

```bash
python3 -m unittest discover -s tests -v   # 全离线，mock HTTP
```

## License

MIT
