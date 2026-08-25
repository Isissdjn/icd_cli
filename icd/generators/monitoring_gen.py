from .engine import render


def gen_prometheus_config(app_name: str) -> str:
    return render("monitoring/prometheus.yml.j2", app_name=app_name)


def gen_grafana_datasource() -> str:
    return render("monitoring/grafana_datasource.yml.j2")


def gen_grafana_dashboard_provider(app_name: str) -> str:
    return render("monitoring/grafana_dashboards.yml.j2", app_name=app_name)


def gen_grafana_dashboard(project_name: str) -> str:
    return render("monitoring/django_dashboard.json.j2", project_name=project_name)
