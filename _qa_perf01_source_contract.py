"""Preserve legacy whole-app layout guards around the explicitly scoped PERF header."""
import ast,hashlib,subprocess
from pathlib import Path

HEADER_AST_SHA='e9e5f4c2bd4056d40c7b96f7a68e5ba71f69d540d11d7050b67138cb0889fcb9'
def app_without_perf_header():
    source=Path('app.py').read_text(encoding='utf-8')
    tree=ast.parse(source)
    function=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='render_status_bar')
    assert hashlib.sha256(ast.dump(function).encode()).hexdigest()==HEADER_AST_SHA,'Unreviewed PERF-01 header change'
    old=subprocess.check_output(['git','show','fa6736a4cb083e498b8116029bab55ce2e027934:app.py']).decode('utf-8').replace('\r\n','\n')
    before=next(n for n in ast.parse(old).body if isinstance(n,ast.FunctionDef) and n.name=='render_status_bar')
    lines=source.splitlines(keepends=True);old_lines=old.splitlines(keepends=True)
    lines[function.lineno-1:function.end_lineno]=old_lines[before.lineno-1:before.end_lineno]
    return ''.join(lines)

DB_READ_AST_SHAS={'init_db': 'f4dad3a1493b65f3f3d115ee249796efa8b7bc714b1f1acc5d3aaabf7e5fa5d0', 'get_dashboard_counts': '5edabe409c03e08125cde71ef2e92a465fbf99b4b8e5d359b1f2295cc2ea26d6'}
def db_without_perf_reads():
    source=Path('db.py').read_text(encoding='utf-8')
    old=subprocess.check_output(['git','show','fa6736a4cb083e498b8116029bab55ce2e027934:db.py']).decode('utf-8').replace('\r\n','\n')
    tree=ast.parse(source);before=ast.parse(old)
    lines=source.splitlines(keepends=True);old_lines=old.splitlines(keepends=True)
    functions=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in DB_READ_AST_SHAS]
    for node in sorted(functions,key=lambda n:n.lineno,reverse=True):
        assert hashlib.sha256(ast.dump(node).encode()).hexdigest()==DB_READ_AST_SHAS[node.name],'Unreviewed PERF-01 read change'
        original=next(n for n in before.body if isinstance(n,ast.FunctionDef) and n.name==node.name)
        lines[node.lineno-1:node.end_lineno]=old_lines[original.lineno-1:original.end_lineno]
    return ''.join(lines)
