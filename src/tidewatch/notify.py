# -*- coding: utf-8 -*-
"""失败/恢复通知：详细 GitHub Issue（零配置）+ 可选 SMTP 邮件。

设计目标：
  - 数据源失败不再让 workflow 发 GitHub 的“通用失败邮件”（任务保持成功）；
  - 每次失败自动创建/更新一个详细 Issue（标题含失败源、正文含每个源的状态/错误/数据提交说明），
    并在恢复后自动评论+关闭；
  - 如果配置了 SMTP_* / ALERT_TO 仓库 Secrets，则同时发送一封详细邮件。
"""
from __future__ import annotations

import json
import os
import smtplib
import ssl
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path

from .util import now_cn, read_json

MAJOR_SOURCES = ("gz_tide", "t148")


def major_failed(last: dict) -> bool:
    results = last.get("results") or {}
    if last.get("status") == "error":
        return True
    for k in MAJOR_SOURCES:
        if k in results and results[k].get("status") in ("error", "partial"):
            return True
    return False


def compose(cfg: dict, last: dict) -> tuple[str, str]:
    g = cfg.get("general", {})
    results = last.get("results") or {}
    failed = [k for k, v in results.items() if v.get("status") != "ok"]
    title = f"[tidewatch] 抓取失败：{', '.join(failed) or '未知'}（{last.get('date', '')} {last.get('run_at', '')}）"
    repo = g.get("repo_url", "https://github.com/vivihine/yagang-tidewatch")
    page = g.get("dashboard_url", "https://vivihine.github.io/yagang-tidewatch/")
    run_url = os.environ.get("GITHUB_RUN_URL", "")
    lines = [
        f"@vivihine",
        "",
        f"**运行时间**：{last.get('date', '')} {last.get('run_at', '')}（北京时间）",
        f"**总体状态**：{last.get('status', '')}",
        f"**运行日志**：{run_url or '（见 GitHub Actions）'}",
        f"**看板**：{page}",
        f"**仓库**：{repo}",
        "",
        "## 各数据源结果",
        "",
        "| 数据源 | 状态 | 处理行数 | 说明/错误 |",
        "|---|---|---|---|",
    ]
    for k, v in results.items():
        msg = str(v.get("message", "") or "").replace("|", "/").replace("\n", " ")[:300]
        lines.append(f"| {k} | {v.get('status', '')} | {v.get('rows', '')} | {msg or '-'} |")
    lines += [
        "",
        "## 说明",
        "",
        "- 这是 **数据源/抓取问题**，不是 GitHub Actions 本身挂掉；其他数据源（如果有）仍会照常提交。",
        "- 若某个非必需源（zjhy/weather/glofas/typhoon）失败，会显示 `partial`，但不会单独发这封告警。",
        "- 本次失败已记录到 `data/health/failures.jsonl` 和 `data/meta/run_log.csv`。",
        "- 修复后（恢复成功）此 Issue 会自动评论并关闭。",
    ]
    return title, "\n".join(lines)


def send_email(subject: str, body: str) -> bool:
    host = os.environ.get("SMTP_HOST", "").strip()
    port = int(os.environ.get("SMTP_PORT", "465") or 465)
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "").strip()
    sender = os.environ.get("SMTP_FROM", "").strip() or user
    raw_to = os.environ.get("ALERT_TO", "").strip() or os.environ.get("ADMIN_EMAIL", "").strip()
    to = [x.strip() for x in raw_to.split(",") if x.strip()]
    if not host or not to or not sender:
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(body)
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=30, context=ssl.create_default_context())
    else:
        server = smtplib.SMTP(host, port, timeout=30)
        server.starttls(context=ssl.create_default_context())
    try:
        if user:
            server.login(user, password)
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:  # noqa: BLE001
            pass
    return True


def _gh(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        return 0, {"message": "no GH_TOKEN"}
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        "https://api.github.com" + path, data=data, method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tidewatch-notify",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            b = r.read()
            return r.status, (json.loads(b.decode()) if b else {})
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return exc.code, {"message": str(exc)}


def sync_issue(major: bool, title: str, body: str, recovered: bool = False) -> None:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo:
        return
    st, issues = _gh("GET", f"/repos/{repo}/issues?state=open&per_page=100")
    found = None
    if st == 200 and isinstance(issues, list):
        for it in issues:
            if str(it.get("title", "")).startswith("[tidewatch] 抓取失败") and "pull_request" not in it:
                found = it
                break
    if major:
        if found:
            st2, _ = _gh("POST", f"/repos/{repo}/issues/{found['number']}/comments", {"body": body})
            print(f"issue update: HTTP {st2} #{found['number']}")
        else:
            owner = repo.split("/")[0]
            st2, data = _gh("POST", f"/repos/{repo}/issues", {
                "title": title, "body": body, "assignees": [owner],
            })
            if st2 == 422:
                # 某些 token/权限不能分配 assignee；正文已 @owner，仍可通知
                st2, data = _gh("POST", f"/repos/{repo}/issues", {"title": title, "body": body})
            print(f"issue create: HTTP {st2} {data.get('html_url', '')}")
    elif recovered and found:
        _gh("POST", f"/repos/{repo}/issues/{found['number']}/comments",
            {"body": f"✅ 已恢复：最近一次运行状态 ok（{now_cn().strftime('%Y-%m-%d %H:%M:%S')} 北京时间）。"})
        st2, _ = _gh("PATCH", f"/repos/{repo}/issues/{found['number']}", {"state": "closed"})
        print(f"issue recovered/closed: HTTP {st2} #{found['number']}")


def run(cfg: dict, root: Path, log) -> dict:
    last = read_json(root / "data" / "meta" / "last_run.json", {}) or {}
    if not last:
        log("notify: no last_run.json")
        return {"status": "ok", "message": "no last_run"}
    major = major_failed(last)
    title, body = compose(cfg, last)
    email_ok = False
    try:
        email_ok = send_email(title, body)
    except Exception as exc:  # noqa: BLE001
        log(f"notify email failed: {exc}")
    if major:
        try:
            sync_issue(True, title, body)
        except Exception as exc:  # noqa: BLE001
            log(f"notify issue failed: {exc}")
        log(f"NOTIFY failure: {title} | email={'sent' if email_ok else 'skipped'}")
    else:
        # 仅在成功/恢复时尝试关闭未关闭的失败 Issue；不新建 Issue、不发邮件
        try:
            sync_issue(False, title, body, recovered=True)
        except Exception as exc:  # noqa: BLE001
            log(f"notify recovery failed: {exc}")
    return {"status": "ok", "rows": 0, "message": "major failure notified" if major else "no major failure"}
