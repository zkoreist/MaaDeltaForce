<!-- markdownlint-disable MD028 MD029 MD033 MD041 -->
<div align="center">
  <img alt="MaaDeltaForce LOGO" src="./resource/image/brand/maadf-logo-512.png" width="240" height="240" />

# MaaDeltaForce

  <p align="center">
    <em>✨《三角洲行动》特勤处后台自动化小助手 ✨</em>
    <br />
    <br />
    <a href="https://github.com/quensol/MaaDeltaForce/releases/latest"><strong>下载最新版</strong></a>
    ·
    <a href="./CHANGELOG.md">更新日志</a>
    ·
    <a href="https://github.com/quensol/MaaDeltaForce/issues">反馈 Bug / 提建议</a>
  </p>

  <p align="center">
    <img alt="Platform" src="https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D7?style=flat-square&logo=windows" />
    <img alt="Language" src="https://img.shields.io/badge/Language-Python%203.11%20%2F%20Pipeline-3776AB?style=flat-square&logo=python&logoColor=white" />
    <a href="https://github.com/quensol/MaaDeltaForce/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/github/license/quensol/MaaDeltaForce?style=flat-square" /></a>
    <br />
    <a href="https://maafw.com/" target="_blank"><img alt="MaaFramework" src="https://raw.githubusercontent.com/MaaXYZ/MaaFramework/refs/heads/main/docs/static/maafw.svg" /></a>
    <a href="https://github.com/quensol/MaaDeltaForce/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/quensol/MaaDeltaForce?style=flat-square&label=release&color=0B8A68" /></a>
    <a href="https://github.com/quensol/MaaDeltaForce/releases"><img alt="Downloads" src="https://img.shields.io/github/downloads/quensol/MaaDeltaForce/total?style=flat-square&color=0B8A68" /></a>
    <br />
    <img alt="Commit Activity" src="https://img.shields.io/github/commit-activity/m/quensol/MaaDeltaForce?style=flat-square&color=darkgreen" />
    <a href="https://github.com/quensol/MaaDeltaForce/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/quensol/MaaDeltaForce?style=flat-square&logo=github&color=darkgreen" /></a>
  </p>

基于 [MaaFramework](https://github.com/MaaXYZ/MaaFramework) 强力驱动！  
免装游戏本体 · 720p 后台云游戏收菜 · 实时最高时薪制造 · 开源免费 🎉

</div>

> [!Caution]
> 本项目**完全免费开源**，请务必仅从 [GitHub Releases](https://github.com/quensol/MaaDeltaForce/releases) 等官方渠道下载（每个版本均提供 `SHA256SUMS.txt` 校验文件）。切勿轻信任何二次打包、收费代售或第三方网盘来源，谨防捆绑木马或使用过期版本。

> [!Tip]
> 本项目正处于持续迭代中，内置**一键增量自动更新**与**软件内脱敏反馈**功能：
>
> - 遇到识别异常或功能建议，可直接在软件侧边栏点击「反馈」一键提交（自动脱敏、国内直连、无需 GitHub 账号），也可以前往 [GitHub Issues](https://github.com/quensol/MaaDeltaForce/issues) 反馈；
> - 欢迎各路大佬提交 PR，一起把 MaaDeltaForce 做得更稳、更好用！

---

## ✨ 功能一览

- ☁️ **免装本体 · 真后台运行不抢键鼠**
  - 内置轻量 720p 腾讯 START 云游戏外壳（Edge WebView2），通过 Win32 `PrintWindow` 后台抓帧 + `PostMessage` 后台交互运行；
  - 无需安装几十 GB 的游戏本体，公司电脑或轻薄本也能直接收菜，挂机时正常办公、刷剧、打别的游戏互不干扰；
  - 严格隔离 `DeltaForce CloudShell` 窗口标题，与 MaaEnd 等其他云游戏助手同时运行时互不冲突。
- 🖥️ **本地 PC 客户端 · 1–5 个 QQ 轮换**
  - 已安装国服游戏的电脑可通过三角洲独立登录器或 WeGame 游戏库切换账号，核对游戏内 CN-UID 后按各号的完工时间收菜。支持前台模式，并提供可在办公时试用的后台模式。首次使用请先[绑定本地账号](#native-qq-rotation)。
- 🚀 **全流程自动进特勤处**
  - 启动任务时自动拉起/连接 START 云游戏窗口，自动处理启动、加载、排队、进入烽火地带、跳过活动弹窗与 3D 备战室，直达特勤处制造页面。
- 📈 **联机实时最高时薪 & 自动顺延**
  - 接入 [moligod.com](https://moligod.com/) 实时特勤处制造行情，自动计算 **技术中心 / 工作台 / 制药台 / 防具台** 每小时净利最高的产品，完整适配新版「一键补齐清单」自动开造；
  - 遇到未解锁、等级不足或市场买不到的条目时自动持久化排除并顺延下一个备选；同时支持自定义静态制造队列。
- ⏱️ **无人值守循环 & 自动退游省时长**
  - 开启「无人值守循环」后，4 个工作台造完只要距离下次收菜超过设定阈值（默认 `10 分钟`），自动通过 `Shift+Tab` 安全退出云游戏释放云游戏时长；
  - 快完工前（默认提前 `2.5 分钟`）自动重连上线收菜，轻松实现一天三收且不心疼云游戏时长；倒计时按绝对时间戳持久化，重启或休眠恢复后依旧准确。
- 🛡️ **零仓库售卖 & 满仓安全保护**
  - 软件**不包含任何进入仓库和售卖物品的逻辑**；
  - 领取产物时实时监测瞬时「仓库空间不足」提示，遇到爆仓只会自动跳过满仓工作台并继续其余部门，同时支持本地告警与飞书 / 钉钉 / 通用 Webhook 推送提醒手动清仓。
- 🖥️ **Windows 11 Fluent 桌面控制台**
  - 基于 `PySide6-Fluent-Widgets` 构建，提供总览仪表盘、4 制造台实时倒计时、4 档实时画面预览（最高 `每 1/3 秒` 进程内毫秒级抓帧，零写盘）、实时收益榜、可视化队列编辑器、面向普通用户的可读中文日志与系统托盘驻留。
- 🧭 **新手引导 · 秒级增量热更 · 一键脱敏反馈**
  - 首次启动自带 6 步聚光灯新手引导（设置页可随时重看）；
  - 内置自动更新，便携版优先下载约 **500 KB** 增量热更包原地热替换并保留全部配置与云游戏登录态，强制 SHA-256 校验，自动适配本机代理与国内加速镜像；
  - 内置一键问题反馈，上传或导出前自动抹除游戏 `CNUID` 水印、Windows 用户名、本机路径、Webhook/Token 密钥与聊天文本，绝不打包登录态缓存。

---

## 🚀 食用指南（快速开始）

### 方式一：直接使用发布版（推荐普通用户）

无需安装 Python，无需配置任何环境，解压即用：

1. 前往 [GitHub Releases](https://github.com/quensol/MaaDeltaForce/releases/latest) 下载最新版本：
   - **便携版（推荐）**：`DeltaForceMaa-vX.Y.Z-win64-portable.zip`，解压到任意无中文/权限限制目录后双击 **`DeltaForceMaa.exe`**；
   - **安装版**：`DeltaForceMaa-Setup-vX.Y.Z.exe`，按向导安装即可。
2. 首次启动会弹出 6 步新手引导，按提示点击「启动云游戏外壳」，在弹出的 720p 腾讯 START 云游戏窗口中登录你的游戏账号（登录态会自动保存在本地）。
3. 回到控制台点击「**启动无人值守循环**」或「**单次收菜并制造**」即可全自动运行。

### 💡 运行环境要求

- **操作系统**：Windows 10 / Windows 11（64 位）
- **运行组件**：系统自带 Microsoft Edge WebView2 Runtime（Win10/11 默认已安装）
- **账号要求**：拥有腾讯 START 云游戏《三角洲行动》国服登录资格

### 腾讯 START 云游戏 QQ 轮换

1. 在总览的「QQ 账号」里选择启用数量（1–5）。账号 1 沿用原来的登录态和制造队列。新增账号会用账号 1 当前的制造配置作为初始设置，之后各自记录队列和进度。
2. 首次为每个账号登录时，选中对应账号，点击「启动云游戏外壳」，在腾讯 START 窗口里扫码登录。有其他账号窗口打开时，程序会先退出并关闭那个窗口。
3. 启用 2–5 个账号后，点击「轮换收菜」可从账号 1 开始依次收菜并制造一次。需要持续挂机时，点击同一行的「**循环轮换收菜**」。例如启用 5 个账号时，首轮按 1 → 2 → 3 → 4 → 5 运行，之后优先处理最早到期的账号。多个账号同时到期时依次处理，每次只运行一个。
4. 循环期间请保持控制台运行，可以最小化到托盘。外壳关闭后，若所有账号都在等待，总览会显示下一次处理的账号和时间。收菜和等待期间均可点击「停止任务」结束循环。

每个账号沿用单账号循环的等待规则，按最早剩余时间加 30 秒安排下次收菜。如果没有进行中的制造任务，满仓或候选均未能开工的账号会按自己的重试间隔复查。

当前账号最先到期时，如果等待时间较短或关闭了自动退游，程序会留在该账号在线保活。如果开启了自动退游且等待达到该账号的阈值，程序会退游并按配置提前唤醒。其他账号更早或同时到期时，程序会先确认当前账号已退游并关闭外壳，再切换账号。

登录失效或需要安全验证时，程序在确认退游并关闭外壳后跳过该账号，继续处理其余账号。要恢复该账号，先停止循环，选中它并完成登录或验证，再启动循环。若无法确认退游或外壳关闭，整个轮换会暂停。

只想挂当前选中的账号时，使用总览上方的「当前账号无人值守循环」。

<a id="native-qq-rotation"></a>

### 本地 PC 客户端 QQ 轮换（1–5 个账号）

本地模式从已安装的国服三角洲独立登录器或 WeGame 启动游戏，使用原有的特勤处 OCR、静态队列或 moligod 行情规划，无需 START 时长。游戏使用 16:9 窗口或无边框窗口。默认模式需要桌面解锁，切号和收菜时使用前台键鼠。

1. 如果游戏启动器要求管理员权限，请先退出 MaaDeltaForce，然后右键源码版的 `start_gui.bat` 或发行版的 `DeltaForceMaa.exe`，选择「以管理员身份运行」。在设置里选择「本地游戏客户端」，源码版对应 `prod` 环境的 `native` 控制器。
2. 在 WeGame 登录准备轮换的 1–5 个 QQ，然后退出游戏。自动绑定需要能在快捷登录列表的一屏内看到各账号的完整号码。首次登录、扫码及腾讯要求的安全验证由本人完成。
3. 在总览把「启用数量」设为列表中的账号数，点 **自动绑定已登录的 QQ**，保持桌面解锁。程序会从 WeGame 右上角头像进入「切换用户」，逐个选中 QQ，从游戏库打开《三角洲行动》，读取 CN-UID 后退游。如果后台读不到头像菜单，首次绑定会在桌面空闲 5 秒后短暂使用前台点选，再归还原窗口和光标。游戏首次进场也可能短暂使用前台。总览显示当前进度和停止原因。
4. 每个角色连续两帧核对一致，且各 QQ 对应不同角色后，程序保存绑定。新账号按首次读到的列表顺序分配到空槽，已绑定的角色沿用原来的槽位。列表数量不符、号码掩码或界面无法确认时会暂停。槽位编号也决定已有制造队列和进度，从云端迁移时请核对顺序。
5. 绑定完成后即可点 **循环轮换收菜**。单独点「测试启动」可以确认当前账号能打开新的游戏窗口。开发或验收时，也可以运行 `python -m agent.wegame_auto_bind --count 3 --verify-cycle`，让程序在保存前按 1 → 2 → 3 → 1 再次启动、核对角色并退游。绑定使用的按钮小图和角色信息保存在本机 `config/accounts/native/`。

在一台 Windows 电脑上实测，WeGame 快捷登录列表中的三个 QQ 均已自动绑定。用保存的配置连续执行 **1 → 2 → 3 → 1**，四次均在本地游戏中核对到预期角色并正常退游，全程 5 分 37 秒。此次实测覆盖登录与切号，未执行领取、购买或制造。五账号顺序另有自动化测试覆盖。

启动器按钮会先匹配再点击。游戏内连续两帧核对完整 CN-UID 后才开始制造，交接时正常请求退出游戏，等本轮绑定的游戏进程确实结束后才启动下一号。轮换遵循各号的完工时间、短等保活和长等退游设置。身份读不到、不一致或需安全验证的账号在确认客户端退出后跳过。启动器界面变化、游戏需要更新或无法确认进程退出时会暂停，前台模式还要求启动器按钮可见。主动停止时如果客户端仍在运行，下次轮换前请先退出游戏。

**使用独立登录器或编辑已有配置**。点「绑定当前本地账号」可打开原来的录制流程。WeGame 引导首页可选「其他启动器或手动设置」。独立登录器使用本机的 `delta_force_launcher.exe`。手动设置时用 F8 记录按钮，用 Shift+F8 记录目标 QQ 号码。若冷启动会先显示登录页，可将该页的第一步设为登录页起点。已有绑定继续使用原配置。

**WeGame 启动方式**。引导默认通过游戏库启动。程序按记录选中 QQ 并登录，在游戏库核对《三角洲行动》和启动按钮后点击，等本地游戏窗口出现。已有配置中启用「通过 WeGame 直启《三角洲行动》」的账号仍会先发送协议请求，45 秒内未发现游戏进程时使用已录制的后备按钮。

#### 在日常使用的电脑上循环收菜

**边办公边收菜（实验）**。在「设置 → 自动化与控制器」选择本地客户端，打开「本地后台收菜（实验）」。启动器关闭时，程序会自动打开绑定的入口。启动器和游戏可以被办公窗口遮挡，游戏须使用窗口或无边框模式。若启动器以管理员身份运行，控制台也需要以管理员身份启动。

云游戏能在后台操作，依赖外壳把窗口消息转换为 WebView2 浏览器输入事件。START 使用持久的网页会话，登录过期时原流程会停下来等待扫码。本地游戏使用 Unreal 窗口，原项目为它配置了 DXGI 截图和 `Seize` 前台输入。两端共用 OCR 导航节点，例如同时匹配「常驻」「战役」「烽火地带」「前往游玩」后才操作对应按钮。moligod 的行情快照用于选择制造品，领取和开造仍在游戏画面内完成。[外壳输入桥](https://github.com/MaaEnd/MaaEnd/blob/8bd22458ddc77dff5925b1b7ff8ac236e184e89c/CloudShell/src/InputBridge.cpp#L394-L459) · [原版控制器](https://github.com/quensol/MaaDeltaForce/blob/5c8900f331d407684321e70b2af27c108a51b000/maa_runner.py#L271-L305) · [模式选择](https://github.com/quensol/MaaDeltaForce/blob/5c8900f331d407684321e70b2af27c108a51b000/resource/pipeline/mode_select.json#L79-L100) · [START 登录判断](https://github.com/quensol/MaaDeltaForce/blob/5c8900f331d407684321e70b2af27c108a51b000/resource/pipeline/cloud_start.json#L137-L156)

国服独立登录器实测可以从已登录的 QQ 启动游戏。模式选择页能后台识别，但后台鼠标消息和定向触控都未证实进入下一页。改用前台输入后，实际走通了「前往游玩 → 备战 → 特勤处 → 制造总览」。把办公应用切回前台后，也实测通过后台返回键和导航标签离开并重新进入了制造总览。这次实测只验证页面导航。要单独检查当前版本的模式页，可运行 `python -m agent.native_background_probe --mode-select`；加 `--read-only` 可只验证四个识别标志。

在设置中开启 **空闲时借用前台进入特勤处** 后，程序会根据当前页面进场。在「烽火地带」模式页，它先在后台识别并尝试一次「前往游玩」。游戏若已进入确认页或备战大厅，便从当前页面继续。若点击后仍稳定停在原页，程序才等桌面解锁、键鼠连续空闲 5 分钟且没有全屏或演示，临时借用前台执行这一步。输入完成就交还原办公窗口，随后在后台等待加载、识别下一页。后续的确认、备战导航和特勤处标签同样优先使用后台；每个页面每轮只尝试一次后台输入。已在制造总览时直接核对本槽位的 CN-UID。主动切走、无法确认页面或无法交还窗口时，本轮暂停。该选项默认关闭。

这个选项也适用于 WeGame 游戏库的切号步骤。如果后台点击头像后无法识别「切换用户」，到期账号会排队，等桌面空闲 5 分钟后再短暂使用前台打开头像菜单。QQ 选择、登录及角色核对继续按原步骤执行。

运行日志会记录游戏进场借用前台的动作和用时，从切到游戏开始，计到交还办公窗口为止。如果游戏明确提示「账号已经在其它设备登录」，轮换会保留当前客户端并暂停，以免后续自动重登与另一台设备争用账号。

1. 轮换启动的游戏若使用 4:3 等比例，控制台会尝试缩小游戏窗口至 16:9，并核对客户区尺寸后再继续。桌面分辨率由 Windows 保持。要检测手动打开的游戏，请先使用 16:9 窗口进入特勤处制造总览，切回控制台，在设置里点「检测当前游戏」。诊断通过后台截图识别总览，用返回键和导航标签尝试往返，并在运行日志记录结果。源码版也可运行 `python -m agent.native_background_probe`，加 `--read-only` 可单独验证画面识别。
2. 检测结束后退出手动打开的游戏。总览的「轮换收菜」会按已绑定的 1–5 个槽位各跑一次。「循环轮换收菜」会在完工时处理到期账号，使用键鼠办公时也可以开始。每号收完即退出客户端。启动器或游戏自行置前时，程序会尝试恢复启动前的办公窗口。如果 Windows 拒绝切换，桌面闲置时仍可继续；检测到用户在这个置前窗口输入时会暂停。
3. 需要从睡眠唤醒时，再打开「定时唤醒」。Windows 要求 PIN 时，账号排队保留到本人解锁。只开启后台模式时，电脑自行醒来后也会补处理已到期的账号。

后台兼容性取决于客户端能否在被遮挡时提供游戏画面并处理窗口消息。持续黑屏、关键页面无法确认或启动器控件无法唯一匹配时，查看运行日志并按提示检查窗口。原 START 外壳也将操作发给自己的窗口，办公时无需等待键鼠空闲。整机睡眠会暂停本机控制程序；START 外壳在 Windows 锁屏后能否持续出帧尚未验证。 [Windows 窗口截图](https://learn.microsoft.com/zh-cn/windows/win32/api/winuser/nf-winuser-printwindow) · [Windows 窗口消息及权限](https://learn.microsoft.com/zh-cn/windows/win32/api/winuser/nf-winuser-postmessagew)

**空闲时使用前台键鼠**。保留默认前台模式时，可以这样安排定时唤醒：

在「设置 → 自动化与控制器」打开 **空闲收菜 · 定时唤醒**，然后从总览启动本地循环。它适用于 1–5 个已绑定账号，也可以只循环当前已绑定的账号。这个开关默认关闭。

- **正在用电脑时**，到期账号留在队列中。每次启动一个账号前，控制台会等当前桌面解锁、键鼠连续空闲 5 分钟，并检查 Windows 报告的演示或保持亮屏请求。长时间看视频是否会被识别，取决于播放器有没有向系统报告占用。已开始的切号和收菜仍是前台操作。Windows 会把部分程序生成的键鼠事件计入空闲计时，因此上一号操作也可能推迟下一号。 [Windows 空闲时间检测](https://learn.microsoft.com/zh-cn/windows/win32/api/winuser/nf-winuser-getlastinputinfo) · [ActivityWatch 的键鼠空闲检测](https://github.com/ActivityWatch/aw-watcher-afk/blob/master/docs/windows-input-diagnostic.md)
- **等制造完工时**，每号收完即退游，停止在线保活，按各账号中最早的下次收菜时间向 Windows 请求唤醒。保持控制台运行即可，可以放在托盘。电脑是否自动睡眠、多久睡眠，沿用 Windows 电源计划和其他应用的电源请求。点「Windows 电源设置」能查看睡眠时间。若设为「从不」，可自行从开始菜单选择睡眠。 [Windows 唤醒定时器](https://learn.microsoft.com/zh-cn/windows/win32/api/synchapi/nf-synchapi-setwaitabletimer)
- **醒来后**，如果 Windows 显示锁屏或登录页，任务会等本人解锁并再次空闲后继续。若一晚都保持锁屏，收菜也会顺延到下次解锁。应用关闭、注销或关机后，需重新打开控制台并启动循环。
- **临时要用电脑时**，如果游戏已打开，可以切回自己的应用。控制台检测到游戏失去前台或桌面锁定，会暂停本次轮换。用完电脑后请先检查并退出留在桌面上的游戏，再启动循环。轮换开始前已有游戏运行时，控制台会等它退出。

首次可选一个账号试跑。等总览出现下次收菜时间后，在管理员终端运行 `powercfg /waketimers` 检查活动的唤醒定时器。有方便验证的等待间隔时，可从开始菜单选择「睡眠」，醒来后用 `powercfg /lastwake` 查看唤醒来源。能否按时唤醒取决于硬件、睡眠状态，以及当前接电或电池电源计划是否允许唤醒定时器。 [powercfg 命令说明](https://learn.microsoft.com/zh-cn/windows-hardware/design/device-experiences/powercfg-command-line-options)

---

## ❓ 常见问题

<details>
<summary><strong>🤔 找不到怎么启动 / 可以直接 git clone 跑吗？</strong></summary>

普通用户请直接前往 [Releases](https://github.com/quensol/MaaDeltaForce/releases/latest) 下载打包好的便携版 `.zip` 或安装包 `.exe`，解压后双击 `DeltaForceMaa.exe` 即可；仅在需要参与开发或自行构建时再克隆源码仓库。

</details>

<details>
<summary><strong>🛡️ 软件会动我的仓库或者卖东西吗？</strong></summary>

**不会。** 本项目只操作特勤处制造页面，代码中不包含任何进入仓库、整理或售卖物品的逻辑。若仓库已满，程序会自动识别提示、跳过满仓的工作台并发送提醒，由你本人上线手动清仓。

</details>

<details>
<summary><strong>⏱️ 为什么制造完后云游戏自己退出了？</strong></summary>

这是「无人值守循环」的**省时长保护机制**。当 4 个工作台都在制造中且距离最早完工超过 10 分钟时，软件会自动通过 `Shift+Tab` 安全退出云游戏释放时长，并在快完工前提前 2.5 分钟自动重连上线收菜。触发阈值和提前量均可在设置页按需调整。

</details>

<details>
<summary><strong>🐛 遇到卡住、识别不准或 Bug 怎么反馈？</strong></summary>

请直接点击软件侧边栏底部的「**反馈**」（或日志页右上角的「**反馈问题**」），简述现象后点击提交即可：
- 支持直传云端反馈服务（国内直连，无需注册 GitHub 账号）；
- 也可选择本地导出脱敏诊断 `.zip` 后附在 [GitHub Issues](https://github.com/quensol/MaaDeltaForce/issues) 中；
- 提交前会自动对截图 `CNUID` 水印、本机路径、用户名与 Webhook 密钥进行脱敏处理。

</details>

---

## ⚠️ 免责声明与风险提示

> [!Note]
> 本软件为第三方自动化工具，仅通过视觉识别与窗口消息模拟常规点击交互，用于简化《三角洲行动》特勤处的重复性收菜与制造操作。本软件**不会**读取或修改游戏内存、文件与网络封包，亦不包含任何局内战斗辅助功能。
>
> 本项目遵循 [MIT License](./LICENSE) 完全开源、免费，仅供个人学习与技术交流使用，请勿用于任何商业或营利性用途。

> [!Caution]
> 使用任何第三方自动化脚本工具均可能触发游戏运营商用户协议中的相关限制条款。**请在充分了解潜在风险的前提下自行决定是否使用，因使用本软件所产生的任何账号异常、收益损失或其他后果均由使用者自行承担，与本项目及开发者无关。**

---

## 💻 开发者指南

如果你想从源码运行、二次开发或自行构建 Windows 便携包，可以展开下方说明：

<details>
<summary><strong>展开：源码运行、打包构建与目录结构</strong></summary>

### 1. 源码开发环境运行

需要 Python 3.11（推荐使用 [uv](https://github.com/astral-sh/uv) 管理虚拟环境）：

```powershell
# 创建 Python 3.11 虚拟环境并安装依赖
uv venv .venv --python 3.11
uv pip install --python .venv\Scripts\python.exe -r requirements.txt

# 启动桌面 GUI
.\.venv\Scripts\python.exe gui_app.py
# 或直接双击根目录 start_gui.bat
```

### 2. 一键构建 Windows 免依赖便携包 & 增量热更包

需要已安装 `uv` 与 MinGW-w64（`gcc` / `windres`）：

```powershell
.\.venv\Scripts\python.exe -X utf8 tools\build_release.py --version 1.0.2
```

产物输出至 `release\` 目录，包含完整便携包 `DeltaForceMaa-vX.Y.Z-win64-portable.zip` 与轻量增量热更包 `DeltaForceMaa-vX.Y.Z-app-update.zip`。如需构建标准安装包，可使用 Inno Setup 6 编译 [DeltaForceMaa.iss](tools/installer/DeltaForceMaa.iss)。

### 3. 项目目录结构

```text
├── gui_app.py                  # Windows 11 Fluent GUI 主入口
├── maa_runner.py               # MaaFramework 命令行任务运行器
├── launch_cloud_shell.py       # WebView2 云游戏外壳启动器（支持 prod/dev 隔离）
├── capture_screen.py           # 后台截图与 PP-OCRv6 坐标诊断工具
├── cdp_controller.py           # CDP 远程调试控制器（dev 环境使用）
├── fetch_crafting_profits.py   # moligod.com 特勤处实时行情拉取模块
├── interface.json              # MaaFramework ProjectInterface V2 清单
├── config.yaml                 # 特勤处物品词典、基础坐标与匹配阈值
├── user_config.yaml            # 静态制造队列、保活/退游与满仓通知配置
├── CHANGELOG.md                # 语义化版本更新日志（自动联动 Release Notes）
├── agent/                      # MaaFramework CustomAction、自动更新与脱敏反馈模块
├── gui/                        # PySide6-Fluent-Widgets 桌面界面、新手引导与弹窗
├── resource/                   # Pipeline JSON、PP-OCRv6 模型、模板与品牌图标
├── cloud-shell/                # WebView2 云游戏外壳程序与注入脚本
├── cloudflare/                 # Cloudflare Worker + R2 脱敏反馈服务端
├── config/                     # MaaFramework 全局选项与排除清单
├── scripts/                    # 开发调试用辅助脚本
└── tools/                      # 便携包构建、Release Notes 生成与 Inno Setup 脚本
```

</details>

---

## ❤️ 致谢

### 开源项目与数据源

- [**MaaFramework**](https://github.com/MaaXYZ/MaaFramework) — 基于图像识别的跨平台自动化黑盒测试框架
- [**DeltaForceSS**](https://github.com/yi-zelin/DeltaForceSS) — 让我萌生了做一个更方便的特勤处自动化项目的念头，基础物品清单设计也深受启发（本项目已基于 MaaFramework 独立重写全部代码）
- [**MaaEnd**](https://github.com/MaaEnd/MaaEnd) — 使用云游戏进行后台自动化的思路来源于此
- [**PySide6-Fluent-Widgets**](https://github.com/zhiyiYo/PySide6-Fluent-Widgets) — 精美的 Windows 11 Fluent Design Qt 组件库
- [**PaddleOCR**](https://github.com/PaddlePaddle/PaddleOCR) — 高精度 PP-OCRv6 文字识别模型
- [**moligod.com**](https://moligod.com/) — 提供《三角洲行动》特勤处制造实时行情快照数据

### 贡献者

感谢所有参与开发、测试与反馈问题的朋友们！

[![Contributors](https://contrib.rocks/image?repo=quensol/MaaDeltaForce)](https://github.com/quensol/MaaDeltaForce/graphs/contributors)

---

## 🧾 开源协议

本项目基于 [MIT License](./LICENSE) 开源。

---

## ⭐ Star History

如果 MaaDeltaForce 帮你彻底告别了定闹钟收菜的折磨，不妨点个右上角的 **Star** 支持一下！⭐

<a href="https://www.star-history.com/?repos=quensol%2FMaaDeltaForce&type=date&legend=top-left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=quensol/MaaDeltaForce&type=date&theme=dark&legend=top-left" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=quensol/MaaDeltaForce&type=date&legend=top-left" />
    <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=quensol/MaaDeltaForce&type=date&legend=top-left" />
  </picture>
</a>
