#!/usr/bin/env python3
"""TgtoDrive 多插件仓库统一校验与 ZIP 打包脚本。

用法：
    python scripts/pack_plugin.py plugins/tg-user-bot
    python scripts/pack_plugin.py --all
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import re
import sys
import zipfile
from pathlib import Path
from typing import Any

PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
INPUT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
VALID_INPUT_TYPES = {
    "text", "textarea", "password", "email", "url", "tel", "search",
    "date", "datetime-local", "time", "color", "number", "range",
    "boolean", "switch", "select", "radio", "multiselect",
}
VALID_UI_TYPES = {
    "field", "group", "card", "grid", "tabs", "heading", "text",
    "code", "badge", "alert", "markdown", "divider", "image",
    "link", "table", "progress", "button",
}
EXCLUDED_DIR_NAMES = {"__pycache__", ".git", ".venv", "venv", ".pytest_cache", "node_modules"}
EXCLUDED_FILE_NAMES = {".DS_Store", "Thumbs.db", "settings.json", ".env"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".pyd", ".token"}


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def validate_manifest(manifest: dict[str, Any], plugin_dir: Path, raw_size: int) -> list[str]:
    errors: list[str] = []
    if raw_size > 65536:
        errors.append(f"plugin.json 超过 65,536 字节限制（当前 {raw_size} 字节）")

    if manifest.get("schema_version") != 1 or isinstance(manifest.get("schema_version"), bool):
        errors.append("schema_version 必须为整数 1")

    pid = manifest.get("id")
    if not isinstance(pid, str) or not PLUGIN_ID_RE.match(pid) or pid.lower() in WINDOWS_RESERVED:
        errors.append(f"非法插件 id：{pid!r}")

    name = manifest.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        errors.append("name 必须为 1-100 字符非空字符串")

    version = manifest.get("version")
    if not isinstance(version, str) or not 1 <= len(version.strip()) <= 50:
        errors.append("version 必须为 1-50 字符非空字符串")

    for opt_field, max_len in (("description", 4000), ("author", 100)):
        if opt_field in manifest and manifest[opt_field] is not None:
            if not isinstance(manifest[opt_field], str) or len(manifest[opt_field]) > max_len:
                errors.append(f"{opt_field} 必须为不超过 {max_len} 字符的字符串")

    entry = manifest.get("entry")
    if not isinstance(entry, str) or not entry.endswith(".py") or "\\" in entry or ".." in entry or entry.startswith("/"):
        errors.append(f"entry 必须为相对正斜杠 .py 路径：{entry!r}")
    elif not (plugin_dir / entry).is_file():
        errors.append(f"entry 文件不存在：{entry}")

    timeout = manifest.get("timeout")
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 0:
            errors.append(f"timeout 必须为非负整数或 null：{timeout!r}")

    if "cron" in manifest or "schedule" in manifest:
        errors.append("清单不允许包含 cron 或 schedule 字段")

    inputs = manifest.get("inputs", [])
    if not isinstance(inputs, list) or len(inputs) > 50:
        errors.append("inputs 必须为最多 50 项的数组")
        inputs = []

    input_names: set[str] = set()
    for idx, item in enumerate(inputs):
        if not isinstance(item, dict):
            errors.append(f"inputs[{idx}] 必须为对象")
            continue
        iname = item.get("name")
        if not isinstance(iname, str) or not INPUT_NAME_RE.match(iname):
            errors.append(f"inputs[{idx}].name 非法：{iname!r}")
        elif iname in input_names:
            errors.append(f"inputs[{idx}].name 重复：{iname}")
        else:
            input_names.add(iname)

        ilabel = item.get("label")
        if not isinstance(ilabel, str) or not 1 <= len(ilabel.strip()) <= 100:
            errors.append(f"inputs[{idx}].label 必须为 1-100 字符")

        itype = item.get("type")
        if itype not in VALID_INPUT_TYPES:
            errors.append(f"inputs[{idx}].type 不支持：{itype!r}")
            continue

        has_default = "default" in item and item["default"] is not None
        default_val = item.get("default")
        if itype in ("number", "range"):
            if has_default and not _is_finite_number(default_val):
                errors.append(f"inputs[{idx}].default 必须为有限数值")
            for bound in ("min", "max"):
                if bound in item and not _is_finite_number(item[bound]):
                    errors.append(f"inputs[{idx}].{bound} 必须为有限数值")
            if "step" in item and (not _is_finite_number(item["step"]) or item["step"] <= 0):
                errors.append(f"inputs[{idx}].step 必须为正有限数值")
        elif itype in ("boolean", "switch"):
            if has_default and not isinstance(default_val, bool):
                errors.append(f"inputs[{idx}].default 必须为布尔值")
        elif itype in ("select", "radio", "multiselect"):
            options = item.get("options")
            if not isinstance(options, list) or not 1 <= len(options) <= 100:
                errors.append(f"inputs[{idx}].options 必须为 1-100 项数组")
                opt_values: set[str] = set()
            else:
                opt_values = set()
                for oidx, opt in enumerate(options):
                    if not isinstance(opt, dict):
                        errors.append(f"inputs[{idx}].options[{oidx}] 必须为对象")
                        continue
                    ov = opt.get("value")
                    ol = opt.get("label")
                    if not isinstance(ov, str) or len(ov) > 500:
                        errors.append(f"inputs[{idx}].options[{oidx}].value 非法")
                    elif ov in opt_values:
                        errors.append(f"inputs[{idx}].options[{oidx}].value 重复：{ov!r}")
                    else:
                        opt_values.add(ov)
                    if not isinstance(ol, str) or not 1 <= len(ol) <= 100:
                        errors.append(f"inputs[{idx}].options[{oidx}].label 非法")
            if has_default:
                if itype == "multiselect":
                    if not isinstance(default_val, list) or len(set(default_val)) != len(default_val) or not all(v in opt_values for v in default_val):
                        errors.append(f"inputs[{idx}].default 必须为不重复的有效选项值数组")
                elif default_val not in opt_values:
                    errors.append(f"inputs[{idx}].default 必须是 options 中的 value：{default_val!r}")
        else:
            if has_default and not isinstance(default_val, str):
                errors.append(f"inputs[{idx}].default 必须为字符串")

    if "ui" in manifest and manifest["ui"] is not None:
        errors.extend(_validate_ui(manifest["ui"], input_names))

    return errors


def _validate_ui(ui: Any, input_names: set[str]) -> list[str]:
    errors: list[str] = []
    if not isinstance(ui, dict):
        return ["ui 必须为对象"]
    if ui.get("layout", "stack") not in ("stack", "grid"):
        errors.append("ui.layout 仅支持 stack 或 grid")
    if ui.get("width", "normal") not in ("normal", "wide", "full"):
        errors.append("ui.width 仅支持 normal、wide 或 full")

    components = ui.get("components")
    if not isinstance(components, list):
        return errors + ["ui.components 必须为数组"]

    seen_fields: set[str] = set()
    total_count = 0

    def walk(nodes: list[Any], depth: int, parent_type: str = "") -> None:
        nonlocal total_count
        if depth > 8:
            errors.append("ui 组件嵌套深度超过 8 层")
            return
        for node in nodes:
            if not isinstance(node, dict):
                errors.append("ui 组件必须为对象")
                continue
            total_count += 1
            if total_count > 200:
                errors.append("ui 组件总数超过 200")
                return
            ctype = node.get("type")
            if ctype not in VALID_UI_TYPES:
                errors.append(f"未知 ui 组件类型：{ctype!r}")
                continue
            if parent_type == "tabs" and ctype not in ("group", "card"):
                errors.append(f"tabs 子组件必须为 group 或 card，实际为 {ctype!r}")
            if ctype == "field":
                fname = node.get("name")
                if fname not in input_names:
                    errors.append(f"ui field 引用了未声明的输入：{fname!r}")
                elif fname in seen_fields:
                    errors.append(f"ui field 重复引用输入：{fname!r}")
                else:
                    seen_fields.add(fname)
            if ctype == "button":
                if node.get("action") not in ("run", "save", "reset"):
                    errors.append(f"button.action 非法：{node.get('action')!r}")
            children = node.get("children")
            if isinstance(children, list):
                walk(children, depth + 1, parent_type=ctype)

    walk(components, 1)
    return errors


def validate_python_files(plugin_dir: Path, entry_rel: str) -> list[str]:
    errors: list[str] = []
    for py_file in sorted(plugin_dir.rglob("*.py")):
        if any(part in EXCLUDED_DIR_NAMES for part in py_file.parts):
            continue
        try:
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            errors.append(f"Python 文件语法/编码错误（{py_file.name}）：{exc}")
            continue

        if py_file.resolve() == (plugin_dir / entry_rel).resolve():
            run_funcs = [
                n for n in tree.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "run"
            ]
            if len(run_funcs) != 1:
                errors.append(f"入口文件 {entry_rel} 必须定义唯一的顶层 def run(params, context)")
            else:
                fn = run_funcs[0]
                if isinstance(fn, ast.AsyncFunctionDef):
                    errors.append("run 不能为 async def，必须为同步函数")
                pos_args = len(fn.args.posonlyargs) + len(fn.args.args)
                if pos_args < 2 and not fn.args.vararg:
                    errors.append("run 函数必须支持传入两个位置实参 (params, context)")
    return errors


def collect_package_files(plugin_dir: Path) -> list[tuple[Path, str]]:
    files: list[tuple[Path, str]] = []
    seen_lower: set[str] = set()
    for path in sorted(plugin_dir.rglob("*")):
        if path.is_dir():
            continue
        rel = path.relative_to(plugin_dir)
        if any(part in EXCLUDED_DIR_NAMES for part in rel.parts):
            continue
        if path.name in EXCLUDED_FILE_NAMES or path.suffix.lower() in EXCLUDED_SUFFIXES:
            continue
        if path.is_symlink():
            raise ValueError(f"不支持软链接：{rel}")
        arcname = rel.as_posix()
        lower = arcname.lower()
        if lower in seen_lower:
            raise ValueError(f"存在仅大小写不同的重复路径：{arcname}")
        seen_lower.add(lower)
        files.append((path, arcname))
    return files


def validate_and_pack(plugin_dir: Path, dist_dir: Path, pack: bool = True) -> Path | None:
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.is_file():
        raise ValueError(f"未找到 {manifest_path}")

    raw_bytes = manifest_path.read_bytes()
    manifest = json.loads(raw_bytes.decode("utf-8"))
    errors = validate_manifest(manifest, plugin_dir, len(raw_bytes))
    if not errors:
        errors.extend(validate_python_files(plugin_dir, manifest["entry"]))
    if errors:
        raise ValueError("清单/代码校验失败：\n- " + "\n- ".join(errors))

    files = collect_package_files(plugin_dir)
    if len(files) > 500:
        raise ValueError(f"打包条目数超过 500 上限：{len(files)}")
    total_uncompressed = sum(p.stat().st_size for p, _ in files)
    if total_uncompressed > 50 * 1024 * 1024:
        raise ValueError(f"解压总大小超过 50 MiB 上限：{total_uncompressed}")

    if not pack:
        print(f"[OK] 校验通过：{manifest['id']} v{manifest['version']}（{len(files)} 个文件）")
        return None

    dist_dir.mkdir(parents=True, exist_ok=True)
    zip_path = dist_dir / f"{manifest['id']}-{manifest['version']}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path, arcname in files:
            zf.write(file_path, arcname)

    zip_bytes = zip_path.read_bytes()
    if len(zip_bytes) > 10 * 1024 * 1024:
        raise ValueError(f"压缩包大小超过 10 MiB 上限：{len(zip_bytes)}")

    sha256 = hashlib.sha256(zip_bytes).hexdigest()
    print(f"[OK] 已打包：{zip_path}")
    print(f"     id={manifest['id']} version={manifest['version']} files={len(files)} size={len(zip_bytes)} bytes")
    print(f"     sha256={sha256}")
    return zip_path


def main() -> int:
    parser = argparse.ArgumentParser(description="校验并打包 TgtoDrive 插件")
    parser.add_argument("plugin_dirs", nargs="*", help="插件目录路径，例如 plugins/tg-user-bot")
    parser.add_argument("--all", action="store_true", help="处理 plugins/ 下全部含 plugin.json 的子目录")
    parser.add_argument("--dist", default="dist", help="输出目录（默认 dist）")
    parser.add_argument("--check-only", action="store_true", help="仅校验，不生成 ZIP")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    targets: list[Path] = []
    if args.all:
        plugins_root = repo_root / "plugins"
        if plugins_root.is_dir():
            for child in sorted(plugins_root.iterdir()):
                if child.is_dir() and (child / "plugin.json").is_file():
                    targets.append(child)
    else:
        targets = [Path(p).resolve() for p in args.plugin_dirs]

    if not targets:
        print("请指定插件目录或传入 --all", file=sys.stderr)
        return 2

    dist_dir = (repo_root / args.dist).resolve() if not Path(args.dist).is_absolute() else Path(args.dist)
    for target in targets:
        try:
            validate_and_pack(target, dist_dir, pack=not args.check_only)
        except Exception as exc:  # noqa: BLE001
            print(f"[FAIL] {target}: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
