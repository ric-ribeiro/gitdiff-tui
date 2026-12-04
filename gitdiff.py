"""gitdiff: TUI with a repo list and changed files (left) and the file diff (right).

Usage: python gitdiff.py [repo_path ...]
Auto-refreshes every 2 s. Repos are saved in ~/.gitdiff-tui.json.
Keys: a add repo, x remove current repo, r refresh, s staged/unstaged,
t cycle view (changed list, changed tree, all files), q quit.
Mouse: click a repo or a file.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from rich.console import Group
from rich.syntax import Syntax
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import DirectoryTree, Footer, Header, Input, Label, ListItem, ListView, Static, Tree

POLL_SECONDS = 2
MAX_PREVIEW_BYTES = 200_000
CONFIG = Path(os.environ.get("GITDIFF_CONFIG") or Path.home() / ".gitdiff-tui.json")
STATUS_STYLE = {"M": "yellow", "A": "green", "D": "red", "R": "cyan", "?": "magenta", "U": "bold red"}


def git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"git {' '.join(args)} failed")
    return res.stdout


def repo_root(path: str) -> Path:
    """Resolve any path inside a repo to its root. Raises RuntimeError if not a repo."""
    p = Path(path.strip().strip('"').strip("'")).expanduser().resolve()
    if not p.is_dir():
        raise RuntimeError(f"Not a folder: {p}")
    return Path(git(p, "rev-parse", "--show-toplevel").strip()).resolve()


def changed_files(repo: Path) -> list[tuple[str, str, str]]:
    """Return (index_status, worktree_status, path)."""
    out = git(repo, "-c", "core.quotepath=false", "status", "--porcelain=v1", "-z", "-uall")
    parts = out.split("\0")
    files, i = [], 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        x, y, path = entry[0], entry[1], entry[3:]
        if x in "RC":  # next token is the original path
            i += 1
        files.append((x, y, path))
    return files


def snapshot(repo: Path) -> tuple[list[tuple[str, str, str]], str]:
    """Changed files plus a signature that changes when any diff content changes."""
    files = changed_files(repo)
    h = hashlib.sha1()
    h.update(repr(files).encode())
    h.update(git(repo, "diff", "--no-color").encode())
    h.update(git(repo, "diff", "--cached", "--no-color").encode())
    for x, y, path in files:
        if x == "?" and y == "?":
            try:
                st = (repo / path).stat()
                h.update(f"{path}{st.st_mtime_ns}{st.st_size}".encode())
            except OSError:
                pass
    return files, h.hexdigest()


def complete_path(text: str) -> tuple[str, list[str]]:
    """Shell-style folder completion. Returns (new_text, candidates).

    One match: completes it and appends a separator. Several: completes the
    common prefix and returns the candidates so the UI can list them.
    """
    sep = "/" if "/" in text or os.sep == "/" else os.sep
    if text == "~":
        return "~" + sep, []
    if re.fullmatch(r"[A-Za-z]:", text):
        return text + sep, []
    i = max(text.rfind("/"), text.rfind("\\"))
    dirpart, prefix = text[: i + 1], text[i + 1:]
    base = Path(dirpart).expanduser() if dirpart else Path(".")
    try:
        names = [e.name for e in os.scandir(base) if e.is_dir()]
    except OSError:
        return text, []
    ci = os.name == "nt"
    norm = (lambda v: v.lower()) if ci else (lambda v: v)
    hits = sorted(
        (n for n in names
         if norm(n).startswith(norm(prefix)) and (prefix.startswith(".") or not n.startswith("."))),
        key=str.lower,
    )
    if not hits:
        return text, []
    if len(hits) == 1:
        return dirpart + hits[0] + sep, []
    common = os.path.commonprefix([norm(n) for n in hits])
    # keep the casing of the first hit for the common part
    return dirpart + (hits[0][: len(common)] if len(common) > len(prefix) else prefix), hits


def load_config() -> dict:
    if not CONFIG.exists():
        return {"repos": [], "last": None}
    return json.loads(CONFIG.read_text(encoding="utf-8"))


class Change(NamedTuple):
    x: str
    y: str
    path: str


def status_text(x: str, y: str) -> Text:
    code = (x + y).replace(" ", "·")
    return Text(f"{code} ", style=STATUS_STYLE.get(y if y != " " else x, "white"))


def build_tree(node, children: dict, prefix: str, collapsed: set, leaves: dict) -> None:
    """Fill a Tree node from nested dicts; single-child folder chains are merged (a/b/c)."""
    dirs = sorted((k for k, v in children.items() if isinstance(v, dict)), key=str.lower)
    files = sorted((k for k, v in children.items() if not isinstance(v, dict)), key=str.lower)
    for name in dirs:
        sub, label, key = children[name], name, prefix + name
        while len(sub) == 1 and isinstance(next(iter(sub.values())), dict):
            (nxt, sub), = sub.items()
            label += "/" + nxt
            key += "/" + nxt
        child = node.add(Text(label + "/", style="bold cyan"), data=key, expand=key not in collapsed)
        build_tree(child, sub, key + "/", collapsed, leaves)
    for name in files:
        ch = children[name]
        label = status_text(ch.x, ch.y)
        label.append(name, style="bold")
        leaves[ch.path] = node.add_leaf(label, data=ch)


def walk_collapsed(node, out: set) -> None:
    for child in node.children:
        if isinstance(child.data, str):  # folder
            if not child.is_expanded:
                out.add(child.data)
            walk_collapsed(child, out)


def read_preview(path: Path) -> tuple[str | None, str]:
    """Return (text, note). text is None for binary files."""
    size = path.stat().st_size
    with open(path, "rb") as f:
        data = f.read(MAX_PREVIEW_BYTES)
    if b"\0" in data[:8192]:
        return None, f"Binary file ({size} bytes)"
    note = f"Showing first {MAX_PREVIEW_BYTES} of {size} bytes" if size > MAX_PREVIEW_BYTES else ""
    return data.decode("utf-8", errors="replace"), note


class FsTree(DirectoryTree):
    """All files of the repo folder (lazy loaded). Changed files and their folders are colored."""

    def __init__(self, path, **kw) -> None:
        super().__init__(path, **kw)
        self.status: dict[str, Change] = {}
        self.dirs: set[str] = set()

    def filter_paths(self, paths):
        return [p for p in paths if p.name != ".git"]

    def render_label(self, node, base_style, style):
        text = super().render_label(node, base_style, style)
        entry = node.data
        if entry is not None:
            try:
                rel = entry.path.relative_to(self.path).as_posix()
            except ValueError:
                return text
            ch = self.status.get(rel)
            if ch:
                text.stylize(STATUS_STYLE.get(ch.y if ch.y != " " else ch.x, "white"))
            elif rel in self.dirs:
                text.stylize("yellow")
        return text


class PathInput(Input):
    """Input with Tab folder completion, like a shell."""

    BINDINGS = [Binding("tab", "complete", "Complete", show=False, priority=True)]

    def action_complete(self) -> None:
        new, hits = complete_path(self.value)
        self.value = new
        self.cursor_position = len(new)
        self.app.hint_for = new
        hint = self.app.query_one("#hints", Static)
        hint.update(Text("  ".join(hits), style="dim") if hits else "")
        hint.display = bool(hits)


class RepoItem(ListItem):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path
        self.count: int | str | None = None
        self.label = Label(self._text())

    def _text(self) -> Text:
        t = Text()
        t.append(self.path.name or str(self.path), style="bold")
        if self.count == "!":
            t.append("  !", style="bold red")
        elif self.count:
            t.append(f"  {self.count}", style="yellow")
        return t

    def set_count(self, count: int | str) -> None:
        if count != self.count:
            self.count = count
            self.label.update(self._text())

    def compose(self) -> ComposeResult:
        yield self.label


class FileItem(ListItem):
    def __init__(self, x: str, y: str, path: str) -> None:
        super().__init__()
        self.x, self.y, self.path = x, y, path

    def compose(self) -> ComposeResult:
        code = (self.x + self.y).replace(" ", "·")
        main = self.y if self.y != " " else self.x
        t = Text()
        t.append(f"{code} ", style=STATUS_STYLE.get(main, "white"))
        name = Path(self.path)
        t.append(name.name, style="bold")
        if str(name.parent) != ".":
            t.append(f"  {name.parent}", style="dim")
        yield Label(t)


class GitDiffApp(App):
    CSS = """
    #sidebar { width: 40; border-right: solid $primary; }
    #add { margin: 0 0 1 0; }
    #hints { display: none; height: auto; max-height: 6; padding: 0 1; margin: 0 0 1 0; }
    #repos { height: auto; max-height: 10; }
    .section { color: $text-muted; text-style: bold; padding: 0 1; }
    #files-scroll { height: 1fr; }
    #files { height: auto; }
    #tree { display: none; height: auto; background: transparent; }
    #fs { display: none; height: auto; background: transparent; }
    #diff-pane { width: 1fr; height: 100%; padding: 0 1; }
    ListItem { padding: 0 1; }
    """
    BINDINGS = [
        ("q", "quit", "Quit"),
        ("a", "add_repo", "Add repo"),
        ("x", "remove_repo", "Remove repo"),
        ("r", "refresh", "Refresh"),
        ("s", "toggle_staged", "Staged/Unstaged"),
        ("t", "toggle_tree", "View"),
        ("escape", "focus_files", "Back"),
    ]

    def __init__(self, extra_repos: list[Path]) -> None:
        super().__init__()
        cfg = load_config()
        self.repos: list[Path] = []
        for p in [*cfg["repos"], *map(str, extra_repos)]:
            try:
                root = repo_root(p)
            except RuntimeError:
                continue  # saved repo moved or deleted: drop it
            if root not in self.repos:
                self.repos.append(root)
        last = cfg.get("last")
        self.current: Path | None = None
        if extra_repos and self.repos:
            self.current = extra_repos[0]
        elif last and Path(last) in self.repos:
            self.current = Path(last)
        elif self.repos:
            self.current = self.repos[0]
        self.staged = False
        self.hint_for: str | None = None
        self.mode = "list"  # list | changes | files
        self._files: list[tuple[str, str, str]] = []
        self._selected: str | None = None
        self._sig: str | None = None
        self._shown_path: str | None = None

    # ---- layout ----
    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            with Vertical(id="sidebar"):
                yield Label("REPOS", classes="section")
                yield PathInput(placeholder="+ add repo path, Tab completes", id="add")
                yield Static("", id="hints")
                yield ListView(id="repos")
                yield Label("CHANGES", classes="section")
                with VerticalScroll(id="files-scroll"):
                    yield ListView(id="files")
                    yield Tree("changes", id="tree")
                    yield FsTree(self.current or Path("."), id="fs")
            with VerticalScroll(id="diff-pane"):
                yield Static("", id="diff")
        yield Footer()

    def on_mount(self) -> None:
        self.title = "gitdiff"
        tree = self.query_one("#tree", Tree)
        tree.show_root = False
        tree.guide_depth = 3
        self.query_one("#fs", FsTree).guide_depth = 3
        repos_lv = self.query_one("#repos", ListView)
        for r in self.repos:
            repos_lv.append(RepoItem(r))
        if self.current:
            repos_lv.index = self.repos.index(self.current)
        else:
            self._message("No repos. Press a and enter a path.")
        self.action_focus_files()  # not the add box, or it swallows q/t/s
        self.set_interval(POLL_SECONDS, self.action_poll)
        self.action_refresh()

    # ---- repo management ----
    def _save(self) -> None:
        CONFIG.write_text(
            json.dumps({"repos": [str(r) for r in self.repos],
                        "last": str(self.current) if self.current else None}, indent=2),
            encoding="utf-8",
        )

    def action_add_repo(self) -> None:
        self.query_one("#add", Input).focus()

    def action_focus_files(self) -> None:
        self.query_one({"list": "#files", "changes": "#tree", "files": "#fs"}[self.mode]).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.value != self.hint_for:  # user typed: candidates are stale
            self.query_one("#hints", Static).display = False

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if not event.value.strip():
            return
        try:
            root = repo_root(event.value)
        except RuntimeError as e:
            self.notify(str(e), severity="error")
            return
        event.input.value = ""
        lv = self.query_one("#repos", ListView)
        if root not in self.repos:
            self.repos.append(root)
            lv.append(RepoItem(root))
        self.current = root
        self._save()
        lv.index = self.repos.index(root)
        self._switch_repo()
        self.action_focus_files()

    def action_remove_repo(self) -> None:
        if not self.current or self.current not in self.repos:
            return
        lv = self.query_one("#repos", ListView)
        idx = self.repos.index(self.current)
        self.repos.pop(idx)
        lv.remove_items([idx])
        self.current = self.repos[min(idx, len(self.repos) - 1)] if self.repos else None
        self._save()
        if self.current:
            lv.index = self.repos.index(self.current)
        self._switch_repo()

    def _switch_repo(self) -> None:
        self._sig = None
        self._shown_path = None
        self._selected = None
        self.title = "gitdiff"
        self._files = []
        self.query_one("#files", ListView).clear()
        self.query_one("#tree", Tree).clear()
        if not self.current:
            self.sub_title = ""
            self._message("No repos. Press a and enter a path.")
            return
        self.sub_title = str(self.current)
        self.action_poll()

    def _message(self, text: str, style: str = "dim") -> None:
        self.query_one("#diff", Static).update(Text(text, style=style))

    # ---- polling ----
    def action_refresh(self) -> None:
        self._sig = None  # force redraw
        self.action_poll()

    @work(thread=True, exclusive=True)
    def action_poll(self) -> None:
        counts: dict[Path, int | str] = {}
        selected = None
        for repo in list(self.repos):
            try:
                files, sig = snapshot(repo)
            except (RuntimeError, OSError) as e:
                counts[repo] = "!"
                if repo == self.current:
                    self.call_from_thread(self._message, str(e), "red")
                continue
            counts[repo] = len(files)
            if repo == self.current and sig != self._sig:
                selected = (repo, files, sig)
        self.call_from_thread(self._apply, counts, selected)

    def _apply(self, counts, selected) -> None:
        for item in self.query_one("#repos", ListView).children:
            if isinstance(item, RepoItem) and item.path in counts:
                item.set_count(counts[item.path])
        if not selected:
            return
        repo, files, sig = selected
        if repo != self.current:
            return  # user switched repo while git was running
        self._sig = sig
        self._files = files
        self._render_files()

    def _render_files(self) -> None:
        lv = self.query_one("#files", ListView)
        tree = self.query_one("#tree", Tree)
        fs = self.query_one("#fs", FsTree)
        lv.display = self.mode == "list"
        tree.display = self.mode == "changes"
        fs.display = self.mode == "files"
        files, sel = self._files, self._selected
        fs.status = {f[2]: Change(*f) for f in files}
        fs.dirs = {"/".join(f[2].split("/")[:i]) for f in files for i in range(1, len(f[2].split("/")))}
        if self.mode == "files":
            if fs.path != self.current:
                fs.path = self.current
            else:
                fs.reload()
            return
        if not files:
            lv.clear()
            tree.clear()
            self._shown_path = None
            self.title = "gitdiff"
            self._message("No changes.")
            return
        if self.mode == "list":
            lv.clear()
            for x, y, path in files:
                lv.append(FileItem(x, y, path))
            lv.index = next((i for i, f in enumerate(files) if f[2] == sel), 0)
            return
        collapsed: set = set()
        walk_collapsed(tree.root, collapsed)
        root: dict = {}
        for x, y, path in files:
            *dirs, name = path.split("/")
            d = root
            for part in dirs:
                d = d.setdefault(part, {})
            d[name] = Change(x, y, path)
        tree.clear()
        leaves: dict = {}
        build_tree(tree.root, root, "", collapsed, leaves)
        target = leaves.get(sel) or next(iter(leaves.values()))
        # a leaf inside a collapsed folder has no cursor line: keep the cursor where it is
        node, visible = target.parent, True
        while node is not None and node is not tree.root:
            visible = visible and node.is_expanded
            node = node.parent
        if visible:
            tree.call_after_refresh(tree.move_cursor, target)

    # ---- diff view ----
    def action_toggle_staged(self) -> None:
        self.staged = not self.staged
        self._shown_path = None
        self._show(next((Change(*f) for f in self._files if f[2] == self._selected), None))

    def action_toggle_tree(self) -> None:
        self.mode = {"list": "changes", "changes": "files", "files": "list"}[self.mode]
        self.sub_title = f"{self.current or ''}  [{self.mode}]"
        self._render_files()
        self.action_focus_files()

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        self._tree_pick(event.node)

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        self._tree_pick(event.node)

    def _tree_pick(self, node) -> None:
        if isinstance(node.tree, FsTree):
            entry = node.data
            if entry is not None and entry.path.is_file():
                self._show_path(entry.path)
        elif isinstance(node.data, Change):
            self._show(node.data)

    def _show_path(self, path: Path) -> None:
        """Full-tree click: diff for changed files, highlighted content for the rest."""
        rel = path.relative_to(self.current).as_posix()
        change = next((Change(*f) for f in self._files if f[2] == rel), None)
        if change:
            self._show(change)
            return
        self._selected = rel
        self.title = str(path)
        try:
            text, note = read_preview(path)
        except OSError as e:
            self._message(str(e), "red")
            return
        if text is None:
            self._message(note)
            return
        code = Syntax(text, Syntax.guess_lexer(path.name, text), line_numbers=True,
                      theme="ansi_dark", word_wrap=False, background_color="default")
        self._render(Group(Text(note, style="dim"), code) if note else code, rel)

    def _render(self, renderable, key: str) -> None:
        pane = self.query_one("#diff-pane")
        same = key == self._shown_path
        y = pane.scroll_y
        self._shown_path = key
        self.query_one("#diff", Static).update(renderable)
        if same:
            self.call_after_refresh(pane.scroll_to, y=y, animate=False)
        else:
            pane.scroll_home(animate=False)

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        self._on_pick(event.list_view, event.item)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        self._on_pick(event.list_view, event.item)

    def _on_pick(self, lv: ListView, item) -> None:
        if lv.id == "repos":
            if isinstance(item, RepoItem) and item.path != self.current:
                self.current = item.path
                self._save()
                self._switch_repo()
        elif lv.id == "files":
            self._show(item)

    def _show(self, item) -> None:
        if not isinstance(item, (FileItem, Change)) or not self.current:
            return
        self._selected = item.path
        self.title = str(self.current / item.path)
        try:
            if item.x == "?" and item.y == "?":
                body = (self.current / item.path).read_text(encoding="utf-8", errors="replace")
                diff = f"--- /dev/null\n+++ b/{item.path}\n" + "".join(
                    f"+{ln}\n" for ln in body.splitlines()
                )
            else:
                args = ["diff", "--no-color"]
                if self.staged:
                    args.append("--cached")
                diff = git(self.current, *args, "--", item.path)
        except (RuntimeError, OSError) as e:
            self._message(str(e), "red")
            return
        if not diff.strip():
            which = "staged" if self.staged else "unstaged"
            self._message(f"No {which} diff for {item.path}. Press s to toggle.")
            return
        self._render(
            Syntax(diff, "diff", theme="ansi_dark", word_wrap=False, background_color="default"),
            item.path,
        )


def main() -> None:
    extra = []
    for arg in sys.argv[1:]:
        try:
            extra.append(repo_root(arg))
        except RuntimeError as e:
            sys.exit(str(e))
    GitDiffApp(extra).run()


if __name__ == "__main__":
    main()
