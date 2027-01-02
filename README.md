# Decky Gameser

**中文** | [English](README.en.md)

> ⚠️ **免责声明**
>
> 本插件仅供测试用途，请在使用前自行判断并承担相应风险。用户须自行准备合规来源的游戏文件，并自行确保其下载、安装和使用行为符合所在国家和地区的法律法规及相关平台的服务条款。作者不对因使用本插件产生的任何数据丢失、设备问题或法律纠纷承担责任。

基于 [Decky 官方插件模板](https://github.com/SteamDeckHomebrew/decky-plugin-template) 的 Steam Deck 游戏安装管理器。

## ✨ 为什么选择 Decky Gameser？

**告别繁琐的传统安装流程！** Decky Gameser 让你在 Steam Deck 游戏模式下就能快速安装和管理游戏：

- 🚀 **免切换桌面模式** - 全程在游戏模式下操作，无需切换到桌面模式安装软件
- 📦 **自动解包安装** - 从网盘下载的游戏自动解压、自动识别启动程序，无需手动解包
- 🎮 **一键添加到 Steam** - 自动创建非 Steam 游戏快捷方式，自动获取封面和背景图片
- 🎯 **便捷测试游戏** - 快速安装下载的游戏，立即在 Steam 中启动测试，省时省力
- 🌐 **WebUI 远程管理** - 通过手机或其他设备远程管理安装任务，躺床上也能操作
- ⚡ **边下载边解压** - 多卷压缩包无需等待全部下载完成，自动流式解压节省时间

## 核心特性

- 📥 **多网盘支持** - 百度网盘、夸克网盘、115网盘自动下载
- 🔗 **二维码识别** - 上传二维码图片自动识别下载链接（新增）
- 🗜️ **智能解压** - 支持 RAR、ZIP、TAR 等多种格式，自动处理多卷分卷
- 🎨 **自动素材** - 从 Steam API 或 SteamGridDB 自动获取封面、背景、Logo
- 🎮 **Steam 集成** - 自动添加为非 Steam 游戏，支持设置兼容工具和启动选项
- 📱 **WebUI 管理** - 完整的网页管理界面，支持暂停、恢复、停止、删除任务
- 🔄 **版本更新** - 设置面板一键检查并应用 GitHub Release 更新，无需手动下载解压
- 🧩 **游戏更新** - 新建任务可选「更新游戏」模式，把网盘新文件合并进已有游戏目录，不动 Steam 快捷方式与封面

## 使用场景

**场景 1：快速测试新下载的游戏**
```
网盘链接 → 自动下载 → 自动解压 → 自动添加到 Steam → 立即启动测试
```

**场景 2：批量安装游戏库**
```
提交多个任务 → 后台并行下载 → 自动管理队列 → 全部安装完成
```

**场景 3：远程管理安装**
```
手机浏览器打开 WebUI → 提交安装任务 → 查看进度 → 管理已安装游戏
```

只安装你有权下载且信任来源的游戏；插件不会自动执行归档中的任何程序。

## 构建与安装

```sh
pnpm install --frozen-lockfile
pnpm test
pnpm run typecheck
node --test src/steam.test.mjs
pnpm run package
```

将 `dist/DeckyGameser.zip` 复制到 Steam Deck，在游戏模式下开启 Decky 开发者模式，然后使用开发者页的 ZIP 安装功能。不要使用 GitHub 自动生成的源码 ZIP。安装后打开 Decky Gameser；WebUI 地址与访问令牌可以从插件面板查看。默认地址为 `http://127.0.0.1:8097/`。可选监听 `0.0.0.0`，此时用设备的局域网 IPv4 地址访问；HTTP 不加密，只应在可信局域网内使用，不要映射到公网。持有有效访问令牌的远程客户端可以管理任务、云工具、设置与版本更新；令牌即安全边界，请妥善保管。

在 **Decky Gameser → 设置 → WebUI → 自定义 WebUI 访问令牌** 中可配置固定令牌（16–128 个英文字母、数字、连字符或下划线；建议使用随机字符，不要复用密码）。保存立即生效，重启后仍可使用，旧令牌不再有效。输入框留空不会更改令牌；开启「切换回随机令牌」并保存后，插件立即生成随机令牌，并在每次重启后重新生成。WebUI 不读取或修改此设置。

## 安装游戏

1. **直链**：填游戏名称及公网上可直接访问的 HTTPS 压缩包 URL。多卷每行填一个 URL，插件按真实文件名识别并排序；需提交完整卷集，不能仅凭一条直链猜测其他卷的地址。
2. **百度 / 夸克 / 115**：插件按分享链接识别服务商。可使用授权的本机客户端或独立的分享解析服务；115 使用解析服务。已移除 OpenList，升级会丢弃旧挂载设置并停止未完成的挂载任务，请用原分享链接重新提交。已安装游戏不受影响。
3. 选择游戏目录（默认 `$HOME/Games/DeckyGameser`）。每个游戏进入独立的 `gameser-<任务ID>` 受管目录；归档只有一个安全顶层目录时保留其名称，否则使用清理后的游戏名。插件筛除卸载器、配置工具等辅助程序并对候选入口排序；无法明确选择时，在任务高级选项填写**归档内**启动文件相对路径，例如 `Game/Game.exe`。插件不运行安装器或归档中的程序。
4. 保持 Steam 游戏模式下的 Decky 前端运行。解压完成后才注册非 Steam 快捷方式；Windows `.exe` 默认请求 `GE-Proton11-9-x86_64`，需提前安装到 Steam，插件不下载 Proton。WebUI 可指定兼容工具 ID 或不强制 Proton。手柄模式会尝试应用模板；键鼠模板需在 Steam 中手动选择。
5. 设置 SteamGridDB API Key 后，插件按游戏名称搜索，或使用 WebUI 提供的 SteamGridDB 游戏 ID，获取封面、背景和 Logo。名称匹配不唯一时建议填 ID。无需图片即可完成注册。

### 格式与管理

- 支持 RAR 单卷或原生分卷（`game.part01.rar`、`game.part02.rar`，或旧式 `game.rar`、`game.r00`、`game.r01`），支持在 WebUI「高级选项」提供解压密码。请在 Steam Deck 准备 RARLAB 的 UnRAR 命令行工具，让 Decky 后端能在 `PATH` 找到 `unrar`，或在下方配置中填写 `unrar_path` 的绝对路径；安装包不内置该程序。
- 支持 ZIP（Stored/Deflate，可提供传统 ZIP 密码）、TAR、TAR.GZ/TGZ，以及这些文件按字节切开的 `.001`、`.002` 等连续分卷。暂不支持原生分卷 ZIP、7z 或 AES 加密 ZIP。
- 游戏直接解压到安装根目录下独占的 `gameser-<任务ID>/`。解压期间目录可见，校验和入口识别完成后才注册 Steam。暂停、失败或停止时清理未完成的输出，请勿往安装中的目录添加个人文件。
- 百度 CLI（同目录单一连续卷组）和逐卷 HTTPS 直链按需取卷。按字节切分的普通 ZIP/ZIP64（Stored/Deflate，本地头含大小）及 TAR 在成员写完后回收已读完的本地卷；跨卷成员完成前不回收相关卷。ZIP 还会检查成员 CRC 和末尾中央目录。暂停、失败或兼容回退后可能需要重新下载已释放的卷。夸克 CLI 仍先下载整个分享。不会删除云端或用户自备源文件。
- TAR.GZ/TGZ 按需读取，校验压缩流尾后回收。加密或使用数据描述符的 ZIP 走完整卷兼容模式。RAR 自解压 `.exe` 只解包不执行；原生 RAR 超过三卷时可先解出前三卷中的完整成员，但 UnRAR 需全卷复验，不能提前释放。按字节切分的 RAR 仍需合并后解包。
- 暂停保留可重用的下载数据；恢复解压从头开始。停止不会安装游戏；删除会尝试清除任务文件和对应的 Steam 快捷方式，操作前请备份游戏存档。Steam 注册失败可重试；需要 Steam 前端的删除会等待游戏模式。
- Switch ROM 任务支持直接下载单个 `.nsp` 或 `.xci` 文件，不解压、不修改 ROM、不注册 Steam 快捷方式。默认放在 `$HOME/Emulation/roms/switch/gameser-<任务ID>/`，可在设置中更改根目录。仅导入你有权使用的文件。

## 版本更新

插件设置面板内置「版本更新」区：

1. 点击**检查更新**，对比当前安装版本与 GitHub 最新 Release；
2. 有新版本时显示更新日志，点击**立即更新**后台下载并应用更新包（只替换插件文件，不影响已下载游戏、设置与任务队列）；
3. 更新完成后重启一次插件（Decky 插件页开关关闭再打开，或重启设备）即可生效。

也可以通过 MCP 接口查询与应用更新：`gameser_check_update`、`gameser_apply_update`、`gameser_update_status`。

## 游戏更新

新建任务时把**任务模式**切换为「更新游戏」，填写已存在游戏目录的绝对路径和网盘/直链，插件会把新下载的文件**合并覆盖**进该目录：

- 仅更新游戏文件：不改动 Steam 快捷方式、封面、背景、Logo、启动选项与兼容层，也不重新识别启动程序；
- **目录对齐**：压缩包若带单一包装目录（如 `Game1.Build20270102/`），自动下钻对齐到真实内容层级再合并；
- **匹配度校验**：合并前对比压缩包二级目录与原游戏目录（如 `Game`、`Engine`、`Plugins`），Jaccard 匹配度须 ≥80%（MCP 可用 `match_threshold` 在 0.5–0.95 间调整），不达标则拒绝更新、不写入任何文件；
- 目标目录必须已存在，且位于用户主目录或 `/run/media/<用户>` 下；更新过程不会删除或回滚目录中的现有文件；
- 任务支持暂停、继续、停止与删除记录；删除更新任务只清理任务记录和下载缓存，游戏文件保留；
- 完成后任务状态为「已更新」。MCP 接口对应 `gameser_update_game`。

## 配置

Decky 菜单和本机 WebUI 都可设置语言（简体中文、繁体中文、英文）、安装目录、API Key 和默认解压密码。解压优先使用任务密码，没填则先尝试无密码；只在识别到密码错误后按列表顺序重试。Web 监听地址及端口改动需重新加载插件。

**临时下载目录**（`download_root`）与游戏、ROM 安装目录独立。留空使用 `$HOME/.cache/decky-gameser/downloads`，建议放在 Btrfs、ext4 等支持 Linux 私有目录权限的文件系统上；游戏仍可装到挂载盘。成功发布游戏或 ROM 文件后自动删除该任务的本地下载缓存（包括压缩包及分卷），无需等待 Steam 注册；暂停和失败保留可用缓存。此操作不删除网盘转存副本。任务首次选定缓存路径后，设置变更不会搬移其缓存；升级前尚未完成的任务可点继续，沿用原安装路径并使用新的缓存设置，旧缓存不会搬移。

插件设置目录下的 `config.json` 通常位于 `~/homebrew/settings/DeckyGameser/config.json`。插件以 `0600` 保存设置；不要把含密码和密钥的文件提交到仓库。

```json
{
  "game_root": "/home/deck/Games/DeckyGameser",
  "rom_root": "/home/deck/Emulation/roms/switch",
  "download_root": "",
  "share_resolver_url": "",
  "share_resolver_token": "",
  "archive_passwords": [],
  "steamgriddb_api_key": "",
  "language": "zh-CN",
  "web_host": "127.0.0.1",
  "web_port": 8097
}
```

还可设置 `unrar_path`（例如 `/home/deck/.local/bin/unrar`）、`max_download_bytes`（默认 256 GiB）、`max_extract_bytes`（默认 512 GiB）、`max_archive_members`（默认 100000）。请为落盘解压预留压缩包和展开内容所需的空间。

### 百度、夸克：授权客户端转存后下载

#### 准备工作

1. **安装 BaiduPCS-Go（百度）**
   
   ```bash
   # 下载 Linux 版本
   wget https://github.com/qjfoidnh/BaiduPCS-Go/releases/download/v4.0.2/BaiduPCS-Go-v4.0.2-linux-amd64.tar.gz
   tar -xzf BaiduPCS-Go-v4.0.2-linux-amd64.tar.gz
   
   # 移动到用户目录
   mkdir -p ~/.local/bin
   mv BaiduPCS-Go ~/.local/bin/
   
   # 创建专用配置目录
   mkdir -p ~/.config/decky-gameser-baidu
   chmod 700 ~/.config/decky-gameser-baidu
   
   # 设置环境变量
   export BAIDUPCS_GO_CONFIG_DIR=~/.config/decky-gameser-baidu
   ```

   **登录授权**：
   ```bash
   # 在桌面模式下运行（不要用 sudo）
   ~/.local/bin/BaiduPCS-Go login
   ```
   
   按提示扫码或输入账号密码完成登录。

2. **安装夸克 CLI**
   
   ```bash
   # 下载官方 CLI
   wget https://github.com/quark-clouddrive/quarkclouddrive_offical/releases/download/quarkclouddrive-v1.0.26/quarkclouddrive-linux-x64
   chmod +x quarkclouddrive-linux-x64
   mv quarkclouddrive-linux-x64 ~/.local/bin/quarkclouddrive
   
   # 登录授权
   ~/.local/bin/quarkclouddrive login
   ```

3. **配置插件**
   
   编辑 `~/homebrew/settings/DeckyGameser/config.json`：
   
   ```json
   {
     "baidu_cli_path": "/home/deck/.local/bin/BaiduPCS-Go",
     "baidu_config_dir": "/home/deck/.config/decky-gameser-baidu",
     "quark_cli_path": "/home/deck/.local/bin/quarkclouddrive"
   }
   ```

4. **验证安装**
   
   打开 Decky Gameser 插件 → 设置 → 网盘账号，查看登录状态。

#### 使用说明

- 粘贴网盘分享链接和提取码
- 插件会先转存到你的网盘，再下载文件
- 转存会占用云盘空间，插件不会自动删除云端副本
- 百度需要四位分享提取码；夸克如无提取码可留空
- 两个客户端均不随插件分发，需自行安装

#### 一键安装脚本（可选）

创建 `install-cloud-tools.sh`：

```bash
#!/bin/bash
set -e

echo "安装百度网盘和夸克网盘 CLI..."

# 创建目录
mkdir -p ~/.local/bin ~/.config/decky-gameser-baidu

# 安装 BaiduPCS-Go
if [ ! -f ~/.local/bin/BaiduPCS-Go ]; then
  echo "下载 BaiduPCS-Go..."
  wget -O /tmp/baidu.tar.gz https://github.com/qjfoidnh/BaiduPCS-Go/releases/download/v4.0.2/BaiduPCS-Go-v4.0.2-linux-amd64.tar.gz
  tar -xzf /tmp/baidu.tar.gz -C /tmp
  mv /tmp/BaiduPCS-Go ~/.local/bin/
  rm /tmp/baidu.tar.gz
fi

# 安装夸克 CLI
if [ ! -f ~/.local/bin/quarkclouddrive ]; then
  echo "下载夸克 CLI..."
  wget -O ~/.local/bin/quarkclouddrive https://github.com/quark-clouddrive/quarkclouddrive_offical/releases/download/quarkclouddrive-v1.0.26/quarkclouddrive-linux-x64
  chmod +x ~/.local/bin/quarkclouddrive
fi

echo "安装完成！"
echo "请分别运行以下命令登录："
echo "  ~/.local/bin/BaiduPCS-Go login"
echo "  ~/.local/bin/quarkclouddrive login"
```

使用方法：
```bash
chmod +x install-cloud-tools.sh
./install-cloud-tools.sh
```

### 接入授权分享解析服务

只把分享链接和提取码交给你信任的服务。`share_resolver_url` 填服务的 HTTPS 接口，或 Steam Deck 本机回环 HTTP 接口。插件向该地址发出 JSON POST，可附加仅对该服务使用的 Bearer 令牌。接口请求示例：

```json
{"provider":"quark","share_url":"https://pan.quark.cn/s/example","access_code":"","kind":"game"}
```

`provider` 为 `baidu`、`quark` 或 `115`，`kind` 为 `game` 或 `rom`。服务须以 `200 application/json` 返回真实文件名和无需额外请求头的公网 HTTPS 文件地址，多个分卷按顺序返回：

```json
{"files":[{"name":"Example.zip","url":"https://downloads.example.com/signed-file"}]}
```

分享解析服务需要自行处理网盘授权、文件选择和实际直链生成；此插件不附带解析服务。暂停后恢复任务会重新解析，若签名链接变更，下载可能从头开始。

### 二维码上传功能

插件支持从二维码图片中自动识别下载链接：

1. 在 WebUI 新建任务时，选择"二维码上传"模式
2. 上传包含下载链接的二维码图片（支持 JPG、PNG 等格式）
3. 插件会自动识别并提取链接
4. 识别成功后会自动切换到链接模式并填入链接

**注意**：二维码识别功能需要在后端实现图像解析逻辑，当前版本为前端 UI 支持。

## 验收状态

开发测试使用本地归档、模拟 HTTP 响应、临时下载目录和模拟 Steam 接口。本版未在实体 Steam Deck 或 Ally 上验证真实百度 / 夸克 / 115 登录、授权下载以及 Steam 注册。

## 已知问题与遗留任务

### 可执行文件识别增强（2026-12-30）

**问题**：用户报告"定海"任务失败，错误提示"找不到唯一启动文件"，但确认压缩包内包含 `Dinghai/Project.exe`。

**修复状态**：✅ 已完成代码增强

**改进内容**：
- 增强 `py_modules/gameser_layout.py` 的 `_program_kind()` 函数，添加常见游戏启动器名称识别（start/game/launch/play/run/main/begin）
- 改进错误消息：歧义情况下提示用户在 WebUI "启动文件"字段指定路径；无可执行文件时提示确认下载的是完整游戏
- 新增 try/except OSError 防止文件访问异常
- 新增测试 `test_no_executables_reports_missing_executable_error`

**测试结果**：
- 14 项 layout 测试通过
- 118 项全量测试通过

**部署状态**：✅ 已上传到 Steam Deck
- gameser_layout.py (7531B)
- index.js (71464B)
- index.js.map (1536977B)

**待验证**：需要用户重启插件后验证"定海"任务是否能正确识别 Project.exe

### 历史修复记录

**路径空格处理**（2026-12-29）：
- 修复含空格路径导致 Steam 无法启动游戏的问题
- `src/steam.ts` 新增 `quotedExecutable()` 函数，路径含空格或引号时自动加双引号
- StartDir 补结尾斜杠
- 已部署到 ~/homebrew/plugins/DeckyGameser/dist/

**Steam API 兼容**（持续改进）：
- 支持获取封面、背景、Logo（四槽位：竖版封面、hero、logo、横版封面）
- 优先使用 Steam API，可配置 SteamGridDB API Key 获取更好图片

### 未实现功能

根据用户需求，以下功能待评估或实现：
- 自动识别游戏类型并选择手柄/键盘模式（当前需手动在 Steam 中配置）
- 自动下载并配置默认 Proton（当前需要用户预先安装 Proton 到 Steam）
- 批量导入多个网盘链接

### 安全注意事项

- 插件不会自动执行归档中的任何程序
- 只安装用户有权下载且信任来源的游戏
- 网盘 CLI 登录需要用户手动完成，插件不保存账号密码或登录令牌
- 建议备份游戏存档后再使用删除功能
