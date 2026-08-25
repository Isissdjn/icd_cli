import ast
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional
from collections import defaultdict


@dataclass
class ModelField:
    name: str
    field_type: str
    kwargs: dict = field(default_factory=dict)


@dataclass
class ModelRelation:
    name: str
    relation_type: str
    to: str
    on_delete: Optional[str] = None
    kwargs: dict = field(default_factory=dict)


@dataclass
class DjangoModel:
    name: str
    fields: list[ModelField] = field(default_factory=list)
    relations: list[ModelRelation] = field(default_factory=list)
    meta_ordering: list[str] = field(default_factory=list)


class ASTAnalyzer:
    RELATION_FIELDS = {"ForeignKey", "OneToOneField", "ManyToManyField"}

    def analyze_models_file(self, models_path: Path) -> list[DjangoModel]:
        if not models_path.exists():
            return []
        try:
            tree = ast.parse(models_path.read_text(encoding="utf-8"))
        except SyntaxError:
            return []

        models = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                model = self._extract_model(node)
                if model:
                    models.append(model)
        return models

    def _extract_model(self, class_node: ast.ClassDef) -> Optional[DjangoModel]:
        is_model = any(
            (isinstance(b, ast.Attribute) and b.attr == "Model") or
            (isinstance(b, ast.Name) and b.id == "Model")
            for b in class_node.bases
        )
        if not is_model:
            return None

        model = DjangoModel(name=class_node.name)
        for node in class_node.body:
            if isinstance(node, ast.Assign):
                self._extract_field(node, model)
            elif isinstance(node, ast.ClassDef) and node.name == "Meta":
                self._extract_meta(node, model)
        return model

    def _extract_field(self, assign: ast.Assign, model: DjangoModel) -> None:
        if not assign.targets or not isinstance(assign.targets[0], ast.Name):
            return
        fname = assign.targets[0].id
        if not isinstance(assign.value, ast.Call):
            return

        call = assign.value
        if isinstance(call.func, ast.Attribute):
            ftype = call.func.attr
        elif isinstance(call.func, ast.Name):
            ftype = call.func.id
        else:
            return

        kwargs = self._extract_kwargs(call)

        if ftype in self.RELATION_FIELDS:
            to = None
            if call.args:
                arg = call.args[0]
                if isinstance(arg, ast.Constant):
                    to = arg.value
                elif isinstance(arg, ast.Name):
                    to = arg.id
            on_delete_raw = kwargs.pop("on_delete", None)
            on_delete = on_delete_raw.split(".")[-1] if on_delete_raw else None
            model.relations.append(ModelRelation(
                name=fname,
                relation_type=ftype,
                to=to or "Unknown",
                on_delete=on_delete,
                kwargs=kwargs,
            ))
        elif "Field" in ftype:
            model.fields.append(ModelField(name=fname, field_type=ftype, kwargs=kwargs))

    def _extract_kwargs(self, call: ast.Call) -> dict:
        result = {}
        for kw in call.keywords:
            if not kw.arg:
                continue
            val = kw.value
            if isinstance(val, ast.Constant):
                result[kw.arg] = val.value
            elif isinstance(val, ast.Attribute):
                result[kw.arg] = f"{val.value.id}.{val.attr}" if isinstance(val.value, ast.Name) else val.attr
            elif isinstance(val, ast.Name):
                result[kw.arg] = val.id
        return result

    def _extract_meta(self, meta_node: ast.ClassDef, model: DjangoModel) -> None:
        for node in meta_node.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "ordering":
                        if isinstance(node.value, ast.List):
                            model.meta_ordering = [
                                e.value for e in node.value.elts
                                if isinstance(e, ast.Constant)
                            ]

    def find_migrations_dir(self, project_path: Path) -> Optional[Path]:
        for d in project_path.rglob("migrations"):
            if d.is_dir() and (d / "__init__.py").exists():
                return d
        return None

    def detect_migration_conflicts(self, migrations_dir: Path) -> list[tuple]:
        number_map: dict[str, list[str]] = defaultdict(list)
        for f in migrations_dir.glob("*.py"):
            if f.stem == "__init__":
                continue
            parts = f.stem.split("_", 1)
            if parts and parts[0].isdigit():
                number_map[parts[0]].append(f.stem)
        return [(num, files) for num, files in number_map.items() if len(files) > 1]

    def validate_python(self, code: str) -> tuple[bool, Optional[str]]:
        try:
            ast.parse(code)
            return True, None
        except SyntaxError as e:
            return False, str(e)

    def analyze_requirements(self, req_path: Path) -> list[str]:
        if not req_path.exists():
            return []
        return [
            line.strip()
            for line in req_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]

    def models_to_text(self, models: list[DjangoModel]) -> str:
        lines = []
        for m in models:
            lines.append(f"Model: {m.name}")
            for f in m.fields:
                kwargs_str = ", ".join(f"{k}={v}" for k, v in f.kwargs.items())
                lines.append(f"  - {f.name}: {f.field_type}({kwargs_str})")
            for r in m.relations:
                lines.append(f"  - {r.name}: {r.relation_type} -> {r.to} (on_delete={r.on_delete})")
            if m.meta_ordering:
                lines.append(f"  Meta.ordering: {m.meta_ordering}")
            lines.append("")
        return "\n".join(lines)
