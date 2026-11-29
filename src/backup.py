"""Backup, atomic write and rollback for Steam appinfo shards."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from shard import (
    Shard,
    TARGET_HINT,
    build_bytes,
    build_bytes_with_new_keys,
    check_targets,
    is_allowed_target,
    parse_bytes,
    parse_file,
    verify,
    verify_changes,
)

# 允许在写入时不存在的目标字段（会自动追加 key 与子节点）
CREATABLE_TARGETS = frozenset({"common.sortas"})


class BackupError(RuntimeError):
    pass


def _friendly_os_error(exc: OSError, context: str) -> OSError:
    """把底层 OSError 翻译成用户能行动的中文提示（原异常仍作为 cause）。

    只翻译两类最常见且可行动的错误：磁盘空间不足、文件被占用/权限不足
    （Windows 上 Steam 或杀毒软件扫描分片时会出现后者）。其余错误原样
    返回，避免过度解读掩盖真实原因。
    """
    if exc.errno == errno.ENOSPC:
        return OSError(f"{context}：磁盘空间不足，请清理后重试（{exc.strerror}）")
    if exc.errno in (errno.EACCES, errno.EPERM):
        return OSError(
            f"{context}：文件被占用或权限不足——"
            "请确认 Steam/杀毒软件未锁定该文件后重试"
        )
    return exc


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


_last_steam_check: tuple[float, bool] | None = None


def steam_running(ttl: float = 3.0) -> bool:
    """Best-effort detection on Windows, cached briefly to avoid process spam."""
    global _last_steam_check
    if _last_steam_check and time.monotonic() - _last_steam_check[0] < ttl:
        return _last_steam_check[1]
    result = _steam_running_uncached()
    _last_steam_check = (time.monotonic(), result)
    return result


def _steam_running_uncached() -> bool:
    if os.name != "nt":
        return False
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq steam.exe"],
            capture_output=True, timeout=10, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        # 无法确认状态时按"可能在运行"处理：宁可拒绝写入，也不要在 Steam
        # 运行时动缓存。只读接口仍然显示"未知/运行中"，不影响使用。
        return True
    # tasklist 启动成功但返回非零（权限/系统错误）时，stdout 可能为空，
    # 此时判"未运行"是 fail-open。和异常分支一致，按"可能在运行"处理。
    if result.returncode != 0:
        return True
    return b"steam.exe" in result.stdout.lower()


def steam_shutdown(steam_exe: str | Path, timeout: float = 20.0) -> bool:
    """Ask Steam to close gracefully via `steam.exe -shutdown`.

    Polling waits for the process to actually exit. Returns True only if Steam
    is confirmed gone. Never kills processes: a forced kill can corrupt cloud
    saves. A timeout or launch failure is reported as False so callers can
    abort the write instead of risking an inconsistent appinfo.
    """
    exe = Path(steam_exe)
    if os.name != "nt" or not exe.is_file():
        return not steam_running(ttl=0)
    if not steam_running(ttl=0):
        return True
    try:
        subprocess.Popen(
            [str(exe), "-shutdown"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not steam_running(ttl=0):
            return True
        time.sleep(0.5)
    return not steam_running(ttl=0)


def steam_start(steam_exe: str | Path) -> bool:
    """Relaunch the Steam client after a successful write. Best-effort."""
    exe = Path(steam_exe)
    if os.name != "nt" or not exe.is_file():
        return False
    try:
        subprocess.Popen(
            [str(exe)],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(exe.parent),
        )
        return True
    except OSError:
        return False


def atomic_write(path: str | Path, data: bytes) -> None:
    """Write via a unique temp file + fsync + atomic replace."""
    target = Path(path)
    descriptor, temp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=target.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except OSError as exc:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise _friendly_os_error(
            exc, f"写入 {target.name} 失败"
        ) from exc
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def create_backup(appinfo_dir: str | Path, backup_root: str | Path) -> Path:
    source = Path(appinfo_dir)
    files = sorted(source.glob("appinfo_*.vdf"))
    if not files:
        raise BackupError(f"no appinfo shards found in {source}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    suffix = 1
    while True:
        destination = Path(backup_root) / (
            stamp if suffix == 1 else f"{stamp}-{suffix}"
        )
        try:
            destination.mkdir(parents=True, exist_ok=False)
            break
        except FileExistsError:
            suffix += 1
    manifest = {
        "manifest_version": 1,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source_dir": str(source),
        "files": {},
    }
    for file in files:
        target = destination / file.name
        try:
            data = file.read_bytes()
        except OSError as exc:
            raise _friendly_os_error(exc, f"读取源分片 {file.name} 失败") from exc
        # 备份的使命就是在主文件出事时可用：写入句柄上 fsync，
        # 避免断电留下与清单不符的半截副本。
        try:
            with target.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise _friendly_os_error(
                exc, f"备份 {file.name} 失败"
            ) from exc
        manifest["files"][file.name] = hashlib.sha256(data).hexdigest()
    atomic_write(
        destination / "manifest.json",
        (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    return destination


def _validate_manifest_structure(manifest: object, folder: Path) -> dict:
    """清单的字段/版本/文件名校验。列表与恢复共用，不再各写一套。"""
    if not isinstance(manifest, dict):
        raise BackupError(f"备份清单不是对象: {folder}")
    version = manifest.get("manifest_version", 1)
    if version != 1:
        raise BackupError(
            f"备份清单版本 {version} 不受支持（当前程序只认 1）: {folder}"
        )
    if not isinstance(manifest.get("files"), dict):
        raise BackupError(f"备份清单缺 files 字段: {folder}")
    for name, digest in manifest["files"].items():
        if (
            not isinstance(name, str)
            or Path(name).name != name
            or name in (".", "..")
            or not (name.startswith("appinfo_") and name.endswith(".vdf"))
            or not isinstance(digest, str)
        ):
            raise BackupError(f"备份清单含非法文件名 {name!r}: {folder}")
    return manifest


def verify_backup(backup_dir: str | Path) -> dict:
    folder = Path(backup_dir)
    manifest = _validate_manifest_structure(
        json.loads((folder / "manifest.json").read_text(encoding="utf-8")), folder
    )
    for name, digest in manifest["files"].items():
        path = folder / name
        if not path.exists() or sha256_file(path) != digest:
            raise BackupError(f"backup file mismatch or missing: {name}")
    return manifest


def restore_backup(
    backup_dir: str | Path,
    appinfo_dir: str | Path,
    require_steam_closed: bool = False,
) -> int:
    _reject_unsupported_platform()
    if require_steam_closed and steam_running(ttl=0):
        raise BackupError("Steam is running; close it before restoring")
    manifest = verify_backup(backup_dir)
    target_dir = Path(appinfo_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    # 全量事务：恢复是幂等操作（中断后重跑即可完成），但失败时的
    # 误以为已完整恢复。恢复前先把当前分片快照到临时目录，任何失败
    # （含 KeyboardInterrupt）回滚到恢复前状态，再抛出原始异常。
    import shutil
    import tempfile

    with tempfile.TemporaryDirectory(prefix="restore-rollback-") as rollback:
        current = sorted(target_dir.glob("appinfo_*.vdf"))
        original_names = {path.name for path in current}
        for path in current:
            shutil.copy2(path, Path(rollback) / path.name)
        try:
            for name in manifest["files"]:
                atomic_write(
                    target_dir / name, (Path(backup_dir) / name).read_bytes()
                )
        except BaseException as original:
            try:
                # 先删除恢复过程中新建、恢复前不存在的分片，再还原原有内容。
                # 否则备份比当前目录多文件时，回滚会留下多余分片。
                for path in target_dir.glob("appinfo_*.vdf"):
                    if path.name not in original_names:
                        path.unlink()
                for saved in Path(rollback).glob("appinfo_*.vdf"):
                    atomic_write(target_dir / saved.name, saved.read_bytes())
            except Exception as rollback_error:
                raise BackupError(
                    f"restore failed: {original}; rollback also failed: "
                    f"{rollback_error}（当前分片已混杂，请重新执行一次恢复）"
                ) from original
            raise
    return len(manifest["files"])


def list_backups(backup_root: str | Path) -> list[dict]:
    """List restore points (newest first) with file count and total size."""
    root = Path(backup_root)
    if not root.is_dir():
        return []
    items: list[dict] = []
    for folder in sorted(root.iterdir(), reverse=True):
        manifest_path = folder / "manifest.json"
        if not folder.is_dir() or not manifest_path.exists():
            continue
        # 先校验再访问：manifest 顶层可能是 [] / null / 字符串，此时 .get()
        # 会抛 AttributeError，让 /api/backups 整个 500。
        try:
            manifest = _validate_manifest_structure(
                json.loads(manifest_path.read_text(encoding="utf-8")), folder
            )
        except (OSError, ValueError, TypeError, KeyError, BackupError,
                json.JSONDecodeError):
            continue
        files = manifest.get("files", {})
        size = sum(
            (folder / name).stat().st_size
            for name in files
            if (folder / name).exists()
        )
        items.append({
            "name": folder.name,
            "created_at": manifest.get("created_at", ""),
            "files": len(files),
            "size": size,
            "mtime_ns": folder.stat().st_mtime_ns,
        })
    # 目录名是时间戳，但同秒内会带 -1/-2 后缀，字典序不可靠；按时间倒序
    items.sort(key=lambda item: (item["created_at"], item["mtime_ns"]), reverse=True)
    return items


def prune_backups(backup_root: str | Path, keep: int = 8) -> list[str]:
    """Delete the oldest restore points, keeping the newest `keep` ones.

    Only folders that contain a manifest.json are touched, and only when they
    are direct children of backup_root.
    """
    import shutil

    root = Path(backup_root)
    if keep < 1:
        raise BackupError("keep must be >= 1")
    candidates = [item for item in list_backups(root)]
    removable = candidates[keep:]
    removed: list[str] = []
    for item in removable:
        folder = root / item["name"]
        if folder.parent != root or not (folder / "manifest.json").exists():
            continue
        shutil.rmtree(folder)
        removed.append(item["name"])
    return removed


def _reject_unsupported_platform() -> None:
    """非 Windows 上没有 tasklist，steam_running() 恒为 False——等于放弃
    "Steam 运行时不写入"这条保护。写入与恢复都必须先过这道门。"""
    if os.name != "nt" and os.environ.get("STEAM_CN_ALLOW_NON_WINDOWS") != "1":
        raise BackupError(
            "本工具仅支持 Windows：非 Windows 平台无法检测 Steam 进程，"
            "为避免在 Steam 运行时写入缓存，已拒绝执行。"
            "（仅在测试环境可设 STEAM_CN_ALLOW_NON_WINDOWS=1 绕过）"
        )


def _shard_is_current(shard: Shard, path: Path) -> bool:
    """磁盘上的分片是否仍是解析时那一份（mtime + size 比对）。"""
    if shard.source_key is None:  # parse_bytes 构造的，无从判断
        return True
    try:
        stat = path.stat()
    except OSError:
        return False
    return (stat.st_mtime_ns, stat.st_size) == shard.source_key


def apply_changes(
    appinfo_dir: str | Path,
    changes: dict[str, dict[int, dict[str, str]]],
    backup_root: str | Path,
    require_steam_closed: bool = True,
    parsed_shards: dict[str, Shard] | None = None,
) -> dict:
    """Backup, rebuild changed shards and atomically replace them.

    Any failure triggers a full restore from the just-created backup.
    """
    # 守卫必须早于任何 Path 构造：测试会 mock os.name='posix'，晚一步会让
    # Windows 上的 pathlib 尝试实例化 PosixPath 而抛 NotImplementedError。
    _reject_unsupported_platform()
    source = Path(appinfo_dir)
    if require_steam_closed and steam_running(ttl=0):
        raise BackupError("Steam is running; close it before applying changes")
    if not changes:
        return {"changed": [], "backup": None, "backup_size": 0}

    parsed: dict[str, Shard] = dict(parsed_shards or {})
    problems: list[str] = []
    for name in sorted(changes):
        if Path(name).name != name or name in (".", ".."):
            raise BackupError(f"invalid shard name: {name!r}")
        # 写入白名单的最终守卫：上游（Web/CLI/台账校验）已各自校验，
        # 但底层写入函数不依赖上游保证——直调也必须拒绝非名称字段。
        invalid = sorted({
            target
            for targets in changes[name].values()
            for target in targets
            if not is_allowed_target(target)
        })
        if invalid:
            raise BackupError(
                f"{name}: 非法写入目标 {invalid}（{TARGET_HINT}）"
            )
        path = source / name
        shard = parsed.get(name)
        # 外部传入的解析树可能已过期（plan 与 apply 之间 Steam 改写过），
        # 用旧树重建会把新数据覆盖掉，所以先比对指纹。
        if shard is not None and not _shard_is_current(shard, path):
            shard = None
        if shard is None:
            shard = parse_file(path)
            parsed[name] = shard
        # 原始分片的 CRC/SHA1 从未被校验：若磁盘上已有损坏，重建会重新计算
        # 校验值，把一个错误文件"洗白"成合法文件。必须先验原始数据。
        problems += [
            f"{name}: 原始分片完整性校验失败: {problem}"
            for problem in verify(shard)
        ]
        problems += [
            f"{name}: {problem}" for problem in check_targets(
                shard, changes[name], allow_create=CREATABLE_TARGETS
            )
        ]
    if problems:
        raise BackupError("preflight failed: " + "; ".join(problems[:5]))

    backup = create_backup(source, backup_root)
    changed: list[str] = []
    try:
        for name in sorted(changes):
            path = source / name
            shard = parsed[name]
            needs_new_keys = any(
                target in CREATABLE_TARGETS
                for targets in changes[name].values()
                for target in targets
            )
            if needs_new_keys:
                rebuilt = build_bytes_with_new_keys(
                    shard, changes[name], allow_create=CREATABLE_TARGETS
                )
            else:
                rebuilt = build_bytes(shard, changes[name])
            candidate = parse_bytes(rebuilt, path)
            problems = verify(candidate) + verify_changes(candidate, changes[name])
            if problems:
                raise BackupError(f"{name}: rebuilt file failed verification: {problems}")
            atomic_write(path, rebuilt)
            changed.append(name)
    # KeyboardInterrupt 继承 BaseException，不是 Exception。多分片写入中按 Ctrl+C
    # 必须同样回滚，否则会留下「部分分片已改、部分未改」的混合状态。
    except BaseException as original:
        try:
            restore_backup(backup, source)
        except Exception as restore_error:
            raise BackupError(
                f"apply failed: {original}; rollback also failed: {restore_error}"
            ) from original
        raise
    size = sum(item.stat().st_size for item in backup.iterdir() if item.is_file())
    return {"changed": changed, "backup": str(backup), "backup_size": size}
