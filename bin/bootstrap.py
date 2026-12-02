"""Prepare the Windows project environment and launch the existing CLI."""

import hashlib
import json
import os
from contextlib import contextmanager
from ctypes import WinDLL, WinError, wintypes
from pathlib import Path
import stat
import struct
import runpy
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.request import urlopen
from uuid import uuid4
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"
PYTHON = VENV / "Scripts" / "python.exe"
STAMP = VENV / ".stock-analysis-environment.json"
PROJECT = ROOT / "pyproject.toml"
CONSTRAINTS = Path(__file__).with_name("constraints-windows.txt")
SDK_COMMIT = runpy.run_path(str(ROOT / "src/stock_analysis/_sdk_version.py"))["SDK_COMMIT"]
SDK_TOOLS = runpy.run_path(str(ROOT / "src/stock_analysis/sdk_archive.py"))
SDK_NAME = f"Financial-API-{SDK_COMMIT}"
SDK = ROOT / ".sdk-source" / SDK_NAME
SDK_CLIENT = SDK / "python/toolkit/fuyao/scripts/fuyao_client.py"


def log(message):
    print(f"[Stock-Analysis-System] {message}", file=sys.stderr, flush=True)


@contextmanager
def setup_lock():
    kernel = WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateMutexW
    create.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    create.restype = wintypes.HANDLE
    wait = kernel.WaitForSingleObject
    wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    wait.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    workspace = hashlib.sha256(os.path.normcase(str(ROOT)).encode("utf-8")).hexdigest()
    handle = create(None, False, rf"Global\StockAnalysisSetup-{workspace}")
    if not handle:
        raise WinError()
    try:
        status = wait(handle, 120_000)
        if status == 0x102:
            raise RuntimeError("等待另一个环境初始化进程完成时超时。")
        # An abandoned mutex is acquired by the current process on Windows.
        if status not in (0, 0x80):
            raise WinError()
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


def supported(version, requirement):
    # The project's current Requires-Python is a single lower bound.
    minimum = requirement.removeprefix(">=").strip().split(".")
    if not requirement.startswith(">=") or not all(part.isdecimal() for part in minimum):
        raise ValueError(f"pyproject.toml 中的 Python 版本约束格式不受支持：{requirement}")
    return tuple(version) >= tuple(map(int, minimum))


def reject_redirected_venv():
    if VENV.parent != ROOT or VENV.name != ".venv":
        raise RuntimeError(f"虚拟环境路径不在预期位置：{VENV}")
    if os.path.lexists(VENV):
        attrs = VENV.lstat().st_file_attributes
        if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT or VENV.resolve() != VENV:
            raise RuntimeError(f"虚拟环境路径指向其他位置，已停止修改：{VENV}")


def probe(requirement):
    if not PYTHON.is_file() or not (VENV / "pyvenv.cfg").is_file():
        return None
    try:
        check = subprocess.run(
            [PYTHON, "-I", "-c", "import json, sys; print(json.dumps([sys.version_info[:3], "
             "sys.prefix, sys.base_prefix, sys.executable, sys._base_executable]))"],
            capture_output=True, text=True, encoding="ascii", errors="replace", check=True, timeout=15,
        )
        version, prefix, base_prefix, executable, base = json.loads(check.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if (Path(prefix).resolve() != VENV or Path(executable).resolve() != PYTHON
            or Path(base_prefix).resolve() == VENV or not Path(base).is_file()
            or not supported(version, requirement)):
        return None
    return version


def read_stamp():
    try:
        stamp = json.loads(STAMP.read_text(encoding="utf-8"))
        return stamp if isinstance(stamp, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def retry_sdk_file_operation(operation, *args):
    for attempt in range(30):
        try:
            return operation(*args)
        except OSError as error:
            if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 29:
                raise
            if attempt == 0:
                log("暂时无法访问同花顺 SDK 文件，等待后重试。")
            time.sleep(1)


def ensure_sdk():
    for part in (SDK_CLIENT, *(path for path in SDK_CLIENT.parents if path != ROOT and path.is_relative_to(ROOT))):
        if os.path.lexists(part) and part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise RuntimeError("同花顺 SDK 路径包含重解析点")
    if SDK_CLIENT.is_file() and (SDK / "python/pyproject.toml").is_file():
        expected = os.getenv("STOCK_ANALYSIS_SDK_SHA256")
        marker = SDK / ".archive-sha256"
        if expected and (not marker.is_file() or marker.read_text(encoding="ascii").strip() != expected.lower()):
            raise RuntimeError("现有同花顺 SDK 缺少匹配的压缩包摘要记录")
        return
    if SDK.exists():
        raise RuntimeError(f"同花顺 SDK 目录不完整，请移走该目录后重试：{SDK}")
    log(f"正在下载同花顺 SDK，固定提交为 {SDK_COMMIT}。")
    SDK.parent.mkdir(exist_ok=True)
    url = f"https://codeload.github.com/Hithink-Tech-Org/Financial-API/zip/{SDK_COMMIT}"
    with tempfile.TemporaryDirectory(dir=SDK.parent) as folder:
        archive = Path(folder) / "sdk.zip"
        with urlopen(url, timeout=30) as response, archive.open("wb") as destination:
            remaining = 128 * 1024 * 1024
            while chunk := response.read(1024 * 1024):
                remaining -= len(chunk)
                if remaining < 0:
                    raise RuntimeError("同花顺 SDK 压缩包超出下载上限")
                destination.write(chunk)
        digest = SDK_TOOLS["archive_sha256"](archive, os.getenv("STOCK_ANALYSIS_SDK_SHA256"))
        with ZipFile(archive) as source:
            SDK_TOOLS["validate_members"](source, SDK_NAME, (
                SDK_CLIENT.relative_to(SDK).as_posix(), "python/pyproject.toml",
            ))
            log("正在解包同花顺 SDK。")
            for member in source.infolist():
                retry_sdk_file_operation(source.extract, member, folder)
        extracted = Path(folder) / SDK_NAME
        if not (extracted / SDK_CLIENT.relative_to(SDK)).is_file():
            raise RuntimeError(f"同花顺 SDK 压缩包缺少预期的客户端文件：{url}")
        retry_sdk_file_operation((extracted / ".archive-sha256").write_bytes, (digest + "\n").encode("ascii"))
        retry_sdk_file_operation(extracted.rename, SDK)
        log("同花顺 SDK 解包完成。")


def pip(*args):
    # Ignore pip settings that could redirect installs outside this venv.
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_USER", "PIP_PYTHON"}}
    env["PIP_CONFIG_FILE"] = os.devnull
    subprocess.run([PYTHON, "-I", "-m", "pip", "--require-virtualenv",
                    "--disable-pip-version-check", "--no-input", *args], check=True, env=env, stdout=sys.stderr)


def prepare(requirement):
    reject_redirected_venv()
    stamp = read_stamp()
    version = probe(requirement)
    if version is None or stamp.get("root", str(ROOT)) != str(ROOT):
        if VENV.exists():
            backup = ROOT / f".venv.backup-{uuid4().hex}"
            VENV.rename(backup)
            log(f"失效的虚拟环境已备份到 {backup.name}。")
        log(f"正在使用 Python {sys.version.split()[0]} 创建 .venv。")
        subprocess.run([sys.executable, "-I", "-m", "venv", VENV], check=True)
        version = probe(requirement)
        if version is None:
            raise RuntimeError("新建的 .venv 未通过解释器检查。")
        stamp = {}

    ensure_sdk()
    digest = hashlib.sha256()
    for manifest in (PROJECT, CONSTRAINTS, SDK / "python/pyproject.toml"):
        digest.update(hashlib.sha256(manifest.read_bytes()).digest())
    expected = {"root": str(ROOT), "python": version, "manifests": digest.hexdigest(),
                "sdk": SDK_COMMIT}
    if stamp != expected:
        log("正在将项目和同花顺 SDK 的依赖同步到 .venv。")
        STAMP.unlink(missing_ok=True)
        pip("install", "--no-compile", "--constraint", CONSTRAINTS, "--editable", ROOT,
            "--editable", SDK / "python")
        pip("check")
        pending = STAMP.with_suffix(".tmp")
        pending.write_text(json.dumps(expected), encoding="utf-8")
        pending.replace(STAMP)
    log(f"运行环境已就绪（.venv，Python {'.'.join(map(str, version))}）。")


def main():
    try:
        requirement = tomllib.loads(PROJECT.read_text(encoding="utf-8"))["project"]["requires-python"]
        if (struct.calcsize("P") != 8 or sys.prefix != sys.base_prefix or not supported(sys.version_info[:3], requirement)
                or not Path(sys.executable).is_file()):
            log(f"请安装符合 {requirement} 要求的 Python。下载地址：https://www.python.org/downloads/windows/")
            return 2
        args = sys.argv[1:]
        setup_only = os.getenv("STOCK_ANALYSIS_SETUP_ONLY") == "1"
        offline_setup = setup_only and any(
            value == "--mode=offline" or (value == "--mode" and args[i + 1:i + 2] == ["offline"])
            for i, value in enumerate(args)
        )
        if not setup_only and probe(requirement):
            # An installed local CLI can run without downloading the optional SDK.
            local = subprocess.run([PYTHON, "-I", "-c", "import stock_analysis, duckdb, pandas"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if local.returncode == 0:
                command = args or ["--help"]
                return subprocess.call([PYTHON, "-I", "-m", "stock_analysis", *command], cwd=ROOT)
        if not setup_only:
            raise RuntimeError("本地 Python 项目环境尚未安装，请先运行 bin/setup.bat")
        with setup_lock():
            if offline_setup:
                if not probe(requirement) or subprocess.run(
                    [PYTHON, "-I", "-c", "import stock_analysis, duckdb, pandas"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                ).returncode != 0:
                    raise RuntimeError("离线安装需要已有的本地 Python 项目环境")
            else:
                prepare(requirement)
            result = subprocess.call([PYTHON, "-I", "-m", "stock_analysis", *args, "init"], cwd=ROOT)
            if result == 0:
                try:
                    (ROOT / ".venv-bootstrap.lock").unlink(missing_ok=True)
                except OSError as error:
                    log(f"旧安装锁文件无法清理：{error}")
                log("环境和本地数据库初始化完成。")
            return result
    except (OSError, ValueError, RuntimeError, BadZipFile, subprocess.CalledProcessError) as error:
        log(f"启动失败：{error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
