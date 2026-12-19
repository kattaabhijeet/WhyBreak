"""Python AST extractor for imports, definitions, and name references."""

from __future__ import annotations

import ast

from whybreak.models import FileFacts, ImportRef, Symbol


class _PythonFactVisitor(ast.NodeVisitor):
    """Single-pass AST visitor collecting imports, nested symbols, and references."""

    def __init__(self, file_path: str) -> None:
        self.file_path = file_path
        self.imports: list[ImportRef] = []
        self.symbols: list[Symbol] = []
        self.references: set[str] = set()
        self._scope: list[str] = []
        self._in_class: list[bool] = []

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports.append(ImportRef(module=alias.name, names=(), level=0))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        names = tuple(alias.name for alias in node.names)
        self.imports.append(ImportRef(module=node.module, names=names, level=node.level))
        for name in names:
            if name != "*":
                self.references.add(name)

    def _record_definition(
        self,
        node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
        kind: str,
    ) -> None:
        start_line = min(
            [node.lineno, *(dec.lineno for dec in node.decorator_list)],
        )
        end_line = getattr(node, "end_lineno", None) or node.lineno
        qualname = ".".join([*self._scope, node.name])
        self.symbols.append(
            Symbol(
                name=node.name,
                qualname=qualname,
                kind=kind,
                file_path=self.file_path,
                start_line=start_line,
                end_line=end_line,
            )
        )

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._record_definition(node, "class")
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw)

        self._scope.append(node.name)
        self._in_class.append(True)
        for stmt in node.body:
            self.visit(stmt)
        self._in_class.pop()
        self._scope.pop()

    def _visit_func(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        default_kind: str,
    ) -> None:
        in_class_directly = bool(self._in_class and self._in_class[-1])
        kind = "method" if in_class_directly else default_kind
        self._record_definition(node, kind)

        for dec in node.decorator_list:
            self.visit(dec)
        for arg_default in node.args.defaults:
            self.visit(arg_default)
        for kw_default in node.args.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)
        for arg in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ):
            if arg.annotation is not None:
                self.visit(arg.annotation)
        if node.args.vararg and node.args.vararg.annotation is not None:
            self.visit(node.args.vararg.annotation)
        if node.args.kwarg and node.args.kwarg.annotation is not None:
            self.visit(node.args.kwarg.annotation)
        if node.returns is not None:
            self.visit(node.returns)

        self._scope.append(node.name)
        self._in_class.append(False)
        for stmt in node.body:
            self.visit(stmt)
        self._in_class.pop()
        self._scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node, "function")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node, "async_function")

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Load, ast.Del)):
            self.references.add(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.references.add(node.attr)
        self.visit(node.value)

    def visit_Call(self, node: ast.Call) -> None:
        self.visit(node.func)
        for arg in node.args:
            self.visit(arg)
        for kw in node.keywords:
            self.visit(kw.value)


def analyze_python(file_path: str, source: str) -> FileFacts:
    """Parse Python source into FileFacts; marks parse_ok=False on syntax errors."""
    try:
        tree = ast.parse(source, filename=file_path)
    except (SyntaxError, ValueError):
        return FileFacts(
            file_path=file_path,
            language="python",
            imports=(),
            symbols=(),
            references=(),
            parse_ok=False,
        )

    visitor = _PythonFactVisitor(file_path)
    visitor.visit(tree)
    return FileFacts(
        file_path=file_path,
        language="python",
        imports=tuple(visitor.imports),
        symbols=tuple(visitor.symbols),
        references=tuple(sorted(visitor.references)),
        parse_ok=True,
    )

