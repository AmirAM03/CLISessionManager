"""Command-line interface:  python -m agcm <command> ...   (or agcm.exe)"""

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

from rich.console import Console
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TimeRemainingColumn, TransferSpeedColumn
from rich.table import Table

from . import __version__, archive, inventory, profiles
from .models import uri_to_path
from .ops import Manager, OpError

console = Console(highlight=False)

STATUS_STYLE = {
    inventory.VISIBLE: ("visible", "green"),
    inventory.HIDDEN: ("hidden", "yellow"),
    inventory.GHOST: ("ghost", "red"),
    inventory.ORPHAN: ("orphan", "magenta"),
}


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fmt_dt(dt):
    return dt.astimezone().strftime("%Y-%m-%d %H:%M") if dt else "-"


def status_text(c):
    label, style = STATUS_STYLE.get(c.status, (c.status, "white"))
    return f"[{style}]{label}[/]"


def mode_banner(mgr):
    if mgr.mode == "live":
        s = mgr.session
        return f"[green]LIVE[/] — {mgr.profile.name} is running (language server pid {s.pid}, port {s.port})"
    if mgr.mode == "blocked":
        return (f"[red]BLOCKED[/] — {mgr.profile.name} is running but its language server is not reachable; "
                "sidebar changes are disabled")
    return f"[cyan]OFFLINE[/] — {mgr.profile.name} is not running; changes apply on next start"


def make_manager(args):
    try:
        prof = profiles.get(args.profile)
    except KeyError as e:
        console.print(f"[red]{e}[/]")
        sys.exit(2)
    if not prof.exists:
        console.print(f"[red]{prof.name} data directory not found:[/] {prof.data_dir}")
        sys.exit(2)
    return Manager(prof, backup_root=args.backup_root)


def pick(convs, refs):
    out, seen = [], set()
    for r in refs:
        try:
            c = inventory.resolve(convs, r)
        except LookupError as e:
            console.print(f"[red]{e}[/]")
            sys.exit(2)
        if c.id not in seen:
            seen.add(c.id)
            out.append(c)
    return out


def confirm(question, assume_yes):
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        console.print("[red]refusing without confirmation in a non-interactive shell; pass --yes[/]")
        return False
    return console.input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def print_results(results):
    bad = 0
    for r in results:
        mark = "[green]✔[/]" if r.ok else "[red]✘[/]"
        bad += not r.ok
        console.print(f"{mark} [bold]{r.cid[:8]}[/] {r.message}")
        for d in r.details:
            console.print(f"    [dim]{d}[/]")
    return 1 if bad else 0


# --- commands ----------------------------------------------------------------

def cmd_list(args):
    mgr = make_manager(args)
    convs = mgr.scan()
    if args.status:
        wanted = set(args.status.split(","))
        convs_shown = [c for c in convs if c.status in wanted]
    else:
        convs_shown = convs
    if args.json:
        print(json.dumps([{
            "n": convs.index(c) + 1, "id": c.id, "title": c.title, "status": c.status, "store": c.store,
            "steps": c.step_count, "created": c.created.isoformat() if c.created else None,
            "modified": c.modified.isoformat() if c.modified else None,
            "workspace": uri_to_path(c.workspace), "sizes": c.sizes, "archived": c.archived,
            "pinned": c.pinned, "parent_id": c.parent_id or None,
        } for c in convs_shown], indent=1, ensure_ascii=False))
        return 0
    console.print(mode_banner(mgr))
    t = Table(show_lines=False, header_style="bold", pad_edge=False)
    t.add_column("#", justify="right", style="dim")
    t.add_column("id")
    t.add_column("title", overflow="fold", max_width=48)
    t.add_column("status")
    t.add_column("steps", justify="right")
    t.add_column("modified")
    t.add_column("size", justify="right")
    t.add_column("workspace", overflow="fold", max_width=40, style="dim")
    for c in convs_shown:
        flags = (" 📌" if c.pinned else "") + (" 🗄" if c.archived else "")
        t.add_row(str(convs.index(c) + 1), c.short, c.title + flags, status_text(c), str(c.step_count or "-"),
                  fmt_dt(c.modified), human(c.size), os.path.basename(uri_to_path(c.workspace)))
    console.print(t)
    counts = {}
    for c in convs:
        counts[c.status] = counts.get(c.status, 0) + 1
    parts = [f"{STATUS_STYLE[s][0]}: {counts.get(s, 0)}" for s in STATUS_STYLE]
    console.print(f"[dim]{len(convs)} conversations, {human(sum(c.size for c in convs))} — {' · '.join(parts)}[/]")
    if counts.get(inventory.HIDDEN):
        console.print("[yellow]hidden[/] = on disk but not shown by the IDE → [bold]agcm revive --all-hidden[/]")
    if counts.get(inventory.GHOST):
        console.print("[red]ghost[/] = listed by the IDE but data is gone → [bold]agcm purge-ghosts[/]")
    return 0


def cmd_show(args):
    mgr = make_manager(args)
    convs = mgr.scan()
    for c in pick(convs, args.refs):
        t = Table.grid(padding=(0, 2))
        t.add_column(style="bold")
        t.add_column()
        t.add_row("id", c.id)
        t.add_row("title", f"{c.title}  [dim]({c.title_source})[/]")
        t.add_row("status", status_text(c) + ("" if c.in_live_sidebar is None else
                                               f"  [dim]live sidebar: {'yes' if c.in_live_sidebar else 'no'}[/]"))
        t.add_row("store", c.store or "-")
        t.add_row("steps", str(c.step_count))
        t.add_row("created", fmt_dt(c.created))
        t.add_row("modified", fmt_dt(c.modified))
        t.add_row("workspace", uri_to_path(c.workspace) or "-")
        if c.parent_id:
            t.add_row("parent", c.parent_id)
        for k, v in c.sizes.items():
            t.add_row(f"size:{k}", human(v))
        paths = mgr.profile.per_conversation_paths(c.id)
        for group, plist in paths.items():
            for p in plist:
                if os.path.exists(p):
                    t.add_row(f"path:{group}", p)
        console.print(t)
        console.print()
    return 0


def cmd_status(args):
    mgr = make_manager(args)
    p = mgr.profile
    console.print(f"[bold]AntiGravity Chat Manager {__version__}[/]")
    console.print(mode_banner(mgr))
    t = Table.grid(padding=(0, 2))
    t.add_column(style="bold")
    t.add_column()
    t.add_row("profile", f"{p.key} ({p.name})")
    t.add_row("data dir", p.data_dir)
    t.add_row("sidebar index", p.state_db if p.index_kind == "statedb" else p.pb_index)
    t.add_row("backup root", mgr.backup_root)
    others = [x for x in profiles.available() if x.key != p.key]
    if others:
        t.add_row("other profiles", ", ".join(f"{x.key} ({x.data_dir})" for x in others))
    console.print(t)
    convs = mgr.scan()
    by = {}
    for c in convs:
        by.setdefault(c.status, []).append(c)
    console.print()
    stale = mgr.stale_ids()
    if stale:
        console.print(f"[yellow]stale IDE references[/] to {len(stale)} deleted conversation(s) → "
                      "[bold]agcm clean[/] (with the IDE closed)")
    for s, (label, style) in STATUS_STYLE.items():
        items = by.get(s, [])
        console.print(f"[{style}]{label:8}[/] {len(items)}")
        if s != inventory.VISIBLE:
            for c in items:
                console.print(f"          [dim]{c.short}  {c.title[:60]}[/]")
    return 0


def _run_parallel(jobs, fn, jobs_n):
    results = []
    with ThreadPoolExecutor(max_workers=max(1, jobs_n)) as ex:
        futs = {ex.submit(fn, j): j for j in jobs}
        for f in as_completed(futs):
            try:
                results.append(f.result())
            except Exception as e:
                from .ops import Result
                results.append(Result(False, futs[f].id, f"failed: {e}"))
    return results


def cmd_backup(args):
    mgr = make_manager(args)
    convs = mgr.scan()
    if args.all:
        targets = [c for c in convs if c.status != inventory.GHOST]
    else:
        if not args.refs:
            console.print("[red]name conversations to back up, or pass --all[/]")
            return 2
        targets = pick(convs, args.refs)
    out_dir = args.output or os.path.join(mgr.backup_root, mgr.profile.key)
    total = sum(c.size if not args.no_recordings else c.size - c.sizes.get("recordings", 0) for c in targets)
    console.print(f"Backing up {len(targets)} conversation(s), ~{human(total)} → {out_dir}")
    with Progress(TextColumn("[progress.description]{task.description}"), BarColumn(), DownloadColumn(),
                  TransferSpeedColumn(), TimeRemainingColumn(), console=console, transient=True) as prog:
        task = prog.add_task("archiving", total=total or 1)

        def one(c):
            return mgr.backup(c, out_dir=out_dir, include_recordings=not args.no_recordings,
                              incremental=not args.full, level=1 if args.fast else 6,
                              stable_name=not args.versioned, progress=lambda n: prog.advance(task, n))

        results = _run_parallel(targets, one, args.jobs)
    return print_results(results)


def _expand_archives(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            out += sorted(os.path.join(p, f) for f in os.listdir(p) if f.endswith((archive.EXT, ".zip")))
        else:
            out.append(p)
    return out


def cmd_restore(args):
    mgr = make_manager(args)
    console.print(mode_banner(mgr))
    results = []
    for path in _expand_archives(args.archives):
        try:
            results.append(mgr.restore(path, overwrite=args.force, register=not args.no_register))
        except (archive.ArchiveError, OpError, OSError) as e:
            from .ops import Result
            results.append(Result(False, os.path.basename(path), str(e)))
    return print_results(results)


def cmd_verify(args):
    bad = 0
    import hashlib
    import zipfile
    for path in _expand_archives(args.archives):
        try:
            m = archive.open_manifest(path)
            with zipfile.ZipFile(path) as zf:
                for f in m["files"]:
                    if not f.get("sha256"):
                        continue
                    h = hashlib.sha256()
                    with zf.open(f.get("member") or "data/" + f["path"]) as src:
                        for buf in iter(lambda: src.read(archive.CHUNK), b""):
                            h.update(buf)
                    if h.hexdigest() != f["sha256"]:
                        raise archive.ArchiveError(f"checksum mismatch: {f['path']}")
            console.print(f"[green]✔[/] {os.path.basename(path)}  [dim]{m['conversation'].get('title', '')} "
                          f"· {len(m['files'])} files[/]")
        except Exception as e:
            bad += 1
            console.print(f"[red]✘[/] {os.path.basename(path)}  {e}")
    return 1 if bad else 0


def cmd_delete(args):
    mgr = make_manager(args)
    console.print(mode_banner(mgr))
    convs = mgr.scan()
    targets = pick(convs, args.refs)
    for c in targets:
        console.print(f"  {status_text(c)} [bold]{c.short}[/] {c.title}  [dim]{human(c.size)}[/]")
    note = " (a backup of each is written first)" if args.backup_first else " — no backup is made"
    if not confirm(f"Permanently delete {len(targets)} conversation(s){note}?", args.yes):
        return 1
    results = []
    for c in targets:
        try:
            results.append(mgr.delete(c, backup_first=args.backup_first))
        except OpError as e:
            from .ops import Result
            results.append(Result(False, c.id, str(e)))
    return print_results(results)


def cmd_revive(args):
    mgr = make_manager(args)
    console.print(mode_banner(mgr))
    convs = mgr.scan()
    if args.all_hidden:
        targets = [c for c in convs if c.status == inventory.HIDDEN]
        if not targets:
            console.print("nothing hidden — every conversation on disk is already listed")
            return 0
    else:
        targets = pick(convs, args.refs)
    results = []
    for c in targets:
        try:
            results.append(mgr.revive(c))
        except OpError as e:
            from .ops import Result
            results.append(Result(False, c.id, str(e)))
    return print_results(results)


def cmd_clean(args):
    mgr = make_manager(args)
    console.print(mode_banner(mgr))
    if mgr.running:
        stale = mgr.stale_ids()
        console.print(f"{len(stale)} stale IDE reference set(s) found; close {mgr.profile.name} and run "
                      "[bold]agcm clean[/] again to remove the ones it holds in memory.")
        if not stale:
            return 0
    try:
        return print_results([mgr.clean_stale()])
    except OpError as e:
        console.print(f"[red]{e}[/]")
        return 1


def cmd_purge_ghosts(args):
    mgr = make_manager(args)
    convs = mgr.scan()
    ghosts = [c for c in convs if c.status == inventory.GHOST]
    if not ghosts:
        console.print("no ghost entries")
        return 0
    for c in ghosts:
        console.print(f"  [red]ghost[/] {c.short} {c.title}")
    if not confirm(f"Remove {len(ghosts)} broken sidebar entr(y/ies)?", args.yes):
        return 1
    results = []
    for c in ghosts:
        try:
            results.append(mgr.purge_ghost(c))
        except OpError as e:
            from .ops import Result
            results.append(Result(False, c.id, str(e)))
    return print_results(results)


def build_parser():
    ap = argparse.ArgumentParser(prog="agcm", description="AntiGravity Chat Manager — back up, restore and "
                                 "manage AntiGravity agent conversations in sync with the IDE.")
    ap.add_argument("--version", action="version", version=f"agcm {__version__}")
    ap.add_argument("-p", "--profile", default="ide", help="ide (Antigravity IDE, default) or legacy (old Antigravity app)")
    ap.add_argument("--backup-root", default=None, help="where backups go (default: %%USERPROFILE%%\\AGCM_Backups)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("list", aliases=["ls"], help="list conversations and their IDE status")
    s.add_argument("--status", help="filter, e.g. hidden,ghost")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser("show", help="details and on-disk paths of conversations")
    s.add_argument("refs", nargs="+", help="list number, id or id prefix")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("status", aliases=["doctor"], help="environment and consistency report")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("backup", help="archive conversations into .agcm files")
    s.add_argument("refs", nargs="*")
    s.add_argument("--all", action="store_true", help="every conversation with data on disk")
    s.add_argument("-o", "--output", help="output folder (default: <backup-root>/<profile>)")
    s.add_argument("--no-recordings", action="store_true", help="skip browser_recordings (can be very large)")
    s.add_argument("--versioned", action="store_true", help="timestamped archives instead of one per conversation")
    s.add_argument("--full", action="store_true", help="re-archive even if unchanged since the last backup")
    s.add_argument("--fast", action="store_true", help="faster, lighter compression")
    s.add_argument("-j", "--jobs", type=int, default=min(4, os.cpu_count() or 2), help="parallel archives")
    s.set_defaults(fn=cmd_backup)

    s = sub.add_parser("restore", help="restore .agcm archives (or folders of them) and show them in the IDE")
    s.add_argument("archives", nargs="+")
    s.add_argument("--force", action="store_true", help="replace a conversation that already exists (old copy is kept aside)")
    s.add_argument("--no-register", action="store_true", help="only put files back, do not add to the sidebar")
    s.set_defaults(fn=cmd_restore)

    s = sub.add_parser("verify", help="check archive integrity (sha256 of every file)")
    s.add_argument("archives", nargs="+")
    s.set_defaults(fn=cmd_verify)

    s = sub.add_parser("delete", aliases=["rm"], help="delete conversations everywhere, the way the IDE does")
    s.add_argument("refs", nargs="+")
    s.add_argument("-y", "--yes", action="store_true")
    s.add_argument("--backup-first", action="store_true",
                   help="write a backup of each conversation before deleting (off by default)")
    s.set_defaults(fn=cmd_delete)

    s = sub.add_parser("clean", help="remove IDE references left by conversations deleted while the IDE was running")
    s.set_defaults(fn=cmd_clean)

    s = sub.add_parser("revive", help="make conversations that exist on disk show up in the IDE again")
    s.add_argument("refs", nargs="*")
    s.add_argument("--all-hidden", action="store_true")
    s.set_defaults(fn=cmd_revive)

    s = sub.add_parser("purge-ghosts", help="remove sidebar entries whose data no longer exists")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(fn=cmd_purge_ghosts)
    return ap


def main(argv=None):
    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args) or 0
    except KeyboardInterrupt:
        console.print("[red]interrupted[/]")
        return 130
