"""C language adapter using token-stream AST parsing (plus optional tree-sitter-c)."""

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

C_KEYWORDS: frozenset[str] = frozenset({
    "if", "else", "for", "while", "do", "switch", "case", "default",
    "return", "break", "continue", "goto", "sizeof", "typedef", "struct",
    "union", "enum", "static", "extern", "const", "volatile", "inline",
    "register", "auto", "signed", "unsigned", "void",
})

C_STDLIB_HEADERS: frozenset[str] = frozenset({
    "stdio.h", "stdlib.h", "string.h", "stdint.h", "stdbool.h", "stddef.h",
    "math.h", "time.h", "ctype.h", "errno.h", "assert.h", "limits.h",
    "float.h", "signal.h", "stdarg.h", "inttypes.h", "unistd.h", "fcntl.h",
    "pthread.h", "sys/types.h", "sys/stat.h", "arpa/inet.h", "netinet/in.h",
})

C_CRATE_MAP: dict[str, tuple[str, str, str, str]] = {
    "curl": ("reqwest", "0.12", "mapped", "HTTP client replacement for libcurl"),
    "zlib": ("flate2", "1.0", "mapped", "Compression crate replacing zlib"),
    "openssl": ("rustls", "0.23", "mapped", "Pure-Rust TLS replacing OpenSSL"),
    "sqlite3": ("rusqlite", "0.32", "mapped", "SQLite bindings"),
    "pthread": ("std::thread", "", "stdlib_equivalent", "Use std::thread and std::sync"),
    "jansson": ("serde_json", "1.0", "mapped", "JSON serialization"),
    "cjson": ("serde_json", "1.0", "mapped", "JSON serialization"),
    "pcre": ("regex", "1.11", "mapped", "Regular expressions"),
}


class CAdapter(BaseLanguageAdapter):
    """Language adapter for C source and header files."""

    language_id = "c"
    display_name = "C"
    file_extensions = (".c",)
    header_extensions = (".h",)
    config_filenames = ("CMakeLists.txt", "Makefile", "meson.build")

    def detect_confidence(self, file_path: Path, content: str) -> float:
        ext = file_path.suffix.lower()
        if ext == ".c":
            return 0.95
        if ext == ".h":
            # Disambiguate C vs C++ header
            cpp_markers = ("namespace ", "class ", "template<", "template <", "std::", "public:", "private:")
            if any(m in content for m in cpp_markers):
                return 0.35
            return 0.85
        return 0.0

    def parse_file(self, file_record: SourceFileRecord, content: str) -> ParsedFileAST:
        rel_path = file_record.rel_path
        module_name = Path(rel_path).with_suffix("").as_posix().replace("/", "::")
        tokens = tokenize(content, enable_preproc=True)

        parsed = ParsedFileAST(
            file_record=file_record,
            module_name=module_name,
            parser_backend="native-c-ast",
        )

        globals_set: set[str] = set()
        n = len(tokens)
        i = 0
        while i < n:
            tok = tokens[i]

            # Preprocessor directives: #include, #define
            if tok.kind == "PREPROC":
                self._parse_preproc(tok, rel_path, parsed)
                i += 1
                continue

            # typedef struct/enum/union ... Alias;
            if tok.kind == "IDENT" and tok.value == "typedef":
                end_i = self._consume_typedef(tokens, i, rel_path, content, parsed)
                i = end_i + 1
                continue

            # struct / union / enum Definition { ... }
            if tok.kind == "IDENT" and tok.value in ("struct", "union", "enum"):
                if i + 1 < n and tokens[i + 1].kind == "IDENT":
                    # Look ahead for '{' before ';' or '('
                    j = i + 2
                    if j < n and tokens[j].value == "{":
                        close_b = find_matching_delim(tokens, j, "{", "}")
                        if close_b != -1:
                            self._extract_aggregate(
                                tok.value, tokens[i + 1].value, tokens[j + 1 : close_b],
                                tok.line, tokens[close_b].line, rel_path, content, parsed,
                            )
                            # Skip to ';' after '}'
                            k = close_b + 1
                            while k < n and tokens[k].value != ";":
                                k += 1
                            i = k + 1
                            continue

            # Top-level declaration or function definition ending at ';' or '{ ... }'
            decl_start = i
            paren_idx = -1
            brace_idx = -1
            semi_idx = -1
            j = i
            while j < n:
                v = tokens[j].value
                if tokens[j].kind == "PREPROC":
                    break
                if v == "(" and paren_idx == -1:
                    paren_idx = j
                    close_p = find_matching_delim(tokens, j, "(", ")")
                    if close_p != -1:
                        j = close_p + 1
                        continue
                if v == "{":
                    brace_idx = j
                    break
                if v == ";":
                    semi_idx = j
                    break
                j += 1

            if brace_idx != -1 and paren_idx != -1 and paren_idx < brace_idx:
                close_p = find_matching_delim(tokens, paren_idx, "(", ")")
                close_b = find_matching_delim(tokens, brace_idx, "{", "}")
                if close_p != -1 and close_b != -1:
                    sym = self._extract_c_function(
                        tokens[decl_start:paren_idx],
                        tokens[paren_idx + 1 : close_p],
                        tokens[brace_idx + 1 : close_b],
                        tokens[decl_start].line,
                        tokens[close_b].line,
                        rel_path,
                        content,
                        globals_set,
                        is_definition=True,
                    )
                    if sym:
                        if sym.name == "main":
                            sym.is_entry_point = True
                            parsed.entry_points.append(sym.symbol_id)
                        parsed.symbols.append(sym)
                    i = close_b + 1
                    continue

            if semi_idx != -1:
                if paren_idx != -1 and paren_idx < semi_idx:
                    close_p = find_matching_delim(tokens, paren_idx, "(", ")")
                    if close_p != -1 and close_p < semi_idx:
                        # Function prototype (only add if header or not duplicated later)
                        sym = self._extract_c_function(
                            tokens[decl_start:paren_idx],
                            tokens[paren_idx + 1 : close_p],
                            [],
                            tokens[decl_start].line,
                            tokens[semi_idx].line,
                            rel_path,
                            content,
                            globals_set,
                            is_definition=False,
                        )
                        if sym and file_record.role == "header":
                            parsed.symbols.append(sym)
                else:
                    self._extract_c_global(
                        tokens[decl_start:semi_idx],
                        tokens[decl_start].line,
                        tokens[semi_idx].line,
                        rel_path,
                        parsed,
                        globals_set,
                    )
                i = semi_idx + 1
                continue

            i += 1

        return parsed

    def _parse_preproc(self, tok: Token, rel_path: str, parsed: ParsedFileAST) -> None:
        raw = tok.value.strip()
        inc_m = re.match(r'^#\s*include\s*([<"])([^>"]+)[>"]', raw)
        if inc_m:
            quote, target = inc_m.group(1), inc_m.group(2)
            is_sys = (quote == "<") or (target in C_STDLIB_HEADERS)
            parsed.imports.append(ImportRecord(
                source_file=rel_path,
                raw_import=raw,
                external_package=target,
                is_stdlib=(target in C_STDLIB_HEADERS),
                is_relative=(quote == '"'),
                line_number=tok.line,
            ))
            return

        def_m = re.match(r'^#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)(\([^)]*\))?(?:\s+(.*))?$', raw, re.DOTALL)
        if def_m:
            name, macro_args, body = def_m.group(1), def_m.group(2), (def_m.group(3) or "").strip()
            if not macro_args and not body:
                # Header include guard or bare preprocessor flag (e.g. #define VEC2_H)
                return
            kind = "macro" if macro_args else "constant"
            flags = ["c_function_macro"] if macro_args else []
            parsed.symbols.append(SymbolRecord(
                symbol_id=f"{rel_path}::{name}#{kind}",
                name=name,
                qualified_name=name,
                kind=kind,
                language="c",
                file_path=rel_path,
                start_line=tok.line,
                end_line=tok.line,
                visibility="public",
                signature=raw,
                body_source=body,
                raw_construct_flags=flags,
            ))

    def _consume_typedef(
        self, tokens: list[Token], start: int, rel_path: str, content: str, parsed: ParsedFileAST
    ) -> int:
        n = len(tokens)
        i = start + 1
        if i < n and tokens[i].value in ("struct", "union", "enum"):
            agg_kind = tokens[i].value
            j = i + 1
            tag_name = ""
            if j < n and tokens[j].kind == "IDENT":
                tag_name = tokens[j].value
                j += 1
            if j < n and tokens[j].value == "{":
                close_b = find_matching_delim(tokens, j, "{", "}")
                if close_b != -1:
                    k = close_b + 1
                    alias_name = tag_name
                    while k < n and tokens[k].value != ";":
                        if tokens[k].kind == "IDENT":
                            alias_name = tokens[k].value
                        k += 1
                    if alias_name:
                        self._extract_aggregate(
                            agg_kind, alias_name, tokens[j + 1 : close_b],
                            tokens[start].line, tokens[min(k, n - 1)].line,
                            rel_path, content, parsed,
                        )
                    return min(k, n - 1)
        # Simple typedef A B;
        j = i
        while j < n and tokens[j].value != ";":
            j += 1
        seg = tokens[i:j]
        if len(seg) >= 2 and seg[-1].kind == "IDENT":
            alias = seg[-1].value
            target = join_tokens(seg[:-1])
            parsed.symbols.append(SymbolRecord(
                symbol_id=f"{rel_path}::{alias}#typedef",
                name=alias,
                qualified_name=alias,
                kind="typedef",
                language="c",
                file_path=rel_path,
                start_line=tokens[start].line,
                end_line=tokens[min(j, n - 1)].line,
                visibility="public",
                signature=f"typedef {target} {alias}",
                return_type=target,
            ))
        return min(j, n - 1)

    def _extract_aggregate(
        self,
        agg_kind: str,
        name: str,
        body_tokens: list[Token],
        start_line: int,
        end_line: int,
        rel_path: str,
        content: str,
        parsed: ParsedFileAST,
    ) -> None:
        fields: list[FieldSpec] = []
        flags = ["c_union"] if agg_kind == "union" else []
        if agg_kind == "enum":
            # Comma separated variants
            cur: list[Token] = []
            for t in body_tokens:
                if t.value == ",":
                    if cur:
                        fname = cur[0].value
                        val = join_tokens(cur[2:]) if len(cur) >= 3 and cur[1].value == "=" else ""
                        fields.append(FieldSpec(name=fname, default_value=val))
                        cur = []
                else:
                    cur.append(t)
            if cur:
                fname = cur[0].value
                val = join_tokens(cur[2:]) if len(cur) >= 3 and cur[1].value == "=" else ""
                fields.append(FieldSpec(name=fname, default_value=val))
        else:
            cur = []
            for t in body_tokens:
                if t.value == ";":
                    if len(cur) >= 2:
                        fname = cur[-1].value
                        # Handle array suffix foo[10]
                        if cur[-1].value == "]" and "[" in [x.value for x in cur]:
                            b_pos = next(idx for idx, x in enumerate(cur) if x.value == "[")
                            fname = cur[b_pos - 1].value if b_pos > 0 else "field"
                            ftype = join_tokens(cur[: b_pos - 1] + cur[b_pos:])
                        else:
                            ftype = join_tokens(cur[:-1])
                        fields.append(FieldSpec(name=fname, type_annotation=ftype))
                        if "*" in ftype:
                            flags.append("raw_pointer_field")
                    cur = []
                else:
                    cur.append(t)

        parsed.symbols.append(SymbolRecord(
            symbol_id=f"{rel_path}::{name}#{agg_kind}",
            name=name,
            qualified_name=name,
            kind=agg_kind,
            language="c",
            file_path=rel_path,
            start_line=start_line,
            end_line=end_line,
            visibility="public",
            signature=f"{agg_kind} {name}",
            fields=fields,
            body_source=iter_lines_slice(content, start_line, end_line),
            raw_construct_flags=sorted(set(flags)),
        ))

    def _extract_c_function(
        self,
        header_tokens: list[Token],
        param_tokens: list[Token],
        body_tokens: list[Token],
        start_line: int,
        end_line: int,
        rel_path: str,
        content: str,
        globals_set: set[str],
        *,
        is_definition: bool,
    ) -> SymbolRecord | None:
        if not header_tokens:
            return None
        fn_name_tok = header_tokens[-1]
        if fn_name_tok.kind != "IDENT" or fn_name_tok.value in C_KEYWORDS:
            return None
        fn_name = fn_name_tok.value
        modifiers = [t.value for t in header_tokens[:-1] if t.value in ("static", "inline", "extern")]
        ret_tokens = [t for t in header_tokens[:-1] if t.value not in ("static", "inline", "extern")]
        ret_type = join_tokens(ret_tokens) or "int"
        vis = "private" if "static" in modifiers else "public"

        params = self._parse_c_params(param_tokens)
        calls = extract_calls_from_tokens(body_tokens, C_KEYWORDS) if body_tokens else []
        flags: list[str] = []
        if "void*" in ret_type.replace(" ", "") or any("void*" in p.type_annotation.replace(" ", "") for p in params):
            flags.append("void_pointer")
        if any(p.is_variadic for p in params):
            flags.append("c_variadic_args")
        if any(c in ("malloc", "calloc", "realloc", "free", "memcpy") for c in calls):
            flags.append("manual_memory_management")
        if any(p.is_pointer for p in params) or "*" in ret_type:
            flags.append("raw_pointer_signature")

        g_reads = sorted({t.value for t in body_tokens if t.kind == "IDENT" and t.value in globals_set})
        sig = f"{ret_type} {fn_name}({join_tokens(param_tokens)})"
        kind = "function"
        sym_id = f"{rel_path}::{fn_name}#{kind}"
        return SymbolRecord(
            symbol_id=sym_id,
            name=fn_name,
            qualified_name=fn_name,
            kind=kind,
            language="c",
            file_path=rel_path,
            start_line=start_line,
            end_line=end_line,
            visibility=vis,
            signature=sig,
            parameters=params,
            return_type=ret_type,
            modifiers=modifiers,
            body_source=iter_lines_slice(content, start_line, end_line) if is_definition else "",
            calls=calls,
            global_reads=g_reads,
            raw_construct_flags=sorted(set(flags)),
        )

    def _parse_c_params(self, param_tokens: list[Token]) -> list[ParameterSpec]:
        raw = join_tokens(param_tokens).strip()
        if not raw or raw == "void":
            return []
        params: list[ParameterSpec] = []
        for idx, part in enumerate(raw.split(",")):
            p = part.strip()
            if not p:
                continue
            if p == "...":
                params.append(ParameterSpec(name="args", type_annotation="...", is_variadic=True))
                continue
            is_ptr = "*" in p
            is_const = "const" in p.split()
            m = re.match(r"^(.*?)([A-Za-z_][A-Za-z0-9_]*)\s*(\[\s*\])?$", p)
            if m:
                ty = (m.group(1) + (m.group(3) or "")).strip()
                name = m.group(2)
            else:
                ty = p
                name = f"arg_{idx}"
            params.append(ParameterSpec(
                name=name,
                type_annotation=ty,
                is_mutable=(is_ptr and not is_const),
                is_pointer=is_ptr,
            ))
        return params

    def _extract_c_global(
        self,
        tokens: list[Token],
        start_line: int,
        end_line: int,
        rel_path: str,
        parsed: ParsedFileAST,
        globals_set: set[str],
    ) -> None:
        if len(tokens) < 2:
            return
        # Split on '=' if initialized
        eq_idx = next((idx for idx, t in enumerate(tokens) if t.value == "="), len(tokens))
        lhs = tokens[:eq_idx]
        rhs = tokens[eq_idx + 1 :] if eq_idx < len(tokens) else []
        if not lhs:
            return
        # Skip array brackets at end to get variable name
        name_tok = lhs[-1]
        if name_tok.value == "]" and len(lhs) >= 3:
            for t in reversed(lhs):
                if t.kind == "IDENT":
                    name_tok = t
                    break
        if name_tok.kind != "IDENT" or name_tok.value in C_KEYWORDS:
            return
        name = name_tok.value
        globals_set.add(name)
        is_const = any(t.value == "const" for t in lhs)
        kind = "constant" if is_const else "global_var"
        vis = "private" if any(t.value == "static" for t in lhs) else "public"
        ty = join_tokens([t for t in lhs[:-1] if t.value not in ("static", "extern", "const")])
        parsed.symbols.append(SymbolRecord(
            symbol_id=f"{rel_path}::{name}#{kind}",
            name=name,
            qualified_name=name,
            kind=kind,
            language="c",
            file_path=rel_path,
            start_line=start_line,
            end_line=end_line,
            visibility=vis,
            signature=join_tokens(tokens),
            return_type=ty,
            body_source=join_tokens(rhs),
        ))

    def resolve_imports(
        self, parsed: ParsedFileAST, all_files: dict[str, SourceFileRecord]
    ) -> list[ImportRecord]:
        resolved: list[ImportRecord] = []
        cur_dir = Path(parsed.file_record.rel_path).parent
        for imp in parsed.imports:
            if imp.is_stdlib:
                resolved.append(imp)
                continue
            target_header = imp.external_package
            found = ""
            for cand in (
                (cur_dir / target_header).as_posix().lstrip("./"),
                target_header,
                f"include/{target_header}",
                f"src/{target_header}",
            ):
                if cand in all_files:
                    found = cand
                    break
            # Also match paired .c implementation file for a local .h if present
            if not found:
                for path_key in all_files:
                    if path_key.endswith(f"/{target_header}") or path_key == target_header:
                        found = path_key
                        break
            resolved.append(ImportRecord(
                source_file=imp.source_file,
                raw_import=imp.raw_import,
                target_file=found,
                external_package="" if found else target_header,
                is_stdlib=imp.is_stdlib,
                is_relative=imp.is_relative,
                line_number=imp.line_number,
            ))
        return resolved

    def map_type(self, source_type: str, context: TypeMappingContext) -> MappedType:
        t = " ".join(source_type.replace("const ", "").strip().split())
        if not t or t == "void":
            return MappedType(rust_type="()")
        if t in ("char *", "char*"):
            return MappedType(rust_type="&str" if "const" in source_type else "String")
        if t in ("void *", "void*"):
            return MappedType(
                rust_type="*mut std::ffi::c_void",
                is_exact=False,
                notes="Untyped C void* requires generic parameter or FFI wrapper",
            )
        if "*" in t:
            base = t.replace("*", "").strip()
            inner = self.map_type(base, context)
            if "const" in source_type:
                return MappedType(rust_type=f"&{inner.rust_type}", is_exact=False)
            return MappedType(rust_type=f"&mut {inner.rust_type}", is_exact=False)
        primitives = {
            "int": "i32", "signed int": "i32", "unsigned int": "u32", "unsigned": "u32",
            "short": "i16", "unsigned short": "u16",
            "long": "i64", "long long": "i64", "unsigned long": "u64", "unsigned long long": "u64",
            "char": "i8", "unsigned char": "u8",
            "float": "f32", "double": "f64", "bool": "bool", "_Bool": "bool",
            "size_t": "usize", "ssize_t": "isize",
            "int8_t": "i8", "int16_t": "i16", "int32_t": "i32", "int64_t": "i64",
            "uint8_t": "u8", "uint16_t": "u16", "uint32_t": "u32", "uint64_t": "u64",
        }
        if t in primitives:
            return MappedType(rust_type=primitives[t])
        clean = t.replace("struct ", "").replace("enum ", "").strip()
        if clean in context.known_types:
            return MappedType(rust_type=context.known_types[clean])
        ident, _, _ = sanitize_rust_ident(clean)
        return MappedType(rust_type=ident, is_exact=False)

    def map_dependency(self, dep_name: str) -> DependencyMapping | None:
        base = dep_name.replace(".h", "").lower()
        if dep_name in C_STDLIB_HEADERS:
            return DependencyMapping(
                source_ecosystem="c", source_package=dep_name,
                rust_crate="std", status="stdlib_equivalent",
                notes=f"C standard header <{dep_name}> maps to Rust std",
            )
        if base in C_CRATE_MAP:
            crate, ver, status, notes = C_CRATE_MAP[base]
            return DependencyMapping(
                source_ecosystem="c", source_package=dep_name,
                rust_crate=crate, version_hint=ver, status=status, notes=notes,
            )
        return DependencyMapping(
            source_ecosystem="c", source_package=dep_name,
            rust_crate="", status="manual_port_required",
            notes=f"Evaluate pure-Rust alternative or bindgen FFI crate for '{dep_name}'",
        )

    def assess_migration_risks(self, parsed: ParsedFileAST) -> list[UnresolvedItem]:
        items: list[UnresolvedItem] = []
        idx = 1
        for sym in parsed.symbols:
            for flag in sym.raw_construct_flags:
                items.append(UnresolvedItem(
                    item_id=f"{parsed.file_record.rel_path}::c_risk_{idx}",
                    file_path=parsed.file_record.rel_path,
                    symbol_id=sym.symbol_id,
                    category=flag,
                    severity="high" if flag in ("void_pointer", "c_union", "c_variadic_args") else "medium",
                    source_construct=sym.signature,
                    reason=f"C construct '{flag}' requires ownership/safety adaptation in Rust",
                    suggested_strategy="Replace raw pointers/malloc with slices/Vec/Box/Option; convert unions to tagged enums",
                    line_number=sym.start_line,
                ))
                idx += 1
        return items

    def generate_rust_module(
        self, parsed: ParsedFileAST, ctx: ModuleGenerationContext
    ) -> GeneratedRustModule:
        lines: list[str] = [
            f"//! Migrated from `{parsed.file_record.rel_path}` (C)",
            "",
        ]
        mappings: list[SymbolMapping] = []
        unresolved: list[UnresolvedItem] = []
        is_partial = False
        type_ctx = TypeMappingContext(
            known_types={
                s.name: sanitize_rust_ident(s.name, preserve=ctx.preserve_names)[0]
                for s in parsed.symbols if s.kind in ("struct", "enum", "union", "typedef")
            }
        )

        for imp in parsed.imports:
            if imp.target_file and imp.target_file in ctx.internal_module_map:
                lines.append(f"use crate::{ctx.internal_module_map[imp.target_file]}::*;")
        if any(i.target_file for i in parsed.imports):
            lines.append("")

        seen_names: set[str] = set()
        for sym in parsed.symbols:
            if sym.name in seen_names:
                continue
            seen_names.add(sym.name)
            r_name, preserved, reason = sanitize_rust_ident(sym.name, preserve=ctx.preserve_names)
            vis = "pub " if sym.visibility == "public" else ""

            if sym.kind == "constant":
                val = sym.body_source or "0"
                r_ty = self.map_type(sym.return_type, type_ctx).rust_type if sym.return_type else "i32"
                if val.startswith('"') and val.endswith('"'):
                    r_ty = "&str"
                elif val in ("true", "false"):
                    r_ty = "bool"
                lines.append(f"{vis}const {r_name}: {r_ty} = {val};")
                mappings.append(SymbolMapping(
                    source_symbol_id=sym.symbol_id, source_name=sym.name,
                    source_qualified_name=sym.qualified_name, source_file=parsed.file_record.rel_path,
                    source_kind=sym.kind, rust_name=r_name,
                    rust_qualified_name=f"{ctx.module_path}::{r_name}",
                    rust_file=ctx.rust_path, rust_kind="const",
                    preserved_name=preserved, rename_reason=reason,
                ))
            elif sym.kind == "macro":
                is_partial = True
                unresolved.append(UnresolvedItem(
                    item_id=f"{sym.symbol_id}::macro",
                    file_path=parsed.file_record.rel_path,
                    symbol_id=sym.symbol_id,
                    category="c_function_macro",
                    severity="medium",
                    source_construct=sym.signature,
                    reason="C preprocessor function-like macro should become a Rust fn, const, or macro_rules!",
                    suggested_strategy="Convert to typed inline Rust function or macro_rules!",
                    rust_location=f"{ctx.rust_path}::{r_name}",
                    line_number=sym.start_line,
                ))
                lines.append(f"/* UNRESOLVED C macro: {sym.signature} */")
            elif sym.kind == "typedef":
                target = self.map_type(sym.return_type, type_ctx).rust_type
                lines.append(f"{vis}type {r_name} = {target};")
                mappings.append(SymbolMapping(
                    source_symbol_id=sym.symbol_id, source_name=sym.name,
                    source_qualified_name=sym.qualified_name, source_file=parsed.file_record.rel_path,
                    source_kind="typedef", rust_name=r_name,
                    rust_qualified_name=f"{ctx.module_path}::{r_name}",
                    rust_file=ctx.rust_path, rust_kind="type",
                    preserved_name=preserved, rename_reason=reason,
                ))
            elif sym.kind == "enum":
                lines.append("#[derive(Debug, Clone, Copy, PartialEq, Eq)]")
                lines.append(f"{vis}enum {r_name} {{")
                for fld in sym.fields:
                    fn_i, _, _ = sanitize_rust_ident(fld.name)
                    if fld.default_value:
                        lines.append(f"    {fn_i} = {fld.default_value},")
                    else:
                        lines.append(f"    {fn_i},")
                lines.append("}")
                mappings.append(SymbolMapping(
                    source_symbol_id=sym.symbol_id, source_name=sym.name,
                    source_qualified_name=sym.qualified_name, source_file=parsed.file_record.rel_path,
                    source_kind="enum", rust_name=r_name,
                    rust_qualified_name=f"{ctx.module_path}::{r_name}",
                    rust_file=ctx.rust_path, rust_kind="enum",
                    preserved_name=preserved, rename_reason=reason,
                ))
            elif sym.kind in ("struct", "union"):
                if sym.kind == "union":
                    is_partial = True
                    unresolved.append(UnresolvedItem(
                        item_id=f"{sym.symbol_id}::union",
                        file_path=parsed.file_record.rel_path,
                        symbol_id=sym.symbol_id,
                        category="c_union",
                        severity="high",
                        source_construct=sym.signature,
                        reason="Untagged C union converted to safe Rust struct placeholder; convert to tagged enum",
                        suggested_strategy="Convert C union to safe Rust enum with explicit variants",
                        rust_location=f"{ctx.rust_path}::{r_name}",
                        line_number=sym.start_line,
                    ))
                    lines.append(f"/* UNRESOLVED C union `{sym.name}`: migrate to safe Rust enum */")
                lines.append("#[derive(Debug, Clone)]")
                lines.append(f"{vis}struct {r_name} {{")
                for fld in sym.fields:
                    fn_i, _, _ = sanitize_rust_ident(fld.name)
                    f_ty = self.map_type(fld.type_annotation, type_ctx).rust_type
                    lines.append(f"    pub {fn_i}: {f_ty},")
                lines.append("}")
                mappings.append(SymbolMapping(
                    source_symbol_id=sym.symbol_id, source_name=sym.name,
                    source_qualified_name=sym.qualified_name, source_file=parsed.file_record.rel_path,
                    source_kind=sym.kind, rust_name=r_name,
                    rust_qualified_name=f"{ctx.module_path}::{r_name}",
                    rust_file=ctx.rust_path, rust_kind="struct",
                    preserved_name=preserved, rename_reason=reason,
                    strategy="unresolved" if sym.kind == "union" else "direct",
                ))
            elif sym.kind == "function":
                if not sym.body_source and parsed.file_record.role == "header":
                    lines.append(f"// Forward declaration from header: `{sym.signature}` (implemented in paired source module)")
                    mappings.append(SymbolMapping(
                        source_symbol_id=sym.symbol_id, source_name=sym.name,
                        source_qualified_name=sym.qualified_name, source_file=parsed.file_record.rel_path,
                        source_kind="function", rust_name=r_name,
                        rust_qualified_name=f"{ctx.module_path}::{r_name}",
                        rust_file=ctx.rust_path, rust_kind="declaration",
                        preserved_name=preserved, rename_reason=reason,
                        strategy="adapted",
                    ))
                    continue
                params_s = []
                for p in sym.parameters:
                    if p.is_variadic:
                        continue
                    pn, _, _ = sanitize_rust_ident(p.name)
                    pt = self.map_type(p.type_annotation, type_ctx).rust_type
                    params_s.append(f"{pn}: {pt}")
                ret_m = self.map_type(sym.return_type, type_ctx).rust_type
                ret_part = "" if ret_m == "()" or sym.name == "main" else f" -> {ret_m}"
                lines.append(f"{vis}fn {r_name}({', '.join(params_s)}){ret_part} {{")
                body_lines, fn_unres = self._translate_c_body(sym, ctx)
                lines.extend(body_lines)
                lines.append("}")
                unresolved.extend(fn_unres)
                if fn_unres:
                    is_partial = True
                mappings.append(SymbolMapping(
                    source_symbol_id=sym.symbol_id, source_name=sym.name,
                    source_qualified_name=sym.qualified_name, source_file=parsed.file_record.rel_path,
                    source_kind="function", rust_name=r_name,
                    rust_qualified_name=f"{ctx.module_path}::{r_name}",
                    rust_file=ctx.rust_path, rust_kind="fn",
                    preserved_name=preserved, rename_reason=reason,
                    strategy="unresolved" if fn_unres else "direct",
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

    def _translate_c_body(
        self, sym: SymbolRecord, ctx: ModuleGenerationContext
    ) -> tuple[list[str], list[UnresolvedItem]]:
        if not sym.body_source:
            return ["    // Header prototype declaration"], []
        # Extract inside outermost { ... }
        start = sym.body_source.find("{")
        end = sym.body_source.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return ["    // Empty body"], []
        inner = sym.body_source[start + 1 : end].strip()
        if not inner:
            return [], []

        if sym.raw_construct_flags:
            reason = f"C constructs requiring manual safety/ownership porting: {', '.join(sym.raw_construct_flags)}"
            return [
                f"    /* UNRESOLVED: {reason} */",
                f'    todo!("UNRESOLVED C function {sym.name} at {sym.file_path}:{sym.start_line}")',
            ], [
                UnresolvedItem(
                    item_id=f"{sym.symbol_id}::c_body",
                    file_path=sym.file_record.rel_path if hasattr(sym, "file_record") else sym.file_path,
                    symbol_id=sym.symbol_id,
                    category="c_unsafe_or_pointer",
                    severity="high",
                    source_construct=sym.signature,
                    reason=reason,
                    suggested_strategy="Convert pointer/memory operations to safe Rust references, slices, or Vec/Box",
                    rust_location=f"{ctx.rust_path}::{sym.name}",
                    line_number=sym.start_line,
                )
            ]

        # Translate simple deterministic C statements (return expr;, local typed vars, if/else)
        out: list[str] = []
        raw_stmts = [s.strip() for s in inner.split(";") if s.strip()]
        for st in raw_stmts:
            if sym.name == "main" and re.match(r"^return\s+0$", st):
                continue
            ret_m = re.match(r"^return\s+(.+)$", st)
            if ret_m:
                out.append(f"    return {ret_m.group(1).strip()};")
                continue
            var_m = re.match(r"^(?:const\s+)?(int|double|float|long|bool|size_t)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$", st)
            if var_m:
                rty = self.map_type(var_m.group(1), TypeMappingContext()).rust_type
                out.append(f"    let mut {var_m.group(2)}: {rty} = {var_m.group(3).strip()};")
                continue
            # Fallback if complex control flow or unsupported statement
            if any(k in st for k in ("if ", "for ", "while ", "switch ", "printf(", "{", "}")):
                return [
                    f"    /* UNRESOLVED C control flow in `{sym.name}`: translate statements carefully */",
                    f'    todo!("UNRESOLVED C function {sym.name} at {sym.file_path}:{sym.start_line}")',
                ], [
                    UnresolvedItem(
                        item_id=f"{sym.symbol_id}::c_stmts",
                        file_path=sym.file_path,
                        symbol_id=sym.symbol_id,
                        category="c_statement_lowering",
                        severity="medium",
                        source_construct=sym.signature,
                        reason="Complex C control flow or stdlib call requires guided Rust translation",
                        suggested_strategy="Port loop/branch/printf statements preserving exact behavior",
                        rust_location=f"{ctx.rust_path}::{sym.name}",
                        line_number=sym.start_line,
                    )
                ]
            out.append(f"    {st};")
        return out, []
