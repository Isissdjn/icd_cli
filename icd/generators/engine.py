from jinja2 import Environment, PackageLoader

_DJANGO_TO_PYTHON = {
    "CharField": "str",
    "TextField": "str",
    "EmailField": "str",
    "URLField": "str",
    "SlugField": "str",
    "IntegerField": "int",
    "PositiveIntegerField": "int",
    "BigIntegerField": "int",
    "SmallIntegerField": "int",
    "AutoField": "int",
    "BigAutoField": "int",
    "FloatField": "float",
    "DecimalField": "Decimal",
    "BooleanField": "bool",
    "DateField": "date",
    "DateTimeField": "datetime",
    "UUIDField": "UUID",
    "JSONField": "dict",
    "ImageField": "str",
    "FileField": "str",
}

_NEEDS_OPTIONAL = {"null", "blank"}


def _py_repr(value) -> str:
    if isinstance(value, str):
        return f'"{value}"'
    elif isinstance(value, bool):
        return "True" if value else "False"
    return str(value)


def _django_to_python(field_type: str) -> str:
    return _DJANGO_TO_PYTHON.get(field_type, "str")


_env: Environment | None = None


def get_env() -> Environment:
    global _env
    if _env is None:
        _env = Environment(
            loader=PackageLoader("icd", "templates"),
            trim_blocks=True,
            lstrip_blocks=True,
            keep_trailing_newline=True,
        )
        _env.filters["py_repr"] = _py_repr
        _env.filters["django_to_python"] = _django_to_python
    return _env


def render(template_name: str, **ctx) -> str:
    return get_env().get_template(template_name).render(**ctx)
