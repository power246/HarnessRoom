"""Local Git worktrees and the evidence attached to scheduled tasks."""
import hashlib
import json
from pathlib import Path
import re
import subprocess


SCHEMA = """
CREATE TABLE IF NOT EXISTS git_plans (
 plan TEXT PRIMARY KEY REFERENCES plans(id), repo TEXT NOT NULL, branch TEXT NOT NULL,
 base TEXT NOT NULL, landed TEXT, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS git_jobs (
 task TEXT PRIMARY KEY REFERENCES tasks(id), kind TEXT NOT NULL, folder TEXT NOT NULL,
 base TEXT NOT NULL, incoming TEXT, revision TEXT, changes TEXT);
"""


def git(folder, *args, check=True):
    p = subprocess.run(
        ["git", "-c", "core.quotePath=false", "-c", "user.name=HarnessRoom", "-c", "user.email=harnessroom@localhost",
         "--literal-pathspecs",
         "-C", str(folder), *args], stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace")
    if check and p.returncode:
        raise ValueError((p.stderr or p.stdout or "Git 操作失败").strip())
    return p


def output(folder, *args):
    return git(folder, *args).stdout.rstrip("\n")


def repo_root(project):
    root = Path(output(project, "rev-parse", "--show-toplevel")).resolve()
    if root != Path(project).resolve():
        raise ValueError("请登记 Git 仓库的根目录，再选择交付分支。")
    return root


def branches(project):
    try:
        repo = repo_root(project)
    except (ValueError, OSError):
        return []
    names = output(repo, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").splitlines()
    return [name for name in names if not re.fullmatch(r"harnessroom/[0-9a-f-]{36}/code-[0-9a-f]{24}", name)]


def branch_tip(repo, branch):
    if (not isinstance(branch, str) or branch.startswith("-") or
            git(repo, "check-ref-format", "refs/heads/" + branch, check=False).returncode):
        raise ValueError("请选择已有的本地分支。")
    return output(repo, "rev-parse", "--verify", "refs/heads/" + branch + "^{commit}")


def digest(parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:24]


def managed_tree(repo, plan, label, base, create_branch=False):
    parent = Path(repo) / ".harnessroom-work"
    if parent.is_symlink() or parent.resolve().parent != Path(repo).resolve():
        raise ValueError("工作树目录必须在当前项目内。")
    if output(repo, "ls-tree", base, "--", ".harnessroom-work"):
        raise ValueError("项目已经跟踪 .harnessroom-work，请先腾出这处工作目录。")
    parent.mkdir(exist_ok=True)
    ignore = parent / ".gitignore"
    if not ignore.exists():
        try:
            with ignore.open("x", encoding="utf-8") as f:
                f.write("*\n")
        except FileExistsError:
            pass
    folder = parent / plan / label
    if folder.resolve() != folder:
        raise ValueError("任务工作目录指向了其他位置。")
    if folder.exists():
        check_tree(folder, repo, plan, create_branch)
    else:
        folder.parent.mkdir(exist_ok=True)
        mode = ["-b", f"harnessroom/{plan}/{label}"] if create_branch else ["--detach"]
        git(repo, "worktree", "add", *mode, str(folder), base)
    return str(folder)


def common_dir(folder):
    return Path(output(folder, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def check_tree(folder, repo, plan, task_branch):
    folder = Path(folder)
    if folder.resolve() != folder or repo_root(folder) != folder or common_dir(folder) != common_dir(repo):
        raise ValueError("任务工作目录已改变，请核对原工作树。")
    branch = git(folder, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip()
    expected = f"refs/heads/harnessroom/{plan}/{folder.name}" if task_branch else ""
    if branch != expected:
        raise ValueError("任务工作树已切换分支，请恢复派单时的分支。")


def is_ancestor(folder, older, newer):
    result = git(folder, "merge-base", "--is-ancestor", older, newer, check=False)
    if result.returncode not in (0, 1):
        raise ValueError(result.stderr.strip())
    return result.returncode == 0


def unmerged(folder):
    return output(folder, "diff", "--name-only", "--diff-filter=U", "-z").split("\0")[:-1]


def has_merge(folder):
    return git(folder, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0


def combine(config, commits):
    base, repo, plan = config["base"], config["repo"], config["plan"]
    if not commits:
        return repo, base, None
    folder = managed_tree(repo, plan, "merge-" + digest([base, commits]), base)
    if not is_ancestor(folder, base, "HEAD"):
        raise ValueError("合并工作目录已离开本次起点。")
    for rev in commits:
        if is_ancestor(folder, rev, "HEAD"):
            continue
        if not has_merge(folder):
            p = git(folder, "merge", "--ff", "--no-edit", rev, check=False)
            if p.returncode and not has_merge(folder):
                raise ValueError((p.stderr or p.stdout).strip())
        if has_merge(folder):
            incoming = output(folder, "rev-parse", "MERGE_HEAD")
            if incoming != rev:
                raise ValueError("合并目录里的提交与本次输入不同。")
            return folder, output(folder, "rev-parse", "HEAD"), incoming
    return folder, output(folder, "rev-parse", "HEAD"), None


def files_to_commit(folder, files):
    if not isinstance(files, list) or not all(isinstance(s, str) and s for s in files):
        raise ValueError("files 请填写要提交的文件名列表。")
    root = Path(folder).resolve()
    names = []
    for name in files:
        path = (root / name).resolve()
        if root not in path.parents or path.is_dir() or ".git" in [s.lower() for s in path.relative_to(root).parts]:
            raise ValueError("请选择任务工作目录内的具体项目文件。")
        names.append(path.relative_to(root).as_posix())
    return names


def complete(db, task, outcome, verified, files, revision):
    row = db.execute("""SELECT j.*,p.repo,p.plan FROM git_jobs j JOIN plan_attempts a ON a.task=j.task
                        JOIN git_plans p ON p.plan=a.plan WHERE j.task=?""", (task,)).fetchone()
    if not row or outcome != "complete":
        return
    folder, kind, base = row["folder"], row["kind"], row["base"]
    check_tree(folder, row["repo"], row["plan"], kind == "code")
    head = output(folder, "rev-parse", "HEAD")
    if not is_ancestor(folder, base, head):
        raise ValueError("交付版本必须包含这次派单的起点。")
    selected = []
    if kind == "verify":
        if files or revision != base or head != base or not isinstance(verified, str) or not verified.strip():
            raise ValueError("请在派单指定的提交上验收，在 revision 填写完整提交编号，在 verified 填写实际观察结果。")
    elif files:
        selected = files_to_commit(folder, files)
        permitted = set(selected)
        if kind == "repair":
            ancestor = output(folder, "merge-base", base, row["incoming"])
            permitted.update(output(folder, "diff", "--no-renames", "--name-only", "-z", ancestor, row["incoming"]).split("\0"))
        staged = output(folder, "diff", "--cached", "--no-renames", "--name-only", "-z").split("\0")[:-1]
        if set(staged) - permitted:
            raise ValueError("暂存区里还有未列入交付的文件。")
        git(folder, "add", "-A", "--", *selected)
    merging = has_merge(folder)
    if kind != "verify" and (merging or git(folder, "diff", "--cached", "--quiet", check=False).returncode == 1):
        if not files:
            raise ValueError("请先完成 Git 提交，或在 files 明确列出要代为提交的文件。")
        conflicts = unmerged(folder)
        if conflicts:
            raise ValueError("仍有冲突文件：" + "、".join(conflicts))
        message = ["--no-edit"] if merging else ["-m", "HarnessRoom task " + task]
        git(folder, "commit", *message)
        head = output(folder, "rev-parse", "HEAD")
    scope = ["--", *selected] if kind == "code" and selected else []
    dirty = output(folder, "status", "--porcelain", *scope)
    if dirty:
        raise ValueError("仍有未提交改动，请核对交付文件：" + dirty)
    if kind != "verify" and head == base:
        raise ValueError("未找到这项工作的代码提交。")
    if kind == "repair" and not is_ancestor(folder, row["incoming"], head):
        raise ValueError("修复提交必须包含冲突双方的版本。")
    if revision and head != revision:
        raise ValueError("提交编号与任务工作目录的实际版本不同。")
    changed = output(folder, "diff", "--name-status", "--no-renames", base, head)
    db.execute("UPDATE git_jobs SET revision=?,changes=? WHERE task=?", (head, changed, task))


def receipt(db, task, requested):
    row = db.execute("""SELECT j.revision,j.changes,p.repo,p.branch FROM git_jobs j
        JOIN plan_attempts a ON a.task=j.task JOIN git_plans p ON p.plan=a.plan
        WHERE j.task=? AND j.revision IS NOT NULL""", (task,)).fetchone()
    if row and requested and requested != row["revision"]:
        raise ValueError("这项任务已交付其他版本。")
    return dict(row) if row else {}


def publish(config, checked):
    repo, branch, base = config["repo"], config["branch"], config["base"]
    ref = "refs/heads/" + branch
    tip = branch_tip(repo, branch)
    if checked == tip:
        return "landed", checked
    if tip != base:
        return "moved", tip
    if not is_ancestor(repo, tip, checked):
        raise ValueError("验收版本未包含目标分支的起点。")
    records = output(repo, "worktree", "list", "--porcelain", "-z").split("\0\0")
    for record in records:
        fields = record.split("\0")
        if "branch " + ref not in fields:
            continue
        folder = fields[0].removeprefix("worktree ")
        dirty = output(folder, "status", "--porcelain")
        if dirty:
            return "waiting", "请先处理目标分支工作目录的改动：" + dirty
        if output(folder, "symbolic-ref", "HEAD") != ref or output(folder, "rev-parse", "HEAD") != base:
            return "waiting", "目标分支正在变化，稍后重试。"
        git(folder, "merge", "--ff-only", "--no-overwrite-ignore", checked)
        break
    else:
        git(repo, "update-ref", ref, checked, base)
    return "landed", checked
