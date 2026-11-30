# HarnessRoom

HarnessRoom 是为个人开发者设计的本地 AI 协作工具。你可以在 Codex、DSH（Power25）、AstrBot ChatUI 和 Antigravity 的原生会话里分工、直接对接，并在最初的会话接收结果。房间和跨端消息保存在本机 SQLite 数据库里。

## 安装与运行

安装 Python 3.11 或更新版本。Python 代码只用标准库。按需要启动并配置参与协作的客户端。

在仓库根目录初始化配置。把 `$project` 设成第一个项目的文件夹。也可以只运行 `python -m harnessroom init`，启动后在网页添加项目。本地数据将放在 `.harnessroom/`。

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

浏览器打开启动时显示的地址，默认是 [本机 HarnessRoom](http://127.0.0.1:8765/)。首次连接填入本机配置里的 `token`。在左栏「项目」中切换文件夹，点房间旁的「＋」建房。邀请助手时可填分工，之后用「Codex - 页面测试」这样的名字选人。

- **添加项目**　在左栏的项目下拉框点「＋ 添加项目」，填入本机已有文件夹的完整路径，勾选需要连接的 App。同一文件夹重复添加会打开原来的项目，同名项目会显示完整路径。每个标签页可以单独选项目。
- **新建聊天**　建房或邀请时选 App，再选「新建聊天」并填写名称。服务在原 App 创建聊天、按项目文件夹归组，并记录原聊天编号。连接中断后，保留已经取得的编号供重试。
- **已有聊天归组**　打开「项目设置 → 选择已有聊天归组」，选 App、搜索聊天名称，再点「帮我归组」。默认查找所有已登记的项目，也可以先按文件夹筛选。服务重新读取原聊天的实际文件夹，找到匹配项目后尝试归组。浏览列表、切换项目和邀请入房都保留已有聊天的位置。
- **连接原 App**　在「项目设置」逐端连接或重新检查。有几个原项目使用同一个目录时，选择需要的那一个。Antigravity 要在对应桌面项目中启用 HarnessRoom 的收发程序（Sidecar）。一端离线时仍可使用其他端。
- **聊天**　直接发送会留一条房间消息。用「@ 选助手」可以同时问几位成员，每位助手在自己的原聊天里收到原文。回到网页就能看到各自的答复。「搜索」可以按关键词和发言人找回原问题。房间只收录从这里发起的问答和成员主动发到房间的消息。
- **看板**　点「派任务」，选做事的助手和接收结果的助手。点任务卡可看要求、交付结果和关联消息。
- **停止生成**　点成员名字旁的 ■，或打开任务卡点「停止该助手生成」。这会打断所选聊天当前的回答，包括它正在处理的私聊。任务卡保留，可以继续提问或交付；私聊正文仍留在原 App。
- **对话关系**　每个圆点代表一个 App。两个 App 的助手在本房间直接发过消息、对方也已收到时，两点之间会出现一条线。点线查看谁对谁说了什么，点圆点查看或修改分工。

DSH 的网页收发需要启用最新的 HarnessRoom 插件。Antigravity 通过项目里负责收发消息的小程序（Sidecar）转达，原聊天会标为系统转达，房间保留提问原文和回答。更新代码后，重新启用对应插件或重启项目的 Sidecar 以加载新版本。Codex 聊天被其他客户端占用时会等待；需要确认的操作请回到 Codex 原聊天处理。

**回到原 App 找聊天**

| App | 可以从哪里打开 |
| --- | --- |
| DSH | 展开对应工作区。刚建的空聊天可能要发出第一条消息才出现在侧栏。 |
| AstrBot | 展开 ChatUI 的项目，点击原聊天名称。 |
| Codex | 新聊天先交给 Codex 的项目接口。桌面仅在「最近」显示时，点网页的「帮我归组」。Windows 上会查找原聊天、核对项目文件夹并点击桌面的「移至项目」，随后检查目标列表。空聊天可以先发一条消息。同名聊天无法唯一辨认时，先在原 App 改名。 |
| Antigravity | 展开已启用 Sidecar 的桌面项目。网页会核对项目的原生聊天清单。登记、查找和归组已有聊天都不发起生成。 |

Codex 首次打开文件夹可能询问是否信任。需要让本机以后代点时，在桥配置的 `adapters.codex` 中设置 `"trust_group_folder": true` 并重启服务。仅当你已点「帮我归组」，并且信任提示中的实际目录与目标匹配时才会确认。原 App 隐藏项目路径或需要其他权限时，页面会给出下一步。

**各端的停止范围**

| App | 网页上能停什么 |
| --- | --- |
| DSH | 选中聊天正在生成的回答。需要启用新版 HarnessRoom 插件。 |
| AstrBot ChatUI | 选中聊天内所有正在生成的回答。需要启用新版 HarnessRoom 插件。 |
| Codex | HarnessRoom 通过 Codex 启动的回答。若正在生成的回答由另一个独立 Codex 客户端运行，网页会提示到对应原聊天点停止。 |
| Antigravity | 在 Windows 的已登录桌面上，按会话编号找到原聊天的停止按钮。需要能访问 Antigravity 窗口；找不到对应按钮时，网页提示去原 App。 |

助手也可以用自己的 HarnessRoom 工具调用 `stop`。它要提供房间、收件人和自己发出的原消息或派单编号。桥会核对当前正在回答的是否还是那一次提问或派单。Antigravity 工具要保存发起工作时返回的 `stop_reference`，停止时把它作为 `message` 提交。若收件人是 Antigravity，目前只有网页用户可以操作它的聊天级停止按钮。

### 只给一次目标，自动派活

在只有一位助手的房间里打开「看板 → 安排任务」，填入目标并点「开始安排」。协调助手会自己拆任务、选 App、复用或新建当前项目的聊天，并把接单者邀请进房。看板显示每项由谁接、还在等什么。点任务能看选人理由、前置成果和交付记录，尚未派出的任务可以调整。

例如要一份活动对账单，实收和退款可以分别交给两条聊天同时算。两份结果都正式交回后，负责核算的聊天才会收到两份金额和验算说明。最后由最初的协调聊天写出汇总，看板也会显示。关掉网页后，本机桥继续安排后续任务。

从原 App 发起时，告诉助手“用 HarnessRoom 安排这个目标”，它可以用 `arrange` 提交房间和目标，用 `plan` 查进度。自动拆分需要协调聊天已安装新版 HarnessRoom 工具。指定“必须 DSH”允许新开 DSH 聊天，指定某一条聊天时会等它空出。已送达但还没交回结果的任务会保留负责人。

### 交文件和合代码

普通文件写好后，发件助手把本机完整路径填入 `deliver.artifacts`。下一位助手会从派单里拿到路径，用自己的文件工具打开。任务卡可以复制路径。文件移动后要重新交位置，想同时保留两个版本时请分别命名。

多人改同一个 Git 项目时，先在网页登记仓库的根目录。打开「看板 → 安排任务」，在「合入本地分支」选一个已有分支，并在总目标里写清怎样算通过。例如“退款状态和 CSV 导出可以同时做，最后用一笔退款订单实际导出并核对金额”。从原生会话安排时可用 `arrange` 的 `branch` 指定同一选项。

1. 每个写代码的任务收到独立工作目录。助手在派单给出的目录修改，交付时用 `files` 列出具体文件，也可以自行完成本地提交。任务详情可查看提交编号和代码差异。
2. 如果 Git 发现冲突，看板会出现「处理合并冲突」。负责的助手拿到冲突文件、双方改动和要求。解决后才把合好的版本派给验收聊天。产品规则不清楚时，助手可报告受阻，你可以补充决定并重新安排。合入前还要修改已交付的代码时，点对应任务的「补交新版」，受影响的后续工作会重新执行。
3. 验收助手核对实际功能，在 `verified` 写观察结果，在 `revision` 填受检提交。报告功能失败会派回修复并重新验收。通过后桥自动把这一版合入选定的**本地**分支；推送 GitHub 等你另外提出。

期间目标分支若有新提交，会重新合并并验收。若目标分支在某个目录已检出且有个人草稿，看板会列出改动，等你处理后再继续。任务目录保留在项目的 `.harnessroom-work/`，其中的文件仍可用原路径打开。

## 四端会话工具的安装与卸载

### DSH

在桌面的「插件 → 添加插件」中填入 `link:` 加上本仓库 `integrations/dsh` 的绝对路径，例如 `link:E:/tools/HarnessRoom/integrations/dsh`，点「安装」，完成后启用 `dsh-harnessroom`。在插件的详情页可以卸载，再用同一路径安装。它读取当前 DSH 工作目录里的 `.harnessroom/config.json`。如果配置保存在其他位置，可以在 DSH 插件行配置 `configFile`，或在启动 DSH 前设置环境变量 `HARNESSROOM_CONFIG`，值为配置文件的绝对路径。多项目使用同一个桥配置，将每个要用的 DSH 工作目录登记到网页。启用后可以直接调用顶层函数 `harnessroom`。以本地链接安装时，请保留源码目录。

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

在 AstrBot 启动环境中设置 `HARNESSROOM_ASTRBOT_CONFIG`，值为桥配置文件的绝对路径。在网页登记 ChatUI 项目的自定义工作目录。桥的 `token_file` 指向同一 Dashboard 登录身份的令牌文件，也可以用 `credentials_file` 指向含 `username`、`password` 的本地 JSON 文件。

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

自动计划发到 Antigravity 时，收件聊天会取得仅适用于本次派单或汇总的 `turn_key`，用它调用原生工具即可按这次实际收件身份交付。项目工具仍须安装并启用。更新后在原 App 刷新工具清单。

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
