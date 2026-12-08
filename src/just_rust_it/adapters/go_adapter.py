"""Go language adapter using token-stream AST parsing."""

from __future__ import annotations

import re
from pathlib import Path

from just_rust_it.adapters.base import (
    BaseLanguageAdapter,
    ModuleGenerationContext,
    TypeMappingContext,
    sanitize_rust_ident,
)
from just_rust_it.adapters.lexer import (
    Token,
    extract_calls_from_tokens,
    find_matching_delim,
    iter_lines_slice,
    join_tokens,
    tokenize,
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

GO_KEYWORDS: frozenset[str] = frozenset({
    "break", "case", "chan", "const", "continue", "default", "defer", "else",
    "fallthrough", "for", "func", "go", "goto", "if", "import", "interface",
    "map", "package", "range", "return", "select", "struct", "switch", "type", "var",
})

GO_STDLIB_PREFIXES: tuple[str, ...] = (
    "fmt", "os", "io", "net", "http", "strings", "strconv", "bytes", "bufio",
    "sync", "time", "context", "errors", "encoding", "math", "sort", "path",
    "filepath", "log", "testing", "flag", "regexp", "crypto", "database",
)

GO_CRATE_MAP: dict[str, tuple[str, str, str, str]] = {
    "github.com/gin-gonic/gin": ("axum", "0.7", "mapped", "Gin HTTP -> axum"),
    "github.com/gorilla/mux": ("axum", "0.7", "mapped", "Gorilla Mux -> axum"),
    "github.com/spf13/cobra": ("clap", "4.5", "mapped", "Cobra CLI -> clap"),
    "go.uber.org/zap": ("tracing", "0.1", "mapped", "Zap logging -> tracing"),
    "github.com/stretchr/testify": ("std::test", "", "stdlib_equivalent", "Use Rust #[test] + assert_eq!"),
}


class GoAdapter(BaseLanguageAdapter):
    """Language adapter for Go source files."""

    language_id = "go"
    display_name = "Go"
    file_extensions = (".go",)
    header_extensions = ()
    config_filenames = ("go.mod", "go.sum")

    def parse_file(self, file_record: SourceFileRecord, content: str) -> ParsedFileAST:
        rel_path = file_record.rel_path
        tokens = tokenize(content, enable_backtick_strings=True)
        n = len(tokens)
        package_name = "main"
        imports: list[ImportRecord] = []
        i = 0

        if n >= 2 and tokens[0].value == "package" and tokens[1].kind == "IDENT":
            package_name = tokens[1].value
            i = 2

        module_name = Path(rel_path).with_suffix("").as_posix().replace("/", "::")
        parsed = ParsedFileAST(
            file_record=file_record,
            module_name=module_name,
            package_name=package_name,
            parser_backend="native-go-ast",
        )

        while i < n:
            tok = tokens[i]
            if tok.kind == "IDENT" and tok.value == "import":
                if i + 1 < n and tokens[i + 1].value == "(":
                    cp = find_matching_delim(tokens, i + 1, "(", ")")
                    if cp != -1:
                        for k in range(i + 2, cp):
                            if tokens[k].kind == "STRING":
                                pkg = tokens[k].value.strip('"`')
                                imports.append(self._make_import(rel_path, pkg, tokens[k].line))
                        i = cp + 1
                        continue
                elif i + 1 < n and tokens[i + 1].kind == "STRING":
                    pkg = tokens[i + 1].value.strip('"`')
                    imports.append(self._make_import(rel_path, pkg, tok.line))
                    i += 2
                    continue

            # type Name struct/interface { ... }
            if tok.kind == "IDENT" and tok.value == "type" and i + 2 < n and tokens[i + 1].kind == "IDENT":
                tname = tokens[i + 1].value
                t_kind_tok = tokens[i + 2]
                if t_kind_tok.value in ("struct", "interface") and i + 3 < n and tokens[i + 3].value == "{":
                    cb = find_matching_delim(tokens, i + 3, "{", "}")
                    if cb != -1:
                        self._extract_go_type(
                            t_kind_tok.value, tname, tokens[i + 4 : cb],
                            tok.line, tokens[cb].line, rel_path, content, parsed,
                        )
                        i = cb + 1
                        continue

            # const / var declarations
            if tok.kind == "IDENT" and tok.value in ("const", "var"):
                kind = "constant" if tok.value == "const" else "global_var"
                if i + 1 < n and tokens[i + 1].value == "(":
                    cp = find_matching_delim(tokens, i + 1, "(", ")")
                    if cp != -1:
                        self._extract_go_var_block(tokens[i + 2 : cp], kind, rel_path, parsed)
                        i = cp + 1
                        continue
                else:
                    line_end = i + 1
                    while line_end < n and tokens[line_end].line == tok.line:
                        line_end += 1
                    self._extract_go_var_line(tokens[i + 1 : line_end], kind, rel_path, parsed)
                    i = line_end
                    continue

            # func [(recv)] Name(params) [ret] { ... }
            if tok.kind == "IDENT" and tok.value == "func":
                j = i + 1
                receiver_type = ""
                if j < n and tokens[j].value == "(":
                    cp_r = find_matching_delim(tokens, j, "(", ")")
                    if cp_r != -1:
                        r_toks = tokens[j + 1 : cp_r]
                        if r_toks:
                            receiver_type = r_toks[-1].value.lstrip("*")
                        j = cp_r + 1
                if j < n and tokens[j].kind == "IDENT":
                    fname = tokens[j].value
                    j += 1
                    if j < n and tokens[j].value == "(":
                        cp_p = find_matching_delim(tokens, j, "(", ")")
                        if cp_p != -1:
                            brace_idx = cp_p + 1
                            while brace_idx < n and tokens[brace_idx].value != "{":
                                brace_idx += 1
                            if brace_idx < n and tokens[brace_idx].value == "{":
                                cb = find_matching_delim(tokens, brace_idx, "{", "}")
                                if cb != -1:
                                    ret_str = join_tokens(tokens[cp_p + 1 : brace_idx]).strip()
                                    self._extract_go_func(
                                        fname, receiver_type, tokens[j + 1 : cp_p], ret_str,
                                        tokens[brace_idx + 1 : cb], tok.line, tokens[cb].line,
                                        package_name, rel_path, content, parsed,
                                    )
                                    i = cb + 1
                                    continue

            i += 1

        parsed.imports = imports
        return parsed

    def _make_import(self, rel_path: str, pkg: str, line: int) -> ImportRecord:
        top = pkg.split("/")[0]
        is_std = (top in GO_STDLIB_PREFIXES) and ("." not in top)
        return ImportRecord(
            source_file=rel_path,
            raw_import=f'import "{pkg}"',
            external_package=pkg,
            is_stdlib=is_std,
            line_number=line,
        )

    def _extract_go_type(
        self,
        kind: str,
        name: str,
        body_tokens: list[Token],
        start_line: int,
        end_line: int,
        rel_path: str,
        content: str,
        parsed: ParsedFileAST,
    ) -> None:
        fields: list[FieldSpec] = []
        vis = "public" if name[0].isupper() else "private"
        # Group tokens by line and split on semicolons within a line
        statements: list[list[Token]] = []
        cur_stmt: list[Token] = []
        cur_line: int | None = None
        for t in body_tokens:
            if t.value == ";":
                if cur_stmt:
                    statements.append(cur_stmt)
                    cur_stmt = []
                continue
            if cur_line is not None and t.line != cur_line and cur_stmt:
                statements.append(cur_stmt)
                cur_stmt = []
            cur_line = t.line
            cur_stmt.append(t)
        if cur_stmt:
            statements.append(cur_stmt)

        for ltoks in statements:
            if kind == "struct" and len(ltoks) >= 2:
                fname = ltoks[0].value
                ftype = join_tokens(ltoks[1:])
                fields.append(FieldSpec(
                    name=fname,
                    type_annotation=ftype,
                    visibility="public" if fname[0].isupper() else "private",
                ))
            elif kind == "interface" and ltoks and ltoks[0].kind == "IDENT":
                mname = ltoks[0].value
                ln = ltoks[0].line
                parsed.symbols.append(SymbolRecord(
                    symbol_id=f"{rel_path}::{name}.{mname}#method",
                    name=mname,
                    qualified_name=f"{name}.{mname}",
                    kind="method",
                    language="go",
                    file_path=rel_path,
                    start_line=ln,
                    end_line=ln,
                    visibility="public",
                    signature=join_tokens(ltoks),
                    parent_symbol=f"{rel_path}::{name}#interface",
                ))

        parsed.symbols.append(SymbolRecord(
            symbol_id=f"{rel_path}::{name}#{kind}",
            name=name,
            qualified_name=name,
            kind=kind,
            language="go",
            file_path=rel_path,
            start_line=start_line,
            end_line=end_line,
            visibility=vis,
            signature=f"type {name} {kind}",
            fields=fields,
            body_source=iter_lines_slice(content, start_line, end_line),
        ))

    def _extract_go_var_block(
        self, tokens: list[Token], kind: str, rel_path: str, parsed: ParsedFileAST
    ) -> None:
        by_line: dict[int, list[Token]] = {}
        for t in tokens:
            by_line.setdefault(t.line, []).append(t)
        for ln in sorted(by_line.keys()):
            self._extract_go_var_line(by_line[ln], kind, rel_path, parsed)

    def _extract_go_var_line(
        self, ltoks: list[Token], kind: str, rel_path: str, parsed: ParsedFileAST
    ) -> None:
        if not ltoks or ltoks[0].kind != "IDENT":
            return
        name = ltoks[0].value
        eq_idx = next((idx for idx, t in enumerate(ltoks) if t.value == "="), len(ltoks))
        ty = join_tokens(ltoks[1:eq_idx])
        val = join_tokens(ltoks[eq_idx + 1 :]) if eq_idx < len(ltoks) else ""
        vis = "public" if name[0].isupper() else "private"
        parsed.symbols.append(SymbolRecord(
            symbol_id=f"{rel_path}::{name}#{kind}",
            name=name,
            qualified_name=name,
            kind=kind,
            language="go",
            file_path=rel_path,
            start_line=ltoks[0].line,
            end_line=ltoks[-1].line,
            visibility=vis,
            signature=join_tokens(ltoks),
            return_type=ty,
            body_source=val,
        ))

    def _extract_go_func(
        self,
        name: str,
        receiver_type: str,
        param_tokens: list[Token],
        ret_str: str,
        body_tokens: list[Token],
        start_line: int,
        end_line: int,
        package_name: str,
        rel_path: str,
        content: str,
        parsed: ParsedFileAST,
    ) -> None:
        kind = "method" if receiver_type else "function"
        qname = f"{receiver_type}.{name}" if receiver_type else name
        vis = "public" if name[0].isupper() or name == "main" else "private"
        params = self._parse_go_params(param_tokens)
        calls = extract_calls_from_tokens(body_tokens, GO_KEYWORDS)
        flags: list[str] = []
        if any(t.value == "go" for t in body_tokens):
            flags.append("go_goroutine")
        if any(t.value in ("chan", "<-", "select") for t in body_tokens):
            flags.append("go_channel")
        if any(t.value == "defer" for t in body_tokens):
            flags.append("go_defer")

        sym = SymbolRecord(
            symbol_id=f"{rel_path}::{qname}#{kind}",
            name=name,
            qualified_name=qname,
            kind=kind,
            language="go",
            file_path=rel_path,
            start_line=start_line,
            end_line=end_line,
            visibility=vis,
            signature=f"func {name}({join_tokens(param_tokens)}) {ret_str}".strip(),
            parameters=params,
            return_type=ret_str,
            body_source=iter_lines_slice(content, start_line, end_line),
            calls=calls,
            is_entry_point=(name == "main" and package_name == "main" and not receiver_type),
            parent_symbol=f"{rel_path}::{receiver_type}#struct" if receiver_type else "",
            raw_construct_flags=sorted(set(flags)),
        )
        if sym.is_entry_point:
            parsed.entry_points.append(sym.symbol_id)
        parsed.symbols.append(sym)

    def _parse_go_params(self, param_tokens: list[Token]) -> list[ParameterSpec]:
        raw = join_tokens(param_tokens).strip()
        if not raw:
            return []
        params: list[ParameterSpec] = []
        for idx, part in enumerate(raw.split(",")):
            toks = part.strip().split()
            if len(toks) >= 2:
                params.append(ParameterSpec(name=toks[0], type_annotation=" ".join(toks[1:])))
            elif toks:
                params.append(ParameterSpec(name=f"arg_{idx}", type_annotation=toks[0]))
        return params

    def resolve_imports(
        self, parsed: ParsedFileAST, all_files: dict[str, SourceFileRecord]
    ) -> list[ImportRecord]:
        resolved: list[ImportRecord] = []
        for imp in parsed.imports:
            if imp.is_stdlib:
                resolved.append(imp)
                continue
            pkg_tail = imp.external_package.rstrip("/").split("/")[-1]
            found = ""
            for fpath in sorted(all_files.keys()):
                if fpath.endswith(".go") and (
                    fpath.startswith(f"{pkg_tail}/") or f"/{pkg_tail}/" in fpath
                ):
                    found = fpath
                    break
            resolved.append(ImportRecord(
                source_file=imp.source_file,
                raw_import=imp.raw_import,
                target_file=found,
                external_package="" if found else imp.external_package,
                is_stdlib=imp.is_stdlib,
                line_number=imp.line_number,
            ))
        return resolved

    def map_type(self, source_type: str, context: TypeMappingContext) -> MappedType:
        t = source_type.strip()
        if not t:
            return MappedType(rust_type="()")
        # Go multi-return (T, error) -> Result<T, String>
        if t.startswith("(") and t.endswith(")"):
            inner = [p.strip() for p in t[1:-1].split(",")]
            if len(inner) == 2 and inner[1] == "error":
                ok_t = self.map_type(inner[0], context).rust_type
                return MappedType(rust_type=f"Result<{ok_t}, String>")
            mapped = [self.map_type(p, context).rust_type for p in inner]
            return MappedType(rust_type=f"({', '.join(mapped)})")
        if t == "error":
            return MappedType(rust_type="Result<(), String>")
        if t.startswith("[]"):
            inner = self.map_type(t[2:], context).rust_type
            return MappedType(rust_type=f"Vec<{inner}>")
        if t.startswith("*"):
            inner = self.map_type(t[1:], context).rust_type
            return MappedType(rust_type=f"&mut {inner}", is_exact=False)
        if t.startswith("map["):
            end_k = t.find("]")
            if end_k != -1:
                k = self.map_type(t[4:end_k], context).rust_type
                v = self.map_type(t[end_k + 1 :], context).rust_type
                return MappedType(rust_type=f"std::collections::HashMap<{k}, {v}>")
        primitives = {
            "int": "i64", "int8": "i8", "int16": "i16", "int32": "i32", "int64": "i64",
            "uint": "u64", "uint8": "u8", "byte": "u8", "uint16": "u16", "uint32": "u32", "uint64": "u64",
            "float32": "f32", "float64": "f64", "bool": "bool", "string": "String", "rune": "char",
        }
        if t in primitives:
            return MappedType(rust_type=primitives[t])
        ident, _, _ = sanitize_rust_ident(t)
        return MappedType(rust_type=ident, is_exact=(t in context.known_types))

    def map_dependency(self, dep_name: str) -> DependencyMapping | None:
        top = dep_name.split("/")[0]
        if top in GO_STDLIB_PREFIXES and "." not in top:
            return DependencyMapping(
                source_ecosystem="go", source_package=dep_name,
                rust_crate="std", status="stdlib_equivalent",
                notes=f"Go stdlib '{dep_name}'",
            )
        if dep_name in GO_CRATE_MAP:
            crate, ver, status, notes = GO_CRATE_MAP[dep_name]
            return DependencyMapping(
                source_ecosystem="go", source_package=dep_name,
                rust_crate=crate, version_hint=ver, status=status, notes=notes,
            )
        return DependencyMapping(
            source_ecosystem="go", source_package=dep_name,
            rust_crate="", status="manual_port_required",
            notes=f"Find Rust equivalent for Go module '{dep_name}'",
        )

    def assess_migration_risks(self, parsed: ParsedFileAST) -> list[UnresolvedItem]:
        items: list[UnresolvedItem] = []
        idx = 1
        for sym in parsed.symbols:
            for flag in sym.raw_construct_flags:
                items.append(UnresolvedItem(
                    item_id=f"{parsed.file_record.rel_path}::go_risk_{idx}",
                    file_path=parsed.file_record.rel_path,
                    symbol_id=sym.symbol_id,
                    category=flag,
                    severity="medium",
                    source_construct=sym.signature,
                    reason=f"Go concurrency/control feature '{flag}' requires Rust async/Drop/mpsc adaptation",
                    suggested_strategy="Use tokio::spawn / std::sync::mpsc / RAII Drop guard",
                    line_number=sym.start_line,
                ))
                idx += 1
        return items

    def generate_rust_module(
        self, parsed: ParsedFileAST, ctx: ModuleGenerationContext
    ) -> GeneratedRustModule:
        lines: list[str] = [f"//! Migrated from `{parsed.file_record.rel_path}` (Go)", ""]
        mappings: list[SymbolMapping] = []
        unresolved: list[UnresolvedItem] = []
        is_partial = False
        type_ctx = TypeMappingContext(
            known_types={s.name: sanitize_rust_ident(s.name)[0] for s in parsed.symbols if s.kind in ("struct", "interface")}
        )
        methods_by_struct: dict[str, list[SymbolRecord]] = {}
        for sym in parsed.symbols:
            if sym.kind == "method" and sym.parent_symbol:
                methods_by_struct.setdefault(sym.parent_symbol, []).append(sym)

        for imp in parsed.imports:
            if imp.target_file and imp.target_file in ctx.internal_module_map:
                lines.append(f"use crate::{ctx.internal_module_map[imp.target_file]}::*;")
        if any(i.target_file for i in parsed.imports):
            lines.append("")

        for sym in parsed.symbols:
            if sym.kind == "method":
                continue
            r_name, preserved, reason = sanitize_rust_ident(sym.name, preserve=ctx.preserve_names)
            vis = "pub " if sym.visibility == "public" else ""
            if sym.kind == "constant":
                val = sym.body_source or "0"
                rty = self.map_type(sym.return_type, type_ctx).rust_type if sym.return_type else ("&str" if val.startswith('"') else "i64")
                lines.append(f"{vis}const {r_name}: {rty} = {val};")
            elif sym.kind == "interface":
                lines.append(f"{vis}trait {r_name} {{")
                for m in methods_by_struct.get(f"{parsed.file_record.rel_path}::{sym.name}#interface", []):
                    mn = sanitize_rust_ident(m.name)[0]
                    lines.append(f"    fn {mn}(&self);")
                lines.append("}")
            elif sym.kind == "struct":
                lines.append("#[derive(Debug, Clone)]")
                lines.append(f"{vis}struct {r_name} {{")
                for fld in sym.fields:
                    fn_i = sanitize_rust_ident(fld.name)[0]
                    ft = self.map_type(fld.type_annotation, type_ctx).rust_type
                    fvis = "pub " if fld.visibility == "public" else ""
                    lines.append(f"    {fvis}{fn_i}: {ft},")
                lines.append("}")
                s_methods = methods_by_struct.get(sym.symbol_id, [])
                if s_methods:
                    lines.append("")
                    lines.append(f"impl {r_name} {{")
                    for m in s_methods:
                        mn = sanitize_rust_ident(m.name)[0]
                        ps = ["&mut self"] + [
                            f"{sanitize_rust_ident(p.name)[0]}: {self.map_type(p.type_annotation, type_ctx).rust_type}"
                            for p in m.parameters
                        ]
                        rt = self.map_type(m.return_type, type_ctx).rust_type
                        rp = "" if rt == "()" else f" -> {rt}"
                        lines.append(f"    pub fn {mn}({', '.join(ps)}){rp} {{")
                        lines.append(f"        /* UNRESOLVED Go method `{m.qualified_name}` */")
                        lines.append(f'        todo!("UNRESOLVED Go method {m.qualified_name}")')
                        lines.append("    }")
                        is_partial = True
                        unresolved.append(UnresolvedItem(
                            item_id=f"{m.symbol_id}::go_method",
                            file_path=parsed.file_record.rel_path,
                            symbol_id=m.symbol_id,
                            category="go_method_body",
                            severity="medium",
                            source_construct=m.signature,
                            reason="Go method body requires Result/goroutine/ownership porting",
                            suggested_strategy="Port body preserving (T, error) -> Result<T, String> semantics",
                            rust_location=f"{ctx.rust_path}::{r_name}::{mn}",
                            line_number=m.start_line,
                        ))
                        mappings.append(SymbolMapping(
                            source_symbol_id=m.symbol_id, source_name=m.name,
                            source_qualified_name=m.qualified_name, source_file=parsed.file_record.rel_path,
                            source_kind="method", rust_name=mn,
                            rust_qualified_name=f"{ctx.module_path}::{r_name}::{mn}",
                            rust_file=ctx.rust_path, rust_kind="method",
                            preserved_name=(mn == m.name), strategy="unresolved",
                        ))
                    lines.append("}")
            elif sym.kind == "function":
                ps = [
                    f"{sanitize_rust_ident(p.name)[0]}: {self.map_type(p.type_annotation, type_ctx).rust_type}"
                    for p in sym.parameters
                ]
                rt = self.map_type(sym.return_type, type_ctx).rust_type
                rp = "" if (rt == "()" or sym.name == "main") else f" -> {rt}"
                lines.append(f"{vis}fn {r_name}({', '.join(ps)}){rp} {{")
                # Simple single-return body translation
                start_b = sym.body_source.find("{")
                end_b = sym.body_source.rfind("}")
                inner = sym.body_source[start_b + 1 : end_b].strip() if start_b != -1 and end_b > start_b else ""
                m_ret = re.fullmatch(r"return\s+([^;\n]+)", inner)
                if m_ret and not sym.raw_construct_flags:
                    lines.append(f"    return {m_ret.group(1).strip()};")
                else:
                    lines.append(f"    /* UNRESOLVED Go function `{sym.name}` */")
                    lines.append(f'    todo!("UNRESOLVED Go function {sym.name} at {sym.file_path}:{sym.start_line}")')
                    is_partial = True
                    unresolved.append(UnresolvedItem(
                        item_id=f"{sym.symbol_id}::go_fn",
                        file_path=parsed.file_record.rel_path,
                        symbol_id=sym.symbol_id,
                        category="go_function_body",
                        severity="medium",
                        source_construct=sym.signature,
                        reason="Go function body requires idiomatic Rust porting",
                        suggested_strategy="Translate Go statements, error returns, and defer/goroutines to Rust",
                        rust_location=f"{ctx.rust_path}::{r_name}",
                        line_number=sym.start_line,
                    ))
                lines.append("}")

            mappings.append(SymbolMapping(
                source_symbol_id=sym.symbol_id, source_name=sym.name,
                source_qualified_name=sym.qualified_name, source_file=parsed.file_record.rel_path,
                source_kind=sym.kind, rust_name=r_name,
                rust_qualified_name=f"{ctx.module_path}::{r_name}",
                rust_file=ctx.rust_path,
                rust_kind="trait" if sym.kind == "interface" else ("const" if sym.kind == "constant" else ("struct" if sym.kind == "struct" else "fn")),
                preserved_name=preserved, rename_reason=reason,
            ))
            lines.append("")

        return GeneratedRustModule(
            source_path=parsed.file_record.rel_path,
            rust_path=ctx.rust_path,
            module_path=ctx.module_path,
            rust_code="\n".join(lines).rstrip() + "\n",
            symbol_mappings=mappings,
            unresolved_items=unresolved,
            is_partial=is_partial,
        )
