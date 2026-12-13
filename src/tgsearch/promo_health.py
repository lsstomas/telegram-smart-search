"""Optional health alerts for a self-hosted PromoBot, sent to ntfy.

`tgsearch promo-health check` is meant for a timer (every 5 minutes, see
deploy/systemd/optional/). It looks at the PromoBot services and at the status file
watch-live writes next to the post archive, and sends a push only when something changes:
a problem when it starts (repeated every REPEAT_HOURS while it lasts) and a short note when
it is back to normal. `tgsearch promo-health summary` sends one daily overview.

Nothing here reads posts or alerts: only service states and the archive's counters.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen

from . import promo_archive

UNITS = ("promobot-watch", "promobot-menu")
REPEAT_HOURS = 6
STALE_STATUS_MINUTES = 20  # watch-live rewrites the status every 5 minutes
QUIET_POSTS_HOURS = 6  # dozens of deal channels are never silent this long
PRUNE_LATE_HOURS = 26  # the cleanup runs once a day
DEFAULT_MAX_GB = 6.0
BRT = timezone(timedelta(hours=-3))


@dataclass(frozen=True)
class Problem:
    key: str
    title: str
    message: str
    priority: str = "high"


Notify = Callable[[str, str, str, str], None]


def health_state_path(state: Path) -> Path:
    return state.with_name("health-state.json")


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def services_down(units: Sequence[str] = UNITS) -> list[str]:
    """User services that are not active; empty when systemd is not available."""
    if not shutil.which("systemctl"):
        return []
    down = []
    for unit in units:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", unit], check=False, timeout=15
        )
        if result.returncode != 0:
            down.append(unit)
    return down


def _max_bytes() -> int:
    try:
        gb = float(os.getenv("TGSEARCH_HEALTH_MAX_GB", "") or DEFAULT_MAX_GB)
    except ValueError:
        gb = DEFAULT_MAX_GB
    return int(gb * 1024**3)


def size_text(n: int) -> str:
    if n >= 1024**3:
        return f"{n / 1024**3:.1f} GB".replace(".", ",")
    return f"{n // 1024**2} MB"


def thousands(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def archive_text(status: dict) -> str:
    if not status:
        return "ainda não criado"
    start = status.get("complete_since")
    if start and status.get("chats_done") == status.get("chats"):
        when = datetime.fromisoformat(start).astimezone(BRT)
        coverage = f"completo desde {when:%d/%m}"
    else:
        coverage = (
            f"baixando o histórico ({status.get('chats_done', 0)} de "
            f"{status.get('chats', 0)} canais prontos)"
        )
    return (
        f"{thousands(int(status.get('posts', 0)))} posts, "
        f"{size_text(int(status.get('bytes', 0)))}, {coverage}"
    )


def find_problems(status: dict, down: Sequence[str], now: float) -> list[Problem]:
    """What is wrong right now. `down` lists the stopped services."""
    problems = []
    if down:
        problems.append(
            Problem(
                "services",
                "PromoBot fora do ar",
                f"Serviços parados: {', '.join(down)}. Os alertas de promoção não chegam "
                "até ele voltar.",
            )
        )
        return problems  # the archive cannot be judged while the watcher is down
    if not status:
        return problems
    stale = (now - int(status.get("updated_ts", 0))) / 60
    if stale >= STALE_STATUS_MINUTES:
        problems.append(
            Problem(
                "archive_stale",
                "Arquivo do PromoBot parado",
                f"O monitor não atualiza o arquivo de posts há {int(stale)} min. O histórico "
                "pode ficar desatualizado.",
            )
        )
    newest = int(status.get("newest_ts", 0))
    if status.get("posts") and newest and (now - newest) / 3600 >= QUIET_POSTS_HOURS:
        problems.append(
            Problem(
                "no_posts",
                "PromoBot sem posts novos",
                f"Nenhum post novo dos canais há {int((now - newest) // 3600)} h. A sessão do "
                "Telegram pode ter caído.",
            )
        )
    if int(status.get("bytes", 0)) >= _max_bytes():
        problems.append(
            Problem(
                "archive_size",
                "Arquivo do PromoBot grande",
                f"O arquivo de posts está com {size_text(int(status['bytes']))}. Confira se a "
                "limpeza diária está rodando.",
                "default",
            )
        )
    last_prune = status.get("last_prune")
    if last_prune:
        late = (now - datetime.fromisoformat(last_prune).timestamp()) / 3600
        if late >= PRUNE_LATE_HOURS:
            problems.append(
                Problem(
                    "prune_late",
                    "Limpeza do PromoBot atrasada",
                    f"A última limpeza dos posts antigos foi há {int(late)} h (deveria ser "
                    "diária).",
                    "default",
                )
            )
    return problems


def check(state: Path, notify: Notify, *, now: float | None = None, down=None) -> list[str]:
    """Send what changed since the last check. Returns the titles sent."""
    now = time.time() if now is None else now
    memory_path = health_state_path(state)
    memory = _load(memory_path)
    status = _load(promo_archive.status_path(state))
    down = services_down() if down is None else down

    # A restart takes seconds: services must be down in two checks in a row.
    if down and not memory.get("services_pending"):
        memory["services_pending"] = True
        down_now: list[str] = []
    else:
        memory["services_pending"] = bool(down)
        down_now = list(down)

    open_alerts: dict = memory.setdefault("open", {})
    sent = []
    current = {p.key: p for p in find_problems(status, down_now, now)}
    for key, problem in current.items():
        last = open_alerts.get(key, {}).get("sent")
        if last is None or now - last >= REPEAT_HOURS * 3600:
            message = problem.message if last is None else f"(ainda) {problem.message}"
            notify(problem.title, message, problem.priority, "warning")
            open_alerts[key] = {"sent": now, "title": problem.title}
            sent.append(problem.title)
    for key in [k for k in open_alerts if k not in current]:
        title = f"Normalizou: {open_alerts.pop(key).get('title', 'PromoBot')}"
        notify(title, "Voltou ao normal.", "low", "white_check_mark")
        sent.append(title)

    chats = int(status.get("chats", 0))
    if chats and status.get("chats_done") == chats and not memory.get("archive_ready"):
        notify(
            "Arquivo do PromoBot pronto",
            f"Os {promo_archive.ARCHIVE_DAYS} dias dos {chats} canais foram baixados: "
            f"{archive_text(status)}. O histórico agora sai do arquivo local.",
            "low",
            "white_check_mark",
        )
        memory["archive_ready"] = True
        sent.append("Arquivo do PromoBot pronto")

    if memory_path.parent.is_dir():
        _save(memory_path, memory)
    return sent


def summary_text(state: Path, *, down=None) -> str:
    down = services_down() if down is None else down
    service = "no ar" if not down else f"FORA DO AR ({', '.join(down)})"
    status = _load(promo_archive.status_path(state))
    return f"PromoBot: {service}\nArquivo de posts: {archive_text(status)}"


def ntfy_sender() -> Notify | None:
    """Sends to NTFY_URL, topic TGSEARCH_HEALTH_NTFY_TOPIC (or the alerts' topic)."""
    base_url = os.getenv("NTFY_URL", "").strip().rstrip("/")
    topic = (
        os.getenv("TGSEARCH_HEALTH_NTFY_TOPIC")
        or os.getenv("TGSEARCH_NTFY_TOPIC")
        or os.getenv("NTFY_TOPIC")
        or ""
    ).strip()
    if not base_url.startswith(("https://", "http://")) or not topic:
        return None
    levels = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}

    def send(title: str, message: str, priority: str, tags: str) -> None:
        payload = {
            "topic": topic,
            "title": title,
            "message": message,
            "priority": levels.get(priority, 3),
            "tags": [t for t in tags.split(",") if t],
        }
        request = Request(
            base_url,
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=10) as response:
                response.read(256)
        except Exception as exc:
            print(f"promo-health ntfy warning: {type(exc).__name__}", file=sys.stderr)

    return send


def print_sender(title: str, message: str, priority: str, tags: str) -> None:
    print(f"[{priority}] {title}: {message}")
