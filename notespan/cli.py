"""Small CLI for the notes-pan PoC.

Examples:
  python -m notespan.cli init   D:/ws/A --dev devA --pass secret
  python -m notespan.cli doc    D:/ws/A --title "我的第一篇"
  python -m notespan.cli append D:/ws/A <doc_id> "第一段"
  python -m notespan.cli edit   D:/ws/A <block_id> "改过的内容"
  python -m notespan.cli ls     D:/ws/A [--doc <doc_id>]
  python -m notespan.cli sync   D:/ws/A --remote D:/remote [--snapshot]
  python -m notespan.cli sync   D:/ws/A --remote http://127.0.0.1:5244/dav --webdav-user admin --webdav-pass ***
  python -m notespan.cli join   D:/ws/B --dev devB --pass secret --remote D:/remote
  python -m notespan.cli status D:/ws/A
  python -m notespan.cli demo
"""
import argparse
import tempfile
from pathlib import Path

from .backend import LocalDirBackend
from .sync import SyncEngine
from .webdav import WebDavBackend
from .workspace import Workspace


def _open(path, passphrase):
    return Workspace.open(path, passphrase)


def _make_backend(remote, user=None, password=None):
    if remote.startswith(("http://", "https://")):
        return WebDavBackend(remote, user or "", password or "")
    return LocalDirBackend(remote)


def _engine(ws, remote, user=None, password=None, **kw):
    return SyncEngine(ws, _make_backend(remote, user, password), **kw)


def cmd_init(args):
    ws = Workspace.create(args.path, args.dev, args.password)
    print(f"workspace created: ws_id={ws.ws_id} dev={ws.dev_id}")
    ws.close()


def cmd_join(args):
    backend = _make_backend(args.remote, args.webdav_user, args.webdav_pass)
    ws = Workspace.join(args.path, backend, args.dev, args.password)
    print(f"joined workspace: ws_id={ws.ws_id} dev={ws.dev_id}")
    ws.close()


def cmd_doc(args):
    ws = _open(args.path, args.password)
    print(ws.create_doc(args.title))
    ws.close()


def cmd_append(args):
    ws = _open(args.path, args.password)
    print(ws.add_block(args.doc_id, args.text))
    ws.close()


def cmd_edit(args):
    ws = _open(args.path, args.password)
    ws.update_block(args.block_id, text=args.text)
    print("updated", args.block_id)
    ws.close()


def cmd_delete(args):
    ws = _open(args.path, args.password)
    ws.delete_block(args.block_id)
    print("deleted", args.block_id)
    ws.close()


def _print_tree(ws, doc):
    print(f"[doc] {doc['id']}  {doc['content'].get('title', '')}")
    blocks = ws.list_blocks(doc["id"])
    by_id = {b["id"]: b for b in blocks}
    by_id[doc["id"]] = doc

    def depth(b):
        d, p = 0, b["parent_id"]
        while p and p in by_id and d < 50:
            d += 1
            p = by_id[p]["parent_id"]
        return d

    for b in blocks:
        text = b["content"].get("text", "")
        if not text and b["type"] == "doc":
            text = b["content"].get("title", "")
        mark = " [冲突副本]" if b["props"].get("conflict_copy_of") else ""
        print(f"{'  ' * depth(b)}- {b['id']}  ({b['type']}) {text}{mark}")


def cmd_ls(args):
    ws = _open(args.path, args.password)
    if args.doc:
        doc = ws.get_block(args.doc)
        if not doc:
            raise SystemExit(f"doc not found: {args.doc}")
        _print_tree(ws, doc)
    else:
        for d in ws.list_docs():
            print(f"{d['id']}  {d['content'].get('title', '')}")
    ws.close()


def cmd_sync(args):
    ws = _open(args.path, args.password)
    eng = _engine(ws, args.remote, args.webdav_user, args.webdav_pass)
    res = eng.sync()
    if args.snapshot:
        res["snapshot"] = eng.snapshot()
        res["pull"] = eng.pull()
    print(res)
    ws.close()


def cmd_snapshot(args):
    ws = _open(args.path, args.password)
    eng = _engine(ws, args.remote, args.webdav_user, args.webdav_pass)
    print(eng.snapshot())
    ws.close()


def cmd_status(args):
    ws = _open(args.path, args.password)
    eng = _engine(ws, args.remote, args.webdav_user, args.webdav_pass)
    print(eng.status())
    ws.close()


def cmd_demo(args):
    base = Path(args.dir or tempfile.mkdtemp(prefix="notespan-demo-"))
    remote = LocalDirBackend(base / "remote")
    print(f"demo dir: {base}")

    a = Workspace.create(base / "A", "devA", "secret")
    eng_a = SyncEngine(a, remote, backoff_base=0.0)
    doc = a.create_doc("演示笔记")
    b1 = a.add_block(doc, "第一段：本地优先")
    b2 = a.add_block(doc, "第二段：追加日志段同步")
    eng_a.push()
    print("\n[A] 写好并上传:", [(b["content"]["text"]) for b in a.list_blocks(doc)])

    b = Workspace.join(base / "B", remote, "devB", "secret")
    eng_b = SyncEngine(b, remote, backoff_base=0.0)
    eng_b.pull()
    print("[B] 拉取后:", [(x["content"]["text"]) for x in b.list_blocks(doc)])

    # Concurrent edits to the same block while offline.
    a.update_block(b1, text="第一段：A 离线改的版本")
    b.update_block(b1, text="第一段：B 离线改的版本")
    b.add_block(doc, "B 新增的一段")
    eng_a.push()
    eng_b.push()
    eng_a.pull()
    eng_a.push()
    eng_b.pull()
    print("\n[A] 合并后:")
    _print_tree(a, a.get_block(doc))
    print("[B] 合并后:")
    _print_tree(b, b.get_block(doc))

    snap = eng_a.snapshot()
    print(f"\n[A] 生成快照: {snap}")
    # Simulate GC of old log segments.
    for o in remote.list(f"ws/{a.ws_id}/logs/"):
        remote.delete(o.name)
    c = Workspace.join(base / "C", remote, "devC", "secret")
    eng_c = SyncEngine(c, remote, backoff_base=0.0)
    res = eng_c.pull()
    print("[C] 新设备仅靠快照引导:", res)
    _print_tree(c, c.get_block(doc))

    for w in (a, b, c):
        w.close()
    print(f"\nOK. 数据目录保留在: {base}")


def build_parser():
    p = argparse.ArgumentParser(prog="notespan")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_ws_args(sp, remote=False):
        sp.add_argument("path")
        sp.add_argument("--pass", dest="password", required=True)
        if remote:
            sp.add_argument("--remote", required=True,
                            help="local directory or WebDAV URL (e.g. http://127.0.0.1:5244/dav)")
            sp.add_argument("--webdav-user", default=None)
            sp.add_argument("--webdav-pass", default=None)

    sp = sub.add_parser("init")
    add_ws_args(sp)
    sp.add_argument("--dev", required=True)
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("join")
    add_ws_args(sp, remote=True)
    sp.add_argument("--dev", required=True)
    sp.set_defaults(func=cmd_join)

    sp = sub.add_parser("doc")
    add_ws_args(sp)
    sp.add_argument("--title", required=True)
    sp.set_defaults(func=cmd_doc)

    sp = sub.add_parser("append")
    add_ws_args(sp)
    sp.add_argument("doc_id")
    sp.add_argument("text")
    sp.set_defaults(func=cmd_append)

    sp = sub.add_parser("edit")
    add_ws_args(sp)
    sp.add_argument("block_id")
    sp.add_argument("text")
    sp.set_defaults(func=cmd_edit)

    sp = sub.add_parser("delete")
    add_ws_args(sp)
    sp.add_argument("block_id")
    sp.set_defaults(func=cmd_delete)

    sp = sub.add_parser("ls")
    add_ws_args(sp)
    sp.add_argument("--doc")
    sp.set_defaults(func=cmd_ls)

    sp = sub.add_parser("sync")
    add_ws_args(sp, remote=True)
    sp.add_argument("--snapshot", action="store_true")
    sp.set_defaults(func=cmd_sync)

    sp = sub.add_parser("snapshot")
    add_ws_args(sp, remote=True)
    sp.set_defaults(func=cmd_snapshot)

    sp = sub.add_parser("status")
    add_ws_args(sp, remote=True)
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("demo")
    sp.add_argument("--dir")
    sp.set_defaults(func=cmd_demo)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
