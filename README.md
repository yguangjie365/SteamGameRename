# SteamGameRename

[![Tests](https://github.com/yguangjie365/SteamGameRename/actions/workflows/test.yml/badge.svg)](https://github.com/yguangjie365/SteamGameRename/actions/workflows/test.yml)

把 Steam 库里的英文游戏名改成中文——直接改写本机 `appinfo_*.vdf` 缓存，客户端重启后库列表就是中文。

纯本地运行，不上传台账、自定义名称或 Steam 数据。联网仅发生在主动操作：词库更新（下载游戏信息库），或使用行内 AI 搜索（游戏原名与 AppID 进入所选搜索引擎的查询 URL）。

## 它解决什么问题

Steam 官方只对部分游戏提供简体中文名，大量独立游戏、老游戏、DLC 在库里仍是英文。改名工具有两类常见做法：改快捷方式（无效，库列表读缓存）或改客户端资源（侵入性大、随更新失效）。

本项目选择第三条路：解析并改写 Steam 的二进制 appinfo 缓存，在字节层面保证除目标名称字段外一个字节都不变。

## 核心特性

**安全底座（这是整个项目的重点）**

- 自研二进制 VDF 解析器，不依赖第三方黑盒库，完整支持 appinfo v42 的字符串池、索引偏移与双层 CRC32
- 写盘前内存二次解析校验；写入前自动备份，失败自动回滚
- 原子写入（临时文件 + `os.replace`），断电不会留下半个分片
- 建议名称保持原样，**写入必须人工采纳或提交自定义名称**，不提供自动改名通道

**使用体验**

- 编辑流程只保留两种选择：采纳词库建议名称，或提交自定义名称；**采纳与提交自动保存台账**（永久记录，Appinfo 被删或被 Steam 覆盖后可按台账一键恢复），保存台账不会写入 Steam
- 建议名称保持词库原样，不再自动去英文尾、改标点或套用规范化规则
- 原名对照表：始终显示 Steam 最初的英文原名，悬停可看当前名
- 静默同步：Steam 更新覆盖汉化后，一键补回已批准项
- 浏览器界面：系统默认浏览器打开，Steam 退出后自动补写
- 双主题界面（浅色 / 深色，记住偏好）、表格列排序、快捷键（Ctrl+S 保存、/ 搜索、Esc 关弹窗）
- 行内 AI 搜索：🔍 在 Bing / Google 的 AI 模式里提问「Steam 游戏《原名》（AppID N）有官方简体中文名吗？如果没有，国内玩家社区普遍使用的译名是什么？请注明答案是官方中文名还是社区译名。」，同时列出 3DM、游民星空、Bilibili、中文维基百科作为社区来源，带 AppID 避免同名混淆（防止 AI 编造）
- 建议名称只来自游戏信息库 gamedb.db 的 name_cn：有就显示、没有就留空；官方本地化、中文原名和用户自定义名都不进入建议列

**工程细节**

- 分片解析结果按 `(mtime, size)` 增量缓存，Steam 只改 1 个分片时重算约 20 ms
- 游戏信息库 `gamedb.db` 与本地台账 `localgamedb.db` 走 SQLite 按需查询，不整库加载到内存
- 台账与词库统一存入 SQLite；旧 JSON 仅在首次迁移时读取并备份，之后不再作为运行数据源
- 可随时用 `export-ledger` 导出可读 JSON 备份，便于查看、diff 和归档

## 快速开始

需要 **Python 3.11+**，**仅支持 Windows**。

程序依赖 Windows 的 `tasklist` 检测 Steam 进程、依赖注册表定位安装目录，并用 `os.replace` 做原子替换。在 Linux/macOS 上即使指定 `--steam-dir` 也会被写入保护拒绝（因为无法确认 Steam 是否在运行），这是有意为之，不是 bug。

```bash
git clone https://github.com/yguangjie365/SteamGameRename.git
cd SteamGameRename
```

**启动**

双击 **`SteamGameRename.bat`**。程序会启动本地服务并用系统默认浏览器打开界面，无需安装桌面依赖。

关闭浏览器标签页不影响后台服务；点页面右上角「退出服务」即可停止。Steam 退出后会自动补写被覆盖的汉化。

**命令行**

```bash
python src/cli.py scan              # 列出应用与当前名称
python src/cli.py plan              # 预览改名计划
python src/cli.py apply --execute   # 写入（会先备份）
python src/cli.py sync --execute    # 补回被 Steam 覆盖的汉化
python src/cli.py export-ledger -o names-export.json  # 从 SQLite 导出台账
```

## 使用流程

1. 关闭 Steam（含托盘图标）
2. 打开编辑器，勾选/编辑要改的游戏——采纳与自定义提交会自动保存台账
3. 点「应用写入」——先备份，再改写，最后校验
4. 启动 Steam，库列表显示中文
5. 之后 Steam 更新覆盖了汉化，点「静默同步」或让它自动补写

## 文档

- [使用说明](使用说明.md) — 面向普通玩家，含常见问题
- [开发者说明](docs/开发者说明.md) — 架构、二进制格式、校验策略、实测数据

## 项目结构

```
run.py             程序入口：本地服务 + 浏览器 + Steam 退出后自动补写
src/
  steam_locator.py  Steam 安装目录探测（参数/环境变量/注册表/常见路径/全盘扫描）
  vdf.py            二进制 VDF 编解码
  shard.py          appinfo 分片读写、校验与写入白名单
  mapping.py        名称映射与计划生成
  gamedb.py         游戏信息库 gamedb.db 的查询与更新
  db.py             SQLite 存储层（本地台账 localgamedb.db）
  backup.py         备份、原子写入、回滚
  cli.py / gui.py   命令行 / 本地网页服务
  web/index.html    单文件前端
  defaults/         随包模板（names.json / gamedb.db）
tools/
  build_gamedb.py   从全量 AppID 列表构建 gamedb.db
  update_gamedb_cn.py  社区中文名灌入 gamedb
tests/              回归测试与真实分片 fixture
```

## 免责声明

本工具会修改 Steam 客户端本地缓存文件。项目已实现备份、CRC/SHA1 校验与失败回滚，但仍建议：

- 写入前手动退出 Steam（不要强杀进程），确保云存档已同步
- 保留自动生成的 `backups/` 目录，出问题可一键恢复
- 不要在有游戏下载/更新的同时写入

因使用本工具导致的任何数据问题，需自行承担。

## 许可

[MIT](LICENSE) © 2026 yguangjie365

可自由使用、修改、分发（含商业用途），保留版权声明与许可声明即可。软件按「原样」提供，不附带任何担保。
