"""Java language adapter using token-stream AST parsing."""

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

JAVA_KEYWORDS: frozenset[str] = frozenset({
    "if", "else", "for", "while", "do", "switch", "case", "default",
    "return", "break", "continue", "try", "catch", "finally", "throw",
    "throws", "new", "class", "interface", "enum", "record", "extends",
    "implements", "import", "package", "public", "private", "protected",
    "static", "final", "abstract", "synchronized", "super", "this", "void",
})

JAVA_CRATE_MAP: dict[str, tuple[str, str, str, str]] = {
    "com.fasterxml.jackson": ("serde_json", "1.0", "mapped", "Jackson JSON -> serde + serde_json"),
    "com.google.gson": ("serde_json", "1.0", "mapped", "Gson JSON -> serde + serde_json"),
    "org.slf4j": ("tracing", "0.1", "mapped", "SLF4J logging -> tracing"),
    "org.junit": ("std::test", "", "stdlib_equivalent", "JUnit tests -> Rust #[test]"),
    "org.springframework": ("axum", "0.7", "mapped", "Spring web -> axum/tokio"),
    "okhttp3": ("reqwest", "0.12", "mapped", "OkHttp -> reqwest"),
}


class JavaAdapter(BaseLanguageAdapter):
    """Language adapter for Java projects."""

    language_id = "java"
    display_name = "Java"
    file_extensions = (".java",)
    header_extensions = ()
    config_filenames = ("pom.xml", "build.gradle", "build.gradle.kts")

    def parse_file(self, file_record: SourceFileRecord, content: str) -> ParsedFileAST:
        rel_path = file_record.rel_path
        tokens = tokenize(content)
        package_name = ""
        imports: list[ImportRecord] = []
        n = len(tokens)
        i = 0

        # Extract package and imports
        while i < n:
            t = tokens[i]
            if t.kind == "IDENT" and t.value == "package":
                j = i + 1
                parts: list[str] = []
                while j < n and tokens[j].value != ";":
                    parts.append(tokens[j].value)
                    j += 1
                package_name = "".join(parts)
                i = j + 1
                continue
            if t.kind == "IDENT" and t.value == "import":
                j = i + 1
                parts = []
                while j < n and tokens[j].value != ";":
                    parts.append(tokens[j].value)
                    j += 1
                raw_imp = "".join(parts)
                is_std = raw_imp.startswith(("java.", "javax."))
                imports.append(ImportRecord(
                    source_file=rel_path,
                    raw_import=f"import {raw_imp};",
                    external_package=raw_imp,
                    imported_symbols=[raw_imp.split(".")[-1]],
                    is_stdlib=is_std,
                    line_number=t.line,
                ))
                i = j + 1
                continue
            if t.value in ("class", "interface", "enum", "record"):
                break
            i += 1

        stem = Path(rel_path).stem
        module_name = f"{package_name}.{stem}" if package_name else stem
        parsed = ParsedFileAST(
            file_record=file_record,
            module_name=module_name,
            package_name=package_name,
            imports=imports,
            parser_backend="native-java-ast",
        )

        # Parse top-level type declarations
        while i < n:
            if tokens[i].kind == "IDENT" and tokens[i].value in ("class", "interface", "enum", "record"):
                kw = tokens[i].value
                if i + 1 < n and tokens[i + 1].kind == "IDENT":
                    cname = tokens[i + 1].value
                    j = i + 2
                    bases: list[str] = []
                    while j < n and tokens[j].value != "{":
                        if tokens[j].kind == "IDENT" and tokens[j].value not in ("extends", "implements", "permits"):
                            bases.append(tokens[j].value)
                        j += 1
                    if j < n and tokens[j].value == "{":
                        close_b = find_matching_delim(tokens, j, "{", "}")
                        if close_b != -1:
                            self._extract_java_type(
                                kw, cname, bases, tokens[j + 1 : close_b],
                                tokens[i].line, tokens[close_b].line, package_name, rel_path, content, parsed,
                            )
                            i = close_b + 1
                            continue
            i += 1
        return parsed

    def _extract_java_type(
        self,
        kw: str,
        name: str,
        bases: list[str],
        body_tokens: list[Token],
        start_line: int,
        end_line: int,
        package_name: str,
        rel_path: str,
        content: str,
        parsed: ParsedFileAST,
    ) -> None:
        qname = f"{package_name}.{name}" if package_name else name
        kind = "interface" if kw == "interface" else ("enum" if kw == "enum" else "class")
        fields: list[FieldSpec] = []
        methods: list[SymbolRecord] = []

        if kw == "enum":
            # Enum constants precede first ';' or '}'
            cur: list[Token] = []
            idx = 0
            while idx < len(body_tokens) and body_tokens[idx].value != ";":
                tok = body_tokens[idx]
                if tok.value == "(":
                    cp = find_matching_delim(body_tokens, idx, "(", ")")
                    if cp != -1:
                        idx = cp + 1
                        continue
                if tok.value == ",":
                    if cur:
                        fields.append(FieldSpec(name=cur[0].value))
                        cur = []
                else:
                    cur.append(tok)
                idx += 1
            if cur:
                fields.append(FieldSpec(name=cur[0].value))

        i = 0
        n = len(body_tokens)
        while i < n:
            if body_tokens[i].value == "@":
                i += 2
                continue
            m_start = i
            paren_idx = -1
            brace_idx = -1
            semi_idx = -1
            j = i
            while j < n:
                v = body_tokens[j].value
                if v == "(" and paren_idx == -1:
                    paren_idx = j
                    cp = find_matching_delim(body_tokens, j, "(", ")")
                    if cp != -1:
                        j = cp + 1
                        continue
                if v == "{":
                    brace_idx = j
                    break
                if v == ";":
                    semi_idx = j
                    break
                j += 1

            if paren_idx != -1 and (brace_idx != -1 or semi_idx != -1):
                cp = find_matching_delim(body_tokens, paren_idx, "(", ")")
                end_tok_idx = semi_idx
                body_slice: list[Token] = []
                if brace_idx != -1 and (semi_idx == -1 or brace_idx < semi_idx):
                    cb = find_matching_delim(body_tokens, brace_idx, "{", "}")
                    if cb != -1:
                        end_tok_idx = cb
                        body_slice = body_tokens[brace_idx + 1 : cb]
                if cp != -1 and end_tok_idx != -1:
                    hdr = body_tokens[m_start:paren_idx]
                    mname = hdr[-1].value if hdr else "method"
                    mods = [t.value for t in hdr[:-1] if t.value in ("public", "private", "protected", "static", "final", "abstract", "synchronized")]
                    ret_tokens = [t for t in hdr[:-1] if t.value not in mods]
                    ret = join_tokens(ret_tokens) or ("void" if mname != name else name)
                    vis = "private" if "private" in mods else "public"
                    params = self._parse_java_params(body_tokens[paren_idx + 1 : cp])
                    calls = extract_calls_from_tokens(body_slice, JAVA_KEYWORDS) if body_slice else []
                    flags: list[str] = []
                    if "synchronized" in mods:
                        flags.append("java_synchronized")
                    msym = SymbolRecord(
                        symbol_id=f"{rel_path}::{qname}.{mname}#method",
                        name=mname,
                        qualified_name=f"{qname}.{mname}",
                        kind="method",
                        language="java",
                        file_path=rel_path,
                        start_line=body_tokens[m_start].line,
                        end_line=body_tokens[end_tok_idx].line,
                        visibility=vis,
                        signature=f"{ret} {mname}({join_tokens(body_tokens[paren_idx + 1 : cp])})",
                        parameters=params,
                        return_type=ret,
                        modifiers=mods,
                        body_source=iter_lines_slice(content, body_tokens[m_start].line, body_tokens[end_tok_idx].line),
                        calls=calls,
                        is_entry_point=(mname == "main" and "static" in mods),
                        parent_symbol=f"{rel_path}::{qname}#{kind}",
                        raw_construct_flags=flags,
                    )
                    if msym.is_entry_point:
                        parsed.entry_points.append(msym.symbol_id)
                    methods.append(msym)
                    i = end_tok_idx + 1
                    continue

            if semi_idx != -1:
                seg = body_tokens[m_start:semi_idx]
                eq_pos = next((idx for idx, x in enumerate(seg) if x.value == "="), len(seg))
                lhs = seg[:eq_pos]
                if len(lhs) >= 2 and lhs[-1].kind == "IDENT":
                    mods = [t.value for t in lhs[:-1] if t.value in ("public", "private", "protected", "static", "final")]
                    ty_toks = [t for t in lhs[:-1] if t.value not in mods]
                    fields.append(FieldSpec(
                        name=lhs[-1].value,
                        type_annotation=join_tokens(ty_toks),
                        visibility="private" if "private" in mods else "public",
                        is_static="static" in mods,
                        is_const="final" in mods,
                    ))
                i = semi_idx + 1
                continue
            i += 1

        parsed.symbols.append(SymbolRecord(
            symbol_id=f"{rel_path}::{qname}#{kind}",
            name=name,
            qualified_name=qname,
            kind=kind,
            language="java",
            file_path=rel_path,
            start_line=start_line,
            end_line=end_line,
            visibility="public",
            signature=f"{kw} {qname}",
            fields=fields,
            bases=bases,
            body_source=iter_lines_slice(content, start_line, end_line),
            type_refs=bases,
        ))
        parsed.symbols.extend(methods)

    def _parse_java_params(self, param_tokens: list[Token]) -> list[ParameterSpec]:
        raw = join_tokens(param_tokens).strip()
        if not raw:
            return []
        params: list[ParameterSpec] = []
        for idx, part in enumerate(raw.split(",")):
            toks = part.strip().split()
            if len(toks) >= 2:
                params.append(ParameterSpec(
                    name=toks[-1],
                    type_annotation=" ".join(toks[:-1]),
                ))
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
            as_path = imp.external_package.replace(".", "/") + ".java"
            found = ""
            for cand in (as_path, f"src/main/java/{as_path}", f"src/{as_path}"):
                if cand in all_files:
                    found = cand
                    break
            if not found:
                for k in all_files:
                    if k.endswith(f"/{as_path}"):
                        found = k
                        break
            resolved.append(ImportRecord(
                source_file=imp.source_file,
                raw_import=imp.raw_import,
                target_file=found,
                external_package="" if found else imp.external_package,
                imported_symbols=imp.imported_symbols,
                is_stdlib=imp.is_stdlib,
                line_number=imp.line_number,
            ))
        return resolved

    def map_type(self, source_type: str, context: TypeMappingContext) -> MappedType:
        t = source_type.strip()
        if not t or t == "void":
            return MappedType(rust_type="()")
        primitives = {
            "int": "i32", "Integer": "i32",
            "long": "i64", "Long": "i64",
            "short": "i16", "Short": "i16",
            "byte": "i8", "Byte": "i8",
            "float": "f32", "Float": "f32",
            "double": "f64", "Double": "f64",
            "boolean": "bool", "Boolean": "bool",
            "char": "char", "Character": "char",
            "String": "String",
        }
        if t in primitives:
            return MappedType(rust_type=primitives[t])
        if t.endswith("[]"):
            inner = self.map_type(t[:-2], context)
            return MappedType(rust_type=f"Vec<{inner.rust_type}>")
        if (t.startswith("List<") or t.startswith("ArrayList<")) and t.endswith(">"):
            inner = self.map_type(t[t.find("<") + 1 : -1], context)
            return MappedType(rust_type=f"Vec<{inner.rust_type}>")
        if (t.startswith("Optional<")) and t.endswith(">"):
            inner = self.map_type(t[9:-1], context)
            return MappedType(rust_type=f"Option<{inner.rust_type}>")
        if (t.startswith("Map<") or t.startswith("HashMap<")) and t.endswith(">"):
            inner = t[t.find("<") + 1 : -1]
            parts = [p.strip() for p in inner.split(",", 1)]
            if len(parts) == 2:
                km = self.map_type(parts[0], context)
                vm = self.map_type(parts[1], context)
                return MappedType(rust_type=f"std::collections::HashMap<{km.rust_type}, {vm.rust_type}>")
        ident, _, _ = sanitize_rust_ident(t)
        return MappedType(rust_type=ident, is_exact=(t in context.known_types))

    def map_dependency(self, dep_name: str) -> DependencyMapping | None:
        if dep_name.startswith(("java.", "javax.")):
            return DependencyMapping(
                source_ecosystem="java", source_package=dep_name,
                rust_crate="std", status="stdlib_equivalent",
                notes=f"Java standard library '{dep_name}'",
            )
        for prefix, (crate, ver, status, notes) in JAVA_CRATE_MAP.items():
            if dep_name.startswith(prefix):
                return DependencyMapping(
                    source_ecosystem="java", source_package=dep_name,
                    rust_crate=crate, version_hint=ver, status=status, notes=notes,
                )
        return DependencyMapping(
            source_ecosystem="java", source_package=dep_name,
            rust_crate="", status="manual_port_required",
            notes=f"Evaluate Rust crate replacement for Java dependency '{dep_name}'",
        )

    def assess_migration_risks(self, parsed: ParsedFileAST) -> list[UnresolvedItem]:
        items: list[UnresolvedItem] = []
        idx = 1
        for sym in parsed.symbols:
            if sym.bases and sym.kind == "class":
                items.append(UnresolvedItem(
                    item_id=f"{parsed.file_record.rel_path}::java_inh_{idx}",
                    file_path=parsed.file_record.rel_path,
                    symbol_id=sym.symbol_id,
                    category="class_inheritance",
                    severity="medium",
                    source_construct=f"{sym.signature} extends/implements {', '.join(sym.bases)}",
                    reason="Java class inheritance/polymorphism should use Rust composition + traits",
                    suggested_strategy="Embed base struct field and implement shared trait",
                    line_number=sym.start_line,
                ))
                idx += 1
        return items

    def generate_rust_module(
        self, parsed: ParsedFileAST, ctx: ModuleGenerationContext
    ) -> GeneratedRustModule:
        lines: list[str] = [f"//! Migrated from `{parsed.file_record.rel_path}` (Java)", ""]
        mappings: list[SymbolMapping] = []
        unresolved: list[UnresolvedItem] = []
        is_partial = False
        type_ctx = TypeMappingContext(
            known_types={s.name: sanitize_rust_ident(s.name)[0] for s in parsed.symbols if s.kind in ("class", "interface", "enum")}
        )
        methods_by_cls: dict[str, list[SymbolRecord]] = {}
        for sym in parsed.symbols:
            if sym.kind == "method" and sym.parent_symbol:
                methods_by_cls.setdefault(sym.parent_symbol, []).append(sym)

        for imp in parsed.imports:
            if imp.target_file and imp.target_file in ctx.internal_module_map:
                lines.append(f"use crate::{ctx.internal_module_map[imp.target_file]}::*;")
        if any(i.target_file for i in parsed.imports):
            lines.append("")

        for sym in parsed.symbols:
            if sym.kind == "method":
                continue
            r_name, preserved, reason = sanitize_rust_ident(sym.name, preserve=ctx.preserve_names)
            if sym.kind == "enum":
                lines.append("#[derive(Debug, Clone, Copy, PartialEq, Eq)]")
                lines.append(f"pub enum {r_name} {{")
                for fld in sym.fields:
                    lines.append(f"    {sanitize_rust_ident(fld.name)[0]},")
                lines.append("}")
            elif sym.kind == "interface":
                lines.append(f"pub trait {r_name} {{")
                for m in methods_by_cls.get(sym.symbol_id, []):
                    mn = sanitize_rust_ident(m.name)[0]
                    ps = ["&self"] + [
                        f"{sanitize_rust_ident(p.name)[0]}: {self.map_type(p.type_annotation, type_ctx).rust_type}"
                        for p in m.parameters
                    ]
                    rt = self.map_type(m.return_type, type_ctx).rust_type
                    rp = "" if rt == "()" else f" -> {rt}"
                    lines.append(f"    fn {mn}({', '.join(ps)}){rp};")
                lines.append("}")
            else:
                lines.append("#[derive(Debug, Clone)]")
                lines.append(f"pub struct {r_name} {{")
                for fld in sym.fields:
                    if fld.is_static:
                        continue
                    fn_i = sanitize_rust_ident(fld.name)[0]
                    ft = self.map_type(fld.type_annotation, type_ctx).rust_type
                    fvis = "pub " if fld.visibility == "public" else ""
                    lines.append(f"    {fvis}{fn_i}: {ft},")
                lines.append("}")
                cls_methods = methods_by_cls.get(sym.symbol_id, [])
                if cls_methods:
                    lines.append("")
                    lines.append(f"impl {r_name} {{")
                    for m in cls_methods:
                        is_ctor = m.name == sym.name
                        is_static = "static" in m.modifiers
                        mn = "new" if is_ctor else sanitize_rust_ident(m.name)[0]
                        ps = ([] if (is_ctor or is_static) else ["&self"]) + [
                            f"{sanitize_rust_ident(p.name)[0]}: {self.map_type(p.type_annotation, type_ctx).rust_type}"
                            for p in m.parameters
                        ]
                        rt = r_name if is_ctor else self.map_type(m.return_type, type_ctx).rust_type
                        rp = "" if rt == "()" else f" -> {rt}"
                        lines.append(f"    pub fn {mn}({', '.join(ps)}){rp} {{")
                        lines.append(f"        /* UNRESOLVED Java method `{m.qualified_name}` */")
                        lines.append(f'        todo!("UNRESOLVED Java method {m.qualified_name}")')
                        lines.append("    }")
                        is_partial = True
                        unresolved.append(UnresolvedItem(
                            item_id=f"{m.symbol_id}::java_method",
                            file_path=parsed.file_record.rel_path,
                            symbol_id=m.symbol_id,
                            category="java_method_body",
                            severity="medium",
                            source_construct=m.signature,
                            reason="Java method body requires ownership/Result exception porting",
                            suggested_strategy="Translate method body and checked exceptions into Result<T, E>",
                            rust_location=f"{ctx.rust_path}::{r_name}::{mn}",
                            line_number=m.start_line,
                        ))
                        mappings.append(SymbolMapping(
                            source_symbol_id=m.symbol_id, source_name=m.name,
                            source_qualified_name=m.qualified_name, source_file=parsed.file_record.rel_path,
                            source_kind="method", rust_name=mn,
                            rust_qualified_name=f"{ctx.module_path}::{r_name}::{mn}",
                            rust_file=ctx.rust_path, rust_kind="method",
                            preserved_name=(mn == m.name),
                            rename_reason="Java constructor mapped to `new`" if is_ctor else "",
                            strategy="unresolved",
                        ))
                    lines.append("}")
            mappings.append(SymbolMapping(
                source_symbol_id=sym.symbol_id, source_name=sym.name,
                source_qualified_name=sym.qualified_name, source_file=parsed.file_record.rel_path,
                source_kind=sym.kind, rust_name=r_name,
                rust_qualified_name=f"{ctx.module_path}::{r_name}",
                rust_file=ctx.rust_path,
                rust_kind="enum" if sym.kind == "enum" else ("trait" if sym.kind == "interface" else "struct"),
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
