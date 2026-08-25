from __future__ import annotations

import ast
import re
import subprocess
import sys
from enum import Enum
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.panel import Panel

from icd.core.ast_analyzer import ASTAnalyzer
from icd.core.state import StateManager
from icd.generators import django_gen, docker_gen, monitoring_gen

console = Console()


class DatabaseChoice(str, Enum):
    sqlite   = "sqlite"
    postgres = "postgres"
    mysql    = "mysql"
    mariadb  = "mariadb"


class AuthChoice(str, Enum):
    none    = "none"
    session = "session"
    token   = "token"
    jwt     = "jwt"
    oauth2  = "oauth2"


# ── Helpers ──────────────────────────────────────────────────────────────────

def _pkg_name(spec: str) -> str:
    spec = spec.strip()
    for sep in ("==", ">=", "<=", "~=", "!=", ">", "<"):
        if sep in spec:
            return spec.split(sep, 1)[0].strip().lower()
    return spec.lower()


_DB_DRIVER_PACKAGES = {
    "postgres": "psycopg2-binary>=2.9.0",
    "mysql": "mysqlclient>=2.1.0",
    "mariadb": "mysqlclient>=2.1.0",
    "sqlite": None,
}

_DB_DEFAULT_PORT = {"postgres": "5432", "mysql": "3306", "mariadb": "3306"}

_AUTH_PACKAGES = {
    ("ninja", "jwt"): "PyJWT>=2.8.0",
    ("drf", "jwt"): "djangorestframework-simplejwt>=5.3.0",
    ("drf", "oauth2"): "django-allauth>=0.57.0",
}

_DB_ENV_KEYS = ("DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT")


def _pip_uninstall(project_dir: Path, package_name: str) -> bool:
    """Best-effort : retire le paquet du venv local. Un echec (deja absent, verrou
    fichier, etc.) n'est pas bloquant — seul requirements.txt fait foi pour une
    reinstallation propre depuis zero."""
    pip = _venv_bin(project_dir, "pip")
    try:
        _run([pip, "uninstall", "--quiet", "-y", package_name], project_dir, f"  Désinstallation de {package_name}...")
        return True
    except typer.Exit:
        _warn(f"Désinstallation de {package_name} ignorée (probablement déjà absent du venv).")
        return False


def _patch_requirements_package(project_dir: Path, old_pkg: str | None, new_pkg: str | None) -> bool:
    """Retire la ligne de dependance associee a `old_pkg` et ajoute `new_pkg` si absent,
    sans toucher au reste de requirements.txt (dependances ajoutees manuellement comprises)."""
    req_path = project_dir / "requirements.txt"
    if not req_path.exists():
        return False

    old_name = _pkg_name(old_pkg) if old_pkg else None
    new_name = _pkg_name(new_pkg) if new_pkg else None

    def _is_pkg_line(line: str, name: str) -> bool:
        stripped = line.strip()
        return bool(stripped) and not stripped.startswith("#") and _pkg_name(line) == name

    lines = req_path.read_text(encoding="utf-8").splitlines()
    kept = [l for l in lines if not (old_name and old_name != new_name and _is_pkg_line(l, old_name))]

    changed = len(kept) != len(lines)
    if new_pkg and not any(_is_pkg_line(l, new_name) for l in kept):
        kept.append(new_pkg)
        changed = True

    if changed:
        req_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return changed


def _patch_env_database(project_dir: Path, project_name: str, new_database: str) -> None:
    """Retire les variables DB_* existantes et les remplace par des valeurs par defaut
    adaptees au nouveau moteur (place-holders — l'utilisateur doit renseigner ses vraies
    identifiants), sans toucher au reste du fichier (.env n'est jamais un fichier 'gere'
    au sens checksum : il contient des secrets, donc pas de sauvegarde/ecrasement force)."""
    env_path = project_dir / ".env"
    lines = (
        env_path.read_text(encoding="utf-8").splitlines()
        if env_path.exists()
        else ["SECRET_KEY=change-me-before-going-to-production", "DJANGO_SETTINGS_MODULE=config.settings.dev"]
    )
    kept = [l for l in lines if not any(l.strip().startswith(f"{k}=") for k in _DB_ENV_KEYS)]
    while kept and kept[-1].strip() == "":
        kept.pop()

    new_lines: list[str] = []
    if new_database != "sqlite":
        new_lines = [
            f"DB_NAME={project_name}_db",
            "DB_USER=postgres" if new_database == "postgres" else "DB_USER=root",
            "DB_PASSWORD=your-password",
            "DB_HOST=localhost",
            f"DB_PORT={_DB_DEFAULT_PORT[new_database]}",
        ]

    content = "\n".join(kept)
    if new_lines:
        content += "\n\n" + "\n".join(new_lines)
    env_path.write_text(content + "\n", encoding="utf-8")


def _venv_bin(project_dir: Path, name: str) -> str:
    if sys.platform == "win32":
        return str(project_dir / "venv" / "Scripts" / f"{name}.exe")
    return str(project_dir / "venv" / "bin" / name)


def _step(msg: str) -> None:
    console.print(f"  [dim]✓[/dim]  {msg}")


def _warn(msg: str) -> None:
    console.print(f"  [yellow]![/yellow]  {msg}")


_SQL_DEBUG_RE = re.compile(
    r"^\(\d+\.\d+\)|^\s*(SELECT|INSERT|UPDATE|DELETE|BEGIN|COMMIT|PRAGMA)\b", re.IGNORECASE
)


def _clean_stderr(stderr: str) -> str:
    """Retire les logs SQL multi-lignes (LOGGING DEBUG de settings_dev.py) pour ne garder
    que l'erreur réelle. Chaque requête loggée commence par "(0.000) SELECT ..." et peut
    continuer sur plusieurs lignes jusqu'à "...; alias=default"."""
    kept: list[str] = []
    in_sql_block = False
    for line in stderr.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if in_sql_block:
            if "alias=default" in stripped or stripped.endswith(";"):
                in_sql_block = False
            continue
        if _SQL_DEBUG_RE.match(stripped):
            if "alias=default" not in stripped:
                in_sql_block = True
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _run(cmd: list[str], cwd: Path, label: str, input_text: str | None = None) -> subprocess.CompletedProcess:
    with console.status(label):
        result = subprocess.run(
            cmd, cwd=str(cwd), capture_output=True, text=True, input=input_text,
        )
    if result.returncode != 0:
        # Les commandes manage.py écrivent parfois le message utile sur stdout
        # (self.stdout.write) et seulement le bruit SQL de debug sur stderr.
        cleaned = "\n".join(
            p for p in (_clean_stderr(result.stdout), _clean_stderr(result.stderr)) if p
        ) or (result.stderr.strip() or result.stdout.strip())
        if "impossible to add a non-nullable field without specifying a default" in cleaned:
            console.print(
                "[red]Erreur :[/red] Django ne peut pas générer la migration automatiquement : "
                "un nouveau champ obligatoire (sans valeur par défaut) a été ajouté à un modèle existant.\n"
                f"  {cleaned}\n"
                "  → Ajoutez [cyan]null=True, blank=True[/cyan] ou un [cyan]default=[/cyan] à ce champ dans models.py,\n"
                "    puis relancez [cyan]icd update --project[/cyan].\n"
                "  → Ou lancez [cyan]python manage.py makemigrations[/cyan] manuellement (sans --noinput)\n"
                "    pour saisir une valeur par défaut de manière interactive."
            )
        else:
            console.print(f"[red]Erreur :[/red] {cleaned}")
        raise typer.Exit(1)
    return result


def _migration_files(migrations_dir: Path | None) -> set[str]:
    if not migrations_dir or not migrations_dir.exists():
        return set()
    return {f.stem for f in migrations_dir.glob("*.py") if f.stem != "__init__"}


def _parse_migration_dependencies(path: Path) -> list[tuple[str, str]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []
    deps: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "dependencies" for t in node.targets
        )):
            continue
        if not isinstance(node.value, ast.List):
            continue
        for elt in node.value.elts:
            if not isinstance(elt, ast.Tuple) or len(elt.elts) != 2:
                continue
            vals = [e.value for e in elt.elts if isinstance(e, ast.Constant)]
            if len(vals) == 2:
                deps.append((vals[0], vals[1]))
    return deps


def _migration_leaves(migrations_dir: Path, app_name: str) -> list[str]:
    """Feuilles réelles du graphe de dépendances Django pour cette app — la seule
    notion de "conflit" qui compte, contrairement aux préfixes numériques identiques
    (une fusion ne supprime pas les fichiers d'origine, donc ils resteraient
    signalés indéfiniment sur la seule base du nom de fichier)."""
    stems = _migration_files(migrations_dir)
    depended_upon: set[str] = set()
    for stem in stems:
        for dep_app, dep_name in _parse_migration_dependencies(migrations_dir / f"{stem}.py"):
            if dep_app == app_name:
                depended_upon.add(dep_name)
    return sorted(stems - depended_upon)


def _next_migration_number(migrations_dir: Path) -> int:
    max_num = 0
    for stem in _migration_files(migrations_dir):
        prefix = stem.split("_", 1)[0]
        if prefix.isdigit():
            max_num = max(max_num, int(prefix))
    return max_num + 1


_TEST_CLASS_RE = re.compile(r"class\s+\w+\s*\([^)]*TestCase")
_TEST_FUNC_RE = re.compile(r"def\s+test_\w+")


def _has_tests(app_dir: Path) -> bool:
    candidates = []
    tests_py = app_dir / "tests.py"
    if tests_py.exists():
        candidates.append(tests_py)
    tests_dir = app_dir / "tests"
    if tests_dir.is_dir():
        candidates += [f for f in tests_dir.glob("*.py") if f.stem != "__init__"]

    for f in candidates:
        content = f.read_text(encoding="utf-8")
        if _TEST_CLASS_RE.search(content) or _TEST_FUNC_RE.search(content):
            return True
    return False


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# ── Synchronisation des fichiers dérivés (admin / serializers / views / urls) ──
# Ces fichiers sont une pure fonction de la liste de modèles : entièrement
# régénérables sans perte tant qu'ils n'ont pas été modifiés à la main.

_MANAGED_FILES_BY_FRAMEWORK = {
    "ninja": ["admin", "schemas", "api"],
    "drf": ["admin", "serializers", "views", "urls"],
    "pure": ["admin", "views", "urls"],
}

_MANAGED_FILENAMES = {
    "admin": "admin.py",
    "schemas": "schemas.py",
    "api": "api.py",
    "serializers": "serializers.py",
    "views": "views.py",
    "urls": "urls.py",
}


def _model_to_dict(m) -> dict:
    return {
        "name": m.name,
        "fields": [{"name": f.name, "type": f.field_type, "kwargs": f.kwargs} for f in m.fields],
        "relations": [
            {"name": r.name, "type": r.relation_type, "to": r.to, "on_delete": r.on_delete, "kwargs": r.kwargs}
            for r in m.relations
        ],
        "meta": {"ordering": m.meta_ordering} if m.meta_ordering else {},
    }


def _synth_endpoints(models_dicts: list[dict]) -> list[dict]:
    """CRUD par défaut pour chaque modèle — l'AST ne connaît pas les endpoints
    métier définis par l'IA à la création, donc on retombe sur du CRUD standard."""
    endpoints = []
    for m in models_dicts:
        name = m["name"]
        endpoints.append({"path": f"/{name.lower()}s/", "methods": ["GET", "POST"], "model": name})
        endpoints.append({"path": f"/{name.lower()}s/{{id}}/", "methods": ["GET", "PUT", "DELETE"], "model": name})
    return endpoints


def _render_managed_file(kind: str, framework: str, models_dicts: list[dict], auth: str, app_name: str) -> str:
    if kind == "admin":
        return django_gen.gen_admin(models_dicts)
    if kind == "schemas":
        return django_gen.gen_schemas(models_dicts)
    if kind == "api":
        return django_gen.gen_api(models_dicts, _synth_endpoints(models_dicts))
    if kind == "serializers":
        return django_gen.gen_drf_serializers(models_dicts)
    if kind == "views":
        if framework == "drf":
            return django_gen.gen_drf_views(models_dicts, auth=auth)
        return django_gen.gen_pure_views(models_dicts, app_name)
    if kind == "urls":
        if framework == "drf":
            return django_gen.gen_drf_urls(models_dicts)
        return django_gen.gen_pure_urls(models_dicts)
    raise ValueError(kind)


def _sync_generated_file(state_mgr: StateManager, state: dict, relpath: str, new_content: str, force: bool) -> str:
    """Régénère un fichier géré par ICD en respectant les modifications manuelles.

    Retourne : "created" | "updated" | "unchanged" | "skipped"
    """
    path = state_mgr.project_path / relpath
    entry = next((e for e in state["generated_files"] if e["path"] == relpath), None)

    if not path.exists():
        _write(path, new_content)
        state_mgr.register_file(state, relpath)
        return "created"

    old_content = path.read_text(encoding="utf-8")
    if old_content == new_content:
        if entry is None:
            state_mgr.register_file(state, relpath)
        return "unchanged"

    modified = entry is not None and state_mgr.is_modified(state, relpath)
    unknown_baseline = entry is None

    if modified and not force:
        return "skipped"

    if modified or unknown_baseline:
        backup = state_mgr.backup(relpath)
        if backup:
            _warn(f"{relpath} modifié manuellement — sauvegardé → {backup}")

    _write(path, new_content)
    state_mgr.register_file(state, relpath)
    return "updated"


def _save_tracking(state_mgr: StateManager, state: dict, current_map: dict, current_reqs: list, has_tests: bool) -> None:
    state = state_mgr.set_known_models(state, current_map)
    state = state_mgr.set_known_requirements(state, current_reqs)
    state = state_mgr.set_has_tests(state, has_tests)
    if (state_mgr.project_path / "requirements.txt").exists():
        state = state_mgr.register_file(state, "requirements.txt")
    app_name = state["project"]["app_name"]
    if (state_mgr.project_path / app_name / "models.py").exists():
        state = state_mgr.register_file(state, f"{app_name}/models.py")
    state_mgr.save(state)


# ── Détection des renommages ────────────────────────────────────────────────
# Heuristique volontairement prudente : un renommage n'est retenu que s'il est
# le meilleur candidat dans les deux sens (modele) ou s'il est le seul
# changement de champ sur un modele (champ). Tout cas ambigu retombe sur le
# comportement historique (suppression + creation separees).

def _jaccard(a: set, b: set) -> float:
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def _detect_model_renames(
    known_map: dict, current_map: dict, new_models: list[str], removed_models: list[str],
) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    def _sig(entry: dict) -> set:
        return set(entry.get("fields", [])) | set(entry.get("relations", []))

    renames: list[tuple[str, str]] = []
    remaining_new = list(new_models)
    remaining_removed = list(removed_models)

    for old_name in list(remaining_removed):
        old_sig = _sig(known_map[old_name])
        if not old_sig:
            continue
        best_match, best_score = None, 0.0
        for new_name in remaining_new:
            score = _jaccard(old_sig, _sig(current_map[new_name]))
            if score > best_score:
                best_match, best_score = new_name, score
        if best_match is None or best_score < 0.5:
            continue
        # le candidat doit aussi être le meilleur choix du point de vue du nouveau modèle
        reverse_match, reverse_score = None, 0.0
        for candidate_old in remaining_removed:
            score = _jaccard(_sig(known_map[candidate_old]), _sig(current_map[best_match]))
            if score > reverse_score:
                reverse_match, reverse_score = candidate_old, score
        if reverse_match != old_name:
            continue
        renames.append((old_name, best_match))
        remaining_removed.remove(old_name)
        remaining_new.remove(best_match)

    return renames, remaining_new, remaining_removed


def _detect_field_renames(
    field_changes: list[tuple[str, list[str], list[str]]],
) -> tuple[list[tuple[str, str, str]], list[tuple[str, list[str], list[str]]]]:
    renames: list[tuple[str, str, str]] = []
    remaining: list[tuple[str, list[str], list[str]]] = []
    for name, added, removed in field_changes:
        if len(added) == 1 and len(removed) == 1:
            renames.append((name, removed[0], added[0]))
        else:
            remaining.append((name, added, removed))
    return renames, remaining


# ── --project ────────────────────────────────────────────────────────────────

def _update_project(dry_run: bool, force: bool) -> None:
    project_dir = Path.cwd()
    state_mgr = StateManager(project_dir)
    try:
        state = state_mgr.load()
    except FileNotFoundError as e:
        console.print(f"\n[red]{e}[/red]")
        raise typer.Exit(1)

    app_name  = state["project"]["app_name"]
    database  = state["project"]["database"]
    framework = state["project"]["framework"]
    auth      = state["project"]["auth"]
    app_dir   = project_dir / app_name

    console.print()
    console.print("  [bold]icd-cli[/bold]  /  update  /  [bold]--project[/bold]")
    console.print()
    console.print("  Analyse du projet en cours...")
    console.print()

    analyzer = ASTAnalyzer()
    tracking = state_mgr.get_tracking(state)

    # ── Modèles & champs ──────────────────────────────────────────────────
    current_models = analyzer.analyze_models_file(app_dir / "models.py")
    current_map = {
        m.name: {"fields": [f.name for f in m.fields], "relations": [r.name for r in m.relations]}
        for m in current_models
    }
    known_map = tracking.get("models")
    baseline_models = known_map is None
    known_map = known_map or {}

    new_models: list[str] = []
    removed_models: list[str] = []
    field_changes: list[tuple[str, list[str], list[str]]] = []
    model_renames: list[tuple[str, str]] = []
    field_renames: list[tuple[str, str, str]] = []

    if not baseline_models:
        new_models = [n for n in current_map if n not in known_map]
        removed_models = [n for n in known_map if n not in current_map]
        model_renames, new_models, removed_models = _detect_model_renames(
            known_map, current_map, new_models, removed_models,
        )
        for n in current_map:
            if n in known_map:
                added = sorted(set(current_map[n]["fields"]) - set(known_map[n]["fields"]))
                removed = sorted(set(known_map[n]["fields"]) - set(current_map[n]["fields"]))
                if added or removed:
                    field_changes.append((n, added, removed))
        field_renames, field_changes = _detect_field_renames(field_changes)

    # ── Migrations ──────────────────────────────────────────────────────────
    migrations_dir = analyzer.find_migrations_dir(app_dir) or analyzer.find_migrations_dir(project_dir)
    conflicts: list[tuple[str, list[str]]] = []
    if migrations_dir:
        leaves = _migration_leaves(migrations_dir, app_name)
        if len(leaves) > 1:
            conflicts = [("leaves", leaves)]

    # ── Dépendances ───────────────────────────────────────────────────────
    current_reqs = analyzer.analyze_requirements(project_dir / "requirements.txt")
    known_reqs = tracking.get("requirements")
    baseline_reqs = known_reqs is None
    known_reqs = known_reqs or []
    known_pkgs = {_pkg_name(r) for r in known_reqs}
    current_pkgs = {_pkg_name(r) for r in current_reqs}

    new_reqs: list[str] = []
    removed_reqs: list[str] = []
    if not baseline_reqs:
        new_reqs = [r for r in current_reqs if _pkg_name(r) not in known_pkgs]
        removed_reqs = [r for r in known_reqs if _pkg_name(r) not in current_pkgs]

    # ── Tests ────────────────────────────────────────────────────────────────
    has_tests = _has_tests(app_dir)
    had_tests = tracking.get("has_tests", False)
    new_tests_detected = has_tests and not had_tests

    # ── Rapport ──────────────────────────────────────────────────────────────
    if baseline_models or baseline_reqs:
        console.print("  [dim]Aucun historique de suivi trouvé — établissement d'une baseline.[/dim]")
        console.print()

    if model_renames:
        for old, new in model_renames:
            console.print(f"  Modèle probablement renommé : [bold]{old}[/bold] -> [bold]{new}[/bold]")
    if new_models:
        console.print(f"  Nouveaux modèles détectés : [bold]{', '.join(new_models)}[/bold]")
    if removed_models:
        console.print(f"  [yellow]Modèles supprimés détectés :[/yellow] {', '.join(removed_models)}")
    if field_renames:
        for model_name, old_f, new_f in field_renames:
            console.print(f"  Champ probablement renommé sur [bold]{model_name}[/bold] : {old_f} -> {new_f}")
    for name, added, removed in field_changes:
        if added:
            console.print(f"  Nouveaux champs sur [bold]{name}[/bold] : {', '.join(added)}")
        if removed:
            console.print(f"  [yellow]Champs supprimés sur {name} :[/yellow] {', '.join(removed)}")
    for _, stems in conflicts:
        console.print(f"  [yellow]Conflit de migration détecté :[/yellow] {' vs '.join(stems)}")
    if new_reqs:
        console.print(f"  Nouvelle(s) dépendance(s) détectée(s) : [bold]{', '.join(new_reqs)}[/bold]")
    if removed_reqs:
        console.print(f"  [yellow]Dépendance(s) supprimée(s) :[/yellow] {', '.join(removed_reqs)}")
    if new_tests_detected:
        console.print("  Nouveaux tests détectés.")

    has_changes = bool(
        new_models or removed_models or field_changes or conflicts
        or new_reqs or removed_reqs or new_tests_detected
        or model_renames or field_renames
    )

    rename_count = len(model_renames) + len(field_renames)
    only_rename = rename_count == 1 and not new_models and not removed_models and not field_changes

    if not has_changes:
        console.print()
        console.print("  [green]Aucun changement détecté. Rien à faire.[/green]")
        console.print()
        if not dry_run:
            _save_tracking(state_mgr, state, current_map, current_reqs, has_tests)
        return

    # ── Construction des actions ──────────────────────────────────────────
    actions: list[tuple[str, str]] = []
    models_changed = bool(new_models or removed_models or field_changes or model_renames or field_renames)
    managed_kinds = _MANAGED_FILES_BY_FRAMEWORK.get(framework, [])

    if model_renames or field_renames:
        parts = [f"{o} -> {n}" for o, n in model_renames] + [f"{m}.{o} -> {m}.{n}" for m, o, n in field_renames]
        note = (
            "  [dim](confirmé automatiquement auprès de Django)[/dim]" if only_rename else
            "  [dim](non confirmé auto. — autres changements simultanés, vérifiez la migration)[/dim]"
        )
        actions.append(("RENAME", f"Renommage(s) détecté(s) : {', '.join(parts)}" + note))

    if models_changed and managed_kinds:
        filenames = ", ".join(_MANAGED_FILENAMES[k] for k in managed_kinds)
        actions.append(("SYNC", f"Régénération des fichiers dérivés ({filenames})"))

    if conflicts:
        preview = f"{_next_migration_number(migrations_dir):04d}_merge"
        actions.append(("MERGE", f"Fusion des migrations conflictuelles → {preview}"))

    if new_models or field_changes or model_renames or field_renames:
        touched = list(dict.fromkeys(
            new_models + [n for n, _, _ in field_changes]
            + [n for _, n in model_renames] + [m for m, _, _ in field_renames]
        ))
        actions.append(("MIGRATE", f"Génération de migration(s) pour : {', '.join(touched)}"))

    if removed_models:
        actions.append((
            "MIGRATE",
            f"Génération de migration(s) de suppression pour : {', '.join(removed_models)} "
            "[dim](non appliquée automatiquement)[/dim]",
        ))

    docker_enabled = state["components"]["docker"]["enabled"] and state["components"]["docker"]["icd_managed"]
    if new_reqs and docker_enabled:
        apt_needed = docker_gen.apt_deps_for_packages([_pkg_name(r) for r in new_reqs])
        label = f"Dockerfile — nouvelle(s) dépendance(s) : {', '.join(new_reqs)}"
        if apt_needed:
            label += f"  [dim](paquets système : {', '.join(apt_needed)})[/dim]"
        actions.append(("DOCKER", label))

    if new_tests_detected:
        if state["components"]["ci_cd"]["enabled"]:
            actions.append(("CI", "Pipeline CI/CD déjà configuré pour exécuter les tests — rien à faire"))
        else:
            actions.append(("CI", "Tests détectés mais CI/CD désactivé — activez-le via 'icd create' ou un pipeline manuel"))

    console.print()
    console.print("  Actions " + ("qui seraient effectuées" if dry_run else "en cours") + " :")
    console.print()
    for code, label in actions:
        console.print(f"    [cyan][{code}][/cyan]  {label}")
    console.print()

    if dry_run:
        console.print("  Exécutez avec [cyan]icd update --project[/cyan] pour appliquer.")
        console.print()
        return

    # ── Application ─────────────────────────────────────────────────────────
    python = _venv_bin(project_dir, "python")

    if new_reqs:
        pip = _venv_bin(project_dir, "pip")
        _run(
            [pip, "install", "--quiet", "-r", "requirements.txt"],
            project_dir, "  Installation des nouvelles dépendances...",
        )
        _step(f"Dépendance(s) installée(s) localement : {', '.join(new_reqs)}")

    if models_changed and managed_kinds:
        models_dicts = [_model_to_dict(m) for m in current_models]
        for kind in managed_kinds:
            filename = _MANAGED_FILENAMES[kind]
            relpath = f"{app_name}/{filename}"
            content = _render_managed_file(kind, framework, models_dicts, auth, app_name)
            ok, err = analyzer.validate_python(content)
            if not ok:
                _warn(f"{relpath} — génération invalide ({err}), fichier laissé tel quel.")
                continue
            result = _sync_generated_file(state_mgr, state, relpath, content, force)
            if result == "skipped":
                _warn(f"{relpath} modifié manuellement — utilisez --force pour le régénérer.")
            elif result in ("created", "updated"):
                _step(f"{relpath} {'créé' if result == 'created' else 'régénéré'}")

    if conflicts:
        before = _migration_files(migrations_dir)
        _run(
            [python, "manage.py", "makemigrations", "--merge", "--noinput", "--settings", "config.settings.dev"],
            project_dir, "  Fusion des migrations...",
        )
        after = _migration_files(migrations_dir)
        created = sorted(after - before)
        if created:
            for c in created:
                _step(f"Migration créée : {c}.py")
        else:
            console.print("  [dim]Aucun conflit réel détecté par Django (préfixes numériques identiques uniquement).[/dim]")

    if new_models or field_changes or removed_models or model_renames or field_renames:
        before = _migration_files(migrations_dir)
        if only_rename:
            _run(
                [python, "manage.py", "makemigrations", app_name, "--settings", "config.settings.dev"],
                project_dir, "  Génération de la migration (confirmation du renommage)...",
                input_text="y\n" + "N\n" * 20,
            )
        else:
            if rename_count:
                _warn(
                    "Renommage(s) détecté(s) en même temps que d'autres changements — "
                    "génération séparée (suppression + création) par sécurité, plutôt qu'une "
                    "confirmation automatique risquant de se tromper de cible. Vérifiez la "
                    "migration générée."
                )
            _run(
                [python, "manage.py", "makemigrations", app_name, "--noinput", "--settings", "config.settings.dev"],
                project_dir, "  Génération des migrations...",
            )
        migrations_dir = migrations_dir or analyzer.find_migrations_dir(app_dir)
        after = _migration_files(migrations_dir)
        for c in sorted(after - before):
            _step(f"Migration créée : {c}.py")

    if removed_models:
        _warn(
            "Modèle(s) supprimé(s) : migration générée mais NON appliquée. "
            "Vérifiez-la puis lancez 'python manage.py migrate' manuellement."
        )
    elif new_models or field_changes or conflicts or model_renames or field_renames:
        _run(
            [python, "manage.py", "migrate", "--settings", "config.settings.dev"],
            project_dir, "  Application des migrations...",
        )
        _step("Base de données synchronisée")

    if new_reqs and docker_enabled:
        dockerfile_path = project_dir / "Dockerfile"
        if state_mgr.is_modified(state, "Dockerfile") and not force:
            _warn("Dockerfile modifié manuellement — utilisez --force pour le régénérer.")
        else:
            if state_mgr.is_modified(state, "Dockerfile"):
                backup = state_mgr.backup("Dockerfile")
                if backup:
                    _warn(f"Dockerfile modifié manuellement — sauvegardé → {backup}")
            apt_deps = docker_gen.apt_deps_for_packages([_pkg_name(r) for r in current_reqs])
            new_dockerfile = docker_gen.gen_dockerfile(state["project"]["name"], database=database, extra_system_deps=apt_deps)
            dockerfile_path.write_text(new_dockerfile, encoding="utf-8")
            state = state_mgr.register_file(state, "Dockerfile")
            _step("Dockerfile mis à jour")

    _save_tracking(state_mgr, state, current_map, current_reqs, has_tests)

    console.print()
    console.print("  [green]state.json mis à jour.[/green]")
    console.print()


# ── --database ───────────────────────────────────────────────────────────────

def _update_database(new_database: str, dry_run: bool, force: bool) -> None:
    project_dir = Path.cwd()
    state_mgr = StateManager(project_dir)
    try:
        state = state_mgr.load()
    except FileNotFoundError as e:
        console.print(f"\n[red]{e}[/red]")
        raise typer.Exit(1)

    old_database = state["project"]["database"]

    console.print()
    console.print(f"  [bold]icd-cli[/bold]  /  update  /  [bold]--database[/bold]  ({old_database} -> {new_database})")
    console.print()

    if new_database == old_database:
        console.print(f"  [dim]Déjà sur '{new_database}'. Rien à faire.[/dim]")
        console.print()
        return

    project_name = state["project"]["name"]
    docker_enabled = state["components"]["docker"]["enabled"] and state["components"]["docker"]["icd_managed"]

    actions = [
        ("SETTINGS", "config/settings/dev.py, config/settings/prod.py — moteur de base de données"),
        ("REQS", "requirements.txt — driver de base de données"),
        ("ENV", ".env — variables DB_*"),
    ]
    if docker_enabled:
        actions.append(("DOCKER", "Dockerfile, docker-compose.yml — service et paquets système"))

    for code, label in actions:
        console.print(f"    [cyan][{code}][/cyan]  {label}")
    console.print()
    console.print(
        "  [yellow]![/yellow]  Les données existantes ne sont PAS transférées d'un moteur à l'autre : "
        "la nouvelle base démarre vide."
    )
    console.print()

    if dry_run:
        console.print(f"  Exécutez avec [cyan]icd update --database {new_database}[/cyan] pour appliquer.")
        console.print()
        return

    for relpath, content in (
        ("config/settings/dev.py", django_gen.gen_settings_dev(project_name, database=new_database)),
        ("config/settings/prod.py", django_gen.gen_settings_prod(project_name, database=new_database)),
    ):
        result = _sync_generated_file(state_mgr, state, relpath, content, force)
        if result == "skipped":
            _warn(f"{relpath} modifié manuellement — utilisez --force pour le régénérer.")
        elif result in ("created", "updated"):
            _step(f"{relpath} {'créé' if result == 'created' else 'régénéré'}")

    old_driver = _DB_DRIVER_PACKAGES.get(old_database)
    new_driver = _DB_DRIVER_PACKAGES.get(new_database)
    if _patch_requirements_package(project_dir, old_driver, new_driver):
        _step("requirements.txt — driver de base de données mis à jour")
    if old_driver and _pkg_name(old_driver) != _pkg_name(new_driver or ""):
        if _pip_uninstall(project_dir, _pkg_name(old_driver)):
            _step(f"{_pkg_name(old_driver)} désinstallé du venv")

    _patch_env_database(project_dir, project_name, new_database)
    _step(".env mis à jour (identifiants à vérifier/compléter)")

    if docker_enabled:
        app_name = state["project"]["app_name"]
        monitoring_enabled = state["components"]["monitoring"]["enabled"]

        result = _sync_generated_file(
            state_mgr, state, "Dockerfile", docker_gen.gen_dockerfile(project_name, database=new_database), force,
        )
        if result == "skipped":
            _warn("Dockerfile modifié manuellement — utilisez --force pour le régénérer.")
        elif result in ("created", "updated"):
            _step(f"Dockerfile {'créé' if result == 'created' else 'régénéré'}")

        result = _sync_generated_file(
            state_mgr, state, "docker-compose.yml",
            docker_gen.gen_compose(project_name, app_name, database=new_database, monitoring=monitoring_enabled),
            force,
        )
        if result == "skipped":
            _warn("docker-compose.yml modifié manuellement — utilisez --force pour le régénérer.")
        elif result in ("created", "updated"):
            _step(f"docker-compose.yml {'créé' if result == 'created' else 'régénéré'}")

    state["project"]["database"] = new_database
    state_mgr.save(state)
    console.print()
    console.print(f"  [green]Base de données changée : {old_database} -> {new_database}. state.json mis à jour.[/green]")

    python = _venv_bin(project_dir, "python")
    pip = _venv_bin(project_dir, "pip")
    _run([pip, "install", "--quiet", "-r", "requirements.txt"], project_dir, "  Installation du nouveau driver...")
    try:
        _run(
            [python, "manage.py", "migrate", "--settings", "config.settings.dev"],
            project_dir, "  Initialisation de la nouvelle base...",
        )
        _step("Nouvelle base initialisée")
    except typer.Exit:
        console.print(
            "  [yellow]![/yellow]  La configuration a bien été mise à jour, mais la migration a échoué "
            "(le nouveau serveur de base de données est-il démarré et accessible ?). "
            "Corrigez la connexion puis relancez [cyan]python manage.py migrate[/cyan] manuellement."
        )
    console.print()


# ── --auth ───────────────────────────────────────────────────────────────────

def _update_auth(new_auth: str, dry_run: bool, force: bool) -> None:
    project_dir = Path.cwd()
    state_mgr = StateManager(project_dir)
    try:
        state = state_mgr.load()
    except FileNotFoundError as e:
        console.print(f"\n[red]{e}[/red]")
        raise typer.Exit(1)

    old_auth = state["project"]["auth"]

    console.print()
    console.print(f"  [bold]icd-cli[/bold]  /  update  /  [bold]--auth[/bold]  ({old_auth} -> {new_auth})")
    console.print()

    if new_auth == old_auth:
        console.print(f"  [dim]Déjà sur '{new_auth}'. Rien à faire.[/dim]")
        console.print()
        return

    project_name = state["project"]["name"]
    app_name     = state["project"]["app_name"]
    framework    = state["project"]["framework"]
    database     = state["project"]["database"]
    monitoring_enabled = state["components"]["monitoring"]["enabled"]

    app_dir = project_dir / app_name
    analyzer = ASTAnalyzer()
    current_models = analyzer.analyze_models_file(app_dir / "models.py")
    models_dicts = [_model_to_dict(m) for m in current_models]
    managed_kinds = _MANAGED_FILES_BY_FRAMEWORK.get(framework, [])
    resync_views = bool(models_dicts) and framework == "drf" and "views" in managed_kinds

    actions = [
        ("SETTINGS", "config/settings/base.py — apps, middleware, REST_FRAMEWORK, backends"),
        ("URLS", "config/urls.py — endpoints d'authentification"),
        ("REQS", "requirements.txt — dépendances d'authentification"),
    ]
    if resync_views:
        actions.append(("VIEWS", f"{app_name}/views.py — classes de permission"))

    for code, label in actions:
        console.print(f"    [cyan][{code}][/cyan]  {label}")
    console.print()

    if dry_run:
        console.print(f"  Exécutez avec [cyan]icd update --auth {new_auth}[/cyan] pour appliquer.")
        console.print()
        return

    for relpath, content in (
        (
            "config/settings/base.py",
            django_gen.gen_settings_base(
                project_name, app_name, framework=framework, auth=new_auth,
                monitoring=monitoring_enabled, database=database,
            ),
        ),
        (
            "config/urls.py",
            django_gen.gen_urls(
                project_name, app_name, framework=framework, auth=new_auth,
                monitoring=monitoring_enabled, has_models=bool(models_dicts),
            ),
        ),
    ):
        result = _sync_generated_file(state_mgr, state, relpath, content, force)
        if result == "skipped":
            _warn(f"{relpath} modifié manuellement — utilisez --force pour le régénérer.")
        elif result in ("created", "updated"):
            _step(f"{relpath} {'créé' if result == 'created' else 'régénéré'}")

    old_pkg = _AUTH_PACKAGES.get((framework, old_auth))
    new_pkg = _AUTH_PACKAGES.get((framework, new_auth))
    if _patch_requirements_package(project_dir, old_pkg, new_pkg):
        _step("requirements.txt — dépendances d'authentification mises à jour")
    if old_pkg and _pkg_name(old_pkg) != _pkg_name(new_pkg or ""):
        if _pip_uninstall(project_dir, _pkg_name(old_pkg)):
            _step(f"{_pkg_name(old_pkg)} désinstallé du venv")

    if resync_views:
        content = _render_managed_file("views", framework, models_dicts, new_auth, app_name)
        ok, err = analyzer.validate_python(content)
        if not ok:
            _warn(f"{app_name}/views.py — génération invalide ({err}), fichier laissé tel quel.")
        else:
            relpath = f"{app_name}/views.py"
            result = _sync_generated_file(state_mgr, state, relpath, content, force)
            if result == "skipped":
                _warn(f"{relpath} modifié manuellement — utilisez --force pour le régénérer.")
            elif result in ("created", "updated"):
                _step(f"{relpath} {'créé' if result == 'created' else 'régénéré'}")

    state["project"]["auth"] = new_auth
    state_mgr.save(state)
    console.print()
    console.print(f"  [green]Authentification changée : {old_auth} -> {new_auth}. state.json mis à jour.[/green]")

    python = _venv_bin(project_dir, "python")
    pip = _venv_bin(project_dir, "pip")
    _run([pip, "install", "--quiet", "-r", "requirements.txt"], project_dir, "  Installation des dépendances d'authentification...")
    try:
        _run(
            [python, "manage.py", "migrate", "--settings", "config.settings.dev"],
            project_dir, "  Migration (tables d'authentification)...",
        )
        _step("Migrations d'authentification appliquées")
    except typer.Exit:
        console.print(
            "  [yellow]![/yellow]  La configuration a bien été mise à jour, mais 'manage.py migrate' a échoué. "
            "Corrigez le problème puis relancez-le manuellement."
        )
    console.print()


# ── --monitoring ─────────────────────────────────────────────────────────────
# Les fichiers Prometheus/Grafana generes sont entierement generiques (le
# dashboard groupe ses courbes par label Prometheus dynamique — view/method/
# status — et django-prometheus instrumente automatiquement toutes les vues a
# l'execution) : aucun nouveau modele ou endpoint ne necessite de regenerer quoi
# que ce soit. Le vrai manque est qu'avant cette fonction, le monitoring ne
# pouvait etre active qu'a la creation du projet. `--monitoring` active donc le
# monitoring retroactivement s'il etait desactive, et repare (fichiers manquants
# ou vides) via le meme mecanisme d'empreintes que --database/--auth s'il l'etait
# deja.

_MONITORING_PACKAGE = "django-prometheus>=2.3.0"


def _update_monitoring(dry_run: bool, force: bool) -> None:
    project_dir = Path.cwd()
    state_mgr = StateManager(project_dir)
    try:
        state = state_mgr.load()
    except FileNotFoundError as e:
        console.print(f"\n[red]{e}[/red]")
        raise typer.Exit(1)

    docker = state["components"]["docker"]
    if not (docker["enabled"] and docker["icd_managed"]):
        console.print()
        console.print(
            "  [red]✗[/red]  Le monitoring nécessite Docker (Prometheus et Grafana tournent en "
            "services docker-compose).\n"
            "     Docker n'est pas activé — ou n'est plus géré par ICD — sur ce projet."
        )
        console.print()
        raise typer.Exit(1)

    project_name = state["project"]["name"]
    app_name     = state["project"]["app_name"]
    framework    = state["project"]["framework"]
    auth         = state["project"]["auth"]
    database     = state["project"]["database"]
    was_enabled  = state["components"]["monitoring"]["enabled"]

    console.print()
    console.print(f"  [bold]icd-cli[/bold]  /  update  /  [bold]--monitoring[/bold]")
    console.print()
    if was_enabled:
        console.print("  Monitoring déjà actif — vérification / réparation des fichiers.")
    else:
        console.print("  Monitoring désactivé sur ce projet — activation.")
    console.print()

    actions = [
        ("SETTINGS", "config/settings/base.py — app django_prometheus, middlewares"),
        ("URLS", "config/urls.py — endpoint /metrics"),
        ("REQS", "requirements.txt — dépendance django-prometheus"),
        ("FILES", "monitoring/ — configuration Prometheus + provisioning Grafana"),
        ("DOCKER", "docker-compose.yml — services prometheus/grafana"),
    ]
    for code, label in actions:
        console.print(f"    [cyan][{code}][/cyan]  {label}")
    console.print()

    if dry_run:
        console.print("  Exécutez avec [cyan]icd update --monitoring[/cyan] pour appliquer.")
        console.print()
        return

    analyzer = ASTAnalyzer()
    app_dir = project_dir / app_name
    has_models = bool(analyzer.analyze_models_file(app_dir / "models.py"))

    for relpath, content in (
        ("config/settings/base.py", django_gen.gen_settings_base(
            project_name, app_name, framework=framework, auth=auth, monitoring=True, database=database,
        )),
        ("config/urls.py", django_gen.gen_urls(
            project_name, app_name, framework=framework, auth=auth, monitoring=True, has_models=has_models,
        )),
        ("monitoring/prometheus.yml", monitoring_gen.gen_prometheus_config(app_name)),
        ("monitoring/grafana/provisioning/datasources/datasource.yml", monitoring_gen.gen_grafana_datasource()),
        ("monitoring/grafana/provisioning/dashboards/dashboards.yml", monitoring_gen.gen_grafana_dashboard_provider(app_name)),
        ("monitoring/grafana/provisioning/dashboards/django-overview.json", monitoring_gen.gen_grafana_dashboard(project_name)),
        ("docker-compose.yml", docker_gen.gen_compose(project_name, app_name, database=database, monitoring=True)),
    ):
        result = _sync_generated_file(state_mgr, state, relpath, content, force)
        if result == "skipped":
            _warn(f"{relpath} modifié manuellement — utilisez --force pour le régénérer.")
        elif result in ("created", "updated"):
            _step(f"{relpath} {'créé' if result == 'created' else 'régénéré'}")

    if _patch_requirements_package(project_dir, None, _MONITORING_PACKAGE):
        _step("requirements.txt — django-prometheus ajouté")

    state["components"]["monitoring"]["enabled"]     = True
    state["components"]["monitoring"]["icd_managed"] = True
    state_mgr.save(state)

    pip = _venv_bin(project_dir, "pip")
    _run([pip, "install", "--quiet", "-r", "requirements.txt"], project_dir, "  Installation de django-prometheus...")
    _step("Dépendances installées")

    console.print()
    verb = "réparé" if was_enabled else "activé"
    console.print(f"  [green]Monitoring {verb}. state.json mis à jour.[/green]")
    console.print()
    if not was_enabled:
        console.print("  [dim]→ docker compose up puis http://127.0.0.1:9090 (Prometheus) / http://127.0.0.1:3000 (Grafana, admin/admin)[/dim]")
        console.print()


# ── Commande principale ────────────────────────────────────────────────────

def update(
    project: bool = typer.Option(False, "--project", help="Met à jour les composants du projet"),
    monitoring: bool = typer.Option(False, "--monitoring", help="Synchronise le monitoring"),
    database: Optional[DatabaseChoice] = typer.Option(
        None, "--database", help="Change la base de données (sqlite | postgres | mysql | mariadb)",
    ),
    auth: Optional[AuthChoice] = typer.Option(
        None, "--auth", help="Change l'authentification (none | session | token | jwt | oauth2)",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Affiche les changements sans les appliquer"),
    force: bool = typer.Option(False, "--force", help="Ignore les conflits de checksum"),
) -> None:
    """Met à jour un projet Django existant géré par ICD."""

    if not any([project, monitoring, database, auth]):
        console.print(Panel(
            "Précisez ce qu'il faut mettre à jour :\n\n"
            "  [cyan]icd update --project[/cyan]           Analyse AST, migrations, Dockerfile, CI/CD\n"
            "  [cyan]icd update --database <choix>[/cyan]  Change la base de données du projet\n"
            "  [cyan]icd update --auth <choix>[/cyan]      Change l'authentification du projet\n"
            "  [cyan]icd update --monitoring[/cyan]        Active ou répare Prometheus / Grafana\n\n"
            "Ajoutez [cyan]--dry-run[/cyan] pour prévisualiser sans rien modifier.",
            border_style="blue",
            title="[bold]icd update[/bold]",
        ))
        raise typer.Exit(0)

    if database is not None:
        _update_database(database.value, dry_run=dry_run, force=force)

    if auth is not None:
        _update_auth(auth.value, dry_run=dry_run, force=force)

    if monitoring:
        _update_monitoring(dry_run=dry_run, force=force)

    if project:
        _update_project(dry_run=dry_run, force=force)
