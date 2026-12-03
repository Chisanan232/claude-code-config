#!/usr/bin/env python3
"""PreToolUse hook: let provably read-only routine work run without a prompt (SPE-119).

It reads one hook event on stdin and prints nothing (fall through to the normal decision), `allow` (provably read-only), or `ask` (a
credential-store read, a process kill, a recursive or forced delete, a git worktree change). It NEVER prints deny. An existing ask or deny
rule still wins over a hook allow (measured, see docs/ROUTINE-COMMAND-AUTONOMY.md). Any error prints nothing and exits 0.

Covered tools
  Bash, Monitor  the command is split into simple commands (; && || | newline, until/while/for/if bodies) and EVERY stage must be a
                 known read-only operation judged by what it does (argv[0] after parsing, its flags and its paths), not by a name or a
                 prefix. `rtk <verb>` forms are judged like the native verb; `rtk proxy` and `rtk run` are never allowed.
  Agent          dispatch of a built-in read-only subagent type, or of general-purpose when the prompt declares READ-ONLY. The subagent's own tool
                 calls still go through this hook and the normal permission rules, so dispatch grants no write power.

Rejected (fall through): output redirection other than /dev/null, command substitution, backticks, process substitution, heredocs,
background `&`, subshells, env-prefix assignments, unknown variables, xargs/tee/env/ps, any write or exec flag (sed -i / w / e,
find -exec / -delete, sort -o, awk system()/pipes/redirects, rg --pre), and any path that looks like a credential store (see SECRET).
Read-only does not mean harmless to read: the SECRET list keeps credentials, key material, shell history and home-level Claude Code
configuration out of unattended reads.
"""
import glob
import itertools
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
LOG = os.environ.get("ROUTINE_READONLY_HOOK_LOG") or os.path.join(HOME, ".cache/coding-agent-environment/routine-hook/decisions.jsonl")

# --------------------------------------------------------------------------- secret paths
_SECRET_RE = re.compile("|".join([
    r"(^|/)[^/]*\.env(rc)?$", r"(^|/)\.(vault-token|boto|s3cfg|oci|gradle|m2|zsh_sessions|bash_sessions|aws-vault|cargo/credentials(\.toml)?)(/|$)",
    r"(^|/)\.(codex|gemini|wrangler|stripe|vercel|composer|ngrok2?|bundle|huggingface|databrickscfg|snowsql|pnpmrc|sentryclirc|dockercfg|openai|fly|cursor|windsurf|mysql_history|rediscli_history|sqlite_history|irb_history|viminfo)(/|$)",
    r"(^|/)\.cache/(gh|gcloud)(/|$)", r"(^|/)(gradle\.properties|settings\.xml|\.cargo/credentials)$", r"(^|/)\.env\.(?!(example|sample|template|dist|defaults?)$)[^/]+$",
    r"(^|/)\.(ssh|aws|gnupg|kube|azure|docker|terraform\.d|op)(/|$)", r"(^|/)\.config(/|$)", r"(^|/)\.local/share/(keyrings|gh)(/|$)",
    r"(^|/)\.(netrc|npmrc|yarnrc|pypirc|pgpass|git-credentials|terraformrc|my\.cnf|gitconfig|envrc)$",
    r"(^|/)\.git/(config|credentials)$", r"(^|/)\.claude/settings\.local\.json$",
    r"\.(pem|key|p12|pfx|jks|keystore|ovpn|tfvars|tfstate|kdbx)$", r"(^|/)id_(rsa|dsa|ecdsa|ed25519)[^/]*$",
    r"(^|/)(credentials|kubeconfig|secrets?)(\.[a-z]+)?$", r"(^|/)[^/]*(token|apikey|api_key|passwd|password|secret)s?\.(txt|json|ya?ml|env|toml|key)$",
    r"(^|/)\.(zshrc|zshenv|zprofile|zlogin|bashrc|bash_profile|bash_login|profile|zsh_history|bash_history|python_history|psql_history|node_repl_history|lesshst)$",
    r"(^|/)Library/(Keychains|Cookies|Safari|Mail|Messages)(/|$)", r"(^|/)Library/Application Support/(Google|Claude|1Password|Firefox|Arc|Slack)(/|$)",
    r"^/(private/)?etc/(shadow|sudoers|master\.passwd)", r"^/proc/", r"^/dev/(?!null$)",
]), re.I)
_HOME_CLAUDE = (os.path.join(HOME, ".claude"), os.path.join(HOME, ".claude.json"))
_CLAUDE_DIAG = re.compile(re.escape(os.path.join(os.path.realpath(HOME), ".claude")) + r"/(hooks/[^/]+\.(py|sh|md)$|owner-merge-runner-allowlist\.json$|owner-merge-evidence/[^/]+\.json$)")  # code and non-secret merge records: reading them is a diagnostic, not a disclosure
_CLAUDE_DOCS = re.compile(re.escape(os.path.join(os.path.realpath(HOME), ".claude")) + r"/(projects/[^/]+/memory/|skills/|agents/|commands/|rules/|CLAUDE\.md$|RTK\.md$)")


def _secret_hit(word, cwd):
    """True when `word` (a path-ish argument, a flag value or a glob) names a credential store, as written or after resolving symlinks."""
    if not word:
        return False
    cands = {word}
    for sep in ("=", ":"):  # --file=PATH, and git REV:PATH (`git show HEAD:.env`)
        if sep in word:
            cands.add(word.split(sep, 1)[1])
            cands.add(word.rsplit(sep, 1)[1])
    for cand in list(cands):
        p = os.path.expanduser(cand)
        if not p.startswith("/"):
            p = os.path.join(cwd, p)
        cands.add(os.path.realpath(p) if not re.search(r"[*?\[]", p) else p)
        p = os.path.normpath(p)
        cands.add(p)
        if not re.search(r"[*?\[]", p):
            try:
                cands.add(os.path.realpath(p))
            except OSError:
                pass
        else:  # a glob can expand to a credential file: judge what it expands to (over-approximating bracket classes), fail closed on a flood
            for pat in {p, re.sub(r"\[[^\]]*\]", "?", p)}:
                try:
                    hits = list(itertools.islice(glob.iglob(pat), 501))
                except OSError:
                    hits = []
                if len(hits) > 500:
                    return True
                for hit in hits:
                    cands.add(hit)
                    cands.add(os.path.realpath(hit))
    for c in cands:
        if _SECRET_RE.search(c):
            return True
        if _CLAUDE_DOCS.match(c) and c.endswith(".md") and not _SECRET_RE.search(c):
            continue  # memory notes, skills, agents and rules are documentation, not credentials
        if _CLAUDE_DIAG.match(c) and "/.." not in c:
            continue
        cl = c.lower()  # APFS is case-insensitive by default
        if any(cl == r.lower() or cl.startswith(r.lower() + "/") or (r.endswith(".json") and cl.startswith(r.lower())) for r in _HOME_CLAUDE):
            return True
    return False


# --------------------------------------------------------------------------- tokenizer
class Reject(Exception):
    pass


class AskNeeded(Reject):
    """The command does something the owner can authorize but must be asked about: the hook answers ASK, never silence."""


class SecretRead(AskNeeded):
    """A word names a credential store (a disclosure the owner can authorize)."""


NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)


def secret_hit(word, cwd):
    if "**" in word:
        raise Reject("globstar")
    if _secret_hit(word, cwd):
        raise SecretRead(word[:40])
    return False


PROJECT_CONFIG_DOTFILE = re.compile(r"(^|/)\.(npmrc|yarnrc)$")
CONFIG_AUTH_MARKER = re.compile(r"auth|token|password|secret|api[_-]?key|credential|://[^/\s]*:[^/\s@]*@|npm_[A-Za-z0-9]{10,}", re.I)


def project_config_dotfile(word, cwd):
    """True for `git add` of a checked-out project's own .npmrc/.yarnrc that holds no credential-shaped text: staging writes the file into the
    index and prints nothing, and an ordinary pnpm/npm workspace config (`save-exact`, `engine-strict`) is not a credential store. Anything else
    about the path (absolute, `..`, glob, symlink, outside a work tree or at HOME, large, or mentioning auth/token/password) keeps the ASK."""
    try:
        if not PROJECT_CONFIG_DOTFILE.search(word) or word[0] in "/~-" or re.search(r"[*?\[$`]", word) or ".." in word.split("/") or os.path.islink(os.path.join(cwd, word)):
            return False
        home, root = os.path.realpath(HOME), os.path.realpath(cwd)
        path = os.path.realpath(os.path.join(cwd, word))
        d = os.path.dirname(path)
        if not path.startswith(root + os.sep) and path != root or not os.path.isfile(path) or os.path.getsize(path) > 4096 or os.path.dirname(path) == home:
            return False
        while d != home and d != os.path.dirname(d) and not os.path.exists(os.path.join(d, ".git")):
            d = os.path.dirname(d)
        if d == home or not os.path.exists(os.path.join(d, ".git")):
            return False
        with open(path, encoding="utf-8") as fh:
            return not CONFIG_AUTH_MARKER.search(fh.read())
    except (OSError, UnicodeDecodeError, IndexError):
        return False


def tokenize(src):
    """-> list of tokens: ('op', ';'|'&&'|'||'|'|') | ('redir', fd, op, targetparts) | ('word', parts, glob). parts: ('lit', s) | ('var', NAME)."""
    toks, i, n = [], 0, len(src)
    parts, glob, started = [], False, False

    def flush():
        nonlocal parts, glob, started
        if started:
            toks.append(("word", parts, glob))
        parts, glob, started = [], False, False

    def lit(ch):
        nonlocal started
        started = True
        if parts and parts[-1][0] == "lit":
            parts[-1] = ("lit", parts[-1][1] + ch)
        else:
            parts.append(("lit", ch))

    while i < n:
        ch = src[i]
        if ch in " \t":
            flush(); i += 1; continue
        if ch == "\n":
            flush(); toks.append(("op", ";")); i += 1; continue
        if ch == "#" and not started:
            raise Reject("comment")
        if ch == "\\":
            if i + 1 >= n or src[i + 1] == "\n":
                raise Reject("line continuation")
            lit(src[i + 1]); i += 2; continue
        if ch == "'":
            j = src.find("'", i + 1)
            if j < 0:
                raise Reject("unterminated quote")
            started = True
            lit(src[i + 1:j]) if j > i + 1 else lit("")
            i = j + 1; continue
        if ch == '"':
            i += 1; started = True
            while True:
                if i >= n:
                    raise Reject("unterminated quote")
                c = src[i]
                if c == '"':
                    i += 1; break
                if c == "`":
                    raise Reject("backtick")
                if c == "\\" and i + 1 < n:
                    nxt = src[i + 1]
                    if nxt in '"\\$`':
                        lit(nxt)
                    elif nxt == "\n":
                        raise Reject("line continuation")
                    else:
                        lit("\\" + nxt)
                    i += 2; continue
                if c == "$":
                    m = NAME.match(src, i + 1) or None
                    if m:
                        parts.append(("var", m.group(0))); i = m.end(); continue
                    if src.startswith("${", i):
                        m2 = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}").match(src, i + 1)
                        if m2:
                            parts.append(("var", m2.group(1))); i = m2.end(); continue
                    raise Reject("expansion")
                lit(c); i += 1
            continue
        if ch == "`":
            raise Reject("backtick")
        if ch == "$":
            m = NAME.match(src, i + 1)
            if m:
                started = True; parts.append(("var", m.group(0))); i = m.end(); continue
            m2 = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}").match(src, i + 1)
            if m2:
                started = True; parts.append(("var", m2.group(1))); i = m2.end(); continue
            raise Reject("expansion")
        if ch in "*?[":
            glob = True; lit(ch); i += 1; continue
        if ch == "{" or ch == "}":
            if started or src[i:i + 1] == "{":
                raise Reject("brace")
            raise Reject("brace")
        if ch == "~" and not started:
            if i + 1 < n and src[i + 1] not in " \t\n/;&|<>":
                raise Reject("tilde form")  # ~user, ~+ and ~- expand to directories this parser does not model
            lit("~"); i += 1; continue
        if ch in ";&|()<>":
            two = src[i:i + 2]
            fd = None
            if ch in "<>" and started and all(p[0] == "lit" for p in parts) and "".join(p[1] for p in parts).isdigit():
                fd = "".join(p[1] for p in parts); parts, glob, started = [], False, False
            elif ch in "<>&|;()" or two in ("&&", "||"):
                flush()
            if two in ("&&", "||") and ch in "&|":
                toks.append(("op", two)); i += 2; continue
            if ch == ";":
                if two == ";;":
                    raise Reject("case")
                toks.append(("op", ";")); i += 1; continue
            if ch == "|":
                if two == "|&":
                    raise Reject("|&")
                toks.append(("op", "|")); i += 1; continue
            if ch in "()":
                raise Reject("subshell")
            if src.startswith("<<", i) or src.startswith("<(", i) or src.startswith(">(", i):
                raise Reject("heredoc/process substitution")
            if ch == "&":
                if two == "&>":
                    op, i = "&>", i + 2
                else:
                    raise Reject("background")
            elif ch == ">":
                if src.startswith(">>", i):
                    op, i = ">>", i + 2
                elif src.startswith(">&", i):
                    op, i = ">&", i + 2
                else:
                    op, i = ">", i + 1
            else:
                if src.startswith("<&", i):
                    raise Reject("<&")
                op, i = "<", i + 1
            while i < n and src[i] in " \t":
                i += 1
            # target word (one word, plain)
            tparts, tstart = [], i
            while i < n and src[i] not in " \t\n;&|()<>":
                if src[i] in "'\"`$\\*?[{~":
                    raise Reject("redirect target")
                i += 1
            target = src[tstart:i]
            if not target:
                raise Reject("redirect target")
            toks.append(("redir", fd, op, target)); continue
        lit(ch); i += 1
    flush()
    return toks


def expand(parts, vars_):
    out = []
    for kind, val in parts:
        if kind == "lit":
            out.append(val)
        elif val in vars_:
            if re.search(r"[\s*?\[]", vars_[val]):  # unquoted use would word-split or glob, which this parser does not model
                raise Reject("variable value needs splitting")
            out.append(vars_[val])
        else:
            raise Reject("unknown variable")
    return "".join(out)


def tilde(word):
    return HOME + word[1:] if word == "~" or word.startswith("~/") else word


def redir_ok(fd, op, target, cwd):
    if op in (">", ">>", "&>") and target == "/dev/null":
        return True
    if op == ">&" and re.fullmatch(r"[0-9]", target):
        return True
    if op == "<" and not secret_hit(tilde(target), cwd):
        return True
    return False


# --------------------------------------------------------------------------- command judgement
# Every program is judged by an ALLOWLIST of flags (a denylist loses to getopt abbreviations, clustered short flags and attached values).
# A flag that is not listed makes the whole command fall through to the normal decision.
def flags_ok(args, short="", long_exact=(), long_prefix=(), valued=()):
    """short: letters allowed in a cluster; valued: flags that take the next word (a short one may also carry it attached: -A3)."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            return True
        if a in valued:
            i += 2
            continue
        if a.startswith("--"):
            if not (a in long_exact or (long_prefix and a.startswith(tuple(long_prefix)))):
                return False
        elif a.startswith("-") and len(a) > 1:
            body = a[1:]
            if "-" + body[0] in valued:
                i += 1
                continue
            if not set(body) <= set(short):
                return False
        i += 1
    return True


def operands(args, valued=()):
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a in valued:
            i += 2
            continue
        if a == "--":
            out += args[i + 1:]
            break
        if not (a.startswith("-") and len(a) > 1):
            out.append(a)
        i += 1
    return out


SED_SCRIPT = re.compile(r"""^\s*(?:(?:\d+|\$|/[^/]*/)(?:,(?:\d+|\$|/[^/]*/|\+\d+))?)?!?\s*(?:[pPdq=ln]|s(.)(?:(?!\1).)*\1(?:(?!\1).)*\1[gIip0-9]*)?\s*$""")


def ok_sed(args):
    if not flags_ok(args, short="nEsrzu", long_exact=("--quiet", "--silent", "--regexp-extended", "--separate", "--unbuffered"),
                    long_prefix=("--expression=",), valued=("-e", "-l")):
        return False
    scripts, files, i = [], [], 0
    while i < len(args):
        a = args[i]
        if a == "-e":
            scripts.append(args[i + 1]); i += 2; continue
        if a == "-l":
            i += 2; continue
        if a.startswith("-e") and len(a) > 2 and not a.startswith("--"):  # attached script: -e1p
            scripts.append(a[2:]); i += 1; continue
        if a.startswith("-l") and len(a) > 2 and not a.startswith("--"):
            i += 1; continue
        if a.startswith("--expression="):
            scripts.append(a.split("=", 1)[1])
        elif not (a.startswith("-") and a != "-"):
            files.append(a)
        i += 1
    if not scripts:
        if not files:
            return False
        scripts = [files.pop(0)]
    return all(not piece.strip() or SED_SCRIPT.match(piece) for s in scripts for piece in s.split(";"))


def ok_awk(args):
    i, prog = 0, None
    while i < len(args):
        a = args[i]
        if a in ("-F", "-v"):
            i += 2
            continue
        if (a.startswith("-F") or a.startswith("-v")) and len(a) > 2:
            i += 1
            continue
        if a.startswith("-"):
            return False
        prog = a
        break
    return prog is not None and not re.search(r"system|getline|ENVIRON|ARGV|ARGC|\||>(?!=)|close\s*\(|fflush|@|/dev/", prog)


def ok_find(args):
    bad = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
    return not any(a in bad for a in args)


def ok_sort(args):
    return flags_ok(args, short="nrukfbsdgMhVRiCc0123456789,", long_exact=("--numeric-sort", "--reverse", "--unique", "--ignore-case", "--stable",
                    "--human-numeric-sort", "--version-sort", "--month-sort", "--general-numeric-sort", "--ignore-leading-blanks", "--dictionary-order"),
                    long_prefix=("--key=", "--field-separator="), valued=("-k", "-t"))


def ok_uniq(args):
    return flags_ok(args, short="cduiD") and len(operands(args)) + args.count("-") <= 1


def ok_grep(args):
    return flags_ok(args, short="ivnclLEFwxqsHhoaIZ0123456789", long_exact=("--line-buffered", "--ignore-case", "--invert-match", "--count", "--files-with-matches",
                    "--no-messages", "--quiet", "--only-matching", "--word-regexp", "--fixed-strings", "--extended-regexp", "--no-filename", "--with-filename",
                    "--line-number", "--null", "--text", "--binary-files=without-match"), long_prefix=("--color=", "--regexp=", "--max-count=", "--after-context=",
                    "--before-context=", "--context="), valued=("-e", "-m", "-A", "-B", "-C"))


def ok_rtk_grep(args, cwd):
    """`rtk grep` searches recursively (hidden files skipped). Allowlisted flags, no `--` and no -g/--glob (rg takes `--pre`, `--hidden` and globs that
    re-include hidden files), and a root inside a project working tree (strictly inside a development or scratch root, never the root itself) that holds no credential-named file."""
    valued = ("-e", "-m", "-A", "-B", "-C", "-t", "--max-len", "--max", "--file-type", "-l", "-T")
    if "--" in args or not flags_ok(args, short="ivnclwxqsHhoFEIa0123456789", long_exact=("--context-only", "--ultra-compact", "--ignore-case", "--invert-match",
                    "--count", "--files-with-matches", "--word-regexp", "--fixed-strings", "--line-buffered", "--no-messages", "--only-matching"),
                    long_prefix=("--color=", "--regexp=", "--max-count=", "--max-len=", "--max=", "--file-type="), valued=valued):
        return False
    ops = operands(args, valued)
    roots = ops[1:] or ["."]  # first operand is the pattern
    base = os.path.realpath(cwd)
    roots_real = [os.path.realpath(r) for r in READ_ROOTS]
    if base in roots_real or not any(base.startswith(r + "/") for r in roots_real):  # strictly inside a known development or scratch root, never the root itself
        return False
    for r in roots:
        p = os.path.realpath(os.path.join(cwd, tilde(r)))
        if not (p == base or p.startswith(base + "/")):
            return False
        tree_secret_scan(p)
    return True


def tree_secret_scan(root, cap=4000):
    """Ask when a non-hidden credential-named file sits under `root` (rg would print it); fall through when the tree is too big to judge."""
    seen = 0
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not x.startswith(".") and x not in ("node_modules", "target", "__pycache__")]
        for f in files:
            seen += 1
            if seen > cap:
                raise Reject("tree too large to judge")
            if not f.startswith(".") and _SECRET_RE.search(os.path.join(d, f)):
                raise SecretRead(f)


GIT_DANGEROUS = ("output", "ext-diff", "textconv", "no-index", "open-files-in-pager", "exec", "exec-path", "upload-pack", "receive-pack", "git-dir", "work-tree",
                 "namespace", "config-env", "paginate", "pager", "super-prefix", "attr-source", "help")
GIT_READ = {"status", "diff", "log", "show", "rev-parse", "rev-list", "ls-files", "ls-tree", "merge-base", "describe", "shortlog", "name-rev", "for-each-ref",
            "show-ref", "branch", "tag", "stash", "worktree"}


def git_option_dangerous(a):
    if a.startswith("--"):
        name = a[2:].split("=", 1)[0]
        return bool(name) and any(d.startswith(name) for d in GIT_DANGEROUS)
    return a.startswith("-O") or a == "-h"


GIT_HELPER_KEYS = r"^(core\.(fsmonitor|pager|alternaterefscommand)|pager\.|filter\.|diff\..*(external|textconv|command)|diff\.external|gpg\.|log\.showsignature)"


def git_config_runs_helpers(cwd):
    """Repo or global config that makes status/diff/log run a program (fsmonitor, external diff, textconv, gpg, pager): judged from the config itself."""
    try:
        r = subprocess.run(["git", "-C", cwd, "config", "--get-regexp", GIT_HELPER_KEYS], capture_output=True, text=True, timeout=2,
                           env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": HOME, "GIT_TERMINAL_PROMPT": "0"})
    except Exception:  # noqa: BLE001
        return True
    return bool(r.stdout.strip())


def ok_git(args, cwd):
    i, eff = 0, cwd
    while i < len(args) and args[i].startswith("-"):
        if args[i] in ("--no-pager", "--no-optional-locks", "--no-replace-objects"):
            i += 1
        elif args[i] == "-C" and i + 1 < len(args):
            secret_hit(tilde(args[i + 1]), cwd)
            eff = os.path.realpath(os.path.join(eff, tilde(args[i + 1])))
            i += 2
        else:
            return False
    if i >= len(args) or args[i] not in GIT_READ:
        return False
    verb, rest = args[i], args[i + 1:]
    if any(git_option_dangerous(a) for a in rest) or "--show-signature" in rest or git_config_runs_helpers(eff) or os.path.exists(os.path.join(eff, ".gitmodules")):  # a submodule's own config is not read here
        return False
    if verb == "branch":
        takes_pattern = ("--contains", "--merged", "--no-merged", "--list", "-l")
        for j, a in enumerate(rest):
            if not a.startswith("-") and not (j and rest[j - 1] in takes_pattern):
                return False  # a bare name would create a branch
        return flags_ok([a for a in rest if a.startswith("-")], short="avrl", long_exact=("--list", "--show-current", "--no-color", "--all", "--remotes", "--verbose",
                        "--contains", "--merged", "--no-merged"), long_prefix=("--sort=", "--format=", "--color="))
    if verb == "tag":
        return all(a in ("-l", "--list") or not a.startswith("-") for a in rest) and (not rest or rest[0] in ("-l", "--list"))
    if verb == "stash":
        return bool(rest) and rest[0] in ("list", "show")
    if verb == "worktree":
        return rest == ["list"] or rest == ["list", "--porcelain"]
    return True


def has_flag(args, *names, prefix=()):
    return any(a in names or any(a.startswith(p) for p in prefix) for a in args)


GH_READ = {("pr", "view"), ("pr", "list"), ("pr", "checks"), ("pr", "diff"), ("pr", "status"), ("issue", "view"), ("issue", "list"),
           ("issue", "status"), ("run", "view"), ("run", "list"), ("repo", "view"), ("release", "view"), ("release", "list")}


def ok_gh(args):
    pos = [a for a in args[:2]]
    if len(pos) < 2 or tuple(pos) not in GH_READ:
        return False
    if any("://" in a or re.match(r"^[^/=\s]+\.[^/\s]+/[^/]+/[^/]+", a) or a.count("/") > 1 and not a.startswith(("-", ".", "/")) for a in args[2:]):
        return False  # a URL or HOST/OWNER/REPO operand points gh at another host
    # --jq/--template evaluate an expression that can read the environment; --web opens a browser; nothing else is needed for a read
    return flags_ok(args[2:], short="LsSRlc0123456789", long_exact=("--comments", "--name-only", "--patch", "--stat", "--watch", "--failed", "--log-failed",
                    "--verbose", "--exit-status"), long_prefix=("--json=", "--repo=", "--limit=", "--state=", "--search=", "--author=", "--label=", "--base=", "--head=",
                    "--branch=", "--workflow=", "--status="), valued=("--json", "--repo", "-R", "--limit", "-L", "--state", "-s", "--search", "-S", "--author",
                    "--label", "--base", "--head", "--branch", "--workflow", "--status")) and "-q" not in args and "--jq" not in args


def no_cargo_wrapper(cwd):
    """cargo runs `rustc -vV` through build.rustc-wrapper from any .cargo/config* above the cwd: refuse when one is configured (cwd comes from the event)."""
    d = os.path.realpath(cwd)
    dirs = []
    while True:
        dirs.append(d)
        if d in ("/", HOME):
            break
        d = os.path.dirname(d)
    dirs.append(HOME)
    for d in dirs:
        if os.path.exists(os.path.join(d, "rust-toolchain.toml")) or os.path.exists(os.path.join(d, "rust-toolchain")):
            return False  # the rustup proxy may download a toolchain
        for name in ("config.toml", "config"):
            f = os.path.join(d, ".cargo", name)
            try:
                if os.path.isfile(f) and re.search(r"wrapper|runner|rustc|include|linker", open(f).read()):
                    return False
            except OSError:
                return False
    return True


def ok_cargo(args, cwd):
    if args in (["--version"], ["-V"]):
        return True
    if not args:
        return False
    v, rest = args[0], args[1:]
    if v == "metadata":
        return "--offline" in rest and no_cargo_wrapper(cwd) and flags_ok(rest, long_exact=("--offline", "--no-deps", "--frozen", "--locked"), long_prefix=("--format-version=",),
                                                 valued=("--format-version",))
    if v == "tree":
        return "--offline" in rest and no_cargo_wrapper(cwd) and flags_ok(rest, short="eid", long_exact=("--offline", "--frozen", "--locked", "--workspace"), long_prefix=("--depth=",),
                                                 valued=("--depth", "-p", "--package"))
    return False


CHECKOUT_RE = re.compile(r"^" + re.escape(HOME) + r"/Bryant-Developments/coding-agent-environment(-main-view)?/scripts/")


def ok_script(args, cwd):
    """python3 <scripts/X.py> from the owner's two stable coding-agent-environment checkouts, read-only subcommands only."""
    if not args or args[0].startswith("-"):
        return False
    path = os.path.realpath(os.path.join(cwd, tilde(args[0])))
    if not CHECKOUT_RE.match(path) or not os.path.isfile(path):
        return False
    rest = [a for a in args[1:] if a != "--json"]
    if rest and rest[-1] == ".":  # the rtk rewrite appends a bare ` .` to some commands (measured with the host matrix); it names nothing here
        rest = rest[:-1]
    name = os.path.basename(path)
    if name == "disk-admission.py":
        return rest in (["status"], ["queue", "status"])
    if name == "owner-merge-gate.py":  # the read-only merge gate: `check` and `verify` only; the settings file is read by the script, never printed
        return bool(rest) and rest[0] in ("check", "verify") and flags_ok(rest[1:], long_exact=("--ci-unavailable", "--ci-exception"),
                valued=("--repo", "--pr", "--owners", "--settings", "--version-policy", "--local-first-config", "--base", "--head"))
    if name == "memory-admission.py":
        return len(rest) in (1, 3) and rest[0] == "check" and (len(rest) == 1 or (rest[1] == "--weight" and rest[2] in ("light", "heavy")))
    return False


def ok_python(args, cwd):
    if args in (["--version"], ["-V"]):
        return True
    return ok_script(args, cwd)


def ok_jq(args):
    if not flags_ok(args, short="rcCeSMn", long_exact=("--raw-output", "--compact-output", "--exit-status", "--sort-keys", "--null-input", "--slurp"), valued=("--arg",)):
        return False
    return not any(re.search(r"\benv\b|\$ENV|input|import|include|\$__|debug|stderr|halt", a) for a in args if not a.startswith("-"))


def ok_diff(args):
    return flags_ok(args, short="uqswbBiy0123456789", long_exact=("--brief", "--strip-trailing-cr", "--ignore-space-change", "--ignore-all-space"),
                    long_prefix=("--unified=",), valued=("-U",))


def ok_tree(args):
    """`-L N` as two words only; no other valued flag (tree's own parser is not getopt, so a clustered valued flag cannot be judged)."""
    rest, i = [], 0
    while i < len(args):
        if args[i] == "-L" and i + 1 < len(args) and args[i + 1].isdigit():
            i += 2
            continue
        rest.append(args[i])
        i += 1
    return flags_ok(rest, short="adfFCniD", long_exact=("--noreport",))


SIMPLE_FLAGS = {  # program -> (short letters, valued flags)
    "cat": ("nbsvAeEtTu", ()), "head": ("nqv0123456789", ("-n", "-c")), "tail": ("nfFqv0123456789", ("-n", "-c")), "wc": ("lwcmL", ()),
    "cut": ("sn", ("-c", "-d", "-f", "-b")), "tr": ("dcsC", ()), "echo": ("neE", ()), "printf": ("", ()), "df": ("ghkHPTilm", ()), "du": ("ahksxcdLH0123456789", ("-d",)),
    "ls": ("alhtrSR1FdGisLpAkn", ()), "stat": ("xnlstFqLr", ("-f", "-c", "-t")), "pwd": ("LP", ()), "basename": ("", ()), "dirname": ("", ()), "realpath": ("q", ()),
    "readlink": ("fn", ()), "cmp": ("ls", ()), "sleep": ("", ()), "true": ("", ()), "false": ("", ()), "uname": ("asmnrv", ()), "whoami": ("", ()), "uptime": ("", ()),
    "vm_stat": ("", ()), "break": ("", ()), "continue": ("", ()),
}
RTK_NATIVE = {"ls", "tree", "find", "wc", "df", "du", "diff", "cat", "head", "tail"}


def judge(argv, cwd, state):
    """True when one simple command is read-only. argv[0] is never taken from a path (a script or a file named like a tool does not count)."""
    if not argv:
        return False
    prog, args = argv[0], argv[1:]
    if "/" in prog:
        return False
    skip_values = set()
    if prog in ("python3", "python") and args and os.path.basename(args[0]) == "owner-merge-gate.py":
        gate = os.path.realpath(os.path.join(cwd, tilde(args[0])))
        if CHECKOUT_RE.match(gate) and os.path.isfile(gate):  # a trusted checkout's gate reads these files itself and never prints them
            skip_values = {args[i + 1] for i, a in enumerate(args[:-1]) if a in ("--settings", "--version-policy", "--local-first-config")}
    staging = prog == "git" and args[:1] == ["add"]  # no global option (-C, --work-tree, --attr-source ...) may precede the verb: it could move the path or change the verb
    for a in args:
        if a in skip_values:
            continue
        if staging and project_config_dotfile(a, cwd):
            continue
        secret_hit(tilde(a), cwd)
        if a.startswith("-") and not a.startswith("--") and len(a) > 2:
            secret_hit(tilde(a[2:]), cwd)  # an attached short-option value: -f.env
    if prog == "rtk":
        if not args:
            return False
        sub, rest = args[0], args[1:]
        if sub == "read":
            return bool(operands(rest, ("-l", "--level", "-m", "--max-lines", "--tail-lines"))) and flags_ok(
                rest, short="n", long_exact=("--line-numbers", "--ultra-compact"), valued=("-l", "--level", "-m", "--max-lines", "--tail-lines"))
        if sub == "grep":
            return ok_rtk_grep(rest, cwd)
        if sub in ("git", "gh") or sub in RTK_NATIVE:
            return judge([sub] + rest, cwd, state)
        return False
    if prog == "cd":
        return len(args) <= 1 and (not args or args[0] != "-")
    if prog == "sed":
        return ok_sed(args)
    if prog in ("awk", "gawk"):
        return ok_awk(args)
    if prog in ("grep", "egrep", "fgrep"):
        return ok_grep(args)
    if prog == "find":
        return ok_find(args)
    if prog == "sort":
        return ok_sort(args)
    if prog == "uniq":
        return ok_uniq(args)
    if prog == "date":
        return all(a == "-u" or a.startswith("+") for a in args)
    if prog == "git":
        return ok_git(args, cwd)
    if prog == "gh":
        return ok_gh(args)
    if prog == "cargo":
        return ok_cargo(args, cwd)
    if prog in ("python3", "python"):
        return ok_python(args, cwd)
    if prog == "jq":
        return ok_jq(args)
    if prog == "diff":
        return ok_diff(args)
    if prog == "tree":
        return ok_tree(args)
    if prog in ("test", "["):  # file and string tests only: `-v NAME` evaluates an array subscript
        return all(a in ("-f", "-d", "-e", "-s", "-r", "-w", "-x", "-z", "-n", "-L", "!", "=", "==", "!=", "]") or not (a.startswith("-") or "[" in a or "$" in a) for a in args)
    if prog == "echo":  # prints its operands; `echo ---` is text, not an option
        return True
    if prog == "printf":
        return not any(a.startswith("-") for a in args)  # printf -v 'a[$(cmd)]' evaluates the subscript; no options at all
    if prog in SIMPLE_FLAGS:
        short, valued = SIMPLE_FLAGS[prog]
        return flags_ok(args, short=short, valued=valued)
    return False


SIMPLE_NAME = re.compile(r"^[A-Z][A-Z0-9]{0,5}$|^[a-z]$")
SHELL_SPECIAL = {"REPLY", "RANDOM", "LINENO", "TMOUT", "LINES", "MAIL", "WATCH", "TZ", "SECONDS", "COLUMNS", "HOSTNAME", "UID", "EUID", "GID", "PPID", "SHLVL", "ARGC",
                 "OPTARG", "OPTIND", "LANG", "TERM", "USER", "ENV", "HOME", "PATH", "IFS", "PWD", "SHELL", "ZDOTDIR", "TMPDIR", "NULLCMD", "PAGER", "EDITOR"}
PROTECTED_VAR = re.compile(r"^(HOME|PATH|CDPATH|FPATH|MANPATH|MODULE_PATH|IFS|SHELL|ENV|BASH_ENV|PS[0-9]|PROMPT|PROMPT_COMMAND|GLOBIGNORE|FIGNORE|GIT_|GH_|GITHUB_|LD_|DYLD_|PYTHON|PYTEST_|CARGO_|RUST|RIPGREP|RTK_|NODE_|NPM_|PAGER|EDITOR|VISUAL|LESS|TMPDIR|XDG_|LC_|LANG|OLDPWD|PWD|SSH_|AWS_|AZURE_|GOOGLE_|CLOUDSDK|DOCKER_|KUBE|SSL_|CURL_|HTTPS?_PROXY|ALL_PROXY|NO_PROXY|BROWSER|HIST|ZDOT|ZSH|BASH|USER|LOGNAME|TERM)", re.I)
KILLERS = {"pkill", "killall", "kill"}
WORKTREE_MUTATING = {"remove", "prune"}  # move, lock, unlock and repair only rearrange or protect a worktree: routine
COARSE_DANGER = re.compile(
    r"\b(pkill|killall|kill)\b"
    r"|\brm\b[^\n;&|]*\s(-\S*[rRf]\S*|--rec\S*|--force)"
    r"|worktree\s+(remove|prune)\b"
    r"|worktree\s+add\b[^\n;&|]*(\$|\x60|\s(-[A-Za-z]*[fB][A-Za-z]*|--(f|fo|for|forc|force|l|lo|loc|lock|o|or|orp|orph|orpha|orphan|r|re|rea|reas|reaso|reason))(\s|=|$))"
    r"|\b[A-Za-z_][A-Za-z0-9_]*=\S*\s+(rtk\s+)?git\b[^\n;&|]*worktree\s+add\b"
    r"|\bgit\b[^\n;&|]*\bpush\b[^\n;&|]*(--force|--delete|--mirror|\s-f\b|\s\+\S)"
    r"|reset\s+--ha|\bgit\b[^\n;&|]*\bclean\b|\bgit\b[^\n;&|]*\brestore\b(?![^\n;&|]*--staged)"
    r"|gh\b[^\n;&|]*\bpr\b[^\n;&|]*\bmerge\b|\bfind\b[^\n;&|]*-delete|xargs\s+(\S+\s+)*rm\b")
INTERPRETERS = (r"timeout|gtimeout|nice|ionice|stdbuf|caffeinate|flock|chronic|nohup|time|command|builtin|watch|parallel|bash|sh|zsh|dash|ksh|csh|tcsh|fish|eval|ssh|su|osascript|source|exec|xargs|env|sudo|awk|gawk|nawk|sed|find|make|sqlite3|tclsh|lua|php|perl|ruby|"
                r"python[0-9.]*|node|nodejs|deno|bun|swift|julia|Rscript|pwsh|powershell")
WRAPPER_WORD = re.compile(r"(^|[;&|(`\s\"'\\])(\S*/)?(%s)(?=[\s;&|)\"'`]|$)" % INTERPRETERS)  # basename match: /bin/bash, \bash, "bash" all count
HEREDOC_DATA = re.compile(r"<<-?\s*'(\w+)'")
DEVNULL_HEREDOC = re.compile(r"^\s*cat\s+<<-?\s*'\w+'\s*>\s*/dev/null\s*$")  # a here-document discarded to /dev/null is only text
SAFE_HEREDOC_LINE = re.compile(r"^\s*(rtk\s+)?(git\s+(commit|tag|notes|merge)|gh\s+(pr|issue|release|gist))\s")  # no option before the verb: `git -c alias.x=!sh` would hand the body to a shell


def has_wrapper(src):
    """A shell/interpreter command word outside quoted text (a quoted word that is itself an interpreter name, like "bash" -c, counts too)."""
    bare = re.sub(r"""(["'])((?:\S*/)?(?:%s))\1""" % INTERPRETERS, r"\2", src)
    return bool(WRAPPER_WORD.search(strip_inert(bare)))


def stage_is_wrapper(reason):
    """The tokenizer resolved the stage's program (through quote concatenation or a variable): a shell or interpreter there runs its quoted argument."""
    m = re.match(r"stage: (\S+)$", str(reason))
    return bool(m and re.fullmatch(INTERPRETERS, os.path.basename(m.group(1))))


def strip_heredocs(src):
    """Drop the body of a quoted-delimiter heredoc only when its line is a plain `git`/`gh` command (a commit or PR body is data). Any other consumer, a pipe,
    a chained command or an interpreter on the opener line keeps the body live, because the shell or interpreter will run it."""
    lines, out, i = src.split("\n"), [], 0
    while i < len(lines):
        ln = lines[i]
        out.append(ln); i += 1
        m = HEREDOC_DATA.search(ln)
        if m and ln.count("<<") == 1 and (DEVNULL_HEREDOC.match(ln) or SAFE_HEREDOC_LINE.match(ln)) and not re.search(r"[|;&`>]|\$\(|\$\{|(^|\s)\.(\s|$)|\b(%s)\b" % INTERPRETERS, HEREDOC_DATA.sub("", DEVNULL_HEREDOC.sub("", ln)).replace("$(cat", "")):
            end = next((k for k in range(i, len(lines)) if re.match(r"^[ \t]*" + re.escape(m.group(1)) + r"[ \t]*$", lines[k])), None)
            if end is not None:
                i = end  # keep the terminator line itself
    return "\n".join(out)


def strip_inert(src):
    """Text a shell never evaluates is data: safe-heredoc bodies, single-quoted strings, double-quoted strings without an expansion. A commit message that
    mentions `rm -rf` is not a delete. Any double-quoted expansion (`$` or a backtick) leaves quote state in doubt, so no quoted text is stripped."""
    src = strip_heredocs(src)
    if re.search(r"<<-?\s*['\"\\\w]", src):
        return src  # a heredoc survived (its consumer may run it): its body, quotes and all, stays live
    out, i, n = [], 0, len(src)
    while i < n:
        c = src[i]
        if c == "\\" and i + 1 < n:
            out.append(src[i:i + 2]); i += 2; continue
        if c == "'" and not (out and out[-1].endswith("$")):
            j = src.find("'", i + 1)
            if j < 0:
                return src
            out.append("''"); i = j + 1; continue
        if c == '"':
            j = i + 1
            while j < n and src[j] != '"':
                if src[j] in "$`":
                    return src
                j += 2 if src[j] == "\\" else 1
            if j >= n:
                return src
            out.append('""'); i = j + 1; continue
        out.append(c); i += 1
    return "".join(out)


SCRATCH_ROOTS = ("/private/tmp", "/tmp", "/private/var/folders", "/var/folders")


def rm_only_in_scratch(args, cwd):
    """Disposable cleanup: every operand resolves strictly inside a temp root (never the root itself), with no `..` or trailing slash, and no
    component that is a symlink (a link planted earlier would redirect the delete)."""
    ops = [a for a in args if not a.startswith("-")]
    if not ops or any(re.search(r"[^A-Za-z0-9._/@+=,-]", a) for a in ops) or any(a.endswith("/") or ".." in a.split("/") for a in ops):  # any shell-special character (brace, quote, glob, ~) may expand to something else
        return False
    roots = [os.path.realpath(r) for r in SCRATCH_ROOTS]
    for a in ops:
        full = os.path.normpath(os.path.join(cwd, os.path.expanduser(a)))
        root = next((r for r in SCRATCH_ROOTS if full.startswith(r + "/")), None)
        if root is None or not os.path.realpath(full).startswith(os.path.realpath(root) + "/"):
            return False
        walk = root
        for part in full[len(root) + 1:].split("/"):
            walk = os.path.join(walk, part)
            if os.path.islink(walk):  # the operand must not pass through a link, in this scratch tree or planted later
                return False
    return True


def danger(words, cwd="/", scratch_ok=False):
    """Operations the owner can authorize but must be asked about, found in any stage whatever the other stages are."""
    prog, args = words[0], words[1:]
    while prog in ("rtk", "proxy", "command", "nohup", "time", "sudo", "env", "xargs", "timeout", "gtimeout", "nice", "ionice", "stdbuf", "caffeinate", "flock", "chronic") and args:
        prog, args = args[0], args[1:]
        while args and (ASSIGN.match(prog) or prog.startswith("-")):  # env X=1 CMD, sudo -u USER CMD, env -i CMD
            if prog in ("-u", "-g", "-C") and args:
                args = args[1:]
            prog, args = (args[0], args[1:]) if args else ("", [])
    prog = os.path.basename(prog)
    if prog in KILLERS:
        raise AskNeeded("process-kill")
    if prog == "rm" and not (scratch_ok and rm_only_in_scratch(args, cwd)) and any(a in ("-r", "-R", "-f") or a.startswith("--rec") or a.startswith("--for") or (a.startswith("-") and not a.startswith("--") and set(a[1:]) & set("rRf")) for a in args):
        raise AskNeeded("recursive-or-forced-delete")
    if prog == "find" and "-delete" in args:
        raise AskNeeded("find-delete")
    if prog == "gh" and (("pr" in args and "merge" in args) or ("repo" in args and "delete" in args) or ("release" in args and "delete" in args)):
        raise AskNeeded("gh-destructive")
    if prog == "git":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env", "--exec-path") else 1
        verb, rest = (args[i], args[i + 1:]) if i < len(args) else ("", [])
        if verb == "worktree" and rest[:1] and rest[0] == "add":
            wargs = rest[1:]  # an ordinary `add [-b NEW] PATH [BASE]` is routine and not asked about here; any other option, and any global option before the verb, asks
            globals_ = [x for x in args[:i] if x != "-C"]
            safe = {"-b", "--detach", "--checkout", "--no-checkout", "-q", "--quiet", "--track", "--no-track", "--guess-remote", "--no-guess-remote"}
            if any(g.startswith("-") and g not in ("--no-pager", "--no-optional-locks", "--no-replace-objects") for g in globals_) \
                    or any(a.startswith("-") and a not in safe for a in wargs):
                raise AskNeeded("worktree-option-needs-approval")
        elif verb == "worktree" and rest[:1] and rest[0] in WORKTREE_MUTATING:
            raise AskNeeded("worktree-change")
        if verb == "push" and any(a in ("-f", "-d") or a.startswith(("--force", "--delete", "--mirror", "+", ":")) or (a.startswith("-") and not a.startswith("--") and set(a[1:]) & set("fd")) for a in rest):
            raise AskNeeded("force-or-delete-push")
        if verb == "reset" and any(a.startswith("--ha") for a in rest) or verb == "clean" or (verb == "restore" and not ("--staged" in rest and "--worktree" not in rest and "-W" not in rest)) or verb == "checkout" and any(a in ("-f", "--force", "--", ".") for a in rest) \
                or verb == "update-ref" and "-d" in rest or verb == "gc" and any(a.startswith("--prune") for a in rest):
            raise AskNeeded("discard-work")
        if verb == "branch" and any(a in ("--delete",) or (a.startswith("-") and not a.startswith("--") and set(a[1:]) & set("dD")) for a in rest) or verb == "tag" and any(a in ("-d", "--delete") for a in rest):
            raise AskNeeded("ref-delete")
        if verb == "stash" and rest[:1] and rest[0] in ("drop", "clear"):
            raise AskNeeded("stash-delete")


STRUCT_PREFIX = {"until", "while", "if", "elif", "then", "else", "do", "!"}
SAFE_LOOP_CMD = ("read",)


PY_HEREDOC = re.compile(r"((?:rtk\s+)?(?:uv\s+run\s+)?python[0-9.]*(?:\s+-[IuBsE]+)*(?:\s+-)?)[ \t]*<<-?[ \t]*(['\"])(\w+)\2([^\n]*)\n(.*?)\n[ \t]*\3[ \t]*(?=\n|$)", re.S)
DATA_HEREDOC = re.compile(r"(?m)^([ \t]*cat[ \t]+>>?[ \t]*[A-Za-z0-9._/@+=,~-]+)[ \t]*<<-?[ \t]*(['\"])(\w+)\2[ \t]*\n(.*?)\n[ \t]*\3[ \t]*(?=\n|$)", re.S)
PY_EXEC = re.compile(r"os\.(system|popen|exec\w*|spawn\w*)|subprocess|Popen|pty\.spawn")
LEADING_ASSIGN = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=([A-Za-z0-9._/@+=,-]+)[ \t]*(?:;|&&)")
SCRATCH_RM = re.compile(r"(?<![\w./-])rm((?:[ \t]+-[A-Za-z]+)+)((?:[ \t]+[^\s;&|<>()`'\"\\]+)+)[ \t]*(?=;|&&|\|\||\n|$)")
LINK_MAKERS = re.compile(r"(?<![\w./-])(ln|mv|rsync|ditto|install)\b|\bos\.(symlink|link|rename)\b")
SCRATCH_PKILL = re.compile(r"(?<![\w./-])pkill[ \t]+-f[ \t]+(/[A-Za-z0-9._/@+=,-]+)[ \t]*(?=;|&&|\|\||\n|$)")


OPENER_TAIL = re.compile(r"^[ \t]*(2>&1)?[ \t]*(\|[ \t]*(head|tail|wc|cat|grep|cut|sort|uniq)\b[^;&|`$()<>\n]*)?[ \t]*$")
OWN_PKILL_PATH = re.compile(r"/private/tmp/claude-\d+/[A-Za-z0-9_-]+/(?P<sid>[A-Za-z0-9-]+)/scratchpad/[A-Za-z0-9_/-]+(\.[A-Za-z0-9]+)?")


def _top_level_start(src, pos):
    """True when `pos` starts a command of its own: line start or right after && ; | and not inside a quote, backtick or substitution."""
    prefix = src[:pos]
    line = prefix.rsplit("\n", 1)[-1]
    if prefix.count("'") % 2 or prefix.count('"') % 2 or "`" in prefix or "$(" in prefix or "<(" in prefix or ">(" in prefix:
        return False
    return bool(re.fullmatch(r"[ \t]*((cd[ \t]+\S+[ \t]*)?(&&|;|\|\|)[ \t]*)*", line)) or not line.strip()


def neutralize_safe_parts(src, cwd, sid=""):
    """Rewrite parts that the Python-execution and scratchpad policies already authorize to an inert unknown command (the hook falls through to the
    normal decision, it never allows them), so the coarse keyword scan cannot ask about them. Conservative on purpose: any doubt keeps the original text.
    1. The body of a quoted-delimiter heredoc fed to python (python-exec-policy v1), only when EVERY `<<` in the command is such a heredoc (no nested
       heredoc, here-string or other consumer), it starts a command of its own, and the rest of its opener line is at most a read-only filter. A body that
       shells out (os.system, subprocess, ...) AND names a dangerous operation keeps the ask.
    2. The body of `cat > file <<'X'` under the same conditions: text being written, not executed.
    3. `rm -rf` whose operands are all ABSOLUTE paths strictly inside a temp root (rm_only_in_scratch: no link, no `..`, no glob), when that rm is the FIRST
       command, so nothing earlier in the command can plant a link or move a directory; a variable only when assigned once, literally, at the start.
    4. `pkill -f /private/tmp/claude-UID/PROJECT/<this session>/scratchpad/PATH`: a precise target in this session's own scratchpad."""
    try:
        matches = [m for m in PY_HEREDOC.finditer(src)] + [m for m in DATA_HEREDOC.finditer(src)]
        out = src
        if matches and src.count("<<") == len(matches) and all(_top_level_start(src, m.start()) for m in matches):
            def _py(m):
                body = m.group(5)
                if not OPENER_TAIL.match(m.group(4)) or (PY_EXEC.search(body) and COARSE_DANGER.search(body)):
                    return m.group(0)
                return m.group(1) + " <<'%s'%s\npass\n%s" % (m.group(3), m.group(4), m.group(3))
            out = PY_HEREDOC.sub(_py, out)
            out = DATA_HEREDOC.sub(lambda m: m.group(1) + " <<'%s'\ndata\n%s" % (m.group(3), m.group(3)), out)
        env, rest = {}, out
        while True:
            m = LEADING_ASSIGN.match(rest)
            if not m:
                break
            env[m.group(1)] = m.group(2)
            rest = rest[m.end():]
        first = SCRATCH_RM.search(rest.lstrip())
        if first and rest.lstrip().startswith(first.group(0)[:2]) and not LINK_MAKERS.search(out):
            def _rm(m):
                ops = []
                for o in m.group(2).split():
                    v = re.fullmatch(r"\$(\w+)|\$\{(\w+)\}", o)
                    if v:
                        name = v.group(1) or v.group(2)
                        if name not in env or len(re.findall(r"(?<![\w$])" + name + r"=", src)) != 1 or re.search(r"\b(for|read|export|declare|typeset|local|unset|eval|printf -v)\b[^\n;&|]*\b" + name + r"\b", src):
                            return m.group(0)
                        o = env[name]
                    ops.append(o)
                if not re.search(r"[rRf]", m.group(1)) or not all(o.startswith("/") for o in ops) or not rm_only_in_scratch(["-r"] + ops, cwd):
                    return m.group(0)
                return "policy-neutralized"
            head = rest.lstrip()
            lead = out[:len(out) - len(head)]
            out = lead + SCRATCH_RM.sub(lambda m: _rm(m) if m.start() == 0 else m.group(0), head)

        def _pk(m):
            pat = m.group(1)
            om = OWN_PKILL_PATH.fullmatch(pat)
            if om and sid and om.group("sid") == sid and ".." not in pat and rm_only_in_scratch(["-r", pat], cwd):
                return "policy-neutralized"
            return m.group(0)
        return SCRATCH_PKILL.sub(_pk, out)
    except Exception:  # noqa: BLE001 - a rewrite failure must keep the original, stricter text
        return src


def classify_command(src, cwd):
    """-> (True, reason) when every stage of `src` is read-only, (False, why) when it is not provable, ("ask", why) for an operation the owner must authorize."""
    res = _classify(src, cwd)
    if res[0] is False and not (res[1] == "stage: rm" and re.fullmatch(r"\s*rm(\s+[^\s;&|<>$`()\\\n'\"]+)+\s*", src)) and COARSE_DANGER.search(src if has_wrapper(src) or stage_is_wrapper(res[1]) else strip_inert(src)):  # an unprovable stage must not hide a dangerous one; a wrapper may run quoted text, so that is scanned raw
        return "ask", "dangerous-keyword"
    return res


def _classify(src, cwd):
    try:
        toks = tokenize(src)
        vars_, loopvars, failed = {}, set(), None
        cwds, pending = [cwd], None
        seg, segs, op = [], [], ";"
        for t in toks + [("op", ";")]:
            if t[0] == "op":
                segs.append((op, seg)); seg, op = [], t[1]
            else:
                seg.append(t)
        closed = ifs = fis = stages = 0
        solo = sum(1 for _, sg in segs if sg) == 1  # the scratch rm exemption holds only for a lone command: an earlier stage could plant a symlink or change directory
        in_body = any(t[0] == "word" and t[1] in ([("lit", "do")], [("lit", "then")], [("lit", "for")], [("lit", "while")], [("lit", "until")], [("lit", "if")])
                      for _, sg in segs for t in sg[:1])
        for op_before, seg in segs:
            if not seg:
                continue
            if pending is not None:  # the cd before this stage may have failed: keep both directories unless `&&` guarantees it succeeded
                old, new = pending
                cwds = list(dict.fromkeys(new if op_before == "&&" else old + new))
                pending = None
            if any(t[0] == "redir" for t in seg) and not all(redir_ok(t[1], t[2], t[3], c) for c in cwds for t in seg if t[0] == "redir"):
                failed = failed or (False, "redirect")
            words = [t for t in seg if t[0] == "word"]
            if not words:  # zsh runs $READNULLCMD/$NULLCMD (a pager) on a bare `< file`
                failed = failed or (False, "redirect without a command")
                continue
            seg_words = [expand_word(w, vars_) for w in words]
            while seg_words and seg_words[0] in STRUCT_PREFIX:
                if seg_words[0] == "if":
                    ifs += 1
                seg_words.pop(0)
            has_redir = any(t[0] == "redir" for t in seg)
            if not seg_words:
                if has_redir:  # `then < file`, `do < file`: still a null command
                    failed = failed or (False, "redirect without a command")
                continue
            first = seg_words[0]
            if has_redir and (first in ("done", "fi", "for", "cd") or all(ASSIGN.match(w) for w in seg_words)):
                failed = failed or (False, "redirect on a structure word, cd or assignment-only segment")  # no command runs: zsh would run its null command
                continue
            if first == "done":
                closed += 1
                if len(seg_words) > 1:
                    failed = failed or (False, "done args")
                continue
            if first == "fi":
                fis += 1
                if len(seg_words) > 1:
                    failed = failed or (False, "fi args")
                continue
            if first == "for":
                if len(seg_words) < 3 or seg_words[2] != "in" or not NAME.fullmatch(seg_words[1]) or seg_words[1] in os.environ or PROTECTED_VAR.match(seg_words[1]) or not SIMPLE_NAME.match(seg_words[1]) or seg_words[1] in SHELL_SPECIAL:
                    failed = failed or (False, "for")
                    continue
                loopvars.add(seg_words[1])
                for w in seg_words[3:]:
                    for c in cwds:
                        secret_hit(tilde(w), c)
                continue
            if all(ASSIGN.match(w) for w in seg_words):
                for w in seg_words:
                    m = ASSIGN.match(w)
                    if m.group(1) in loopvars or m.group(1) in os.environ or PROTECTED_VAR.match(m.group(1)) or not SIMPLE_NAME.match(m.group(1)) or m.group(1) in SHELL_SPECIAL:
                        failed = failed or (False, "assign to an existing or protected variable")
                    else:
                        vars_[m.group(1)] = tilde(m.group(2))
                continue
            if ASSIGN.match(first):
                rest_words = [w for w in seg_words if not ASSIGN.match(w)] if not all(ASSIGN.match(w) for w in seg_words) else []
                prefix = []
                while seg_words and ASSIGN.match(seg_words[0]):
                    prefix.append(ASSIGN.match(seg_words[0]).group(1))
                    seg_words = seg_words[1:]
                if seg_words and seg_words[0] in ("git", "rtk") and any(PROTECTED_VAR.match(n) for n in prefix):
                    raise AskNeeded("git with an overridden GIT_*/PATH/HOME environment")
                if seg_words:
                    danger(seg_words, cwds[-1], solo)  # `FOO=1 pkill x` is still a kill
                failed = failed or (False, "env prefix")
                continue
            if first == "cd":
                if in_body or len(seg_words) > 2 or (len(seg_words) == 2 and seg_words[1].startswith("-")):
                    failed = failed or (False, "cd form")  # a cd inside a loop or conditional body runs a number of times this parser does not model
                    continue
                raw = tilde(seg_words[1]) if len(seg_words) == 2 else HOME
                news = []
                for c in cwds:  # every directory the shell may be in at this point
                    nxt = os.path.normpath(os.path.join(c, raw))
                    real = os.path.realpath(nxt)
                    if ".." in raw.split("/") and real != nxt:  # logical and physical `..` disagree through a symlink: do not guess
                        failed = failed or (False, "cd dotdot through symlink")
                    secret_hit(real, c)
                    news.append(real)
                pending = (list(cwds), news)
                stages += 1
                continue
            danger(seg_words, cwds[-1], solo)
            if failed is None and not all(judge(seg_words, c, vars_) for c in cwds):
                failed = (False, "stage: " + first)
                continue
            if failed is not None:  # an unprovable earlier stage must not hide a credential path in a later one
                for w in seg_words:
                    for c in cwds:
                        secret_hit(tilde(w), c)
            stages += 1
        do_count = sum(1 for _, sg in segs if sg and sg[0][0] == "word" and sg[0][1] == [("lit", "do")])
        if failed:
            return failed
        if closed != do_count or fis != ifs:
            return False, "unbalanced"
        if stages == 0:
            return False, "empty"
        return True, "readonly-pipeline"
    except SecretRead:
        return "ask", "credential-path"
    except AskNeeded as e:
        return "ask", str(e)
    except Reject as e:
        return False, "reject: %s" % e
    except Exception as e:  # noqa: BLE001 - never raise out of a permission hook
        return False, "error: %s" % type(e).__name__


def expand_word(tok, vars_):
    return expand(tok[1], vars_)


# --------------------------------------------------------------------------- agent dispatch
READONLY_AGENTS = {"Explore", "Plan", "claude-code-guide", "caveman:cavecrew-investigator", "caveman:cavecrew-reviewer"}
DECLARES_READONLY = re.compile(r"^\s*(\*\*)?(independent\s+)?read[- ]only\b", re.I)


AGENT_KEYS = {"description", "prompt", "subagent_type", "name", "run_in_background"}


def classify_agent(tin):
    if not set(tin) <= AGENT_KEYS:  # mode, isolation, model overrides and anything else this hook has not judged
        return False, "agent-extra-fields"
    st = (tin.get("subagent_type") or "").strip()
    if st in READONLY_AGENTS:
        return True, "readonly-agent-type"
    if st in ("general-purpose", "") and DECLARES_READONLY.match(str(tin.get("prompt") or "")):
        return True, "readonly-declared-dispatch"
    return False, "agent-not-readonly"


# --------------------------------------------------------------------------- entry
JIRA_BASES = ("searchJiraIssuesUsingJql", "getJiraIssue", "createJiraIssue", "editJiraIssue", "addCommentToJiraIssue", "transitionJiraIssue", "getTransitionsForJiraIssue",
              "getVisibleJiraProjects", "getJiraProjectIssueTypesMetadata", "getJiraIssueTypeMetaWithFields", "createIssueLink", "getIssueLinkTypes", "lookupJiraAccountId",
              "atlassianUserInfo", "getAccessibleAtlassianResources", "getTeamworkGraphContext", "getTeamworkGraphObject", "addTeamworkGraphContext", "addWorklogToJiraIssue",
              "getJiraIssueRemoteIssueLinks")  # exactly the Jira tools the owner's settings already allow; nothing new is authorized here
JIRA_TOOLS = {"mcp__%s__%s" % (srv, b) for srv in ("claude_ai_Atlassian_Rovo", "plugin_atlassian_atlassian") for b in JIRA_BASES}
INTERNAL_TOOLS = {"ScheduleWakeup", "ReadNotifications", "ToolSearch"}  # resume this session / read its own queue / load tool schemas: no effect outside it
PEER_SOCK = re.compile(r"^uds:(/tmp/cc-socks/\d+\.sock)$")
SUBAGENT_ID = re.compile(r"^[0-9a-f]{16,40}$")
READ_ROOTS = (os.path.join(HOME, "Bryant-Developments"), "/tmp", "/private/tmp", "/private/var/folders", os.path.join(HOME, ".cache/coding-agent-environment"),
              os.path.join(HOME, ".cargo/shared-target"), os.path.join(HOME, "Library/Application Support/rtk/tee"))


def local_peer(to):
    """A subagent id, or a Claude Code session socket under /tmp/cc-socks that exists and is owned by this user (the owner's own local sessions)."""
    if SUBAGENT_ID.match(to):
        return True
    m = PEER_SOCK.match(to)
    if not m:
        return False
    try:
        st = os.stat(m.group(1))
    except OSError:
        return False
    return stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid()


def read_root_ok(path, cwd):
    p = os.path.realpath(os.path.join(cwd, path))
    roots = [os.path.realpath(cwd)] if os.path.realpath(cwd) not in (os.path.realpath(HOME), "/") else []
    roots += [os.path.realpath(r) for r in READ_ROOTS]
    return any(p == r or p.startswith(r + "/") for r in roots)
SECRET_TEXT = re.compile(r"ghp_[A-Za-z0-9]{20,}|github_pat_|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY|xox[abp]-|AIza[0-9A-Za-z_-]{30,}|eyJ[A-Za-z0-9_-]{30,}\.[A-Za-z0-9_-]{10,}\.")


def decide(event):
    tool, tin, cwd = event.get("tool_name"), event.get("tool_input") or {}, event.get("cwd") or os.getcwd()
    if tool in ("Bash", "Monitor"):
        cmd = tin.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return None, "no-command"
        return classify_command(neutralize_safe_parts(cmd, cwd, str(event.get("session_id") or "")), cwd)
    if tool in ("Agent", "Task"):
        return classify_agent(tin)
    if tool == "Read":
        path = tin.get("file_path")
        if not isinstance(path, str) or not path:
            return None, "no-path"
        rp = os.path.realpath(os.path.join(cwd, tilde(path)))
        ch = os.path.join(os.path.realpath(HOME), ".claude")
        if re.match(re.escape(ch) + r"/(projects/[^/]+/memory/|skills/|agents/|commands/|rules/|CLAUDE\.md$|RTK\.md$)", rp) and "/.." not in path and rp.endswith(".md") and not _SECRET_RE.search(rp):
            return True, "native-read-claude-docs"  # memory notes, skills, agents and rules are documentation, not credentials
        sid = str(event.get("session_id") or "")
        if len(sid) >= 8 and re.fullmatch(r"[A-Za-z0-9-]+", sid) and ".." not in path.split("/") and re.fullmatch(re.escape(ch) + r"/projects/[^/]+/" + re.escape(sid) + r"/tool-results/[^/]+", rp):
            return True, "own-tool-results"  # this session's own saved tool output, never another session's
        try:
            secret_hit(tilde(path), cwd)
        except SecretRead:
            return "ask", "credential-path"
        except Reject:
            return False, "unjudgeable-path"
        if not read_root_ok(tilde(path), cwd):
            return None, "read-outside-project-roots"  # the normal permission decision applies
        return True, "native-read"
    if tool in INTERNAL_TOOLS:
        return True, "internal-" + tool
    if tool == "SendMessage":
        to, text = str(tin.get("to", "")), json.dumps(tin)
        if SECRET_TEXT.search(text):
            return "ask", "credential-in-message"
        if local_peer(to):
            return True, "internal-message"
        return False, "message-target-not-a-known-local-peer"
    if tool in JIRA_TOOLS:
        return (True, "authorized-jira") if not SECRET_TEXT.search(json.dumps(tin)) else ("ask", "credential-in-jira-write")
    return None, "tool-not-covered"


def log(event, ok, why):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        tin = event.get("tool_input") or {}
        basis = tin.get("command") or tin.get("prompt") or ""
        rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "tool": event.get("tool_name"), "decision": ok if ok == "ask" else ("allow" if ok else "fallthrough"),
               "why": why, "sid": str(event.get("session_id", ""))[:8], "sha": hashlib.sha256(str(basis).encode()).hexdigest()[:12]}
        with open(LOG, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass


ASK_TEXT = {
    "credential-path": "routine-readonly-hook: this reads a credential, key store or protected Claude Code config; approve only if intended",
    "credential-in-message": "routine-readonly-hook: the message text looks like a credential; approve only if intended",
    "credential-in-jira-write": "routine-readonly-hook: the Jira text looks like a credential; approve only if intended",
    "dangerous-keyword": "routine-readonly-hook: the command contains a delete, process-kill, worktree or force-push operation it cannot prove safe; approve only if intended",
    "recursive-or-forced-delete": "routine-readonly-hook: recursive or forced delete outside a disposable temp directory; approve only if intended",
    "process-kill": "routine-readonly-hook: process termination; target a precise /absolute/path pattern or a PID you own, never a bare name",
    "gh-destructive": "routine-readonly-hook: gh pr merge or repo/release delete is owner-gated; use the printed owner-merge-runner command",
    "worktree-change": "routine-readonly-hook: git worktree remove/prune/move; approve only if the worktree is yours and inactive",
    "force-or-delete-push": "routine-readonly-hook: force or delete push; approve only if intended",
    "discard-work": "routine-readonly-hook: discards uncommitted work; approve only if intended",
}


def ask_text(why):
    return ASK_TEXT.get(why) or "routine-readonly-hook: this operation needs owner authorization (%s)" % re.sub(r"[^A-Za-z0-9 _.:/-]", "", str(why))[:60]


def main():
    try:
        event = json.load(sys.stdin)
        ok, why = decide(event)
    except Exception:  # noqa: BLE001
        return 0
    if ok is None:
        return 0
    log(event, ok, why)
    if ok == "ask":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                                  "permissionDecisionReason": ask_text(why)}}))
    elif ok:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                                  "permissionDecisionReason": "routine read-only operation (%s)" % why}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
