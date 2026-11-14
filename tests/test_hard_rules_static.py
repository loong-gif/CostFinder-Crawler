from __future__ import annotations

import ast
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 直接连接数据库的存量文件（冻结名单，只减不增）。
LEGACY_DB_CLIENTS = frozenset({
    "scripts/apply_sql_migration.py",
    "utils/sag_persistent.py",
    "tests/test_pending_sql_apply.py",
})

# 直接使用 OCR 引擎的存量文件（冻结名单，只减不增）。
LEGACY_OCR_IMPORTS: frozenset[str] = frozenset()
OCR_ALLOWED_FILES = frozenset({"utils/paddle_ocr_markdown.py", "utils/ocr_service.py"})

# 门禁类名称的存量（冻结名单，只减不增）。元素为 "路径::名称"，文件名为 "路径"。
EXISTING_GATE_NAMES = frozenset({
    "scripts/apply_sql_migration.py::_check_drop_gate_rest",
    "scripts/run_batch_gate_checks.py",
    "utils/agent_bridge.py::delegate",
    "utils/batch_gate_checks.py",
    "utils/batch_gate_checks.py::write_gate_sql",
    "utils/batch_gate_checks.py::run_batch_gate",
    "utils/crawler_visibility_media.py::_negated",
    "utils/monitor_image_evaluation.py::freeze_truth",
    "utils/monitor_image_gate.py",
    "utils/monitor_review_policy.py::gate_status",
    "utils/offer_stage_spec.py::content_hash",
    "utils/p0_p1_acceptance.py::acceptance_gate_counts",
    "utils/recent_raw_extraction.py::GateDecision",
    "utils/rendered_visibility_gate.py",
    "utils/search_scrape_gate.py",
})

# 代码目录之外的存量 .py 文件（冻结名单，只减不增）。
LEGACY_OUTSIDE_CODE_DIRS = frozenset({
    ".cursor/skills/costfinder-architecture/scripts/validate_trace.py",
    "config/__init__.py",
    "config/discovery_filters.py",
    "config/settings.py",
})

CODE_DIRECTORIES = frozenset({"scripts", "utils", "tests", "crawler", "archive"})
GATE_KEYWORDS = ("baseline", "freeze", "frozen", "gate", "hash")
GATE_DIRECTORIES = ("scripts/", "utils/", "crawler/")
DB_URL_NAMES = frozenset({"DB_URL", "SUPABASE_DB_URL", "DATABASE_URL"})
FORBIDDEN_DB_MODULES = frozenset({"asyncpg", "sqlalchemy", "psycopg2"})
OCR_MODULES = ("paddleocr", "pytesseract", "easyocr", "rapidocr")
GATE_REASON_PREFIX = "# GATE-REASON:"


def _git_lines(*args: str) -> list[str]:
    result = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True)
    return result.stdout.splitlines()


def _scanned_files() -> list[str]:
    tracked = _git_lines("ls-files", "*.py")
    untracked = _git_lines("ls-files", "--others", "--exclude-standard", "*.py")
    files = {path for path in tracked + untracked if (ROOT / path).is_file()}
    return sorted(path for path in files if not path.startswith("archive/"))


def _parse(path: str) -> ast.Module:
    return ast.parse((ROOT / path).read_text(encoding="utf-8"), filename=path)


def _imported_modules(tree: ast.Module) -> list[tuple[str, list[str]]]:
    """返回 (模块名, 导入的名称列表)；import x.y 的名称列表为空。"""
    found: list[tuple[str, list[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((alias.name, []) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append((node.module, [alias.name for alias in node.names]))
    return found


def _is_allowed_psycopg(module: str, names: list[str]) -> bool:
    if module in ("psycopg.sql", "psycopg.types.json") or module.startswith(("psycopg.sql.", "psycopg.types.json.")):
        return True
    return module == "psycopg" and bool(names) and all(name == "sql" for name in names)


def _reads_db_url_env(tree: ast.Module) -> bool:
    # 任何位置出现连接串变量名的字符串常量都算读取，覆盖 import 别名、from os import getenv、dotenv 字典等写法
    return any(isinstance(node, ast.Constant) and node.value in DB_URL_NAMES for node in ast.walk(tree))


def _violates_db_client_rule(path: str) -> bool:
    tree = _parse(path)
    for module, names in _imported_modules(tree):
        root = module.split(".")[0]
        if root in FORBIDDEN_DB_MODULES:
            return True
        if root == "psycopg" and not _is_allowed_psycopg(module, names):
            return True
    return _reads_db_url_env(tree)


def test_no_direct_database_clients() -> None:
    # 本文件自身定义了这些变量名，不参与扫描
    violators = {path for path in _scanned_files()
                 if path != "tests/test_hard_rules_static.py" and _violates_db_client_rule(path)}
    new_violators = sorted(violators - LEGACY_DB_CLIENTS)
    assert not new_violators, (
        f"禁止直接连接数据库（asyncpg、sqlalchemy、psycopg2、psycopg 连接、读取 DB_URL 类环境变量）: {new_violators}。"
        "读取使用 read-snapshot，写入使用 plan 与 apply-sql 经 MCP 执行。"
    )
    missing = sorted(path for path in LEGACY_DB_CLIENTS if not (ROOT / path).is_file())
    assert not missing, f"LEGACY_DB_CLIENTS 中的文件已不存在，从名单中删除: {missing}"


def test_sqlite_only_through_state_db() -> None:
    # 监控主机是 WSL1：sqlite3 默认的字节范围锁并发写入会损坏库，WAL 报 locking protocol；只有 state_db 的 flock 事务安全
    violators = sorted(path for path in _scanned_files() if path != "utils/state_db.py"
                       and any(module.split(".")[0] == "sqlite3" for module, _ in _imported_modules(_parse(path))))
    assert not violators, (
        f"不要直接 import sqlite3: {violators}。"
        "使用 utils.state_db.transaction / add_record / latest_record（flock 串行的 costfinder.db）。"
    )


def test_ocr_only_through_paddle_module() -> None:
    violators = set()
    for path in _scanned_files():
        if path in OCR_ALLOWED_FILES:
            continue
        for module, _ in _imported_modules(_parse(path)):
            if module.split(".")[0].startswith(OCR_MODULES):
                violators.add(path)
    new_violators = sorted(violators - LEGACY_OCR_IMPORTS)
    assert not new_violators, (
        f"图片 OCR 只允许经 utils/paddle_ocr_markdown.py 的 ocr_lines 执行，禁止直接导入 OCR 引擎: {new_violators}"
    )
    missing = sorted(path for path in LEGACY_OCR_IMPORTS if not (ROOT / path).is_file())
    assert not missing, f"LEGACY_OCR_IMPORTS 中的文件已不存在，从名单中删除: {missing}"


def _is_gate_like(name: str) -> bool:
    lowered = name.lower()
    return any(keyword in lowered for keyword in GATE_KEYWORDS)


def _has_reason_within(lines: list[str], line_number: int, span: int) -> bool:
    """line_number 为 1 起始的定义行；检查其上方 span 行内是否有 GATE-REASON 注释。"""
    start = max(0, line_number - 1 - span)
    return any(line.strip().startswith(GATE_REASON_PREFIX) for line in lines[start : line_number - 1])


def test_gate_like_names_need_reason() -> None:
    missing_reason: list[str] = []
    for path in _scanned_files():
        if not path.startswith(GATE_DIRECTORIES):
            continue
        lines = (ROOT / path).read_text(encoding="utf-8").splitlines()
        if _is_gate_like(path.rsplit("/", 1)[1]) and path not in EXISTING_GATE_NAMES:
            if not any(line.strip().startswith(GATE_REASON_PREFIX) for line in lines[:5]):
                missing_reason.append(path)
        for node in ast.walk(_parse(path)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if not _is_gate_like(node.name) or f"{path}::{node.name}" in EXISTING_GATE_NAMES:
                continue
            first_line = min([node.lineno] + [decorator.lineno for decorator in node.decorator_list])
            if not _has_reason_within(lines, first_line, 3):
                missing_reason.append(f"{path}::{node.name}")
    assert not missing_reason, (
        f"新增的门禁类名称（含 baseline、freeze、frozen、gate、hash）必须在定义上方 3 行内"
        f"（文件名则在文件前 5 行内）写 `{GATE_REASON_PREFIX} ...` 注释，说明具体失败场景以及现有手段为何失效: {missing_reason}"
    )


def test_existing_gate_names_still_exist() -> None:
    stale = []
    for entry in sorted(EXISTING_GATE_NAMES):
        path, _, name = entry.partition("::")
        if not (ROOT / path).is_file():
            stale.append(entry)
        elif name and not any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name
            for node in ast.walk(_parse(path))
        ):
            stale.append(entry)
    assert not stale, f"EXISTING_GATE_NAMES 中的条目已不存在，从名单中删除: {stale}"


def test_python_files_only_in_code_directories() -> None:
    outside = {path for path in _scanned_files() if path.split("/")[0] not in CODE_DIRECTORIES}
    new_files = sorted(outside - LEGACY_OUTSIDE_CODE_DIRS)
    assert not new_files, (
        f"Python 文件只能放在 scripts、utils、tests、crawler、archive 目录内: {new_files}。"
        "数据工作必须经 scripts/promo_pipeline.py 的命令执行。"
    )
    missing = sorted(path for path in LEGACY_OUTSIDE_CODE_DIRS if not (ROOT / path).is_file())
    assert not missing, f"LEGACY_OUTSIDE_CODE_DIRS 中的文件已不存在，从名单中删除: {missing}"
