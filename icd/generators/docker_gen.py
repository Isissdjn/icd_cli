from .engine import render

_DB_APT_PACKAGES = {
    "postgres": ["libpq-dev"],
    "mysql": ["default-libmysqlclient-dev", "pkg-config", "build-essential"],
    "mariadb": ["default-libmysqlclient-dev", "pkg-config", "build-essential"],
}

# Paquets système requis par certaines dépendances Python courantes (wheels
# manylinux absents ou compilation native nécessaire).
PACKAGE_APT_DEPS = {
    "pillow": ["libjpeg-dev", "zlib1g-dev", "libpng-dev"],
    "psycopg2": ["libpq-dev"],
    "mysqlclient": ["default-libmysqlclient-dev", "pkg-config", "build-essential"],
    "lxml": ["libxml2-dev", "libxslt1-dev"],
    "weasyprint": ["libpango-1.0-0", "libpangocairo-1.0-0", "libcairo2", "libgdk-pixbuf2.0-0"],
    "cairosvg": ["libcairo2"],
    "cryptography": ["libssl-dev", "libffi-dev", "cargo"],
    "reportlab": ["libjpeg-dev", "zlib1g-dev"],
}


def apt_deps_for_packages(package_names: list[str]) -> list[str]:
    deps: list[str] = []
    for name in package_names:
        for dep in PACKAGE_APT_DEPS.get(name.lower(), []):
            if dep not in deps:
                deps.append(dep)
    return deps


def gen_dockerfile(
    project_name: str,
    database: str = "sqlite",
    extra_system_deps: list[str] | None = None,
) -> str:
    apt_packages = list(_DB_APT_PACKAGES.get(database, []))
    for dep in extra_system_deps or []:
        if dep not in apt_packages:
            apt_packages.append(dep)
    return render(
        "docker/Dockerfile.j2",
        project_name=project_name,
        database=database,
        apt_packages=apt_packages,
    )


def gen_compose(
    project_name: str,
    app_name: str,
    database: str = "sqlite",
    monitoring: bool = False,
) -> str:
    return render(
        "docker/docker-compose.yml.j2",
        project_name=project_name,
        app_name=app_name,
        database=database,
        monitoring=monitoring,
    )


def gen_dockerignore() -> str:
    return render("docker/dockerignore.j2")
