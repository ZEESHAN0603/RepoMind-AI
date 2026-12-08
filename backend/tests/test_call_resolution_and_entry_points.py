import pytest
from app.analysis.call_resolver import CallResolver
from app.analysis.entry_point_detector import EntryPointDetector
from app.analysis.schemas import ParsedCall, ParsedEndpoint, ParsedImportExport, ParsedSymbol, SymbolType, ConfidenceLevel


def test_call_resolver_local_and_method_resolution():
    workspace_files = ["app/services/auth_service.py"]
    symbols = [
        ParsedSymbol(
            name="AuthService",
            symbol_type=SymbolType.CLASS,
            start_line=1,
            end_line=20,
        ),
        ParsedSymbol(
            name="login",
            symbol_type=SymbolType.METHOD,
            scope="AuthService",
            start_line=5,
            end_line=12,
        ),
        ParsedSymbol(
            name="verify_password",
            symbol_type=SymbolType.METHOD,
            scope="AuthService",
            start_line=14,
            end_line=18,
        ),
    ]

    calls = [
        ParsedCall(
            callee_name="self.verify_password",
            caller_name="AuthService.login",
            callee_attribute="verify_password",
            call_type="method_call",
            line_number=8,
        ),
        ParsedCall(
            callee_name="json.dumps",
            caller_name="AuthService.login",
            callee_attribute="dumps",
            call_type="external",
            line_number=10,
        ),
        ParsedCall(
            callee_name="dynamic_fn()",
            caller_name="AuthService.login",
            call_type="dynamic",
            line_number=11,
        ),
    ]

    resolver = CallResolver(
        workspace_files=workspace_files,
        symbols_by_file={"app/services/auth_service.py": symbols},
        imports_by_file={"app/services/auth_service.py": []},
    )

    resolved = resolver.resolve_calls_for_file("app/services/auth_service.py", calls)
    assert len(resolved) == 3

    # 1. Local method call
    res_local = resolved[0]
    assert res_local.resolution_status == "resolved_internal"
    assert res_local.confidence == "verified"
    assert res_local.callee_symbol_name == "verify_password"
    assert res_local.callee_file_path == "app/services/auth_service.py"

    # 2. External library call
    res_ext = resolved[1]
    assert res_ext.resolution_status == "external"
    assert res_ext.confidence == "verified"

    # 3. Dynamic call
    res_dyn = resolved[2]
    assert res_dyn.resolution_status == "unresolved"
    assert res_dyn.confidence == "unknown"


def test_call_resolver_cross_file_imports():
    workspace_files = ["app/api/auth.py", "app/services/auth_service.py"]

    service_symbols = [
        ParsedSymbol(
            name="login_user",
            symbol_type=SymbolType.FUNCTION,
            start_line=5,
            end_line=15,
        )
    ]

    api_imports = [
        ParsedImportExport(
            statement_type="import",
            source_module="app.services.auth_service",
            symbol_name="login_user",
            alias=None,
            line_number=2,
        )
    ]

    api_calls = [
        ParsedCall(
            callee_name="login_user",
            caller_name="login_route_handler",
            call_type="function_call",
            line_number=8,
        )
    ]

    resolver = CallResolver(
        workspace_files=workspace_files,
        symbols_by_file={
            "app/api/auth.py": [
                ParsedSymbol(name="login_route_handler", symbol_type=SymbolType.FUNCTION, start_line=6, end_line=10)
            ],
            "app/services/auth_service.py": service_symbols,
        },
        imports_by_file={
            "app/api/auth.py": api_imports,
            "app/services/auth_service.py": [],
        },
    )

    resolved = resolver.resolve_calls_for_file("app/api/auth.py", api_calls)
    assert len(resolved) == 1
    res = resolved[0]

    assert res.resolution_status == "resolved_internal"
    assert res.confidence == "verified"
    assert res.callee_file_path == "app/services/auth_service.py"
    assert res.callee_symbol_name == "login_user"


def test_entry_point_detector_diverse_types():
    files = ["main.py", "src/App.tsx", "app/api/users.py", "worker.py"]

    symbols = [
        ParsedSymbol(name="main", symbol_type=SymbolType.FUNCTION, start_line=10, end_line=15),
        ParsedSymbol(name="get_users", symbol_type=SymbolType.FUNCTION, start_line=20, end_line=25),
        ParsedSymbol(name="process_orders", symbol_type=SymbolType.FUNCTION, start_line=5, end_line=12, decorators=["@celery.task"]),
        ParsedSymbol(name="handleSubmit", symbol_type=SymbolType.FUNCTION, start_line=15, end_line=22),
    ]

    # Assign file paths for test symbols
    symbols[0].file_path = "main.py"
    symbols[1].file_path = "app/api/users.py"
    symbols[2].file_path = "worker.py"
    symbols[3].file_path = "src/App.tsx"

    endpoints = [
        ParsedEndpoint(
            http_method="GET",
            path="/api/v1/users",
            handler_name="get_users",
            framework="FastAPI",
            start_line=20,
            end_line=25,
        )
    ]
    endpoints[0].file_path = "app/api/users.py"

    detected = EntryPointDetector.detect_entry_points(
        files=files,
        symbols=symbols,
        endpoints=endpoints,
    )

    types = {e.entry_type for e in detected}
    assert "api_route" in types
    assert "main_entry" in types
    assert "background_job" in types
    assert "frontend_event" in types

    api_entry = next(e for e in detected if e.entry_type == "api_route")
    assert api_entry.display_name == "GET /api/v1/users"
    assert api_entry.confidence == "verified"

    main_entry = next(e for e in detected if e.entry_type == "main_entry")
    assert "main.py" in main_entry.file_path


def test_execution_graph_builder_preserves_inferred_and_explains_unresolved():
    from app.models.code_call import CodeCall
    from app.models.code_symbol import CodeSymbol
    from app.models.execution_entry_point import ExecutionEntryPoint
    from app.models.repository_file import RepositoryFile
    from app.services.execution_graph_builder import ExecutionFlowGraphBuilder

    f_main = RepositoryFile(
        id="f-1",
        repository_id="repo-1",
        path="/src/main.py",
        file_type="file",
        language="python",
    )
    sym_leaf = CodeSymbol(
        id="sym-leaf",
        repository_id="repo-1",
        file_id="f-1",
        name="leaf_helper",
        symbol_type="function",
        signature="def leaf_helper()",
        start_line=1,
        end_line=3,
        parameters="[]",
    )
    sym_root = CodeSymbol(
        id="sym-root",
        repository_id="repo-1",
        file_id="f-1",
        name="run_pipeline",
        symbol_type="function",
        signature="def run_pipeline()",
        start_line=5,
        end_line=15,
        parameters="[]",
    )

    calls = [
        CodeCall(
            id="c-1",
            repository_id="repo-1",
            caller_symbol_id="sym-root",
            callee_symbol_id=None,
            caller_name="run_pipeline",
            callee_name="service.process",
            caller_file_path="src/main.py",
            callee_file_path="src/service.py",
            line_number=8,
            call_type="cross_file_call",
            resolution_status="resolved_internal",
            confidence="inferred",
            arguments_json='["payload"]',
            evidence="service.process(payload)",
        ),
        CodeCall(
            id="c-2",
            repository_id="repo-1",
            caller_symbol_id="sym-root",
            callee_symbol_id=None,
            caller_name="run_pipeline",
            callee_name="dynamic_cb",
            caller_file_path="src/main.py",
            callee_file_path=None,
            line_number=10,
            call_type="function_call",
            resolution_status="unresolved",
            confidence="unknown",
            arguments_json="[]",
            evidence="",
        ),
    ]

    builder = ExecutionFlowGraphBuilder(
        repository_id="repo-1",
        repository_name="TestRepo",
        files=[f_main],
        symbols=[sym_leaf, sym_root],
        endpoints=[],
        calls=calls,
        entry_points=[],
    )
    workspace = builder.build_workspace()

    # Path normalized without leading slash
    fn_root = next(f for f in workspace["functions"] if f["id"] == "sym-root")
    assert fn_root["filePath"] == "src/main.py"

    # Heuristic entry point prioritizes sym-root (has callees, no callers) over sym-leaf
    assert workspace["traces"]
    first_trace = workspace["traces"][0]
    assert first_trace["flow"]["rootNodeId"] == "sym-root"

    # Both inferred cross-file call (without callee_symbol_id) and unresolved call are preserved
    steps = first_trace["flow"]["steps"]
    assert len(steps) == 2
    assert steps[0]["callee"] == "service.process"
    assert steps[0]["status"] == "inferred"
    assert steps[1]["callee"] == "dynamic_cb"
    assert steps[1]["status"] == "unresolved"
    assert "Static analysis cannot determine the target" in steps[1]["description"]

    # Phase A2: Root node callees include call-node IDs for external/unresolved/inferred calls
    assert set(fn_root["callees"]) == {"call-node:c-1", "call-node:c-2"}
    root_node = next(n for n in first_trace["nodes"] if n["id"] == "sym-root")
    assert set(root_node["callees"]) == {"call-node:c-1", "call-node:c-2"}


def test_treesitter_extracts_js_import_symbols_and_heuristic_edge_status():
    """Verifies JS/TS named/default import symbol extraction and heuristic edge status."""
    from app.analysis.treesitter_parser import TreeSitterCodeParser
    from app.models.code_call import CodeCall
    from app.models.code_symbol import CodeSymbol
    from app.models.execution_entry_point import ExecutionEntryPoint
    from app.models.repository_file import RepositoryFile
    from app.services.execution_graph_builder import ExecutionFlowGraphBuilder

    parser = TreeSitterCodeParser("typescript")
    ts_src = (
        "import React from 'react';\n"
        "import { fetchUsers, deleteUser as removeUser } from './api/users';\n"
        "export function loadPage() { return fetchUsers(); }\n"
    )
    parsed = parser.parse_source(ts_src, file_path="src/pages/Users.ts")
    imp_names = {(i.source_module, i.symbol_name, i.alias, i.is_default) for i in parsed.imports_exports if i.statement_type == "import"}
    assert ("react", "React", None, True) in imp_names
    assert ("./api/users", "fetchUsers", None, False) in imp_names
    assert ("./api/users", "deleteUser", "removeUser", False) in imp_names

    # Heuristic edge status on resolved symbol edge must be 'inferred', not 'verified'
    f_main = RepositoryFile(id="f-1", repository_id="r-1", path="src/app.py", name="app.py", file_type="file", size_bytes=100, is_binary=False)
    s_caller = CodeSymbol(id="s-1", repository_id="r-1", file_id="f-1", name="read_root", symbol_type="function", start_line=1, end_line=3)
    s_callee = CodeSymbol(id="s-2", repository_id="r-1", file_id="f-1", name="helper", symbol_type="function", start_line=5, end_line=6)
    ep = ExecutionEntryPoint(
        id="ep-1", repository_id="r-1", symbol_id="s-1", file_id="f-1", file_path="src/app.py",
        entry_type="api_route", display_name="GET /", symbol_name="read_root", route_path="/", http_method="GET", line_number=1, confidence="verified",
    )
    call = CodeCall(
        id="c-h", repository_id="r-1", caller_symbol_id="s-1", callee_symbol_id="s-2",
        caller_name="read_root", callee_name="helper", caller_file_path="src/app.py", callee_file_path="src/app.py",
        line_number=2, call_type="function_call", resolution_status="heuristic", confidence="inferred", arguments_json="[]", evidence="helper()",
    )
    ws = ExecutionFlowGraphBuilder("r-1", "Repo", [f_main], [s_caller, s_callee], [], [call], [ep]).build_workspace()
    edge = ws["traces"][0]["edges"][0]
    assert edge["status"] == "inferred"


