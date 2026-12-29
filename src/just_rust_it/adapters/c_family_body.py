"""Shared token-stream body and statement lowerer for C, C++, Java, and Go."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from just_rust_it.adapters.base import ModuleGenerationContext, TypeMappingContext, sanitize_rust_ident
from just_rust_it.adapters.lexer import Token, find_matching_delim, join_tokens, tokenize
from just_rust_it.models import FieldSpec, MappedType, SymbolRecord, UnresolvedItem

HARD_UNRESOLVED_FLAGS: frozenset[str] = frozenset({
    "void_pointer",
    "c_variadic_args",
    "manual_memory_management",
    "raw_pointer_signature",
    "cpp_template",
    "cpp_multiple_inheritance",
    "java_synchronized",
    "go_goroutine",
    "go_channel",
    "go_defer",
})


@dataclass
class BodyTranslationResult:
    lines: list[str]
    unresolved: list[UnresolvedItem] = field(default_factory=list)
    mutates_self: bool = False


class CFamilyBodyTranslator:
    """Deterministic AST-token lowerer shared across C, C++, Java, and Go adapters."""

    def __init__(
        self,
        dialect: str,
        map_type_fn: Callable[[str, TypeMappingContext], MappedType],
        type_ctx: TypeMappingContext,
    ) -> None:
        self.dialect = dialect
        self.map_type_fn = map_type_fn
        self.type_ctx = type_ctx

    def translate(
        self,
        sym: SymbolRecord,
        ctx: ModuleGenerationContext,
        *,
        indent: str = "    ",
        is_constructor: bool = False,
        owner_type: str = "",
        owner_fields: list[FieldSpec] | None = None,
        receiver_name: str = "",
    ) -> BodyTranslationResult:
        if not sym.body_source:
            return BodyTranslationResult(lines=[f"{indent}// Declaration without body"])

        toks = tokenize(
            sym.body_source,
            enable_preproc=(self.dialect in ("c", "cpp")),
            enable_backtick_strings=(self.dialect == "go"),
            enable_raw_cpp_strings=(self.dialect == "cpp"),
        )
        open_b = next((idx for idx, t in enumerate(toks) if t.value == "{"), -1)
        if open_b == -1:
            return BodyTranslationResult(lines=[f"{indent}// Empty body"])
        close_b = find_matching_delim(toks, open_b, "{", "}")
        if close_b == -1:
            return BodyTranslationResult(lines=[f"{indent}// Unbalanced body delimiters"])
        body_toks = toks[open_b + 1 : close_b]
        if not body_toks:
            if is_constructor and owner_type:
                return BodyTranslationResult(
                    lines=self._build_struct_init(owner_type, owner_fields or [], {}, indent)
                )
            return BodyTranslationResult(lines=[])

        hard_flags = [f for f in sym.raw_construct_flags if f in HARD_UNRESOLVED_FLAGS]
        if hard_flags:
            reason = f"{self.dialect.upper()} constructs requiring manual safety/concurrency porting: {', '.join(hard_flags)}"
            return BodyTranslationResult(
                lines=[
                    f"{indent}/* UNRESOLVED: {reason} */",
                    f'{indent}todo!("UNRESOLVED {self.dialect} {sym.qualified_name} at {sym.file_path}:{sym.start_line}")',
                ],
                unresolved=[
                    UnresolvedItem(
                        item_id=f"{sym.symbol_id}::{self.dialect}_hard_construct",
                        file_path=sym.file_path,
                        symbol_id=sym.symbol_id,
                        category=hard_flags[0],
                        severity="high",
                        source_construct=sym.signature,
                        reason=reason,
                        suggested_strategy="Convert pointers/concurrency/exceptions to safe Rust ownership, Result, or channels",
                        rust_location=f"{ctx.rust_path}::{sym.name}",
                        line_number=sym.start_line,
                    )
                ],
            )

        declared_vars: set[str] = {sanitize_rust_ident(p.name)[0] for p in sym.parameters}
        owner_field_names: set[str] = {
            f.name for f in (owner_fields or []) if not f.is_static
        }
        mutates_self = self._detect_self_mutation(body_toks, receiver_name, owner_field_names - declared_vars)

        if is_constructor and owner_type:
            return self._translate_constructor(
                sym,
                body_toks,
                ctx,
                indent,
                owner_type,
                owner_fields or [],
                declared_vars,
            )

        ret_mapped = self.map_type_fn(sym.return_type, self.type_ctx).rust_type
        unres: list[UnresolvedItem] = []
        lines = self._lower_block(
            body_toks,
            indent,
            declared_vars,
            sym,
            ctx,
            unres,
            ret_rust_type=ret_mapped,
            receiver_name=receiver_name,
            owner_field_names=owner_field_names,
        )
        return BodyTranslationResult(lines=lines, unresolved=unres, mutates_self=mutates_self)

    def _detect_self_mutation(
        self, toks: list[Token], receiver_name: str, unshadowed_fields: set[str] | None = None
    ) -> bool:
        n = len(toks)
        assign_ops = {"=", "+=", "-=", "*=", "/=", "%=", "++", "--"}
        for i in range(n - 3):
            if toks[i].value in ("this", receiver_name) and toks[i + 1].value in (".", "->"):
                if toks[i + 3].value in assign_ops:
                    return True
        if unshadowed_fields:
            for i in range(n - 1):
                if toks[i].kind == "IDENT" and toks[i].value in unshadowed_fields:
                    if i > 0 and toks[i - 1].value in (".", "->", "::"):
                        continue
                    if toks[i + 1].value in assign_ops:
                        return True
        return False

    def _translate_constructor(
        self,
        sym: SymbolRecord,
        body_toks: list[Token],
        ctx: ModuleGenerationContext,
        indent: str,
        owner_type: str,
        owner_fields: list[FieldSpec],
        declared_vars: set[str],
    ) -> BodyTranslationResult:
        stmts = self._split_top_level_statements(body_toks)
        field_names = {f.name for f in owner_fields if not f.is_static}
        assigned_fields: dict[str, str] = {}
        pre_lines: list[str] = []
        unres: list[UnresolvedItem] = []

        for st in stmts:
            if not st:
                continue
            eq_idx = next((idx for idx, t in enumerate(st) if t.value == "="), -1)
            if eq_idx != -1:
                lhs = st[:eq_idx]
                rhs = st[eq_idx + 1 :]
                field_target = ""
                if len(lhs) == 3 and lhs[0].value == "this" and lhs[1].value in (".", "->"):
                    field_target = lhs[2].value
                elif len(lhs) == 1 and lhs[0].value in field_names:
                    field_target = lhs[0].value
                if field_target:
                    assigned_fields[field_target] = self._lower_expr(
                        rhs, declared_vars, receiver_name="", target_is_string=self._is_string_field(field_target, owner_fields)
                    )
                    continue
            # Non-field statement inside constructor
            sub = self._lower_simple_stmt(st, indent, declared_vars, sym, ctx, unres, ret_rust_type="", receiver_name="")
            pre_lines.extend(sub)

        lines = pre_lines + self._build_struct_init(owner_type, owner_fields, assigned_fields, indent)
        return BodyTranslationResult(lines=lines, unresolved=unres)

    def _is_string_field(self, field_name: str, fields: list[FieldSpec]) -> bool:
        for f in fields:
            if f.name == field_name:
                return self.map_type_fn(f.type_annotation, self.type_ctx).rust_type == "String"
        return False

    def _build_struct_init(
        self,
        owner_type: str,
        owner_fields: list[FieldSpec],
        assigned_fields: dict[str, str],
        indent: str,
    ) -> list[str]:
        active = [f for f in owner_fields if not f.is_static]
        if not active:
            return [f"{indent}{owner_type} {{}}"]
        lines = [f"{indent}{owner_type} {{"]
        for fld in active:
            fn_r = sanitize_rust_ident(fld.name)[0]
            val = assigned_fields.get(fld.name, "Default::default()")
            lines.append(f"{indent}    {fn_r}: {val},")
        lines.append(f"{indent}}}")
        return lines

    def _split_top_level_statements(self, tokens: list[Token]) -> list[list[Token]]:
        stmts: list[list[Token]] = []
        cur: list[Token] = []
        depth = 0
        for t in tokens:
            if t.value in ("(", "[", "{"):
                depth += 1
            elif t.value in (")", "]", "}"):
                depth = max(0, depth - 1)
            if t.value == ";" and depth == 0:
                if cur:
                    stmts.append(cur)
                    cur = []
            else:
                cur.append(t)
        if cur:
            stmts.append(cur)
        return stmts

    def _lower_block(
        self,
        tokens: list[Token],
        indent: str,
        declared_vars: set[str],
        sym: SymbolRecord,
        ctx: ModuleGenerationContext,
        unres: list[UnresolvedItem],
        *,
        ret_rust_type: str,
        receiver_name: str,
        owner_field_names: set[str] | None = None,
    ) -> list[str]:
        out: list[str] = []
        i = 0
        n = len(tokens)
        fields_set = owner_field_names or set()

        while i < n:
            tok = tokens[i]
            if tok.value == ";":
                i += 1
                continue

            # Nested bare block { ... }
            if tok.value == "{":
                cb = find_matching_delim(tokens, i, "{", "}")
                if cb != -1:
                    out.append(f"{indent}{{")
                    out.extend(self._lower_block(
                        tokens[i + 1 : cb], indent + "    ", set(declared_vars),
                        sym, ctx, unres, ret_rust_type=ret_rust_type, receiver_name=receiver_name,
                        owner_field_names=fields_set,
                    ))
                    out.append(f"{indent}}}")
                    i = cb + 1
                    continue

            # if / else if / else
            if tok.kind == "IDENT" and tok.value == "if":
                lines_if, next_i = self._lower_if(
                    tokens, i, indent, declared_vars, sym, ctx, unres, ret_rust_type, receiver_name, fields_set
                )
                out.extend(lines_if)
                i = next_i
                continue

            # while (cond) { ... }
            if tok.kind == "IDENT" and tok.value == "while":
                lines_w, next_i = self._lower_while(
                    tokens, i, indent, declared_vars, sym, ctx, unres, ret_rust_type, receiver_name, fields_set
                )
                out.extend(lines_w)
                i = next_i
                continue

            # for (...) { ... } or Go for ... { ... }
            if tok.kind == "IDENT" and tok.value == "for":
                lines_f, next_i = self._lower_for(
                    tokens, i, indent, declared_vars, sym, ctx, unres, ret_rust_type, receiver_name, fields_set
                )
                out.extend(lines_f)
                i = next_i
                continue

            # switch (...) { ... }
            if tok.kind == "IDENT" and tok.value == "switch":
                lines_s, next_i = self._lower_switch(
                    tokens, i, indent, declared_vars, sym, ctx, unres, ret_rust_type, receiver_name, fields_set
                )
                out.extend(lines_s)
                i = next_i
                continue

            # Unsupported block construct like try/catch/do
            if tok.kind == "IDENT" and tok.value in ("try", "do"):
                j = i + 1
                while j < n and tokens[j].value != "{":
                    j += 1
                end_j = j
                if j < n and tokens[j].value == "{":
                    cb = find_matching_delim(tokens, j, "{", "}")
                    end_j = cb if cb != -1 else j
                raw = join_tokens(tokens[i : min(end_j + 1, n)]).replace("/*", "/ *").replace("*/", "* /")
                self._add_unres(
                    unres, sym, ctx, f"unsupported_{tok.value}",
                    f"`{tok.value}` block requires manual Rust Result/loop lowering", tok.line
                )
                out.append(f"{indent}/* UNRESOLVED {tok.value}: {raw} */")
                out.append(f'{indent}todo!("UNRESOLVED {tok.value} at {sym.file_path}:{tok.line}");')
                i = end_j + 1
                continue

            # Simple statement ending at ';' (or newline in Go when ';' omitted)
            stmt_end = self._find_stmt_end(tokens, i)
            stmt_toks = tokens[i:stmt_end]
            out.extend(self._lower_simple_stmt(
                stmt_toks, indent, declared_vars, sym, ctx, unres,
                ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=fields_set,
            ))
            i = stmt_end + 1 if (stmt_end < n and tokens[stmt_end].value == ";") else stmt_end

        return out

    def _find_stmt_end(self, tokens: list[Token], start: int) -> int:
        n = len(tokens)
        depth = 0
        first_line = tokens[start].line
        i = start
        while i < n:
            t = tokens[i]
            if self.dialect == "go" and depth == 0 and t.line > first_line:
                # Go implicit semicolon at newline unless previous token continues expression
                prev_val = tokens[i - 1].value if i > start else ""
                if prev_val not in ("+", "-", "*", "/", "%", "&&", "||", "=", ":=", ",", "("):
                    return i
            if t.value in ("(", "[", "{"):
                depth += 1
            elif t.value in (")", "]", "}"):
                if depth == 0:
                    return i
                depth -= 1
            elif t.value == ";" and depth == 0:
                return i
            i += 1
        return n

    def _extract_cond_and_body(
        self, tokens: list[Token], start_after_kw: int
    ) -> tuple[list[Token], int, int]:
        """Extract condition tokens and (open_brace, close_brace) for control structures."""
        n = len(tokens)
        i = start_after_kw
        if i < n and tokens[i].value == "(":
            cp = find_matching_delim(tokens, i, "(", ")")
            if cp != -1:
                cond = tokens[i + 1 : cp]
                j = cp + 1
                while j < n and tokens[j].value != "{":
                    j += 1
                if j < n and tokens[j].value == "{":
                    cb = find_matching_delim(tokens, j, "{", "}")
                    return cond, j, cb
        else:
            j = i
            while j < n and tokens[j].value != "{":
                j += 1
            if j < n and tokens[j].value == "{":
                cb = find_matching_delim(tokens, j, "{", "}")
                return tokens[i:j], j, cb
        return [], -1, -1

    def _lower_if(
        self,
        tokens: list[Token],
        i: int,
        indent: str,
        declared_vars: set[str],
        sym: SymbolRecord,
        ctx: ModuleGenerationContext,
        unres: list[UnresolvedItem],
        ret_rust_type: str,
        receiver_name: str,
        owner_field_names: set[str],
    ) -> tuple[list[str], int]:
        cond, ob, cb = self._extract_cond_and_body(tokens, i + 1)
        if ob == -1 or cb == -1:
            self._add_unres(unres, sym, ctx, "malformed_if", "Could not parse if statement", tokens[i].line)
            return [f'{indent}todo!("UNRESOLVED if at line {tokens[i].line}");'], i + 1

        cond_str = self._lower_expr(cond, declared_vars, receiver_name=receiver_name, owner_field_names=owner_field_names)
        lines = [f"{indent}if {cond_str} {{"]
        lines.extend(self._lower_block(
            tokens[ob + 1 : cb], indent + "    ", set(declared_vars),
            sym, ctx, unres, ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=owner_field_names,
        ))
        cur = cb + 1
        while cur < len(tokens) and tokens[cur].value == "else":
            if cur + 1 < len(tokens) and tokens[cur + 1].value == "if":
                e_cond, e_ob, e_cb = self._extract_cond_and_body(tokens, cur + 2)
                if e_ob != -1 and e_cb != -1:
                    e_cond_str = self._lower_expr(e_cond, declared_vars, receiver_name=receiver_name, owner_field_names=owner_field_names)
                    lines.append(f"{indent}}} else if {e_cond_str} {{")
                    lines.extend(self._lower_block(
                        tokens[e_ob + 1 : e_cb], indent + "    ", set(declared_vars),
                        sym, ctx, unres, ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=owner_field_names,
                    ))
                    cur = e_cb + 1
                    continue
            if cur + 1 < len(tokens) and tokens[cur + 1].value == "{":
                e_cb = find_matching_delim(tokens, cur + 1, "{", "}")
                if e_cb != -1:
                    lines.append(f"{indent}}} else {{")
                    lines.extend(self._lower_block(
                        tokens[cur + 2 : e_cb], indent + "    ", set(declared_vars),
                        sym, ctx, unres, ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=owner_field_names,
                    ))
                    cur = e_cb + 1
                    break
            break
        lines.append(f"{indent}}}")
        return lines, cur

    def _lower_while(
        self,
        tokens: list[Token],
        i: int,
        indent: str,
        declared_vars: set[str],
        sym: SymbolRecord,
        ctx: ModuleGenerationContext,
        unres: list[UnresolvedItem],
        ret_rust_type: str,
        receiver_name: str,
        owner_field_names: set[str],
    ) -> tuple[list[str], int]:
        cond, ob, cb = self._extract_cond_and_body(tokens, i + 1)
        if ob == -1 or cb == -1:
            self._add_unres(unres, sym, ctx, "malformed_while", "Could not parse while loop", tokens[i].line)
            return [f'{indent}todo!("UNRESOLVED while at line {tokens[i].line}");'], i + 1
        cond_str = self._lower_expr(cond, declared_vars, receiver_name=receiver_name, owner_field_names=owner_field_names) or "true"
        lines = [f"{indent}while {cond_str} {{"]
        lines.extend(self._lower_block(
            tokens[ob + 1 : cb], indent + "    ", set(declared_vars),
            sym, ctx, unres, ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=owner_field_names,
        ))
        lines.append(f"{indent}}}")
        return lines, cb + 1

    def _lower_for(
        self,
        tokens: list[Token],
        i: int,
        indent: str,
        declared_vars: set[str],
        sym: SymbolRecord,
        ctx: ModuleGenerationContext,
        unres: list[UnresolvedItem],
        ret_rust_type: str,
        receiver_name: str,
        owner_field_names: set[str],
    ) -> tuple[list[str], int]:
        hdr, ob, cb = self._extract_cond_and_body(tokens, i + 1)
        if ob == -1 or cb == -1:
            self._add_unres(unres, sym, ctx, "malformed_for", "Could not parse for loop", tokens[i].line)
            return [f'{indent}todo!("UNRESOLVED for at line {tokens[i].line}");'], i + 1

        body_toks = tokens[ob + 1 : cb]

        # 1. Go infinite `for { ... }` or Go while-style `for cond { ... }`
        if self.dialect == "go" and not any(t.value == ";" for t in hdr) and not any(t.value == "range" for t in hdr):
            if not hdr:
                lines = [f"{indent}loop {{"]
            else:
                cond_s = self._lower_expr(hdr, declared_vars, receiver_name=receiver_name, owner_field_names=owner_field_names)
                lines = [f"{indent}while {cond_s} {{"]
            lines.extend(self._lower_block(
                body_toks, indent + "    ", set(declared_vars),
                sym, ctx, unres, ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=owner_field_names,
            ))
            lines.append(f"{indent}}}")
            return lines, cb + 1

        # 2. Go `for idx, val := range expr { ... }`
        if self.dialect == "go" and any(t.value == "range" for t in hdr):
            r_pos = next(idx for idx, t in enumerate(hdr) if t.value == "range")
            lhs = hdr[:r_pos]
            rhs = hdr[r_pos + 1 :]
            iter_s = self._lower_expr(rhs, declared_vars, receiver_name=receiver_name, owner_field_names=owner_field_names)
            vars_only = [t.value for t in lhs if t.kind == "IDENT"]
            local_vars = set(declared_vars)
            local_vars.update(sanitize_rust_ident(v)[0] for v in vars_only if v != "_")
            if len(vars_only) == 2:
                v0 = "_" if vars_only[0] == "_" else sanitize_rust_ident(vars_only[0])[0]
                v1 = "_" if vars_only[1] == "_" else sanitize_rust_ident(vars_only[1])[0]
                lines = [f"{indent}for ({v0}, {v1}) in ({iter_s}).iter().enumerate() {{"]
            elif len(vars_only) == 1:
                v0 = "_" if vars_only[0] == "_" else sanitize_rust_ident(vars_only[0])[0]
                lines = [f"{indent}for {v0} in {iter_s} {{"]
            else:
                lines = [f"{indent}for _ in {iter_s} {{"]
            lines.extend(self._lower_block(
                body_toks, indent + "    ", local_vars,
                sym, ctx, unres, ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=owner_field_names,
            ))
            lines.append(f"{indent}}}")
            return lines, cb + 1

        # 3. Java/C++ range-for `for (Type item : items)`
        if self.dialect in ("java", "cpp") and not any(t.value == ";" for t in hdr) and any(t.value == ":" for t in hdr):
            c_pos = next(idx for idx, t in enumerate(hdr) if t.value == ":")
            lhs = hdr[:c_pos]
            rhs = hdr[c_pos + 1 :]
            var_name = sanitize_rust_ident(lhs[-1].value)[0] if lhs else "item"
            iter_s = self._lower_expr(rhs, declared_vars, receiver_name=receiver_name, owner_field_names=owner_field_names)
            local_vars = set(declared_vars)
            local_vars.add(var_name)
            lines = [f"{indent}for {var_name} in {iter_s} {{"]
            lines.extend(self._lower_block(
                body_toks, indent + "    ", local_vars,
                sym, ctx, unres, ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=owner_field_names,
            ))
            lines.append(f"{indent}}}")
            return lines, cb + 1

        # 4. Classic C/C++/Java/Go 3-clause `for (init; cond; step)`
        parts: list[list[Token]] = [[]]
        for t in hdr:
            if t.value == ";":
                parts.append([])
            else:
                parts[-1].append(t)
        if len(parts) == 3 and not any(t.value == "continue" for t in body_toks):
            init_toks, cond_toks, step_toks = parts
            local_vars = set(declared_vars)
            lines = [f"{indent}{{"]
            if init_toks:
                lines.extend(self._lower_simple_stmt(
                    init_toks, indent + "    ", local_vars, sym, ctx, unres,
                    ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=owner_field_names,
                ))
            cond_s = self._lower_expr(cond_toks, local_vars, receiver_name=receiver_name, owner_field_names=owner_field_names) or "true"
            lines.append(f"{indent}    while {cond_s} {{")
            lines.extend(self._lower_block(
                body_toks, indent + "        ", set(local_vars),
                sym, ctx, unres, ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=owner_field_names,
            ))
            if step_toks:
                lines.extend(self._lower_simple_stmt(
                    step_toks, indent + "        ", local_vars, sym, ctx, unres,
                    ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=owner_field_names,
                ))
            lines.append(f"{indent}    }}")
            lines.append(f"{indent}}}")
            return lines, cb + 1

        raw = join_tokens(hdr).replace("/*", "/ *").replace("*/", "* /")
        self._add_unres(unres, sym, ctx, "complex_for_loop", f"Complex for-loop `{raw}` requires manual Rust loop lowering", tokens[i].line)
        return [
            f"{indent}/* UNRESOLVED for ({raw}) */",
            f'{indent}todo!("UNRESOLVED for-loop at {sym.file_path}:{tokens[i].line}");',
        ], cb + 1

    def _lower_switch(
        self,
        tokens: list[Token],
        i: int,
        indent: str,
        declared_vars: set[str],
        sym: SymbolRecord,
        ctx: ModuleGenerationContext,
        unres: list[UnresolvedItem],
        ret_rust_type: str,
        receiver_name: str,
        owner_field_names: set[str],
    ) -> tuple[list[str], int]:
        cond, ob, cb = self._extract_cond_and_body(tokens, i + 1)
        if ob == -1 or cb == -1:
            self._add_unres(unres, sym, ctx, "malformed_switch", "Could not parse switch statement", tokens[i].line)
            return [f'{indent}todo!("UNRESOLVED switch at line {tokens[i].line}");'], i + 1

        expr_s = self._lower_expr(cond, declared_vars, receiver_name=receiver_name, owner_field_names=owner_field_names)
        inner = tokens[ob + 1 : cb]
        lines = [f"{indent}match {expr_s} {{"]
        # Split inner by case / default labels
        arms: list[tuple[str, list[Token]]] = []
        k = 0
        while k < len(inner):
            if inner[k].value in ("case", "default"):
                is_default = inner[k].value == "default"
                colon_idx = next((idx for idx in range(k + 1, len(inner)) if inner[idx].value == ":"), -1)
                if colon_idx == -1:
                    break
                pat = "_" if is_default else self._lower_expr(inner[k + 1 : colon_idx], declared_vars, receiver_name=receiver_name, owner_field_names=owner_field_names)
                m = colon_idx + 1
                while m < len(inner) and inner[m].value not in ("case", "default"):
                    m += 1
                arm_toks = inner[colon_idx + 1 : m]
                # Strip trailing `break;`
                if arm_toks and arm_toks[-1].value == ";":
                    arm_toks = arm_toks[:-1]
                if arm_toks and arm_toks[-1].value == "break":
                    arm_toks = arm_toks[:-1]
                arms.append((pat, arm_toks))
                k = m
            else:
                k += 1

        has_default = any(pat == "_" for pat, _ in arms)
        for pat, arm_toks in arms:
            lines.append(f"{indent}    {pat} => {{")
            lines.extend(self._lower_block(
                arm_toks, indent + "        ", set(declared_vars),
                sym, ctx, unres, ret_rust_type=ret_rust_type, receiver_name=receiver_name, owner_field_names=owner_field_names,
            ))
            lines.append(f"{indent}    }}")
        if not has_default:
            lines.append(f"{indent}    _ => {{}}")
        lines.append(f"{indent}}}")
        return lines, cb + 1

    def _lower_simple_stmt(
        self,
        st: list[Token],
        indent: str,
        declared_vars: set[str],
        sym: SymbolRecord,
        ctx: ModuleGenerationContext,
        unres: list[UnresolvedItem],
        *,
        ret_rust_type: str,
        receiver_name: str,
        owner_field_names: set[str] | None = None,
    ) -> list[str]:
        fields_set = owner_field_names or set()
        if not st:
            return []

        first = st[0]
        # return ...
        if first.kind == "IDENT" and first.value == "return":
            expr_toks = st[1:]
            if not expr_toks:
                if ret_rust_type.startswith("Result<(),"):
                    return [f"{indent}return Ok(());"]
                return [f"{indent}return;"]
            if sym.name == "main" and len(expr_toks) == 1 and expr_toks[0].value == "0":
                return []
            if self.dialect == "go" and ret_rust_type.startswith("Result<"):
                parts = self._split_top_level_commas(expr_toks)
                if len(parts) == 2:
                    ok_is_str = ret_rust_type.startswith("Result<String,")
                    val_s = self._lower_expr(
                        parts[0], declared_vars, receiver_name=receiver_name,
                        target_is_string=ok_is_str, owner_field_names=fields_set,
                    )
                    err_s = join_tokens(parts[1]).strip()
                    if err_s == "nil":
                        return [f"{indent}return Ok({val_s});"]
                    err_expr = self._lower_expr(
                        parts[1], declared_vars, receiver_name=receiver_name,
                        target_is_string=True, owner_field_names=fields_set,
                    )
                    return [f"{indent}return Err({err_expr});"]
                if len(expr_toks) == 1 and expr_toks[0].value == "nil" and ret_rust_type.startswith("Result<(),"):
                    return [f"{indent}return Ok(());"]
            expr_s = self._lower_expr(
                expr_toks,
                declared_vars,
                receiver_name=receiver_name,
                target_is_string=(ret_rust_type == "String"),
                owner_field_names=fields_set,
            )
            return [f"{indent}return {expr_s};"]

        if first.kind == "IDENT" and first.value in ("break", "continue"):
            return [f"{indent}{first.value};"]

        if len(st) == 2 and st[1].value in ("++", "--"):
            op = "+=" if st[1].value == "++" else "-="
            v = self._lower_expr([st[0]], declared_vars, receiver_name=receiver_name, owner_field_names=fields_set)
            return [f"{indent}{v} {op} 1;"]
        if len(st) == 2 and st[0].value in ("++", "--"):
            op = "+=" if st[0].value == "++" else "-="
            v = self._lower_expr([st[1]], declared_vars, receiver_name=receiver_name, owner_field_names=fields_set)
            return [f"{indent}{v} {op} 1;"]

        print_line = self._try_lower_print(st, indent, declared_vars, receiver_name, fields_set)
        if print_line is not None:
            return [print_line]

        if self.dialect == "go":
            col_eq = next((idx for idx, t in enumerate(st) if t.value == ":="), -1)
            if col_eq == 1 and st[0].kind == "IDENT":
                vname = sanitize_rust_ident(st[0].value)[0]
                declared_vars.add(vname)
                rhs = self._lower_expr(st[2:], declared_vars, receiver_name=receiver_name, owner_field_names=fields_set)
                return [f"{indent}let mut {vname} = {rhs};"]
            if first.value == "var" and len(st) >= 3 and st[1].kind == "IDENT":
                vname = sanitize_rust_ident(st[1].value)[0]
                declared_vars.add(vname)
                eq_idx = next((idx for idx, t in enumerate(st) if t.value == "="), -1)
                if eq_idx != -1:
                    ty = self.map_type_fn(join_tokens(st[2:eq_idx]), self.type_ctx).rust_type
                    rhs = self._lower_expr(st[eq_idx + 1 :], declared_vars, receiver_name=receiver_name, target_is_string=(ty == "String"), owner_field_names=fields_set)
                    return [f"{indent}let mut {vname}: {ty} = {rhs};"]
                ty = self.map_type_fn(join_tokens(st[2:]), self.type_ctx).rust_type
                return [f"{indent}let mut {vname}: {ty} = Default::default();"]

        eq_idx = next((idx for idx, t in enumerate(st) if t.value in ("=", "+=", "-=", "*=", "/=", "%=")), -1)
        if eq_idx != -1 and st[eq_idx].value == "=":
            lhs = st[:eq_idx]
            rhs = st[eq_idx + 1 :]
            cleaned_lhs = [t for t in lhs if t.value not in ("const", "final", "static", "volatile")]
            if (
                len(cleaned_lhs) >= 2
                and cleaned_lhs[-1].kind == "IDENT"
                and "." not in [t.value for t in cleaned_lhs]
                and "->" not in [t.value for t in cleaned_lhs]
                and "[" not in [t.value for t in cleaned_lhs]
                and cleaned_lhs[-2].value != "::"
            ):
                var_name = sanitize_rust_ident(cleaned_lhs[-1].value)[0]
                raw_type = join_tokens(cleaned_lhs[:-1])
                if raw_type in ("auto", "var"):
                    rhs_s = self._lower_expr(rhs, declared_vars, receiver_name=receiver_name, owner_field_names=fields_set)
                    declared_vars.add(var_name)
                    return [f"{indent}let mut {var_name} = {rhs_s};"]
                rust_ty = self.map_type_fn(raw_type, self.type_ctx).rust_type
                rhs_s = self._lower_expr(
                    rhs, declared_vars, receiver_name=receiver_name, target_is_string=(rust_ty == "String"), owner_field_names=fields_set
                )
                declared_vars.add(var_name)
                return [f"{indent}let mut {var_name}: {rust_ty} = {rhs_s};"]
        elif eq_idx == -1:
            cleaned_lhs = [t for t in st if t.value not in ("const", "final", "static", "volatile")]
            if len(cleaned_lhs) >= 2 and cleaned_lhs[-1].kind == "IDENT" and "(" not in [t.value for t in cleaned_lhs]:
                var_name = sanitize_rust_ident(cleaned_lhs[-1].value)[0]
                rust_ty = self.map_type_fn(join_tokens(cleaned_lhs[:-1]), self.type_ctx).rust_type
                declared_vars.add(var_name)
                return [f"{indent}let mut {var_name}: {rust_ty} = Default::default();"]

        if any(t.value in ("throw", "goto", "delete") for t in st):
            raw = join_tokens(st).replace("/*", "/ *").replace("*/", "* /")
            self._add_unres(unres, sym, ctx, "unsupported_stmt", f"Statement `{raw}` requires manual Rust translation", first.line)
            return [
                f"{indent}/* UNRESOLVED statement: {raw} */",
                f'{indent}todo!("UNRESOLVED statement at {sym.file_path}:{first.line}");',
            ]

        expr_s = self._lower_expr(st, declared_vars, receiver_name=receiver_name, owner_field_names=fields_set)
        return [f"{indent}{expr_s};"]

    def _try_lower_print(
        self,
        st: list[Token],
        indent: str,
        declared_vars: set[str],
        receiver_name: str,
        owner_field_names: set[str],
    ) -> str | None:
        raw = join_tokens(st)
        for prefix in ("System.out.println", "System.out.print", "fmt.Println", "fmt.Printf", "printf"):
            if raw.startswith(prefix) and len(st) >= 3:
                open_p = next((idx for idx, t in enumerate(st) if t.value == "("), -1)
                if open_p != -1:
                    cp = find_matching_delim(st, open_p, "(", ")")
                    if cp == len(st) - 1:
                        args = self._split_top_level_commas(st[open_p + 1 : cp])
                        if prefix in ("printf", "fmt.Printf") and args:
                            fmt_lit = join_tokens(args[0])
                            if fmt_lit.startswith('"') and fmt_lit.endswith('"'):
                                fmt_clean = re.sub(r"%(?:[-+#0 ]*\d*(?:\.\d+)?(?:ll|l|z)?[diuoxXfFeEgGcsp])", "{}", fmt_lit)
                                macro = "print!" if (prefix == "fmt.Printf" or "\\n" not in fmt_clean) else "println!"
                                if macro == "println!":
                                    fmt_clean = fmt_clean.replace('\\n"', '"')
                                rest = ", ".join(
                                    self._lower_expr(a, declared_vars, receiver_name=receiver_name, owner_field_names=owner_field_names)
                                    for a in args[1:]
                                )
                                return f"{indent}{macro}({fmt_clean}" + (f", {rest}" if rest else "") + ");"
                        else:
                            macro = "print!" if prefix == "System.out.print" else "println!"
                            if not args:
                                return f"{indent}{macro}();"
                            fmt = " ".join(["{}"] * len(args))
                            vals = ", ".join(
                                self._lower_expr(a, declared_vars, receiver_name=receiver_name, owner_field_names=owner_field_names)
                                for a in args
                            )
                            return f'{indent}{macro}("{fmt}", {vals});'
        return None

    def _split_top_level_commas(self, tokens: list[Token]) -> list[list[Token]]:
        if not tokens:
            return []
        parts: list[list[Token]] = [[]]
        depth = 0
        for t in tokens:
            if t.value in ("(", "[", "{"):
                depth += 1
            elif t.value in (")", "]", "}"):
                depth = max(0, depth - 1)
            if t.value == "," and depth == 0:
                parts.append([])
            else:
                parts[-1].append(t)
        return [p for p in parts if p]

    def _lower_expr(
        self,
        tokens: list[Token],
        declared_vars: set[str],
        *,
        receiver_name: str = "",
        target_is_string: bool = False,
        owner_field_names: set[str] | None = None,
    ) -> str:
        if not tokens:
            return ""
        fields_set = owner_field_names or set()
        # Handle Java/Go string concatenation `a + b` when target_is_string or contains a string literal
        if self.dialect in ("java", "go") and (target_is_string or any(t.kind == "STRING" for t in tokens)) and any(t.value == "+" for t in tokens):
            add_parts: list[list[Token]] = [[]]
            depth = 0
            for t in tokens:
                if t.value in ("(", "[", "{"):
                    depth += 1
                elif t.value in (")", "]", "}"):
                    depth = max(0, depth - 1)
                if t.value == "+" and depth == 0:
                    add_parts.append([])
                else:
                    add_parts[-1].append(t)
            if len(add_parts) > 1:
                placeholders = "{}" * len(add_parts)
                args_s = ", ".join(
                    self._lower_expr(p, declared_vars, receiver_name=receiver_name, owner_field_names=fields_set)
                    for p in add_parts
                )
                return f'format!("{placeholders}", {args_s})'

        mapped: list[str] = []
        i = 0
        n = len(tokens)
        while i < n:
            t = tokens[i]
            if t.value in ("this", receiver_name) and i + 1 < n and tokens[i + 1].value in ("->", "."):
                mapped.append("self.")
                i += 2
                continue
            if t.value == "->":
                mapped.append(".")
                i += 1
                continue
            if t.value in ("nullptr", "NULL", "null"):
                mapped.append("None")
                i += 1
                continue
            if t.kind == "STRING" and target_is_string and n == 1:
                lit = t.value
                if lit.startswith("`") and lit.endswith("`"):
                    lit = '"' + lit[1:-1].replace('"', '\\"') + '"'
                mapped.append(f"{lit}.to_string()")
                i += 1
                continue
            if t.kind == "STRING" and t.value.startswith("`") and t.value.endswith("`"):
                lit = '"' + t.value[1:-1].replace("\\", "\\\\").replace('"', '\\"') + '"'
                mapped.append(lit)
                i += 1
                continue
            if t.kind == "IDENT":
                if t.value in ("true", "false"):
                    mapped.append(t.value)
                elif i > 0 and tokens[i - 1].value in (".", "->", "::"):
                    mapped.append(sanitize_rust_ident(t.value)[0])
                elif t.value in declared_vars:
                    mapped.append(sanitize_rust_ident(t.value)[0])
                elif t.value in fields_set and not (i + 1 < n and tokens[i + 1].value == "("):
                    mapped.append(f"self.{sanitize_rust_ident(t.value)[0]}")
                else:
                    mapped.append(t.value)
                i += 1
                continue
            mapped.append(t.value)
            i += 1

        # Reconstruct cleanly without breaking spacing around operators
        out: list[str] = []
        no_space_before = {"(", ")", "[", "]", ";", ",", ".", "::", "->"}
        no_space_after = {"(", "[", ".", "::", "->", "!", "self."}
        for idx, tok_s in enumerate(mapped):
            if idx > 0:
                prev_s = mapped[idx - 1]
                if tok_s not in no_space_before and prev_s not in no_space_after:
                    out.append(" ")
            out.append(tok_s)
        return "".join(out)

    def _add_unres(
        self,
        unres: list[UnresolvedItem],
        sym: SymbolRecord,
        ctx: ModuleGenerationContext,
        category: str,
        reason: str,
        line: int,
    ) -> None:
        unres.append(UnresolvedItem(
            item_id=f"{sym.symbol_id}::{category}_{line}_{len(unres) + 1}",
            file_path=sym.file_path,
            symbol_id=sym.symbol_id,
            category=category,
            severity="medium",
            source_construct=sym.signature,
            reason=reason,
            suggested_strategy=f"Review /* UNRESOLVED */ block in {ctx.rust_path} and finish Rust semantics",
            rust_location=f"{ctx.rust_path}::{sym.name}",
            line_number=line,
        ))
