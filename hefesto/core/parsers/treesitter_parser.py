"""Universal parser using TreeSitter."""

import logging
from pathlib import Path
from typing import Any, Callable, Optional

from hefesto.core.ast.generic_ast import GenericAST, GenericNode, NodeType
from hefesto.core.parsers.base_parser import CodeParser

logger = logging.getLogger(__name__)

# Try pre-built grammar packs (preferred → legacy → manual build)
USE_PREBUILT = False
# Annotated so that the typed get_parser of tree-sitter-language-pack can be
# imported into it: without the annotation mypy infers the type from None and
# rejects the import when the pack is installed.
get_ts_parser: Optional[Callable[[str], Any]] = None

try:
    from tree_sitter_language_pack import get_parser as get_ts_parser  # type: ignore[no-redef]

    USE_PREBUILT = True
except ImportError:
    try:
        from tree_sitter_languages import get_parser as get_ts_parser  # type: ignore[no-redef]

        USE_PREBUILT = True
    except ImportError:
        pass

_FUNCTION_EXPRESSIONS = frozenset({"arrow_function", "function_expression", "function"})
_ANONYMOUS_CAPABLE = _FUNCTION_EXPRESSIONS | {"function_declaration", "method_definition"}
_IDENTIFIER_PARENTS = frozenset({"variable_declarator", "assignment_expression"})
_PROPERTY_PARENTS = frozenset({"pair", "property", "property_assignment"})
_PROPERTY_KEY_TYPES = frozenset({"property_identifier", "identifier", "string"})
_PARAMETERIZED_NODES = _ANONYMOUS_CAPABLE | {"method_declaration", "function_item"}
_PARAMETER_LIST_TYPES = frozenset({"formal_parameters", "parameters", "parameter_list"})
# C/C++: the name and parameters of a function_definition sit in its
# declarator chain (pointer_declarator -> function_declarator -> identifier).
_C_FAMILY = frozenset({"c", "cpp"})
_C_DECLARATOR_NAMES = frozenset(
    {
        "identifier",
        "field_identifier",
        "qualified_identifier",
        "destructor_name",
        "operator_name",
    }
)
_C_RECOVERED_DECLARATIONS = frozenset(
    {
        "function_definition",
        "declaration",
        "type_definition",
        "struct_specifier",
        "class_specifier",
        "union_specifier",
        "enum_specifier",
        "namespace_definition",
        "template_declaration",
        "preproc_def",
        "preproc_function_def",
        "preproc_include",
    }
)
_C_FAMILY_TYPES = {
    "function_definition": NodeType.FUNCTION,
    "struct_specifier": NodeType.CLASS,
    "union_specifier": NodeType.CLASS,
    "enum_specifier": NodeType.CLASS,
    "class_specifier": NodeType.CLASS,
    "if_statement": NodeType.CONDITIONAL,
    "switch_statement": NodeType.CONDITIONAL,
    "for_statement": NodeType.LOOP,
    "for_range_loop": NodeType.LOOP,
    "while_statement": NodeType.LOOP,
    "do_statement": NodeType.LOOP,
    "call_expression": NodeType.CALL,
    "return_statement": NodeType.RETURN,
    "preproc_include": NodeType.IMPORT,
    "try_statement": NodeType.TRY,
    "catch_clause": NodeType.CATCH,
    "throw_expression": NodeType.THROW,
}
_PARAMETER_TYPES = frozenset(
    {
        "identifier",
        "required_parameter",
        "optional_parameter",
        "rest_parameter",
        "parameter",
        "simple_parameter",
        "typed_parameter",
        "default_parameter",
        "formal_parameter",
        "spread_element",
    }
)
# Symbol names inside build/languages.so. ``.ts`` uses ``typescript`` so
# ``<T>expr`` stays a type assertion. ``.tsx`` loads ``tsx`` separately.
_MANUAL_GRAMMARS = {
    "typescript": "typescript",
    "javascript": "javascript",
    "java": "java",
    "go": "go",
    "rust": "rust",
    "c_sharp": "c_sharp",
    "c": "c",
    "cpp": "cpp",
}
_SO_LIBS: dict = {}


def _languages_so() -> Path:
    """Shared library written by ``build_grammars.py``."""
    return Path(__file__).resolve().parents[3] / "build" / "languages.so"


def _bind_parser_language(parser, language):
    """Attach ``language`` on tree-sitter 0.21 (``set_language``) and 0.22+."""
    if hasattr(parser, "set_language"):
        parser.set_language(language)
        return parser
    parser.language = language
    return parser


def _capsule_for(pointer: int):
    """Wrap a ``TSLanguage *`` the way current grammar packages do."""
    import ctypes

    new = ctypes.pythonapi.PyCapsule_New
    new.restype = ctypes.py_object
    new.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p)
    return new(pointer, b"tree_sitter.Language", None)


def _so_symbol(path: Path, grammar_name: str) -> int:
    """``tree_sitter_<grammar>`` from ``languages.so``. The library stays loaded."""
    import ctypes

    key = str(path)
    lib = _SO_LIBS.get(key)
    if lib is None:
        lib = ctypes.CDLL(key)
        _SO_LIBS[key] = lib
    func = getattr(lib, f"tree_sitter_{grammar_name}")
    func.restype = ctypes.c_void_p
    return int(func() or 0)


def _language_from_so(path: Path, grammar_name: str):
    """One grammar from ``languages.so``, on the old path/name API or the new one."""
    from tree_sitter import Language

    if hasattr(Language, "build_library"):
        # tree-sitter < 0.22: Language(path, name). Current stubs only model
        # Language(capsule), so the two-argument form is invisible to mypy.
        return Language(str(path), grammar_name)  # type: ignore[call-overload]
    pointer = _so_symbol(path, grammar_name)
    if not pointer:
        raise OSError(f"{grammar_name} is not in {path}")
    return Language(_capsule_for(pointer))


def _manual_parser(grammar_name: str):
    """Parser for one grammar inside ``build/languages.so``."""
    from tree_sitter import Parser

    language = _language_from_so(_languages_so(), grammar_name)
    return _bind_parser_language(Parser(), language)


class TreeSitterParser(CodeParser):
    """Universal parser using TreeSitter."""

    # Map our language names to tree-sitter-languages names
    LANG_MAP = {
        "typescript": "typescript",
        "javascript": "javascript",
        "java": "java",
        "go": "go",
        "rust": "rust",
        "c_sharp": "csharp",  # tree-sitter-language-pack manifest uses 'csharp'
        "c": "c",
        "cpp": "cpp",
    }

    def __init__(self, language: str):
        # Stays a string on both the prebuilt path and the languages.so path.
        # Grammar choice uses ``_language_name`` plus the file suffix.
        self._language_name = language
        self.language = language
        self._extra_parsers: dict = {}

        if USE_PREBUILT:
            ts_lang = self.LANG_MAP.get(language, language)
            self.parser = get_ts_parser(ts_lang)  # type: ignore[misc]
            return
        grammar_name = _MANUAL_GRAMMARS.get(language, language)
        self.parser = _manual_parser(grammar_name)

    def _wants_tsx(self, file_path: str) -> bool:
        """``.tsx`` only. A ``.ts`` file keeps the typescript grammar."""
        return self._language_name == "typescript" and Path(file_path).suffix.lower() == ".tsx"

    def _tsx_parser(self):
        """The ``tsx`` grammar, from the pack or from ``languages.so``."""
        if USE_PREBUILT:
            return get_ts_parser("tsx")  # type: ignore[misc]
        return _manual_parser("tsx")

    def _parser_for(self, file_path: str):
        """Grammar for this file.

        ``.tsx`` uses the ``tsx`` grammar. ``.ts`` stays on ``typescript``:
        the ``tsx`` grammar rejects TypeScript ``<T>expr`` casts. Other
        languages keep the parser built in ``__init__``. The same split
        applies when the prebuilt pack is missing and ``languages.so`` is used.
        """
        if not self._wants_tsx(file_path):
            return self.parser
        extra = self._extra_parsers.get("tsx")
        if extra is None:
            extra = self._tsx_parser()
            self._extra_parsers["tsx"] = extra
        return extra

    def parse(self, code: str, file_path: str) -> GenericAST:
        """Parse code using TreeSitter."""
        # tree-sitter offsets are byte offsets into this buffer: encode once and
        # slice bytes, never the decoded str (a BOM or accented text shifts it).
        data = code.encode("utf8")
        tree = self._parser_for(file_path).parse(data)
        root = self._convert_treesitter_to_generic(tree.root_node, data, parent=None)
        ast = GenericAST(root, self.language, code)
        if self.language in _C_FAMILY:
            ast.unparseable = self._is_unparseable(tree.root_node)
        return ast

    @staticmethod
    def _is_unparseable(root) -> bool:
        """True when the file has parse errors and the grammar recovered no declaration.

        A partial tree (macros the grammar cannot read, with functions,
        declarations or types still recovered somewhere, even inside ERROR
        nodes) is not unparseable; it is analyzed as it is.
        """
        if not root.has_error:
            return False
        stack = [root]
        while stack:
            node = stack.pop()
            if node.type in _C_RECOVERED_DECLARATIONS:
                return False
            stack.extend(node.children)
        return True

    def supports_language(self, language: str) -> bool:
        return language in self.LANG_MAP

    @staticmethod
    def _node_text(node, source: bytes) -> str:
        """Source text of ``node``: slice the UTF-8 bytes, then decode."""
        return source[node.start_byte : node.end_byte].decode("utf8", errors="replace")

    def _convert_treesitter_to_generic(self, node, source: bytes, parent=None) -> GenericNode:
        """Convert TreeSitter node to GenericNode."""
        node_type = self._map_node_type(node.type, self.language)
        if (
            node_type == NodeType.FUNCTION
            and node.type == "function_definition"
            and self.language in _C_FAMILY
            and self._c_function_declarator(node) is None
        ):
            # ``FMT_BEGIN_NAMESPACE namespace detail { ... }``: a macro the
            # grammar reads as a return type, not a function.
            node_type = NodeType.UNKNOWN

        children = []
        for child in node.children:
            children.append(self._convert_treesitter_to_generic(child, source, parent=node))

        # Extract name with parent context for arrow functions
        name = self._extract_name(node, source, parent)

        # Extract parameter count for functions
        param_count = self._extract_parameter_count(node, source)

        return GenericNode(
            type=node_type,
            name=name,
            line_start=node.start_point[0] + 1,
            line_end=node.end_point[0] + 1,
            column_start=node.start_point[1],
            column_end=node.end_point[1],
            text=self._node_text(node, source) if node.start_byte < len(source) else "",
            children=children,
            metadata={
                "treesitter_type": node.type,
                "language": self.language,
                "param_count": param_count,
                "named": node.is_named,
            },
        )

    def _map_node_type(self, ts_type: str, language: str) -> NodeType:
        """Map TreeSitter node type to NodeType."""
        if language in ["typescript", "javascript"]:
            mapping = {
                "function_declaration": NodeType.FUNCTION,
                "arrow_function": NodeType.FUNCTION,
                "function": NodeType.FUNCTION,
                "function_expression": NodeType.FUNCTION,
                "method_definition": NodeType.METHOD,
                "class_declaration": NodeType.CLASS,
                "if_statement": NodeType.CONDITIONAL,
                "switch_statement": NodeType.CONDITIONAL,
                "ternary_expression": NodeType.CONDITIONAL,
                "conditional_expression": NodeType.CONDITIONAL,
                "for_statement": NodeType.LOOP,
                "for_in_statement": NodeType.LOOP,
                "while_statement": NodeType.LOOP,
                "do_statement": NodeType.LOOP,
                "call_expression": NodeType.CALL,
                "return_statement": NodeType.RETURN,
                "import_statement": NodeType.IMPORT,
                "variable_declaration": NodeType.VARIABLE,
                "lexical_declaration": NodeType.VARIABLE,
                "try_statement": NodeType.TRY,
                "catch_clause": NodeType.CATCH,
                "throw_statement": NodeType.THROW,
            }
            return mapping.get(ts_type, NodeType.UNKNOWN)

        elif language == "java":
            mapping = {
                "method_declaration": NodeType.METHOD,
                "class_declaration": NodeType.CLASS,
                "if_statement": NodeType.CONDITIONAL,
                "switch_expression": NodeType.CONDITIONAL,
                "for_statement": NodeType.LOOP,
                "enhanced_for_statement": NodeType.LOOP,
                "while_statement": NodeType.LOOP,
                "do_statement": NodeType.LOOP,
                "method_invocation": NodeType.CALL,
                "return_statement": NodeType.RETURN,
                "import_declaration": NodeType.IMPORT,
                "try_statement": NodeType.TRY,
                "catch_clause": NodeType.CATCH,
                "throw_statement": NodeType.THROW,
            }
            return mapping.get(ts_type, NodeType.UNKNOWN)

        elif language == "go":
            mapping = {
                "function_declaration": NodeType.FUNCTION,
                "method_declaration": NodeType.METHOD,
                "type_declaration": NodeType.CLASS,
                "if_statement": NodeType.CONDITIONAL,
                "switch_statement": NodeType.CONDITIONAL,
                "for_statement": NodeType.LOOP,
                "call_expression": NodeType.CALL,
                "return_statement": NodeType.RETURN,
                "import_declaration": NodeType.IMPORT,
            }
            return mapping.get(ts_type, NodeType.UNKNOWN)

        elif language == "rust":
            mapping = {
                "function_item": NodeType.FUNCTION,
                "impl_item": NodeType.CLASS,
                "struct_item": NodeType.CLASS,
                "enum_item": NodeType.CLASS,
                "if_expression": NodeType.CONDITIONAL,
                "match_expression": NodeType.CONDITIONAL,
                "for_expression": NodeType.LOOP,
                "while_expression": NodeType.LOOP,
                "loop_expression": NodeType.LOOP,
                "call_expression": NodeType.CALL,
                "return_expression": NodeType.RETURN,
                "use_declaration": NodeType.IMPORT,
            }
            return mapping.get(ts_type, NodeType.UNKNOWN)

        elif language in _C_FAMILY:
            return _C_FAMILY_TYPES.get(ts_type, NodeType.UNKNOWN)

        elif language == "c_sharp":
            mapping = {
                "method_declaration": NodeType.METHOD,
                "class_declaration": NodeType.CLASS,
                "struct_declaration": NodeType.CLASS,
                "if_statement": NodeType.CONDITIONAL,
                "switch_statement": NodeType.CONDITIONAL,
                "for_statement": NodeType.LOOP,
                "foreach_statement": NodeType.LOOP,
                "while_statement": NodeType.LOOP,
                "do_statement": NodeType.LOOP,
                "invocation_expression": NodeType.CALL,
                "return_statement": NodeType.RETURN,
                "using_directive": NodeType.IMPORT,
                "try_statement": NodeType.TRY,
                "catch_clause": NodeType.CATCH,
                "throw_statement": NodeType.THROW,
            }
            return mapping.get(ts_type, NodeType.UNKNOWN)

        return NodeType.UNKNOWN

    @classmethod
    def _first_child_text(cls, node, source: bytes, types) -> Optional[str]:
        """Return the text of the first child whose type is in ``types``."""
        for child in node.children:
            if child.type in types:
                return cls._node_text(child, source)
        return None

    @classmethod
    def _field_name_text(cls, node, source: bytes) -> Optional[str]:
        """Text of the node's ``name`` field when it is a plain identifier."""
        field = node.child_by_field_name("name")
        if field is None or not field.type.endswith("identifier"):
            return None
        return cls._node_text(field, source)

    @classmethod
    def _c_function_declarator(cls, node):
        """The ``function_declarator`` of a C/C++ ``function_definition``, or None."""
        target = node.child_by_field_name("declarator")
        while target is not None and target.type != "function_declarator":
            target = target.child_by_field_name("declarator")
        return target

    @classmethod
    def _c_function_name(cls, node, source: bytes) -> Optional[str]:
        """``alloc_buf``, ``Widget::size``, ``Widget::~Widget`` or ``operator+``."""
        func = cls._c_function_declarator(node)
        target = None if func is None else func.child_by_field_name("declarator")
        if target is None or target.type not in _C_DECLARATOR_NAMES:
            return None
        return cls._node_text(target, source)

    @classmethod
    def _type_block_name(cls, node, source: bytes) -> Optional[str]:
        """Name of the type a Rust ``impl`` block or Go ``type`` declaration declares.

        Rust: ``impl<T> Tr for Vec<T>`` -> ``Vec``; ``impl a::B`` -> ``B``.
        Go: ``type Server struct{}`` -> ``Server``; a grouped ``type ( ... )`` is named
        only when it holds a single spec. With several specs it stays unnamed, so one
        type's findings are never reported under another type's name.
        """
        if node.type == "impl_item":
            target = node.child_by_field_name("type")
            while target is not None and target.type != "type_identifier":
                inner = target.child_by_field_name("type")
                target = inner if inner is not None else target.child_by_field_name("name")
            return None if target is None else cls._node_text(target, source)
        if node.type == "type_declaration":
            specs = [s for s in node.named_children if s.type in ("type_spec", "type_alias")]
            if len(specs) == 1:
                return cls._field_name_text(specs[0], source)
        return None

    def _name_from_parent(self, parent, source: bytes) -> Optional[str]:
        """Infer a function expression's name from its parent context."""
        if parent.type in _IDENTIFIER_PARENTS:
            # const NAME = () => {}  /  NAME = () => {}
            return self._first_child_text(parent, source, ("identifier",))
        if parent.type in _PROPERTY_PARENTS:
            # { NAME: () => {} }; quotes are removed from string keys
            name = self._first_child_text(parent, source, _PROPERTY_KEY_TYPES)
            return None if name is None else name.strip("'\"")
        return None

    def _extract_name(self, node, source: bytes, parent=None) -> Optional[str]:
        """
        Extract name from node with smart inference for arrow functions.

        C and C++ ``function_definition`` and class-like specifiers are named
        from their declarator or tag before this list.

        Priority order:
        1. The grammar's ``name`` field (C# ``Task Foo()`` -> ``Foo``,
           Go ``func (s *S) Run()`` -> ``Run``)
        2. Direct identifier child (function foo() {})
        3. Parent variable_declarator, pair/property or assignment name
        4. Method name
        5. Rust ``impl`` block / Go ``type`` declaration: the declared type's name
        6. '<anonymous>' for truly unnamed functions
        """
        if node.type == "function_definition" and self.language in _C_FAMILY:
            return self._c_function_name(node, source) or "<anonymous>"
        if self.language in _C_FAMILY and _C_FAMILY_TYPES.get(node.type) == NodeType.CLASS:
            # ``struct cache_accessor<double>``, ``class ns::Widget``
            field = node.child_by_field_name("name")
            return None if field is None else self._node_text(field, source)
        name = self._field_name_text(node, source)
        if name is None:
            name = self._type_block_name(node, source)
        if name is None:
            name = self._first_child_text(node, source, ("identifier",))
        if name is None and node.type in _FUNCTION_EXPRESSIONS and parent is not None:
            name = self._name_from_parent(parent, source)
        if name is None and node.type == "method_definition":
            name = self._first_child_text(node, source, ("property_identifier",))
        if name is None and node.type in _ANONYMOUS_CAPABLE:
            name = "<anonymous>"
        return name

    def _extract_parameter_count(self, node, source: bytes) -> int:
        """
        Extract the actual parameter count from formal_parameters.

        Only counts parameters in function declarations, NOT in call expressions.
        """
        if node.type == "function_definition" and self.language in _C_FAMILY:
            func = self._c_function_declarator(node)
            params = None if func is None else func.child_by_field_name("parameters")
            if params is None:
                return 0
            decls = [c for c in params.named_children if c.type != "comment"]
            # ``f(void)`` declares no parameters
            if len(decls) == 1 and self._node_text(decls[0], source).strip() == "void":
                return 0
            return len(decls)
        if node.type not in _PARAMETERIZED_NODES:
            return 0
        for child in node.children:
            if child.type in _PARAMETER_LIST_TYPES:
                # Count actual parameter nodes, not commas
                return sum(1 for param in child.children if param.type in _PARAMETER_TYPES)
        return 0
