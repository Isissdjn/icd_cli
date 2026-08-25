from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from icd.commands.update import _detect_field_renames, _detect_model_renames, _migration_leaves
from icd.core.ast_analyzer import ASTAnalyzer, DjangoModel
from icd.core.state import StateManager

console = Console()

_STYLE = {"OK": ("green", "OK"), "!": ("yellow", "!!"), "X": ("red", "XX")}


# ── Checks — chacun retourne (status, label, detail) ───────────────────────────
# status: "OK" | "!" (avertissement) | "X" (erreur)

def _check_secret_key(project_path: Path) -> tuple[str, str, str]:
    env_path = project_path / ".env"
    if not env_path.exists():
        return ("!", "SECRET_KEY", ".env introuvable — impossible de vérifier.")
    content = env_path.read_text(encoding="utf-8")
    if "SECRET_KEY=change-me-before-going-to-production" in content:
        return ("!", "SECRET_KEY", "toujours à sa valeur par défaut dans .env — à changer avant la production.")
    return ("OK", "SECRET_KEY", "personnalisée dans .env.")


def _check_debug_prod(project_path: Path) -> tuple[str, str, str]:
    prod_path = project_path / "config" / "settings" / "prod.py"
    if not prod_path.exists():
        return ("!", "DEBUG (prod)", "config/settings/prod.py introuvable.")
    content = prod_path.read_text(encoding="utf-8")
    if re.search(r"^DEBUG\s*=\s*True", content, re.MULTILINE):
        return ("X", "DEBUG (prod)", "DEBUG = True dans config/settings/prod.py — ne jamais déployer ainsi.")
    return ("OK", "DEBUG (prod)", "DEBUG = False dans config/settings/prod.py.")


def _check_related_names(models: list[DjangoModel]) -> tuple[str, str, str]:
    missing = [f"{m.name}.{r.name}" for m in models for r in m.relations if not r.kwargs.get("related_name")]
    if missing:
        return ("!", "related_name", f"{len(missing)} relation(s) sans related_name : {', '.join(missing)}")
    if not any(m.relations for m in models):
        return ("OK", "related_name", "aucune relation à vérifier.")
    return ("OK", "related_name", "toutes les relations ont un related_name.")


def _check_permission_classes(app_dir: Path, framework: str, auth: str) -> tuple[str, str, str]:
    if framework != "drf":
        return ("OK", "permission_classes", "non applicable (framework != drf).")
    if auth == "none":
        return ("OK", "permission_classes", "non applicable (authentification désactivée sur ce projet).")
    views_path = app_dir / "views.py"
    if not views_path.exists():
        return ("OK", "permission_classes", "aucune vue à vérifier.")
    try:
        tree = ast.parse(views_path.read_text(encoding="utf-8"))
    except SyntaxError:
        return ("!", "permission_classes", "views.py illisible (erreur de syntaxe).")

    unprotected = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        has_perm = any(
            isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "permission_classes" for t in n.targets)
            for n in node.body
        )
        if not has_perm:
            unprotected.append(node.name)

    if unprotected:
        return ("!", "permission_classes", f"{len(unprotected)} vue(s) sans permission_classes explicite : {', '.join(unprotected)}")
    return ("OK", "permission_classes", "toutes les vues définissent permission_classes.")


def _check_pagination(project_path: Path, framework: str) -> tuple[str, str, str]:
    if framework != "drf":
        return ("OK", "Pagination", "non applicable (framework != drf).")
    base_path = project_path / "config" / "settings" / "base.py"
    if not base_path.exists():
        return ("!", "Pagination", "config/settings/base.py introuvable.")
    content = base_path.read_text(encoding="utf-8")
    if "DEFAULT_PAGINATION_CLASS" in content:
        return ("OK", "Pagination", "DEFAULT_PAGINATION_CLASS configuré globalement.")
    return (
        "!", "Pagination",
        "aucune pagination par défaut (DEFAULT_PAGINATION_CLASS absent de REST_FRAMEWORK) — "
        "les endpoints de liste renverront l'intégralité du queryset.",
    )


_DAEMON_UNREACHABLE_MARKERS = (
    "cannot connect to the docker daemon",
    "docker daemon is not running",
    "error during connect",
    "pipe/dockerdesktoplinuxengine",
    "the system cannot find the file specified",
)


def _check_docker_compose(project_path: Path, docker_enabled: bool) -> tuple[str, str, str]:
    if not docker_enabled:
        return ("OK", "docker-compose.yml", "non applicable (Docker non actif sur ce projet).")

    compose_path = project_path / "docker-compose.yml"
    if not compose_path.exists():
        return ("X", "docker-compose.yml", "Docker actif dans state.json mais docker-compose.yml est introuvable.")

    if not shutil.which("docker"):
        return ("!", "docker-compose.yml", "commande 'docker' introuvable sur le PATH — impossible de valider.")

    try:
        result = subprocess.run(
            ["docker", "compose", "config"],
            cwd=str(project_path), capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return ("!", "docker-compose.yml", "validation interrompue (timeout) — le démon Docker répond-il ?")
    except OSError as e:
        return ("!", "docker-compose.yml", f"impossible d'exécuter 'docker' ({e}).")

    if result.returncode == 0:
        return ("OK", "docker-compose.yml", "valide (docker compose config).")

    stderr = result.stderr.strip()
    if any(marker in stderr.lower() for marker in _DAEMON_UNREACHABLE_MARKERS):
        return ("!", "docker-compose.yml", "démon Docker inaccessible — démarrez Docker Desktop pour valider docker-compose.yml.")

    detail = stderr.splitlines()[-1] if stderr else "erreur inconnue"
    return ("X", "docker-compose.yml", f"invalide : {detail}")


def _check_migrations(project_path: Path, app_name: str, state_mgr: StateManager, state: dict) -> tuple[str, str, str]:
    analyzer = ASTAnalyzer()
    app_dir = project_path / app_name
    current_models = analyzer.analyze_models_file(app_dir / "models.py")
    current_map = {
        m.name: {"fields": [f.name for f in m.fields], "relations": [r.name for r in m.relations]}
        for m in current_models
    }

    known_map = state_mgr.get_tracking(state).get("models")
    if known_map is None:
        return ("!", "Migrations", "aucune baseline de suivi — lancez 'icd update --project' une première fois.")

    new_models = [n for n in current_map if n not in known_map]
    removed_models = [n for n in known_map if n not in current_map]
    model_renames, new_models, removed_models = _detect_model_renames(known_map, current_map, new_models, removed_models)

    field_changes = []
    for n in current_map:
        if n in known_map:
            added = sorted(set(current_map[n]["fields"]) - set(known_map[n]["fields"]))
            removed = sorted(set(known_map[n]["fields"]) - set(current_map[n]["fields"]))
            if added or removed:
                field_changes.append((n, added, removed))
    field_renames, field_changes = _detect_field_renames(field_changes)

    migrations_dir = analyzer.find_migrations_dir(app_dir) or analyzer.find_migrations_dir(project_path)
    if migrations_dir and len(_migration_leaves(migrations_dir, app_name)) > 1:
        return ("X", "Migrations", "conflit de migrations détecté (plusieurs feuilles dans le graphe de dépendances).")

    if new_models or removed_models or field_changes or model_renames or field_renames:
        parts = []
        if new_models:
            parts.append(f"nouveaux modèles : {', '.join(new_models)}")
        if removed_models:
            parts.append(f"modèles supprimés : {', '.join(removed_models)}")
        if model_renames:
            parts.append("renommages : " + ", ".join(f"{o}->{n}" for o, n in model_renames))
        if field_changes:
            parts.append("champs modifiés sur : " + ", ".join(n for n, _, _ in field_changes))
        if field_renames:
            parts.append("champs renommés : " + ", ".join(f"{m}.{o}->{n}" for m, o, n in field_renames))
        return ("!", "Migrations", "modèles non synchronisés — " + " ; ".join(parts) + ". Lancez 'icd update --project'.")

    return ("OK", "Migrations", "modèles synchronisés avec la dernière baseline connue.")


# ── Croisement avec les metriques de production (Prometheus) ───────────────────
# ICD configure deja Prometheus/Grafana a la creation (icd create --monitoring, ou
# icd update --monitoring apres coup). Cette section interroge l'API Prometheus
# pour relier une metrique reelle (latence p95 par vue) a un constat statique
# (pagination absente) sur la meme vue, plutot que de se limiter a du lint pur.

_LATENCY_QUERY = (
    "histogram_quantile(0.95, sum(rate("
    "django_http_requests_latency_seconds_by_view_method_bucket[5m]"
    ")) by (le, view))"
)
_LATENCY_THRESHOLD_SECONDS = 0.5


def _prometheus_query(base_url: str, promql: str, timeout: float = 5.0) -> Optional[list]:
    """Interroge /api/v1/query. Retourne la liste 'result' de Prometheus, ou None
    si le serveur est injoignable (aucune exception ne remonte a l'appelant)."""
    url = f"{base_url.rstrip('/')}/api/v1/query?" + urllib.parse.urlencode({"query": promql})
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    if payload.get("status") != "success":
        return None
    return payload.get("data", {}).get("result", [])


def _check_production_latency(prometheus_url: str, pagination_missing: bool) -> tuple[str, str, str]:
    results = _prometheus_query(prometheus_url, _LATENCY_QUERY)
    if results is None:
        return (
            "!", "Latence production",
            f"Prometheus injoignable sur {prometheus_url} — vérifiez que 'docker compose up' tourne.",
        )
    if not results:
        return ("OK", "Latence production", "aucune donnée de latence disponible pour l'instant (pas encore de trafic).")

    hot_views = []
    for r in results:
        view = r.get("metric", {}).get("view", "?")
        raw_value = r.get("value", [None, None])[1]
        try:
            latency = float(raw_value)
        except (TypeError, ValueError):
            continue
        if latency > _LATENCY_THRESHOLD_SECONDS:
            hot_views.append((view, latency))

    if not hot_views:
        return ("OK", "Latence production", f"aucune vue au-dessus de {int(_LATENCY_THRESHOLD_SECONDS * 1000)} ms de latence p95.")

    hot_views.sort(key=lambda t: -t[1])
    parts = [f"{v} ({int(ms * 1000)} ms)" for v, ms in hot_views[:5]]
    detail = "latence p95 élevée : " + ", ".join(parts)
    if pagination_missing:
        detail += " — à rapprocher de l'absence de pagination détectée statiquement."
    return ("!", "Latence production", detail)


# ── Commande principale ────────────────────────────────────────────────────────

def doctor(
    production: bool = typer.Option(
        False, "--production",
        help="Croise l'analyse statique avec les métriques Prometheus de production",
    ),
    prometheus_url: str = typer.Option(
        "http://localhost:9090", "--prometheus-url", help="URL de l'API Prometheus",
    ),
) -> None:
    """Analyse statique du projet Django courant et signale les points d'attention."""
    project_path = Path.cwd()

    try:
        state_mgr = StateManager(project_path)
        state = state_mgr.load()
    except FileNotFoundError as e:
        console.print(f"\n[red]{e}[/red]")
        raise typer.Exit(1)

    project_info = state["project"]
    app_name = project_info["app_name"]
    framework = project_info["framework"]
    auth = project_info["auth"]
    app_dir = project_path / app_name

    models = ASTAnalyzer().analyze_models_file(app_dir / "models.py")

    console.print()
    console.print(f"  [bold]icd-cli[/bold]  /  doctor  /  [bold]{project_info['name']}[/bold]")
    console.print()

    docker_enabled = state["components"]["docker"]["enabled"]

    results = [
        _check_secret_key(project_path),
        _check_debug_prod(project_path),
        _check_related_names(models),
        _check_permission_classes(app_dir, framework, auth),
        _check_pagination(project_path, framework),
        _check_docker_compose(project_path, docker_enabled),
        _check_migrations(project_path, app_name, state_mgr, state),
    ]

    if production:
        if not state["components"]["monitoring"]["enabled"]:
            results.append(("!", "Latence production", "monitoring non actif sur ce projet — lancez 'icd update --monitoring' d'abord."))
        else:
            pagination_missing = any(label == "Pagination" and status == "!" for status, label, _ in results)
            results.append(_check_production_latency(prometheus_url, pagination_missing))

    for status, label, detail in results:
        color, txt = _STYLE[status]
        console.print(f"  [{color}][{txt}][/{color}]  [bold]{label}[/bold]")
        if detail:
            console.print(f"         [dim]{detail}[/dim]")

    n_ok   = sum(1 for s, _, _ in results if s == "OK")
    n_warn = sum(1 for s, _, _ in results if s == "!")
    n_fail = sum(1 for s, _, _ in results if s == "X")

    console.print()
    console.print(f"  {n_ok} OK  ·  {n_warn} avertissement(s)  ·  {n_fail} erreur(s)")
    console.print()

    if n_fail or n_warn:
        raise typer.Exit(1)
