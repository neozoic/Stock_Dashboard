r"""
auto_sync.py - 监控 Stock_Dashboard 目录,变动时自动 commit + push 到 GitHub + Gitee

用法:
    python tools/auto_sync.py
    或后台: tools\install_task.bat (注册到 Task Scheduler,开机自启)
    或单次: tools\sync_once.bat  (手动触发一次 sync)

触发阈值(可改):
    MIN_FILES = 1   # 至少 1 个文件变动
    MIN_LINES = 10  # 或至少 10 行 diff
DEBOUNCE_SECONDS = 300  # 文件变更后 5 分钟无新变动才触发 commit
PUSH_REMOTES = ["github", "gitee"]
"""
import os
import re
import subprocess
import time
import datetime
import random
import sys
from pathlib import Path

# 控制台程序(git/tasklist/netstat/taskkill/powershell)在 pythonw 父进程下
# 会自己开一个黑色控制台窗口并抢焦点(2026-11-23 实测: auto_sync 每 30 秒
# 弹一次)。CREATE_NO_WINDOW 让子进程静默运行，不占焦点。
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PROJECT_DIR = str(Path(__file__).resolve().parent.parent)
MIN_FILES = 1
MIN_LINES = 10
DEBOUNCE_SECONDS = 300
PUSH_REMOTES = ["github", "gitee"]
CHECK_INTERVAL = 30
LOG_FILE = os.path.join(PROJECT_DIR, "logs", "auto_sync.log")
LOCK_FILE = os.path.join(PROJECT_DIR, "logs", "auto_sync.lock")


def acquire_single_instance_lock():
    """单实例锁：install_task / start_sync / sync_once 三入口不可并存（git 操作会互踩）。
    拿到锁返回文件句柄（进程退出自动释放）；已有实例在跑则返回 None。"""
    import msvcrt
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    fh = open(LOCK_FILE, "a+b")
    try:
        # 必须先 seek(0)：msvcrt.locking 锁的是"从当前文件位置起 N 字节"，
        # 而 a+b 打开后位置在文件末尾 —— 两次打开若文件长度不同，
        # 两个实例会锁在**不同字节**上，双双"成功"拿到锁。
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        return fh
    except OSError:
        fh.close()
        return None


def log(msg):
    line = f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def run_git(args, retries=0, retry_delay=8):
    """跑一条 git 命令。

    retries>0 时失败会**重试**（指数退避 + 抖动）—— github.com 的连接会成片抽风
    （实测同一时刻裸 curl https://github.com/ 返回 000，DNS 稳定、
    api/codeload/raw 都正常，是那个 CDN 节点 57.155.223.240 偶发拥塞）。
    没有重试的话，每次抖动都会让 push 失败、只能等下一轮 5 分钟。

    ⚠️ subprocess.run(timeout=180) 超时会抛 TimeoutExpired —— 原来没有捕获，
    会一路冒泡出 main_loop（那里只接 KeyboardInterrupt）把守护进程打死。
    而 github 抽风时 push 卡住恰恰是最容易超时的场景。
    """
    last = (1, "", "")
    for attempt in range(retries + 1):
        try:
            r = subprocess.run(
                ["git", "-C", PROJECT_DIR] + args,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=_NO_WINDOW,
                timeout=180,
            )
        except subprocess.TimeoutExpired:
            last = (124, "", "git 超时（>180s）")
        except Exception as e:
            last = (1, "", "git 调用异常: %s" % e)
        else:
            last = (r.returncode, r.stdout.strip(), r.stderr.strip())
            if last[0] == 0:
                return last
        if attempt < retries:
            # 真·指数退避（原来说是指数、实际是线性 retry_delay*(n+1)），
            # 再叠一点随机抖动 —— 两个远端 + 计划任务与手动触发的时间点容易对齐，
            # 没有抖动的话网络恢复的瞬间会形成同步重试尖峰。
            wait = retry_delay * (2 ** attempt)
            wait += random.uniform(0, wait * 0.3)
            log("  git %s 失败(%d)，%.1fs 后重试 (%d/%d): %s"
                % (" ".join(args), last[0], wait, attempt + 1, retries,
                   (last[2] or "")[:120]))
            time.sleep(wait)
    return last


def run_git_push(remote):
    """推送到指定远端，带重试。

    github.com 的连接会成片抽风（实测），不重试的话每次抖动都白丢一次推送。
    """
    return run_git(["push", remote, "main"], retries=3, retry_delay=10)


def get_pending_changes():
    """返回 (file_count, line_diff, has_changes); has_changes=False 表示无变动。"""
    code, out, _ = run_git(["status", "--porcelain"])
    if code != 0 or not out:
        return 0, 0, False
    files = [l for l in out.splitlines() if l.strip()]
    file_count = len(files)
    # 计算 staged + unstaged 的 line diff
    code, out, _ = run_git(["diff", "--numstat"])
    line_diff = 0
    for l in out.splitlines():
        parts = l.split()
        if len(parts) >= 2:
            try:
                # 'X Y file' 中的 X (added) + Y (deleted) 视为 diff
                line_diff += int(parts[0]) + int(parts[1])
            except ValueError:
                pass
    return file_count, line_diff, True


def is_significant(file_count, line_diff):
    # 原来是 `or`：MIN_FILES=1 时任何单文件变动都算显著，MIN_LINES 永远不起作用。
    # 改成 `and` 才符合文件头"至少 1 个文件变动 且 至少 10 行 diff"的描述。
    return file_count >= MIN_FILES and line_diff >= MIN_LINES


# 暂存区里出现这些名字就不提交。
# `git add -A` 是无差别全量暂存，而本仓库是**公开**的、每 5 分钟自动推送 ——
# .gitignore 只挡了 .env / AUDIT_*.md / logs/，任何新出现的 *.pem / *.key /
# secrets.json 都会在 5 分钟内被推到 GitHub。CI 的凭证检查是推送**之后**的事后
# 检测，救不了场，所以必须在提交前拦。
_SENSITIVE_PAT = re.compile(
    r"(?i)(\.pem|\.key|\.p12|\.pfx|\.crt)$"
    r"|(^|/)id_rsa(\.pub)?$"
    r"|(^|/)\.env$"
    r"|secret|credential",
)


def staged_sensitive_files():
    """暂存区里的敏感文件名列表；拿不到清单返回 None（调用方按最保守处理）。"""
    code, out, _ = run_git(["diff", "--cached", "--name-only"])
    if code != 0:
        return None
    return [n for n in out.splitlines()
            if n.strip() and _SENSITIVE_PAT.search(n)]


def commit_and_push():
    file_count, line_diff, _ = get_pending_changes()
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    msg = f"auto-sync: {ts} ({file_count} files, {line_diff} lines)"
    log(f"commit: {msg}")

    code, _, err = run_git(["add", "-A"])
    if code != 0:
        log(f"add 失败: {err}")
        return False
    # "nothing to commit" 在 stdout 而非 stderr；改用 diff --cached --quiet 判空（0=无暂存变动）
    code, _, _ = run_git(["diff", "--cached", "--quiet"])
    if code == 0:
        log("无暂存变动,跳过")
        return False

    # 提交前扫一遍暂存清单（见 _SENSITIVE_PAT 的说明）
    bad = staged_sensitive_files()
    if bad is None:
        log("[ERROR] 拿不到暂存清单，中止本次提交（安全优先）")
        run_git(["reset"])
        return False
    if bad:
        log("[ERROR] 暂存区含疑似敏感文件，中止提交: %s" % ", ".join(bad))
        run_git(["reset"])   # 取消暂存，下一轮重新来
        return False

    code, out, err = run_git(["commit", "-m", msg])
    if code != 0:
        log(f"commit 失败: {err or out}")
        return False

    for remote in PUSH_REMOTES:
        log(f"push {remote} ...")
        code, out, err = run_git_push(remote)
        if code == 0:
            log(f"  -> {remote} 推送成功")
        else:
            log(f"  -> {remote} 推送失败: {err[:200]}")
    return True


def remote_ahead_count(remote):
    """本地 main 比远端领先几个 commit；拿不到远端信息时返回 None"""
    code, out, _ = run_git(["rev-list", "--count", f"{remote}/main..main"])
    if code == 0:
        try:
            return int(out.strip() or 0)
        except ValueError:
            return None
    # 本地没有 remote/main 引用时，用 ls-remote 兜底
    code, out, _ = run_git(["ls-remote", remote, "refs/heads/main"])
    if code != 0 or not out.strip():
        return None
    remote_sha = out.split()[0]
    code, out2, _ = run_git(["rev-list", "--count", f"{remote_sha}..main"])
    if code != 0:
        return None
    try:
        return int(out2.strip() or 0)
    except ValueError:
        return None


def push_unpushed():
    """推送"已提交但未推送"的 commit。

    auto_sync 只在检测到未提交改动时才 commit+push, 所以手工 commit 的
    commit 会被漏掉, 一直卡在本地。这里单独补一次推送。
    """
    pushed = False
    for remote in PUSH_REMOTES:
        n = remote_ahead_count(remote)
        if not n:
            continue
        log(f"push {remote} ({n} 个已提交未推送)")
        code, out, err = run_git_push(remote)
        if code == 0:
            log(f"  -> {remote} 推送成功")
            pushed = True
        else:
            log(f"  -> {remote} 推送失败: {err[:200]}")
    return pushed


def main_loop():
    log(f"auto_sync 启动: 监控 {PROJECT_DIR}")
    log(f"  阈值: files >= {MIN_FILES} 或 lines >= {MIN_LINES}, debounce {DEBOUNCE_SECONDS}s")

    last_change_time = None
    last_summary = (0, 0)
    idle_ticks = 0

    try:
        while True:
            try:
                fc, ld, has = get_pending_changes()
                if has:
                    if (fc, ld) != last_summary:
                        # 变动内容变了 -> 重新计时
                        log(f"检测到变动: {fc} 文件, {ld} 行 (待 debounce)")
                        last_summary = (fc, ld)
                        last_change_time = time.time()
                    elif last_change_time and (time.time() - last_change_time) > DEBOUNCE_SECONDS:
                        # 内容已稳定 DEBOUNCE 秒 -> 提交并推送
                        # 注意提交时改动**还在**（这才是 debounce 的正确语义）；
                        # 之前把提交放在 else 分支(要求没有未提交改动)导致永远提交不了
                        if is_significant(*last_summary):
                            log(f"debounce 已过({DEBOUNCE_SECONDS}s),提交 {last_summary[0]} 文件 / {last_summary[1]} 行")
                            commit_and_push()
                        else:
                            log(f"变动未达阈值,跳过: {last_summary}")
                        last_change_time = None
                        last_summary = (0, 0)
                    idle_ticks = 0
                else:
                    # 没有未提交改动 -> 顺手补推"已提交未推送"的 commit (约每 5 分钟一次)
                    idle_ticks += 1
                    if idle_ticks % 10 == 0:
                        push_unpushed()
                    if last_change_time:
                        last_change_time = None
                        last_summary = (0, 0)
            except Exception as e:
                # 单轮出错不能打死守护进程 —— 原来这里只接 KeyboardInterrupt，
                # 任何一次没预料到的异常（git 超时、共享目录 IO 失败）都会让
                # 自动同步永久停摆，而且没有任何提示。
                log("[ERROR] 本轮同步出错，跳过: %r" % (e,))
            time.sleep(CHECK_INTERVAL)
    except KeyboardInterrupt:
        log("用户中断,退出")
        sys.exit(0)


if __name__ == "__main__":
    _lock = acquire_single_instance_lock()
    if _lock is None:
        log("已有 auto_sync 实例在运行，本次退出（单实例保护）")
        sys.exit(0)
    if "--once" in sys.argv:
        # 单次模式:立即提交并推送
        log("单次同步模式(--once)")
        fc, ld, has = get_pending_changes()
        if has and is_significant(fc, ld):
            commit_and_push()
        elif has:
            log(f"变动未达阈值(已配置: files>={MIN_FILES} lines>={MIN_LINES}): {fc} 文件 / {ld} 行,跳过")
        else:
            log("无变动")
        # 补推已提交但未推送的 commit
        push_unpushed()
    else:
        main_loop()
