from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import questionary
import typer
from rich.console import Console
from rich.table import Table

from icd.core.ai_client import AIClient
from icd.core.ast_analyzer import ASTAnalyzer
from icd.core.prompts import DOMAIN_ANALYSIS_SYSTEM, MODELS_SYSTEM, SCHEMA_REVIEWER_SYSTEM
from icd.core.state import StateManager
from icd.generators import cicd_gen, django_gen, docker_gen, monitoring_gen

console = Console()

# ── Choix disponibles (label affiché → slug interne) ────────────────────────

_AUTH_CHOICES = [
    questionary.Choice("Aucune authentification",                       value="none"),
    questionary.Choice("Session Django  (built-in, formulaires HTML)",  value="session"),
    questionary.Choice("Token DRF  (header Authorization: Token)",      value="token"),
    questionary.Choice("JWT  (djangorestframework-simplejwt / PyJWT)",  value="jwt"),
    questionary.Choice("OAuth2  (django-allauth, connexion sociale)",   value="oauth2"),
]

_DB_CHOICES = [
    questionary.Choice("SQLite      — aucune config, idéal en dev",   value="sqlite"),
    questionary.Choice("PostgreSQL  — recommandé en production",       value="postgres"),
    questionary.Choice("MySQL",                                         value="mysql"),
    questionary.Choice("MariaDB",                                       value="mariadb"),
]

_FRAMEWORK_CHOICES = [
    questionary.Choice("Django Ninja  — API moderne + validation Pydantic", value="ninja"),
    questionary.Choice("Django REST Framework  — API classique, très répandu", value="drf"),
    questionary.Choice("Django pur  — vues + templates HTML, sans API",     value="pure"),
]

_CICD_CHOICES = [
    questionary.Choice("GitHub Actions", value="github"),
    questionary.Choice("GitLab CI",      value="gitlab"),
    questionary.Choice("Aucun CI/CD",    value="none"),
]

_STYLE = questionary.Style([
    ("qmark",        "fg:#5f87ff bold"),
    ("question",     "bold"),
    ("answer",       "fg:#5f87ff"),
    ("pointer",      "fg:#5f87ff bold"),
    ("highlighted",  "bold"),
    ("selected",     "fg:#5f87ff"),
    ("separator",    ""),
    ("instruction",  "fg:#6c6c6c italic"),
])


# ── Helpers UI ────────────────────────────────────────────────────────────────

def _step(msg: str) -> None:
    console.print(f"  [dim]✓[/dim]  {msg}")


def _select(message: str, choices: list) -> str:
    result = questionary.select(message, choices=choices, style=_STYLE).ask()
    if result is None:
        raise typer.Exit(0)
    return result


def _confirm(message: str, default: bool = True) -> bool:
    result = questionary.confirm(message, default=default, style=_STYLE).ask()
    if result is None:
        raise typer.Exit(0)
    return result


def _ask(message: str, default: str = "") -> str:
    result = questionary.text(message, default=default, style=_STYLE).ask()
    if result is None:
        raise typer.Exit(0)
    return result.strip()


# ── Révision des modèles ──────────────────────────────────────────────────────

def _display_model(model: dict, idx: int, total: int) -> None:
    table = Table(
        title=f"[bold]{model['name']}[/bold]  ({idx}/{total})",
        show_lines=True,
        header_style="bold",
        title_justify="left",
    )
    table.add_column("Champ",   min_width=18)
    table.add_column("Type",    min_width=22)
    table.add_column("Options", style="dim")

    for f in model.get("fields", []):
        opts = ", ".join(f"{k}={v}" for k, v in f.get("kwargs", {}).items())
        table.add_row(f["name"], f["type"], opts)

    for r in model.get("relations", []):
        detail = f"→ {r['to']}" + (f"  on_delete={r.get('on_delete', 'CASCADE')}" if r.get("on_delete") else "")
        table.add_row(r["name"], r["type"], detail)

    console.print(table)


def _edit_model(model: dict) -> dict:
    model = dict(model)
    new_name = _ask(f"  Nouveau nom du modèle", default=model["name"])
    model["name"] = new_name

    kept = []
    for f in model.get("fields", []):
        if _confirm(f"    Garder le champ '{f['name']}' ({f['type']}) ?", default=True):
            kept.append(f)

    while _confirm("    Ajouter un champ ?", default=False):
        fname = _ask("      Nom du champ")
        ftype = _ask("      Type Django (CharField, IntegerField, BooleanField…)")
        kwargs: dict = {}
        if ftype == "CharField":
            ml = _ask("      max_length", default="255")
            kwargs["max_length"] = int(ml)
        kept.append({"name": fname, "type": ftype, "kwargs": kwargs})

    model["fields"] = kept
    return model


def _review_models(raw_models: list[dict]) -> list[dict]:
    accepted: list[dict] = []

    for i, model in enumerate(raw_models, 1):
        _display_model(model, i, len(raw_models))
        action = _select(
            f"  Que faire avec '{model['name']}' ?",
            choices=[
                questionary.Choice("Accepter",  value="a"),
                questionary.Choice("Modifier",  value="m"),
                questionary.Choice("Rejeter",   value="r"),
            ],
        )
        if action == "a":
            accepted.append(model)
            console.print(f"  [dim]+ {model['name']} accepté[/dim]")
        elif action == "m":
            modified = _edit_model(model)
            accepted.append(modified)
            console.print(f"  [dim]+ {modified['name']} modifié[/dim]")
        else:
            console.print(f"  [dim]- {model['name']} ignoré[/dim]")

    return accepted


# ── Utilitaires système ───────────────────────────────────────────────────────

def _venv_bin(project_dir: Path, name: str) -> str:
    if sys.platform == "win32":
        return str(project_dir / "venv" / "Scripts" / f"{name}.exe")
    return str(project_dir / "venv" / "bin" / name)


def _run(cmd: list[str], cwd: Path, label: str) -> None:
    with console.status(label):
        result = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True)
    if result.returncode != 0:
        console.print(f"[red]Erreur :[/red] {result.stderr.strip()}")
        raise typer.Exit(1)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# ── Construction du projet (étapes 4 à 16) ─────────────────────────────────────
# Isolé dans sa propre fonction pour que `create()` puisse nettoyer le dossier
# projet si une étape échoue en cours de route (cf. try/except dans create()).

def _build_project(
    project_dir: Path,
    name: str,
    app_name: str,
    framework: str,
    auth: str,
    database: str,
    models_data: list[dict],
    endpoints: list[dict],
    use_docker: bool,
    use_monitoring: bool,
    use_git: bool,
    cicd: str,
) -> None:
    # ── 4. Virtualenv + Django ───────────────────────────────────────────────
    _run([sys.executable, "-m", "venv", "venv"], project_dir, "  Virtualenv en cours...")
    _step("Virtualenv")

    pip = _venv_bin(project_dir, "pip")
    python = _venv_bin(project_dir, "python")
    _run([python, "-m", "pip", "install", "--quiet", "--upgrade", "pip"], project_dir,
         "  Mise à jour pip...")
    _run([pip, "install", "--quiet", "django"], project_dir, "  Installation Django...")
    _step("Django")

    # ── 5. django-admin startproject + startapp ──────────────────────────────
    _run([python, "-m", "django", "startproject", "config", "."], project_dir,
         "  Initialisation projet Django...")
    _run([python, "manage.py", "startapp", app_name], project_dir,
         f"  Création app {app_name}...")
    _step(f"Projet Django + app {app_name}/")

    # ── 6. Settings split base / dev / prod ──────────────────────────────────
    settings_file = project_dir / "config" / "settings.py"
    settings_file.unlink(missing_ok=True)

    settings_dir = project_dir / "config" / "settings"
    settings_dir.mkdir(exist_ok=True)
    _write(settings_dir / "__init__.py", "")
    _write(settings_dir / "base.py",
           django_gen.gen_settings_base(
               name, app_name, framework=framework, auth=auth, monitoring=use_monitoring,
               database=database,
           ))
    _write(settings_dir / "dev.py",
           django_gen.gen_settings_dev(name, database=database))
    _write(settings_dir / "prod.py",
           django_gen.gen_settings_prod(name, database=database))
    _step("Settings  base / dev / prod")

    # ── 7. URLs projet, manage.py, wsgi.py ───────────────────────────────────
    _write(project_dir / "config" / "urls.py",
           django_gen.gen_urls(
               name, app_name, framework=framework, auth=auth, monitoring=use_monitoring,
               has_models=bool(models_data),
           ))
    _write(project_dir / "manage.py",          django_gen.gen_manage())
    _write(project_dir / "config" / "wsgi.py", django_gen.gen_wsgi())
    _step("URLs, manage.py, wsgi.py")

    # ── 8. Fichiers de l'application ─────────────────────────────────────────
    app_dir = project_dir / app_name

    if models_data:
        _write(app_dir / "models.py", django_gen.gen_models(models_data))
        _write(app_dir / "admin.py",  django_gen.gen_admin(models_data))

        if framework == "ninja":
            _write(app_dir / "schemas.py", django_gen.gen_schemas(models_data))
            _write(app_dir / "api.py",     django_gen.gen_api(models_data, endpoints))
        elif framework == "drf":
            _write(app_dir / "serializers.py", django_gen.gen_drf_serializers(models_data))
            _write(app_dir / "views.py",        django_gen.gen_drf_views(models_data, auth=auth))
            _write(app_dir / "urls.py",         django_gen.gen_drf_urls(models_data))
        else:
            _write(app_dir / "views.py", django_gen.gen_pure_views(models_data, app_name))
            _write(app_dir / "urls.py",  django_gen.gen_pure_urls(models_data))

        _step(f"{len(models_data)} modèle(s) + endpoints")

    # ── 9. requirements.txt ───────────────────────────────────────────────────
    _write(project_dir / "requirements.txt",
           django_gen.gen_requirements(framework, database, auth, monitoring=use_monitoring))
    _step("requirements.txt")

    # ── 10. Fichier .env ─────────────────────────────────────────────────────
    env_lines = [
        "SECRET_KEY=change-me-before-going-to-production",
        "DJANGO_SETTINGS_MODULE=config.settings.dev",
        "",
    ]
    if database != "sqlite":
        env_lines += [
            f"DB_NAME={name}_db",
            "DB_USER=postgres",
            "DB_PASSWORD=your-password",
            "DB_HOST=localhost",
            "DB_PORT=5432" if database == "postgres" else "DB_PORT=3306",
        ]
    _write(project_dir / ".env", "\n".join(env_lines) + "\n")
    _step(".env")

    # ── 11. Git ───────────────────────────────────────────────────────────────
    if use_git:
        _write(project_dir / ".gitignore", django_gen.gen_gitignore())
        _run(["git", "init"], project_dir, "  Git init...")
        _step("Git + .gitignore")

    # ── 12. Docker ────────────────────────────────────────────────────────────
    if use_docker:
        _write(project_dir / "Dockerfile",
               docker_gen.gen_dockerfile(name, database=database))
        _write(project_dir / "docker-compose.yml",
               docker_gen.gen_compose(name, app_name, database=database, monitoring=use_monitoring))
        _write(project_dir / ".dockerignore",
               docker_gen.gen_dockerignore())
        _step("Docker  (Dockerfile + docker-compose.yml)")

    # ── 12b. Monitoring (Prometheus + Grafana) ───────────────────────────────
    if use_monitoring:
        _write(project_dir / "monitoring" / "prometheus.yml",
               monitoring_gen.gen_prometheus_config(app_name))
        _write(project_dir / "monitoring" / "grafana" / "provisioning" / "datasources" / "datasource.yml",
               monitoring_gen.gen_grafana_datasource())
        _write(project_dir / "monitoring" / "grafana" / "provisioning" / "dashboards" / "dashboards.yml",
               monitoring_gen.gen_grafana_dashboard_provider(app_name))
        _write(project_dir / "monitoring" / "grafana" / "provisioning" / "dashboards" / "django-overview.json",
               monitoring_gen.gen_grafana_dashboard(name))
        _step("Monitoring  (Prometheus + Grafana)")

    # ── 13. CI/CD ─────────────────────────────────────────────────────────────
    if cicd == "github":
        workflows_dir = project_dir / ".github" / "workflows"
        workflows_dir.mkdir(parents=True, exist_ok=True)
        _write(workflows_dir / "ci.yml",
               cicd_gen.gen_github_actions(name, database=database))
        _step("GitHub Actions  (.github/workflows/ci.yml)")
    elif cicd == "gitlab":
        _write(project_dir / ".gitlab-ci.yml",
               cicd_gen.gen_gitlab_ci(name, database=database))
        _step("GitLab CI  (.gitlab-ci.yml)")

    # ── 14. Installe les dépendances du projet ────────────────────────────────
    _run([pip, "install", "--quiet", "-r", "requirements.txt"], project_dir,
         "  Installation des dépendances...")
    _step("Dépendances installées")

    # ── 15. Migration initiale ────────────────────────────────────────────────
    _run(
        [python, "manage.py", "makemigrations", app_name, "--noinput", "--settings", "config.settings.dev"],
        project_dir,
        f"  Génération des migrations {app_name}...",
    )
    _run(
        [python, "manage.py", "migrate", "--settings", "config.settings.dev"],
        project_dir,
        "  Migration initiale...",
    )
    _step("Base de données initialisée")

    # ── 16. State ICD ─────────────────────────────────────────────────────────
    state_mgr = StateManager(project_dir)
    state = state_mgr.init(name, app_name, framework, database, auth, cicd)

    for rel in [
        "config/settings/base.py",
        "config/settings/dev.py",
        "config/settings/prod.py",
        "config/urls.py",
        "manage.py",
        "requirements.txt",
    ]:
        state = state_mgr.register_file(state, rel)

    if models_data:
        state = state_mgr.register_file(state, f"{app_name}/models.py")
        state = state_mgr.register_file(state, f"{app_name}/admin.py")
        if framework == "ninja":
            state = state_mgr.register_file(state, f"{app_name}/schemas.py")
            state = state_mgr.register_file(state, f"{app_name}/api.py")
        elif framework == "drf":
            state = state_mgr.register_file(state, f"{app_name}/serializers.py")
            state = state_mgr.register_file(state, f"{app_name}/views.py")
            state = state_mgr.register_file(state, f"{app_name}/urls.py")
        else:
            state = state_mgr.register_file(state, f"{app_name}/views.py")
            state = state_mgr.register_file(state, f"{app_name}/urls.py")
        # Baseline construite depuis le fichier models.py reellement ecrit (analyse AST),
        # pas depuis models_data : le template ajoute created_at/updated_at a chaque
        # modele, qui doivent donc faire partie de la baseline des le depart.
        analyzed_models = ASTAnalyzer().analyze_models_file(app_dir / "models.py")
        known_models = {
            m.name: {
                "fields": [f.name for f in m.fields],
                "relations": [r.name for r in m.relations],
            }
            for m in analyzed_models
        }
        state = state_mgr.set_known_models(state, known_models)

    known_reqs = ASTAnalyzer().analyze_requirements(project_dir / "requirements.txt")
    state = state_mgr.set_known_requirements(state, known_reqs)

    state["components"]["docker"]["enabled"]     = use_docker
    state["components"]["docker"]["icd_managed"] = use_docker
    if use_docker:
        state = state_mgr.register_file(state, "Dockerfile")
        state = state_mgr.register_file(state, "docker-compose.yml")

    state["components"]["ci_cd"]["enabled"] = cicd != "none"
    if cicd == "github":
        state = state_mgr.register_file(state, ".github/workflows/ci.yml")
    elif cicd == "gitlab":
        state = state_mgr.register_file(state, ".gitlab-ci.yml")

    state["components"]["monitoring"]["enabled"]     = use_monitoring
    state["components"]["monitoring"]["icd_managed"] = use_monitoring
    if use_monitoring:
        state = state_mgr.register_file(state, "monitoring/prometheus.yml")
        state = state_mgr.register_file(state, "monitoring/grafana/provisioning/datasources/datasource.yml")
        state = state_mgr.register_file(state, "monitoring/grafana/provisioning/dashboards/dashboards.yml")
        state = state_mgr.register_file(state, "monitoring/grafana/provisioning/dashboards/django-overview.json")

    state_mgr.save(state)
    state_mgr.write_config(name, app_name)


# ── Commande principale ───────────────────────────────────────────────────────

def create(
    name: str = typer.Option(..., "--name", "-n", help="Nom du projet Django"),
    keep_on_failure: bool = typer.Option(
        False, "--keep-on-failure",
        help="Ne supprime pas le dossier du projet si la création échoue en cours de route",
    ),
) -> None:
    """Initialise un projet Django complet de manière interactive."""

    console.print()
    console.print(f"  [bold]icd-cli[/bold]  /  create  /  [bold]{name}[/bold]")
    console.print()

    # ── 1. Questions interactives ────────────────────────────────────────────
    description = _ask("  Description")
    framework   = _select("  Framework",      _FRAMEWORK_CHOICES)
    auth        = _select("  Authentification", _AUTH_CHOICES)
    database    = _select("  Base de données", _DB_CHOICES)
    has_crud    = _confirm("  Endpoints CRUD ?",   default=True)

    if has_crud:
        try:
            AIClient()
        except ValueError:
            console.print()
            console.print(
                "  [yellow]![/yellow]  Aucune clé API OpenRouter configurée — nécessaire pour générer "
                "les modèles.\n"
                "     Lancez [cyan]icd config[/cyan] pour la configurer, puis relancez [cyan]icd create[/cyan]."
            )
            console.print()
            raise typer.Exit(1)

    use_docker  = _confirm("  Docker ?",           default=True)
    use_monitoring = False
    if use_docker:
        use_monitoring = _confirm(
            "  Monitoring (Prometheus + Grafana) ?", default=False
        )
    use_git     = _confirm("  Git ?",              default=True)
    cicd        = _select("  CI/CD",  _CICD_CHOICES)
    console.print()

    # ── 2. Génération IA des modèles ─────────────────────────────────────────
    models_data: list[dict] = []
    endpoints:   list[dict] = []
    app_name = name.lower().replace("-", "_")

    if has_crud:
        try:
            ai = AIClient()
        except ValueError as e:
            console.print(f"\n[red]{e}[/red]")
            raise typer.Exit(1)

        domain_prompt = (
            f"Project: {name}\n"
            f"Description: {description}\n"
            f"Framework: {framework}\n"
            f"Authentication: {auth}"
        )
        with console.status("  Analyse du domaine..."):
            try:
                domain_analysis = ai.generate_text(domain_prompt, DOMAIN_ANALYSIS_SYSTEM)
            except Exception as e:
                console.print(f"  [red]✗[/red]  {e}")
                raise typer.Exit(1)
        _step("Domaine analysé")

        schema_prompt = (
            f"Project: {name}\n"
            f"Description: {description}\n"
            f"Framework: {framework}\n"
            f"Authentication: {auth}\n\n"
            f"--- DOMAIN ANALYSIS (produced by senior architect) ---\n"
            f"{domain_analysis}"
        )
        with console.status("  Génération du schéma..."):
            try:
                ai_result = ai.generate_json(schema_prompt, MODELS_SYSTEM)
            except Exception as e:
                console.print(f"  [red]✗[/red]  {e}")
                raise typer.Exit(1)
        _step("Schéma généré")

        with console.status("  Revue architecturale..."):
            try:
                review_prompt = (
                    f"Domain context:\n{domain_analysis}\n\n"
                    f"Schema to review:\n{json.dumps(ai_result, indent=2, ensure_ascii=False)}"
                )
                review_response = ai.generate_text(review_prompt, SCHEMA_REVIEWER_SYSTEM)
                json_match = re.search(r'\{[\s\S]*\}', review_response)
                if json_match:
                    corrected = json.loads(json_match.group())
                    if corrected.get("status") == "REVISED" and corrected.get("schema"):
                        ai_result = corrected["schema"]
                        changes = corrected.get("changes", [])
                        _step(f"Schéma révisé  ({len(changes)} correction(s))")
                        for ch in changes:
                            console.print(f"      [dim]{ch}[/dim]")
                    else:
                        _step("Architecture approuvée")
                else:
                    _step("Revue terminée")
            except Exception:
                pass
        console.print()

        app_name   = ai_result.get("app_name", app_name)
        raw_models = ai_result.get("models", [])
        endpoints  = ai_result.get("api_endpoints", [])

        if raw_models:
            models_data = _review_models(raw_models)
            console.print()
        else:
            console.print("  Aucun modèle proposé par l'IA.")
            console.print()

    # ── 3. Création du dossier projet ────────────────────────────────────────
    project_dir = Path.cwd() / name
    if project_dir.exists():
        console.print(f"  [red]✗[/red]  Le dossier '{name}' existe déjà.")
        raise typer.Exit(1)

    project_dir.mkdir()
    _step(f"Dossier {name}/")

    try:
        _build_project(
            project_dir, name, app_name, framework, auth, database,
            models_data, endpoints, use_docker, use_monitoring, use_git, cicd,
        )
    except BaseException:
        console.print()
        if keep_on_failure:
            console.print(
                f"  [yellow]![/yellow]  Échec pendant la création — dossier conservé : "
                f"[bold]{project_dir}[/bold] (déboguez, ou supprimez-le manuellement)."
            )
        else:
            console.print(f"  [yellow]![/yellow]  Échec pendant la création — suppression de [bold]{name}/[/bold]...")
            try:
                shutil.rmtree(project_dir)
                console.print(f"  [dim]Dossier {name}/ supprimé. Corrigez le problème puis relancez.[/dim]")
            except OSError as cleanup_err:
                console.print(
                    f"  [red]✗[/red]  Échec du nettoyage automatique ({cleanup_err}). "
                    f"Supprimez [bold]{project_dir}[/bold] manuellement."
                )
        console.print()
        raise

    # ── Résumé final ──────────────────────────────────────────────────────────
    activate = (
        r"venv\Scripts\activate"
        if sys.platform == "win32"
        else "source venv/bin/activate"
    )
    api_note = (
        "  Docs API   : http://127.0.0.1:8000/api/docs\n"
        if framework == "ninja" else ""
    )

    console.print()
    console.print(f"  Done. Now run:")
    console.print()
    console.print(f"    cd {name}")
    console.print(f"    {activate}")
    console.print(f"    python manage.py runserver")
    console.print()
    if framework == "ninja":
        console.print(f"    [dim]→ http://127.0.0.1:8000/api/docs[/dim]")
    console.print(f"    [dim]→ http://127.0.0.1:8000/admin/[/dim]")
    console.print()
    if use_monitoring:
        console.print(f"  Monitoring  (docker compose up) :")
        console.print()
        console.print(f"    [dim]→ http://127.0.0.1:8000/metrics[/dim]   (métriques Django)")
        console.print(f"    [dim]→ http://127.0.0.1:9090[/dim]           (Prometheus)")
        console.print(f"    [dim]→ http://127.0.0.1:3000[/dim]           (Grafana, admin/admin)")
        console.print()
