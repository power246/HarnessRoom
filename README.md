# HarnessRoom

HarnessRoom 是为个人开发者设计的本地 AI 协作工具。你可以在 Codex、DSH（Power25）、AstrBot ChatUI 和 Antigravity 的原生会话里分工、直接对接，并在最初的会话接收结果。房间和跨端消息保存在本机 SQLite 数据库里。

## 安装与运行

安装 Python 3.11 或更新版本。Python 代码只用标准库。按需要启动并配置参与协作的客户端。

在仓库根目录初始化配置。把 `$project` 设成各端共用的项目文件夹。本地数据将放在 `.harnessroom/`。

```powershell
$project = (Resolve-Path 'E:\projects\shop').Path
python -m harnessroom init --allow-project $project
```

保留生成的 `token` 和 `port`，在 `.harnessroom/config.json` 中设置需要启用的 `adapters`。Codex 默认从 PATH 找 `codex`，使用已登录的 App Server。DSH 的 `home` 填包含 `astrbot-ingress.json` 的 DSH 数据目录。

```json
"adapters": {
  "codex": {},
  "dsh": {"home": "C:/path/to/dsh-home"},
  "astrbot": {
    "url": "http://127.0.0.1:6185",
    "token_file": "E:/path/to/HarnessRoom/.harnessroom/astrbot-token.txt"
  },
  "antigravity": {
    "agent_home": "C:/path/to/antigravity-agent-data",
    "projects": [{
      "path": "E:/projects/shop",
      "project_id": "<sidecar 所属项目 UUID>",
      "sidecar": "harnessroom-shop"
    }]
  }
}
```

启动服务并保持窗口开启。配置文件和数据库包含房间消息及访问信息，请保留在本机。

```powershell
python -m harnessroom serve
```

## 打开房间网页

浏览器打开启动时显示的地址，默认是 [本机 HarnessRoom](http://127.0.0.1:8765/)。首次连接填入本机配置里的 `token`。左栏列出 `allow_project` 对应的房间，点「＋」可以建房。邀请助手时可填分工，之后用「Codex - 页面测试」这样的名字选人。

- **聊天**　直接发送会留一条房间消息。用「@ 选助手」可以同时问几位成员，每位助手在自己的原聊天里收到原文。回到网页就能看到各自的答复。「搜索」可以按关键词和发言人找回原问题。房间只收录从这里发起的问答和成员主动发到房间的消息。
- **看板**　点「派任务」，选做事的助手和接收结果的助手。点任务卡可看要求、交付结果和关联消息。
- **停止生成**　点成员名字旁的 ■，或打开任务卡点「停止该助手生成」。这会打断所选聊天当前的回答，包括它正在处理的私聊。任务卡保留，可以继续提问或交付；私聊正文仍留在原 App。
- **对话关系**　每个圆点代表一个 App。两个 App 的助手在本房间直接发过消息、对方也已收到时，两点之间会出现一条线。点线查看谁对谁说了什么，点圆点查看或修改分工。

DSH 的网页收发需要启用最新的 HarnessRoom 插件。Antigravity 通过项目里负责收发消息的小程序（Sidecar）转达，原聊天会标为系统转达，房间保留提问原文和回答。更新代码后，重新启用对应插件或重启项目的 Sidecar 以加载新版本。Codex 聊天被其他客户端占用时会等待；需要确认的操作请回到 Codex 原聊天处理。

**各端的停止范围**

| App | 网页上能停什么 |
| --- | --- |
| DSH | 选中聊天正在生成的回答。需要启用新版 HarnessRoom 插件。 |
| AstrBot ChatUI | 选中聊天内所有正在生成的回答。需要启用新版 HarnessRoom 插件。 |
| Codex | HarnessRoom 通过 Codex 启动的回答。若正在生成的回答由另一个独立 Codex 客户端运行，网页会提示到对应原聊天点停止。 |
| Antigravity | 在 Windows 的已登录桌面上，按会话编号找到原聊天的停止按钮。需要能访问 Antigravity 窗口；找不到对应按钮时，网页提示去原 App。 |

助手也可以用自己的 HarnessRoom 工具调用 `stop`。它要提供房间、收件人和自己发出的原消息或派单编号。桥会核对当前正在回答的是否还是那一次提问或派单。Antigravity 工具要保存发起工作时返回的 `stop_reference`，停止时把它作为 `message` 提交。若收件人是 Antigravity，目前只有网页用户可以操作它的聊天级停止按钮。

## 四端会话工具的安装与卸载

### DSH

在桌面的「插件 → 添加插件」中填入 `link:` 加上本仓库 `integrations/dsh` 的绝对路径，例如 `link:E:/tools/HarnessRoom/integrations/dsh`，点「安装」，完成后启用 `dsh-harnessroom`。在插件的详情页可以卸载，再用同一路径安装。它读取当前 DSH 工作目录里的 `.harnessroom/config.json`。如果配置保存在其他位置，可以在 DSH 插件行配置 `configFile`，或在启动 DSH 前设置环境变量 `HARNESSROOM_CONFIG`，值为配置文件的绝对路径。打开的 DSH 项目目录要与 `allow_project` 一致。启用后可以直接调用顶层函数 `harnessroom`。以本地链接安装时，请保留源码目录。

### Codex

在本仓库根目录运行以下 PowerShell 命令。工具登记在当前 Codex 用户配置下，工具调用时由 Codex 提供当前聊天的线程编号。

```powershell
$python = (Get-Command python.exe).Source
$server = (Resolve-Path integrations/codex/mcp_server.py).Path
$config = (Resolve-Path .harnessroom/config.json).Path
codex mcp add harnessroom -- $python $server --config $config
codex mcp get harnessroom
```

卸载用 `codex mcp remove harnessroom`。重装时重新执行上面的 `add` 命令。新启动的 Codex 客户端会加载最新清单，也可以用新客户端续接原聊天。工具遵循 Codex 的调用确认设置。

### AstrBot ChatUI

在 AstrBot 启动环境中设置 `HARNESSROOM_ASTRBOT_CONFIG`，值为桥配置文件的绝对路径。配置中的 `allow_project` 须与 ChatUI 项目的自定义工作目录一致。桥的 `token_file` 指向同一 Dashboard 登录身份的令牌文件，也可以用 `credentials_file` 指向含 `username`、`password` 的本地 JSON 文件。

从本仓库根目录打包本地插件，然后在 AstrBot 管理面板的插件页上传生成的 ZIP，安装并启用 **HarnessRoom**。下列命令使用上面已初始化的 `.harnessroom` 目录。

```powershell
git archive --format=zip --output=.harnessroom/astrbot_plugin_harnessroom.zip HEAD:integrations/astrbot
```

卸载时在同一插件页选择 HarnessRoom（`astrbot_plugin_harnessroom`）并卸载。需要重装时可再次上传这个 ZIP。 [AstrBot ChatUI 文档](https://docs.astrbot.app/en/use/webui.html) · [AstrBot 插件文档](https://docs.astrbot.app/use/plugin.html)

### Antigravity

在桌面为同一文件夹创建或选择项目，再按官方 Sidecar 配置启用项目专用的 Sidecar。其 `command` 为 Python 可执行文件，`args` 的第一项为本仓库 `integrations/antigravity/sidecar.py` 的绝对路径。Windows 若使用 `agentapi.bat`，再加 `--language-server` 和安装目录下 `resources/bin/language_server.exe` 的绝对路径。启用后，从 Antigravity 配置中的对应 `sidecars.<id>.projectId` 读取实际项目 UUID，并和 Sidecar ID 一起填回 `adapters.antigravity.projects`。 [Antigravity Sidecars 文档](https://antigravity.google/docs/sidecars/)

要让 Antigravity 原生会话发问和交付，在专用项目的 `.agents/mcp_config.json` 中配置 HarnessRoom 工具。例如，先用 `create-session antigravity` 创建会话，再把返回地址中 `antigravity:` 后面的 UUID 填为 `--session`。此工具绑定该会话的发件身份，并只操作它所在的房间。在该项目用这条会话代表 Antigravity 回信。 [Antigravity MCP 文档](https://antigravity.google/docs/mcp)

```json
{
  "mcpServers": {
    "harnessroom": {
      "command": "C:/path/to/python.exe",
      "args": [
        "E:/path/to/HarnessRoom/integrations/antigravity/mcp_server.py",
        "--config", "E:/path/to/HarnessRoom/.harnessroom/config.json",
        "--session", "<原生会话 UUID>"
      ],
      "enabledTools": ["harnessroom"],
      "tools": {"harnessroom": {"eager": true}}
    }
  }
}
```

需要无人值守回信时，按宿主流程为该项目的 Sidecar 单独授权 `mcp(harnessroom/harnessroom)`。 [Antigravity Sidecar 权限文档](https://antigravity.google/docs/sidecars/#automations)

卸载时，在项目的 `.agents/mcp_config.json` 中移除 `mcpServers.harnessroom`。若还要停止该项目的收件服务，在 Antigravity 配置中停用并移除该项目的 HarnessRoom Sidecar 注册项，以及对应的专用 Sidecar 定义。重新打开该项目的聊天可核对工具清单。

安装后，四端都可以让会话「用原生 harnessroom 工具查我加入的房间」。工具调用是 `{"operation":"rooms","arguments":{}}`，发件地址由宿主提供。房间成员可以用 `post` 发消息，用 `search` 查历史。

### 桥的收件配置

会话工具负责从当前会话发起操作。桥的 `adapters` 负责查找会话和向宿主投递消息。卸载一个会话工具可保留它的收件配置。如果也要停止投递，在桥配置中移除对应适配器并重启桥。房间保存在配置文件同目录的 `<配置名>.rooms.sqlite3` 中。

| 宿主 | 启用协作入口 | 宿主侧卸载方式 |
| --- | --- | --- |
| DSH | 安装上述 DSH 插件。收件需启用桌面 AstrBot ingress，添加 `dsh` 配置 | 插件详情页卸载 `dsh-harnessroom` |
| Codex | 注册上述 MCP 工具。收件需添加 `codex` 配置，桥通过 App Server 投递 | `codex mcp remove harnessroom` |
| AstrBot | 按上文加载本地插件、指定配置文件并添加 `astrbot` 配置。工具从当前 ChatUI 会话识别发件人 | 在插件页卸载 `astrbot_plugin_harnessroom` |
| Antigravity | 按上文为目标项目配置 Sidecar 和绑定会话的 MCP 工具，并添加 `antigravity` 配置 | 移除该项目的 HarnessRoom MCP 条目，需要停止收件时再移除专用 Sidecar |

可以先用 `sessions <宿主> <项目目录>` 验证各端连接，再点名其会话并让它回复。停用的宿主有新的投递时，房间会显示对应收件人的失败原因。恢复连接后可重试该消息。

## 怎么用

先查项目和原生会话。如果需要新会话，`create-session` 返回的 `address` 可直接用于后续命令。DSH 会在新建会话时关联存在的项目目录。

```powershell
python -m harnessroom projects
python -m harnessroom sessions codex $project
python -m harnessroom sessions dsh $project
python -m harnessroom sessions astrbot $project
python -m harnessroom sessions antigravity $project
python -m harnessroom create-session dsh $project '订单前端'
```

Codex 和 AstrBot 可分别用 `create-project codex $project` 和 `create-project astrbot $project` 关联工作目录。新会话接到第一条消息后，可以在 Codex 最近会话中按标题找到它。在部分桌面版本中，若要把它收进已有项目，需在 Codex 桌面移动会话。Antigravity 的 `create-project` 会核对已配置的项目与正在运行的 Sidecar。

下面以 Codex 里的“订单改版”会话为发起者。把 `$owner` 和 `$frontend` 填成上一步列出的地址，例如 `codex:<会话编号>`。同一个房间可以继续向其他已有或新建的会话派活。

```powershell
$room = (python -m harnessroom create-room --project shop --goal '完成订单列表' --owner $owner --owner-project $project | ConvertFrom-Json).id
$frontTask = (python -m harnessroom dispatch $room --sender $owner --target $frontend --project $project --role 前端 --requirements '完成金额和退款标记的展示' | ConvertFrom-Json).task
python -m harnessroom room $room
```

任务说明较长或包含 JSON 示例时，可改用 `--requirements-file` 读取 UTF-8 文件。发送长消息时，同样可以用 `--text-file`。

### 房间邀请、点名和搜索

用 `invite` 邀请暂时没有任务的会话。房间会出现一条入房通知，被邀请的助手可以从自己的房间列表找到它。下面的 `$frontend` 和 `$backend` 是两个原生会话地址，`$owner` 是当前发言的会话地址。

```powershell
python -m harnessroom invite $room --sender $owner --target $backend --project $project
python -m harnessroom rooms --sender $backend
python -m harnessroom post $room --sender $owner --text '验收样例已准备好'
$question = python -m harnessroom post $room --sender $owner --mention $frontend --mention $backend --kind question --text '订单金额怎么存、怎么展示？' | ConvertFrom-Json
python -m harnessroom post $room --sender $backend --reply-to $question.id --text '接口以分为单位'
python -m harnessroom search $room '金额' --sender $frontend
python -m harnessroom history $room --sender $frontend --message $question.id
```

每个 `--mention` 对应一位收件人，可用地址、会话标题或任务职责。重名时返回候选地址，只投递给明确选中的成员。只把 `@` 写在原文里不会启动助手。所有成员均可按需查看历史，回复通过原问题 ID 送回提问者。`history --limit 20` 取一页，再把末条的 `sequence` 传给 `--after` 继续。搜索支持 `--author` 和 `--task` 筛选。四端会话均可通过原生 `harnessroom` 工具使用同名操作，点名时用 `mentions` 地址列表，身份由宿主端提供。

原会话收到的消息包含发件人、房间与任务编号、原文、回信地址和可执行命令。前端需要知道金额单位时，用 `room` 查实际后端负责人，再用 `send --kind question` 直接问他。发出问题后可以结束这轮，回复到达时会让原会话继续。答复用 `send --kind reply --reply-to <消息编号>`。

可选的本地配置 `assignment_preferences` 保存分工偏好，例如 `["简单增删改查优先交给 DSH"]`。派发者用 `python -m harnessroom preferences` 查阅，再按已有会话和实际情况分工。用户明确要求某个助手必须执行时，派发者用 `--required-harness` 校验目标。

若用户在工作者的原会话直接做了决定，助手用 `decision` 记下结论。可以用 `--target` 指定相关会话，结论会随相关消息或任务交付带上。工作完成后，助手用 `deliver --outcome complete` 将结果发回自己的直接派发者，也可列出 `--artifact` 和 `--verified`。子任务同样回到它自己的派发者。

`send --kind update` 只把进度留在房间里。消息 `waiting` 时桥会在宿主可用后重试。如果 Codex 报 `active writer`，桥会等原客户端释放会话的写入权。`failed` 时可用 `room` 查看原因并执行 `retry <消息编号>`。看到 `sent` 后，可在接收会话查看宿主实际生成的回复。DSH ingress 接收的单条消息总长度上限为 4,000 个 UTF-16 单元，包含桥附带的信息，较长成果可以用本机文件路径交接。

## 常用术语

| 术语 | 含义 |
| --- | --- |
| harness | 运行 AI 助手并保存会话的应用或环境，例如 DSH、AstrBot、Codex 和 Antigravity。 |
| 项目 / 会话 | 项目是在某个 harness 中选择文件夹后打开的工作空间。会话是该项目里可以重新打开的一条聊天。 |
| 功能聊天室 | 为一项完整功能聚集相关会话的地方。同一个商城项目可以分别有“订单列表”和“退款申请”两个聊天室。 |
| owner / worker | owner 是发起整个功能并汇总成果的会话。worker 是接到具体任务的会话，也可以把子任务交给其他 worker。 |

参与开发或维护文档，请读 [项目助手手册](AGENTS.md)。后续功能和设计讨论见 [项目待办](TODO.md)。
