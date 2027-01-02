# Changelog

版本号遵循 semver；宿主按 tag 更新（安装方式见 README「安装」）。

## v0.32.1 — 2027-01-02

- 很久没用的对话，本机会话文件已被 CLI 清理时不再报错：自动新开会话，带上这个对话保存的文字记录接着回答，并在回答里注明。图片和工具调用过程不在记录里
- 报错里去掉与失败无关的 `claude.ai connectors are disabled` 提示

## v0.32.0 — 2026-12-30

- 「桌面端」打开会话更快：先只取最近一小段，往上滚再加载更早的；看过的会话再点开立即显示，只补新内容；切换项目不再先等会话列表
- 「桌面端」里选的型号和思考深度按会话记在 worker 所在的电脑上，刷新、换设备都还在；在桌面端改了该会话的型号后，以桌面端的为准
- 型号菜单默认列出「固定版本」（当前一代的具体版本，经本机 CLI 验证）。「最新 …」始终跟随 CLI；CLI 提供新版本后，旧版本仍可固定选择。宿主自己配置了 `model_choices` 的不受影响

## v0.31.1 — 2026-12-30

- 手机弹出键盘、输入框变高时，聊天内容跟着上移：停在最底部的仍停在最底部，往上翻看时输入框上方的那一行不变
- 手机上发送键和输入栏其他按钮的可点范围加大到按钮周围，点偏一点也有效
- 发送超过片刻时按钮显示转圈；25 秒没有回应（带图片时 2 分钟）会提示，不再一直没反应。「桌面端」会话里重发同一条不会重复送达

## v0.31.0 — 2026-12-29

- 新增「桌面端」：在网页上查看并继续这台电脑上 Claude 桌面端的 Code 会话。会话按项目分组并标出运行中的；历史分段加载，内容实时更新；发送的消息就是该会话里的普通用户消息，沿用会话自己的目录、型号、思考深度和权限模式，可以换型号、发图片、停止、排队。桌面端正在回答时，网页发的消息等它答完再发出
- 默认关闭：worker 用 `--desktop-owners`（`CLAUDE_BRIDGE_DESKTOP_OWNERS`）列出允许的账户 id，且必须是管理员。服务器只在内存里转发，不保存会话内容

## v0.30.1 — 2026-12-29

- 价格表新增 Opus 5.6、Sonnet 5.6、Fable 5.2，更正 Sonnet 5.5 的缓存读取单价

## v0.30.0 — 2026-11-27

- 管理页对话按类型折叠；API 重复请求复用结果；运行中定期上报用量

## v0.29.0 — 2026-11-26

- 长对话分段加载：打开时只取最近 20 条消息，滚到顶部（或点「加载更早的消息」）再取前一段；断线重连不会丢掉已加载的早期消息。消息接口新增 `before` 参数和 `has_more` 字段
- 一条回答结束后，把逐字存下的原始流事件合并成每个思考块一条（页面显示不变），长对话再打开不用重新拼几十万行

## v0.28.0 — 2026-11-25

- 新设置「自动压缩阈值」（⚙ › 对话）：按后端分别保存，传给客户端的 `CLAUDE_CODE_AUTO_COMPACT_WINDOW`，优先于后端配置；「默认」沿用服务配置。上下文越早压缩，长任务每一步重读的缓存越少

## v0.27.4 — 2026-11-25

- Markdown 容错：收尾前多一个空格的 `**` 照样闭合；同一行找不到配对的孤立 `**` 不再显示（`2 ** 3` 这类两边带空格的保留）

## v0.27.3 — 2026-11-25

- 思考过程按 Markdown 渲染（加粗、列表、代码块不再露出 `**`、` ``` ` 等符号）；折叠时的摘要行去掉这些标记

## v0.27.2 — 2026-11-25

- 后端模型可以写 `context`（上下文窗口，token）：页面的上下文占用按它计算，本地模型不再按 200k 显示
- 示例与 README：本地模型建议开 `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`（省掉每轮答完后的后台请求）、限制读文件与命令输出的大小

## v0.27.1 — 2026-11-25

- 本机状态在 launchd 下也能读到内存余量与 swap（`sysctl` / `memory_pressure` 改用绝对路径，launchd 的 PATH 里没有 /usr/sbin）

## v0.27.0 — 2026-11-25

- 本地模型后端（`backends.json` 里 `"local": true`）：不计价、不要 API key；侧栏卡片与用量页不再显示余额和金额，改为 token 用量、输出速度和本机状态（内存余量、swap、当前加载的模型与上下文）。worker 每次配置同步时上报本机状态（`backend_stats`），用量页在打开期间每 30 秒刷新
- 后端账本多记一列模型用时（`api_ms`，取自 `duration_api_ms`），算输出速度
- 侧栏顶部的服务切换在三个以上时不再溢出：只显示短名（去掉括号部分，完整名在悬停提示），按钮等分可收窄

## v0.26.12 — 2026-11-25

- 移除 v0.26.9 混入的单用户页「本地模型外链」按钮（把带令牌的外部地址渲染进页面不安全；本地模型改为作为普通后端接入）
- 示例配置新增本地 Ollama 后端（`local`），README 补本地模型的接入与省上下文、省内存要点

## v0.26.11 — 2026-11-25

- 「回到最新」按钮：往上翻看时，输入框正上方居中浮出一个圆形 ↓，点一下平滑滚到最新消息，滚回底部后自动收起；位置跟随输入框高度，点按不会弹出或收起键盘

## v0.26.10 — 2026-11-25

- 设计包升到 v0.33.3：键盘开着时横竖屏来回切换，输入栏不再停在很靠上的位置、输入时不再闪屏；右上角工具位宽度的重测改由设计包负责（去掉 v0.26.7 在 corner-boot.js 里的副本）

## v0.26.9 — 2026-11-25

- 思考块按内容完整展开，不再限高、不在内部滚动
- Markdown 渲染改为直接解析原文、在渲染层保证安全（原始 HTML 当文本显示，链接和图片只放行 http(s)、mailto、相对路径和锚点）：代码里的 `'` `<` `&` 不再显示成 `&#39;` 这类转义符，`>` 引用块能正常识别；中文标点旁的 `**加粗**` 也能识别，不再露出星号
- 代码块右上角加「复制」按钮（带语言标签）；每条消息（自己发的和回复）底部加「复制」，复制原文 Markdown；桌面端悬停显示，触屏常显

## v0.26.8 — 2026-11-25

- 数据库连接防丢写：服务端只用一条连接，若有事务被遗留未提交，之后的所有写入都会悄悄并进去，只有本进程看得见，重启时全部回滚。现在每条语句执行前都会检查，发现遗留事务就先提交并记错误日志；`transaction()` 自己记录嵌套层数，提交失败时回滚，不再让连接停在事务里；语句执行完立即关闭游标

## v0.26.7 — 2026-11-25

- 重命名等弹窗跟随可见视口：手机和主屏 App 里键盘弹起时，底部弹窗移到键盘上方，不再被键盘盖住
- 顶部栏给右上角工具位让出的宽度在页面尺寸变化、回到前台时重新测量：主屏 App 冷启动时测到 0 会让状态点和「⋯」被压在按钮底下

## v0.26.6 — 2026-11-17

- 流式输出时展开的思考 / 工具正文（内部滚动框）不再每帧被重置回顶部：重绘前后保留滚动位置，停在末尾时继续跟随最新内容，进行中的步骤默认显示最新几行

## v0.26.5 — 2026-11-17

- 设计包升到 v0.33.2：主屏 App 只把根元素高度设为 100lvh、仍不允许滚动，底部不再空一截，键盘弹起时页面也不会被推着来回滚动（v0.33.1 的闪屏）

## v0.26.4 — 2026-11-17

- 设计包退回 v0.33.0：v0.33.1 在 iOS 主屏 App 里放开了根元素的 overflow，键盘弹起后整页可以滚动，iOS 把页面往上推、`fitViewport()` 又滚回顶部，两边来回抢，输入时整屏闪烁，输入框也不在键盘上方。先退回（底部空一截的问题暂时恢复），等设计包修好再升

## v0.26.3 — 2026-11-16

- 设计包升到 v0.33.1：修复 iOS 主屏 App 里整屏页面底部空出一截（约一个状态栏高）。根元素 `overflow: hidden` 时 iOS 把视口算成「屏高 − 顶部安全区」并裁掉超出部分；包在主屏 App 模式下放开根元素的 overflow，视口回到整屏

## v0.26.2 — 2026-11-16

- 设计包升到 v0.33.0（新增两枚图标、窄屏贴底操作条；本项目无需改动）

## v0.26.1 — 2026-11-16

- 侧栏树去掉「框」：当前项目不再整行铺底色，只用加粗和强调色的文件夹图标；当前会话改为淡底色加左侧强调色短条；左边的引导线调淡。悬停底色只在有鼠标的设备上出现，触屏上点过不会留下底色；触屏上行高按 44pt 触控尺寸

## v0.26.0 — 2026-11-16

- **后端用量页**（点 DeepSeek 余额卡片打开，`/account?svc=<后端名>`）参照 DeepSeek 开放平台重做：充值余额（附充值入口）与累计消费；24 小时 / 7 天 / 30 天切换，显示消费金额、回合数、Tokens；按模型堆叠的消费柱状图（24 小时按小时，其余按天，按浏览器时区）；按模型的输入 / 缓存命中 / 输出 / 命中率 / 金额；各模型定价表（空闲价与高峰价，高峰时段换算成你的时区）
- **换模型模拟**：选「这些回合」（某个模型或全部）和「全部换成」的模型，按同样的 token 数和每条记录自己的高峰 / 空闲时段重新计价，显示差额和比例
- 新接口 `GET /api/backends/<名字>/usage?days=1..90&as_model=<模型>`：后端的价格、余额、累计消费与这段时间的逐条记录；带 `as_model` 时每条另给 `sim_cost`（与记账同一个计价函数）
- 组件：`static/backend-usage.js`（`mountBackendUsage(el, name, { topUpUrl })`）

## v0.25.0 — 2026-11-16

- **DeepSeek 看图**：DeepSeek V4 Pro 不处理图片（会被换成 `[Unsupported Image]`），Flash 可以。后端模型可标 `"images": false`；带图片的回合若当前模型看不了图，自动改用能看图的模型，并在回答里提示一句（组件新增 `notice` 步骤）。示例配置里 Task 子任务用的模型改为 Flash（`CLAUDE_CODE_SUBAGENT_MODEL`），V4 Pro 在任务中途要看图片时可以派一个 Task 子任务去读
- 思考和工具调用区分开：工具调用是实际动作，保持醒目（状态图标、加粗等宽的工具名、耗时）；思考改为灰色小字、用 ✻ 代替完成的对勾，展开后左边是虚线

## v0.24.2 — 2026-11-16

- 修复：worker 读 Claude 额度（`claude -p /usage`）在机器忙时反复超时，网页上的额度停止更新。这条命令空闲时要 7–12 秒，长任务同时在跑时会超过原来 30 秒的上限；额度查询的超时放宽到 90 秒（其他本地命令仍是 30 秒）

## v0.24.1 — 2026-11-16

- DeepSeek 一侧在「＋ 新对话」上方有一张小卡片：账户余额（不足时标红），以及 24 小时 / 7 天 / 30 天的开销，点进去是它的用量页；底部账户行不再重复显示金额
- 修复：DeepSeek 的回答里出现「未返回思考文本 · 上游只提供了思考块签名」。DeepSeek 在不需要思考的步骤也会开一个带签名的空思考块，这不是被隐藏的内容；组件新增 `emptyThinking: 'hide'`，DeepSeek 一侧打开后，这类空块不再显示（Claude 一侧照旧提示）

## v0.24.0 — 2026-11-16

- **侧栏改成树**：顶部是搜索框，下面「对话」和每个项目都是一个节点，点开显示它的会话（只显示标题）；项目醒目（大字、文件夹图标），节点右侧的 ＋ 在那里开新会话，「项目」旁的 ＋ 新建 / 克隆 / 管理项目。不再在「对话 / 项目」之间来回切换；展开过的节点会记住。项目多（DeepSeek 的本机文件夹）时，没有会话的收进「其他 N 个文件夹」，搜索也能找到
- 组件：侧栏里有 `[data-threads-slot]` 时，会话列表移到那里（宿主可以把侧栏排成树）
- **后端可按自己的币种计价**：后端配置的 `currency`（缺省 USD），价格表就按这个币种；DeepSeek 改为人民币（官网价：flash 输入 ¥1 / 缓存命中 ¥0.02 / 输出 ¥4，V4 Pro ¥4.5 / ¥0.15 / ¥13.5，每百万 token，高峰 2 倍）。改币种后已记的账按记下的 token 和高峰标记自动重算；账本列 `cost_usd` 改名 `cost` 并加 `currency`
- 页面切换动画在页面不出帧时（后台窗格）1.5 秒后跳过，不会卡住不动
- 测试代码的 lint 问题修掉（E731、I001、E702）

## v0.23.2 — 2026-11-16

- 设计包升到 v0.32.0，主屏 Web App 的部分改用包里的实现：整屏布局 `body.app-screen` + `.app-fill`、`fitViewport()`（键盘弹出时贴合）、`autoUpdate()`（新版本自动加载；输入框里有草稿或开着弹层时等到空闲再刷新）、`--safe-bottom`。去掉了自己写的视口脚本、版本检查和账户菜单里的「刷新页面」：主屏 App 里的刷新键改由包放在外观弹层的头部
- 图标换成铺满的方形版本（系统自己切圆角），清单里加了 maskable 图标；`theme-color` 按明暗各一条

## v0.23.1 — 2026-11-16

- 「舒适」正文宽度随窗口放宽：72 字符起，宽屏上最多到 110 字符（`--chat-col-w: clamp(72ch, 50vw, 110ch)`）
- 修复：消息列和输入框左右错开几个像素。消息列表有滚动条时内容被挤向左边；现在列表两侧对称预留滚动条位置（`scrollbar-gutter: stable both-edges`），消息列与输入框同宽同中线
- 切换对话时立刻高亮所选对话、换上标题并显示占位骨架，消息加载完再替换；以前要等加载完才有变化，看起来像没点上
- 侧栏每个对话行的右侧有自己的「⋯」菜单（重命名、置顶、删除），作用于那一个对话，不必先打开它；当前对话那行一直显示，其他行鼠标移上去显示，触屏上一直显示

## v0.23.0 — 2026-11-16

- 「添加到主屏幕」：新增 Web App 清单（`/manifest.webmanifest`，独立窗口、深色启动色、192 / 512 图标）和 iOS 的 Web App 标记（状态栏半透明、主屏名称）；各页面铺满到安全区
- 主屏 App 没有地址栏，账户菜单里多了「刷新页面」
- 发了新版本后，聊天页在没有正在输入的内容时自动加载新版（切回前台时和每 10 分钟检查一次 `/api/status` 的版本）；离开超过 30 分钟再回来时重新加载整页，相当于重新打开 App
- 页面 `<html>` 带 `data-version`

## v0.22.5 — 2026-11-16

- 修复：发版后浏览器可能一直用旧的脚本和样式。`/static/bridge/` 下的文件以前没有 `Cache-Control`，浏览器按修改时间自行缓存、不回服务器确认；现在都带 `no-cache`，每次用 ETag 确认（没变时只回 304）

## v0.22.4 — 2026-11-16

- 修复：Chrome 的 iCloud 密码扩展一直把「允许自动填充」的提示挂在输入框上。输入栏只有一个文本框加一个提交按钮，被当成了登录表单；现在输入栏不再是 `<form>`，发送按钮自己处理发送 / 停止，输入框也带上常见密码管理器的忽略标记（`data-1p-ignore`、`data-lpignore`、`data-bwignore`、`data-form-type="other"`）

## v0.22.3 — 2026-11-16

- 手机上点输入框下面的按钮（设置、＋、模型、思考深度）或在菜单里选完一项，不再自动弹出键盘；只有原本就在打字时才把焦点放回输入框。电脑上照旧
- 手机弹出键盘时，聊天区跟着缩到键盘上方（按 `visualViewport` 的可见高度），输入框直接贴在键盘上；键盘弹出时不再在输入框下面留 Home 指示条的空白

## v0.22.2 — 2026-11-16

- 手机上聊天页不能再整页下拉 / 上推（以前页面比可见区域高，输入框会被拖到屏幕中间）：聊天页固定为一屏，只有消息列表、侧栏列表和输入框在各自内部滚动，并关掉了整页回弹
- 输入框去掉手动拖高：随行数自动长高，到 `maxRows`（默认 12 行）或可见高度的 40% 后在框内滚动；以前拖过的高度不再生效

## v0.22.1 — 2026-11-16

- 界面文字按实际回答的服务显示：DeepSeek 一侧的「正在思考」、消息署名、排队提示、压缩提示、超时与出错提示、新对话提示都显示 DeepSeek，不再写成 Claude
- 组件：`mountBridgeWidget` 新增 `assistantName`（回答者名字，默认 Claude）

## v0.22.0 — 2026-11-16

- 后端新增 `projects_root`：这个后端的 Code 项目就是 worker 机器上该目录下的文件夹（例如 `~/Documents/GitHub`），项目列表即文件夹列表（显示分支，可筛选），新建空项目和克隆仓库都放进去；网页上不删除这些文件夹。Claude 一侧仍用每个账户隔离的项目目录，两边的项目列表分开
- 示例配置：DeepSeek 使用本机项目目录、全部内置工具和本机 MCP 配置，等同在本机直接运行客户端

## v0.21.0 — 2026-11-16

- 后端新增 `profile`：这个后端的对话专用的运行参数（键同 `CLAUDE_BRIDGE_PROFILES`，不含 `cwd`），叠加在 scope 的 profile 之上，可以给它更长的时限或它自己的系统提示
- 「单次最多工具轮数」上限从 100 提高到 300（服务端校验、设置面板与 worker 一致；以前面板允许填 200，实际被 worker 截到 100）
- 示例配置改为默认 DeepSeek V4 Pro（1M），推理强度 max，Bash 命令时限放宽

## v0.20.2 — 2026-11-16

- 修复：点开较长的对话要等很久才显示（甚至要发一条消息后才出来）。原因是 helper 把模型的逐字输出流（`content_stream`）一条条存了下来，一个对话能有近十万条、打开时要传几十 MB。现在页面只读取思考块用到的那部分，已结束的消息还会把思考增量合并成一条；helper 也只转发思考块的流事件（Messages 兼容接口仍转发全部）
- 修复：一次回答用满「单次最多工具轮数」时，错误提示显示的是 CLI 的无关告警（例如 `unrecognized_model`），现在明确说用满了几轮，发「继续」可以接着做，或在设置里调高
- 「舒适」正文宽度下消息列居中，输入框与消息列同宽对齐（以前靠左、右侧大片空白）
- DeepSeek 账户页改为两块：用量（余额与 24 小时 / 7 天 / 30 天的统计卡）和 API key（状态、清除、替换）
- 输入框关闭浏览器自动填充提示

## v0.20.1 — 2026-11-15

- 修复：手机上输入框贴到屏幕底边，被圆角和 Home 指示条遮住。聊天页改为 `viewport-fit=cover`，输入框、侧栏底部（账户）和左右两侧按安全区留白

## v0.20.0 — 2026-11-15

- **网页版重新布局（参照 claude.ai）**：侧栏自上而下是模型服务切换（Claude | DeepSeek，最高一级）、「＋ 新对话」、视图（对话 / 项目）、最近对话，底部是账户（头像 · 名字 · 一行用量，点开是菜单：账户与用量、管理、退出）。顶栏只剩 ☰、对话标题和 ⋯，手机上恢复成一行
- **DeepSeek 一侧只看 DeepSeek 自己的**：账户行显示它的 24 小时费用与余额，菜单只有「DeepSeek 用量与 API key」（`/account?svc=deepseek`：余额、用量、key，没有 Claude 额度、资料、API 接入和管理）；Claude 的账户页也不再显示 DeepSeek 的内容。输入框提示、空对话提示随服务变化
- 组件：`mountBridgeWidget` 新增 `sideNav`（放在「新对话」按钮与对话列表之间的 HTML）

## v0.19.2 — 2026-11-15

- Claude / DeepSeek 的切换从顶栏移到侧栏对话列表的最上面，改用分段控件（设计包 `.seg`），不再和顶栏的 Chat⟨⟩Code 开关挨在一起、长得一样；手机上在 ☰ 抽屉里

## v0.19.1 — 2026-11-15

- 手机布局：聊天页顶栏在窄屏改为两行（☰ · 标题 · ⋯ 与右上角工具并排，Chat⟨⟩Code、Claude⟨⟩DeepSeek 与项目按钮放到下面一行），不再被右上角工具盖住；helper 状态只显示圆点；侧栏抽屉的内容从右上角工具下方开始
- 管理页用户卡片：用量进度条占满整行（不再重复标签），「最近」一格的几行竖排对齐
- 「我的账户」的 API key：状态和「清除」放在标签一行，输入框只配「保存」

## v0.19.0 — 2026-11-15

- 其他后端的 API key 可以在网页「我的账户」里填写（owners 才能填）：保存在服务端，worker 同步配置时取走，页面上只显示末 4 位，可替换、可清除。worker 的后端文件里写了 key 时以文件为准，网页不显示填写框；两处都没有 key 时发送会提示先去填写。接口：`PUT /api/backends/{name}/key`（`{"key": null}` 清除）
- 修复：管理页「用户」表在手机上，名字一格被挤成竖排

## v0.18.0 — 2026-11-15

- **其他后端（如 DeepSeek）**：worker 新增 `CLAUDE_BRIDGE_BACKENDS`（`--backends`）。`owners` 里的管理员在页面顶栏多一个「Claude ⟨开关⟩ DeepSeek」切换：切过去后对话列表、模型菜单、设置都是这个后端自己的（scope 为 `<原 scope>@<后端名>`，Code 模式共用项目目录），与 Claude 互不混用。普通用户、非 owners 的管理员、API 令牌和调用方都不能用
- 后端用量单独记账（新表 `bridge_backend_usage`），按对方 API 价格估算：区分缓存命中 / 未命中 / 输出与高峰时段；页面右上角显示近 24 小时费用与账户余额，「我的账户」显示 24 小时 / 7 天 / 30 天明细。不计入 Claude 额度，额度检查与本机用量标定都跳过它
- worker 每 10 分钟上报后端（不含 env）与账户余额（`POST /api/agent/backends`）；后端回合不带 worker 的 Claude 凭据（`CLAUDE_CODE_OAUTH_TOKEN` 等）
- `GET/PUT /api/settings` 接受 `scope` 查询参数（后端 scope 的独立设置）；`BridgeClient.settings(scope)` / `saveSettings(patch, scope)`

## v0.17.2 — 2026-11-15

- 修复：helper 用 `claude setup-token` 的长期令牌（`CLAUDE_CODE_OAUTH_TOKEN`）时，`claude -p /usage` 只显示费用、没有额度，页面上的 5 小时 / 本周用量一直停在旧值。现在读不到额度时会去掉令牌、用本机的登录再读一次；仍读不到会在日志里提示一次

## v0.17.1 — 2026-11-13

- 排队区抽成可单独使用的 `mountQueue(el, client, { thread, onRestore, onError, strings })`（返回 `{ update(items, busy), destroy() }`），自己写输入框的宿主也能用；`mountBridgeWidget` 改为基于它

## v0.17.0 — 2026-11-13

- **回答进行中可以接着发消息**：和 Claude Code 客户端一样，消息先排队，Claude 在下一步（工具调用之间）读到并接着回答，消息以「你插话」显示在当前回答里读到它的位置；当前回答结束时还没读到的自动作为下一轮发出。排队区可「撤回」还没交给 Claude 的消息（文字放回输入框），或「立即发送」：停止当前回答（已做的保留）并马上回复排队的消息。回答中输入内容时发送键变为「排队发送」，输入框为空时仍是「停止」
- 接口：发送时带 `queue: true`（不带仍返回 409）；`DELETE /threads/{id}/queue/{qid}`、`POST /threads/{id}/queue/send-now`；快照新增 `queue`，SSE 新增 `queue` 帧；`BridgeClient` 新增 `removeQueued`、`sendQueueNow` 与 `onQueue` 回调
- worker：聊天回合改为 stream-json 输入并保持 stdin 打开（`--replay-user-messages` 用来确认 Claude 何时读到），每 2 秒从 `POST /api/agent/jobs/{id}/inbox` 取排队消息写入；同一进程里多跑的一轮，用量与费用合并记账。`WorkerConfig.accept_input = False` 恢复旧行为；一次性调用与 API 模式不受影响。旧服务端没有 `/inbox` 时，排队消息等到下一轮
- 一个回答失败时排队的消息保留，可手动发送；普通「停止」也保留排队

## v0.16.1 — 2026-11-09

- 新增导出 `enhanceTurnImages(root, openImage)`：自己调 `renderTurn` 渲染消息的宿主也能把图片点击交给查看器（`mountBridgeWidget` 的 `openImage` 改为基于它）
- 管理页「查看用户对话」里的图片同样用设计包查看器打开

## v0.16.0 — 2026-11-09

- **聊天里的图片用查看器打开**：widget 新增选项 `openImage(items, start, link)`，点开消息里的图片时交给宿主的查看器，`items` 是该条消息的全部图片，可左右翻页；按住修饰键点击仍在新标签打开。bridge 自己的聊天页传入 `@szyyw/design` 的 `openLightbox`（放大、平移、缩略图带、手机下拉关闭）。不传时与以前一样在新标签页打开原图；widget 本身仍不依赖设计包

## v0.15.1 — 2026-11-04

- **worker 失去文件访问时自行退出**：macOS 可能在进程运行期间收回它的文件访问权限（例如 Homebrew 升级删掉了启动它的 Python），之后每个请求都因读不了 CA 证书而失败、任务也读不了文件。worker 在循环出错后检查自己的源文件能否读取，连续 3 次读不了就停止并以退出码 75 结束，交给 launchd（`KeepAlive`）/ systemd 重新拉起。`WorkerConfig.lost_access_exit_code = 0` 关闭。普通断网照旧重试

## v0.15.0 — 2026-11-04

- **管理页可调 helper 并发**：「管理 › helper」设置同时运行的任务数（1–8，留空 = 用 helper 本机的 `CLAUDE_BRIDGE_CONCURRENCY`），并显示 helper 报告的当前值与正在运行数。worker 每 30 秒向 `POST /api/agent/config` 报告并取回设置，不用重启；调低时正在跑的任务照常跑完。接口 `PUT /api/admin/worker`
- worker 不论并发是否为 1 都走同一条领取路径；旧服务端没有 `/config` 时沿用本机设置
- `BridgeClientError.status` 带上 HTTP 状态码

## v0.14.0 — 2026-11-04

- **Messages 兼容接口（API 模式）**：`POST /v1/messages`（流式 / 非流式、工具调用、思考块）、`POST /v1/messages/count_tokens`、`GET /v1/models`，按 Anthropic Messages API 的格式工作，用 scope 含 `api` 的调用方令牌鉴权（`x-api-key` 或 `Authorization: Bearer`）。详见 [docs/api-mode.md](docs/api-mode.md)
  - 请求的 `system` 替换 CLI 自带系统提示；`tools` 作为调用方工具由客户端执行；一轮里每次工具调用结束一个 API 响应，客户端带回 `tool_result` 后在同一个进程里继续
  - 按历史指纹续接同一个 CLI 会话，保留提示缓存；无法识别的历史以文本带入新会话
  - 连通性探测（`max_tokens` ≤ 1、无工具）直接返回；无工具的小请求以一次性对话在 Haiku 上执行
  - 流式响应在排队 / 等待时发送 SSE 注释保持连接；错误使用官方格式
- **API 密钥自助管理**：`/account` 新增「API 接入」（创建、吊销、地址与配置示例），管理员可在用户详情页查看与吊销；接口 `GET/POST /api/me/api-keys`、`DELETE /api/me/api-keys/{name}`、`GET/DELETE /api/admin/users/{uid}/api-keys…`
- worker：
  - `--concurrency N`（`CLAUDE_BRIDGE_CONCURRENCY`）：同时执行多个任务（缺省 1）
  - 逐轮选项新增 `system`：替换 CLI 自带系统提示（`--system-prompt-file`）
  - 调用方工具的等待上限从 900 秒放宽到 3600 秒；等待调用方工具结果期间不计入空闲超时（任务状态里新增 `client_tool_pending`）
  - profile 可设置 `client_tool_timeout`、`max_turns`
  - API 模式的轮次结束后不再额外运行 `/context`

## v0.13.0 — 2026-11-04

- **被取消、超时或出错的轮次也记账**：这类轮次没有 CLI 的 `result`，此前不记入任何人的用量，但它们实际消耗了账户额度（在管理页里被算进「bridge 之外」）。现在 worker 在收尾时从该会话的本机记录（含子 agent 的记录）读出这一轮的 token，按模型回传新事件 `partial_usage`，服务端按各模型价格记入发起人名下
- 对话在进行中被删除（如一次性调用）时，用量按任务的发起人照常记账，不再丢失
- `local_usage.session_usage(session_id, since)`：读取某个会话从某时刻起按模型汇总的用量

## v0.12.2 — 2026-11-04

- **helper 执行长任务时不再被显示为离线**：服务端此前只按 worker 最近一次领任务（`/jobs/next`）判断在线，而 worker 执行一轮对话期间不领新任务，超过 90 秒的对话就会让页面显示「helper 离线」。现在 worker 执行中查询任务状态（取消检查，每隔几秒一次）和回传输出也算作在线心跳；新消息照常排队并显示「等待 helper 接单」

## v0.12.1 — 2026-11-02

- 站点页面跟进 @szyyw/design v0.26.0：账户、管理、查看用户页的居中主体栏改用设计包的 `.app-main`（带半透明底），标签页为滑块分段外观，正文里的链接带下划线。聊天组件外观不变。

## v0.12.0 — 2026-10-23

- **长任务不再在 15 分钟被硬切**：此前每轮对话从开始计时，900 秒一到就强制停止，哪怕 Claude 仍在持续搜索、调用工具。现在改为两道限制：
  - 空闲上限 `idle_timeout`（缺省 20 分钟，`--idle-timeout` / `CLAUDE_BRIDGE_IDLE_TIMEOUT`）：连续这么久没有任何输出（文字、思考、工具调用或结果）才判定卡住并停止
  - 总时长上限 `chat_timeout`（缺省从 15 分钟放宽到 2 小时，`--timeout` / `CLAUDE_BRIDGE_CHAT_TIMEOUT`）：防止失控循环持续消耗额度
  - 两者都可在 profile 里按模式覆盖（`idle_timeout` / `chat_timeout`），`0` = 不限
- 停止提示区分原因（「已 20 分钟没有任何进展」/「运行超过 2 小时上限」），并提示发「继续」可接着做（会话保留）

## v0.11.1 — 2026-10-16

- **浏览器一次性调用（阅后即焚）**：`POST /send` 新增 `ephemeral: true`（`bridge-client.js` 的 `send(text, { ephemeral: true })`）。每次新建一个隐藏对话：忽略 `key`、不续接会话、worker 端不保留 CLI 会话（沿用 v0.11.0 的 `--no-session-persistence`），不出现在对话列表、不成为当前对话。客户端拿到结果后可 `deleteThread` 立即删除；没删的在最后一次活动 `BridgeConfig.ephemeral_seconds`（缺省 1 小时）后由服务端在下一次发送时清掉。不能用于发到已有对话。
- 旧版服务端会忽略这个字段（按普通发送处理），客户端可以先升级。

## v0.11.0 — 2026-10-16

- **调用方（服务端程序）**：新增调用方令牌与 `/api/caller/*`（提交一次性任务、长轮询取结果、取消、模型列表、状态）。令牌与 worker 令牌分开，绑定账户与允许的 scope，库里只存摘要；`claude-bridge callers add|list|rotate|disable|enable` 管理。任务以绑定账户身份运行（配额与用量记在它名下），每个任务一个独立对话、不续接会话，结束 1 小时后清理（用量记录保留）。失败原因归一为 `error_kind`（`offline` / `timeout` / `quota` / `busy` / `cancelled` / `claude` / `worker`）。
- worker：一次性任务加 `--no-session-persistence`，不在本机保留 CLI 会话，也不再跑 `/context`。需要同时更新 worker。
- 多用户模式支持 `CLAUDE_BRIDGE_SCOPES`：额外放行有自己 worker profile 的命名 scope。

## v0.10.1 — 2026-10-14

- 站点页面服务端渲染跟随 @szyyw/design v0.21.0：缺省主题为「随机」（`cb_theme=random`，或从未显式选择——无 `cb_theme_set` 标记——且存的是 `nebula` / 空值）时只输出 `data-theme-mode="random"`，由前端抽定当天主题；显式选择的主题照常输出 `data-theme`。配色只剩缺省一种，不再输出 `data-palette`。

## v0.10.0 — 2026-10-14

- **当前用户与用量统一放在右上角**：Chat、Code 项目页、进入项目后的会话页，右上角都显示「名字 · 5 小时 / 本周用量 · 管理」（此前 Chat 和项目会话页只在侧栏底部，侧栏收起就看不到）；手机上仍在侧栏抽屉底部
- **Chat / Code 切换改用 @szyyw/design 的 Squish Switch**：「Chat ⟨开关⟩ Code」，两侧文字也可点，支持拖动；开关滑到位后再切换内容
- **切换时侧栏不再整块消失**：Code 的项目选择页也用聊天页的骨架（侧栏列出项目，主区是项目卡片与新建表单），沿用同一份侧栏开关与宽度偏好；切换 Chat / Code / 打开或退出项目用 View Transition，侧栏框与顶栏不动，侧栏列表和主区内容按方向滑动淡入（减少动态效果时不做动画）
- 组件新增 `topEnd` 插槽（顶栏最右端）

## v0.9.2 — 2026-10-14

- 聊天页顶栏与首页顶栏按右上角工具位的实测高度加高（`--corner-rail-h` + 上下各 10px），悬浮按钮落在顶栏内居中，不再压住顶栏底边线。

## v0.9.1 — 2026-10-14

- **聊天页接入站点背景主题**：`app.html` / `index.html` 补上 `.bg-layer`，外观面板恢复「主题」一栏，6 个背景主题可切换、参数可调。
- 聊天页样式统一到站点风格（`bridge-pages.css`，全部限定在 `body.bp-chat` 下）：页面底透明；侧栏、顶栏、输入框改用设计包毛玻璃 token（`--glass-bg` / `--glass-border` + backdrop-filter）；消息区透明，每一轮消息和空状态提示各自垫一层半透明底，保证各主题、明暗、配色下文字可读；手机端侧栏抽屉保持不透明。
- 嵌入组件 `bridge-widget.css` 未改动，缺省外观不变。

## v0.9.0 — 2026-10-14

- **消息区状态可视化**（`bridge-widget.js/.css`；效果参照 React Bits 的 Call Chip / Status Mark / Lattice Loader，MIT + Commons Clause，用 CSS 与内联 SVG 重写，不依赖动画库与图标包）：
  - 工具调用行（含工具组）：运行中底色按计时逐渐填满（按工具类型有预期时长，可用 `expected` / 组件选项 `toolExpected` 覆盖），显示实时用时；结束变绿并收起填充，失败抖一下变红；展开后的命令 / 输出、失败 / 无结果、「执行中 · n/m」「执行了 N 条命令」等原有信息与交互不变
  - 步骤、工具组、思考块前的状态图标取代闪烁圆点：空心圈 → 进度弧 → 勾 / 叉
  - 每轮回答顶部和等待态用方格波浪加实时秒表，完成后定格为「已思考 12.3s」（中断则为「已中断，用时 …」）。时长优先取 `usage` 事件的 `duration_ms`，其次服务端事件 / 消息时间戳，再次客户端首帧到完成的差值；刷新页面后已完成的轮次仍显示，数据里没有时长则不显示
  - 计时与 `tickJobs` 合并：只有存在运行中的项且页面可见时才刷新；`prefers-reduced-motion` 下无动画，计时照常
  - 新导出 `messageStrings(lang)`（`zh` / `ja` / `en`）、`fmtDur`、`callProgress`、`turnTiming`、`latticeHtml`、`markHtml`、`TOOL_EXPECTED_MS`；`renderTurn` / `mountBridgeWidget` 新增 `lang`、`expected` / `toolExpected` 选项，`strings` 新增 `thought`、`stopped`
  - 样式见 `bridge-widget.css` 末尾 `message-status` 段；旧的 `.bridge-run` 圆点与 `.bridge-wait::after` 闪烁圆点规则已删除（`@keyframes bridge-blink` 仍用于流式输出末尾的光标）
- **输入框换成 Prompt Bar**（移植自 React Bits，MIT + Commons Clause；`motion` 改为 CSS 过渡与 requestAnimationFrame，图标为 Hugeicons free 的内联 SVG）：随内容长高到 `maxRows` 行；发送键在回答进行中变形为停止键（原来的独立停止按钮 `.bridge-stop` 及其样式移除，`.bridge-send` 的旧样式由 `.bridge-pb .bridge-send` 取代）；底栏的模型 / 思考深度两个原生下拉框换成菜单与分档滑块（数据与分组同 `modelOptionsHtml`，「默认」单列一个按钮），最高档时输入框出现光点；窄屏下思考深度只显示图标（不再整个隐藏）
- **`/` 命令菜单**：`/new`、`/compact`（菜单内二次确认）、`/context`、`/model`、`/effort`，宿主可用 `commands` 追加或传 `false` 关闭
- **`@` 来源菜单**：宿主传入 `sources`（数组或按查询返回的函数）后启用，缺省不出现；＋ 按钮在有来源时打开「图片 + 来源」菜单，否则直接选图
- **语音输入（Voice Pill）**：点按切换 / 按住说话 / 左滑取消，胶囊里有实时音量条（`getUserMedia` + `AnalyserNode`）与计时；转写用 Web Speech API，中间结果实时写入、结束后定稿，语言跟随新选项 `locale`；浏览器不支持时不显示，权限被拒时提示；`voice: false` 关闭，`voice.transcribe` 接自定义转写
- 新导出：`parseToken`、`modelMenuRows`、`modelLabel`、`effortState`、`composerCommands`、`filterCommands`、`filterSources`、`morphPath`、`cubicBezier`、`mountVoicePill`、`startDictation`、`speechLang`、`joinDictation`、`speechRecognitionCtor`、`simulatedLevel`、`micLevel`、`voiceClock`、`hugeicon`、`VOICE_DEFAULTS`、`VOICE_ERRORS`；组件返回值新增 `input`
- 新样式变量 `--bridge-spark`、`--bridge-menu`、`--bridge-send-bg` / `--bridge-send-fg`、`--bridge-voice-bg`；新结构类 `.bridge-pb*`、`.bridge-voice*`。已有初始化选项、回调、`.bridge-input` / `.bridge-form` / `.bridge-tray` 与全部已有导出不变

## v0.8.2 — 2026-10-14

- **站点页面标题换成新字样**：登录页（口令 / 账户两种模式）与 403 页的「claude-bridge」改用设计包 v0.18.0 的 `.app-title`（Geist 600、纯色、字标动效）；页面加载的 @szyyw/design 升到 v0.18.0

## v0.8.1 — 2026-10-14

- **门户登录模式下账户只在门户里建**：开启门户 SSO 后，管理页的「新建用户」改为打开门户（按钮「在门户新建用户」），用户列表上方说明账户由门户统一管理；`POST /api/admin/users` 与 `POST /api/admin/users/{uid}/password` 返回 403。此前在这里建的账户只存在于本地，门卫只放行门户账户，所以永远登不上；门户账户第一次登录时仍会自动创建或认领同名的本地行
- **修复 macOS 上客户端工具的 schema 校验总是失败**：校验子进程设置 384 MB 地址空间上限时，macOS 内核拒绝内存类 rlimit（EINVAL），子进程直接退出，所有带客户端工具的请求和工具调用都被当作「校验超出预算」拒绝。macOS 上改为不设内存上限，仍保留 2 秒 CPU 上限、进程超时与输入/并发限制；Linux 等其他 POSIX 平台照旧设内存上限，设置失败仍拒绝

## v0.8.0 — 2026-10-11

- **界面只显示额度百分比**：管理页、账户页、用户列表不再出现美元；「100% ≈ $X」的手填输入框移除（`PUT /api/admin/quota` 的 `cap_*_usd` 仍可用，管理页会提示并可一键改回自动标定）
- **用户能看清自己用了多少**：`/api/me` 的每个窗口新增 `account_pct`（整个账户的使用率）、`others_pct`（其他 bridge 用户）、`outside_pct`（bridge 之外，如管理员自己的客户端、claude.ai）；账户页显示「你在 5 小时 / 本周额度里用了 x%」及这三者的拆分，顶栏总是显示自己的占比
- **每个对话占本周额度**：`GET /api/threads` 的每项新增 `quota_pct`（该对话累计占本周额度的百分比，未标定时为 null），对话列表显示「周额度 x%」；新导出 `quotaText`
- 本机用量按模型分开记录：上报的每分钟合计新增 `model`（规范化的模型 id），表 `bridge_local_usage` 换成 `bridge_machine_usage`（主键含模型；worker 重启后会重发最近 8 天）
- `BridgeConfig.cap_override` / `BridgeService.effective_cap()`：手动值优先、否则用自动标定值；`fmtPct` 对 0.1% 以下显示 `<0.1%`

## v0.7.0 — 2026-10-11

- **用量记账改为按 token 计价**：CLI 的 `total_cost_usd` 在续接会话时往往是整个会话的累计值，按轮记账会把之前的花费重复计入。现在每轮按 `usage` 里的输入 / 输出 / 缓存读 / 缓存写（区分 5 分钟与 1 小时）乘 API 标价计算（新模块 `pricing.py`），compact 同理。已有数据库首次启动时用库里的 usage 事件重算历史账本（meta `usage_repriced`）
- **「100% ≈ $X」自动标定**：
  - worker 新增 `--scan-local-usage`（`CLAUDE_BRIDGE_SCAN_LOCAL_USAGE=1`）：增量读取本机 `~/.claude/projects/**/*.jsonl`，按 `message.id` 去重，按分钟和来源（bridge 自己的会话 / 本机其他会话）汇总后上报 `POST /api/agent/local-usage`（新模块 `local_usage.py`）
  - 服务端保存账户使用率的历史样本（`bridge_util_samples`；首次启动时从已有 `rate_limit` 事件回填），与本机用量对齐估计每个窗口的容量（新模块 `calibration.py`）
  - 管理员不填时自动使用估值；手填值优先
- 账户状态新增字段：`machine_local_usd`、`machine_bridge_usd`、`estimate_range_usd`、`estimate_groups`、`effective_cap_usd`、`cap_source`、`bridge_pct`、`local_pct`、`external_pct`；`estimate_cap_usd` 的含义改为自动标定值。个人份额按 `effective_cap_usd` 换算
- 管理页：账户用量下显示 bridge / 本机其他 / 其他设备的占比；容量输入框留空即用自动值；文案统一为「API 标价等价」
- `bridge_usage` 新增 `cache_read_tokens`、`cache_write_tokens` 列

## v0.6.3 — 2026-10-10

- **站点页面改从 CDN 加载 @szyyw/design，不再 vendor**：删除 `static/vendor/szyyw-design/`（并 gitignore），`pyproject.toml` 的 package-data 不再打包它——Python 包（宿主嵌入用的 `bridge-widget.*`）从此不含设计包文件，嵌入场景本来就不加载设计包，不受影响。页面（登录 / 账户 / 管理 / 查看用户 / Code 项目 / 403 / 单密码模式）从 `https://design.szyyw.xyz/<DESIGN_VERSION>/` 加载 `tokens.css` + `components.css`，并加 import map `"@szyyw/design/" → DESIGN_BASE`，`corner-boot.js` / `bridge-pages.js` 改为 `import … from '@szyyw/design/…'`。版本号只在 `standalone.py` 的 `DESIGN_VERSION`，`render_page` 填 `{{design_base}}` / `{{design_origin}}` 占位符；环境变量 `DESIGN_BASE` 可覆盖（本地离线开发指向本机静态服务）
- 设计包升到 v0.15.0（新增的 TechText 未启用）
- `scripts/update-design.sh [tag]` 改为「确认 CDN 上有该版本 → 改 `DESIGN_VERSION`」，不再调上游 `sync.sh`；`upgrade-shared.sh` / bot workflow 随之改读写 `standalone.py`

## v0.6.2 — 2026-10-10

- 修复侧边栏会话列表被压扁：会话一多，`.bridge-threads`（flex 列 + `overflow:auto`）把每条 `.bridge-thread`（自带 `overflow:hidden`，最小高度因此为 0）按比例压缩，标题下沿被裁、条目重叠。改为 `.bridge-thread { flex-shrink: 0 }`，列表改为滚动
- 版本号补齐：v0.6.1 时 `_version.py` / `pyproject.toml` 仍是 0.6.0，本版一并改为 0.6.2

## v0.6.1 — 2026-10-09

- 设计包升到 v0.14.2（毛玻璃 backdrop-filter 书写顺序修正、全局 `[hidden]` 隐藏）；删掉 `bridge-pages.css` 里重复的 `[hidden]` 兜底。组件（`bridge-widget.*`）无改动

## v0.6.0 — 2026-10-09

- **组件里不再弹浏览器原生对话框**（对齐 @szyyw/design DESIGN §8，但不依赖设计包、只用 `--bridge-*` 着色）：
  - 删除对话：⋯ 菜单里首点「删除对话」变红成「再点一次确认删除」并在菜单里展开影响说明（菜单保持打开），5 秒内再点才删；关菜单 / 点别处即取消
  - 压缩会话（`/context` 面板，`renderContextPanel`）：首点变成「再点一次确认压缩」并在面板里说明后果，再点才调 `onCompact`
  - 重命名：组件自带的输入弹层（`role="dialog"` + `aria-modal`、标题做 label、焦点进输入框并全选、Tab 不出框、Enter 保存、Esc / 点外 / ✕ / 取消关闭、关闭后焦点回到 ⋯ 按钮；手机上是底部抽屉；`prefers-reduced-motion` 不做动画）
- 新导出（对外 API，故为 minor）：`armConfirm` / `disarmConfirm` / `promptDialog`，宿主自己的外壳（如线程菜单）可以直接用。新文案键 `strings.delArm / renameLabel / save / cancel`
- 新样式类：`.bridge-armed`、`.bridge-menu-warn`、`.bridge-ctx-warn`、`.bridge-dlg*`（z-index 70，挂在 body 下、带 `bridge-root`，宿主祖先的 transform / backdrop-filter 困不住它）

## v0.5.1 — 2026-10-09

- **剩下的页面也统一到 @szyyw/design**：「账号未开通」403 页（原来是内联样式的两行字）改成模板 `static/denied.html`（`.glass.panel.empty` + 回到门户按钮 + 工具位，SSO 时带账户菜单可切换账号）；standalone 单密码模式的登录页与聊天页加载 `tokens.css` + `components.css` + `corner-boot.js`（只有 🌗 / 外观，`portal: null`），服务端同样按 `cb_*` cookie 渲染外观属性；聊天页右上角原来 fixed 的「退出」挪到侧栏底部，不再和工具位重叠
- **破坏性操作按 DESIGN §8 二次确认**，替代浏览器原生 `confirm()` / `prompt()`：管理页「重置密码」「停用账户」首点变红「再点一次确认」并展开影响说明（5 秒内再点才执行）；「删除用户」与 Code 页「删除项目」弹出 `.sheet`，输入用户名 / 项目名后删除按钮才可用（语义同前：输入名字才能删）。`bridge-pages.js` 新导出 `armConfirm` / `disarm` / `confirmTyped`；叠在编辑弹层上的确认弹层按 Esc 只关最上面那层
- 嵌入组件（`bridge-widget.*`）无改动

## v0.5.0 — 2026-10-09

- **嵌入组件跟随宿主的 @szyyw/design**：`bridge-widget.css` 的 `--bridge-*` 缺省值改为 `var(--设计包 token, 回退值)`（`--bg / --sheet-bg / --text / --text-dim / --glass-border / --hover-tint / --accent / --on-accent / --err / --on-err / --ok / --overlay-bg / --term-* / --pop-shadow`），明暗改用 `light-dark()` 跟随宿主 `color-scheme`，去掉 `prefers-color-scheme` 媒体查询——宿主固定深色 / 浅色、换配色时组件即时跟随，宿主不必再映射 token 或重写 `.bridge-*` 皮肤。`/context` 构成的分类色改用 `--bridge-chart-1…6`（缺省 `--chart-1…6`），不再写死 hex。按钮 / 角标 / 遮罩 / 缩略图上的 `#fff`、`rgba(0,0,0,…)` 收进 token（新增 `--bridge-err-fg` / `--bridge-scrim` / `--bridge-term-border` / `--bridge-on-image-bg|fg`）；下拉箭头改用 `currentColor`。`--bridge-font` 缺省 `inherit`（跟宿主字体）。`--bridge-*` 覆写接口不变、原有变量名全部保留。行为变化：宿主根上没有 `color-scheme` 时组件是浅色（之前跟随系统），要跟随系统请在宿主设 `color-scheme: light dark`
- 组件修：主列与侧栏收起时的网格列改为 `minmax(0, 1fr)`，窄屏顶栏的长状态文字不再把整页撑出横向滚动；偏好面板的行是 `<label>`，宿主全局 `label { display: block; margin; color }`（如 components.css）不再改到它们
- **多用户页面统一到 @szyyw/design v0.13.1**（登录 / 账户 / 管理 / 查看用户 / Code 项目页）：直接加载 `tokens.css` + `components.css`，自写的 `.bp-card / .bp-field / .bp-input / .bp-actions / .bp-tag / .bp-bar / .bp-err / .bp-blocked / .bp-dialog / .bp-head / .au-tabs`、页面 toast 换成包的 `.glass.panel / .form-row + .field / .actions / .pill / .bar / .err-text / .callout / .overlay + .sheet / .app-header / .tabs / .seg / .tbl / toast()`；账户 / 管理页加点阵背景。`corner-boot.js` 改用 `mountChrome`（🌗 + 外观弹层总是挂，SSO 时再挂应用切换器与账户菜单），不再 fetch `components.css` 包 `@scope`；顶栏给工具位让位改用 `--corner-rail-w`（不再写死 100px / 88px）
- **外观首屏**：服务端读 `cb_theme / cb_palette / cb_scheme` cookie 渲染 `<html data-theme / data-palette / data-scheme>`（DESIGN §2.1），取代写死的 `data-scheme="auto"`；默认同设计包（深色）
- 修：管理页「新建用户」弹层里露出了只属于编辑的「重置密码 / 停用 / 删除」按钮（只隐藏了第一个编辑专用块）
- `scripts/update-design.sh` 从目标 tag 取 `sync.sh`（之前取 main）

- **IP 归属地**：管理页用户行的最近访问、`/admin/users/<id>` 的访问记录，IP 下面多一行「国家 省 市 · 运营商」（同门户首页公网 IP 卡片）。服务端 `ipgeo.py` 查 ip-api.com batch（zh-CN），按 IP 永久缓存在新表 `bridge_ipgeo`；tailnet 显示「Tailscale 内网」、其他内网 / 保留地址显示「内网」，不出网；查询失败不缓存、不影响页面。接口 `last_access.geo`、访问记录每行 `geo`（`{country, region, city, isp}` / `{label}` / `null`），仅管理员接口
- **站点 favicon**：独立站点（`serve` 单密码 / 多用户）根路径提供 `/favicon.svg`、`/favicon.ico`、`/apple-touch-icon.png`（文件在 `static/site/`，来自门户的品牌素材，应用层路由不要求登录），全部 HTML 页面 head 带三个 `<link>`。嵌入式组件（`create_bridge` + `bridge-widget.*`）不注册这些路由、不碰宿主的 favicon
- 部署方式调整：服务端改为从 git 仓库构建镜像部署，健康检查失败自动回滚
- **自动升级共享包**：`scripts/upgrade-shared.sh` + `.github/workflows/upgrade-shared.yml`（每 6 小时 / 手动）检测 `szyyw-auth` 与 `@szyyw/design` 的上游最新正式 tag，升级（含 vendored 副本）后跑 ruff + pytest，通过才以 bot 身份推到 main；失败不推送

## v0.4.2 — 2026-10-05

- **管理员查看用户**：管理页的用户行显示最近一次访问的 IP · 设备，新增「查看」→ `/admin/users/<id>`：只读浏览该用户全部对话（Chat / Code·项目分组，消息含工具调用、图片）与访问记录。接口 `GET /api/admin/users/<id>/threads`、`…/threads/<tid>/messages`、`…/access`、`GET /api/admin/files/<id>`，全部只读：不改用户的当前对话、对话时间、最近在线，用户侧无任何痕迹
- **访问记录** `bridge_access`：每个已登录请求记 IP（Caddy 的 `X-Forwarded-For`）与 User-Agent，同一用户 + IP + 设备 30 分钟内的请求合并为一行（首次 / 末次 / 次数，每分钟最多写一次库）；本地密码模式另记登录与登录失败；保留 180 天，删用户时一起删
- 修：管理页编辑弹窗里点「重置密码 / 停用 / 删除」会先把弹窗重置成「新建用户」，导致这三个操作无效

## v0.4.1 — 2026-10-02

- **门户 SSO 下的右上角工具**：`serve --multi-user` 在 `SZYYW_SSO=1` 时，app / account / admin 页面加载 [@szyyw/design](https://github.com/Szyoo/szyyw-design) v0.8.0 的应用切换器（`mountAppSwitcher`）与账户菜单（`mountAccountMenu`）；`<html>` 上标 `data-sso="1" data-portal="<PORTAL_ORIGIN>" data-scheme="auto"`（服务端注入，模板不变）
- 设计包 vendor 到 `src/claude_bridge/static/vendor/szyyw-design/`（`scripts/update-design.sh [tag]`，委托上游 `sync.sh`），随 package-data 打包；`static/corner-boot.js` 负责挂载
- 样式隔离：`tokens.css` 只定义 `:root` 变量（bridge 用 `--bridge-*`，不冲突），直接 `<link>`；`components.css` 带全局规则（`*`、`body`、`a`、`.btn`…），由 `corner-boot.js` 取回后整份包进 `@scope (body) to (:scope > :not(.corner-tools, .app-switcher, .account-menu))` 作为 adopted stylesheet，只作用于工具位和两个面板；不支持 `@scope` 的浏览器不挂工具
- SSO 下页面里的「退出」按钮（侧栏 / 项目页顶栏、账户页）去掉：登出由账户菜单完成（门户登出）；`POST /logout` 仍保留（跳回门户）。用量 / 管理入口照旧。顶栏右侧让出工具位的宽度
- SSO 关闭时页面输出与 v0.4.0 完全相同；standalone 单密码模式与嵌入式组件（`create_bridge` + `bridge-widget.*`）不加载任何设计包文件

## v0.4.0 — 2026-10-01

- **门户 SSO**（`serve --multi-user`，`SZYYW_SSO=1` / 别名 `CLAUDE_BRIDGE_SSO=1`，默认关）：身份来自 `*.szyyw.xyz` Caddy 门卫注入的 `X-Portal-Sub` / `X-User` / `X-Role`（[szyyw-auth](https://github.com/Szyoo/szyyw-auth) v0.1.0 契约），cookie 不再认人；`/login` 跳门户（`PORTAL_ORIGIN`，默认 `https://szyyw.xyz`，带 `?rd=`），`/logout` 回门户，本地密码登录和改密码关闭；管理权限按每次请求的 `X-Role`，不改写存储的角色。未开启时行为不变
- `bridge_users` 新增可空唯一列 `portal_sub`（门户账号的固定 ID；门户用户名可改，所以不按名字存；启动时自动迁移，ids 与数据归属不变）。认人：先按 `portal_sub = X-Portal-Sub`，再按 `username = X-User` 且未映射的行（认领：填入 sub 并记日志），否则 `SZYYW_SSO_AUTOCREATE=1` 自动建号、默认 403「此账号尚未在 claude-bridge 开通」。缺 `X-Portal-Sub` = 未登录，不按用户名兜底。本地用户名不随门户改名；页面上显示本次请求的 `X-User`
- 设置映射：`claude-bridge users map <用户名> <门户ID>` / `users unmap <用户名>`，管理页「门户 ID」，`POST /api/admin/users/<id>/portal-user {"portal_sub": …}`；`/api/admin/users` 的每行多了 `portal_sub`
- 容器部署新增 `SZYYW_SSO` / `SZYYW_SSO_AUTOCREATE` / `PORTAL_ORIGIN` 三个环境变量（默认全关）；`szyyw-auth` 进 `[serve]` 依赖（worker 与嵌入式宿主不需要）

## v0.3.5 — 2026-10-01

- worker 每分钟（原来是 10 分钟）检查一次 `claude --version`，更新 CLI 后模型列表一两分钟内就换成新版本对应的模型；探测失败的重试仍是 10 分钟一次

## v0.3.4 — 2026-09-24

- Code 模式的侧栏是项目自己的：顶部显示当前项目（名称 · 分支 · 来源）和「切换」，列表叫「会话」（＋ 新会话 / 删除会话），空白页提示在哪个项目里开始；组件新增 `sideHead` 插槽

## v0.3.3 — 2026-09-24

- **Code 模式按项目工作**：每人一片独立空间，项目 = 其中的一个目录（通常是 git 仓库）。切到 Code 先选项目；没有项目时引导「克隆 Git 仓库」（https / ssh / git@）或「新建空项目」（`git init`），完成后自动打开；顶栏显示当前项目，点它回到项目页。每个项目有自己的对话列表（scope `code:<项目>`），Claude 在项目目录里读写文件、跑命令
- 服务端 `bridge_projects` 表 + `GET/POST/DELETE /projects`（`BridgeConfig(projects=True)`）；新建 / 克隆 / 删除作为 `project` 任务交给 worker 执行（带心跳，不弹凭据输入，失败时清理半成品目录）；`BridgeConfig.scopes` 可以是 `(scope, owner) -> bool`
- worker profile 的 `cwd` 支持 `{project}`（scope `<profile>:<项目>`）；启动时创建基础工作目录

## v0.3.2 — 2026-09-24

- **Chat / Code 两种模式**：页面顶栏切换，各自一套对话列表（scope `""` / `code`）；任务带上 thread 的 `scope` 与 `owner`
- worker **profiles**（`--profiles` / `CLAUDE_BRIDGE_PROFILES`，JSON `{scope: 覆盖项}`）：按 scope 换工作目录（`{owner}` → 每人一个）、`--tools`、`--allowedTools`、权限模式、`--settings`、`--strict-mcp-config`、系统提示词；`/context` `/compact` 在同一目录 `--resume`。`deploy/mac/profiles.json`：Chat 只有联网搜索，Code 是一套编程工具 + `bypassPermissions`，两者都不加载 MCP
- 手机上侧栏抽屉能收回了（点露出的遮罩或 Esc）；组件 `destroy()` 会移除容器上的监听（同一容器重新挂载不再重复响应）；新增 `topStart` 插槽

## v0.3.1 — 2026-09-24

- `--env-file PATH`：先从 KEY=VALUE 文件读 `CLAUDE_BRIDGE_*`（已设置的环境变量优先），令牌不必写进 plist / unit 文件
- 部署：`Dockerfile`；`deploy/mac/` 的 LaunchAgent 与安装脚本；通用模板移到 `deploy/examples/`

## v0.3.0 — 2026-09-24

- **多用户模式** `serve --multi-user`：用户名 + 密码登录（PBKDF2），365 天自动续期的登录态，改密码 / 重置 / 停用即刻让其它设备登出；每人的线程、上传、当前对话、设置互相隔离；`/admin` 分发账户（自动生成初始密码）、改角色、停用、删除；`/account` 自助改用户名 / 显示名 / 密码、看用量；`claude-bridge users add|list|passwd|enable`；部署模板 `deploy/`（systemd / Caddy / nginx / launchd）
- **配额按订阅额度的百分比**：每轮等价费用记入 `bridge_usage` 账本，按账户真实的 5 小时 / 每周窗口累计，经管理员的「100% ≈ $X」换算成百分比，按人设上限；账户整体用量到保护线时暂停普通用户；worker 每 10 分钟零费用 `claude -p "/usage"` 上报账户用量（`POST /api/agent/limits`），`/compact` 的费用也记账
- 核心库：`Principal`（`browser_auth` 可返回它来按 owner 隔离）、`BridgeConfig.check_quota`、`QuotaExceeded`；组件新增 `fill`（铺满整页，隐藏聊天区高度偏好）与 `sideFoot`（侧栏底部插槽）

## v0.2.0 — 2026-09-24

- **发图片**：`POST /files`（请求体即图片，按魔数认 PNG / JPEG / GIF / WebP）、发送时 `files: [id]` 绑定到用户消息；worker 遇到带图的消息改用 `claude -p --input-format stream-json` 把图片直接放进用户消息。浏览器端 `planImage / prepareImages / mountAttachments`：只做尺寸上限不压画质（长边 > 2000px 等比缩，长截图切段）
- **模型列表按 worker 本机 CLI 动态上报**：零费用的 `claude -p "/model" --no-session-persistence` 探测别名（跟随 CLI 最新）与宿主候选的固定版本；启动时、每 6 小时、CLI 版本变化时重探；`GET /settings` 返回分组列表，前端 `modelOptionsHtml`
- **压缩会话看得到进度**：session 任务排队 / 开始 / 结束 / 心跳超时都推 `job` 帧，快照带进行中的任务，完成后在对话里留一行；`/compact` 运行中每 15 秒心跳（修复超过 120 秒被判超时）
- **界面照 Claude Code 客户端重做**：通栏轮次、工具调用折叠成一行并与正文按真实顺序交错（`splitTurn`）、每台设备自己的界面偏好（`renderPrefsPanel`）、会话信息收进底部弹层、手机上的抽屉 / 遮罩 / 背景锁定
- **版本**：`claude_bridge.__version__` / `REPO`；`GET /settings`、`GET /status` 带 `bridge: {version, repo, helper_version}`；浏览器 `checkBridgeUpdate` 查 GitHub 最新 tag

## v0.1.0 — 2026-09-22

- 首版：浏览器 ⇄ 服务端（FastAPI + SQLite 任务队列）⇄ worker（本机 `claude -p`），SSE 流式与轮询兜底、工具调用 / 结果 / thinking / 用量 / 额度事件、取消、超时、`/context` 构成与 `/compact`、独立运行（`claude-bridge serve / worker`）与嵌入现有 FastAPI 应用
