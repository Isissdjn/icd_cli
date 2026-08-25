import ast as py_ast
from typing import Optional
from .engine import render

_STR_FIELD_CANDIDATES = {"name", "title", "email", "username", "label", "slug"}
_VALID_RELATION_TYPES = {"ForeignKey", "OneToOneField", "ManyToManyField"}
_RESERVED_FIELDS = {"id", "created_at", "updated_at"}


def _sanitize_models(models: list[dict]) -> list[dict]:
    for model in models:
        # Retirer les champs réservés (ajoutés automatiquement par le template)
        model["fields"] = [
            f for f in model.get("fields", [])
            if f.get("name") not in _RESERVED_FIELDS
        ]
        for f in model["fields"]:
            # L'IA omet parfois "kwargs" quand il est vide plutôt que de renvoyer {}.
            f["kwargs"] = f.get("kwargs") or {}

        valid_relations = []
        for rel in model.get("relations", []):
            rel_type = rel.get("type", "")
            # Ignorer les types de relation inexistants (ex: OneToManyField)
            if rel_type not in _VALID_RELATION_TYPES:
                continue
            # Ignorer les relations sans cible
            if not rel.get("to"):
                continue
            # Retirer on_delete des ManyToManyField
            if rel_type == "ManyToManyField" and "on_delete" in rel:
                del rel["on_delete"]
            rel["kwargs"] = rel.get("kwargs") or {}
            valid_relations.append(rel)
        model["relations"] = valid_relations
    return models


def _preprocess_models(models: list[dict]) -> list[dict]:
    models = _sanitize_models(models)
    for model in models:
        names = {f["name"] for f in model.get("fields", [])}
        model["str_field"] = next(
            (c for c in _STR_FIELD_CANDIDATES if c in names), None
        )
        for field in model.get("fields", []):
            kwargs = field["kwargs"]
            field["is_optional"] = bool(kwargs.get("null") or kwargs.get("blank"))
    return models


def _preprocess_endpoints(endpoints: list[dict]) -> list[dict]:
    for ep in endpoints:
        ep["is_list"] = "{" not in ep["path"]
        ep["is_detail"] = not ep["is_list"]
    return endpoints


# ── Django Ninja ────────────────────────────────────────────────────────────

def gen_models(models: list[dict]) -> str:
    return render("django/models.py.j2", models=_preprocess_models(models))


def gen_schemas(models: list[dict]) -> str:
    return render("django/schemas.py.j2", models=_preprocess_models(models))


def gen_api(models: list[dict], endpoints: list[dict]) -> str:
    return render(
        "django/api.py.j2",
        models=_preprocess_models(models),
        endpoints=_preprocess_endpoints(endpoints),
    )


# ── DRF ─────────────────────────────────────────────────────────────────────

def gen_drf_serializers(models: list[dict]) -> str:
    return render("django/drf_serializers.py.j2", models=_preprocess_models(models))


def gen_drf_views(models: list[dict], auth: str = "none") -> str:
    return render("django/drf_views.py.j2", models=_preprocess_models(models), auth=auth)


def gen_drf_urls(models: list[dict]) -> str:
    return render("django/drf_urls.py.j2", models=_preprocess_models(models))


# ── Pure Django ──────────────────────────────────────────────────────────────

def gen_pure_views(models: list[dict], app_name: str) -> str:
    return render("django/pure_views.py.j2", models=_preprocess_models(models), app_name=app_name)


def gen_pure_urls(models: list[dict]) -> str:
    return render("django/pure_urls.py.j2", models=_preprocess_models(models))


# ── Settings ─────────────────────────────────────────────────────────────────

def gen_settings_base(
    project_name: str,
    app_name: str,
    framework: str = "ninja",
    auth: str = "none",
    monitoring: bool = False,
    database: str = "sqlite",
) -> str:
    return render(
        "django/settings_base.py.j2",
        project_name=project_name,
        app_name=app_name,
        framework=framework,
        auth=auth,
        monitoring=monitoring,
        database=database,
    )


def gen_settings_dev(project_name: str, database: str = "sqlite") -> str:
    return render("django/settings_dev.py.j2", project_name=project_name, database=database)


def gen_settings_prod(project_name: str, database: str = "postgres") -> str:
    return render("django/settings_prod.py.j2", project_name=project_name, database=database)


# ── Project-level files ───────────────────────────────────────────────────────

def gen_urls(
    project_name: str,
    app_name: str,
    framework: str = "ninja",
    auth: str = "none",
    monitoring: bool = False,
    has_models: bool = True,
) -> str:
    return render(
        "django/urls.py.j2",
        project_name=project_name,
        app_name=app_name,
        framework=framework,
        auth=auth,
        monitoring=monitoring,
        has_models=has_models,
    )


def gen_requirements(framework: str, database: str, auth: str, monitoring: bool = False) -> str:
    return render(
        "django/requirements.txt.j2",
        framework=framework,
        database=database,
        auth=auth,
        monitoring=monitoring,
    )


def gen_admin(models: list[dict]) -> str:
    return render("django/admin.py.j2", models=_preprocess_models(models))


def gen_manage() -> str:
    return render("django/manage.py.j2")


def gen_wsgi() -> str:
    return render("django/wsgi.py.j2")


def gen_gitignore() -> str:
    return render("django/gitignore.j2")


def validate_python(code: str) -> tuple[bool, Optional[str]]:
    try:
        py_ast.parse(code)
        return True, None
    except SyntaxError as e:
        return False, str(e)
