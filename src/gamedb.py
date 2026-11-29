"""gamedb.db — 全量游戏信息库（appid / name / name_cn / type）。

建议名称（name_cn）与原名对照（name）的唯一来源；维护者编辑后经
GitHub 分发，工具通过「词库更新」下载合并。台账等本地信息存于
localgamedb.db，与本库隔离。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

import httpx

from backup import atomic_write

GAMEDB_FILENAME = "gamedb.db"
# 更新源（维护者仓库 SteamGameDB 的 main 分支）；可用环境变量覆盖。
GAMEDB_DOWNLOAD_URL = os.environ.get(
    "STEAM_CN_GAMEDB_URL",
    "https://raw.githubusercontent.com/yguangjie365/SteamGameDB/main/GameDB.db",
)
# 国内直连 raw.githubusercontent.com 常超时：直连失败后依次尝试公共加速镜像。
_GAMEDB_MIRROR_TEMPLATES = (
    "https://ghfast.top/{url}",
    "https://gh.llkk.cc/{url}",
    "https://ghproxy.net/{url}",
    "https://cdn.jsdelivr.net/gh/yguangjie365/SteamGameDB@main/GameDB.db",
)


def _candidate_urls(url: str) -> list[str]:
    """默认源启用镜像回退；显式自定义 URL 不回退（单源语义）。"""
    if url != GAMEDB_DOWNLOAD_URL:
        return [url]
    custom = os.environ.get("STEAM_CN_GAMEDB_MIRRORS", "").strip()
    templates = (
        tuple(t.strip() for t in custom.split(",") if t.strip())
        or _GAMEDB_MIRROR_TEMPLATES
    )
    return [url] + [
        t.format(url=url) if "{url}" in t else t for t in templates
    ]
_SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    appid   INTEGER PRIMARY KEY,
    name    TEXT NOT NULL,
    name_cn TEXT NOT NULL DEFAULT '',
    type    TEXT NOT NULL DEFAULT 'games'
);
"""


def gamedb_path(config_dir: str | Path) -> Path:
    return Path(config_dir) / GAMEDB_FILENAME


def connect(path: str | Path) -> sqlite3.Connection:
    """读写连接：仅供下载合并等显式写流程使用（会创建库与 schema）。"""
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(_SCHEMA)
    return conn


def connect_readonly(path: str | Path) -> sqlite3.Connection:
    """只读查询连接：不创建文件、不执行 schema。

    gamedb.db 随程序分发（ensure_config 复制模板），缺失说明安装损坏，
    显式报错比静默建空库更符合双数据库架构的边界。
    """
    p = Path(path)
    if not p.is_file():
        raise ValueError(
            f"游戏信息库 {p} 缺失。请重新安装程序，"
            "或通过「词库更新」重新获取（下载地址可用 STEAM_CN_GAMEDB_URL 覆盖）。"
        )
    # 用 Path.as_uri() 做 URL 编码：路径含 % / # / 空格时，直接拼接
    # as_posix() 会被 SQLite 当 URI 转义序列解析，导致打不开真实文件。
    uri = p.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def query_names(conn: sqlite3.Connection, appids) -> dict[int, str]:
    """appid → 英文主名（原名对照展示用）。"""
    ids = [int(a) for a in appids]
    out: dict[int, str] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        sql = (
            "SELECT appid, name FROM games WHERE appid IN "
            f"({','.join('?' * len(chunk))})"
        )
        for row in conn.execute(sql, chunk):
            out[row["appid"]] = row["name"]
    return out


def query_name_cn(conn: sqlite3.Connection, appids) -> dict[int, str]:
    """appid → 中文名（建议名称来源）。"""
    ids = [int(a) for a in appids]
    out: dict[int, str] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        sql = (
            "SELECT appid, name_cn FROM games WHERE appid IN "
            f"({','.join('?' * len(chunk))}) AND name_cn != ''"
        )
        for row in conn.execute(sql, chunk):
            out[row["appid"]] = row["name_cn"]
    return out


def _looks_like_gamedb(path: Path) -> bool:
    """Basic sanity check before replacing the local copy with a download."""
    try:
        conn = sqlite3.connect(str(path))
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "games" not in tables:
                return False
            cols = [row[1] for row in conn.execute("PRAGMA table_info(games)")]
            return {"appid", "name", "name_cn", "type"} <= set(cols)
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return False


def download_and_merge(
    dest: Path, url: str = GAMEDB_DOWNLOAD_URL, timeout: float = 60.0
) -> dict:
    """下载 gamedb.db，校验后与本地合并；本地已编辑的 name_cn 不被覆盖。

    合并语义（远端权威=全量列表，本地权威=人工编辑的 name_cn）：
      - 新 AppID → 插入
      - name 字段 → 以远端为准（Steam 数据会更新）
      - name_cn → 本地为空则取远端；本地非空保留人工编辑
    下载按候选源循环（直连 → 镜像），网络失败与内容校验失败都会换下一个
    源；全部失败抛 ValueError 并逐源列出原因。
    返回 {"inserted": N, "total": N}。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    # 唯一临时文件：Web 任务锁只管本进程，CLI 与 Web 并发更新时不能共用
    # 同一个 .download，否则后启动者会删掉前者正在写入/ATTACH 的文件。
    fd, temp_name = tempfile.mkstemp(
        dir=str(dest.parent), prefix=dest.name + ".", suffix=".download"
    )
    os.close(fd)
    download = Path(temp_name)
    try:
        errors: list[str] = []
        payload: bytes | None = None
        for candidate in _candidate_urls(url):
            try:
                response = httpx.get(
                    candidate, timeout=timeout, follow_redirects=True,
                    headers={"User-Agent": "steam-cn-renamer/1.0 (+local tool)"},
                )
                response.raise_for_status()
                payload = response.content
            except httpx.HTTPError as exc:
                errors.append(f"{candidate} → {type(exc).__name__}")
                continue
            download.write_bytes(payload)
            if _looks_like_gamedb(download):
                break
            # 内容校验失败与连接失败一样：换下一个源
            errors.append(f"{candidate} → 内容校验失败")
            payload = None
        if payload is None:
            raise ValueError(
                "无法下载 gamedb.db（直连与镜像均失败）：\n" + "\n".join(errors)
            )

        stats = {"inserted": 0, "total": 0}
        if dest.exists():
            # 旧库留一份带时间戳的副本，合并出问题可手动回退
            stamp = dest.stat().st_mtime_ns
            backup = dest.with_suffix(f".pre-update-{stamp}.bak")
            try:
                backup.write_bytes(dest.read_bytes())
            except OSError as exc:
                raise ValueError(f"无法备份现有 gamedb.db：{exc}") from exc

        conn = sqlite3.connect(str(dest))
        try:
            conn.execute(_SCHEMA)
            before = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
            conn.execute("ATTACH DATABASE ? AS remote", (str(download),))
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO main.games(appid, name, name_cn, type) "
                    "SELECT appid, name, name_cn, type FROM remote.games"
                )
                # ATTACH 场景下子查询里的本地表必须用 main. 显式限定：不带限定时
                # games 会优先解析为子查询自己的 remote.games，导致恒真条件把
                # 全库字段覆盖成第一行的值（测试抓到过）。
                conn.execute(
                    "UPDATE main.games SET name = "
                    "(SELECT r.name FROM remote.games r WHERE r.appid = main.games.appid) "
                    "WHERE appid IN (SELECT appid FROM remote.games)"
                )
                conn.execute(
                    "UPDATE main.games SET name_cn = "
                    "(SELECT r.name_cn FROM remote.games r WHERE r.appid = main.games.appid) "
                    "WHERE name_cn = '' "
                    "AND appid IN (SELECT appid FROM remote.games WHERE name_cn != '')"
                )
            after = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
            stats["inserted"] = after - before
            stats["total"] = after
        finally:
            try:
                conn.execute("DETACH DATABASE remote")
            except sqlite3.Error:
                pass
            conn.close()
        return stats
    finally:
        # 覆盖全部失败路径：下载失败、内容校验失败、备份失败、ATTACH/SQL 异常。
        download.unlink(missing_ok=True)
