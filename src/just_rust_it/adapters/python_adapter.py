"""Python language adapter using Python's stdlib `ast` module."""

from __future__ import annotations

import ast
import re
import textwrap
from pathlib import Path
from typing import Any

from just_rust_it.adapters.base import (
    BaseLanguageAdapter,
    ModuleGenerationContext,
    TypeMappingContext,
    sanitize_rust_ident,
)
from just_rust_it.models import (
    DependencyMapping,
    FieldSpec,
    GeneratedRustModule,
    ImportRecord,
    MappedType,
    ParameterSpec,
    ParsedFileAST,
    SourceFileRecord,
    SymbolMapping,
    SymbolRecord,
    UnresolvedItem,
)

PYTHON_STDLIB_MODULES: frozenset[str] = frozenset({
    "abc", "argparse", "array", "ast", "asyncio", "base64", "bisect",
    "collections", "concurrent", "contextlib", "copy", "csv", "ctypes",
    "dataclasses", "datetime", "decimal", "enum", "errno", "fcntl",
    "fnmatch", "functools", "gc", "glob", "gzip", "hashlib", "heapq",
    "hmac", "html", "http", "importlib", "inspect", "io", "itertools",
    "json", "logging", "math", "multiprocessing", "operator", "os",
    "pathlib", "pickle", "platform", "pprint", "queue", "random", "re",
    "shutil", "signal", "socket", "sqlite3", "ssl", "stat", "statistics",
    "string", "struct", "subprocess", "sys", "tempfile", "textwrap",
    "threading", "time", "tomllib", "traceback", "types", "typing",
    "unittest", "urllib", "uuid", "warnings", "weakref", "xml", "zipfile",
    "zlib",
})

PYTHON_CRATE_MAP: dict[str, tuple[str, str, str, str]] = {
    "requests": ("reqwest", "0.12", "mapped", "HTTP client equivalent"),
    "httpx": ("reqwest", "0.12", "mapped", "Async/sync HTTP client"),
    "pydantic": ("serde", "1.0", "mapped", "Data validation & serialization via serde"),
    "fastapi": ("axum", "0.7", "mapped", "Web framework equivalent"),
    "flask": ("axum", "0.7", "mapped", "Web framework equivalent"),
    "click": ("clap", "4.5", "mapped", "CLI argument parser"),
    "typer": ("clap", "4.5", "mapped", "CLI argument parser"),
    "numpy": ("ndarray", "0.16", "mapped", "N-dimensional array library"),
    "pandas": ("polars", "0.43", "mapped", "DataFrame library"),
    "pytest": ("std::test", "", "stdlib_equivalent", "Use Rust built-in #[test]"),
    "pyyaml": ("serde_yaml", "0.9", "mapped", "YAML serialization"),
    "yaml": ("serde_yaml", "0.9", "mapped", "YAML serialization"),
    "toml": ("toml", "0.8", "mapped", "TOML parsing"),
    "aiohttp": ("reqwest", "0.12", "mapped", "Async HTTP"),
    "sqlalchemy": ("sqlx", "0.8", "mapped", "SQL toolkit"),
    "regex": ("regex", "1.11", "mapped", "Regular expressions"),
    "cryptography": ("ring", "0.17", "mapped", "Cryptography primitives"),
    "pillow": ("image", "0.25", "mapped", "Image processing"),
    "json": ("serde_json", "1.0", "mapped", "JSON serialization"),
    "logging": ("tracing", "0.1", "mapped", "Structured logging"),
    "asyncio": ("tokio", "1", "mapped", "Async runtime"),
    "argparse": ("clap", "4.5", "mapped", "CLI parsing"),
}


class PythonAdapter(BaseLanguageAdapter):
    """Language adapter for Python projects using stdlib `ast`."""

    language_id = "python"
    display_name = "Python"
    file_extensions = (".py", ".pyi")
    header_extensions = ()
    config_filenames = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")

    def parse_file(self, file_record: SourceFileRecord, content: str) -> ParsedFileAST:
        rel_path = file_record.rel_path
        module_name = rel_path[:-3].replace("/", ".") if rel_path.endswith(".py") else rel_path.replace("/", ".")
        if module_name.endswith(".__init__"):
            module_name = module_name[:-9]

        parsed_ast = ParsedFileAST(
            file_record=file_record,
            module_name=module_name,
            package_name=module_name.rsplit(".", 1)[0] if "." in module_name else "",
            parser_backend="python-stdlib-ast",
        )

        try:
            tree = ast.parse(content, filename=rel_path, type_comments=True)
        except SyntaxError as exc:
            parsed_ast.parse_warnings.append(f"SyntaxError at line {exc.lineno}: {exc.msg}")
            return parsed_ast

        lines = content.splitlines()
        module_globals: set[str] = set()

        # First pass: imports and module-level variables/constants
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_pkg = alias.name.split(".")[0]
                    parsed_ast.imports.append(ImportRecord(
                        source_file=rel_path,
                        raw_import=f"import {alias.name}",
                        external_package=alias.name,
                        imported_symbols=[alias.asname or alias.name],
                        is_stdlib=(top_pkg in PYTHON_STDLIB_MODULES),
                        line_number=node.lineno,
                    ))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                top_pkg = mod.split(".")[0] if mod else ""
                syms = [a.name for a in node.names]
                prefix = "." * node.level
                parsed_ast.imports.append(ImportRecord(
                    source_file=rel_path,
                    raw_import=f"from {prefix}{mod} import {', '.join(syms)}",
                    external_package=f"{prefix}{mod}",
                    imported_symbols=syms,
                    is_stdlib=(node.level == 0 and top_pkg in PYTHON_STDLIB_MODULES),
                    is_relative=(node.level > 0),
                    line_number=node.lineno,
                ))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                self._extract_module_var(node, rel_path, lines, parsed_ast, module_globals)

        # Second pass: classes, functions, and __main__ entry point
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                self._extract_class(node, rel_path, lines, parsed_ast, module_globals)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sym = self._extract_function(node, rel_path, lines, module_globals, parent_class="")
                if sym.name == "main":
                    sym.is_entry_point = True
                    parsed_ast.entry_points.append(sym.symbol_id)
                parsed_ast.symbols.append(sym)
            elif isinstance(node, ast.If) and self._is_main_guard(node):
                end_line = getattr(node, "end_lineno", node.lineno) or node.lineno
                calls = self._collect_calls(node)
                main_sym = SymbolRecord(
                    symbol_id=f"{rel_path}::__main__#function",
                    name="__main__",
                    qualified_name="__main__",
                    kind="function",
                    language="python",
                    file_path=rel_path,
                    start_line=node.lineno,
                    end_line=end_line,
                    visibility="public",
                    signature="if __name__ == '__main__':",
                    body_source="\n".join(lines[node.lineno - 1 : end_line]),
                    calls=calls,
                    is_entry_point=True,
                )
                parsed_ast.symbols.append(main_sym)
                parsed_ast.entry_points.append(main_sym.symbol_id)

        return parsed_ast

    def _is_main_guard(self, node: ast.If) -> bool:
        try:
            src = ast.unparse(node.test)
            return "__name__" in src and "__main__" in src
        except Exception:
            return False

    def _extract_module_var(
        self,
        node: ast.Assign | ast.AnnAssign,
        rel_path: str,
        lines: list[str],
        parsed_ast: ParsedFileAST,
        module_globals: set[str],
    ) -> None:
        targets: list[ast.expr] = []
        ann = ""
        default_val = ""
        if isinstance(node, ast.AnnAssign):
            targets = [node.target]
            ann = ast.unparse(node.annotation)
            if node.value is not None:
                default_val = ast.unparse(node.value)
        else:
            targets = list(node.targets)
            default_val = ast.unparse(node.value)

        end_line = getattr(node, "end_lineno", node.lineno) or node.lineno
        src = "\n".join(lines[node.lineno - 1 : end_line])
        for tgt in targets:
            if isinstance(tgt, ast.Name):
                name = tgt.id
                module_globals.add(name)
                is_const = name.isupper()
                kind = "constant" if is_const else "global_var"
                vis = "private" if name.startswith("_") else "public"
                parsed_ast.symbols.append(SymbolRecord(
                    symbol_id=f"{rel_path}::{name}#{kind}",
                    name=name,
                    qualified_name=name,
                    kind=kind,
                    language="python",
                    file_path=rel_path,
                    start_line=node.lineno,
                    end_line=end_line,
                    visibility=vis,
                    signature=src.strip(),
                    return_type=ann,
                    body_source=default_val,
                ))

    def _extract_class(
        self,
        node: ast.ClassDef,
        rel_path: str,
        lines: list[str],
        parsed_ast: ParsedFileAST,
        module_globals: set[str],
    ) -> None:
        end_line = getattr(node, "end_lineno", node.lineno) or node.lineno
        bases = [ast.unparse(b) for b in node.bases]
        decorators = [ast.unparse(d) for d in node.decorator_list]
        is_enum = any(b in ("Enum", "IntEnum", "StrEnum", "enum.Enum") for b in bases)
        is_protocol = any(b in ("Protocol", "typing.Protocol", "ABC", "abc.ABC") for b in bases)
        kind = "enum" if is_enum else ("interface" if is_protocol else "class")
        vis = "private" if node.name.startswith("_") else "public"
        fields: list[FieldSpec] = []
        seen_fields: set[str] = set()

        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                fname = stmt.target.id
                if fname not in seen_fields:
                    seen_fields.add(fname)
                    fields.append(FieldSpec(
                        name=fname,
                        type_annotation=ast.unparse(stmt.annotation),
                        visibility="private" if fname.startswith("_") else "public",
                        default_value=ast.unparse(stmt.value) if stmt.value else "",
                    ))
            elif isinstance(stmt, ast.Assign):
                for t in stmt.targets:
                    if isinstance(t, ast.Name) and t.id not in seen_fields:
                        seen_fields.add(t.id)
                        fields.append(FieldSpec(
                            name=t.id,
                            type_annotation="",
                            visibility="private" if t.id.startswith("_") else "public",
                            default_value=ast.unparse(stmt.value),
                            is_static=not is_enum,
                        ))
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if stmt.name == "__init__":
                    for sub in ast.walk(stmt):
                        if (
                            isinstance(sub, ast.Assign)
                            and len(sub.targets) == 1
                            and isinstance(sub.targets[0], ast.Attribute)
                            and isinstance(sub.targets[0].value, ast.Name)
                            and sub.targets[0].value.id == "self"
                        ):
                            attr = sub.targets[0].attr
                            if attr not in seen_fields:
                                seen_fields.add(attr)
                                fields.append(FieldSpec(
                                    name=attr,
                                    type_annotation="",
                                    visibility="private" if attr.startswith("_") else "public",
                                ))
                        elif (
                            isinstance(sub, ast.AnnAssign)
                            and isinstance(sub.target, ast.Attribute)
                            and isinstance(sub.target.value, ast.Name)
                            and sub.target.value.id == "self"
                        ):
                            attr = sub.target.attr
                            if attr not in seen_fields:
                                seen_fields.add(attr)
                                fields.append(FieldSpec(
                                    name=attr,
                                    type_annotation=ast.unparse(sub.annotation),
                                    visibility="private" if attr.startswith("_") else "public",
                                ))

        class_sym = SymbolRecord(
            symbol_id=f"{rel_path}::{node.name}#{kind}",
            name=node.name,
            qualified_name=node.name,
            kind=kind,
            language="python",
            file_path=rel_path,
            start_line=node.lineno,
            end_line=end_line,
            visibility=vis,
            signature=f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}",
            fields=fields,
            bases=bases,
            annotations=decorators,
            docstring=ast.get_docstring(node) or "",
            body_source="\n".join(lines[node.lineno - 1 : end_line]),
            type_refs=bases,
        )
        parsed_ast.symbols.append(class_sym)

        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                msym = self._extract_function(
                    stmt, rel_path, lines, module_globals, parent_class=node.name
                )
                parsed_ast.symbols.append(msym)

    def _extract_function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        rel_path: str,
        lines: list[str],
        module_globals: set[str],
        parent_class: str,
    ) -> SymbolRecord:
        end_line = getattr(node, "end_lineno", node.lineno) or node.lineno
        is_async = isinstance(node, ast.AsyncFunctionDef)
        kind = "method" if parent_class else "function"
        qname = f"{parent_class}.{node.name}" if parent_class else node.name
        vis = "private" if (node.name.startswith("_") and not node.name.startswith("__")) else "public"

        params: list[ParameterSpec] = []
        all_args = list(node.args.posonlyargs) + list(node.args.args)
        defaults_offset = len(all_args) - len(node.args.defaults)
        for idx, arg in enumerate(all_args):
            if parent_class and idx == 0 and arg.arg in ("self", "cls"):
                continue
            default_expr = ""
            if idx >= defaults_offset:
                default_expr = ast.unparse(node.args.defaults[idx - defaults_offset])
            params.append(ParameterSpec(
                name=arg.arg,
                type_annotation=ast.unparse(arg.annotation) if arg.annotation else "",
                default_value=default_expr,
            ))
        for idx, arg in enumerate(node.args.kwonlyargs):
            d_expr = ""
            if idx < len(node.args.kw_defaults) and node.args.kw_defaults[idx] is not None:
                d_expr = ast.unparse(node.args.kw_defaults[idx])
            params.append(ParameterSpec(
                name=arg.arg,
                type_annotation=ast.unparse(arg.annotation) if arg.annotation else "",
                default_value=d_expr,
            ))
        if node.args.vararg:
            params.append(ParameterSpec(
                name=f"*{node.args.vararg.arg}",
                type_annotation=ast.unparse(node.args.vararg.annotation) if node.args.vararg.annotation else "",
                is_variadic=True,
            ))
        if node.args.kwarg:
            params.append(ParameterSpec(
                name=f"**{node.args.kwarg.arg}",
                type_annotation=ast.unparse(node.args.kwarg.annotation) if node.args.kwarg.annotation else "",
                is_variadic=True,
            ))

        ret_ann = ast.unparse(node.returns) if node.returns else ""
        calls = self._collect_calls(node)
        type_refs: list[str] = []
        for p in params:
            if p.type_annotation:
                type_refs.extend(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", p.type_annotation))
        if ret_ann:
            type_refs.extend(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", ret_ann))

        global_reads: set[str] = set()
        global_writes: set[str] = set()
        flags: list[str] = []
        for sub in ast.walk(node):
            if isinstance(sub, ast.Global):
                global_writes.update(sub.names)
            elif isinstance(sub, ast.Name) and sub.id in module_globals:
                if isinstance(sub.ctx, ast.Store):
                    global_writes.add(sub.id)
                else:
                    global_reads.add(sub.id)
            elif isinstance(sub, ast.Call):
                cname = self._call_name(sub.func)
                if cname in ("eval", "exec", "getattr", "setattr", "__import__", "compile"):
                    flags.append(f"dynamic_python:{cname}")
            elif isinstance(sub, (ast.Yield, ast.YieldFrom)):
                flags.append("generator_yield")

        if node.args.kwarg:
            flags.append("variadic_kwargs")
        if node.args.vararg:
            flags.append("variadic_args")

        param_sig = ", ".join(
            f"{p.name}: {p.type_annotation}" if p.type_annotation else p.name for p in params
        )
        async_kw = "async " if is_async else ""
        sig = f"{async_kw}def {node.name}({param_sig})" + (f" -> {ret_ann}" if ret_ann else "")

        return SymbolRecord(
            symbol_id=f"{rel_path}::{qname}#{kind}",
            name=node.name,
            qualified_name=qname,
            kind=kind,
            language="python",
            file_path=rel_path,
            start_line=node.lineno,
            end_line=end_line,
            visibility=vis,
            signature=sig,
            parameters=params,
            return_type=ret_ann,
            modifiers=["async"] if is_async else [],
            annotations=[ast.unparse(d) for d in node.decorator_list],
            docstring=ast.get_docstring(node) or "",
            body_source="\n".join(lines[node.lineno - 1 : end_line]),
            calls=calls,
            type_refs=sorted(set(type_refs)),
            global_reads=sorted(global_reads),
            global_writes=sorted(global_writes),
            is_async=is_async,
            parent_symbol=f"{rel_path}::{parent_class}#class" if parent_class else "",
            raw_construct_flags=sorted(set(flags)),
        )

    def _call_name(self, expr: ast.expr) -> str:
        if isinstance(expr, ast.Name):
            return expr.id
        if isinstance(expr, ast.Attribute):
            base = self._call_name(expr.value)
            return f"{base}.{expr.attr}" if base else expr.attr
        return ""

    def _collect_calls(self, node: ast.AST) -> list[str]:
        calls: list[str] = []
        seen: set[str] = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                cname = self._call_name(sub.func)
                if cname and cname not in seen:
                    seen.add(cname)
                    calls.append(cname)
        return calls

    def resolve_imports(
        self, parsed: ParsedFileAST, all_files: dict[str, SourceFileRecord]
    ) -> list[ImportRecord]:
        resolved: list[ImportRecord] = []
        cur_dir = Path(parsed.file_record.rel_path).parent
        for imp in parsed.imports:
            if imp.is_stdlib:
                resolved.append(imp)
                continue
            pkg = imp.external_package
            target = ""
            if imp.is_relative:
                dots = len(pkg) - len(pkg.lstrip("."))
                rem = pkg.lstrip(".")
                base = cur_dir
                for _ in range(max(0, dots - 1)):
                    base = base.parent
                rel_parts = rem.replace(".", "/") if rem else ""
                candidates = [
                    (base / f"{rel_parts}.py").as_posix() if rel_parts else "",
                    (base / rel_parts / "__init__.py").as_posix() if rel_parts else (base / "__init__.py").as_posix(),
                ]
                for c in candidates:
                    c_norm = c.lstrip("./")
                    if c_norm in all_files:
                        target = c_norm
                        break
            else:
                as_path = pkg.replace(".", "/")
                for cand in (f"{as_path}.py", f"{as_path}/__init__.py", f"src/{as_path}.py", f"src/{as_path}/__init__.py"):
                    if cand in all_files:
                        target = cand
                        break
                # Also check imported symbol as submodule
                if not target and imp.imported_symbols:
                    for sym in imp.imported_symbols:
                        cand = f"{as_path}/{sym}.py"
                        if cand in all_files:
                            target = cand
                            break
            resolved.append(ImportRecord(
                source_file=imp.source_file,
                raw_import=imp.raw_import,
                target_file=target,
                external_package="" if target else pkg,
                imported_symbols=imp.imported_symbols,
                is_stdlib=imp.is_stdlib,
                is_relative=imp.is_relative,
                line_number=imp.line_number,
            ))
        return resolved

    def map_type(self, source_type: str, context: TypeMappingContext) -> MappedType:
        t = source_type.strip()
        if not t or t == "None":
            return MappedType(rust_type="()")
        primitives = {
            "int": "i64",
            "float": "f64",
            "bool": "bool",
            "str": "String",
            "bytes": "Vec<u8>",
            "bytearray": "Vec<u8>",
            "object": "serde_json::Value",
        }
        if t in primitives:
            imports = ["serde_json"] if t == "object" else []
            return MappedType(rust_type=primitives[t], needs_import=imports)
        if t == "Any" or t == "typing.Any":
            return MappedType(
                rust_type="serde_json::Value",
                needs_import=["serde_json"],
                is_exact=False,
                notes="Dynamic Any mapped to serde_json::Value; specialize with concrete type or trait",
            )
        # Union with None: X | None or Optional[X]
        if t.startswith("Optional[") and t.endswith("]"):
            inner = self.map_type(t[9:-1], context)
            return MappedType(rust_type=f"Option<{inner.rust_type}>", needs_import=inner.needs_import, is_exact=inner.is_exact)
        if "|" in t:
            parts = [p.strip() for p in t.split("|")]
            if "None" in parts and len(parts) == 2:
                other = [p for p in parts if p != "None"][0]
                inner = self.map_type(other, context)
                return MappedType(rust_type=f"Option<{inner.rust_type}>", needs_import=inner.needs_import, is_exact=inner.is_exact)
        if (t.startswith("list[") or t.startswith("List[") or t.startswith("Sequence[")) and t.endswith("]"):
            inner_str = t[t.find("[") + 1 : -1]
            inner = self.map_type(inner_str, context)
            return MappedType(rust_type=f"Vec<{inner.rust_type}>", needs_import=inner.needs_import, is_exact=inner.is_exact)
        if (t.startswith("set[") or t.startswith("Set[")) and t.endswith("]"):
            inner_str = t[t.find("[") + 1 : -1]
            inner = self.map_type(inner_str, context)
            return MappedType(
                rust_type=f"std::collections::HashSet<{inner.rust_type}>",
                needs_import=inner.needs_import,
                is_exact=inner.is_exact,
            )
        if (t.startswith("dict[") or t.startswith("Dict[")) and t.endswith("]"):
            inner_str = t[t.find("[") + 1 : -1]
            kv = self._split_top_level(inner_str)
            if len(kv) == 2:
                k_m = self.map_type(kv[0], context)
                v_m = self.map_type(kv[1], context)
                return MappedType(
                    rust_type=f"std::collections::HashMap<{k_m.rust_type}, {v_m.rust_type}>",
                    needs_import=k_m.needs_import + v_m.needs_import,
                    is_exact=k_m.is_exact and v_m.is_exact,
                )
        if (t.startswith("tuple[") or t.startswith("Tuple[")) and t.endswith("]"):
            inner_str = t[t.find("[") + 1 : -1]
            raw_parts = self._split_top_level(inner_str)
            if len(raw_parts) == 2 and raw_parts[1] == "...":
                elem = self.map_type(raw_parts[0], context)
                return MappedType(
                    rust_type=f"Vec<{elem.rust_type}>",
                    needs_import=elem.needs_import,
                    is_exact=elem.is_exact,
                )
            elems = [self.map_type(e, context) for e in raw_parts]
            return MappedType(
                rust_type=f"({', '.join(e.rust_type for e in elems)})",
                is_exact=all(e.is_exact for e in elems),
            )
        if t in context.known_types:
            return MappedType(rust_type=context.known_types[t])
        ident, _, _ = sanitize_rust_ident(t.split(".")[-1])
        return MappedType(rust_type=ident, is_exact=False, notes=f"Unresolved custom type '{t}'")

    def _split_top_level(self, text: str) -> list[str]:
        parts: list[str] = []
        depth = 0
        cur: list[str] = []
        for ch in text:
            if ch in "[({":
                depth += 1
            elif ch in "])}":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        if cur:
            parts.append("".join(cur).strip())
        return parts

    def map_dependency(self, dep_name: str) -> DependencyMapping | None:
        key = dep_name.split(".")[0].lower()
        if key in PYTHON_STDLIB_MODULES:
            return DependencyMapping(
                source_ecosystem="python",
                source_package=dep_name,
                rust_crate="std",
                status="stdlib_equivalent",
                notes=f"Python stdlib '{dep_name}' maps to Rust std or standard crates",
            )
        if key in PYTHON_CRATE_MAP:
            crate, ver, status, notes = PYTHON_CRATE_MAP[key]
            return DependencyMapping(
                source_ecosystem="python",
                source_package=dep_name,
                rust_crate=crate,
                version_hint=ver,
                status=status,
                notes=notes,
            )
        return DependencyMapping(
            source_ecosystem="python",
            source_package=dep_name,
            rust_crate="",
            status="manual_port_required",
            notes=f"No automatic crate mapping for Python package '{dep_name}'",
        )

    def assess_migration_risks(self, parsed: ParsedFileAST) -> list[UnresolvedItem]:
        items: list[UnresolvedItem] = []
        idx = 1
        for sym in parsed.symbols:
            for flag in sym.raw_construct_flags:
                items.append(UnresolvedItem(
                    item_id=f"{parsed.file_record.rel_path}::risk_{idx}",
                    file_path=parsed.file_record.rel_path,
                    symbol_id=sym.symbol_id,
                    category=flag,
                    severity="high" if "dynamic_python" in flag else "medium",
                    source_construct=sym.signature,
                    reason=f"Python construct '{flag}' has no direct static Rust equivalent",
                    suggested_strategy="Replace dynamic behavior with typed enums, traits, or explicit match dispatch",
                    line_number=sym.start_line,
                ))
                idx += 1
        return items

    def generate_rust_module(
        self, parsed: ParsedFileAST, ctx: ModuleGenerationContext
    ) -> GeneratedRustModule:
        lines_out: list[str] = [
            f"//! Migrated from `{parsed.file_record.rel_path}` (Python)",
            f"//! Original module: `{parsed.module_name}`",
            "",
        ]
        symbol_mappings: list[SymbolMapping] = []
        unresolved: list[UnresolvedItem] = []
        is_partial = False
        type_ctx = TypeMappingContext(
            known_types={
                s.name: sanitize_rust_ident(s.name, preserve=ctx.preserve_names)[0]
                for s in parsed.symbols
                if s.kind in ("class", "enum", "interface")
            }
        )

        # Emit internal `use crate::...` statements
        for imp in parsed.imports:
            if imp.target_file and imp.target_file in ctx.internal_module_map:
                mod_path = ctx.internal_module_map[imp.target_file]
                if imp.imported_symbols and "*" not in imp.imported_symbols:
                    syms = ", ".join(sanitize_rust_ident(s)[0] for s in imp.imported_symbols)
                    lines_out.append(f"use crate::{mod_path}::{{{syms}}};")
                else:
                    lines_out.append(f"use crate::{mod_path}::*;")
        if any(i.target_file for i in parsed.imports):
            lines_out.append("")

        # Parse original AST once for body translation
        try:
            py_tree = ast.parse("\n".join(self._read_symbol_source(parsed)))
        except Exception:
            py_tree = None

        # Group methods under classes
        methods_by_class: dict[str, list[SymbolRecord]] = {}
        for sym in parsed.symbols:
            if sym.kind == "method" and sym.parent_symbol:
                methods_by_class.setdefault(sym.parent_symbol, []).append(sym)

        for sym in parsed.symbols:
            if sym.kind in ("constant", "global_var"):
                r_name, preserved, reason = sanitize_rust_ident(sym.name, preserve=ctx.preserve_names)
                r_type = self.map_type(sym.return_type, type_ctx).rust_type if sym.return_type else "i64"
                val_expr = self._translate_expr_str(sym.body_source) or "Default::default()"
                vis = "pub " if sym.visibility == "public" else ""
                if sym.kind == "constant" and sym.return_type in ("int", "float", "bool", "str", ""):
                    if r_type == "String":
                        lines_out.append(f'{vis}const {r_name}: &str = {val_expr if val_expr.startswith(chr(34)) else chr(34) + val_expr + chr(34)};')
                    else:
                        lines_out.append(f"{vis}const {r_name}: {r_type} = {val_expr};")
                else:
                    lines_out.append(
                        f"// Global state migrated from `{sym.name}`; consider passing explicitly or using std::sync::OnceLock"
                    )
                    lines_out.append(f"{vis}fn get_{r_name.lower()}() -> {r_type} {{ {val_expr} }}")
                symbol_mappings.append(SymbolMapping(
                    source_symbol_id=sym.symbol_id,
                    source_name=sym.name,
                    source_qualified_name=sym.qualified_name,
                    source_file=parsed.file_record.rel_path,
                    source_kind=sym.kind,
                    rust_name=r_name,
                    rust_qualified_name=f"{ctx.module_path}::{r_name}",
                    rust_file=ctx.rust_path,
                    rust_kind="const" if sym.kind == "constant" else "fn",
                    preserved_name=preserved,
                    rename_reason=reason,
                    strategy="direct" if sym.kind == "constant" else "adapted",
                ))
                lines_out.append("")

            elif sym.kind in ("class", "enum", "interface"):
                r_name, preserved, reason = sanitize_rust_ident(sym.name, preserve=ctx.preserve_names)
                vis = "pub " if sym.visibility == "public" else ""
                if sym.docstring:
                    for dline in sym.docstring.splitlines():
                        lines_out.append(f"/// {dline}")

                if sym.kind == "enum":
                    lines_out.append("#[derive(Debug, Clone, PartialEq, Eq)]")
                    lines_out.append(f"{vis}enum {r_name} {{")
                    for fld in sym.fields:
                        f_name, _, _ = sanitize_rust_ident(fld.name)
                        lines_out.append(f"    {f_name},")
                    lines_out.append("}")
                elif sym.kind == "interface":
                    lines_out.append(f"{vis}trait {r_name} {{")
                    for m in methods_by_class.get(sym.symbol_id, []):
                        m_name, _, _ = sanitize_rust_ident(m.name)
                        sig = self._rust_fn_signature(m, m_name, type_ctx, is_method=True, is_trait=True)
                        lines_out.append(f"    {sig};")
                    lines_out.append("}")
                else:
                    lines_out.append("#[derive(Debug, Clone, Default)]")
                    lines_out.append(f"{vis}struct {r_name} {{")
                    for fld in sym.fields:
                        if fld.is_static:
                            continue
                        f_name, _, _ = sanitize_rust_ident(fld.name)
                        f_type = self.map_type(fld.type_annotation, type_ctx).rust_type if fld.type_annotation else "String"
                        f_vis = "pub " if fld.visibility == "public" else ""
                        lines_out.append(f"    {f_vis}{f_name}: {f_type},")
                    lines_out.append("}")
                    class_methods = methods_by_class.get(sym.symbol_id, [])
                    if class_methods:
                        lines_out.append("")
                        lines_out.append(f"impl {r_name} {{")
                        for m in class_methods:
                            m_name = "new" if m.name == "__init__" else sanitize_rust_ident(m.name)[0]
                            m_preserved = m_name == m.name
                            m_reason = "Python constructor `__init__` mapped to idiomatic `new`" if m.name == "__init__" else ""
                            fn_lines, fn_unres = self._emit_rust_function(
                                m, m_name, type_ctx, indent="    ", is_method=(m.name != "__init__"),
                                owner_type=r_name, ctx=ctx, owner_fields=sym.fields,
                            )
                            lines_out.extend(fn_lines)
                            unresolved.extend(fn_unres)
                            if fn_unres:
                                is_partial = True
                            symbol_mappings.append(SymbolMapping(
                                source_symbol_id=m.symbol_id,
                                source_name=m.name,
                                source_qualified_name=m.qualified_name,
                                source_file=parsed.file_record.rel_path,
                                source_kind="method",
                                rust_name=m_name,
                                rust_qualified_name=f"{ctx.module_path}::{r_name}::{m_name}",
                                rust_file=ctx.rust_path,
                                rust_kind="method",
                                preserved_name=m_preserved,
                                rename_reason=m_reason,
                                strategy="unresolved" if fn_unres else "direct",
                            ))
                        lines_out.append("}")

                symbol_mappings.append(SymbolMapping(
                    source_symbol_id=sym.symbol_id,
                    source_name=sym.name,
                    source_qualified_name=sym.qualified_name,
                    source_file=parsed.file_record.rel_path,
                    source_kind=sym.kind,
                    rust_name=r_name,
                    rust_qualified_name=f"{ctx.module_path}::{r_name}",
                    rust_file=ctx.rust_path,
                    rust_kind="enum" if sym.kind == "enum" else ("trait" if sym.kind == "interface" else "struct"),
                    preserved_name=preserved,
                    rename_reason=reason,
                    strategy="direct",
                ))
                lines_out.append("")

            elif sym.kind == "function":
                if sym.name == "__main__":
                    r_name, preserved, reason = ("main", False, "Python `__main__` guard mapped to `main()`")
                else:
                    r_name, preserved, reason = sanitize_rust_ident(sym.name, preserve=ctx.preserve_names)
                fn_lines, fn_unres = self._emit_rust_function(
                    sym, r_name, type_ctx, indent="", is_method=False, owner_type="", ctx=ctx
                )
                lines_out.extend(fn_lines)
                lines_out.append("")
                unresolved.extend(fn_unres)
                if fn_unres:
                    is_partial = True
                symbol_mappings.append(SymbolMapping(
                    source_symbol_id=sym.symbol_id,
                    source_name=sym.name,
                    source_qualified_name=sym.qualified_name,
                    source_file=parsed.file_record.rel_path,
                    source_kind="function",
                    rust_name=r_name,
                    rust_qualified_name=f"{ctx.module_path}::{r_name}",
                    rust_file=ctx.rust_path,
                    rust_kind="fn",
                    preserved_name=preserved,
                    rename_reason=reason,
                    strategy="unresolved" if fn_unres else "direct",
                ))

        return GeneratedRustModule(
            source_path=parsed.file_record.rel_path,
            rust_path=ctx.rust_path,
            module_path=ctx.module_path,
            rust_code="\n".join(lines_out).rstrip() + "\n",
            symbol_mappings=symbol_mappings,
            unresolved_items=unresolved,
            is_partial=is_partial,
        )

    def _read_symbol_source(self, parsed: ParsedFileAST) -> list[str]:
        return [s.body_source for s in parsed.symbols if s.body_source]

    def _method_mutates_self(self, sym: SymbolRecord) -> bool:
        try:
            tree = ast.parse(textwrap.dedent(sym.body_source))
        except Exception:
            return False
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for tgt in targets:
                    if isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name) and tgt.value.id == "self":
                        return True
                    if isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Attribute):
                        if isinstance(tgt.value.value, ast.Name) and tgt.value.value.id == "self":
                            return True
        return False

    def _rust_fn_signature(
        self,
        sym: SymbolRecord,
        rust_name: str,
        type_ctx: TypeMappingContext,
        *,
        is_method: bool = False,
        is_trait: bool = False,
        owner_type: str = "",
        mutates_self: bool = False,
    ) -> str:
        vis = "" if is_trait else ("pub " if sym.visibility == "public" else "")
        async_kw = "async " if sym.is_async else ""
        r_params: list[str] = []
        if is_method:
            r_params.append("&mut self" if mutates_self else "&self")
        for p in sym.parameters:
            if p.is_variadic:
                continue
            p_name, _, _ = sanitize_rust_ident(p.name)
            p_type = self.map_type(p.type_annotation, type_ctx).rust_type if p.type_annotation else "i64"
            r_params.append(f"{p_name}: {p_type}")
        if sym.name == "__init__" and owner_type:
            ret_part = f" -> {owner_type}"
        elif sym.return_type and sym.return_type != "None":
            ret_mapped = self.map_type(sym.return_type, type_ctx).rust_type
            ret_part = f" -> {ret_mapped}"
        else:
            ret_part = ""
        return f"{vis}{async_kw}fn {rust_name}({', '.join(r_params)}){ret_part}"

    def _emit_rust_function(
        self,
        sym: SymbolRecord,
        rust_name: str,
        type_ctx: TypeMappingContext,
        *,
        indent: str,
        is_method: bool,
        owner_type: str,
        ctx: ModuleGenerationContext,
        owner_fields: list[FieldSpec] | None = None,
    ) -> tuple[list[str], list[UnresolvedItem]]:
        out: list[str] = []
        unresolved: list[UnresolvedItem] = []
        if sym.docstring:
            for dline in sym.docstring.splitlines():
                out.append(f"{indent}/// {dline}")

        mutates_self = self._method_mutates_self(sym) if is_method else False
        sig = self._rust_fn_signature(
            sym, rust_name, type_ctx, is_method=is_method, owner_type=owner_type, mutates_self=mutates_self
        )
        out.append(f"{indent}{sig} {{")

        # Try deterministic AST body translation
        translated_body, body_unres = self._translate_py_body(
            sym, indent + "    ", owner_type, ctx, owner_fields=owner_fields
        )
        out.extend(translated_body)
        unresolved.extend(body_unres)
        out.append(f"{indent}}}")
        return out, unresolved

    def _translate_py_body(
        self,
        sym: SymbolRecord,
        indent: str,
        owner_type: str,
        ctx: ModuleGenerationContext,
        *,
        owner_fields: list[FieldSpec] | None = None,
    ) -> tuple[list[str], list[UnresolvedItem]]:
        unres: list[UnresolvedItem] = []
        if sym.raw_construct_flags:
            reason = f"Contains dynamic Python constructs: {', '.join(sym.raw_construct_flags)}"
            unres.append(UnresolvedItem(
                item_id=f"{sym.symbol_id}::body",
                file_path=sym.file_path,
                symbol_id=sym.symbol_id,
                category="dynamic_construct",
                severity="high",
                source_construct=sym.signature,
                reason=reason,
                suggested_strategy="Manually port dynamic Python semantics to strongly typed Rust",
                rust_location=f"{ctx.rust_path}::{sym.name}",
                line_number=sym.start_line,
            ))
            return [
                f"{indent}/* UNRESOLVED: {reason} */",
                f'{indent}todo!("UNRESOLVED migration from {sym.file_path}:{sym.start_line}")',
            ], unres

        try:
            tree = ast.parse(textwrap.dedent(sym.body_source))
        except Exception:
            unres.append(UnresolvedItem(
                item_id=f"{sym.symbol_id}::parse",
                file_path=sym.file_path,
                symbol_id=sym.symbol_id,
                category="body_parse",
                severity="medium",
                source_construct=sym.signature,
                reason="Could not parse standalone function body snippet",
                suggested_strategy="Inspect original function body and port statements",
                rust_location=f"{ctx.rust_path}::{sym.name}",
                line_number=sym.start_line,
            ))
            return [
                f"{indent}/* UNRESOLVED: Could not parse body of `{sym.qualified_name}` */",
                f'{indent}todo!("UNRESOLVED migration from {sym.file_path}:{sym.start_line}")',
            ], unres

        stmts: list[ast.stmt] = []
        if tree.body and isinstance(tree.body[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
            stmts = tree.body[0].body
        elif tree.body and isinstance(tree.body[0], ast.If):
            stmts = tree.body[0].body
        else:
            stmts = tree.body

        # Skip leading docstring
        if stmts and isinstance(stmts[0], ast.Expr) and isinstance(stmts[0].value, ast.Constant) and isinstance(stmts[0].value.value, str):
            stmts = stmts[1:]

        if not stmts:
            return [f"{indent}// Empty body"], unres

        # Special handling for __init__ assigning self.field = value
        if sym.name == "__init__" and owner_type:
            assigned_map: dict[str, str] = {}
            pre_lines: list[str] = []
            declared_init: set[str] = {p.name for p in sym.parameters}
            for st in stmts:
                if (
                    isinstance(st, (ast.Assign, ast.AnnAssign))
                    and isinstance((st.targets[0] if isinstance(st, ast.Assign) else st.target), ast.Attribute)
                ):
                    tgt = st.targets[0] if isinstance(st, ast.Assign) else st.target
                    if isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name) and tgt.value.id == "self" and st.value is not None:
                        assigned_map[tgt.attr] = self._translate_ast_expr(st.value)
                        continue
                sub_l, _ = self._translate_stmt(st, indent, declared_init)
                pre_lines.extend(sub_l)
            active_fields = [f for f in (owner_fields or []) if not f.is_static]
            if active_fields:
                field_inits = [
                    f"{indent}    {sanitize_rust_ident(f.name)[0]}: {assigned_map.get(f.name, 'Default::default()')},"
                    for f in active_fields
                ]
                return [*pre_lines, f"{indent}{owner_type} {{", *field_inits, f"{indent}}}"], unres
            if assigned_map:
                field_inits = [f"{indent}    {sanitize_rust_ident(k)[0]}: {v}," for k, v in assigned_map.items()]
                return [*pre_lines, f"{indent}{owner_type} {{", *field_inits, f"{indent}}}"], unres

        out: list[str] = []
        declared_vars: set[str] = {p.name for p in sym.parameters}
        failed_stmts = 0
        for st in stmts:
            lines, ok = self._translate_stmt(st, indent, declared_vars)
            out.extend(lines)
            if not ok:
                failed_stmts += 1

        if failed_stmts > 0:
            unres.append(UnresolvedItem(
                item_id=f"{sym.symbol_id}::partial_stmts",
                file_path=sym.file_path,
                symbol_id=sym.symbol_id,
                category="partial_statement_translation",
                severity="medium",
                source_construct=sym.signature,
                reason=f"{failed_stmts} statement(s) in '{sym.qualified_name}' could not be deterministically lowered to Rust",
                suggested_strategy="Review /* UNRESOLVED */ markers inside function body and complete typed Rust logic",
                rust_location=f"{ctx.rust_path}::{sym.name}",
                line_number=sym.start_line,
            ))
        return out, unres

    def _translate_stmt(
        self, stmt: ast.stmt, indent: str, declared_vars: set[str]
    ) -> tuple[list[str], bool]:
        if isinstance(stmt, ast.Return):
            if stmt.value is None:
                return [f"{indent}return;"], True
            return [f"{indent}return {self._translate_ast_expr(stmt.value)};"], True

        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            tgt = stmt.targets[0]
            expr = self._translate_ast_expr(stmt.value)
            if isinstance(tgt, ast.Name):
                name = sanitize_rust_ident(tgt.id)[0]
                if name in declared_vars:
                    return [f"{indent}{name} = {expr};"], True
                declared_vars.add(name)
                return [f"{indent}let mut {name} = {expr};"], True
            if isinstance(tgt, ast.Attribute):
                obj = self._translate_ast_expr(tgt.value)
                attr = sanitize_rust_ident(tgt.attr)[0]
                return [f"{indent}{obj}.{attr} = {expr};"], True
            if isinstance(tgt, ast.Subscript):
                obj = self._translate_ast_expr(tgt.value)
                idx = self._translate_ast_expr(tgt.slice)
                return [f"{indent}{obj}[{idx} as usize] = {expr};"], True
            if isinstance(tgt, ast.Tuple) and all(isinstance(e, ast.Name) for e in tgt.elts):
                names = [sanitize_rust_ident(e.id)[0] for e in tgt.elts if isinstance(e, ast.Name)]
                declared_vars.update(names)
                lhs = ", ".join(f"mut {n}" for n in names)
                return [f"{indent}let ({lhs}) = {expr};"], True

        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            name = sanitize_rust_ident(stmt.target.id)[0]
            ty = self.map_type(ast.unparse(stmt.annotation), TypeMappingContext()).rust_type
            declared_vars.add(name)
            if stmt.value is not None:
                expr = self._translate_ast_expr(stmt.value)
                return [f"{indent}let mut {name}: {ty} = {expr};"], True
            return [f"{indent}let mut {name}: {ty};"], True

        if isinstance(stmt, ast.AugAssign):
            op = self._binop_str(stmt.op)
            expr = self._translate_ast_expr(stmt.value)
            if isinstance(stmt.target, ast.Name):
                name = sanitize_rust_ident(stmt.target.id)[0]
                return [f"{indent}{name} {op}= {expr};"], True
            if isinstance(stmt.target, ast.Attribute):
                obj = self._translate_ast_expr(stmt.target.value)
                attr = sanitize_rust_ident(stmt.target.attr)[0]
                return [f"{indent}{obj}.{attr} {op}= {expr};"], True
            if isinstance(stmt.target, ast.Subscript):
                obj = self._translate_ast_expr(stmt.target.value)
                idx = self._translate_ast_expr(stmt.target.slice)
                return [f"{indent}{obj}[{idx} as usize] {op}= {expr};"], True

        if isinstance(stmt, ast.Assert):
            cond = self._translate_ast_expr(stmt.test)
            if stmt.msg is not None:
                msg = self._translate_ast_expr(stmt.msg)
                return [f'{indent}assert!({cond}, "{{}}", {msg});'], True
            return [f"{indent}assert!({cond});"], True

        if isinstance(stmt, ast.Expr):
            if isinstance(stmt.value, ast.Call) and self._call_name(stmt.value.func) == "print":
                args = ", ".join(self._translate_ast_expr(a) for a in stmt.value.args)
                fmt = " ".join(["{}"] * len(stmt.value.args))
                return [f'{indent}println!("{fmt}", {args});' if args else f'{indent}println!();'], True
            return [f"{indent}{self._translate_ast_expr(stmt.value)};"], True

        if isinstance(stmt, ast.If):
            cond = self._translate_ast_expr(stmt.test)
            lines = [f"{indent}if {cond} {{"]
            ok_all = True
            for sub in stmt.body:
                sub_l, ok = self._translate_stmt(sub, indent + "    ", declared_vars)
                lines.extend(sub_l)
                ok_all = ok_all and ok
            cur_orelse = stmt.orelse
            while len(cur_orelse) == 1 and isinstance(cur_orelse[0], ast.If):
                elif_node = cur_orelse[0]
                e_cond = self._translate_ast_expr(elif_node.test)
                lines.append(f"{indent}}} else if {e_cond} {{")
                for sub in elif_node.body:
                    sub_l, ok = self._translate_stmt(sub, indent + "    ", declared_vars)
                    lines.extend(sub_l)
                    ok_all = ok_all and ok
                cur_orelse = elif_node.orelse
            if cur_orelse:
                lines.append(f"{indent}}} else {{")
                for sub in cur_orelse:
                    sub_l, ok = self._translate_stmt(sub, indent + "    ", declared_vars)
                    lines.extend(sub_l)
                    ok_all = ok_all and ok
            lines.append(f"{indent}}}")
            return lines, ok_all

        if isinstance(stmt, ast.While):
            cond = self._translate_ast_expr(stmt.test)
            lines = [f"{indent}while {cond} {{"]
            ok_all = True
            for sub in stmt.body:
                sub_l, ok = self._translate_stmt(sub, indent + "    ", declared_vars)
                lines.extend(sub_l)
                ok_all = ok_all and ok
            lines.append(f"{indent}}}")
            return lines, ok_all

        if isinstance(stmt, ast.For):
            if isinstance(stmt.target, ast.Name):
                var = sanitize_rust_ident(stmt.target.id)[0]
                declared_vars.add(var)
                iter_expr = self._translate_for_iter(stmt.iter)
                lines = [f"{indent}for {var} in {iter_expr} {{"]
                ok_all = True
                for sub in stmt.body:
                    sub_l, ok = self._translate_stmt(sub, indent + "    ", declared_vars)
                    lines.extend(sub_l)
                    ok_all = ok_all and ok
                lines.append(f"{indent}}}")
                return lines, ok_all
            if (
                isinstance(stmt.target, ast.Tuple)
                and all(isinstance(e, ast.Name) for e in stmt.target.elts)
                and isinstance(stmt.iter, ast.Call)
                and self._call_name(stmt.iter.func) == "enumerate"
                and len(stmt.iter.args) == 1
            ):
                vars_n = [sanitize_rust_ident(e.id)[0] for e in stmt.target.elts if isinstance(e, ast.Name)]
                declared_vars.update(vars_n)
                target_iter = self._translate_ast_expr(stmt.iter.args[0])
                lines = [f"{indent}for ({', '.join(vars_n)}) in ({target_iter}).iter().enumerate() {{"]
                ok_all = True
                for sub in stmt.body:
                    sub_l, ok = self._translate_stmt(sub, indent + "    ", declared_vars)
                    lines.extend(sub_l)
                    ok_all = ok_all and ok
                lines.append(f"{indent}}}")
                return lines, ok_all

        if isinstance(stmt, ast.Pass):
            return [f"{indent}// pass"], True
        if isinstance(stmt, ast.Break):
            return [f"{indent}break;"], True
        if isinstance(stmt, ast.Continue):
            return [f"{indent}continue;"], True

        raw = ast.unparse(stmt).replace("/*", "/ *").replace("*/", "* /")
        return [
            f"{indent}/* UNRESOLVED statement: {raw} */",
            f'{indent}todo!("UNRESOLVED statement at line {stmt.lineno}");',
        ], False

    def _translate_for_iter(self, expr: ast.expr) -> str:
        if isinstance(expr, ast.Call) and self._call_name(expr.func) == "range":
            args = [self._translate_ast_expr(a) for a in expr.args]
            if len(args) == 1:
                return f"0..{args[0]}"
            if len(args) == 2:
                return f"{args[0]}..{args[1]}"
            if len(args) == 3:
                return f"({args[0]}..{args[1]}).step_by({args[2]} as usize)"
        return self._translate_ast_expr(expr)

    def _translate_expr_str(self, expr_str: str) -> str:
        if not expr_str:
            return ""
        try:
            node = ast.parse(expr_str, mode="eval").body
            return self._translate_ast_expr(node)
        except Exception:
            return expr_str

    def _translate_ast_expr(self, expr: ast.expr) -> str:
        if isinstance(expr, ast.Constant):
            if expr.value is True:
                return "true"
            if expr.value is False:
                return "false"
            if expr.value is None:
                return "None"
            if isinstance(expr.value, str):
                escaped = (
                    expr.value.replace("\\", "\\\\")
                    .replace('"', '\\"')
                    .replace("\n", "\\n")
                    .replace("\r", "\\r")
                    .replace("\t", "\\t")
                    .replace("\f", "\\x0c")
                    .replace("\v", "\\x0b")
                )
                return f'"{escaped}".to_string()'
            if isinstance(expr.value, bytes):
                byte_vals = ", ".join(str(b) for b in expr.value)
                return f"vec![{byte_vals}]"
            return repr(expr.value)
        if isinstance(expr, ast.Name):
            if expr.id == "self":
                return "self"
            return sanitize_rust_ident(expr.id)[0]
        if isinstance(expr, ast.BinOp):
            left = self._translate_ast_expr(expr.left)
            right = self._translate_ast_expr(expr.right)
            if isinstance(expr.op, ast.Pow):
                return f"({left}).pow({right} as u32)"
            return f"({left} {self._binop_str(expr.op)} {right})"
        if isinstance(expr, ast.UnaryOp):
            operand = self._translate_ast_expr(expr.operand)
            if isinstance(expr.op, ast.Not):
                return f"!({operand})"
            if isinstance(expr.op, ast.USub):
                return f"-({operand})"
            return operand
        if isinstance(expr, ast.BoolOp):
            op = " && " if isinstance(expr.op, ast.And) else " || "
            return "(" + op.join(self._translate_ast_expr(v) for v in expr.values) + ")"
        if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1:
            op = expr.ops[0]
            left = self._translate_ast_expr(expr.left)
            right = self._translate_ast_expr(expr.comparators[0])
            if isinstance(op, ast.In):
                return f"({right}).contains(&{left})"
            if isinstance(op, ast.NotIn):
                return f"!({right}).contains(&{left})"
            if isinstance(op, ast.Is) and right == "None":
                return f"({left}).is_none()"
            if isinstance(op, ast.IsNot) and right == "None":
                return f"({left}).is_some()"
            op_map = {
                ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<",
                ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
            }
            op_s = op_map.get(type(op), "==")
            return f"({left} {op_s} {right})"
        if isinstance(expr, ast.List):
            elems = ", ".join(self._translate_ast_expr(e) for e in expr.elts)
            return f"vec![{elems}]"
        if isinstance(expr, ast.Tuple):
            elems = ", ".join(self._translate_ast_expr(e) for e in expr.elts)
            return f"({elems})"
        if isinstance(expr, ast.JoinedStr):
            fmt_parts: list[str] = []
            fmt_args: list[str] = []
            for val in expr.values:
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    fmt_parts.append(
                        val.value.replace("{", "{{").replace("}", "}}").replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
                    )
                elif isinstance(val, ast.FormattedValue):
                    fmt_parts.append("{}")
                    fmt_args.append(self._translate_ast_expr(val.value))
            fmt_s = "".join(fmt_parts)
            if fmt_args:
                return f'format!("{fmt_s}", {", ".join(fmt_args)})'
            return f'"{fmt_s}".to_string()'
        if isinstance(expr, ast.IfExp):
            cond = self._translate_ast_expr(expr.test)
            t_br = self._translate_ast_expr(expr.body)
            f_br = self._translate_ast_expr(expr.orelse)
            return f"if {cond} {{ {t_br} }} else {{ {f_br} }}"
        if isinstance(expr, ast.ListComp) and len(expr.generators) == 1 and isinstance(expr.generators[0].target, ast.Name):
            gen = expr.generators[0]
            var = sanitize_rust_ident(gen.target.id)[0]
            src_it = self._translate_for_iter(gen.iter)
            chain = f"({src_it}).into_iter()"
            for cond in gen.ifs:
                chain += f".filter(|&{var}| {self._translate_ast_expr(cond)})"
            chain += f".map(|{var}| {self._translate_ast_expr(expr.elt)}).collect::<Vec<_>>()"
            return chain
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Attribute) and expr.func.attr == "append" and len(expr.args) == 1:
                recv = self._translate_ast_expr(expr.func.value)
                arg = self._translate_ast_expr(expr.args[0])
                return f"{recv}.push({arg})"
            fn = self._translate_ast_expr(expr.func)
            args = ", ".join(self._translate_ast_expr(a) for a in expr.args)
            if fn == "len" and len(expr.args) == 1:
                return f"({args}).len() as i64"
            if fn == "abs" and len(expr.args) == 1:
                return f"({args}).abs()"
            if fn == "str" and len(expr.args) == 1:
                return f'format!("{{}}", {args})'
            if fn == "sum" and len(expr.args) == 1:
                return f"({args}).iter().sum::<i64>()"
            return f"{fn}({args})"
        if isinstance(expr, ast.Attribute):
            return f"{self._translate_ast_expr(expr.value)}.{expr.attr}"
        if isinstance(expr, ast.Subscript):
            return f"{self._translate_ast_expr(expr.value)}[{self._translate_ast_expr(expr.slice)} as usize]"
        return ast.unparse(expr)

    def _binop_str(self, op: ast.operator) -> str:
        mapping = {
            ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/",
            ast.FloorDiv: "/", ast.Mod: "%", ast.BitAnd: "&", ast.BitOr: "|",
            ast.BitXor: "^", ast.LShift: "<<", ast.RShift: ">>",
        }
        return mapping.get(type(op), "+")
