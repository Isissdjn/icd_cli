from __future__ import annotations

import sys
from enum import Enum
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.panel import Panel

from icd.commands.update import _has_tests
from icd.core.ai_client import AIClient
from icd.core.ast_analyzer import ASTAnalyzer
from icd.core.prompts import EXPLAIN_ARCH_SYSTEM, EXPLAIN_BACKEND_TEMPLATE_SYSTEM, EXPLAIN_MONITORING_SYSTEM
from icd.core.state import StateManager
from icd.generators.pdf_gen import gen_pdf

console = Console()


class Scope(str, Enum):
    architecture = "architecture"
    models       = "models"
    api          = "api"
    devops       = "devops"
    monitoring   = "monitoring"
    all          = "all"


class ExplainFormat(str, Enum):
    default = "default"
    backend = "backend"


def explain(
    scope: Scope = typer.Option(
        Scope.architecture,
        "--scope",
        help="Périmètre de l'explication : architecture | models | api | devops | monitoring | all",
    ),
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        help="Chemin du fichier PDF de sortie (défaut : <nom_projet>_architecture.pdf)",
    ),
    format: ExplainFormat = typer.Option(
        ExplainFormat.default,
        "--format",
        help="Structure du document : default | backend (gabarit technique backend en 12 sections)",
    ),
) -> None:
    """Génère une documentation PDF de l'architecture de votre projet Django."""

    project_path = Path.cwd()

    # ── Chargement du state ICD ───────────────────────────────────────────────
    try:
        state_mgr = StateManager(project_path)
        state = state_mgr.load()
    except FileNotFoundError as e:
        console.print(f"[red]Erreur :[/red] {e}")
        raise typer.Exit(1)

    try:
        AIClient(project_path)
    except ValueError:
        console.print(
            "\n[yellow]![/yellow]  Aucune clé API OpenRouter configurée.\n"
            "     Lancez [cyan]icd config[/cyan] pour la configurer, puis relancez cette commande.\n"
        )
        raise typer.Exit(1)

    project_info = state["project"]
    project_name = project_info["name"]
    app_name     = project_info.get("app_name", project_name.lower())
    framework    = project_info.get("framework", "ninja")
    database     = project_info.get("database", "sqlite")
    auth         = project_info.get("auth", "none")
    components   = state.get("components", {})

    console.print(Panel.fit(
        f"[bold blue]ICD-CLI — icd explain[/bold blue]\n"
        f"[dim]Projet : {project_name}  |  Scope : {scope.value}[/dim]",
        border_style="blue",
    ))

    if scope == Scope.monitoring:
        _explain_monitoring(project_path, project_name, components, output)
        return

    # ── Analyse AST des modèles ───────────────────────────────────────────────
    analyzer  = ASTAnalyzer()
    app_dir   = project_path / app_name
    models_py = app_dir / "models.py"
    models    = []

    if models_py.exists():
        models = analyzer.analyze_models_file(models_py)

    models_text = analyzer.models_to_text(models) if models else "Aucun modèle détecté."

    # ── Analyse des endpoints (lecture fichier) ───────────────────────────────
    endpoints_text = _read_endpoints(app_dir, framework)

    # ── Lecture des dépendances ───────────────────────────────────────────────
    req_path  = project_path / "requirements.txt"
    deps_text = ""
    if req_path.exists():
        deps_text = req_path.read_text(encoding="utf-8").strip()

    # ── Construction du contexte pour l'IA ───────────────────────────────────
    framework_labels = {
        "ninja": "Django Ninja (API + Pydantic)",
        "drf":   "Django REST Framework",
        "pure":  "Django pur (templates HTML)",
    }
    db_labels = {
        "sqlite":  "SQLite",
        "postgres":"PostgreSQL",
        "mysql":   "MySQL",
        "mariadb": "MariaDB",
    }
    auth_labels = {
        "none":    "Aucune",
        "session": "Session Django",
        "token":   "Token DRF",
        "jwt":     "JWT",
        "oauth2":  "OAuth2 (django-allauth)",
    }

    context = (
        f"Projet : {project_name}\n"
        f"Framework : {framework_labels.get(framework, framework)}\n"
        f"Base de données : {db_labels.get(database, database)}\n"
        f"Authentification : {auth_labels.get(auth, auth)}\n"
        f"Docker : {'Oui' if components.get('docker', {}).get('enabled') else 'Non'}\n"
        f"CI/CD : {components.get('ci_cd', {}).get('provider', 'Aucun')}\n"
        f"Monitoring : {'Oui' if components.get('monitoring', {}).get('enabled') else 'Non'}\n"
        f"\n--- MODÈLES DJANGO ---\n{models_text}\n"
        f"\n--- ENDPOINTS ---\n{endpoints_text}\n"
        f"\n--- DÉPENDANCES ---\n{deps_text}\n"
    )

    if format == ExplainFormat.backend:
        context += (
            f"\n--- VARIABLES D'ENVIRONNEMENT (.env, noms uniquement) ---\n{_env_var_names(project_path)}\n"
            f"\n--- TESTS ---\n{'Tests détectés (tests.py ou tests/)' if _has_tests(app_dir) else 'Aucun test détecté'}\n"
            f"\n--- DÉMARRAGE (commandes réelles générées pour ce projet) ---\n{_getting_started_commands()}\n"
        )

    system_prompt = EXPLAIN_BACKEND_TEMPLATE_SYSTEM if format == ExplainFormat.backend else EXPLAIN_ARCH_SYSTEM

    # ── Appel IA ─────────────────────────────────────────────────────────────
    try:
        ai = AIClient(project_path)
    except ValueError as e:
        console.print(f"[red]Erreur :[/red] {e}")
        raise typer.Exit(1)

    with console.status("[cyan]L'IA analyse et génère l'explication…[/cyan]"):
        try:
            explanation = ai.generate_text(context, system_prompt)
        except Exception as e:
            console.print(f"[red]Erreur IA :[/red] {e}")
            raise typer.Exit(1)

    # ── Génération PDF ────────────────────────────────────────────────────────
    if format == ExplainFormat.backend:
        pdf_title = f"Documentation Backend — {project_name}"
        out_path  = output or project_path / f"{project_name}_documentation.pdf"
    else:
        pdf_title = f"Architecture — {project_name}"
        out_path  = output or project_path / f"{project_name}_architecture.pdf"

    try:
        gen_pdf(explanation, out_path, title=pdf_title, project_name=project_name)
    except PermissionError:
        console.print(
            f"[red]Erreur PDF :[/red] Impossible d'écrire [bold]{out_path.name}[/bold]\n"
            "[dim]Le fichier est probablement ouvert dans un lecteur PDF. Fermez-le et relancez.[/dim]"
        )
        raise typer.Exit(1)
    except Exception as e:
        console.print(f"[red]Erreur PDF :[/red] {e}")
        raise typer.Exit(1)

    console.print(Panel(
        f"[bold green]✓ Documentation générée avec succès ![/bold green]\n\n"
        f"  Fichier : [bold]{out_path}[/bold]\n"
        f"  Scope   : {scope.value}\n"
        f"  Format  : {format.value}\n"
        f"  Modèles : {len(models)} analysé(s)",
        border_style="green",
        title="[bold]ICD Explain[/bold]",
    ))


# ── Helpers ───────────────────────────────────────────────────────────────────

def _env_var_names(project_path: Path) -> str:
    env_path = project_path / ".env"
    if not env_path.exists():
        return "Aucun fichier .env détecté."
    names = []
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        names.append(line.split("=", 1)[0].strip())
    return ", ".join(names) if names else "Aucune variable détectée."


def _getting_started_commands() -> str:
    activate = r"venv\Scripts\activate" if sys.platform == "win32" else "source venv/bin/activate"
    return (
        "python -m venv venv\n"
        f"{activate}\n"
        "pip install -r requirements.txt\n"
        "# compléter .env (voir section Configuration)\n"
        "python manage.py migrate\n"
        "python manage.py runserver\n"
    )

def _explain_monitoring(
    project_path: Path,
    project_name: str,
    components: dict,
    output: Optional[Path],
) -> None:
    monitoring_enabled = components.get("monitoring", {}).get("enabled", False)

    prometheus_text = "Non detecte."
    grafana_text = "Non detecte."
    compose_text = "Non detecte."

    if monitoring_enabled:
        prom_path = project_path / "monitoring" / "prometheus.yml"
        if prom_path.exists():
            prometheus_text = prom_path.read_text(encoding="utf-8").strip()

        provisioning_dir = project_path / "monitoring" / "grafana" / "provisioning"
        if provisioning_dir.exists():
            parts = [
                f"--- {f.relative_to(project_path)} ---\n{f.read_text(encoding='utf-8').strip()}"
                for f in sorted(provisioning_dir.rglob("*")) if f.is_file()
            ]
            grafana_text = "\n\n".join(parts) if parts else "Non detecte."

        compose_path = project_path / "docker-compose.yml"
        if compose_path.exists():
            content = compose_path.read_text(encoding="utf-8")
            lines = [
                l for l in content.splitlines()
                if "prometheus" in l.lower() or "grafana" in l.lower()
            ]
            compose_text = "\n".join(lines) if lines else "Non detecte."

    context = (
        f"Projet : {project_name}\n"
        f"Monitoring actif : {'Oui' if monitoring_enabled else 'Non'}\n"
        f"\n--- PROMETHEUS (monitoring/prometheus.yml) ---\n{prometheus_text}\n"
        f"\n--- GRAFANA (monitoring/grafana/provisioning) ---\n{grafana_text}\n"
        f"\n--- DOCKER-COMPOSE (services monitoring) ---\n{compose_text}\n"
    )

    try:
        ai = AIClient(project_path)
    except ValueError as e:
        console.print(f"[red]Erreur :[/red] {e}")
        raise typer.Exit(1)

    with console.status("[cyan]L'IA analyse le monitoring…[/cyan]"):
        try:
            explanation = ai.generate_text(context, EXPLAIN_MONITORING_SYSTEM)
        except Exception as e:
            console.print(f"[red]Erreur IA :[/red] {e}")
            raise typer.Exit(1)

    pdf_title = f"Monitoring — {project_name}"
    out_path  = output or project_path / f"{project_name}_monitoring.pdf"

    try:
        gen_pdf(explanation, out_path, title=pdf_title, project_name=project_name)
    except PermissionError:
        console.print(
            f"[red]Erreur PDF :[/red] Impossible d'écrire [bold]{out_path.name}[/bold]\n"
            "[dim]Le fichier est probablement ouvert dans un lecteur PDF. Fermez-le et relancez.[/dim]"
        )
        raise typer.Exit(1)
    except Exception as e:
        console.print(f"[red]Erreur PDF :[/red] {e}")
        raise typer.Exit(1)

    console.print(Panel(
        f"[bold green]✓ Documentation générée avec succès ![/bold green]\n\n"
        f"  Fichier    : [bold]{out_path}[/bold]\n"
        f"  Scope      : monitoring\n"
        f"  Monitoring : {'actif' if monitoring_enabled else 'non actif'}",
        border_style="green",
        title="[bold]ICD Explain[/bold]",
    ))


def _read_endpoints(app_dir: Path, framework: str) -> str:
    if framework == "ninja":
        api_file = app_dir / "api.py"
    else:
        api_file = app_dir / "urls.py"

    if not api_file.exists():
        return "Aucun endpoint détecté."

    content = api_file.read_text(encoding="utf-8")
    lines   = [l.strip() for l in content.splitlines() if "@router." in l or "path(" in l]
    return "\n".join(lines) if lines else "Endpoints présents mais non parsés."
