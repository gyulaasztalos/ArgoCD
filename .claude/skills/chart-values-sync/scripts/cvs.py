#!/usr/bin/env python3
"""chart-values-sync: keep an app's values.yaml a copy of the upstream chart's
values.yaml with the owner's customizations applied on top.

Subcommands (run with `python3 -I cvs.py <cmd> --help`):

  charts  APP                 list the upstream charts of an app and their values files
  analyze APP [--chart C]     find the chart version the file was last synced to (the
                              "base"), list the customizations against it, and what
                              changed upstream between the base and the target version
  merge   APP [--chart C]     write <work>/merged.yaml: the target version's upstream
                              values.yaml with every customization copied in, text and
                              comments of the owner's file preserved (--write puts it
                              in the repo instead)
  verify  APP [--chart C]     compare the old file (git HEAD) and the new one (working
                              tree): customizations kept, render on the target chart
                              unchanged
  sync [APP...] --out DIR     for CI: for every app whose chart version moved past its values
                              file, write the synced file and a PR text to DIR; touches nothing else
  api-versions [--write]      the live cluster's API list, which CI renders with (config.json)
  render-diff APP --from V1 --to V2 [--from-values REF]
                              rendered diff of an upgrade (old chart + old values vs new
                              chart + new values), e.g. before merging a major bump

Only the Python standard library is used; YAML is read through `yq -o=json`.
Charts come from `helm pull` (classic repos and OCI) and are cached in the work dir.
"""

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

REPO_ROOT = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True,
                           text=True, check=True).stdout.strip()
WORK_ROOT = os.environ.get("CVS_WORK") or os.path.join(tempfile.gettempdir(), "chart-values-sync")
CONFIG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")
PULL_ATTEMPTS = 4              # tries per chart download
PULL_RETRY_WAIT = 5            # seconds before the second try, doubled for each further one
PULL_WORKERS = 6               # chart downloads at the same time
EMPTY_VALUES = ("", None, {}, [])
IMAGE_TAG_KEYS = ("tag", "digest")
# helm's answers for a version that is not there: classic repos, then OCI registries.
VERSION_GONE_RE = re.compile(r"not found in .* repository|no chart version found|manifest unknown|: not found$")
UPSTREAM_ANNOTATION_RE = re.compile(r"^##\s*@(param|section|skip|extra)\b")
COMMENTED_KEY_RE = re.compile(r"^\s*#\s*(?P<key>[A-Za-z0-9_.\-/]+)\s*:(?:\s+(?P<value>.*))?$")

# Labels/annotations that change with every chart version and only add noise to a diff.
NOISE_LABELS = ("helm.sh/chart", "app.kubernetes.io/version", "chart", "heritage")


# --------------------------------------------------------------------------- helpers

class ChartVersionGone(RuntimeError):
    """The repository no longer offers this chart version (as opposed to a failed download)."""


def run(cmd, check=True, input_text=None):
    """Run a command, return stdout. Raise with stderr on failure."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, input=input_text)
    except FileNotFoundError as error:
        raise RuntimeError(f"{cmd[0]} is not installed") from error
    if check and proc.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}\n{proc.stderr.strip()}")
    return proc.stdout


def yaml_to_obj(text):
    """Parse one YAML document with yq (no PyYAML on the owner's Mac)."""
    out = run(["yq", "-o=json", "."], input_text=text)
    return json.loads(out) if out.strip() else {}


def yaml_docs(text):
    """Parse a multi-document YAML stream (helm template output) into a list."""
    out = run(["yq", "-o=json", "-I=0", "."], input_text=text)
    docs = []
    for line in out.splitlines():
        line = line.strip()
        if line and line != "null":
            docs.append(json.loads(line))
    return docs


def git_show(ref, path):
    return run(["git", "-C", REPO_ROOT, "show", f"{ref}:{path}"])


def read(path):
    with open(path) as handle:
        return handle.read()


def load_config():
    """config.json: per-app modes and what to render with when no cluster is reachable."""
    return json.loads(read(CONFIG_PATH))


def fmt_path(path):
    return ".".join(str(key) for key in path)


def short(value, limit=90):
    text = json.dumps(value, sort_keys=True)
    return text if len(text) <= limit else text[: limit - 3] + "..."


# --------------------------------------------------------------- app → chart sources

class Chart:
    """One upstream chart of an app, with the values file that customizes it."""

    def __init__(self, app, repo, name, version, values_path, release, namespace,
                 version_file, version_expr):
        self.app = app
        self.repo = repo
        self.name = name
        self.version = version
        self.values_path = values_path          # repo-relative
        self.release = release
        self.namespace = namespace
        # Where the version lives, for git history: [(file, yq expression)]. A kustomize
        # app also has its versions from before the move in application.yaml.
        self.version_sources = [(version_file, version_expr)]

    def __repr__(self):
        return f"{self.name} {self.version} ({self.values_path})"


def load_charts(app):
    """Read apps/<app>/application.yaml (and kustomization.yaml for kustomize apps)."""
    app_file = f"apps/{app}/application.yaml"
    spec = yaml_to_obj(read(os.path.join(REPO_ROOT, app_file)))
    release_default = spec["metadata"]["name"]
    namespace = spec["spec"]["destination"].get("namespace", "default")
    sources = spec["spec"].get("sources") or [spec["spec"]["source"]]
    charts = []
    for index, source in enumerate(sources):
        if source.get("chart"):
            helm = source.get("helm", {})
            files = [path.replace("$config/", "") for path in helm.get("valueFiles", [])]
            if not files:
                continue
            charts.append(Chart(app, source["repoURL"], source["chart"],
                                str(source["targetRevision"]), files[0],
                                helm.get("releaseName", release_default), namespace,
                                app_file,
                                f'(.spec.sources // [.spec.source]) | .[] | select(.chart == "{source["chart"]}") | .targetRevision'))
        elif source.get("path") == f"apps/{app}":
            kfile = f"apps/{app}/kustomization.yaml"
            kust = yaml_to_obj(read(os.path.join(REPO_ROOT, kfile)))
            for entry in kust.get("helmCharts", []):
                if not entry.get("valuesFile"):
                    continue
                chart = Chart(app, entry["repo"], entry["name"], str(entry["version"]),
                              f"apps/{app}/{entry['valuesFile']}",
                              entry.get("releaseName", entry["name"]),
                              entry.get("namespace", namespace), kfile,
                              f'.helmCharts[] | select(.name == "{entry["name"]}") | .version')
                chart.version_sources.append(
                    (app_file, f'(.spec.sources // [.spec.source]) | .[] | select(.chart == "{entry["name"]}") | .targetRevision'))
                charts.append(chart)
    return charts


def pick_chart(app, wanted):
    charts = load_charts(app)
    if not charts:
        sys.exit(f"{app}: no upstream chart with a values file (homelab-charts app?)")
    if wanted:
        charts = [chart for chart in charts if chart.name == wanted]
        if not charts:
            sys.exit(f"{app}: no chart named {wanted}")
    return charts


# ------------------------------------------------------------------- chart download

def chart_dir(chart, version):
    """The unpacked chart, downloaded once into the cache. The download lands in a temporary
    folder and is moved into place when complete, so the cache never holds half a chart; a
    cached folder without its two main files (an interrupted cleanup) is downloaded again."""
    target = os.path.join(WORK_ROOT, "charts", chart.name, version)
    unpacked = os.path.join(target, chart.name)
    if all(os.path.isfile(os.path.join(unpacked, name)) for name in ("Chart.yaml", "values.yaml")):
        return unpacked
    os.makedirs(os.path.join(WORK_ROOT, "charts", chart.name), exist_ok=True)
    partial = tempfile.mkdtemp(prefix=".partial-", dir=os.path.join(WORK_ROOT, "charts", chart.name))
    try:
        pull_chart(chart, version, partial)
        if os.path.isdir(target):
            shutil.rmtree(target)
        os.replace(partial, target)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    return unpacked


def pull_chart(chart, version, destination):
    """helm pull with retries. A version the repository doesn't have is not retried."""
    if "://" in chart.repo and not chart.repo.startswith("oci://"):
        cmd = ["helm", "pull", chart.name, "--repo", chart.repo, "--version", version]
    else:
        # ArgoCD writes OCI repos without the scheme (registry-1.docker.io/bitnamicharts).
        repo = chart.repo if chart.repo.startswith("oci://") else f"oci://{chart.repo}"
        cmd = ["helm", "pull", f"{repo.rstrip('/')}/{chart.name}", "--version", version]
    wait = PULL_RETRY_WAIT
    for attempt in range(1, PULL_ATTEMPTS + 1):
        try:
            run(cmd + ["--untar", "--untardir", destination])
            return
        except RuntimeError as error:
            message = str(error).splitlines()[-1]
            if VERSION_GONE_RE.search(message):
                raise ChartVersionGone(f"{chart.name} {version}: {message}") from error
            if attempt == PULL_ATTEMPTS:
                raise RuntimeError(f"{chart.name} {version}: download failed {PULL_ATTEMPTS} times: {message}") from error
            print(f"{chart.name} {version}: download failed (try {attempt}): {message}", file=sys.stderr)
            shutil.rmtree(destination, ignore_errors=True)
            os.makedirs(destination, exist_ok=True)
            time.sleep(wait)
            wait *= 2


def prefetch(chart, versions):
    """Download several versions at the same time. Errors surface later, where each is used."""
    def fetch(version):
        try:
            chart_dir(chart, version)
        except RuntimeError:
            pass
    with ThreadPoolExecutor(PULL_WORKERS) as pool:
        list(pool.map(fetch, versions))


def upstream_values_text(chart, version):
    return read(os.path.join(chart_dir(chart, version), "values.yaml"))


def deep_merge(base, override):
    """Helm-style merge: override wins, maps merge recursively."""
    if not isinstance(base, dict) or not isinstance(override, dict):
        return override
    merged = dict(base)
    for key, value in override.items():
        merged[key] = deep_merge(base.get(key), value) if key in base else value
    return merged


def subchart_values(chart_path):
    """{key: default values} of the chart's dependencies (charts/*.tgz or dirs), by alias."""
    out = {}
    meta = yaml_to_obj(read(os.path.join(chart_path, "Chart.yaml")))
    deps = {dep["name"]: dep.get("alias", dep["name"]) for dep in meta.get("dependencies") or []}
    sub_dir = os.path.join(chart_path, "charts")
    if not deps or not os.path.isdir(sub_dir):
        return out
    for entry in sorted(os.listdir(sub_dir)):
        path = os.path.join(sub_dir, entry)
        text = None
        if entry.endswith(".tgz"):
            with tarfile.open(path) as archive:
                for member in archive.getmembers():
                    parts = member.name.split("/")
                    if len(parts) == 2 and parts[1] == "values.yaml":
                        text = archive.extractfile(member).read().decode()
                        name = parts[0]
                        break
        elif os.path.isfile(os.path.join(path, "values.yaml")):
            text = read(os.path.join(path, "values.yaml"))
            name = entry
        if text is not None and name in deps:
            out[deps[name]] = yaml_to_obj(text) or {}
    return out


def parent_flat(chart, version):
    """Flattened defaults of the chart's own values.yaml, without sub-chart defaults: the
    file the owner copies. Used for coverage, where sub-chart keys would skew the share."""
    cache = os.path.join(WORK_ROOT, "charts", chart.name, version, "values.json")
    if not os.path.exists(cache):
        values = yaml_to_obj(upstream_values_text(chart, version)) or {}
        with open(cache, "w") as handle:
            json.dump(values, handle)
    return flatten(json.loads(read(cache)))


def upstream_flat(chart, version):
    """Flattened upstream defaults of a version, sub-chart defaults merged in under their
    key (as helm does), cached as JSON next to the chart."""
    cache = os.path.join(WORK_ROOT, "charts", chart.name, version, "values-merged.json")
    if not os.path.exists(cache):
        values = yaml_to_obj(upstream_values_text(chart, version)) or {}   # pulls the chart first
        for key, defaults in subchart_values(chart_dir(chart, version)).items():
            values[key] = deep_merge(defaults, values.get(key) or {})
        with open(cache, "w") as handle:
            json.dump(values, handle)
    return flatten(json.loads(read(cache)))


def map_paths(flat):
    """Every path that is a mapping (an ancestor of some leaf) or an empty-map leaf."""
    paths = set()
    for path, value in flat.items():
        for depth in range(1, len(path)):
            paths.add(path[:depth])
        if value == {} or value is None:
            paths.add(path)
    return paths


def history_versions(chart, limit=40):
    """Chart versions the app pinned in git history, newest first (base candidates)."""
    if run(["git", "-C", REPO_ROOT, "rev-parse", "--is-shallow-repository"]).strip() == "true":
        # Without history the pinned version is the only candidate, so every file would
        # look already synced.
        raise RuntimeError("the git clone is shallow: fetch the full history first")
    versions = []
    for version_file, version_expr in chart.version_sources:
        commits = run(["git", "-C", REPO_ROOT, "log", "--format=%H", "-n", "400", "--",
                       version_file]).split()
        for commit in commits:
            if len(versions) >= limit:
                break
            try:
                text = git_show(commit, version_file)
                version = run(["yq", version_expr], input_text=text).strip()
            except RuntimeError:
                continue
            if version and version != "null" and version not in versions:
                versions.append(version)
    if chart.version not in versions:
        versions.insert(0, chart.version)
    return versions


# ------------------------------------------------------------------- semantic diff

def flatten(obj, prefix=()):
    """Leaf paths → values. Lists and empty maps are leaves (compared whole)."""
    out = {}
    if isinstance(obj, dict) and obj:
        for key, value in obj.items():
            out.update(flatten(value, prefix + (key,)))
    else:
        out[prefix] = obj
    return out


def has_ancestor_leaf(path, flat):
    """True when an ancestor of path is a leaf in flat (e.g. upstream `resources: {}`)."""
    return any(path[:depth] in flat for depth in range(1, len(path)))


def customizations(mine_flat, upstream_flat):
    """Leaves of mine that differ from upstream or do not exist there. An empty map over an
    upstream map is ignored: helm merges it away (unlike null, which deletes)."""
    upstream_maps = {path[:depth] for path in upstream_flat for depth in range(1, len(path))}
    return {path: value for path, value in mine_flat.items()
            if (path not in upstream_flat or upstream_flat[path] != value)
            and not (value == {} and path in upstream_maps)}


def template_mentions(chart_path, key_path):
    """Does a template read the key? Matches `.Values.<top key>` (upstream often has a key
    only as a comment, e.g. `# podDnsConfig:`) or the last two keys of the path."""
    needles = [f".Values.{key_path[0]}", "." + ".".join(str(key) for key in key_path[-2:])]
    for root, _dirs, files in os.walk(chart_path):
        if "templates" not in root:
            continue
        for name in files:
            if name.endswith((".yaml", ".tpl", ".yml", ".txt")):
                text = read(os.path.join(root, name))
                if any(needle in text for needle in needles):
                    return True
    return False


# ---------------------------------------------------- line-based YAML node locator

KEY_RE = re.compile(r"""^(?P<indent>\s*)(?P<key>"[^"]*"|'[^']*'|[^\s#'"\-][^#]*?|-[^\s][^#]*?)\s*:(?:\s+(?P<rest>.*))?$""")


def split_comment(rest):
    """Split an inline value from its trailing comment, respecting quotes."""
    quote = None
    for index, char in enumerate(rest):
        if quote:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or rest[index - 1] in " \t"):
            return rest[:index].rstrip(), rest[index:]
    return rest.rstrip(), ""


def significant(line):
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#") and stripped not in ("---", "...")


def indent_of(line):
    return len(line) - len(line.lstrip(" "))


class Node:
    def __init__(self, path, line, indent, value, comment, end, kind):
        self.path = path          # tuple of keys
        self.line = line          # index of the key line
        self.indent = indent
        self.value = value        # inline value text ('' when the value is a block)
        self.comment = comment    # trailing comment on the key line
        self.end = end            # last line index of the node (inclusive)
        self.kind = kind          # scalar | map | seq | blockscalar | null


def index_nodes(lines):
    """Map path → Node for every block-mapping key outside sequences and block scalars."""
    nodes = {}
    stack = []                     # (indent, key)
    skip_until = -1
    count = len(lines)
    for number, line in enumerate(lines):
        if number <= skip_until or not significant(line):
            continue
        match = KEY_RE.match(line)
        if not match or line.lstrip().startswith("- "):
            continue
        indent = len(match.group("indent"))
        key = match.group("key").strip()
        if key[:1] in "\"'":
            key = key[1:-1]
        value, comment = split_comment(match.group("rest") or "")
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = tuple(item[1] for item in stack) + (key,)

        # Find the next significant line to learn what kind of value this is.
        following = number + 1
        while following < count and not significant(lines[following]):
            following += 1
        nxt = lines[following] if following < count else ""
        nxt_indent = indent_of(nxt) if following < count else -1
        if value.startswith(("|", ">")):
            kind = "blockscalar"
        elif value:
            kind = "scalar"
        elif following < count and nxt.lstrip().startswith("- ") and nxt_indent >= indent:
            kind = "seq"
        elif following < count and nxt_indent > indent:
            kind = "map"
        else:
            kind = "null"

        # The node spans every following line that belongs to it. Trailing comments belong to
        # it only up to the first comment at the key's own indent or less: from there on they
        # document the next key (`# -- Additional volumes` / `# volumes: []` / `  # - name: x`).
        end = number
        closed = False
        scan = number + 1
        while scan < count:
            text = lines[scan]
            if significant(text):
                text_indent = indent_of(text)
                inside = text_indent > indent or (
                    kind == "seq" and text_indent == indent and text.lstrip().startswith("- "))
                if not inside:
                    break
                end = scan
                closed = False
            elif text.strip().startswith("#") and indent_of(text) <= indent:
                closed = True
            elif text.strip().startswith("#") and not closed and kind in ("map", "seq", "blockscalar"):
                end = scan
            scan += 1
        if kind == "map" and nxt.strip() in ("{}", "[]"):
            # `resources:` + `{}` on the next line (helm create's layout): an empty value.
            kind = "flowempty"
            value = nxt.strip()
        if kind == "map":
            stack.append((indent, key))
        elif kind in ("seq", "blockscalar"):
            skip_until = end
        nodes[path] = Node(path, number, indent, value, comment, end, kind)
    return nodes


OWN_COMMENTS = set()     # line numbers (0-based) of the owner's own comments, set per merge


def leading_own_comments(lines, node):
    """First line of the owner's own comment block directly above the key: own comments
    and bare `#` separators, stopping at the first upstream comment or non-comment."""
    start = node.line
    scan = node.line - 1
    while scan >= 0 and lines[scan].strip().startswith("#"):
        if scan in OWN_COMMENTS or lines[scan].strip() == "#":
            scan -= 1
            continue
        break
    first = scan + 1
    # Only keep the block when it holds an own comment; trim leading bare `#` lines.
    if not any(number in OWN_COMMENTS for number in range(first, start)):
        return start
    while first < start and lines[first].strip() == "#" and first not in OWN_COMMENTS:
        first += 1
    return first


def comments_already_above(target_lines, target, mine_lines, source, at=None):
    """True when the owner's comment block for `source` already sits right above the spot."""
    first = leading_own_comments(mine_lines, source)
    if first == source.line:
        return False
    block = [line.strip() for line in mine_lines[first: source.line]]
    spot = target.line if target is not None else at
    above = [line.strip() for line in target_lines[max(0, spot - len(block)): spot]]
    return above == block


def node_text(lines, node, new_indent, with_comments=True):
    """The node's lines (plus the owner's own comments right above it), re-indented so the
    key sits at new_indent."""
    shift = new_indent - node.indent
    out = []
    first = leading_own_comments(lines, node) if with_comments else node.line
    for line in lines[first: node.end + 1]:
        if not line.strip():
            out.append("")
        elif shift >= 0:
            out.append(" " * shift + line)
        else:
            out.append(line[min(-shift, indent_of(line)):])
    while out and not out[-1].strip():
        out.pop()
    return out


def trailing_example_comments(lines, node):
    """Commented-out examples right below an empty inline value (`resources: {}` + `# requests:`),
    including those written at the key's own indent: list items (`args: []` + `#  - "--x"`) and
    lines indented after the `#` (`#  limits:`, `#   expr: |`). `# -- doc` lines never match."""
    end = node.end
    scan = node.line + 1
    while scan < len(lines) and lines[scan].strip().startswith("#"):
        line = lines[scan]
        nested = indent_of(line) > node.indent
        example = indent_of(line) == node.indent and re.match(r"^\s*#(\s+- |\s{2,}\S)", line)
        if not (nested or example):
            break
        end = scan
        scan += 1
    return end


def comment_run(lines, first):
    """The comment lines from line `first` on, up to the first line that is not a comment."""
    last = first
    while last < len(lines) and lines[last].strip().startswith("#"):
        last += 1
    return [line.rstrip() for line in lines[first:last]]


def drop_removed_examples(lines, mine_lines, mine_nodes, base_text, result):
    """Upstream shows an example below a key it leaves empty or commented out
    (`resources: {}` + `# requests:`, `# persistence:` + `#   enabled: true`). An owner who
    set the key and deleted the example doesn't want it back: drop the comment lines right
    below a customized node that the base has and the owner's file no longer has there.
    Only for keys the base does not fill in, only blocks that end at a blank line, and never
    `## ...` or `# -- ...` lines, so docs and section headings are not touched."""
    base_lines = base_text.splitlines()
    base_nodes = index_nodes(base_lines)
    base_examples = {line.rstrip() for line in base_lines if re.match(r"^\s*#(?!#| --)", line)}
    anchors = set()
    for path, _value in result["rows"]["apply"]:
        for depth in range(1, len(path) + 1):
            node = base_nodes.get(path[:depth])
            if node is None or (node.kind in ("scalar", "null", "flowempty")
                                and node.value in ("{}", "[]", "", "null", "~")):
                anchors.add(path[:depth])
                break
    nodes = index_nodes(lines)
    drop = set()
    for path in anchors:
        if path not in nodes or path not in mine_nodes:
            continue
        first = nodes[path].end + 1
        run = comment_run(lines, first)
        after = first + len(run)
        if after < len(lines) and lines[after].strip():
            continue
        kept = set(comment_run(mine_lines, mine_nodes[path].end + 1))
        drop.update(first + offset for offset, line in enumerate(run)
                    if line in base_examples and line not in kept)
    return [line for number, line in enumerate(lines) if number not in drop]


def apply_customization(target_lines, mine_lines, mine_nodes, path):
    """Copy mine's node for `path` into target_lines. Returns (lines, note)."""
    target_nodes = index_nodes(target_lines)
    if path in target_nodes:
        anchor = path
    else:
        anchor = None
        for depth in range(len(path) - 1, 0, -1):
            if path[:depth] in target_nodes:
                anchor = path[:depth]
                break
    if anchor is None:
        # Brand-new top-level key: put it where upstream shows it as a commented example
        # (`# hostname: rancher.my.org`), else append it at the end of the file.
        source = mine_nodes.get(path[:1])
        if not source:
            return target_lines, f"manual: {fmt_path(path)} not found in either file"
        placeholder = commented_placeholder(target_lines, path[0], 0, 0, len(target_lines) - 1)
        if placeholder is not None:
            return (target_lines[:placeholder] + node_text(mine_lines, source, 0)
                    + target_lines[placeholder + 1:]), "replaced upstream's commented example"
        return target_lines + [""] + node_text(mine_lines, source, 0), "appended at end of file"

    target = target_nodes[anchor]
    if anchor == path or target.kind in ("scalar", "null", "blockscalar", "seq", "flowempty"):
        # Replace the whole target node with mine's node of the same path.
        source = mine_nodes.get(anchor)
        if not source:
            return target_lines, f"manual: {fmt_path(anchor)} missing in the owner's file"
        end = target.end
        if target.kind in ("scalar", "null") and target.value in ("{}", "[]", "", "null", "~"):
            end = max(end, trailing_example_comments(target_lines, target))
        replacement = node_text(mine_lines, source, target.indent,
                                with_comments=not comments_already_above(target_lines, target, mine_lines, source))
        if target.kind == "scalar" and source.kind == "scalar" and not source.comment and target.comment:
            # Keep upstream's trailing comment (`# @schema ...`) on a changed scalar.
            replacement[0] = f"{replacement[0]}  {target.comment}"
        return target_lines[: target.line] + replacement + target_lines[end + 1:], "replaced"

    # Target has a mapping with children: insert mine's child node at the end of it.
    child = path[: len(anchor) + 1]
    source = mine_nodes.get(child)
    if not source:
        return target_lines, f"manual: {fmt_path(child)} missing in the owner's file"
    child_indent = None
    for node in target_nodes.values():
        if node.path[:-1] == anchor and len(node.path) == len(anchor) + 1:
            child_indent = node.indent
            break
    if child_indent is None:
        child_indent = target.indent + 2
    # Keep the owner's order: insert before the first later sibling (in the owner's file)
    # that upstream also has, above that sibling's own comment lines; else at the end.
    placeholder = commented_placeholder(target_lines, child[-1], child_indent, target.line + 1, target.end)
    if placeholder is not None:
        text = node_text(mine_lines, source, child_indent,
                         with_comments=not comments_already_above(target_lines, None, mine_lines, source, placeholder))
        return (target_lines[:placeholder] + text + target_lines[placeholder + 1:]), f"inserted under {fmt_path(anchor)}"
    insert_at = target.end + 1
    later = sorted((node for node in mine_nodes.values()
                    if node.path[:-1] == anchor and node.line > source.line), key=lambda node: node.line)
    for sibling in later:
        if sibling.path in target_nodes:
            insert_at = target_nodes[sibling.path].line
            while insert_at > target.line + 1 and target_lines[insert_at - 1].strip().startswith("#"):
                insert_at -= 1
            break
    else:
        # No later sibling upstream has: if the owner's node is followed by upstream comment
        # lines (an example block) inside the same map, stay above them as in the owner's file.
        follow = source.end + 1
        while follow < len(mine_lines) and (not mine_lines[follow].strip() or follow in OWN_COMMENTS):
            follow += 1
        if follow < len(mine_lines) and mine_lines[follow].strip().startswith("#"):
            wanted = mine_lines[follow].strip()
            hits = [n for n in range(target.line + 1, target.end + 1) if target_lines[n].strip() == wanted]
            if len(hits) == 1:
                insert_at = hits[0]
    with_comments = not comments_already_above(target_lines, None, mine_lines, source, insert_at)
    text = node_text(mine_lines, source, child_indent, with_comments=with_comments)
    first = leading_own_comments(mine_lines, source) if with_comments else source.line
    if first > 0 and not mine_lines[first - 1].strip() and insert_at > 0 and target_lines[insert_at - 1].strip():
        text = [""] + text          # keep the blank line the owner had above the block
    return (target_lines[:insert_at] + text + target_lines[insert_at:]), f"inserted under {fmt_path(anchor)}"


def commented_placeholder(lines, key, indent, first, last):
    """Line number of upstream's single commented example `# key: ...` at `indent` between
    first and last, or None."""
    pattern = re.compile(r"^" + " " * indent + r"#\s?" + re.escape(str(key)) + r"\s*:")
    hits = [n for n in range(first, last + 1) if n < len(lines) and pattern.match(lines[n])]
    return hits[0] if len(hits) == 1 else None


# ------------------------------------------------------------------------- render

_CLUSTER = {}


def cluster_info():
    """kube version + API versions as ArgoCD passes them to helm: from the live cluster (cached),
    else from config.json. Only a live answer is cached."""
    if _CLUSTER:
        return _CLUSTER
    cache = os.path.join(WORK_ROOT, "cluster.json")
    if os.path.exists(cache):
        _CLUSTER.update(json.loads(read(cache)))
        return _CLUSTER
    try:
        version = json.loads(run(["kubectl", "version", "-o", "json"]))["serverVersion"]["gitVersion"]
        version = version.split("+")[0].lstrip("v")
        apis = run(["kubectl", "api-versions"]).split()
    except (RuntimeError, KeyError, json.JSONDecodeError):
        _CLUSTER.update(offline_cluster_info())
        return _CLUSTER
    _CLUSTER.update({"kube_version": version, "api_versions": apis})
    os.makedirs(WORK_ROOT, exist_ok=True)
    with open(cache, "w") as handle:
        json.dump(_CLUSTER, handle)
    return _CLUSTER


def offline_cluster_info():
    """The k3s version Renovate tracks in the Ansible vars, and the API list in config.json
    (refresh it with `cvs.py api-versions --write`)."""
    config = load_config()
    source = config["kube_version_from"]
    match = re.search(rf"^{re.escape(source['key'])}:\s*v?([0-9.]+)", read(os.path.join(REPO_ROOT, source["file"])), re.M)
    if not match:
        raise RuntimeError(f"no {source['key']} in {source['file']}")
    print(f"no cluster reachable: rendering for Kubernetes {match.group(1)} with the API list of config.json",
          file=sys.stderr)
    return {"kube_version": match.group(1), "api_versions": config["api_versions"]}


def render(chart, version, values_text):
    """helm template the chart version with the given values; return parsed docs."""
    info = cluster_info()
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
        handle.write(values_text)
        values_file = handle.name
    cmd = ["helm", "template", chart.release, chart_dir(chart, version), "-f", values_file,
           "--namespace", chart.namespace, "--include-crds"]
    if info["kube_version"]:
        cmd += ["--kube-version", info["kube_version"]]
    for api in info["api_versions"]:
        cmd += ["--api-versions", api]
    try:
        return yaml_docs(run(cmd))
    finally:
        os.unlink(values_file)


def scrub(doc):
    """Drop per-version noise labels so a diff shows real changes."""
    def clean(meta):
        for field in ("labels", "annotations"):
            if isinstance(meta.get(field), dict):
                for key in NOISE_LABELS:
                    meta[field].pop(key, None)
    if isinstance(doc.get("metadata"), dict):
        clean(doc["metadata"])
    template = doc.get("spec", {}).get("template", {}) if isinstance(doc.get("spec"), dict) else {}
    if isinstance(template, dict) and isinstance(template.get("metadata"), dict):
        clean(template["metadata"])
    return doc


def redact(doc):
    """A Secret with its values replaced by a hash: a diff shows that one changed, not what it is."""
    if doc.get("kind") != "Secret":
        return doc
    out = dict(doc)
    for field in ("data", "stringData"):
        if isinstance(out.get(field), dict):
            out[field] = {key: "sha256:" + hashlib.sha256(str(value).encode()).hexdigest()[:12]
                          for key, value in out[field].items()}
    return out


def doc_key(doc):
    meta = doc.get("metadata") or {}
    return (doc.get("kind", "?"), meta.get("namespace", ""), meta.get("name", "?"))


def diff_renders(old_docs, new_docs, max_lines=400):
    old = {doc_key(doc): redact(scrub(doc)) for doc in old_docs}
    new = {doc_key(doc): redact(scrub(doc)) for doc in new_docs}
    report = []
    for key in sorted(set(old) - set(new)):
        report.append(f"REMOVED  {key[0]} {key[1]}/{key[2]}")
    for key in sorted(set(new) - set(old)):
        report.append(f"ADDED    {key[0]} {key[1]}/{key[2]}")
    body = []
    for key in sorted(set(old) & set(new)):
        if old[key] == new[key]:
            continue
        report.append(f"CHANGED  {key[0]} {key[1]}/{key[2]}")
        if key[0] == "CustomResourceDefinition":
            continue
        body += list(difflib.unified_diff(
            json.dumps(old[key], indent=1, sort_keys=True).splitlines(),
            json.dumps(new[key], indent=1, sort_keys=True).splitlines(),
            f"old {key[0]}/{key[2]}", f"new {key[0]}/{key[2]}", lineterm="", n=2))
    if len(body) > max_lines:
        body = body[:max_lines] + [f"... {len(body) - max_lines} more diff lines"]
    return report, body


# ---------------------------------------------------------------------- analysis

def analyze_chart(chart, values_text, target_version):
    mine = flatten(yaml_to_obj(values_text))
    target = upstream_flat(chart, target_version)

    # The base is the version whose upstream file explains the owner's file with the
    # fewest customizations; ties go to the version the file holds most keys of, then most
    # lines of. A version the repository dropped is skipped, but a failed download is an
    # error: without the real base another version would win and defaults pass as customizations.
    my_lines = {line.strip() for line in values_text.splitlines()}
    scores = []
    text_match = {}
    versions = history_versions(chart)
    prefetch(chart, versions)
    for version in versions:
        try:
            upstream = upstream_flat(chart, version)
        except ChartVersionGone as error:
            scores.append((version, None, str(error).splitlines()[-1]))
            continue
        own = parent_flat(chart, version)
        present = sum(1 for path in own if path in mine) / max(len(own), 1)
        upstream_lines = [line.strip() for line in upstream_values_text(chart, version).splitlines()]
        text_match[version] = sum(line in my_lines for line in upstream_lines) / max(len(upstream_lines), 1)
        scores.append((version, len(customizations(mine, upstream)), present))
    valid = [item for item in scores if item[1] is not None]
    if not valid:
        raise RuntimeError(f"{chart.name}: none of the pinned versions can be downloaded")
    base_version = min(valid, key=lambda item: (item[1], -item[2], -text_match[item[0]]))[0]
    base = upstream_flat(chart, base_version)

    custom = customizations(mine, base)
    base_own = parent_flat(chart, base_version)
    coverage = sum(1 for path in base_own if path in mine) / max(len(base_own), 1)

    chart_path = chart_dir(chart, target_version)
    rows = {"apply": [], "drop_empty": [], "stale": [], "adopted": [], "conflict": [], "addition": []}
    target_maps = map_paths(target)
    for path, value in sorted(custom.items(), key=lambda item: fmt_path(item[0])):
        in_base = path in base or has_ancestor_leaf(path, base)
        in_target = path in target or has_ancestor_leaf(path, target)
        if not in_base and not in_target:
            if value in EMPTY_VALUES:
                rows["drop_empty"].append((path, value))
                continue
            # A key added under a map upstream has (grafana.ini, env, configs.cm, ports)
            # is the owner's addition; one whose parent upstream lacks is likely stale.
            parent_known = any(path[:depth] in target_maps for depth in range(1, len(path)))
            if parent_known or template_mentions(chart_path, path):
                rows["addition"].append((path, value))
                rows["apply"].append((path, value))
            else:
                rows["stale"].append((path, value, False))
            continue
        if path in target and target[path] == value:
            rows["adopted"].append((path, value))
            continue
        if path in base and path in target and base[path] != target[path]:
            rows["conflict"].append((path, base[path], target[path], value))
        elif path in base and not in_target:
            rows["conflict"].append((path, base[path], "<removed>", value))
        rows["apply"].append((path, value))

    # Upstream default changes the owner gets for free (not customized).
    default_changes = []
    for path in sorted(set(base) | set(target), key=fmt_path):
        if path in custom:
            continue
        if base.get(path, "<absent>") != target.get(path, "<absent>"):
            default_changes.append((path, base.get(path, "<absent>"), target.get(path, "<absent>")))

    # Comment lines of the owner's file that upstream (base) does not have.
    base_comments = set()
    for version, score, _ in valid:
        text = upstream_values_text(chart, version)
        base_comments.update(line.strip() for line in text.splitlines() if line.strip().startswith("#"))
    # Bitnami-style doc annotations (`## @param x.y ...`) are always upstream text, also when
    # the wording comes from a version older than the scanned history.
    custom_comments = [(number + 1, line.strip()) for number, line in enumerate(values_text.splitlines())
                       if line.strip().startswith("#") and line.strip() not in base_comments
                       and not UPSTREAM_ANNOTATION_RE.match(line.strip())]

    return {
        "chart": chart.name, "base": base_version, "target": target_version,
        "scores": scores, "coverage": coverage, "rows": rows,
        "default_changes": default_changes, "custom_comments": custom_comments,
    }


def print_analysis(chart, result):
    print(f"## {chart.app} / {chart.name}: {chart.values_path}")
    print(f"target {result['target']}, base (best match) {result['base']}, "
          f"file holds {result['coverage']:.0%} of the base's keys "
          f"({'full copy' if result['coverage'] > 0.6 else 'overrides only'})")
    print("base candidates (version: customizations/keys present): " + ", ".join(
        f"{version}: {score}/{present:.0%}" if score is not None else f"{version}: n/a"
        for version, score, present in result["scores"]))
    rows = result["rows"]
    print(f"\n### Customizations carried over ({len(rows['apply'])})")
    for path, value in rows["apply"]:
        print(f"  {fmt_path(path)} = {short(value)}")
    if rows["conflict"]:
        print("\n### Customized keys whose upstream default changed or was removed (check these)")
        for path, old, new, value in rows["conflict"]:
            print(f"  {fmt_path(path)}: upstream {short(old, 40)} -> {short(new, 40)}, yours {short(value, 40)}")
    if rows["addition"]:
        print(f"\n### Of those, your additions under upstream maps or read by templates ({len(rows['addition'])}; check they are still used)")
        for path, value in rows["addition"]:
            print(f"  {fmt_path(path)} = {short(value)}")
    if rows["adopted"]:
        print("\n### Upstream now defaults to your value (no longer a customization)")
        for path, value in rows["adopted"]:
            print(f"  {fmt_path(path)} = {short(value)}")
    if rows["stale"]:
        print("\n### Not in upstream values, parent unknown upstream, no template reads it (NOT carried over; confirm)")
        for path, value, _mentioned in rows["stale"]:
            print(f"  {fmt_path(path)} = {short(value)}")
    if rows["drop_empty"]:
        print("\n### Empty keys upstream does not have (dropped)")
        for path, value in rows["drop_empty"]:
            print(f"  {fmt_path(path)} = {short(value)}")
    changes = result["default_changes"]
    added = [item for item in changes if item[1] == "<absent>"]
    removed = [item for item in changes if item[2] == "<absent>"]
    changed = [item for item in changes if "<absent>" not in (item[1], item[2])]
    print(f"\n### Upstream changes {result['base']} -> {result['target']} on keys you did not customize")
    print(f"{len(added)} new keys (upstream defaults, no effect on the render), "
          f"{len(changed)} changed defaults, {len(removed)} removed keys")
    for path, old, new in changed:
        print(f"  changed  {fmt_path(path)}: {short(old, 50)} -> {short(new, 50)}")
    for path, old, _new in removed:
        print(f"  removed  {fmt_path(path)} (was {short(old, 50)})")
    if result["custom_comments"]:
        print("\n### Your own comment lines (merge copies those inside customized blocks; place the rest by hand)")
        for number, text in result["custom_comments"]:
            print(f"  L{number}: {text[:110]}")
    print()


def merged_text(chart, values_text, result, trimmed=False):
    target_text = upstream_values_text(chart, result["target"])
    lines = target_text.splitlines()
    if lines and lines[0].strip() == "---" and not values_text.lstrip().startswith("---"):
        lines = lines[1:]
    mine_lines = values_text.splitlines()
    mine_nodes = index_nodes(mine_lines)
    notes = []

    def file_order(item):
        # Apply in the owner's line order, so keys inserted under a map keep their order.
        path = item[0]
        for depth in range(len(path), 0, -1):
            if path[:depth] in mine_nodes:
                return mine_nodes[path[:depth]].line
        return len(mine_lines)

    OWN_COMMENTS.clear()
    OWN_COMMENTS.update(number - 1 for number, _text in result["custom_comments"])
    for path, _value in sorted(result["rows"]["apply"], key=file_order):
        lines, note = apply_customization(lines, mine_lines, mine_nodes, path)
        if note.startswith("manual") or note.startswith("appended"):
            notes.append(f"{fmt_path(path)}: {note}")
    lines, commented, consumed = comment_out_owner_removals(lines, values_text, mine_lines, mine_nodes, result, chart)
    lines, tags = comment_out_image_tags(lines, result)
    if tags:
        notes.append(f"image versions left to the chart (commented out): {', '.join(fmt_path(path) for path in tags)}")
    notes += [f"{fmt_path(path)}: commented out, as in your file ({text})" for path, text in commented]
    OWN_COMMENTS.difference_update(consumed)      # those `# key:` lines are handled above
    lines, unplaced, dropped = restore_own_comment_blocks(lines, mine_lines, mine_nodes, consumed)
    lines = drop_removed_examples(lines, mine_lines, mine_nodes, upstream_values_text(chart, result["base"]), result)
    if trimmed:
        lines, removed = trim_to_owner(lines, values_text, chart, result)
        notes.append(f"trimmed to your sections: {len(removed)} upstream blocks left out "
                     f"({', '.join(fmt_path(path) for path in removed[:8])}{', …' if len(removed) > 8 else ''})")
    notes += [f"own comment not re-placed (L{first + 1}-{last + 1}, {where}): {text}" for first, last, where, text in unplaced]
    notes += [f"dropped L{number + 1}: {text} (a commented copy of a key you set for real)" for number, text in dropped]
    OWN_COMMENTS.clear()
    return "\n".join(lines) + "\n", notes


def enclosing_node(nodes, number):
    """The deepest map node whose block contains line `number` (None at top level)."""
    best = None
    for node in nodes.values():
        if node.kind == "map" and node.line < number <= node.end:
            if best is None or len(node.path) > len(best.path):
                best = node
    return best


def node_ending_at(nodes, number):
    """The deepest node whose last line is `number`."""
    best = None
    for node in nodes.values():
        if node.end == number and (best is None or len(node.path) > len(best.path)):
            best = node
    return best


def trim_to_owner(lines, values_text, chart, result):
    """For an owner who keeps only part of a chart's values (loki: only what single-binary mode
    uses). Leave out of the merged file every block upstream had in the base version that the
    owner's file doesn't have, at any depth, and new upstream keys under a section the owner
    trimmed (one where the owner keeps under half of the base's keys). New keys under a section
    the owner keeps whole, and new top-level keys, stay. Returns (lines, removed paths)."""
    mine_flat = flatten(yaml_to_obj(values_text))
    base_flat = upstream_flat(chart, result["base"])
    mine_tree = {path[:depth] for path in mine_flat for depth in range(1, len(path) + 1)}
    base_tree = {path[:depth] for path in base_flat for depth in range(1, len(path) + 1)}

    def coverage(parent):
        under = [path for path in base_flat if path[:len(parent)] == parent and len(path) > len(parent)]
        return sum(1 for path in under if path in mine_flat) / len(under) if under else 1.0

    nodes = index_nodes(lines)
    remove = []
    for path, node in nodes.items():
        if path in mine_tree:
            continue
        parent = path[:-1]
        if parent and parent not in mine_tree:
            continue                       # an ancestor goes already
        if path in base_tree or (parent and coverage(parent) < 0.5):
            remove.append(node)
    # Collect every line to drop against the original numbering, then drop them in one pass:
    # ranges can overlap (a block's trailing examples are the next block's leading comments).
    drop = set()
    removed = []
    for node in remove:
        first = node.line
        while first > 0 and lines[first - 1].strip().startswith("#") and indent_of(lines[first - 1]) >= node.indent:
            first -= 1
        end = node.end
        while end + 1 < len(lines) and lines[end + 1].strip().startswith("#") and indent_of(lines[end + 1]) > node.indent:
            end += 1                       # commented examples that belong to the block
        drop.update(range(first, end + 1))
        removed.append(node.path)
    lines = [line for number, line in enumerate(lines) if number not in drop]
    # Tidy the gaps: no runs of blank lines, no blank line at the end.
    tidy = []
    for line in lines:
        if not line.strip() and tidy and not tidy[-1].strip():
            continue
        tidy.append(line)
    while tidy and not tidy[-1].strip():
        tidy.pop()
    return tidy, sorted(removed, key=fmt_path)


def commented_parent(mine_lines, number):
    """The line of the commented-out key (`# redis:`) line `number` is nested under: the
    nearest line above it indented less than it, when that line is a commented key. None
    otherwise (the comment then belongs to a real node)."""
    indent = indent_of(mine_lines[number])
    for above in range(number - 1, -1, -1):
        line = mine_lines[above]
        if not line.strip() or indent_of(line) >= indent:
            continue
        return above if line.strip().startswith("#") and COMMENTED_KEY_RE.match(line) else None
    return None


def restore_own_comment_blocks(lines, mine_lines, mine_nodes, consumed=None):
    """Put every block of the owner's own comments back where it sits in the owner's file,
    also when its key is not customized (a comment explaining why a default is kept). A block
    is a run of own comments and bare `#` lines. Its anchor, in this order:
      1. the line right below it is a key → above that key;
      2. the line right below it is a `# key:` the merge commented out → above that line;
      3. the line right above it ends a node (`users: []`, a list) → right after that node;
      4. otherwise the next key below it, across upstream comments.
    A block that is only `# key: ...` for a key the owner sets for real is a leftover copy
    of the upstream default and is dropped. Returns (lines, unplaced, dropped)."""
    consumed = consumed or {}
    by_line = {node.line: path for path, node in mine_nodes.items()}
    unplaced = []
    dropped = []
    number = 0
    blocks = []
    while number < len(mine_lines):
        if number in OWN_COMMENTS:
            first = number
            while number < len(mine_lines) and (number in OWN_COMMENTS or mine_lines[number].strip() == "#"):
                number += 1
            last = number - 1
            while last > first and mine_lines[last].strip() == "#" and last not in OWN_COMMENTS:
                last -= 1
            indices = list(range(first, last + 1))
            # Nested under a commented key of the previous block, with only upstream comments
            # between (`# redis:` / `# -- doc` / `# host: x`): one block, placed together.
            parent_line = commented_parent(mine_lines, first)
            if blocks and parent_line is not None and parent_line in blocks[-1][2] and all(
                    mine_lines[n].strip().startswith("#") or not mine_lines[n].strip()
                    for n in range(blocks[-1][1] + 1, first)):
                previous = blocks.pop()
                first, indices = previous[0], previous[2] + indices
            blocks.append((first, last, indices))
        else:
            number += 1

    def shifted(block, source_indent, target_indent):
        shift = target_indent - source_indent
        return [(" " * shift + line) if shift >= 0 else line[min(-shift, indent_of(line)):] for line in block]

    for first, last, indices in reversed(blocks):
        block = [mine_lines[n] for n in indices]
        texts = [line for line in block if line.strip() != "#"]

        # Leftover `# key: value` next to the owner's real `key:` in the same parent.
        parent = enclosing_node(mine_nodes, first)
        prefix = parent.path if parent else ()
        keys = [COMMENTED_KEY_RE.match(line) for line in texts]
        if texts and all(keys) and commented_parent(mine_lines, first) is None \
                and all(prefix + (match.group("key"),) in mine_nodes for match in keys):
            dropped += [(n, mine_lines[n].strip()) for n in indices if mine_lines[n].strip() != "#"]
            continue

        merged_nodes = index_nodes(lines)
        window_texts = {line.strip() for line in texts}

        def already_there(at):
            window = {line.strip() for line in lines[max(0, at - len(block) - 12): at + len(block) + 12]}
            return window_texts <= window

        below = last + 1
        while below < len(mine_lines) and not mine_lines[below].strip():
            below += 1
        above = first - 1
        while above >= 0 and not mine_lines[above].strip():
            above -= 1

        insert_at = None
        indent = None
        # A blank line before the key below and a node ending right above: the block
        # closes that node rather than documenting the key, so rule 3 decides.
        closes_above = (below > last + 1 and above >= 0 and not mine_lines[above].strip().startswith("#")
                        and node_ending_at(mine_nodes, above) is not None)
        # 1. a key right below
        path = by_line.get(below)
        if path is not None and path in merged_nodes and not closes_above:
            insert_at = merged_nodes[path].line
            indent = merged_nodes[path].indent - mine_nodes[path].indent
        # 2. a commented-out key right below
        elif below in consumed:
            parent_path, text = consumed[below]
            lo, hi = 0, len(lines) - 1
            if parent_path and parent_path in merged_nodes:
                lo, hi = merged_nodes[parent_path].line, merged_nodes[parent_path].end
            hits = [n for n in range(lo, hi + 1) if lines[n].strip() == text]
            if len(hits) == 1:
                insert_at = hits[0]
                if parent_path and parent_path in merged_nodes and parent_path in mine_nodes:
                    indent = merged_nodes[parent_path].indent - mine_nodes[parent_path].indent
                else:
                    indent = 0
        # 3. right after the node that ends just above
        if insert_at is None and above >= 0 and not mine_lines[above].strip().startswith("#"):
            node = node_ending_at(mine_nodes, above)
            if node is not None and node.path in merged_nodes:
                target = merged_nodes[node.path]
                insert_at = target.end + 1
                indent = target.indent - node.indent
        # 4. the next key below, across upstream comments
        if insert_at is None:
            follow = last + 1
            while follow < len(mine_lines) and (not mine_lines[follow].strip() or mine_lines[follow].strip().startswith("#")):
                follow += 1
            path = by_line.get(follow)
            if path is None or path not in merged_nodes:
                where = "no key below it" if path is None else f"key {fmt_path(path)} not in the new file"
                unplaced.append((first, last, where, block[0].strip()[:80]))
                continue
            insert_at = merged_nodes[path].line
            indent = merged_nodes[path].indent - mine_nodes[path].indent
        if already_there(insert_at):
            continue
        moved = shifted(block, 0, indent) if indent >= 0 else [line[min(-indent, indent_of(line)):] for line in block]
        lines = lines[: insert_at] + moved + lines[insert_at:]
    return lines, unplaced, dropped


def comment_out_owner_removals(lines, values_text, mine_lines, mine_nodes, result, chart):
    """A key upstream sets that the owner commented out on purpose (`# tag: 0.32.2`, so the
    image follows the chart's appVersion) must stay commented out. Detected by: the key is
    absent from the owner's file, and an own comment `# <key>:` (one no upstream version has)
    sits inside the same parent block of the owner's file. Single-line scalars only.
    The commented line is upstream's current line when the owner's value is an old upstream
    default (the comment then shows today's default), and the owner's own line otherwise
    (`# repository: bitnamilegacy/redis` is the owner's alternative, not a stale default).
    Returns (lines, commented, consumed) with consumed = {owner line: (parent path, text)}."""
    mine_flat = flatten(yaml_to_obj(values_text))
    own_comments = {number - 1 for number, _text in result["custom_comments"]}
    history = [upstream_flat(chart, version) for version, score, _ in result["scores"] if score is not None]
    commented = []
    consumed = {}
    for path, node in sorted(index_nodes(lines).items(), key=lambda item: -item[1].line):
        if node.kind != "scalar" or node.line != node.end or path in mine_flat:
            continue
        parent = path[:-1]
        if parent and parent not in mine_nodes:
            continue
        start, end = (mine_nodes[parent].line, mine_nodes[parent].end) if parent else (0, len(mine_lines) - 1)
        pattern = re.compile(r"^\s*#\s*" + re.escape(str(path[-1])) + r"\s*:")
        hits = [number for number in range(start, end + 1)
                if number in own_comments and pattern.match(mine_lines[number])]
        if not hits:
            continue
        indent = " " * node.indent
        owner_line = mine_lines[hits[0]].strip()
        match = COMMENTED_KEY_RE.match(owner_line)
        try:
            owner_value = yaml_to_obj(f"v: {match.group('value') or ''}").get("v") if match else None
        except RuntimeError:
            owner_value = None
        upstream_values = {json.dumps(flat.get(path), sort_keys=True) for flat in history if path in flat}
        if path[-1] in IMAGE_TAG_KEYS or json.dumps(owner_value, sort_keys=True) in upstream_values:
            lines[node.line] = indent + "# " + lines[node.line][node.indent:]
            extra = []
        else:
            # Every alternative the owner noted (`# loadBalancerClass: a`, `# ...: b`), in order.
            lines[node.line] = indent + owner_line
            extra = [indent + mine_lines[number].strip() for number in hits[1:]
                     if not (path[-1] in IMAGE_TAG_KEYS)]
            lines[node.line + 1: node.line + 1] = extra
        commented.append((path, owner_line))
        for number in hits:
            consumed[number] = (parent, lines[node.line].strip())
    return lines, commented, consumed


def renovate_bumpable(value):
    """True for a tag/digest value Renovate would bump: a version (has a digit) or a digest.
    `latest`, `""` and `null` are left alone."""
    text = str(value).split("#")[0].strip().strip("\"'")
    return bool(text) and text not in ("null", "~") and bool(re.search(r"\d", text))


def comment_out_image_tags(lines, result):
    """Renovate bumps any version it finds next to an image repository, which can move an
    image past what the chart supports. So an uncustomized `tag:`/`digest:` holding a version
    is commented out and the image follows the chart's default. Only bumpable values: the
    owner wants the diff to upstream minimal, and `latest`, `""` or `null` give Renovate
    nothing to bump. Image maps are named `image`/`*Image` or hold `repository`, `registry`
    or `image`. Render-neutral: an absent key takes the chart's default, the same value."""
    custom = {path for path, _value in result["rows"]["apply"]}
    nodes = index_nodes(lines)
    done = []
    for path, node in sorted(nodes.items(), key=lambda item: -item[1].line):
        if path[-1] not in IMAGE_TAG_KEYS or node.kind != "scalar" or node.line != node.end or path in custom:
            continue
        if not renovate_bumpable(node.value):
            continue            # latest, "", null: nothing for Renovate to bump, keep upstream's line
        parent = path[:-1]
        image_like = (parent and str(parent[-1]).lower().endswith("image")) or any(
            parent + (key,) in nodes for key in ("repository", "registry", "image"))
        if not image_like:
            continue
        lines[node.line] = " " * node.indent + "# " + lines[node.line][node.indent:]
        done.append(path)
    return lines, sorted(done, key=fmt_path)


def check_merge(values_text, merged, result, chart):
    """Customizations of the merged file vs the target must equal the planned ones."""
    target = upstream_flat(chart, result["target"])
    got = customizations(flatten(yaml_to_obj(merged)), target)
    want = dict(result["rows"]["apply"])
    mine = flatten(yaml_to_obj(values_text))
    problems = []
    for path in sorted(set(got) | set(want), key=fmt_path):
        if path not in want and mine.get(path, "<absent>") == got[path]:
            continue        # came along inside a copied block, same as in the owner's file
        if path not in want:
            problems.append(f"unexpected: {fmt_path(path)} = {short(got[path])}")
        elif path not in got:
            problems.append(f"missing:    {fmt_path(path)} = {short(want[path])}")
        elif got[path] != want[path]:
            problems.append(f"different:  {fmt_path(path)} = {short(got[path])}, want {short(want[path])}")
    return problems


# ------------------------------------------------------------------ unattended sync

SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
BODY_LINE_LIMIT = 240          # characters per line in a PR body
BODY_BLOCK_LIMIT = 150         # lines per block in a PR body
BODY_LIMIT = 60000             # GitHub refuses bodies over 65536 characters


def three_way(mine, base, target):
    """Apply what changed from base to target onto mine (git merge-file). Returns the merged
    text, or None when a change touches lines the owner edited."""
    with tempfile.TemporaryDirectory() as folder:
        paths = []
        for name, text in (("mine", mine), ("base", base), ("target", target)):
            paths.append(os.path.join(folder, name))
            with open(paths[-1], "w") as handle:
                handle.write(text)
        proc = subprocess.run(["git", "merge-file", "-p", *paths], capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else None


def lost_comments(values_text, merged, result):
    """Lines of the owner's own comments that are not in the merged file any more."""
    have = {line.strip() for line in merged.splitlines()}
    return [text for _number, text in result["custom_comments"] if text not in have]


def same_except_owner_edits(merged, canonical, mine, base_merge):
    """True when the merged values equal the canonical merge, apart from keys where the owner's
    file already differed from a fresh merge of its own base version."""
    got, want, own, fresh = (flatten(yaml_to_obj(text)) for text in (merged, canonical, mine, base_merge))
    for path in set(got) | set(want):
        value = got.get(path, "<absent>")
        if value == want.get(path, "<absent>"):
            continue
        if value != own.get(path, "<absent>") or value == fresh.get(path, "<absent>"):
            return False
    return True


def sync_chart(chart, values_text, trimmed):
    """Plan the sync of one values file without touching it. The canonical merge rewrites the
    whole file from upstream, which would also undo small deliberate edits (a shortened
    comment, a key left out). So only the difference between the canonical merges for the base
    and the target version is applied; the canonical merge itself is used where that fails."""
    result = analyze_chart(chart, values_text, chart.version)
    plan = {"app": chart.app, "chart": chart.name, "version": chart.version, "base": result["base"],
            "values_path": chart.values_path, "status": "in-sync"}
    if result["base"] == chart.version:
        return plan, None
    canonical, notes = merged_text(chart, values_text, result, trimmed=trimmed)
    base_result = analyze_chart(chart, values_text, result["base"])
    base_merge, _notes = merged_text(chart, values_text, base_result, trimmed=trimmed)

    attention = []
    merged = three_way(values_text, base_merge, canonical)
    if merged is None or not same_except_owner_edits(merged, canonical, values_text, base_merge):
        merged = canonical
        if base_merge != values_text:
            attention.append("An upstream change touches lines you edited by hand, so those edits were "
                             "replaced by upstream's text. Check the diff for them.")
    if merged == values_text:
        return plan, None

    problems = check_merge(values_text, merged, result, chart)
    lost = lost_comments(values_text, merged, result)
    stale = result["rows"]["stale"]
    removed = [row for row in result["rows"]["conflict"] if row[2] == "<removed>"]
    manual = [note for note in notes if ": manual" in note or ": appended" in note]
    for title, lines in (
            ("The merge did not carry these customizations over as planned:", problems),
            ("These keys are gone upstream and no template reads them, so they were dropped:",
             [f"{fmt_path(path)} = {short(value)}" for path, value, _ in stale]),
            ("You customized these keys, and upstream removed them:",
             [f"{fmt_path(path)} = {short(value)}" for path, _old, _new, value in removed]),
            ("These comments of yours found no place in the new file:", lost),
            ("These keys need placing by hand:", manual)):
        if lines:
            attention.append((title, lines))

    plan["render"], plan["render_diff"] = "identical", []
    try:
        old_docs = render(chart, chart.version, values_text)
        # A chart that generates passwords or certificates renders differently every time.
        again = render(chart, chart.version, values_text)
        random = {line.split(None, 1)[1] for line in diff_renders(old_docs, again)[0]}
        report, body = diff_renders([doc for doc in old_docs if "{} {}/{}".format(*doc_key(doc)) not in random],
                                    [doc for doc in render(chart, chart.version, merged)
                                     if "{} {}/{}".format(*doc_key(doc)) not in random])
        if report:
            plan["render"], plan["render_diff"] = "changed", report + [""] + body
        if random:
            attention.append(("These objects render differently every time, so they were not compared:", sorted(random)))
    except RuntimeError as error:
        plan["render"] = "failed"
        attention.append(("The chart does not render with this file:", str(error).splitlines()[-3:]))

    plan["changed_defaults"] = [
        f"{fmt_path(path)}: {short(old, 60)} -> {short(new, 60)}"
        for path, old, new in result["default_changes"] if "<absent>" not in (old, new)]
    plan["changed_defaults"] += [
        f"{fmt_path(path)}: {short(old, 40)} -> {short(new, 40)} (yours: {short(value, 40)})"
        for path, old, new, value in result["rows"]["conflict"] if new != "<removed>"]
    plan["new_keys"] = new_key_lines(chart, result)
    plan["status"] = "attention" if attention else "ready"
    plan["title"] = f"{chart.app}: sync values.yaml with {chart.name} {chart.version}"
    plan["body"] = pr_body(plan, attention)
    return plan, merged


def code_block(lines):
    """A fenced block nothing can break out of: chart text is untrusted, and outside a fence an
    `@name` would notify people and `#1` would link issues."""
    lines = [line[:BODY_LINE_LIMIT] for line in lines]
    if len(lines) > BODY_BLOCK_LIMIT:
        lines = lines[:BODY_BLOCK_LIMIT] + [f"... {len(lines) - BODY_BLOCK_LIMIT} more lines"]
    longest = max([len(ticks) for line in lines for ticks in re.findall(r"`+", line)] + [2])
    fence = "`" * (longest + 1)
    return [fence, *lines, fence]


def pr_body(plan, attention):
    """The PR text: what the sync does to the cluster, then the details folded away."""
    effect = {"identical": "The render is identical, so merging changes nothing in the cluster.",
              "changed": "**Merging changes the cluster:** upstream changed defaults your file had frozen.",
              "failed": "**The render could not be checked.**"}[plan["render"]]
    out = [f"Brings `{plan['values_path']}` from {plan['base']} to {plan['version']}, customizations kept. {effect}", ""]
    if attention:
        out += ["### Check before merging", ""]
        for item in attention:
            if isinstance(item, str):
                out += [item, ""]
            else:
                out += [item[0], "", *code_block(item[1]), ""]
    for title, lines in (("Changes in the cluster", plan["render_diff"]),
                         ("Changed upstream defaults", plan["changed_defaults"]),
                         ("New upstream keys", plan["new_keys"])):
        if lines:
            out += [f"<details><summary>{title}</summary>", "", *code_block(lines), "", "</details>", ""]
    text = "\n".join(out)
    if len(text) > BODY_LIMIT:
        text = "\n".join(out[:2] + ["The details are too long for a PR. See the workflow run's log."])
    return text


def cmd_sync(args):
    """For CI: plan the sync of every chart of the given apps (default: all), write the merged
    files and one JSON plan each to --out. One failing app doesn't stop the others."""
    config = load_config()
    apps = args.apps or all_apps()
    os.makedirs(args.out, exist_ok=True)
    failed = []
    for app in apps:
        try:
            for chart in load_charts(app):
                if not all(SAFE_NAME_RE.match(name) for name in (chart.app, chart.name, chart.version)):
                    raise RuntimeError(f"unexpected characters in {chart!r}")
                values_text = values_source(chart, None)
                plan, merged = sync_chart(chart, values_text, app in config["trimmed"])
                name = os.path.join(args.out, f"{app}--{chart.name}")
                if merged is not None:
                    with open(f"{name}.yaml", "w") as handle:
                        handle.write(merged)
                with open(f"{name}.json", "w") as handle:
                    json.dump(plan, handle, indent=1)
                print(f"{app}/{chart.name}: {plan['base']} -> {plan['version']} {plan['status']}"
                      + (f", render {plan['render']}" if merged is not None else ""))
                if merged is not None:
                    print("\n".join("    " + line for line in plan["body"].splitlines()))
        except (RuntimeError, OSError, KeyError, ValueError) as error:
            failed.append(app)
            print(f"{app}: FAILED: {error}", file=sys.stderr)
    if failed:
        sys.exit(f"error: {len(failed)} of {len(apps)} apps failed: {', '.join(failed)}")


def all_apps():
    """Every app with an upstream chart and a values file."""
    out = []
    for app in sorted(os.listdir(os.path.join(REPO_ROOT, "apps"))):
        if os.path.isfile(os.path.join(REPO_ROOT, "apps", app, "application.yaml")) and load_charts(app):
            out.append(app)
    return out


def cmd_api_versions(args):
    """The live cluster's API list, which CI renders with."""
    apis = sorted(run(["kubectl", "api-versions"]).split())
    if not args.write:
        print("\n".join(apis))
        return
    config = load_config()
    config["api_versions"] = apis
    with open(CONFIG_PATH, "w") as handle:
        handle.write(json.dumps(config, indent=2) + "\n")
    print(f"{len(apis)} API versions written to {CONFIG_PATH}")


# ---------------------------------------------------------------------- commands

def cmd_charts(args):
    for chart in load_charts(args.app):
        print(f"{chart.name}\t{chart.version}\t{chart.repo}\t{chart.values_path}\trelease={chart.release}\tns={chart.namespace}")


def values_source(chart, ref):
    if ref:
        return git_show(ref, chart.values_path)
    return read(os.path.join(REPO_ROOT, chart.values_path))


def doc_comment(lines, node):
    """Upstream's comment lines directly above a key, joined, without the `#` markers and
    the helm-docs `+docs` / `@schema` noise."""
    out = []
    scan = node.line - 1
    while scan >= 0 and lines[scan].strip().startswith("#"):
        text = lines[scan].strip().lstrip("#").strip()
        if text and not text.startswith(("+docs", "@schema", "@param", "@section")):
            out.insert(0, re.sub(r"^--\s*", "", text))
        scan -= 1
    return " ".join(out)


def cmd_new_keys(args):
    """Keys upstream added between the base version and the target, with their doc text,
    for the review's screen of features worth turning on."""
    for chart in pick_chart(args.app, args.chart):
        values_text = values_source(chart, args.values_ref)
        result = analyze_chart(chart, values_text, args.target or chart.version)
        lines = new_key_lines(chart, result)
        print(f"## {chart.name}: keys new in {result['target']} since {result['base']}")
        print("\n".join("  " + line for line in lines) if lines else "  none")


def new_key_lines(chart, result):
    """The new keys with their upstream doc text, a whole new map once at its topmost new key."""
    added = {path for path, old, _new in result["default_changes"] if old == "<absent>"}
    lines = upstream_values_text(chart, result["target"]).splitlines()
    nodes = index_nodes(lines)
    target = upstream_flat(chart, result["target"])
    out = []
    shown = set()
    for path in sorted(added, key=fmt_path):
        top = path
        for depth in range(1, len(path)):
            if path[:depth] in nodes and all(other in added for other in target if other[:depth] == path[:depth]):
                top = path[:depth]
                break
        if top in shown:
            continue
        shown.add(top)
        node = nodes.get(top)
        out.append(f"{fmt_path(top)} = {short(target[path], 50) if top == path else '{...}'}")
        text = doc_comment(lines, node) if node else ""
        if text:
            out.append(f"    {text[:220]}")
    return out


def cmd_analyze(args):
    for chart in pick_chart(args.app, args.chart):
        result = analyze_chart(chart, values_source(chart, args.values_ref), args.target or chart.version)
        print_analysis(chart, result)


def cmd_merge(args):
    """Exit code 1 when the merged file doesn't carry the customizations exactly."""
    clean = True
    trimmed = args.trimmed or args.app in load_config()["trimmed"]
    for chart in pick_chart(args.app, args.chart):
        values_text = values_source(chart, args.values_ref)
        result = analyze_chart(chart, values_text, args.target or chart.version)
        merged, notes = merged_text(chart, values_text, result, trimmed=trimmed)
        try:
            problems = check_merge(values_text, merged, result, chart)
            parses = True
        except RuntimeError as error:
            problems = [f"merged file does not parse: {str(error).splitlines()[-1]}"]
            parses = False
        if args.write and parses:
            destination = os.path.join(REPO_ROOT, chart.values_path)
        else:
            destination = os.path.join(WORK_ROOT, chart.app, f"{chart.name}-merged.yaml")
            os.makedirs(os.path.dirname(destination), exist_ok=True)
        with open(destination, "w") as handle:
            handle.write(merged)
        print(f"{chart.name}: base {result['base']} -> target {result['target']}, "
              f"{len(result['rows']['apply'])} customizations, written to {destination}")
        for note in notes:
            print(f"  NOTE {note}")
        for problem in problems:
            print(f"  CHECK {problem}")
        if not problems:
            print("  customizations of the merged file match the plan exactly")
        clean = clean and not problems
    if not clean:
        sys.exit(1)


def cmd_verify(args):
    for chart in pick_chart(args.app, args.chart):
        old_text = git_show(args.old_ref, chart.values_path)
        new_text = read(os.path.join(REPO_ROOT, chart.values_path))
        version = args.target or chart.version
        print(f"## {chart.name} {version}: {args.old_ref} vs working tree")
        old_render = render(chart, version, old_text)
        new_render = render(chart, version, new_text)
        report, body = diff_renders(old_render, new_render)
        if not report:
            print("render on the target chart: IDENTICAL")
        else:
            print("render on the target chart differs (expected only where upstream defaults changed):")
            print("\n".join("  " + line for line in report))
            print("\n".join(body))
        target = flatten(yaml_to_obj(upstream_values_text(chart, version)))
        old_custom = customizations(flatten(yaml_to_obj(old_text)), target)
        new_custom = customizations(flatten(yaml_to_obj(new_text)), target)
        lost = sorted(set(old_custom) - set(new_custom), key=fmt_path)
        added = sorted(set(new_custom) - set(old_custom), key=fmt_path)
        changed = sorted((path for path in set(old_custom) & set(new_custom)
                          if old_custom[path] != new_custom[path]), key=fmt_path)
        print(f"\nvs upstream {version}: old file has {len(old_custom)} differing keys, new file {len(new_custom)}")
        for path in lost:
            print(f"  no longer differs: {fmt_path(path)} (old {short(old_custom[path], 60)})")
        for path in added:
            print(f"  newly differs:     {fmt_path(path)} = {short(new_custom[path], 60)}")
        for path in changed:
            print(f"  changed value:     {fmt_path(path)}: {short(old_custom[path], 40)} -> {short(new_custom[path], 40)}")
        print()


def cmd_render_diff(args):
    for chart in pick_chart(args.app, args.chart):
        old_text = git_show(args.from_values, chart.values_path) if args.from_values else \
            read(os.path.join(REPO_ROOT, chart.values_path))
        new_text = read(os.path.join(REPO_ROOT, chart.values_path))
        report, body = diff_renders(render(chart, args.from_version, old_text),
                                    render(chart, args.to_version, new_text))
        print(f"## {chart.name}: {args.from_version} -> {args.to_version}")
        print("\n".join(report) if report else "IDENTICAL")
        print("\n".join(body))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(name, func, helptext):
        item = sub.add_parser(name, help=helptext)
        item.add_argument("app")
        item.add_argument("--chart", help="only this chart of a multi-chart app")
        item.set_defaults(func=func)
        return item

    common("charts", cmd_charts, "list charts and values files")
    for name, func in (("analyze", cmd_analyze), ("merge", cmd_merge)):
        item = common(name, func, f"{name} the values file")
        item.add_argument("--target", help="chart version to sync to (default: the pinned one)")
        item.add_argument("--values-ref", help="read the values file from this git ref instead of the working tree")
        if name == "merge":
            item.add_argument("--write", action="store_true", help="overwrite the values file in the repo")
            item.add_argument("--trimmed", action="store_true",
                              help="the owner keeps only part of the chart's values: leave out what the file "
                                   "doesn't have (always on for the apps listed in config.json)")
    item = common("new-keys", cmd_new_keys, "keys upstream added since the base, with their docs")
    item.add_argument("--target", help="chart version to compare (default: the pinned one)")
    item.add_argument("--values-ref", help="the pre-sync values file (e.g. <sync commit>^), which sets the base")
    item = common("verify", cmd_verify, "check the working-tree file against git")
    item.add_argument("--old-ref", default="HEAD")
    item.add_argument("--target")
    item = common("render-diff", cmd_render_diff, "rendered diff between two chart versions")
    item.add_argument("--from", dest="from_version", required=True)
    item.add_argument("--to", dest="to_version", required=True)
    item.add_argument("--from-values", help="git ref of the old values file (default: working tree)")

    item = sub.add_parser("sync", help="for CI: plan the sync of several apps, write files and PR texts to --out")
    item.add_argument("apps", nargs="*", help="default: every app with an upstream chart")
    item.add_argument("--out", required=True)
    item.set_defaults(func=cmd_sync)
    item = sub.add_parser("api-versions", help="the live cluster's API list, for config.json")
    item.add_argument("--write", action="store_true")
    item.set_defaults(func=cmd_api_versions)

    args = parser.parse_args()
    os.makedirs(WORK_ROOT, exist_ok=True)
    try:
        args.func(args)
    except RuntimeError as error:
        sys.exit(f"error: {error}")


if __name__ == "__main__":
    main()
