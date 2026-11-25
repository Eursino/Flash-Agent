"""启动期存储类型守卫：网络文件系统（NFS/SMB/FUSE…）误部署一律 fail-closed。

对应 2026-11-21 测试服务器事故：Console ``/data`` 在 NFS 上，写延迟击穿写闸预算 →
control plane tick 失败 → L1~L4 全超时。新版本启动时检测 ``statfs.f_type``，
网络文件系统直接拒绝启动（本地盘行为不变）。

用例通过 ``monkeypatch`` 替换 ``os.statfs`` 返回各文件系统魔数，不依赖测试机的真实挂载。
"""

from __future__ import annotations

import ctypes
import struct
from pathlib import Path

import pytest

# v1.1 设计 §9.2：本文件断言 SQLite 专有语义（文件库/WAL/写闸/PRAGMA/DDL 基线），

from console.db import fsguard
from console.db.fsguard import (
    MEMORY_SKIP_REASON,
    NETWORK_FILESYSTEM_TYPES,
    StorageFilesystemError,
    assert_database_storage_local,
    assert_local_filesystem,
    database_path,
    filesystem_label,
    guard_enabled,
    is_network_filesystem,
    main,
    parse_guard_switch,
    probe_path,
)

# Linux statfs 魔数（kernel magic.h）
EXT4 = 0xEF53
XFS = 0x58465342
BTRFS = 0x9123683E
TMPFS = 0x01021994
OVERLAYFS = 0x794C7630
ZFS = 0x2FC12FC1
NFS = 0x6969
CIFS = 0xFF534D42
SMB2 = 0xFE534D42
FUSE = 0x65735546


def fake_statfs(f_type: int):
    """返回一个假的 ``statfs`` 探针，记录被探测路径。"""
    calls: list[str] = []

    def _statfs(path):  # noqa: ANN001, ANN202
        calls.append(str(path))
        return f_type

    _statfs.calls = calls  # type: ignore[attr-defined]
    return _statfs


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("FA_DB_FS_GUARD_ENABLED", raising=False)
    # alembic fileConfig 会把已有 logger 置 disabled（见 test_write_gate_config 的同名说明）
    fsguard.logger.disabled = False
    yield


# ---------------------------------------------------------------- 纯函数


def test_database_path_parsing() -> None:
    assert str(database_path("sqlite:////data/x.db")) == "/data/x.db"
    assert database_path("sqlite:///:memory:") is None
    assert database_path("sqlite:///file:x?mode=memory&cache=shared") is None
    # 非 SQLite 方言不再"当作内存库放行"，而是 fail-closed（复审 MAJOR-02）
    with pytest.raises(StorageFilesystemError):
        database_path("postgresql://localhost/x")


def test_probe_path_uses_nearest_existing_ancestor(tmp_path) -> None:
    missing = tmp_path / "not-yet" / "data" / "console.db"
    assert probe_path(missing) == tmp_path
    existing = tmp_path / "console.db"
    existing.write_bytes(b"")
    assert probe_path(existing) == existing


def test_filesystem_label_known_and_unknown() -> None:
    assert filesystem_label(NFS) == "NFS"
    assert filesystem_label(FUSE) == "FUSE"
    assert filesystem_label(EXT4) == "ext2/ext3/ext4"
    assert filesystem_label(0x12345678) == "unknown(0x12345678)"


@pytest.mark.parametrize("f_type", sorted(NETWORK_FILESYSTEM_TYPES))
def test_every_known_network_type_is_flagged(f_type: int) -> None:
    assert is_network_filesystem(f_type) is True


@pytest.mark.parametrize("f_type", [EXT4, XFS, BTRFS, TMPFS, OVERLAYFS, ZFS, 0x12345678])
def test_local_and_unknown_types_are_allowed(f_type: int) -> None:
    assert is_network_filesystem(f_type) is False


# ---------------------------------------------------------------- MAJOR-02 URI 形式
#
# 复审 MAJOR-02：旧实现只认 ``sqlite:///`` 前缀，``sqlite:///file:/path?uri=true``
# 被判成"内存/非 sqlite"→ 直接 SKIP 放行，守卫探测的是 CWD（容器内 /app，本地 overlay），
# 真实 DB 却落网络盘。下面把各 URI 形式的**解析结果**和**探测目标**都钉住。


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("sqlite:////data/x.db", Path("/data/x.db")),  # 普通绝对路径
        ("sqlite+pysqlite:////data/x.db", Path("/data/x.db")),  # 显式驱动
        ("sqlite:///file:/data/x.db?uri=true", Path("/data/x.db")),  # file: URI（绕过写法）
        ("sqlite:///file:///data/x.db?uri=true", Path("/data/x.db")),  # 空 authority
        ("sqlite:///file://localhost/data/x.db?uri=true", Path("/data/x.db")),  # localhost
        ("sqlite:///file:/data/a%20b.db?uri=true", Path("/data/a b.db")),  # 百分号编码
        ("sqlite:///file:/data/x.db", Path("/data/x.db")),  # 无 uri=true 也按 URI 解析
    ],
)
def test_database_path_absolute_forms(url: str, expected: Path) -> None:
    assert database_path(url) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("sqlite:///var/x.db", Path.cwd() / "var" / "x.db"),
        ("sqlite:///./var/x.db", Path.cwd() / "var" / "x.db"),
        ("sqlite:///file:rel/x.db?uri=true", Path.cwd() / "rel" / "x.db"),
        ("sqlite:///file:./rel/x.db?mode=rwc&uri=true", Path.cwd() / "rel" / "x.db"),
    ],
)
def test_database_path_relative_forms_resolve_against_cwd(url: str, expected: Path) -> None:
    """相对路径按 CWD 解析（pysqlite 的真实语义），不是按 URL 文本原样拼。"""
    assert database_path(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "sqlite://",  # 无数据库名
        "sqlite:///:memory:",
        "sqlite:///file::memory:?cache=shared&uri=true",
        "sqlite:///file:memdb1?mode=memory&cache=shared&uri=true",
    ],
)
def test_memory_databases_are_explicitly_exempt(url: str) -> None:
    """内存库豁免是**显式**策略：返回 None，且 reason 可判读（不是"解析失败"）。"""
    assert database_path(url) is None
    info = assert_database_storage_local(url, enabled=True)
    assert info["checked"] is False
    assert info["reason"] == MEMORY_SKIP_REASON


@pytest.mark.parametrize(
    "url",
    [
        "",  # 宿主机把容器内变量展开成空串 —— 正是 MAJOR-01 的现场
        "   ",
        "not a url at all",
        "postgresql://localhost/x",
        "sqlite:///file://remote/data/x.db?uri=true",  # 非法 authority
    ],
)
def test_unparseable_urls_fail_closed(url: str) -> None:
    """解析不了 → 拒绝（fail-closed），绝不退化成 SKIP 放行。"""
    with pytest.raises(StorageFilesystemError):
        database_path(url)
    with pytest.raises(StorageFilesystemError):
        assert_database_storage_local(url, enabled=True)


def test_file_uri_bypass_probes_real_db_dir_not_cwd(monkeypatch, tmp_path) -> None:
    """MAJOR-02 复现用例：CWD 本地、真实 DB 在网络盘 → 必须拒绝。"""
    real_dir = tmp_path / "nfs"
    real_dir.mkdir()
    cwd = str(Path.cwd())
    calls: list[str] = []

    def _statfs(path):  # noqa: ANN001, ANN202
        calls.append(str(path))
        return OVERLAYFS if str(path) == cwd else NFS

    monkeypatch.setattr(fsguard, "statfs_f_type", _statfs)
    url = f"sqlite:///file:{real_dir / 'console.db'}?uri=true"
    with pytest.raises(StorageFilesystemError) as excinfo:
        assert_database_storage_local(url, enabled=True)
    assert str(real_dir) in str(excinfo.value)
    assert "NFS" in str(excinfo.value)
    # 关键：探的是真实 DB 目录，CWD 从未被探测（旧实现恰好相反）
    assert calls == [str(real_dir)]


@pytest.mark.parametrize(
    "template",
    [
        "sqlite:///{path}",  # 普通绝对路径
        "sqlite:///file:{path}?uri=true",  # file: URI 形式
        "sqlite+pysqlite:///{path}",
    ],
)
def test_all_url_forms_probe_target_dir(monkeypatch, tmp_path, template: str) -> None:
    """各 URI 形式在真实 DB 目录上探测到网络盘时也必须拒绝。"""
    statfs = fake_statfs(NFS)
    monkeypatch.setattr(fsguard, "statfs_f_type", statfs)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    url = template.format(path=data_dir / "console.db")
    with pytest.raises(StorageFilesystemError):
        assert_database_storage_local(url, enabled=True)
    assert statfs.calls == [str(data_dir)]


# ---------------------------------------------------------------- statfs 各类型


@pytest.mark.parametrize(
    ("f_type", "expected_label"),
    [
        (NFS, "NFS"),
        (CIFS, "SMB/CIFS (cifs magic)"),
        (SMB2, "SMB2/SMB3"),
        (FUSE, "FUSE"),
        (0x00C36400, "Ceph"),
        (0x0BD00BD0, "Lustre"),
        (0x01021997, "9P"),
    ],
)
def test_network_filesystems_refused(monkeypatch, tmp_path, f_type: int, expected_label: str) -> None:
    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(f_type))
    db_path = tmp_path / "console.db"
    with pytest.raises(StorageFilesystemError) as excinfo:
        assert_local_filesystem(db_path, enabled=True)
    message = str(excinfo.value)
    assert expected_label in message
    assert "拒绝启动" in message
    assert "本地盘" in message
    assert "docs/deployment/02_console.md" in message
    assert "docs/deployment/08_operations.md" in message
    assert f"0x{f_type:08x}" in message
    # 备份目标可以是网络盘，但热库不行 —— 错误信息必须把区别写清楚
    assert "备份" in message


def test_nfs_message_references_write_gate_incident(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(NFS))
    with pytest.raises(StorageFilesystemError) as excinfo:
        assert_local_filesystem(tmp_path / "console.db", enabled=True)
    message = str(excinfo.value)
    assert "写闸" in message
    assert "write gate timeout" in message
    assert "2.8s" in message


@pytest.mark.parametrize("f_type", [EXT4, XFS, BTRFS, TMPFS, OVERLAYFS, ZFS])
def test_local_filesystems_allowed(monkeypatch, tmp_path, f_type: int) -> None:
    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(f_type))
    info = assert_local_filesystem(tmp_path / "console.db", enabled=True)
    assert info["checked"] is True
    assert info["network"] is False
    assert info["f_type"] == f_type
    assert info["path"] == str(tmp_path)


def test_unknown_filesystem_allowed_but_labelled(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(0x12345678))
    info = assert_local_filesystem(tmp_path / "console.db", enabled=True)
    assert info["network"] is False
    assert info["filesystem"] == "unknown(0x12345678)"


def test_statfs_failure_is_fail_closed(monkeypatch, tmp_path) -> None:
    def _boom(_path):  # noqa: ANN001
        raise OSError("statfs unavailable")

    monkeypatch.setattr(fsguard, "statfs_f_type", _boom)
    with pytest.raises(StorageFilesystemError) as excinfo:
        assert_local_filesystem(tmp_path / "console.db", enabled=True)
    assert "无法检测" in str(excinfo.value)


def test_guard_disabled_skips_detection_with_warning(monkeypatch, tmp_path, caplog) -> None:
    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(NFS))
    with caplog.at_level("WARNING", logger="flashagent.console.db.fsguard"):
        info = assert_local_filesystem(tmp_path / "console.db", enabled=False)
    assert info["checked"] is False
    assert info["reason"] == "guard-disabled"
    assert any("FA_DB_FS_GUARD_ENABLED" in record.message for record in caplog.records)


def test_env_switch_disables_guard(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("FA_DB_FS_GUARD_ENABLED", "0")
    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(NFS))
    assert guard_enabled() is False
    assert assert_local_filesystem(tmp_path / "console.db")["checked"] is False


@pytest.mark.parametrize(
    ("raw", "expected"), [("1", True), ("true", True), ("on", True), ("0", False), ("off", False), ("garbage", True)]
)
def test_env_switch_parsing(monkeypatch, raw: str, expected: bool) -> None:
    monkeypatch.setenv("FA_DB_FS_GUARD_ENABLED", raw)
    assert guard_enabled() is expected


def test_explicit_flag_beats_env(monkeypatch) -> None:
    monkeypatch.setenv("FA_DB_FS_GUARD_ENABLED", "0")
    assert guard_enabled(True) is True


def test_in_memory_database_skipped() -> None:
    assert assert_database_storage_local("sqlite:///:memory:")["checked"] is False


def test_database_url_guard_checks_parent_when_file_missing(monkeypatch, tmp_path) -> None:
    statfs = fake_statfs(EXT4)
    monkeypatch.setattr(fsguard, "statfs_f_type", statfs)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    info = assert_database_storage_local(f"sqlite:///{data_dir / 'console.db'}", enabled=True)
    assert info["checked"] is True
    assert statfs.calls == [str(data_dir)]


def test_real_statfs_probe_returns_magic(tmp_path) -> None:
    """真实 statfs(2)（ctypes，非 mock）在本机可用，返回合理魔数。"""
    f_type = fsguard.statfs_f_type(tmp_path)
    assert isinstance(f_type, int)
    assert f_type != 0
    # 魔数能映射到可读标签（未知类型也有十六进制标签，不抛错）
    assert filesystem_label(f_type)


def test_real_probe_allows_local_scratch_dir() -> None:
    """真实探针在本地盘（/dev/shm tmpfs 或 /tmp）上放行。"""
    for candidate in ("/dev/shm", "/tmp"):
        path = Path(candidate)
        if not path.is_dir():
            continue
        info = assert_local_filesystem(path, enabled=True)
        assert info["checked"] is True
        assert info["network"] is False
        return
    pytest.skip("本机没有可用的本地临时目录")


# ---------------------------------------------------------------- 装配与 CLI


def test_startup_does_not_consult_sqlite_fsguard(monkeypatch, settings) -> None:
    """v1.1 W4-6：启动期不再做 SQLite 热库的本地盘守卫（fsguard 收敛为导入工具 CLI）。

    网络盘 monkeypatch 仍装着：若 lifespan 又偷偷调用守卫，这里会抛
    :class:`StorageFilesystemError` 而失败。
    """
    from fastapi.testclient import TestClient

    from console.main import create_app

    settings.db_fs_guard_enabled = True
    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(NFS))
    monkeypatch.setattr(
        fsguard,
        "assert_database_storage_local",
        lambda *a, **k: pytest.fail("启动期不应再调用 SQLite 本地盘守卫（W4-6 已退役）"),
    )
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


def test_startup_allows_local_storage(monkeypatch, settings) -> None:
    """本地盘启动行为不变：lifespan 正常起来，/health 200。"""
    from fastapi.testclient import TestClient

    from console.main import create_app

    settings.db_fs_guard_enabled = True
    settings.control_enabled = False  # 本用例只验证存储闸，不需要控制面任务
    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(EXT4))
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


def test_cli_exit_codes(monkeypatch, capsys, tmp_path) -> None:
    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(NFS))
    code = main(["--database-url", f"sqlite:///{tmp_path / 'console.db'}"])
    assert code == 1
    assert "[fsguard] ERROR" in capsys.readouterr().err

    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(EXT4))
    code = main(["--database-url", f"sqlite:///{tmp_path / 'console.db'}"])
    assert code == 0
    out = capsys.readouterr().out
    assert "[fsguard] OK" in out
    assert "ext2/ext3/ext4" in out


def test_cli_skip_for_memory_db(capsys) -> None:
    assert main(["--database-url", "sqlite:///:memory:"]) == 0
    out = capsys.readouterr().out
    assert "[fsguard] SKIP" in out
    # SKIP 必须能判读为"内存库豁免"，不能被运维当成检查通过
    assert MEMORY_SKIP_REASON in out
    assert "内存库豁免" in out


# ---------------------------------------------------------------- 复审 MINOR


def test_cli_empty_url_is_error_not_skip(capsys) -> None:
    """MAJOR-01 的现场：宿主机把 `$FA_DATABASE_URL` 展开成空串。

    旧实现打印 `SKIP` 且 exit 0（自查形同虚设）；现在必须是 ERROR + exit 1，
    这样即使有人照抄旧命令，也会当场失败而不是静默通过。
    """
    assert main(["--database-url", ""]) == 1
    captured = capsys.readouterr()
    assert "[fsguard] ERROR" in captured.err
    assert "<空>" in captured.out


def test_cli_file_uri_refused(monkeypatch, capsys, tmp_path) -> None:
    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(NFS))
    code = main(["--database-url", f"sqlite:///file:{tmp_path / 'x.db'}?uri=true"])
    assert code == 1
    assert "NFS" in capsys.readouterr().err


def test_non_linux_platform_is_fail_closed(monkeypatch, tmp_path) -> None:
    """MINOR-03：macOS/BSD 的 statfs 首字段不是 f_type → 不得静默放行。"""
    monkeypatch.setattr(fsguard, "platform_supported", lambda: False)
    with pytest.raises(OSError) as excinfo:
        fsguard.statfs_f_type(tmp_path)
    assert "statfs" in str(excinfo.value)
    with pytest.raises(StorageFilesystemError) as excinfo2:
        assert_local_filesystem(tmp_path / "console.db", enabled=True)
    assert "无法检测" in str(excinfo2.value)


def test_f_type_read_is_unsigned() -> None:
    """MINOR-02：32 位平台上 CIFS/SMB2 最高位为 1，必须按无符号读。"""
    if ctypes.sizeof(ctypes.c_ulong) != 4:  # pragma: no cover - 本机为 64 位
        pytest.skip("64 位平台上 c_long/c_ulong 读数一致，无法复现符号位问题")
    buffer = ctypes.create_string_buffer(struct.pack("<I", 0xFF534D42), 4)
    assert ctypes.c_ulong.from_buffer(buffer).value == 0xFF534D42
    assert ctypes.c_long.from_buffer(buffer).value < 0  # 旧实现漏拦的原因


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", True), ("TRUE", True), ("0", False), ("off", False), ("", None), ("garbage", None)],
)
def test_parse_guard_switch(raw: str, expected: bool | None) -> None:
    assert parse_guard_switch(raw) is expected


@pytest.mark.parametrize(("raw", "expected"), [("", True), ("garbage", True), ("0", False), ("no", False)])
def test_settings_accepts_empty_or_invalid_guard_switch(monkeypatch, caplog, raw: str, expected: bool) -> None:
    """MINOR-04：`FA_DB_FS_GUARD_ENABLED=` / 非法值不得让 import 期 ValidationError 炸进程。"""
    from console import config as config_module
    from console.config import Settings

    # alembic fileConfig 会把已有 logger 置 disabled（同 _clean_env 的说明）
    config_module.logger.disabled = False
    monkeypatch.delenv("FA_DB_FS_GUARD_ENABLED", raising=False)
    with caplog.at_level("WARNING", logger="flashagent.console.config"):
        parsed = Settings(db_fs_guard_enabled=raw)
    assert parsed.db_fs_guard_enabled is expected
    if expected is True:
        assert any("FA_DB_FS_GUARD_ENABLED" in record.message for record in caplog.records)


def test_migrate_script_rejects_sqlite_url_without_touching_fsguard(monkeypatch, tmp_path, capsys) -> None:
    """v1.1 W4-6：迁移脚本对 SQLite URL 在方言闸 fail-closed（守卫已不是迁移路径的一环）。"""
    from scripts import migrate_and_bootstrap

    monkeypatch.setattr(fsguard, "statfs_f_type", fake_statfs(NFS))
    monkeypatch.setattr(
        fsguard,
        "assert_database_storage_local",
        lambda *a, **k: pytest.fail("SQLite 退役后迁移脚本不应再调用 fsguard"),
    )
    nfs_dir = tmp_path / "nfs"
    nfs_dir.mkdir()
    code = migrate_and_bootstrap.main(["--database-url", f"sqlite:///{nfs_dir / 'console.db'}"])
    err = capsys.readouterr().err
    assert code == 2
    assert "[db-url] ERROR" in err
    assert "不受支持" in err
