"""C++ language adapter extending C lexer/AST parsing for classes, namespaces, and templates."""

from __future__ import annotations

import re
from pathlib import Path

from just_rust_it.adapters.base import (
    ModuleGenerationContext,
    TypeMappingContext,
    sanitize_rust_ident,
)
from just_rust_it.adapters.c_adapter import CAdapter, C_KEYWORDS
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

CPP_KEYWORDS: frozenset[str] = C_KEYWORDS | frozenset({
    "class", "namespace", "using", "template", "typename", "public", "private",
    "protected", "virtual", "override", "final", "new", "delete", "try", "catch",
    "throw", "constexpr", "noexcept", "nullptr", "this", "operator",
})

CPP_STDLIB_HEADERS: frozenset[str] = frozenset({
    "iostream", "vector", "string", "string_view", "map", "unordered_map",
    "set", "unordered_set", "memory", "algorithm", "functional", "optional",
    "variant", "tuple", "array", "fstream", "sstream", "stdexcept", "thread",
    "mutex", "future", "chrono", "filesystem", "cmath", "cstdint", "cstdio",
})


class CppAdapter(CAdapter):
    """Language adapter for C++ projects."""

    language_id = "cpp"
    display_name = "C++"
    file_extensions = (".cpp", ".cc", ".cxx", ".C")
    header_extensions = (".hpp", ".hh", ".hxx")
    config_filenames = ("CMakeLists.txt", "conanfile.txt", "vcpkg.json")

    def detect_confidence(self, file_path: Path, content: str) -> float:
        ext = file_path.suffix
        if ext in (".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx"):
            return 0.96
        if ext.lower() == ".h":
            cpp_markers = ("namespace ", "class ", "template<", "template <", "std::", "public:", "private:")
            if any(m in content for m in cpp_markers):
                return 0.88
            return 0.1
        return 0.0

    def parse_file(self, file_record: SourceFileRecord, content: str) -> ParsedFileAST:
        rel_path = file_record.rel_path
        module_name = Path(rel_path).with_suffix("").as_posix().replace("/", "::")
        tokens = tokenize(content, enable_preproc=True, enable_raw_cpp_strings=True)

        parsed = ParsedFileAST(
            file_record=file_record,
            module_name=module_name,
            parser_backend="native-cpp-ast",
        )
        globals_set: set[str] = set()
        self._walk_cpp_scope(tokens, 0, len(tokens), "", rel_path, content, parsed, globals_set)
        return parsed

    def _walk_cpp_scope(
        self,
        tokens: list[Token],
        start: int,
        end: int,
        ns_prefix: str,
        rel_path: str,
        content: str,
        parsed: ParsedFileAST,
        globals_set: set[str],
    ) -> None:
        i = start
        while i < end:
            tok = tokens[i]
            if tok.kind == "PREPROC":
                self._parse_preproc(tok, rel_path, parsed)
                i += 1
                continue

            # namespace Foo { ... }
            if tok.kind == "IDENT" and tok.value == "namespace":
                j = i + 1
                ns_parts: list[str] = []
                while j < end and tokens[j].value not in ("{", ";"):
                    if tokens[j].kind == "IDENT":
                        ns_parts.append(tokens[j].value)
                    j += 1
                if j < end and tokens[j].value == "{":
                    close_b = find_matching_delim(tokens, j, "{", "}")
                    if close_b != -1:
                        sub_ns = "::".join([p for p in (ns_prefix, "::".join(ns_parts)) if p])
                        self._walk_cpp_scope(
                            tokens, j + 1, close_b, sub_ns, rel_path, content, parsed, globals_set
                        )
                        i = close_b + 1
                        continue

            # template <...>
            is_template = False
            if tok.kind == "IDENT" and tok.value == "template":
                if i + 1 < end and tokens[i + 1].value == "<":
                    close_t = find_matching_delim(tokens, i + 1, "<", ">")
                    if close_t != -1:
                        is_template = True
                        i = close_t + 1
                        if i >= end:
                            break
                        tok = tokens[i]

            # class / struct Name [: Base] { ... };
            if tok.kind == "IDENT" and tok.value in ("class", "struct") and i + 1 < end and tokens[i + 1].kind == "IDENT":
                agg_kind = tok.value
                cname = tokens[i + 1].value
                j = i + 2
                bases: list[str] = []
                if j < end and tokens[j].value == ":":
                    j += 1
                    while j < end and tokens[j].value not in ("{", ";"):
                        if tokens[j].kind == "IDENT" and tokens[j].value not in ("public", "private", "protected", "virtual"):
                            bases.append(tokens[j].value)
                        j += 1
                if j < end and tokens[j].value == "{":
                    close_b = find_matching_delim(tokens, j, "{", "}")
                    if close_b != -1:
                        self._extract_cpp_class(
                            agg_kind, cname, bases, tokens[j + 1 : close_b],
                            tok.line, tokens[close_b].line, ns_prefix, rel_path, content, parsed, is_template
                        )
                        k = close_b + 1
                        while k < end and tokens[k].value != ";":
                            k += 1
                        i = k + 1
                        continue

            # enum [class] Name { ... };
            if tok.kind == "IDENT" and tok.value == "enum":
                j = i + 1
                if j < end and tokens[j].value == "class":
                    j += 1
                if j < end and tokens[j].kind == "IDENT":
                    ename = tokens[j].value
                    k = j + 1
                    while k < end and tokens[k].value not in ("{", ";"):
                        k += 1
                    if k < end and tokens[k].value == "{":
                        close_b = find_matching_delim(tokens, k, "{", "}")
                        if close_b != -1:
                            self._extract_aggregate(
                                "enum", ename, tokens[k + 1 : close_b],
                                tok.line, tokens[close_b].line, rel_path, content, parsed,
                            )
                            m = close_b + 1
                            while m < end and tokens[m].value != ";":
                                m += 1
                            i = m + 1
                            continue

            # Function or global declaration
            decl_start = i
            paren_idx = -1
            brace_idx = -1
            semi_idx = -1
            j = i
            while j < end:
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
                        sym.language = "cpp"
                        if ns_prefix:
                            sym.qualified_name = f"{ns_prefix}::{sym.name}"
                            sym.symbol_id = f"{rel_path}::{sym.qualified_name}#{sym.kind}"
                        if is_template:
                            sym.raw_construct_flags.append("cpp_template")
                        if sym.name == "main":
                            sym.is_entry_point = True
                            parsed.entry_points.append(sym.symbol_id)
                        parsed.symbols.append(sym)
                    i = close_b + 1
                    continue

            if semi_idx != -1:
                i = semi_idx + 1
                continue
            i += 1

    def _extract_cpp_class(
        self,
        agg_kind: str,
        name: str,
        bases: list[str],
        body_tokens: list[Token],
        start_line: int,
        end_line: int,
        ns_prefix: str,
        rel_path: str,
        content: str,
        parsed: ParsedFileAST,
        is_template: bool,
    ) -> None:
        qname = f"{ns_prefix}::{name}" if ns_prefix else name
        cur_vis = "private" if agg_kind == "class" else "public"
        fields: list[FieldSpec] = []
        methods: list[SymbolRecord] = []
        flags: list[str] = []
        if is_template:
            flags.append("cpp_template")
        if len(bases) > 1:
            flags.append("cpp_multiple_inheritance")

        i = 0
        n = len(body_tokens)
        while i < n:
            t = body_tokens[i]
            if t.value in ("public", "private", "protected") and i + 1 < n and body_tokens[i + 1].value == ":":
                cur_vis = t.value
                i += 2
                continue
            # Scan member up to ';' or '{ ... }'
            m_start = i
            paren_idx = -1
            brace_idx = -1
            semi_idx = -1
            j = i
            while j < n:
                if body_tokens[j].value == "(" and paren_idx == -1:
                    paren_idx = j
                    cp = find_matching_delim(body_tokens, j, "(", ")")
                    if cp != -1:
                        j = cp + 1
                        continue
                if body_tokens[j].value == "{":
                    brace_idx = j
                    break
                if body_tokens[j].value == ";":
                    semi_idx = j
                    break
                j += 1

            if brace_idx != -1 and paren_idx != -1 and paren_idx < brace_idx:
                cp = find_matching_delim(body_tokens, paren_idx, "(", ")")
                cb = find_matching_delim(body_tokens, brace_idx, "{", "}")
                if cp != -1 and cb != -1:
                    hdr = body_tokens[m_start:paren_idx]
                    mname = hdr[-1].value if hdr else "method"
                    ret = join_tokens([x for x in hdr[:-1] if x.value not in ("virtual", "static", "inline", "explicit")])
                    if mname == name:
                        ret = name
                    params = self._parse_c_params(body_tokens[paren_idx + 1 : cp])
                    calls = extract_calls_from_tokens(body_tokens[brace_idx + 1 : cb], CPP_KEYWORDS)
                    m_sym = SymbolRecord(
                        symbol_id=f"{rel_path}::{qname}::{mname}#method",
                        name=mname,
                        qualified_name=f"{qname}::{mname}",
                        kind="method",
                        language="cpp",
                        file_path=rel_path,
                        start_line=body_tokens[m_start].line,
                        end_line=body_tokens[cb].line,
                        visibility=cur_vis,
                        signature=f"{ret} {mname}({join_tokens(body_tokens[paren_idx + 1 : cp])})".strip(),
                        parameters=params,
                        return_type=ret,
                        body_source=iter_lines_slice(content, body_tokens[m_start].line, body_tokens[cb].line),
                        calls=calls,
                        parent_symbol=f"{rel_path}::{qname}#class",
                    )
                    methods.append(m_sym)
                    i = cb + 1
                    continue

            if semi_idx != -1:
                seg = body_tokens[m_start:semi_idx]
                if paren_idx == -1 and len(seg) >= 2 and seg[-1].kind == "IDENT":
                    fields.append(FieldSpec(
                        name=seg[-1].value,
                        type_annotation=join_tokens(seg[:-1]),
                        visibility=cur_vis,
                    ))
                i = semi_idx + 1
                continue
            i += 1

        parsed.symbols.append(SymbolRecord(
            symbol_id=f"{rel_path}::{qname}#class",
            name=name,
            qualified_name=qname,
            kind="class",
            language="cpp",
            file_path=rel_path,
            start_line=start_line,
            end_line=end_line,
            visibility="public",
            signature=f"{agg_kind} {qname}",
            fields=fields,
            bases=bases,
            body_source=iter_lines_slice(content, start_line, end_line),
            raw_construct_flags=flags,
        ))
        parsed.symbols.extend(methods)

    def map_type(self, source_type: str, context: TypeMappingContext) -> MappedType:
        t = source_type.strip()
        if t.startswith("std::vector<") and t.endswith(">"):
            inner = self.map_type(t[12:-1], context)
            return MappedType(rust_type=f"Vec<{inner.rust_type}>")
        if t in ("std::string", "std::string_view"):
            return MappedType(rust_type="String" if t == "std::string" else "&str")
        if t.startswith("std::optional<") and t.endswith(">"):
            inner = self.map_type(t[14:-1], context)
            return MappedType(rust_type=f"Option<{inner.rust_type}>")
        if t.startswith("std::unique_ptr<") and t.endswith(">"):
            inner = self.map_type(t[16:-1], context)
            return MappedType(rust_type=f"Box<{inner.rust_type}>")
        if t.startswith("std::shared_ptr<") and t.endswith(">"):
            inner = self.map_type(t[16:-1], context)
            return MappedType(rust_type=f"std::sync::Arc<{inner.rust_type}>")
        if t.endswith("&"):
            inner = self.map_type(t[:-1].strip(), context)
            if "const" in t:
                return MappedType(rust_type=f"&{inner.rust_type}")
            return MappedType(rust_type=f"&mut {inner.rust_type}")
        return super().map_type(t, context)

    def map_dependency(self, dep_name: str) -> DependencyMapping | None:
        if dep_name in CPP_STDLIB_HEADERS:
            return DependencyMapping(
                source_ecosystem="cpp", source_package=dep_name,
                rust_crate="std", status="stdlib_equivalent",
                notes=f"C++ stdlib <{dep_name}> maps to Rust std",
            )
        return super().map_dependency(dep_name)

    def generate_rust_module(
        self, parsed: ParsedFileAST, ctx: ModuleGenerationContext
    ) -> GeneratedRustModule:
        lines: list[str] = [f"//! Migrated from `{parsed.file_record.rel_path}` (C++)", ""]
        mappings: list[SymbolMapping] = []
        unresolved: list[UnresolvedItem] = []
        is_partial = False
        type_ctx = TypeMappingContext(
            known_types={
                s.name: sanitize_rust_ident(s.name, preserve=ctx.preserve_names)[0]
                for s in parsed.symbols if s.kind in ("class", "struct", "enum", "typedef")
            }
        )
        methods_by_class: dict[str, list[SymbolRecord]] = {}
        for sym in parsed.symbols:
            if sym.kind == "method" and sym.parent_symbol:
                methods_by_class.setdefault(sym.parent_symbol, []).append(sym)

        for imp in parsed.imports:
            if imp.target_file and imp.target_file in ctx.internal_module_map:
                lines.append(f"use crate::{ctx.internal_module_map[imp.target_file]}::*;")
        if any(i.target_file for i in parsed.imports):
            lines.append("")

        for sym in parsed.symbols:
            if sym.kind == "method":
                continue
            r_name, preserved, reason = sanitize_rust_ident(sym.name, preserve=ctx.preserve_names)
            if sym.kind == "class":
                lines.append("#[derive(Debug, Clone)]")
                lines.append(f"pub struct {r_name} {{")
                for fld in sym.fields:
                    fn_i, _, _ = sanitize_rust_ident(fld.name)
                    ft = self.map_type(fld.type_annotation, type_ctx).rust_type
                    fvis = "pub " if fld.visibility == "public" else ""
                    lines.append(f"    {fvis}{fn_i}: {ft},")
                lines.append("}")
                cls_methods = methods_by_class.get(sym.symbol_id, [])
                if cls_methods:
                    lines.append("")
                    lines.append(f"impl {r_name} {{")
                    for m in cls_methods:
                        is_ctor = m.name == sym.name
                        m_name = "new" if is_ctor else sanitize_rust_ident(m.name)[0]
                        m_vis = "pub " if m.visibility == "public" else ""
                        params_s = ([] if is_ctor else ["&mut self"]) + [
                            f"{sanitize_rust_ident(p.name)[0]}: {self.map_type(p.type_annotation, type_ctx).rust_type}"
                            for p in m.parameters if not p.is_variadic
                        ]
                        ret_t = r_name if is_ctor else self.map_type(m.return_type, type_ctx).rust_type
                        ret_part = "" if ret_t == "()" else f" -> {ret_t}"
                        lines.append(f"    {m_vis}fn {m_name}({', '.join(params_s)}){ret_part} {{")
                        lines.append(f"        /* UNRESOLVED C++ method `{m.qualified_name}` */")
                        lines.append(f'        todo!("UNRESOLVED C++ method {m.qualified_name}")')
                        lines.append("    }")
                        is_partial = True
                        unresolved.append(UnresolvedItem(
                            item_id=f"{m.symbol_id}::cpp_method",
                            file_path=parsed.file_record.rel_path,
                            symbol_id=m.symbol_id,
                            category="cpp_method_body",
                            severity="medium",
                            source_construct=m.signature,
                            reason="C++ method body requires RAII/ownership-aware porting",
                            suggested_strategy="Port method body using Rust borrowing and Result semantics",
                            rust_location=f"{ctx.rust_path}::{r_name}::{m_name}",
                            line_number=m.start_line,
                        ))
                        mappings.append(SymbolMapping(
                            source_symbol_id=m.symbol_id, source_name=m.name,
                            source_qualified_name=m.qualified_name, source_file=parsed.file_record.rel_path,
                            source_kind="method", rust_name=m_name,
                            rust_qualified_name=f"{ctx.module_path}::{r_name}::{m_name}",
                            rust_file=ctx.rust_path, rust_kind="method",
                            preserved_name=(m_name == m.name),
                            rename_reason="C++ constructor mapped to `new`" if is_ctor else "",
                            strategy="unresolved",
                        ))
                    lines.append("}")
                mappings.append(SymbolMapping(
                    source_symbol_id=sym.symbol_id, source_name=sym.name,
                    source_qualified_name=sym.qualified_name, source_file=parsed.file_record.rel_path,
                    source_kind="class", rust_name=r_name,
                    rust_qualified_name=f"{ctx.module_path}::{r_name}",
                    rust_file=ctx.rust_path, rust_kind="struct",
                    preserved_name=preserved, rename_reason=reason,
                ))
                lines.append("")
            else:
                # Delegate enums, constants, free functions to C generator logic
                sub_mod = super().generate_rust_module(
                    ParsedFileAST(
                        file_record=parsed.file_record,
                        module_name=parsed.module_name,
                        symbols=[sym],
                    ),
                    ctx,
                )
                body_part = "\n".join(sub_mod.rust_code.splitlines()[2:]).strip()
                if body_part:
                    lines.append(body_part)
                    lines.append("")
                mappings.extend(sub_mod.symbol_mappings)
                unresolved.extend(sub_mod.unresolved_items)
                is_partial = is_partial or sub_mod.is_partial

        return GeneratedRustModule(
            source_path=parsed.file_record.rel_path,
            rust_path=ctx.rust_path,
            module_path=ctx.module_path,
            rust_code="\n".join(lines).rstrip() + "\n",
            symbol_mappings=mappings,
            unresolved_items=unresolved,
            is_partial=is_partial,
        )
