"""Dispatch a brief to a visible Codex tab in the current Vibeyard project."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

ROOT = Path.cwd().resolve()
HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
RUNS = HOME / "vibeyard-lead" / hashlib.sha256(os.fsencode(ROOT)).hexdigest()[:20]
MODELS = {"astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def invoke(*args, cwd=ROOT, timeout=30):
    proc = subprocess.run(args, cwd=cwd, text=True, capture_output=True, timeout=timeout)
    require(not proc.returncode, f"Команда {Path(args[0]).name} {args[1]} завершилась с кодом {proc.returncode}.")
    return proc.stdout.strip()


def ctl(*args):
    response = json.loads(invoke(os.environ["VIBEYARD_CTL"], *args))
    require(response.get("ok"), "Vibeyard не подтвердил операцию.")
    return response["result"]


def tabs():
    return ctl("list", "--project", str(ROOT))


def write(path, content):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(content, ensure_ascii=False, indent=2))
    tmp.replace(path)


def key(value):
    require(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", value), "Укажи короткий ключ латиницей.")
    return value


def default_model():
    settings = {}
    for path in (HOME / "config.toml", ROOT / ".codex/config.toml"):
        if not path.is_file():
            continue
        with path.open() as config:
            for line in config:
                if line.lstrip().startswith("["):
                    break
                field = re.match(r"""\s*(model|model_reasoning_effort)\s*=\s*["']([^"']+)["']""", line)
                if field:
                    settings[field[1]] = field[2]
    return settings.get("model"), settings.get("model_reasoning_effort")


def report_version(folder):
    report = folder / "report.md"
    if report.is_file():
        return hashlib.sha256(report.read_bytes()).hexdigest()
    return None


def worker_id(folder, row, active):
    path = folder / "worker-thread.txt"
    if not path.exists():
        return None
    thread = str(uuid.UUID(path.read_text().strip()))
    matches = [t for t in active if t.get("cliSessionId") == thread]
    if len(matches) == 1:
        tab = matches[0]
        if tab["sessionId"] == row.get("sessionId"):
            return thread
        if row["state"] == "pending" and tab["name"].startswith(f"[{folder.name}] "):
            return thread
    return None


def rename_lead(me):
    if me["name"] != "Ведущая":
        ctl("rename", me["sessionId"], "Ведущая")
        require(any(t["sessionId"] == me["sessionId"] and t["name"] == "Ведущая" for t in tabs()),
                "Не удалось подтвердить имя вкладки.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("lead")
    commands.add_parser("status")
    send = commands.add_parser("send")
    send.add_argument("key")
    send.add_argument("message")
    start = commands.add_parser("start")
    start.add_argument("title")
    start.add_argument("--key")
    start.add_argument("--simple", action="store_true")
    start.add_argument("--profile", help="Verified Vibeyard profile matching the chosen model")
    start.add_argument("--shared", action="store_true", help="Use the current folder directly")
    start.add_argument("--brief-file", type=Path, help="Defaults to standard input")
    args = parser.parse_args()
    missing = [k for k in ("VIBEYARD_CTL", "CODEX_THREAD_ID") if not os.getenv(k)]
    require(not missing, "Нет " + ", ".join(missing) + ". Проверь настройки передачи окружения вкладки.")
    require(os.access(os.environ["VIBEYARD_CTL"], os.X_OK), "CLI Vibeyard недоступен для запуска.")
    lead = str(uuid.UUID(os.environ["CODEX_THREAD_ID"]))
    active = tabs()
    own = [t for t in active if t.get("cliSessionId") == lead]
    require(len(own) == 1, "Запусти из корня текущего проекта Vibeyard.")
    me = own[0]
    for receipt in RUNS.glob("*/launch.json"):
        row = json.loads(receipt.read_text())
        folder = receipt.parent
        require(row.get("sessionId") != me["sessionId"] and
                not me["name"].startswith(f"[{folder.name}] "), "Исполнитель не создаёт исполнителей.")
        if args.action == "status":
            version = report_version(folder)
            print(json.dumps(dict(key=folder.name, title=row["title"], path=str(folder),
                                  state=row["state"], worktree=row["worktree"],
                                  connected=bool(worker_id(folder, row, active)),
                                  report=bool(version), updated=bool(version and version != row.get("prior_report")),
                                  last_send=row.get("delivery")), ensure_ascii=False))
    if args.action == "lead":
        rename_lead(me)
        print("Ведущая · CLI подключён")
        return
    if args.action == "status":
        return
    if args.action == "send":
        folder = RUNS / key(args.key)
        row = json.loads((folder / "launch.json").read_text())
        require(row["lead"] == lead, "Задача принадлежит другой ведущей.")
        thread = worker_id(folder, row, active)
        require(thread and args.message.strip(), "Проверь вкладку, UUID исполнителя и текст.")
        fingerprint = hashlib.sha256(args.message.strip().encode()).hexdigest()
        require(fingerprint != row.get("last_update"),
                "Такое уточнение уже отправлялось. Сверь вкладку и отчёт.")
        row.update(last_update=fingerprint, prior_report=report_version(folder), delivery="pending")
        write(folder / "launch.json", row)
        invoke("codex", "queue", "--thread", thread, "--message", args.message)
        row["delivery"] = "queued"
        write(folder / "launch.json", row)
        print("Уточнение поставлено в очередь.")
        return
    brief = (args.brief_file.read_text() if args.brief_file else sys.stdin.read()).strip()
    title = " ".join(args.title.split())
    require(brief and title, "Нужны заголовок и текст задачи.")
    model = MODELS["sol" if args.simple else "astra"]
    profile = args.profile or os.getenv("VIBEYARD_SOL_PROFILE" if args.simple else "VIBEYARD_ASTRA_PROFILE")
    require(profile or default_model() == (model, "medium"),
            f"Нужен проверенный профиль Vibeyard для {model} medium. Укажи --profile.")
    task = key(args.key or hashlib.sha256(brief.encode()).hexdigest()[:10])
    folder = RUNS / task
    require(not folder.exists() and not any(t["name"].startswith(f"[{task}] ") for t in active),
            f"Задача {task} зарегистрирована. Проверь status и используй send.")
    rename_lead(me)
    git_root = (ROOT / ".git").exists()
    if not git_root and not args.shared:
        require(not any((p / ".git").exists() for p in ROOT.parents),
                "Вложенный каталог Git. Выбери корень проекта или укажи --shared.")
    tree = folder / "work" if git_root and not args.shared else ROOT
    require(tree == ROOT or ROOT not in tree.parents, "Каталог worktree оказался внутри проекта.")
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    print(f"{task} · {folder}", flush=True)
    receipt = folder / "launch.json"
    data = dict(lead=lead, title=title, worktree=str(tree), model=model, state="preparing")
    write(receipt, data)
    if tree != ROOT:
        branch = "agent/" + task
        invoke("git", "worktree", "add", "-b", branch, str(tree), "HEAD", timeout=120)
        data["branch"] = branch
    prompt = folder / "brief.md"
    prompt.write_text(
        f"Ты исполнитель задачи [{task}] «{title}». Выполни задачу лично. Запрещены субагенты, новые сессии, Computer Use и управление экраном. "
        f"Запиши свой CODEX_THREAD_ID в {folder}/worker-thread.txt. "
        f"Требуется {model} medium. При несовпадении сообщи о блокировке до работы. "
        f"Рабочая папка {tree}. Работай только здесь, отчёты записывай в {folder}. "
        "Соблюдай инструкции проекта. Не откатывай чужие правки. Согласования, публикация, "
        "общение с заказчиком и интеграция остаются у ведущей. "
        f"Пиши ход работы и вопросы в {folder}/progress.md. "
        f"Сохрани результат, файлы, проверки, ограничения и коммит при наличии в {folder}/report.md. "
        f'Затем один раз выполни codex queue --thread {lead} --message "Отчёт {task} готов".\n\n'
        + brief + "\n")
    data["state"] = "pending"
    write(receipt, data)
    result = ctl("new-session", "--project", str(ROOT), "--provider", "codex",
                 *(["--profile", profile] if profile else []),
                 "--name", f"[{task}] {title}", "--prompt-file", str(prompt))
    data.update(sessionId=result["sessionId"])
    write(receipt, data)
    require(any(t["sessionId"] == data["sessionId"] and t["name"].startswith(f"[{task}] ")
                for t in tabs()), "CLI принял запрос, вкладка пока не подтверждена. Не дублируй запуск.")
    print(f"Вкладка подтверждена: [{task}] {title}")
    data.update(state="launched")
    write(receipt, data)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        sys.exit(f"{error if isinstance(error, ValueError) else type(error).__name__} Проверь status и references/cli.md. Без субагентов и Computer Use.")
